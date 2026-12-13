"""역할 공통 에이전트 루프 (tasks 3.5, R14, R16). design §3, §7.

무엇을 할지는 LLM이 정한다. 루프는 도구를 실행해 결과를 돌려주고, 예산과 종료 조건만 지킨다.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from agent.events import EventBus
from agent.llm import DailyQuotaError, LLMClient, LLMError, LLMResponse, Message, ToolOutput
from agent.roles import AgentRole
from agent.state import RunState, StopReason
from agent.tools.registry import ToolRegistry, ToolResult

# 커버리지를 다시 재어 상태를 갱신하고, 목표에 못 미쳤을 때 에이전트에게 알릴 말을 돌려준다
ConfirmTarget = Callable[[], Awaitable[str]]
EndedBy = Literal["terminal", "stopped", "idle", "iteration_cap", "llm_error"]

COMPACT_CHARS = 60_000
KEEP_RECENT_RESULTS = 4  # 압축할 때 그대로 두는 최근 도구 결과 차례 수
MAX_LISTED_TESTS = 10
SAY_WHY = "도구를 부르기 전에 무엇을 왜 하는지 한두 문장으로 먼저 말하라."


@dataclass(frozen=True)
class AgentOutcome:
    """루프가 끝난 이유와 결과."""

    ended_by: EndedBy
    result: ToolResult | None = None  # 루프를 끝낸 도구의 결과
    stop_reason: StopReason | None = None  # ended_by가 "stopped"일 때
    error: str | None = None  # ended_by가 "llm_error"일 때
    iterations: int = 0


class AgentLoop:
    """LLM 호출 → 도구 실행을 반복한다."""

    def __init__(
        self,
        role: AgentRole,
        state: RunState,
        tools: ToolRegistry,
        bus: EventBus,
        llm: LLMClient,
        compact_chars: int = COMPACT_CHARS,
        confirm_target: ConfirmTarget | None = None,
    ) -> None:
        self.role = role
        self.state = state
        self.tools = tools
        self.bus = bus
        self.llm = llm
        self.compact_chars = compact_chars
        self.confirm_target = confirm_target

    async def run(self, initial_message: str) -> AgentOutcome:
        """끝날 때까지 돌고 이유를 돌려준다."""
        name = self.role.name
        self.bus.emit("agent_switched", {"agent": name})
        schemas = self.tools.schemas_for(name)
        messages = [Message(role="user", text=initial_message)]
        done = 0
        while True:
            reason = self.state.should_stop(name)
            if reason == "coverage_target" and self.confirm_target is not None:
                note = await self.confirm_target()
                reason = self.state.should_stop(name)
                if reason is None and note:
                    messages[-1].text = f"{messages[-1].text}\n{note}".strip()
            if reason is not None:
                return AgentOutcome("stopped", stop_reason=reason, iterations=done)
            if self.role.max_iterations is not None and done >= self.role.max_iterations:
                return AgentOutcome("iteration_cap", iterations=done)
            try:
                response = await self.llm.create(
                    role=name, system=self.role.system_prompt, tools=schemas, messages=messages
                )
            except LLMError as exc:
                self._count_failed(exc)
                if isinstance(exc, DailyQuotaError):
                    return AgentOutcome("stopped", stop_reason="daily_quota", iterations=done)
                return AgentOutcome("llm_error", error=str(exc), iterations=done)
            done += 1
            iteration = self._count(response)
            message = response.message
            messages.append(message)
            if message.text:
                self.bus.emit(
                    "agent_thought", {"text": message.text}, agent=name, iteration=iteration
                )
            if not message.tool_calls:
                nudge = self.role.nudge(self.state)
                if nudge is None:
                    return AgentOutcome("idle", iterations=done)
                if response.stop_reason:
                    nudge = f"응답이 정상으로 끝나지 않았다: {response.stop_reason}.\n{nudge}"
                messages.append(Message(role="user", text=nudge))
                continue
            outputs: list[ToolOutput] = []
            for call in message.tool_calls:
                result = await self._call(call.name, call.input, iteration)
                if result.terminal:
                    return AgentOutcome("terminal", result=result, iterations=done)
                outputs.append(
                    ToolOutput(call_id=call.id, name=call.name, content=result.for_llm())
                )
            note = "" if message.text else SAY_WHY
            messages.append(Message(role="user", text=note, tool_outputs=outputs))
            self._compact_if_needed(messages)

    async def _call(self, tool: str, args: dict[str, object], iteration: int) -> ToolResult:
        name = self.role.name
        self.bus.emit("tool_call", {"name": tool, "input": args}, agent=name, iteration=iteration)
        result = await self.tools.dispatch(name, tool, args)
        self.bus.emit(
            "tool_result",
            {"name": tool, "ok": result.ok, "summary": result.summary},
            agent=name,
            iteration=iteration,
        )
        return result

    def _count(self, response: LLMResponse) -> int:
        """예산을 갱신하고 이 에이전트의 런 전체 이터레이션 번호를 돌려준다."""
        self._budget(response.usage.total, response.requests, response.requests_today, 1)
        return self.state.iterations_by_agent.get(self.role.name, 0)

    def _count_failed(self, error: LLMError) -> None:
        if error.requests or error.requests_today is not None:
            self._budget(0, error.requests, error.requests_today, 0)

    def _budget(self, tokens: int, requests: int, today: int | None, iterations: int) -> None:
        data = self.state.budget_after(self.role.name, tokens, requests, iterations)
        if today is not None:
            data["requests_today"] = today
        self.bus.emit("budget_update", data, agent=self.role.name)

    def _compact_if_needed(self, messages: list[Message]) -> None:
        if conversation_chars(messages) > self.compact_chars and compact(messages):
            last = messages[-1]
            digest = f"(오래된 도구 결과는 요약만 남겼다)\n{state_digest(self.state)}"
            last.text = f"{last.text}\n{digest}".strip()


def conversation_chars(messages: Sequence[Message]) -> int:
    """대화 길이. 토큰 수를 대신하는 어림값이다."""
    return sum(
        len(message.text)
        + sum(len(json.dumps(c.input, ensure_ascii=False)) for c in message.tool_calls)
        + sum(len(json.dumps(o.content, ensure_ascii=False)) for o in message.tool_outputs)
        for message in messages
    )


def compact(messages: list[Message], keep: int = KEEP_RECENT_RESULTS) -> bool:
    """오래된 도구 결과에서 `data`를 뺀다. 줄인 것이 있으면 True."""
    with_outputs = [message for message in messages if message.tool_outputs]
    changed = False
    for message in with_outputs[:-keep]:
        for output in message.tool_outputs:
            if "data" in output.content:
                output.content = {k: v for k, v in output.content.items() if k != "data"}
                changed = True
    return changed


def state_digest(state: RunState) -> str:
    """대화가 줄어도 잊으면 안 되는 현재 상태. `RunState`에서 만든다."""
    lines = []
    if state.line_coverage is not None:
        branch = "" if state.branch_coverage is None else f", 브랜치 {state.branch_coverage:.0%}"
        lines.append(f"커버리지: 라인 {state.line_coverage:.0%}{branch}")
    outcomes = Counter(record.outcome or "not_run" for record in state.tests.values())
    counts = ", ".join(f"{key} {count}" for key, count in sorted(outcomes.items()))
    lines.append(f"작성한 테스트: {len(state.tests)}개" + (f" ({counts})" if counts else ""))
    failing = sorted(test_id for test_id, record in state.tests.items() if record.failing)
    if failing:
        more = len(failing) - MAX_LISTED_TESTS
        listed = ", ".join(failing[:MAX_LISTED_TESTS]) + (f" 외 {more}개" if more > 0 else "")
        lines.append(f"실패 중: {listed}")
    if state.bugs:
        found = ", ".join(f"{bug.get('id')} {bug.get('location')}" for bug in state.bugs)
        lines.append(f"보고한 버그: {found}")
    return "\n".join(lines)
