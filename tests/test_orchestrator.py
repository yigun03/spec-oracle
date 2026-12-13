"""agent.orchestrator 테스트 (tasks 3.7, R1.3, R1.4, R14). 가짜 LLM과 실제 pytest를 쓴다."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent.config import Settings
from agent.events import Event, read_events
from agent.llm import DailyRequestCounter, LLMError, ScriptedLLM, reply
from agent.orchestrator import Orchestrator, RunReport
from agent.sandbox import RunResult, Sandbox, SetupResult
from agent.state import RunState
from agent.tools.analyzer import analyze_project
from agent.tools.runner import BaselineRunner, find_existing_tests

SOURCE = '''\
def fee(total):
    """5만 원 이상이면 무료."""
    if total > 50000:
        return 0
    return 3000
'''
TEST = """\
from shop import fee


# so: kind=example target=shop.fee
def test_low():
    assert fee(100) == 3000
"""
WRITE = ("write_test_file", {"kind": "example", "filename": "test_fee.py", "content": TEST})
RUN = ("run_tests", {})
FINISH = reply("끝", ("finish", {"summary": "완료"}))


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.source = tmp_path / "target"
        self.source.mkdir()
        (self.source / "shop.py").write_text(SOURCE, encoding="utf-8")
        (self.source / "README.md").write_text("# 배송비\n", encoding="utf-8")
        (self.source / "BUGS.md").write_text("정답지\n", encoding="utf-8")
        self.runs = tmp_path / "runs"
        self.events: list[Event] = []
        self.counter = DailyRequestCounter(tmp_path / "usage.json")

    def orchestrator(self, *steps: Any, python: str | None = sys.executable, **values: Any):
        self.llm = ScriptedLLM(steps)
        settings = Settings(_env_file=None, **{"mode": "single", **values})
        return Orchestrator(
            settings,
            self.source,
            self.runs,
            lambda bus: self.llm,
            counter=self.counter,
            on_event=self.events.append,
            run_id="r1",
            python=python,
        )

    def run(self, *steps: Any, **values: Any) -> RunReport:
        return asyncio.run(self.orchestrator(*steps, **values).run())

    def phases(self) -> list[str]:
        return [e.data["to"] for e in self.events if e.type == "phase_changed"]

    def of(self, type: str) -> list[dict[str, Any]]:
        return [e.data for e in self.events if e.type == type]

    def check_closed(self) -> None:
        """어떻게 끝났든 지켜야 하는 것."""
        assert self.events[-1].type == "run_finished"
        assert [e.type for e in self.events].count("run_finished") == 1
        assert self.phases()[-2:] == ["REPORT", "DONE"]
        saved = json.loads((self.runs / "r1/report.json").read_text(encoding="utf-8"))
        assert saved == self.events[-1].data["report"]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


@pytest.mark.req("R14.2")
@pytest.mark.req("R17.1")
def test_full_single_run(env: Env) -> None:
    report = env.run(reply("쓰고 돌린다", WRITE, RUN), FINISH, target_line_coverage=0.9)
    assert env.phases() == ["SETUP", "ANALYZE", "TEST_LOOP", "REPORT", "DONE"]
    assert report.reason == "agent_finished" and report.error is None
    assert report.baseline_line == 0.0 and report.line_coverage == 0.75
    assert report.tests_by_kind == {"example": 1} and report.test_outcomes == {"passed": 1}
    assert report.iterations_by_agent == {"single": 2} and report.original_unchanged is True
    env.check_closed()
    # 문서는 알려주고, 어떤 함수부터 볼지는 정해 주지 않는다
    first = env.llm.requests[0].messages[0].text
    assert "README.md" in first and "shop.fee" not in first


@pytest.mark.req("R12.1")
def test_log_rebuilds_state_and_hides_private_paths(env: Env, tmp_path: Path) -> None:
    orchestrator = env.orchestrator(reply("쓰고 돌린다", WRITE, RUN), FINISH)
    asyncio.run(orchestrator.run())
    log = env.runs / "r1/events.jsonl"
    replayed = RunState.from_events(read_events(log), orchestrator.state.limits)
    assert vars(replayed) == vars(orchestrator.state)
    text = log.read_text(encoding="utf-8")
    assert str(tmp_path) not in text and "BUGS" not in text
    assert env.of("project_analyzed")[0]["tree"]["name"] == "target"


@pytest.mark.req("N5")
@pytest.mark.req("N6")
def test_llm_log_is_written_without_key(env: Env) -> None:
    env.run(FINISH, gemini_api_key="secret-key")
    assert "secret-key" not in (env.runs / "r1/events.jsonl").read_text(encoding="utf-8")
    log = (env.runs / "r1/llm_log.jsonl").read_text(encoding="utf-8")
    assert json.loads(log)["agent"] == "single" and "secret-key" not in log


@pytest.mark.req("R14.1")
def test_coverage_target_ends_run(env: Env) -> None:
    report = env.run(reply("쓰고 돌린다", WRITE, RUN), target_line_coverage=0.7)
    assert report.reason == "coverage_target" and len(env.llm.requests) == 1


@pytest.mark.req("R14.1")
def test_no_progress_ends_run(env: Env) -> None:
    look = reply("본다", ("analyze_project", {}))
    report = env.run(*[look] * 9, no_progress_limit=3)
    assert report.reason == "no_progress" and len(env.llm.requests) == 3


@pytest.mark.req("N7")
def test_requests_of_earlier_runs_count_toward_daily_limit(env: Env) -> None:
    for _ in range(3):
        env.counter.add()
    report = env.run(FINISH, llm_daily_request_limit=3)
    assert report.reason == "daily_quota" and env.llm.requests == []
    env.check_closed()


@pytest.mark.req("R1.3")
def test_setup_failure_stops_before_agent(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: Sandbox) -> SetupResult:
        return SetupResult(ok=False, failed_step="requirements", message=f"실패 {self.run_dir}/x")

    monkeypatch.setattr(Sandbox, "setup_venv", fail)
    report = env.run(FINISH, python=None)
    assert (report.reason, report.error) == ("setup_failed", "실패 x")
    assert env.llm.requests == [] and "TEST_LOOP" not in env.phases()
    assert env.events[-1].data["error"] == "실패 x"
    env.check_closed()


def test_project_without_functions_is_refused(env: Env) -> None:
    (env.source / "shop.py").write_text("def broken(:\n")
    report = env.run(FINISH)
    assert report.reason == "setup_failed" and "shop.py" in (report.error or "")


def test_llm_failure_is_recorded(env: Env) -> None:
    report = env.run(LLMError("키가 틀렸다"))
    assert (report.reason, report.error) == ("llm_error", "키가 틀렸다")
    env.check_closed()


def test_unexpected_error_still_finishes(env: Env) -> None:
    report = env.run(RuntimeError("버그"))
    assert (report.reason, report.error) == ("error", "RuntimeError: 버그")
    env.check_closed()


@pytest.mark.req("R14.1")
def test_cancel_kills_running_tests_and_reports_user_stop(env: Env) -> None:
    slow = TEST.replace("    assert", "    import time; time.sleep(60)\n    assert")
    write = (WRITE[0], {**WRITE[1], "content": slow})

    async def scenario() -> RunReport:
        task = asyncio.create_task(env.orchestrator(reply("느리다", write, RUN)).run())
        while not any(e.data.get("name") == "run_tests" for e in env.events):
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        task.cancel()
        return await task

    started = time.monotonic()
    report = asyncio.run(scenario())  # 남은 스레드까지 기다리므로 죽이지 못하면 오래 걸린다
    assert report.reason == "user_stop" and time.monotonic() - started < 20
    env.check_closed()


@pytest.mark.req("R13.1")
def test_changed_original_is_reported(env: Env) -> None:
    def tamper(request: Any) -> Any:
        (env.source / "shop.py").write_text("x = 1\n")
        return FINISH

    report = env.run(tamper)
    assert report.original_unchanged is False and report.original_changes == ["shop.py"]


def test_failed_final_run_keeps_last_value(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator = env.orchestrator(reply("쓰고 돌린다", WRITE, RUN), FINISH)

    async def broken() -> None:
        original = orchestrator.sandbox.run
        monkeypatch.setattr(
            orchestrator.sandbox,
            "run",
            lambda cmd, timeout, cwd=None: RunResult(cmd=[], returncode=None, error="시간 초과"),
        )
        await Orchestrator._final_run(orchestrator)
        monkeypatch.setattr(orchestrator.sandbox, "run", original)

    monkeypatch.setattr(orchestrator, "_final_run", broken)
    report = asyncio.run(orchestrator.run())
    assert report.line_coverage == 0.75 and "시간 초과" in report.notes[0]


TWO = "def f0(x):\n    x += 1\n    return x\n\n\ndef f1(x):\n    x += 2\n    return x\n"


def call_test(name: str) -> str:
    return f"from shop import {name}\n\n\n# so: kind=example target=shop.{name}\n" + (
        f"def test_{name}():\n    assert {name}(1)\n"
    )


def write_and_run(name: str) -> Any:
    write = (WRITE[0], {**WRITE[1], "content": call_test(name)})
    return reply(name, write, ("run_tests", {"paths": ["tests/generated/example/test_fee.py"]}))


@pytest.mark.req("R14.1")
def test_stale_partial_coverage_does_not_reach_target(env: Env) -> None:
    """파일을 다른 테스트로 덮어쓰면 앞선 테스트의 몫이 누적값에 남는다."""
    (env.source / "shop.py").write_text(TWO)
    report = env.run(write_and_run("f0"), write_and_run("f1"), FINISH)
    lines = [c["total_line"] for c in env.of("coverage_update") if not c.get("baseline")]
    assert lines[1] == 1.0  # 부풀려진 누적값
    assert report.reason == "agent_finished" and report.line_coverage == lines[2] < 0.8
    assert "전체를 다시 실행했다" in env.llm.requests[-1].messages[-1].text


@pytest.mark.req("R14.2")
def test_failed_confirmation_is_noted(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    (env.source / "shop.py").write_text(TWO)
    orchestrator = env.orchestrator(write_and_run("f0"), write_and_run("f1"), FINISH)

    async def fail() -> str:
        return "시간 초과"

    monkeypatch.setattr(orchestrator, "_run_all", fail)
    report = asyncio.run(orchestrator.run())
    assert report.reason == "coverage_target"
    assert any("확인하지 못했다: 시간 초과" in note for note in report.notes)


BOUNDARY = (
    TEST
    + """

# so: kind=example target=shop.fee
def test_boundary():
    assert fee(50000) == 0


# so: kind=example target=shop.fee
def test_high():
    assert fee(60000) == 0
"""
)
BOUNDARY_ID = "tests/generated/example/test_fee.py::test_boundary"


def report(*tests: str) -> tuple[str, dict[str, Any]]:
    return (
        "report_bug",
        {
            "location": "shop.fee",
            "expected": "0",
            "actual": "3000",
            "evidence": ["5만 원 이상이면 무료"],
            "repro": "fee(50000)",
            "tests": list(tests),
        },
    )


@pytest.mark.req("R14.1")
@pytest.mark.req("R10.1")
def test_target_waits_until_failure_is_reported(env: Env) -> None:
    """첫 실행에서 목표를 넘어도, 그 실행의 실패를 보고할 차례가 있다."""
    write = (WRITE[0], {**WRITE[1], "content": BOUNDARY})
    result = env.run(
        reply("쓰고 돌린다", write, RUN),
        reply("위치만 적는다", report()),
        reply("테스트도 적는다", report(BOUNDARY_ID)),
    )
    assert result.reason == "coverage_target" and len(env.llm.requests) == 3
    (bug,) = result.bugs
    assert bug["tests"] == [BOUNDARY_ID]
    output = env.llm.requests[2].messages[-1].tool_outputs[0].content
    assert output["data"]["unhandled_failures"] == [BOUNDARY_ID]


@pytest.mark.req("R14.1")
def test_target_is_reached_after_fixing_the_test(env: Env) -> None:
    wrong = BOUNDARY.replace("fee(50000) == 0", "fee(50000) == 1")
    right = BOUNDARY.replace("fee(50000) == 0", "fee(50000) == 3000")
    result = env.run(
        reply("쓴다", (WRITE[0], {**WRITE[1], "content": wrong}), RUN),
        reply("고치기만 한다", (WRITE[0], {**WRITE[1], "content": right})),
        reply("다시 돌린다", RUN),
    )
    assert result.reason == "coverage_target" and len(env.llm.requests) == 3


@pytest.mark.req("R14.1")
@pytest.mark.req("R14.2")
def test_renamed_failure_is_rerun_before_stopping(env: Env) -> None:
    """실패한 테스트의 이름을 바꿔 쓰고 실행하지 않아도, 끝내기 전에 돌려 본다."""
    renamed = BOUNDARY.replace("test_boundary", "test_edge")
    result = env.run(
        reply("쓴다", (WRITE[0], {**WRITE[1], "content": BOUNDARY}), RUN),
        reply("이름만 바꾼다", (WRITE[0], {**WRITE[1], "content": renamed})),
        reply("보고한다", report(BOUNDARY_ID.replace("test_boundary", "test_edge"))),
    )
    assert result.reason == "coverage_target" and len(result.bugs) == 1
    assert "test_edge" in env.llm.requests[2].messages[-1].text


@pytest.mark.req("R14.1")
def test_deleting_failure_is_measured_again(env: Env) -> None:
    result = env.run(
        reply("쓴다", (WRITE[0], {**WRITE[1], "content": BOUNDARY}), RUN),
        reply("실패한 것을 지운다", WRITE),
        FINISH,
    )
    assert (result.reason, result.line_coverage) == ("agent_finished", 0.75)


@pytest.mark.req("R14.1")
def test_ignored_failure_still_ends_by_no_progress(env: Env) -> None:
    write = (WRITE[0], {**WRITE[1], "content": BOUNDARY})
    look = reply("본다", ("get_coverage", {}))
    result = env.run(reply("쓴다", write, RUN), *[look] * 9, no_progress_limit=3)
    assert result.reason == "no_progress" and len(env.llm.requests) == 4


@pytest.mark.req("R1.4")
def test_generated_tests_of_earlier_runs_are_left_out(env: Env) -> None:
    (env.source / "tests/generated/example").mkdir(parents=True)
    (env.source / "tests/generated/example/test_old.py").write_text(
        "from shop import fee\n\ndef test_all():\n    fee(1)\n    fee(99999)\n"
    )
    report = env.run(reply("쓰고 돌린다", WRITE, RUN), FINISH, target_line_coverage=0.9)
    assert report.reason == "agent_finished" and report.line_coverage == 0.75
    assert report.original_unchanged is True and "tests/generated" in report.notes[0]


def test_unwritable_report_still_finishes(env: Env) -> None:
    orchestrator = env.orchestrator(FINISH)
    (env.runs / "r1/report.json").mkdir()
    report = asyncio.run(orchestrator.run())
    assert env.events[-1].type == "run_finished" and "report.json" in report.notes[0]


@pytest.mark.req("R12.1")
def test_temp_paths_do_not_reveal_user(env: Env) -> None:
    content = TEST.replace("test_low()", "test_low(tmp_path)").replace(
        "fee(100) == 3000", "str(tmp_path) == ''"
    )
    env.run(reply("쓴다", (WRITE[0], {**WRITE[1], "content": content}), RUN), FINISH)
    message = env.of("test_run")[0]["failures"][0]["message"]
    assert "reports/tmp/test_low0" in message and "pytest-of" not in message


def test_split_mode_is_refused_before_copying(env: Env) -> None:
    with pytest.raises(ValueError, match="분리 모드"):
        env.orchestrator(FINISH, mode="split")
    assert not env.runs.exists()


# -- 기준 커버리지 (R1.4) ---------------------------------------------------------


def add_existing_tests(source: Path) -> None:
    (source / "tests").mkdir()
    (source / "tests/helpers.py").write_text("HIGH = 60000\n")
    (source / "tests/test_old.py").write_text(
        "from helpers import HIGH\nfrom shop import fee\n\n"
        "def test_high(): assert fee(HIGH) == 0\n\ndef test_low(): assert fee(1) == 3000\n"
    )
    (source / "old_test.py").write_text("def test_wrong(): assert False\n")


@pytest.mark.req("R1.4")
def test_baseline_is_recorded_but_not_current_coverage(env: Env) -> None:
    add_existing_tests(env.source)
    report = env.run(reply("쓰고 돌린다", WRITE, RUN), FINISH, target_line_coverage=0.9)
    baseline = env.of("coverage_update")[0]
    assert baseline["baseline"] is True
    assert (baseline["tests"], baseline["failed"], baseline["total_line"]) == (3, 1, 1.0)
    # 기존 테스트가 목표를 넘었어도 에이전트는 시작하고, 종료 값은 생성한 테스트만으로 잰다
    assert (report.baseline_line, report.line_coverage) == (1.0, 0.75)
    assert report.reason == "agent_finished" and report.notes == []
    assert "기존 테스트 3개" in env.llm.requests[0].messages[0].text


@pytest.mark.req("R1.4")
def test_broken_baseline_does_not_stop_run(env: Env) -> None:
    (env.source / "conftest.py").write_text("raise RuntimeError('못 읽는다')\n")
    (env.source / "test_old.py").write_text("def test_a(): pass\n")
    report = env.run(FINISH)
    assert report.reason == "agent_finished" and report.baseline_line is None
    assert "기존 테스트" in report.notes[0]


def test_existing_tests_exclude_generated_and_hidden(env: Env) -> None:
    add_existing_tests(env.source)
    for folder in ("tests/generated/example", ".tox"):
        (env.source / folder).mkdir(parents=True)
        (env.source / folder / "test_x.py").write_text("")
    assert find_existing_tests(env.source) == ["old_test.py", "tests/test_old.py"]


def test_baseline_files_do_not_mix_with_generated_runs(env: Env) -> None:
    add_existing_tests(env.source)
    sandbox = Sandbox.create(env.source, env.runs, "r2")
    baseline = BaselineRunner(sandbox, python=sys.executable)
    assert baseline.measure(analyze_project(sandbox.workspace)).coverage is not None
    assert not (sandbox.run_dir / "reports/coverage.db").exists()


# -- 중지 -----------------------------------------------------------------------


@pytest.mark.req("R13.2")
def test_terminated_sandbox_kills_and_refuses(env: Env) -> None:
    sandbox = Sandbox.create(env.source, env.runs, "r3")
    results: list[RunResult] = []
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    thread = threading.Thread(target=lambda: results.append(sandbox.run(command, 60)))
    thread.start()
    while not sandbox._running:
        time.sleep(0.01)
    sandbox.terminate()
    thread.join(10)
    assert results and not results[0].ok
    assert sandbox.run([sys.executable, "-V"], 5).error == "런이 중지됐다"
