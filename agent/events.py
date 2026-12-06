"""이벤트 모델, EventBus, JSONL 런 로그 (tasks 3.1, R11.1, R12.1). 스키마는 design §13이다.

모든 상태 변화는 `EventBus.emit()`을 거친다 (CLAUDE.md 설계 원칙 5). 이벤트는 `events.jsonl`에
한 줄씩 쌓이고, 구독자(WebSocket 중계 등)에게 바로 전달된다. 리플레이는 이 파일을 다시 흘려보낸다.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

AgentName = Literal["spec", "test", "judge", "single"]
Phase = Literal["SETUP", "ANALYZE", "SPEC", "TEST_LOOP", "MUTATION", "HARDEN", "REPORT", "DONE"]
EventType = Literal[
    "run_started",
    "phase_changed",
    "agent_switched",
    "project_analyzed",
    "agent_thought",
    "tool_call",
    "tool_result",
    "docs_discovered",
    "spec_submitted",
    "requirement_status",
    "test_written",
    "test_run",
    "property_result",
    "coverage_update",
    "verdict_requested",
    "verdict",
    "spec_invalidated",
    "mutant_created",
    "mutant_result",
    "mutation_summary",
    "bug_reported",
    "budget_update",
    "llm_wait",
    "run_finished",
]


class Event(BaseModel):
    """이벤트 하나. 공통 필드는 design §13, `data`는 종류별 내용이다."""

    run_id: str
    seq: int  # 런 안에서 0부터 1씩 증가
    ts: float  # 유닉스 시각(초)
    type: EventType
    phase: Phase | None = None
    agent: AgentName | None = None
    iteration: int | None = None
    data: dict[str, Any] = {}


Subscriber = Callable[[Event], None]


class EventBus:
    """이벤트를 발행해 JSONL에 기록하고 구독자에게 전달한다.

    `phase`와 `agent`를 생략하면 마지막 `phase_changed`·`agent_switched` 이벤트의 값을 쓴다.
    여러 스레드에서 불러도 `seq` 순서, 파일 줄 순서, 구독자가 받는 순서가 같다.
    """

    def __init__(
        self,
        run_id: str,
        log_path: str | Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.run_id = run_id
        self.log_path = Path(log_path) if log_path is not None else None
        self.phase: Phase | None = None
        self.agent: AgentName | None = None
        self._clock = clock
        self._seq = 0
        # 재진입 가능 잠금: 구독자가 콜백 안에서 다시 emit해도 막히지 않는다
        self._lock = threading.RLock()
        self._subscribers: list[Subscriber] = []
        self.subscriber_errors = 0
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.log_path.touch()

    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        """구독자를 등록하고, 구독을 끊는 함수를 돌려준다."""
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    def emit(
        self,
        type: EventType,
        data: Mapping[str, Any] | None = None,
        *,
        agent: AgentName | None = None,
        phase: Phase | None = None,
        iteration: int | None = None,
    ) -> Event:
        """이벤트를 만들어 기록하고 구독자에게 보낸다.

        `data`가 JSON으로 바꿀 수 없거나 종류·에이전트·단계 이름이 틀리면 ValueError를 던진다.
        이는 호출 코드의 실수이므로 기록 전에 바로 드러낸다.
        """
        with self._lock:
            data = dict(data or {})
            # 전환 이벤트는 data의 값을 따른다. 그 밖의 이벤트는 인자 → 현재 값 순서다
            if type == "phase_changed":
                phase = data.get("to", self.phase)
            if type == "agent_switched":
                agent = data.get("agent", self.agent)
            try:
                event = Event(
                    run_id=self.run_id,
                    seq=self._seq,
                    ts=self._clock(),
                    type=type,
                    phase=phase or self.phase,
                    agent=agent or self.agent,
                    iteration=iteration,
                    data=data,
                )
                line = event.model_dump_json()
            except (ValidationError, ValueError, TypeError) as exc:
                raise ValueError(f"잘못된 이벤트 {type!r}: {exc}") from exc
            # 검증을 통과한 뒤에만 현재 단계·에이전트를 바꾼다
            if type == "phase_changed":
                self.phase = event.phase
            if type == "agent_switched":
                self.agent = event.agent
            self._seq += 1
            if self.log_path is not None:
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            # 잠금 안에서 전달해 구독자도 seq 순서대로 받는다.
            # 구독자는 빨리 끝나야 한다 (WebSocket 쪽은 큐에 넣기만 한다, 7.2)
            for callback in list(self._subscribers):
                try:
                    callback(event)
                except Exception as exc:  # 구독자 하나의 실패가 런을 멈추면 안 된다
                    self.subscriber_errors += 1
                    print(f"[EventBus] 구독자 오류: {exc!r}", file=sys.stderr)
        return event


def iter_events(path: str | Path) -> Iterator[Event]:
    """JSONL 런 로그를 순서대로 읽는다.

    프로세스가 쓰는 도중 끊겨 마지막 줄이 잘렸으면 그 줄만 건너뛴다. 중간 줄이 깨졌으면 ValueError.
    """
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            yield Event.model_validate_json(line)
        except ValidationError as exc:
            if number == len(lines):
                return
            raise ValueError(f"{path}:{number} 이벤트를 읽을 수 없다: {exc}") from exc


def read_events(path: str | Path) -> list[Event]:
    """JSONL 런 로그 전체를 읽는다 (리플레이, 리포트용)."""
    return list(iter_events(path))
