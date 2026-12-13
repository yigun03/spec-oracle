"""agent.loop, agent.roles 테스트 (tasks 3.5, R14, R16). 가짜 LLM만 쓴다."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agent.events import Event, EventBus
from agent.llm import DailyQuotaError, LLMError, LLMResponse, Message, ScriptedLLM, reply
from agent.loop import SAY_WHY, AgentLoop, AgentOutcome, compact, conversation_chars, state_digest
from agent.roles import AgentRole, load_prompt
from agent.state import RunLimits, RunState
from agent.tools.registry import Tool, ToolInput, ToolRegistry, ToolResult


class EchoInput(ToolInput):
    text: str = ""


class Env:
    """도구 두 개(echo, finish)와 가짜 LLM."""

    def __init__(self, *steps: Any, limits: RunLimits | None = None, **role: Any) -> None:
        self.llm = ScriptedLLM(steps)
        self.bus = EventBus("r")
        self.events: list[Event] = []
        self.state = RunState(limits)
        self.state.bind(self.bus)
        self.bus.subscribe(self.events.append)
        self.echoed: list[str] = []
        self.registry = ToolRegistry()
        self.registry.register(Tool("echo", "", EchoInput, self.echo), ["single"])
        self.registry.register(
            Tool("finish", "", EchoInput, self.finish, terminal=True), ["single", "judge"]
        )
        self.registry.register(
            Tool("secret", "", EchoInput, lambda args: ToolResult(ok=True)), ["test"]
        )
        self.role = AgentRole(**{"name": "single", "system_prompt": "시스템", **role})

    def echo(self, args: EchoInput) -> ToolResult:
        self.echoed.append(args.text)
        return ToolResult(ok=True, summary="메아리", data={"text": args.text})

    def finish(self, args: EchoInput) -> ToolResult:
        return ToolResult.fail("아직") if args.text == "아직" else ToolResult(ok=True, summary="끝")

    def run(self, compact_chars: int = 60_000, confirm: Any = None) -> AgentOutcome:
        loop = AgentLoop(
            self.role, self.state, self.registry, self.bus, self.llm, compact_chars, confirm
        )
        return asyncio.run(loop.run("시작"))

    def types(self) -> list[str]:
        return [event.type for event in self.events]

    def last_user_message(self) -> Message:
        return self.llm.requests[-1].messages[-1]


FINISH = reply("끝낸다", ("finish", {}))


@pytest.mark.req("R16.1")
@pytest.mark.req("R16.3")
def test_tool_results_go_back_and_terminal_tool_ends_loop() -> None:
    env = Env(reply("먼저 본다", ("echo", {"text": "가"})), FINISH)
    outcome = env.run()
    assert outcome.ended_by == "terminal" and outcome.iterations == 2
    assert outcome.result is not None and outcome.result.summary == "끝"
    (output,) = env.last_user_message().tool_outputs
    assert output.call_id == "call-0"
    assert output.content == {"ok": True, "summary": "메아리", "data": {"text": "가"}}
    assert env.types() == [
        "agent_switched",
        *("budget_update", "agent_thought", "tool_call", "tool_result") * 2,
    ]
    assert [e.iteration for e in env.events if e.type == "tool_call"] == [1, 2]


def test_failed_terminal_tool_keeps_going() -> None:
    env = Env(reply("끝?", ("finish", {"text": "아직"})), FINISH)
    assert env.run().iterations == 2


def test_calls_in_one_reply_run_in_order_until_terminal() -> None:
    calls = [("echo", {"text": "가"}), ("echo", {"text": "나"}), ("finish", {}), ("echo", {})]
    env = Env(reply("한꺼번에", *calls))
    assert env.run().iterations == 1
    assert env.echoed == ["가", "나"]


@pytest.mark.req("R3.1")
def test_role_sees_and_uses_only_its_tools() -> None:
    env = Env(reply("몰래", ("secret", {}), ("없는것", {}), ("echo", {"모름": 1})), FINISH)
    env.run()
    assert [tool.name for tool in env.llm.requests[0].tools] == ["echo", "finish"]
    assert [o.content["ok"] for o in env.last_user_message().tool_outputs] == [False] * 3


@pytest.mark.req("R16.3")
def test_silent_tool_calls_are_reminded_to_explain() -> None:
    env = Env(reply("", ("echo", {})), reply("이유", ("echo", {})), FINISH)
    env.run()
    assert env.llm.requests[1].messages[-1].text == SAY_WHY
    assert env.last_user_message().text == ""


def test_nudge_continues_and_none_ends() -> None:
    nudges = iter(["계속하라", None])
    silent = LLMResponse(message=Message(role="assistant"), stop_reason="MAX_TOKENS")
    env = Env(silent, reply("할 말 없음"), nudge=lambda state: next(nudges))
    outcome = env.run()
    assert outcome.ended_by == "idle" and outcome.iterations == 2
    text = env.last_user_message().text
    assert "계속하라" in text and "MAX_TOKENS" in text


@pytest.mark.req("R14.1")
def test_run_limits_stop_before_next_call() -> None:
    env = Env(*[reply("또", ("echo", {}), tokens=60)] * 5, limits=RunLimits(max_tokens_budget=100))
    outcome = env.run()
    assert (outcome.ended_by, outcome.stop_reason) == ("stopped", "token_budget")
    assert len(env.llm.requests) == 2 and env.state.total_tokens == 120


@pytest.mark.req("R14.1")
@pytest.mark.parametrize(("measured", "ended"), [(0.5, "terminal"), (0.9, "stopped")])
def test_coverage_target_is_confirmed_before_stopping(measured: float, ended: str) -> None:
    env = Env(FINISH)
    env.bus.emit("phase_changed", {"to": "TEST_LOOP"})
    env.bus.emit("coverage_update", {"total_line": 1.0})

    async def confirm() -> str:
        env.bus.emit("coverage_update", {"total_line": measured})
        return "다시 재니 50%다"

    assert env.run(confirm=confirm).ended_by == ended
    if ended == "terminal":
        assert "다시 재니 50%다" in env.last_user_message().text


@pytest.mark.req("R14.1")
def test_iterations_accumulate_across_loops() -> None:
    env = Env(*[reply("또", ("echo", {}))] * 9, limits=RunLimits(max_iter_test=3))
    assert env.run().stop_reason == "max_iterations"
    assert env.run().iterations == 0


def test_role_cap_limits_one_loop() -> None:
    env = Env(*[reply("또", ("finish", {"text": "아직"}))] * 9, name="judge", max_iterations=2)
    outcome = env.run()
    assert (outcome.ended_by, outcome.iterations) == ("iteration_cap", 2)
    assert env.run().iterations == 2  # 판정마다 새로 센다


@pytest.mark.req("N7")
def test_daily_quota_ends_normally() -> None:
    env = Env(DailyQuotaError("한도", requests=1, requests_today=50))
    outcome = env.run()
    assert (outcome.ended_by, outcome.stop_reason) == ("stopped", "daily_quota")
    assert env.state.requests_today == 50 and env.state.test_loop_iterations == 0


def test_llm_failure_is_reported_not_raised() -> None:
    outcome = Env(LLMError("키가 틀렸다", requests=1)).run()
    assert (outcome.ended_by, outcome.error) == ("llm_error", "키가 틀렸다")


def test_requests_today_follows_client_counter() -> None:
    first = reply("가", ("echo", {}))
    first.requests_today = 99
    second = reply("끝", ("finish", {}))
    second.requests_today = 1  # 그 사이 날짜가 바뀌었다
    env = Env(first, second)
    env.run()
    assert env.state.requests_today == 1


@pytest.mark.req("R12.1")
def test_state_is_rebuilt_from_events() -> None:
    env = Env(reply("가", ("echo", {}), tokens=3), FINISH)
    env.run()
    replayed = RunState.from_events(env.events)
    assert replayed.tokens_by_agent == env.state.tokens_by_agent == {"single": 13}
    assert replayed.iterations_by_agent == {"single": 2}


def test_old_results_are_compacted_with_state_digest() -> None:
    steps = [reply("가", ("echo", {"text": "x" * 400}))] * 7
    env = Env(*steps, FINISH)
    env.bus.emit("coverage_update", {"total_line": 0.5, "total_branch": 0.25})
    env.bus.emit("bug_reported", {"id": "SO-BUG-001", "location": "m.f"})
    env.run(compact_chars=4_000)
    messages = env.llm.requests[-1].messages
    outputs = [m.tool_outputs[0].content for m in messages if m.tool_outputs]
    assert "data" not in outputs[0] and outputs[0]["summary"] == "메아리"
    assert all("data" in content for content in outputs[-4:])
    texts = "\n".join(m.text for m in messages)
    assert "라인 50%" in texts and "SO-BUG-001 m.f" in texts
    assert messages[0].text == "시작"


def test_compact_keeps_recent_and_reports_change() -> None:
    env = Env(*[reply("가", ("echo", {"text": "x"}))] * 3, FINISH)
    env.run()
    messages = env.llm.requests[-1].messages
    before = conversation_chars(messages)
    assert compact(messages, keep=3) is False
    assert compact(messages, keep=1) is True
    assert conversation_chars(messages) < before


def test_digest_lists_failing_tests() -> None:
    env = Env()
    tests = [{"name": f"test_{i:02}", "target": "m.f", "spec_ref": None} for i in range(12)]
    env.bus.emit("test_written", {"file": "t.py", "kind": "example", "tests": tests})
    env.bus.emit(
        "test_run",
        {"failures": [], "outcomes": {f"t.py::test_{i:02}": "failed" for i in range(11)}},
    )
    digest = state_digest(env.state)
    assert "12개 (failed 11, not_run 1)" in digest and "외 1개" in digest


def test_load_prompt_checks_slots(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr("agent.roles.PROMPTS_DIR", tmp_path)
    (tmp_path / "a.md").write_text("목표 {target}", encoding="utf-8")
    assert load_prompt("a", target=80) == "목표 80"
    with pytest.raises(ValueError):
        load_prompt("a", other=1)
