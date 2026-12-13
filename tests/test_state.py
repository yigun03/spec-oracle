"""agent.state 테스트 (tasks 3.2, design §7 "RunState")."""

from pathlib import Path

import pytest

from agent.config import Settings
from agent.events import EventBus, read_events
from agent.state import RunLimits, RunState

T1 = "tests/generated/example/test_discount.py::test_boundary"
T2 = "tests/generated/example/test_discount.py::test_rounding"
FILE = "tests/generated/example/test_discount.py"


def make(limits: RunLimits | None = None, log: Path | None = None) -> tuple[EventBus, RunState]:
    bus = EventBus("run-1", log)
    state = RunState(limits)
    state.bind(bus)
    return bus, state


def write(bus: EventBus, *tests: dict, file: str = FILE, kind: str = "example") -> None:
    bus.emit("test_written", {"file": file, "kind": kind, "tests": list(tests)})


def spec_test(name: str, ref: str = "discount.apply_discount#E1", **extra: object) -> dict:
    return {"name": name, "target": "shop.discount.apply_discount", "spec_ref": ref, **extra}


def run(bus: EventBus, **outcomes: str) -> None:
    bus.emit("test_run", {"outcomes": {f"{FILE}::{k}": v for k, v in outcomes.items()}})


def tick(bus: EventBus, state: RunState, agent: str = "test", n: int = 1) -> None:
    """LLM 호출 n번 (루프가 할 일과 같은 방식으로 budget_update를 낸다)."""
    for _ in range(n):
        bus.emit("budget_update", state.budget_after(agent, tokens=100))


# ---------------------------------------------------------------------------
# 이벤트로만 바뀐다 / 리플레이
# ---------------------------------------------------------------------------


@pytest.mark.req("R12.2")
def test_replaying_the_log_rebuilds_the_same_state(tmp_path: Path) -> None:
    log = tmp_path / "events.jsonl"
    bus, live = make(log=log)
    bus.emit("run_started", {"mode": "split"})
    bus.emit("phase_changed", {"from": "SETUP", "to": "TEST_LOOP"})
    bus.emit("agent_switched", {"agent": "test"})
    tick(bus, live, n=2)
    write(bus, spec_test("test_boundary"), spec_test("test_rounding", "x#E2"))
    run(bus, test_boundary="failed", test_rounding="passed")
    bus.emit("coverage_update", {"total_line": 0.42, "total_branch": 0.3, "functions": {}})
    bus.emit("verdict", {"test": T1, "spec_ref": "x#E1", "verdict": "SUSPECTED_BUG"})
    bus.emit("bug_reported", {"id": "SO-BUG-001", "location": "discount.py:12"})

    replayed = RunState.from_events(read_events(log))

    assert replayed.last_seq == live.last_seq
    for attr in [
        "run_id",
        "mode",
        "phase",
        "agent",
        "tokens_by_agent",
        "iterations_by_agent",
        "requests_today",
        "line_coverage",
        "bugs",
        "verdicts",
        "failing_spec_tests",
    ]:
        assert getattr(replayed, attr) == getattr(live, attr), attr
    assert replayed.tests == live.tests


def test_state_has_no_public_mutators_besides_apply() -> None:
    """설계 원칙 5: 상태를 바꾸는 공개 메서드는 apply(와 구독용 bind)뿐이다."""
    public_methods = {
        name
        for name in dir(RunState)
        if not name.startswith("_") and callable(getattr(RunState, name))
    }

    assert public_methods == {
        "apply",
        "bind",
        "from_events",
        "budget_after",
        "max_iterations_for",
        "modification_block_reason",
        "repeated_failures",
        "should_stop",
    }


def test_budget_after_only_computes() -> None:
    bus, state = make()
    tick(bus, state, "spec")
    before = (dict(state.tokens_by_agent), dict(state.iterations_by_agent), state.requests_today)

    payload = state.budget_after("test", tokens=250)

    assert payload == {
        "tokens_by_agent": {"spec": 100, "test": 250},
        "iterations_by_agent": {"spec": 1, "test": 1},
        "requests_today": 2,
    }
    assert (state.tokens_by_agent, state.iterations_by_agent, state.requests_today) == before


def test_tracks_phase_agent_and_module_count() -> None:
    bus, state = make()
    bus.emit("phase_changed", {"from": "SETUP", "to": "ANALYZE"})
    bus.emit(
        "project_analyzed",
        {"tree": {"kind": "project", "children": [{"kind": "file"}, {"kind": "file"}]}},
    )
    bus.emit("agent_switched", {"agent": "spec"})

    assert state.phase == "ANALYZE"
    assert state.agent == "spec"
    assert state.module_count == 2


# ---------------------------------------------------------------------------
# 테스트 레지스트리, 수정 잠금, 반복 실패
# ---------------------------------------------------------------------------


def test_registers_tests_with_node_ids_and_updates_outcomes() -> None:
    bus, state = make()
    write(bus, spec_test("test_boundary"), spec_test("test_rounding"))
    run(bus, test_boundary="failed")

    assert set(state.tests) == {T1, T2}
    assert state.tests[T1].outcome == "failed"
    assert state.tests[T2].outcome is None  # 실행되지 않은 테스트는 그대로


def test_falls_back_to_failures_when_outcomes_missing() -> None:
    bus, state = make()
    write(bus, spec_test("test_boundary"))
    bus.emit("test_run", {"passed": 0, "failed": 1, "failures": [{"test": T1, "kind": "example"}]})

    assert state.tests[T1].failing


@pytest.mark.req("R7.5")
def test_failing_spec_test_is_locked_until_test_error_verdict() -> None:
    bus, state = make()
    write(bus, spec_test("test_boundary"))
    run(bus, test_boundary="failed")

    assert state.failing_spec_tests == {T1}
    reason = state.modification_block_reason(T1)
    assert reason is not None and "request_verdict" in reason

    bus.emit("verdict", {"test": T1, "spec_ref": "x#E1", "verdict": "TEST_ERROR"})
    assert state.modification_block_reason(T1) is None

    # 허가는 한 번만 쓴다: 고쳤는데 또 실패하면 다시 판정이 필요하다
    write(bus, spec_test("test_boundary"))
    run(bus, test_boundary="failed")
    assert state.modification_block_reason(T1) is not None


@pytest.mark.req("R7.6")
def test_characterization_and_passing_tests_are_not_locked() -> None:
    bus, state = make()
    write(
        bus,
        {"name": "test_current_behavior", "target": "shop.x"},
        file="tests/generated/characterization/test_x.py",
        kind="characterization",
    )
    write(bus, spec_test("test_boundary"))
    bus.emit(
        "test_run",
        {
            "outcomes": {
                "tests/generated/characterization/test_x.py::test_current_behavior": "failed",
                T1: "passed",
            }
        },
    )

    assert state.failing_spec_tests == set()
    assert state.modification_block_reason(T1) is None


@pytest.mark.parametrize(
    ("verdict", "reason"),
    [("SUSPECTED_BUG", "suspected_bug"), ("INCONCLUSIVE", "inconclusive")],
)
@pytest.mark.req("R7.3")
def test_bug_and_inconclusive_verdicts_xfail_the_test(verdict: str, reason: str) -> None:
    bus, state = make()
    write(bus, spec_test("test_boundary"))
    run(bus, test_boundary="failed")
    bus.emit("verdict", {"test": T1, "spec_ref": "x#E1", "verdict": verdict})

    assert state.tests[T1].xfail_reason == reason
    assert state.failing_spec_tests == set()
    assert [v.verdict for v in state.inconclusive] == (
        ["INCONCLUSIVE"] if verdict == "INCONCLUSIVE" else []
    )


@pytest.mark.req("R7.3")
def test_spec_invalidation_xfails_referencing_tests() -> None:
    bus, state = make()
    write(bus, spec_test("test_boundary", "x#E1"), spec_test("test_rounding", "x#E2"))
    run(bus, test_boundary="failed", test_rounding="failed")
    bus.emit("verdict", {"test": T1, "spec_ref": "x#E1", "verdict": "SPEC_ERROR"})
    bus.emit("spec_invalidated", {"spec_ref": "x#E1", "reason": "문서 오해"})

    assert state.invalidated_specs == {"x#E1": "문서 오해"}
    assert state.tests[T1].xfail_reason == "spec_invalidated"
    assert state.failing_spec_tests == {T2}


@pytest.mark.req("R7.3")
def test_tests_written_after_invalidation_are_xfailed_too() -> None:
    bus, state = make()
    bus.emit("spec_invalidated", {"spec_ref": "x#E1", "reason": "문서 오해"})
    write(bus, spec_test("test_boundary", "x#E1"), spec_test("test_rounding", "x#E2"))
    run(bus, test_boundary="failed", test_rounding="failed")

    assert state.tests[T1].xfail_reason == "spec_invalidated"
    assert state.failing_spec_tests == {T2}

    # 유효한 항목으로 바꿔 가리키면 다시 수정 잠금 대상이다
    write(bus, spec_test("test_boundary", "x#E3"), spec_test("test_rounding", "x#E2"))
    assert state.tests[T1].xfail_reason is None
    assert state.failing_spec_tests == {T1, T2}


def test_class_based_tests_use_class_in_node_id() -> None:
    bus, state = make()
    write(bus, spec_test("TestDiscount::test_boundary"))

    assert set(state.tests) == {f"{FILE}::TestDiscount::test_boundary"}


@pytest.mark.req("R7.7")
def test_counts_fixes_only_for_failing_tests_that_changed() -> None:
    bus, state = make()
    write(bus, spec_test("test_boundary"), spec_test("test_rounding"))
    run(bus, test_boundary="failed", test_rounding="passed")

    # test_rounding만 고치면서 같은 파일을 다시 씀: 통과 중인 테스트, 안 바뀐 테스트는 세지 않는다
    write(bus, spec_test("test_boundary", changed=False), spec_test("test_rounding"))
    assert state.tests[T1].fix_count == 0
    assert state.tests[T2].fix_count == 0

    for _ in range(3):
        write(bus, spec_test("test_boundary"), spec_test("test_rounding", changed=False))
        run(bus, test_boundary="failed")

    assert state.tests[T1].fix_count == 3
    assert state.repeated_failures() == [T1]

    run(bus, test_boundary="passed")
    assert state.repeated_failures() == []


def test_rewriting_a_file_drops_tests_that_disappeared() -> None:
    bus, state = make()
    write(bus, spec_test("test_boundary"), spec_test("test_rounding"))
    write(bus, spec_test("test_boundary"))

    assert set(state.tests) == {T1}


# ---------------------------------------------------------------------------
# 종료 조건 (R14.1)
# ---------------------------------------------------------------------------


def in_test_loop(limits: RunLimits | None = None) -> tuple[EventBus, RunState]:
    bus, state = make(limits)
    bus.emit("phase_changed", {"from": "SPEC", "to": "TEST_LOOP"})
    bus.emit("agent_switched", {"agent": "test"})
    return bus, state


@pytest.mark.req("R14.1")
def test_keeps_going_when_no_limit_is_hit() -> None:
    bus, state = in_test_loop()
    tick(bus, state)
    bus.emit("coverage_update", {"total_line": 0.1})

    assert state.should_stop("test") is None


@pytest.mark.req("R14.1")
def test_stops_at_coverage_target_only_in_test_loop() -> None:
    bus, state = in_test_loop(RunLimits(target_line_coverage=0.8))
    bus.emit("coverage_update", {"total_line": 0.81})

    assert state.should_stop("test") == "coverage_target"
    assert state.should_stop("judge") is None  # Judge에는 해당하지 않는다

    bus.emit("phase_changed", {"from": "TEST_LOOP", "to": "HARDEN"})
    assert state.should_stop("test") is None  # HARDEN은 커버리지가 아니라 생존 뮤턴트가 목표다


@pytest.mark.req("R14.1")
def test_stops_at_max_iterations_per_agent() -> None:
    bus, state = in_test_loop(RunLimits(max_iter_test=3, max_iter_spec_per_module=2))
    bus.emit("project_analyzed", {"tree": {"children": [{"kind": "file"}] * 3}})
    tick(bus, state, "spec", n=5)
    assert state.should_stop("spec") is None  # 2 × 3 모듈 = 6
    tick(bus, state, "spec")
    assert state.should_stop("spec") == "max_iterations"

    tick(bus, state, "test", n=2)
    bus.emit("coverage_update", {"total_line": 0.5})  # no_progress가 먼저 걸리지 않게
    assert state.should_stop("test") is None
    tick(bus, state, "test")
    assert state.should_stop("test") == "max_iterations"
    assert state.should_stop("judge") is None


@pytest.mark.req("R14.1")
def test_stops_when_token_budget_or_daily_quota_runs_out() -> None:
    bus, state = in_test_loop(RunLimits(max_tokens_budget=250))
    tick(bus, state, "spec", n=2)
    assert state.should_stop("judge") is None
    tick(bus, state, "judge")
    assert state.should_stop("judge") == "token_budget"

    bus, state = in_test_loop(RunLimits(daily_request_limit=2))
    tick(bus, state, "spec", n=2)
    assert state.should_stop("test") == "daily_quota"


@pytest.mark.req("R14.1")
def test_stops_after_iterations_without_progress() -> None:
    bus, state = in_test_loop(RunLimits(no_progress_limit=3))
    bus.emit("coverage_update", {"total_line": 0.30})
    tick(bus, state, n=2)
    bus.emit("coverage_update", {"total_line": 0.30})  # 변화 없음
    assert state.should_stop("test") is None
    tick(bus, state)
    assert state.should_stop("test") == "no_progress"

    bus.emit("bug_reported", {"id": "SO-BUG-001"})  # 버그 발견은 진전이다
    assert state.should_stop("test") is None
    tick(bus, state, n=2)
    bus.emit("coverage_update", {"total_line": 0.35})  # 커버리지 상승도 진전이다
    tick(bus, state, n=2)
    assert state.should_stop("test") is None


@pytest.mark.req("R14.2")
def test_finished_run_reports_its_reason_to_every_agent() -> None:
    bus, state = in_test_loop()
    bus.emit("run_finished", {"reason": "user_stop"})

    assert state.should_stop("test") == "user_stop"
    assert state.should_stop("spec") == "user_stop"


def test_limits_come_from_settings() -> None:
    settings = Settings(_env_file=None, SO_MAX_ITER_TEST=12, SO_LLM_DAILY_REQUEST_LIMIT=50)

    limits = RunLimits.from_settings(settings)

    assert limits.max_iter_test == 12
    assert limits.daily_request_limit == 50
    assert limits.target_line_coverage == settings.target_line_coverage


@pytest.mark.req("R14.1")
def test_inflated_partial_coverage_does_not_hide_progress() -> None:
    """부분 실행으로 부풀려진 값 뒤에 전체 값이 나오면, 이후 개선은 그 값과 비교한다."""
    bus, state = EventBus("r"), RunState(RunLimits(no_progress_limit=2, target_line_coverage=1.0))
    state.bind(bus)
    bus.emit("phase_changed", {"to": "TEST_LOOP"})
    steps = [(0.5, True), (0.9, False), (0.5, True), (0.6, True), (0.6, True)]
    for line, complete in steps:
        bus.emit("budget_update", state.budget_after("single", 1))
        bus.emit("coverage_update", {"total_line": line, "complete": complete})
    assert state.should_stop("single") is None
    bus.emit("budget_update", state.budget_after("single", 1))
    assert state.should_stop("single") == "no_progress"


@pytest.mark.req("R14.1")
@pytest.mark.parametrize("verdict", ["SUSPECTED_BUG", "INCONCLUSIVE", "TEST_ERROR"])
def test_verdicts_decide_whether_failure_is_handled(verdict: str) -> None:
    """분리 모드: xfail이 되는 판정은 처리한 것이고, TEST_ERROR는 고칠 때까지 남는다."""
    bus, state = EventBus("r"), RunState()
    state.bind(bus)
    bus.emit("phase_changed", {"to": "TEST_LOOP"})
    tests = [{"name": "a", "target": "m.f", "spec_ref": "m.f#E1"}]
    bus.emit("test_written", {"file": "t.py", "kind": "example", "tests": tests})
    bus.emit("test_run", {"outcomes": {"t.py::a": "failed"}})
    bus.emit("coverage_update", {"total_line": 1.0})
    assert state.should_stop("test") is None
    bus.emit("verdict", {"test": "t.py::a", "spec_ref": "m.f#E1", "verdict": verdict})
    expected = None if verdict == "TEST_ERROR" else "coverage_target"
    assert state.should_stop("test") == expected


@pytest.mark.req("R14.1")
def test_updating_a_bug_is_not_progress() -> None:
    bus, state = EventBus("r"), RunState(RunLimits(no_progress_limit=2))
    state.bind(bus)
    bus.emit("phase_changed", {"to": "TEST_LOOP"})
    for tests in ([], ["t.py::a"]):
        bus.emit("bug_reported", {"id": "SO-BUG-001", "tests": tests})
        bus.emit("budget_update", state.budget_after("single", 1))
    assert state.bugs == [{"id": "SO-BUG-001", "tests": ["t.py::a"]}]
    assert state.should_stop("single") == "no_progress"
