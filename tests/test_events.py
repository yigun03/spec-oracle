"""agent.events 테스트 (R11.1, R12.1, design §13)."""

import json
import threading
from pathlib import Path
from typing import get_args

import pytest

from agent.events import Event, EventBus, EventType, read_events


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        self.now += 0.5
        return self.now


@pytest.fixture
def log_path(tmp_path: Path) -> Path:
    return tmp_path / "runs" / "r1" / "events.jsonl"


@pytest.fixture
def bus(log_path: Path) -> EventBus:
    return EventBus("r1", log_path, clock=FakeClock())


# ---------------------------------------------------------------------------
# 이벤트 모델 (design §13)
# ---------------------------------------------------------------------------


@pytest.mark.req("R12.1")
def test_event_types_cover_design_table() -> None:
    design_types = {
        "run_started", "phase_changed", "agent_switched", "project_analyzed", "agent_thought",
        "tool_call", "tool_result", "docs_discovered", "spec_submitted", "requirement_status",
        "test_written", "test_run", "property_result", "coverage_update", "verdict_requested",
        "verdict", "spec_invalidated", "mutant_created", "mutant_result", "mutation_summary",
        "bug_reported", "budget_update", "llm_wait", "run_finished",
    }  # fmt: skip

    assert set(get_args(EventType)) == design_types


@pytest.mark.req("R12.1")
def test_emit_fills_common_fields(bus: EventBus) -> None:
    event = bus.emit("tool_call", {"name": "read_docs", "input": {}}, agent="spec", iteration=3)

    assert event.run_id == "r1"
    assert event.seq == 0
    assert event.ts == 1000.5
    assert event.type == "tool_call"
    assert event.agent == "spec"
    assert event.iteration == 3
    assert event.data == {"name": "read_docs", "input": {}}


# ---------------------------------------------------------------------------
# JSONL 기록 (R12.1)
# ---------------------------------------------------------------------------


@pytest.mark.req("R12.1")
def test_every_event_is_appended_as_one_json_line_with_timestamp(
    bus: EventBus, log_path: Path
) -> None:
    bus.emit("run_started", {"project_name": "shopcalc", "mode": "split", "config": {}})
    bus.emit("agent_thought", {"text": "discount.py부터 본다"}, agent="spec")

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["seq"] == 0 and first["ts"] == 1000.5 and first["type"] == "run_started"
    assert "discount.py부터 본다" in lines[1]  # 한글을 \\u 이스케이프하지 않는다


@pytest.mark.req("R12.1")
def test_log_file_exists_from_start(log_path: Path) -> None:
    EventBus("r1", log_path)

    assert log_path.exists()
    assert read_events(log_path) == []


@pytest.mark.req("R12.1")
def test_read_events_round_trip(bus: EventBus, log_path: Path) -> None:
    emitted = [
        bus.emit("phase_changed", {"from": None, "to": "SPEC"}),
        bus.emit("agent_switched", {"agent": "spec"}),
        bus.emit("verdict", {"verdict": "SUSPECTED_BUG", "evidence_quotes": ["10만 원 이상"]}),
    ]

    assert read_events(log_path) == emitted


@pytest.mark.req("R12.1")
def test_truncated_last_line_is_skipped(bus: EventBus, log_path: Path) -> None:
    bus.emit("run_started", {"project_name": "p", "mode": "split", "config": {}})
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write('{"run_id": "r1", "seq": 1, "ts"')  # 쓰는 도중 끊김

    assert [e.seq for e in read_events(log_path)] == [0]


@pytest.mark.req("R12.1")
def test_corrupted_middle_line_is_an_error(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True)
    good = Event(run_id="r1", seq=1, ts=1.0, type="llm_wait").model_dump_json()
    log_path.write_text(f"not json\n{good}\n", encoding="utf-8")

    with pytest.raises(ValueError, match=":1"):
        read_events(log_path)


@pytest.mark.req("R11.1")
def test_bus_without_log_path_still_notifies() -> None:
    received: list[Event] = []
    bus = EventBus("r1")
    bus.subscribe(received.append)

    bus.emit("llm_wait", {"seconds": 4, "reason": "rpm"})

    assert [e.type for e in received] == ["llm_wait"]


# ---------------------------------------------------------------------------
# 순서와 현재 단계·에이전트
# ---------------------------------------------------------------------------


@pytest.mark.req("R12.1")
def test_seq_increases_by_one_and_matches_file_order_across_threads(
    bus: EventBus, log_path: Path
) -> None:
    def worker(n: int) -> None:
        for i in range(50):
            bus.emit("agent_thought", {"text": f"{n}-{i}"})

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert [e.seq for e in read_events(log_path)] == list(range(200))


def test_phase_and_agent_follow_switch_events(bus: EventBus) -> None:
    bus.emit("phase_changed", {"from": "ANALYZE", "to": "TEST_LOOP"})
    bus.emit("agent_switched", {"agent": "test"})
    during = bus.emit("tool_call", {"name": "run_tests", "input": {}})
    judge = bus.emit("agent_thought", {"text": "판정"}, agent="judge")
    after = bus.emit("tool_call", {"name": "get_coverage", "input": {}})

    assert (during.phase, during.agent) == ("TEST_LOOP", "test")
    assert judge.agent == "judge"
    assert after.agent == "test"  # 명시한 agent는 현재 에이전트를 바꾸지 않는다


def test_invalid_event_is_rejected_without_side_effects(bus: EventBus, log_path: Path) -> None:
    bus.emit("agent_switched", {"agent": "test"})

    with pytest.raises(ValueError):
        bus.emit("agent_switched", {"agent": "hacker"})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        bus.emit("phase_changed", {"from": "SPEC", "to": "LUNCH"})
    with pytest.raises(ValueError):
        bus.emit("no_such_type", {})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        bus.emit("agent_thought", {"text": object()})

    assert bus.agent == "test"
    assert bus.phase is None
    ok = bus.emit("agent_thought", {"text": "계속"})
    assert ok.seq == 1  # 실패한 emit은 번호를 쓰지 않는다
    assert len(read_events(log_path)) == 2


# ---------------------------------------------------------------------------
# 구독자 (R11.1)
# ---------------------------------------------------------------------------


@pytest.mark.req("R11.1")
def test_subscribers_receive_events_in_order(bus: EventBus) -> None:
    first: list[int] = []
    second: list[int] = []
    bus.subscribe(lambda e: first.append(e.seq))
    bus.subscribe(lambda e: second.append(e.seq))

    for _ in range(3):
        bus.emit("agent_thought", {"text": "x"})

    assert first == second == [0, 1, 2]


@pytest.mark.req("R11.1")
def test_unsubscribe_stops_delivery(bus: EventBus) -> None:
    received: list[int] = []
    unsubscribe = bus.subscribe(lambda e: received.append(e.seq))

    bus.emit("agent_thought", {"text": "a"})
    unsubscribe()
    unsubscribe()  # 두 번 불러도 괜찮다
    bus.emit("agent_thought", {"text": "b"})

    assert received == [0]


@pytest.mark.req("R11.1")
def test_failing_subscriber_does_not_stop_run_or_other_subscribers(
    bus: EventBus, log_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    received: list[int] = []

    def broken(event: Event) -> None:
        raise RuntimeError("웹소켓 끊김")

    bus.subscribe(broken)
    bus.subscribe(lambda e: received.append(e.seq))

    event = bus.emit("agent_thought", {"text": "x"})

    assert event.seq == 0
    assert received == [0]
    assert bus.subscriber_errors == 1
    assert "웹소켓 끊김" in capsys.readouterr().err
    assert len(read_events(log_path)) == 1


def test_switch_events_follow_data_over_arguments(bus: EventBus) -> None:
    event = bus.emit("phase_changed", {"from": None, "to": "SPEC"}, phase="REPORT")
    switched = bus.emit("agent_switched", {"agent": "spec"}, agent="judge")

    assert event.phase == bus.phase == "SPEC"
    assert switched.agent == bus.agent == "spec"


@pytest.mark.req("R11.1")
def test_subscribers_receive_in_seq_order_across_threads(bus: EventBus) -> None:
    received: list[int] = []
    bus.subscribe(lambda e: received.append(e.seq))

    def worker() -> None:
        for _ in range(50):
            bus.emit("agent_thought", {"text": "x"})

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert received == list(range(200))


@pytest.mark.req("R11.1")
def test_subscriber_may_emit_from_callback(bus: EventBus) -> None:
    """콜백 안에서 다시 emit해도 교착 상태에 빠지지 않는다."""

    def echo(event: Event) -> None:
        if event.type == "tool_call":
            bus.emit("tool_result", {"name": "x", "ok": True, "summary": ""})

    bus.subscribe(echo)

    bus.emit("tool_call", {"name": "x", "input": {}})

    assert bus.emit("agent_thought", {"text": "done"}).seq == 2
