"""런 하나의 단계 진행, 종료 조건, 리포트 (tasks 3.7, R1.3, R1.4, R14, R17.1). design §6.

여기서는 순서와 종료만 정한다. 단계 안에서 무엇을 할지는 에이전트가 정한다 (design §3).
지금은 단일 모드만 된다. 분리 모드는 4.4부터 더한다.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from agent.config import Settings
from agent.docs_index import DocsIndex
from agent.events import Event, EventBus, Phase
from agent.llm import LOG_FILE, DailyRequestCounter, LLMClient, LoggedLLM
from agent.loop import AgentLoop, AgentOutcome, state_digest
from agent.roles import single_role
from agent.sandbox import Sandbox, new_run_id
from agent.state import RunLimits, RunState, StopReason
from agent.tools.analyzer import ProjectAnalysis, analyze_project, build_code_map
from agent.tools.coverage import CoverageCollector, register_coverage_tools
from agent.tools.fs import GENERATED_DIR, register_file_tools
from agent.tools.registry import ToolRegistry
from agent.tools.report import register_finish, register_report_bug
from agent.tools.runner import (
    BaselineReport,
    BaselineRunner,
    PytestRunner,
    publish_run,
    register_runner_tools,
)
from agent.tools.source_tools import register_source_tools

LLMFactory = Callable[[EventBus], LLMClient]
EVENTS_FILE = "events.jsonl"
REPORT_FILE = "report.json"
MAX_ERROR_CHARS = 2000


class RunReport(BaseModel):
    """`report.json`. 나머지 항목(R15.1)은 9.1에서 더한다."""

    run_id: str
    project_name: str
    mode: str
    reason: StopReason
    error: str | None = None
    baseline_line: float | None = None  # 시작 커버리지. 재지 못했으면 None
    baseline_branch: float | None = None
    line_coverage: float | None = None  # 생성한 테스트만으로 잰 종료 커버리지
    branch_coverage: float | None = None
    tests_by_kind: dict[str, int] = {}
    test_outcomes: dict[str, int] = {}
    bugs: list[dict[str, Any]] = []
    tokens_by_agent: dict[str, int] = {}
    iterations_by_agent: dict[str, int] = {}
    duration_sec: float = 0.0
    llm_wait_sec: float = 0.0
    original_unchanged: bool | None = None
    original_changes: list[str] = []
    notes: list[str] = []  # 런을 멈추지는 않았지만 알아야 할 문제


class Orchestrator:
    """런 하나를 처음부터 끝까지 돌린다. 한 번만 쓴다."""

    def __init__(
        self,
        settings: Settings,
        source: str | Path,
        runs_dir: str | Path,
        llm_factory: LLMFactory,
        *,
        counter: DailyRequestCounter | None = None,
        on_event: Callable[[Event], None] | None = None,
        run_id: str | None = None,
        python: str | Path | None = None,
    ) -> None:
        """`python`을 주면 venv를 만들지 않고 그 파이썬으로 실행한다 (테스트용)."""
        if settings.mode != "single":
            raise ValueError("분리 모드는 아직 만들지 않았다 (tasks Phase 4). single 모드를 쓴다")
        self.settings = settings
        self.sandbox = Sandbox.create(source, runs_dir, run_id or new_run_id())
        self.project_name = Path(source).resolve().name
        self.run_id = self.sandbox.run_dir.name
        self.bus = EventBus(self.run_id, self.sandbox.run_dir / EVENTS_FILE)
        self.state = RunState(RunLimits.from_settings(settings))
        self.state.bind(self.bus)
        if on_event is not None:
            self.bus.subscribe(on_event)
        self.llm = LoggedLLM(llm_factory(self.bus), self.sandbox.run_dir / LOG_FILE)
        self._counter = counter
        self._python = python
        self._runner: PytestRunner | None = None
        self._error: str | None = None
        self._notes: list[str] = []
        self._started = time.monotonic()
        if Path(GENERATED_DIR) in self.sandbox.excluded:
            self._notes.append(f"대상에 있던 {GENERATED_DIR}/는 이번 런에 쓰지 않았다")

    # -- 실행 -----------------------------------------------------------------

    async def run(self) -> RunReport:
        """런을 돌리고 리포트를 돌려준다. 어떻게 끝나든 `run_finished`를 남긴다."""
        self._started = time.monotonic()
        config = self.settings.model_dump(mode="json", exclude={"gemini_api_key"})
        self.bus.emit(
            "run_started",
            {"project_name": self.project_name, "mode": self.settings.mode, "config": config},
        )
        try:
            reason = await self._work()
            if reason != "setup_failed":
                self._phase("REPORT")
                await self._final_run()
        except asyncio.CancelledError:
            self.sandbox.terminate()
            reason = "user_stop"
        except Exception as exc:  # 무슨 일이 있어도 런이 끝났다는 기록은 남긴다
            self.sandbox.terminate()
            reason = "error"
            self._error = f"{type(exc).__name__}: {exc}"
        return self._finish(reason)

    async def _work(self) -> StopReason:
        self._phase("SETUP")
        if self._python is None:
            setup = await asyncio.to_thread(self.sandbox.setup_venv)
            if not setup.ok:
                self._error = setup.message
                return "setup_failed"
        self._phase("ANALYZE")
        analysis = analyze_project(self.sandbox.workspace)
        analysis = analysis.model_copy(update={"root": self.project_name})
        self.bus.emit("project_analyzed", {"tree": build_code_map(analysis).model_dump()})
        if not analysis.functions():
            self._error = "분석할 함수가 없다" + "".join(
                f"\n{path}: {reason}" for path, reason in analysis.errors.items()
            )
            return "setup_failed"
        docs = DocsIndex.build(
            self.sandbox.workspace,
            self.settings.use_requirement_docs,
            self.settings.req_id_patterns,
        )
        self.bus.emit("docs_discovered", docs.summary())
        baseline = await self._baseline(analysis)

        self._phase("TEST_LOOP")
        if self._counter is not None:  # 앞선 런이 오늘 쓴 요청도 한도에 들어간다
            self.bus.emit("budget_update", {"requests_today": self._counter.today()})
        loop = AgentLoop(
            single_role(self.state.limits),
            self.state,
            self._single_tools(analysis),
            self.bus,
            self.llm,
            confirm_target=self._confirm_target,
        )
        outcome = await loop.run(first_message(analysis, docs, baseline))
        return self._reason(outcome)

    async def _baseline(self, analysis: ProjectAnalysis) -> BaselineReport:
        runner = BaselineRunner(self.sandbox, self.settings.test_timeout_sec, self._python)
        baseline = await asyncio.to_thread(runner.measure, analysis)
        if baseline.error is not None:
            self._notes.append(f"기존 테스트로 커버리지를 재지 못했다: {baseline.error}")
        else:
            self.bus.emit("coverage_update", baseline.event_data())
        return baseline

    def _single_tools(self, analysis: ProjectAnalysis) -> ToolRegistry:
        collector = CoverageCollector(self.sandbox, analysis, self._python)
        self._runner = PytestRunner(
            self.sandbox,
            timeout=self.settings.test_timeout_sec,
            python=self._python,
            hypothesis_seed=self.settings.hypothesis_seed,
            coverage=collector,
        )
        registry = ToolRegistry()
        workspace = self.sandbox.workspace
        register_source_tools(registry, workspace, analysis, collector, ["single"])
        register_file_tools(registry, workspace, self.bus, ["single"])
        register_runner_tools(registry, self._runner, self.bus, ["single"])
        register_coverage_tools(registry, collector, ["single"])
        register_report_bug(registry, self.bus, self.state, analysis)
        register_finish(registry, ["single"])
        return registry

    def _reason(self, outcome: AgentOutcome) -> StopReason:
        if outcome.ended_by == "llm_error":
            self._error = outcome.error
            return "llm_error"
        return outcome.stop_reason or "agent_finished"

    async def _confirm_target(self) -> str:
        """전체 실행으로 잰 최신 값이 아니면 전체를 다시 실행해 확인한다."""
        collector = self._runner.coverage if self._runner is not None else None
        if collector is None or collector.latest is None:
            return ""
        if collector.latest.complete and not self.state.tests_unmeasured:
            return ""
        problem = await self._run_all()
        if problem is not None:
            self._notes.append(f"목표 달성을 전체 실행으로 확인하지 못했다: {problem}")
        return f"작성한 테스트 전체를 다시 실행했다. 이어서 작업하라.\n{state_digest(self.state)}"

    # -- 마무리 ----------------------------------------------------------------

    async def _final_run(self) -> None:
        """부분 실행이 합쳐진 값 대신 전체 실행으로 최종 수치를 잰다."""
        problem = await self._run_all()
        if problem is not None:
            self._notes.append(f"최종 실행에 실패해 마지막 값을 쓴다: {problem}")

    async def _run_all(self) -> str | None:
        """생성한 테스트 전체를 실행해 결과를 남긴다. 실패하면 이유를 돌려준다."""
        if self._runner is None or not self.state.tests:
            return None
        report = await asyncio.to_thread(self._runner.run, [GENERATED_DIR])
        publish_run(self._runner, self.bus, report)
        return report.error or report.coverage_error

    def _finish(self, reason: StopReason) -> RunReport:
        if self.state.phase != "REPORT":
            self._phase("REPORT")
        report = self._build_report(reason)
        path = self.sandbox.run_dir / REPORT_FILE
        try:
            path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        except OSError as exc:  # 파일로 못 남겨도 run_finished에는 같은 내용이 있다
            report.notes.append(f"{REPORT_FILE}을 쓰지 못했다: {exc.strerror}")
        self._phase("DONE")
        data: dict[str, Any] = {"reason": reason, "report": report.model_dump(mode="json")}
        if report.error is not None:
            data["error"] = report.error
        self.bus.emit("run_finished", data)
        return report

    def _build_report(self, reason: StopReason) -> RunReport:
        state = self.state
        try:
            check = self.sandbox.verify_original()
            unchanged: bool | None = check.unchanged
            changes = [*check.changed, *check.missing, *check.added]
        except (OSError, ValueError) as exc:
            unchanged, changes = None, []
            self._notes.append(f"원본을 확인하지 못했다: {type(exc).__name__}")
        tests = state.tests.values()
        return RunReport(
            run_id=self.run_id,
            project_name=self.project_name,
            mode=self.settings.mode,
            reason=reason,
            error=self._clean(self._error),
            baseline_line=state.baseline_line,
            baseline_branch=state.baseline_branch,
            line_coverage=state.line_coverage,
            branch_coverage=state.branch_coverage,
            tests_by_kind=dict(Counter(record.kind for record in tests)),
            test_outcomes=dict(Counter(record.outcome or "not_run" for record in tests)),
            bugs=state.bugs,
            tokens_by_agent=state.tokens_by_agent,
            iterations_by_agent=state.iterations_by_agent,
            duration_sec=round(time.monotonic() - self._started, 1),
            llm_wait_sec=round(state.llm_wait_sec, 1),
            original_unchanged=unchanged,
            original_changes=changes,
            notes=[self._clean(note) or "" for note in self._notes],
        )

    def _clean(self, text: str | None) -> str | None:
        """공개할 수 있는 기록이 되도록 절대 경로를 지우고 끝부분만 남긴다."""
        if text is None:
            return None
        for path in (self.sandbox.run_dir, self.sandbox.source):
            text = text.replace(f"{path}/", "").replace(str(path), ".")
        text = text.replace(str(Path.home()), "~")
        return text[-MAX_ERROR_CHARS:]

    def _phase(self, phase: Phase) -> None:
        self.bus.emit("phase_changed", {"from": self.state.phase, "to": phase})


def first_message(analysis: ProjectAnalysis, docs: DocsIndex, baseline: BaselineReport) -> str:
    """에이전트에게 보내는 첫 메시지. 상황만 알리고 무엇부터 할지는 정해 주지 않는다."""
    lines = [
        f"프로젝트 `{analysis.root}`의 테스트를 작성하라.",
        f"- 모듈 {len(analysis.modules)}개, 함수 {len(analysis.functions())}개",
    ]
    if docs.docs:
        listed = ", ".join(doc.path for doc in sorted(docs.docs, key=lambda d: (d.rank, d.path)))
        lines.append(f"- 문서 (read_file로 읽을 수 있다): {listed}")
    else:
        lines.append("- 문서 없음")
    if baseline.coverage is not None:
        lines.append(
            f"- 기존 테스트 {baseline.tests}개의 라인 커버리지 {baseline.coverage.total_line:.0%}. "
            "목표는 네가 작성한 테스트만으로 잰다."
        )
    else:
        lines.append("- 작성한 테스트 없음. 커버리지 0%에서 시작한다.")
    return "\n".join(lines)
