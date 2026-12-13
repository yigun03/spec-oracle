"""RunState: 이벤트로만 바뀌는 런 상태 (tasks 3.2, design §7 "RunState").

상태를 바꾸는 길은 `apply(event)` 하나뿐이다. `bind(bus)`로 EventBus의 구독자가 되고,
`from_events()`로 저장된 런 로그에서 같은 상태를 다시 만든다 (CLAUDE.md 설계 원칙 5, R12).
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable
from typing import Any, Literal

from pydantic import BaseModel

from agent.config import Settings
from agent.events import AgentName, Event, EventBus, Phase

StopReason = Literal[
    "coverage_target",
    "max_iterations",
    "token_budget",
    "daily_quota",
    "no_progress",
    "user_stop",
    # 아래는 종료 조건(R14.1)이 아니지만 런이 끝나는 이유다 (design §6)
    "agent_finished",
    "setup_failed",
    "llm_error",
    "error",
]
TestOutcome = Literal["passed", "failed", "error", "xfailed", "xpassed", "skipped"]
VerdictKind = Literal["TEST_ERROR", "SPEC_ERROR", "SUSPECTED_BUG", "INCONCLUSIVE"]

FAILING_OUTCOMES = frozenset({"failed", "error"})
TEST_LOOP_AGENTS = frozenset({"test", "single"})  # 커버리지 루프를 도는 에이전트
REPEATED_FAILURE_FIXES = 3  # R7.7


class RunLimits(BaseModel):
    """종료 조건에 쓰는 상한 (R14.1). 기본값은 design §16과 같다."""

    target_line_coverage: float = 0.80
    max_iter_spec_per_module: int = 8
    max_iter_test: int = 40
    max_tokens_budget: int = 2_000_000
    no_progress_limit: int = 5
    daily_request_limit: int | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> RunLimits:
        """설정에서 상한을 가져온다."""
        return cls(
            target_line_coverage=settings.target_line_coverage,
            max_iter_spec_per_module=settings.max_iter_spec_per_module,
            max_iter_test=settings.max_iter_test,
            max_tokens_budget=settings.max_tokens_budget,
            no_progress_limit=settings.no_progress_limit,
            daily_request_limit=settings.llm_daily_request_limit,
        )


class TestRecord(BaseModel):
    """생성된 테스트 하나의 상태."""

    __test__ = False  # pytest가 테스트 클래스로 수집하지 않게 한다

    test_id: str  # pytest node id: "<file>::<name>"
    file: str
    name: str
    kind: str
    target: str | None = None
    spec_ref: str | None = None
    outcome: TestOutcome | None = None  # 마지막 실행 결과. 아직 안 돌았으면 None
    fix_count: int = 0  # 실패 중에 다시 쓰인 횟수 (R7.7)
    fix_allowed: bool = False  # 쓰지 않은 TEST_ERROR 수정 허가 (R7.5)
    verdicts: list[VerdictKind] = []
    xfail_reason: str | None = None

    @property
    def spec_linked(self) -> bool:
        """기대값을 스펙에서 가져온 테스트인지. 특성화 테스트는 아니다."""
        return self.spec_ref is not None and self.kind != "characterization"

    @property
    def failing(self) -> bool:
        """마지막 실행에서 실패했는지."""
        return self.outcome in FAILING_OUTCOMES


class VerdictRecord(BaseModel):
    """판정 하나."""

    test: str
    spec_ref: str | None
    verdict: VerdictKind
    reasoning: str = ""


class RunState:
    """런의 현재 상태. 이벤트를 적용해서만 바뀐다."""

    def __init__(self, limits: RunLimits | None = None) -> None:
        self.limits = limits or RunLimits()
        self.run_id: str | None = None
        self.mode: str | None = None
        self.phase: Phase | None = None
        self.agent: AgentName | None = None
        self.last_seq = -1

        self.module_count = 0
        self.tree: dict[str, Any] | None = None

        self.tokens_by_agent: dict[str, int] = {}
        self.iterations_by_agent: dict[str, int] = {}
        self.requests_today = 0

        self.line_coverage: float | None = None  # 0~1
        self.branch_coverage: float | None = None
        self.function_coverage: dict[str, float] = {}
        self.spec_coverage: float | None = None
        self.baseline_line: float | None = None  # 대상의 기존 테스트로 잰 시작점 (R1.4)
        self.baseline_branch: float | None = None
        self.llm_wait_sec = 0.0  # 무료 등급 한도 때문에 기다린 시간

        self.tests: dict[str, TestRecord] = {}
        self.invalidated_specs: dict[str, str] = {}  # spec_ref → 이유
        self.verdicts: list[VerdictRecord] = []
        self.bugs: list[dict[str, Any]] = []
        self.reported_tests: set[str] = set()  # 버그로 보고한 뒤 내용이 바뀌지 않은 테스트
        self.tests_unmeasured = False  # 테스트를 쓴 뒤 아직 전체 실행으로 재지 않았는지
        self.finished_reason: str | None = None

        self._best_line: float | None = None
        self._best_complete = 0.0  # 전체 실행으로 잰 최고치
        self._progress_mark = 0  # 마지막으로 진전이 있었을 때의 테스트 루프 이터레이션

    # ------------------------------------------------------------------
    # 이벤트 적용
    # ------------------------------------------------------------------

    @classmethod
    def from_events(cls, events: Iterable[Event], limits: RunLimits | None = None) -> RunState:
        """저장된 이벤트를 처음부터 적용해 상태를 다시 만든다 (리플레이)."""
        state = cls(limits)
        for event in events:
            state.apply(event)
        return state

    def bind(self, bus: EventBus) -> Callable[[], None]:
        """EventBus의 구독자가 된다. 구독을 끊는 함수를 돌려준다."""
        return bus.subscribe(self.apply)

    def apply(self, event: Event) -> None:
        """이벤트 하나를 상태에 반영한다. 상태를 바꾸는 유일한 방법이다."""
        handler = getattr(self, f"_on_{event.type}", None)
        if handler is not None:
            handler(event, event.data)
        self.last_seq = event.seq

    def _on_run_started(self, event: Event, data: dict[str, Any]) -> None:
        self.run_id = event.run_id
        self.mode = data.get("mode")

    def _on_phase_changed(self, event: Event, data: dict[str, Any]) -> None:
        self.phase = event.phase

    def _on_agent_switched(self, event: Event, data: dict[str, Any]) -> None:
        self.agent = event.agent

    def _on_project_analyzed(self, event: Event, data: dict[str, Any]) -> None:
        tree = data.get("tree") or {}
        self.tree = copy.deepcopy(tree)  # 이벤트 데이터와 상태가 같은 객체를 공유하지 않게 한다
        self.module_count = sum(
            1 for child in tree.get("children", []) if child.get("kind", "file") == "file"
        )

    def _on_budget_update(self, event: Event, data: dict[str, Any]) -> None:
        self.tokens_by_agent = dict(data.get("tokens_by_agent", self.tokens_by_agent))
        self.iterations_by_agent = dict(data.get("iterations_by_agent", self.iterations_by_agent))
        self.requests_today = int(data.get("requests_today", self.requests_today))

    def _on_llm_wait(self, event: Event, data: dict[str, Any]) -> None:
        self.llm_wait_sec += float(data.get("seconds", 0))

    def _on_coverage_update(self, event: Event, data: dict[str, Any]) -> None:
        if data.get("baseline"):  # 시작점은 현재 커버리지나 종료 조건에 섞지 않는다
            self.baseline_line = data.get("total_line")
            self.baseline_branch = data.get("total_branch")
            return
        if data.get("complete", True):
            self.tests_unmeasured = False
        self.line_coverage = data.get("total_line", self.line_coverage)
        self.branch_coverage = data.get("total_branch", self.branch_coverage)
        self.function_coverage = dict(data.get("functions", self.function_coverage))
        line = self.line_coverage
        if line is not None and self._best_line is not None and data.get("complete"):
            # 부분 실행을 합친 값은 부풀려질 수 있다. 전체 실행 값이 더 낮으면 그것이 실제 최고치다
            self._best_line = min(self._best_line, max(line, self._best_complete))
        if line is not None and data.get("complete", True):
            self._best_complete = max(self._best_complete, line)
        if line is not None and (self._best_line is None or line > self._best_line):
            self._best_line = line
            self._progress_mark = self.test_loop_iterations

    def _on_spec_submitted(self, event: Event, data: dict[str, Any]) -> None:
        self.spec_coverage = data.get("spec_coverage", self.spec_coverage)

    def _on_test_written(self, event: Event, data: dict[str, Any]) -> None:
        file = data["file"]
        kind = data.get("kind", "example")
        self.tests_unmeasured = True
        written: set[str] = set()
        for spec in data.get("tests", []):
            test_id = f"{file}::{spec['name']}"
            written.add(test_id)
            if spec.get("changed", True):
                self.reported_tests.discard(test_id)
            record = self.tests.get(test_id)
            if record is None:
                self.tests[test_id] = TestRecord(
                    test_id=test_id,
                    file=file,
                    name=spec["name"],
                    kind=kind,
                    target=spec.get("target"),
                    spec_ref=spec.get("spec_ref"),
                )
                self._mark_invalidated_ref(self.tests[test_id])
                continue
            if record.failing and spec.get("changed", True):
                record.fix_count += 1
                record.fix_allowed = False  # 수정 허가는 한 번 쓰면 끝난다
            record.kind = kind
            record.target = spec.get("target")
            record.spec_ref = spec.get("spec_ref")
            self._mark_invalidated_ref(record)
        # 파일 전체를 다시 쓴 것이므로, 이번 목록에 없는 같은 파일의 테스트는 지워진 것이다.
        # 실패 중인 스펙 연결 테스트를 지워 잠금을 피하는 것은 4.8 write_test_file이 막는다.
        for test_id in [t for t, r in self.tests.items() if r.file == file and t not in written]:
            del self.tests[test_id]
            self.reported_tests.discard(test_id)

    def _on_test_run(self, event: Event, data: dict[str, Any]) -> None:
        outcomes: dict[str, TestOutcome] | None = data.get("outcomes")
        if outcomes is None:
            outcomes = {failure["test"]: "failed" for failure in data.get("failures", [])}
        for test_id, outcome in outcomes.items():
            record = self.tests.get(test_id)
            if record is not None:
                record.outcome = outcome

    def _on_verdict(self, event: Event, data: dict[str, Any]) -> None:
        verdict = VerdictRecord(
            test=data["test"],
            spec_ref=data.get("spec_ref"),
            verdict=data["verdict"],
            reasoning=data.get("reasoning", ""),
        )
        self.verdicts.append(verdict)
        record = self.tests.get(verdict.test)
        if record is None:
            return
        record.verdicts.append(verdict.verdict)
        if verdict.verdict == "TEST_ERROR":
            record.fix_allowed = True
        elif verdict.verdict == "SUSPECTED_BUG":
            record.xfail_reason = "suspected_bug"
        elif verdict.verdict == "INCONCLUSIVE":
            record.xfail_reason = "inconclusive"
        # SPEC_ERROR는 뒤따르는 spec_invalidated 이벤트가 처리한다

    def _on_spec_invalidated(self, event: Event, data: dict[str, Any]) -> None:
        self.invalidated_specs[data["spec_ref"]] = data.get("reason", "")
        for record in self.tests.values():
            self._mark_invalidated_ref(record)

    def _mark_invalidated_ref(self, record: TestRecord) -> None:
        """무효화된 항목을 가리키면 xfail로, 유효한 항목으로 바꿔 가리키면 xfail을 푼다."""
        points_to_invalid = record.spec_ref in self.invalidated_specs
        if points_to_invalid and record.xfail_reason is None:
            record.xfail_reason = "spec_invalidated"
        elif not points_to_invalid and record.xfail_reason == "spec_invalidated":
            record.xfail_reason = None

    def _on_bug_reported(self, event: Event, data: dict[str, Any]) -> None:
        self.reported_tests.update(data.get("tests", []))
        for index, bug in enumerate(self.bugs):
            if bug.get("id") is not None and bug.get("id") == data.get("id"):
                self.bugs[index] = dict(data)  # 같은 버그의 보완은 새 진전이 아니다
                return
        self.bugs.append(dict(data))
        self._progress_mark = self.test_loop_iterations

    def _on_run_finished(self, event: Event, data: dict[str, Any]) -> None:
        self.finished_reason = data.get("reason")

    # ------------------------------------------------------------------
    # 조회
    # ------------------------------------------------------------------

    @property
    def total_tokens(self) -> int:
        """모든 에이전트의 토큰 합계."""
        return sum(self.tokens_by_agent.values())

    @property
    def test_loop_iterations(self) -> int:
        """커버리지 루프를 도는 에이전트(TestAgent, 단일 에이전트)의 이터레이션 합계."""
        return sum(self.iterations_by_agent.get(agent, 0) for agent in TEST_LOOP_AGENTS)

    @property
    def failing_spec_tests(self) -> set[str]:
        """실패 중인 스펙 연결 테스트. xfail 처리된 테스트는 빠진다 (R7.5 수정 잠금 대상)."""
        return {
            test_id
            for test_id, record in self.tests.items()
            if record.spec_linked and record.failing and record.xfail_reason is None
        }

    @property
    def unhandled_failures(self) -> list[str]:
        """실패했는데 고치지도, 버그로 보고하지도, xfail 처리하지도 않은 테스트 (R14.1)."""
        return sorted(
            test_id
            for test_id, record in self.tests.items()
            if record.failing and record.xfail_reason is None and test_id not in self.reported_tests
        )

    @property
    def inconclusive(self) -> list[VerdictRecord]:
        """ "확인 필요" 목록에 들어갈 판정 (R7.3)."""
        return [v for v in self.verdicts if v.verdict == "INCONCLUSIVE"]

    def modification_block_reason(self, test_id: str) -> str | None:
        """테스트를 다시 쓸 수 없는 이유. 쓸 수 있으면 None (R7.5)."""
        if test_id not in self.failing_spec_tests:
            return None
        if self.tests[test_id].fix_allowed:
            return None
        return (
            f"{test_id}는 실패 중인 스펙 연결 테스트라 TEST_ERROR 판정 없이 고칠 수 없다. "
            "먼저 request_verdict를 호출하라."
        )

    def repeated_failures(self, fixes: int = REPEATED_FAILURE_FIXES) -> list[str]:
        """`fixes`번 이상 고쳤는데도 실패 중인 테스트 (R7.7). Orchestrator가 xfail 처리한다."""
        return sorted(
            test_id
            for test_id, record in self.tests.items()
            if record.fix_count >= fixes and record.failing and record.xfail_reason is None
        )

    def budget_after(
        self, agent: AgentName, tokens: int, requests: int = 1, iterations: int = 1
    ) -> dict[str, Any]:
        """LLM 호출 한 번 뒤의 `budget_update` 데이터. 계산만 하고 상태는 바꾸지 않는다."""
        tokens_by_agent = dict(self.tokens_by_agent)
        iterations_by_agent = dict(self.iterations_by_agent)
        tokens_by_agent[agent] = tokens_by_agent.get(agent, 0) + tokens
        iterations_by_agent[agent] = iterations_by_agent.get(agent, 0) + iterations
        return {
            "tokens_by_agent": tokens_by_agent,
            "iterations_by_agent": iterations_by_agent,
            "requests_today": self.requests_today + requests,
        }

    def max_iterations_for(self, agent: AgentName) -> int | None:
        """에이전트의 런 전체 이터레이션 상한. Judge는 판정 루프마다 따로 제한하므로 None."""
        if agent == "spec":
            return self.limits.max_iter_spec_per_module * max(self.module_count, 1)
        if agent in TEST_LOOP_AGENTS:
            return self.limits.max_iter_test
        return None

    def should_stop(self, agent: AgentName) -> StopReason | None:
        """에이전트가 멈춰야 하는 이유. 계속해도 되면 None (R14.1, design §7)."""
        if self.finished_reason is not None:
            return self.finished_reason  # type: ignore[return-value]
        limits = self.limits
        if self.total_tokens >= limits.max_tokens_budget:
            return "token_budget"
        if (
            limits.daily_request_limit is not None
            and self.requests_today >= limits.daily_request_limit
        ):
            return "daily_quota"
        cap = self.max_iterations_for(agent)
        if cap is not None:
            used = (
                self.test_loop_iterations
                if agent in TEST_LOOP_AGENTS
                else self.iterations_by_agent.get(agent, 0)
            )
            if used >= cap:
                return "max_iterations"
        if agent in TEST_LOOP_AGENTS and self.phase == "TEST_LOOP":
            if self.line_coverage is not None and (
                self.line_coverage >= limits.target_line_coverage and not self.unhandled_failures
            ):
                return "coverage_target"
            if self.test_loop_iterations - self._progress_mark >= limits.no_progress_limit:
                return "no_progress"
        return None
