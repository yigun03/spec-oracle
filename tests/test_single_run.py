"""가짜 LLM으로 단일 모드 런 전체를 돌린다 (tasks 3.9, design §20).

부품별 사례는 각 테스트 파일에 있다. 여기서는 에이전트가 결과를 보고 다음 행동을 바꾸는 흐름과,
GeminiClient까지 이어진 경로를 본다.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types

from agent.config import Settings
from agent.events import Event, EventBus, read_events
from agent.llm import (
    DailyRequestCounter,
    GeminiClient,
    LLMClient,
    LLMRequest,
    LLMResponse,
    ScriptedLLM,
    reply,
)
from agent.orchestrator import Orchestrator, RunReport
from agent.state import RunState

SOURCE = '''\
def apply_coupons(total, coupons):
    """쿠폰을 차례로 뺀다. 결제 금액은 음수가 될 수 없다."""
    for coupon in coupons:
        total = total - coupon
    return total


def average(prices):
    """평균 단가."""
    if not prices:
        return 0
    return sum(prices) / len(prices)
'''

PROPERTY = """\
from hypothesis import given, strategies as st

from shop.pay import apply_coupons


# so: kind=property target=shop.pay.apply_coupons
@given(total=st.integers(0, 100), coupons=st.lists(st.integers(0, 100), max_size=3))
def test_never_negative(total, coupons):
    assert apply_coupons(total, coupons) >= 0
"""

EXAMPLE = """\
from shop.pay import average


# so: kind=example target=shop.pay.average
def test_average():
    assert average([1, 2]) == 2


# so: kind=example target=shop.pay.average
def test_empty():
    assert average([]) == 0
"""

BAD_META = PROPERTY.replace("# so: kind=property target=shop.pay.apply_coupons\n", "")
NEVER_NEGATIVE = "tests/generated/property/test_pay.py::test_never_negative"
AVERAGE = "tests/generated/example/test_avg.py::test_average"


def write(kind: str, filename: str, content: str) -> tuple[str, dict[str, Any]]:
    return ("write_test_file", {"kind": kind, "filename": filename, "content": content})


def last_outputs(request: LLMRequest) -> list[dict[str, Any]]:
    return [output.content for output in request.messages[-1].tool_outputs]


class Env:
    def __init__(self, tmp_path: Path) -> None:
        source = tmp_path / "target"
        (source / "shop").mkdir(parents=True)
        (source / "shop/__init__.py").write_text("")
        (source / "shop/pay.py").write_text(SOURCE, encoding="utf-8")
        self.source, self.runs = source, tmp_path / "runs"
        self.counter = DailyRequestCounter(tmp_path / "usage.json")
        self.events: list[Event] = []

    def run(self, llm: Any, **values: Any) -> RunReport:
        def factory(bus: EventBus) -> LLMClient:
            return llm(bus) if callable(llm) else llm

        settings = Settings(
            _env_file=None,
            **{"mode": "single", "hypothesis_seed": 1, "target_line_coverage": 1.0, **values},
        )
        self.orchestrator = Orchestrator(
            settings,
            self.source,
            self.runs,
            factory,
            counter=self.counter,
            on_event=self.events.append,
            run_id="r1",
            python=sys.executable,
        )
        return asyncio.run(self.orchestrator.run())


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


@pytest.mark.req("R4.5")
@pytest.mark.req("R7.1")
@pytest.mark.req("R8.3")
@pytest.mark.req("R10.1")
@pytest.mark.req("R17.1")
def test_agent_recovers_from_mistakes_and_reports_bug(env: Env) -> None:
    """거부된 저장을 고치고, 실패 둘을 테스트 실수와 구현 버그로 나눠 처리한다."""

    def fix_metadata(request: LLMRequest) -> LLMResponse:
        (rejected,) = last_outputs(request)
        assert not rejected["ok"] and "so:" in json.dumps(rejected, ensure_ascii=False)
        return reply(
            "주석을 달고 예시도 쓴다",
            write("property", "test_pay.py", PROPERTY),
            write("example", "test_avg.py", EXAMPLE),
            ("run_tests", {}),
        )

    def judge_failures(request: LLMRequest) -> LLMResponse:
        failures = {f["test"]: f for f in last_outputs(request)[-1]["data"]["failures"]}
        assert set(failures) == {NEVER_NEGATIVE, AVERAGE}
        found["repro"] = failures[NEVER_NEGATIVE]["counterexamples"][0]["text"]
        return reply(
            "평균은 내 계산 실수고, 음수 금액은 버그다",
            write("example", "test_avg.py", EXAMPLE.replace("== 2", "== 1.5")),
            (
                "report_bug",
                {
                    "location": "shop.pay.apply_coupons",
                    "expected": "0 이상",
                    "actual": "음수",
                    "evidence": ["결제 금액은 음수가 될 수 없다"],
                    "repro": found["repro"],
                },
            ),
            ("run_tests", {"kind": "example"}),
        )

    def wrap_up(request: LLMRequest) -> LLMResponse:
        assert last_outputs(request)[-1]["data"]["counts"] == {"passed": 2}
        return reply("할 일을 마쳤다", ("finish", {"summary": "버그 1개"}))

    found: dict[str, str] = {}
    llm = ScriptedLLM(
        [
            reply("구조부터 본다", ("analyze_project", {})),
            reply("속성 테스트를 쓴다", write("property", "test_pay.py", BAD_META)),
            fix_metadata,
            judge_failures,
            wrap_up,
        ]
    )
    # 실행되지 않는 함수를 하나 둬서 커버리지 목표로 먼저 끝나지 않게 한다
    (env.source / "shop/extra.py").write_text("def unused():\n    x = 1\n    return x\n")
    report = env.run(llm)

    assert report.reason == "agent_finished" and report.error is None
    (bug,) = report.bugs
    assert bug["path"] == "shop/pay.py" and "coupons=" in bug["repro"]
    assert report.tests_by_kind == {"property": 1, "example": 2}
    assert report.test_outcomes == {"failed": 1, "passed": 2}
    tests = env.orchestrator.state.tests
    assert (tests[AVERAGE].fix_count, tests[NEVER_NEGATIVE].fix_count) == (1, 0)
    assert report.original_unchanged is True
    assert (env.source / "shop/pay.py").read_text(encoding="utf-8") == SOURCE


@pytest.mark.req("R12.1")
@pytest.mark.req("N5")
def test_logs_tell_the_whole_story(env: Env) -> None:
    steps = [
        reply("쓰고 돌린다", write("example", "test_avg.py", EXAMPLE), ("run_tests", {})),
        reply("마친다", ("finish", {"summary": "끝"})),
    ]
    env.run(ScriptedLLM(steps))
    events = read_events(env.runs / "r1/events.jsonl")
    assert [e.seq for e in events] == list(range(len(events)))
    assert vars(RunState.from_events(events, env.orchestrator.state.limits)) == vars(
        env.orchestrator.state
    )
    calls = [e.data["name"] for e in events if e.type == "tool_call"]
    assert calls == ["write_test_file", "run_tests", "finish"]
    lines = (env.runs / "r1/llm_log.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    # 둘째 요청에는 첫 도구 결과가 들어 있다
    assert "test_average" in json.dumps(json.loads(lines[1])["request"], ensure_ascii=False)


@pytest.mark.req("R16.1")
def test_agent_order_is_not_fixed_by_code(env: Env) -> None:
    """에이전트가 고른 순서대로 실행되고, 말만 하면 이어서 하라고만 한다."""
    llm = ScriptedLLM(
        [
            reply(
                "뒤의 함수부터", ("get_function_context", {"qualified_name": "shop.pay.average"})
            ),
            reply("생각 중이다"),
            reply("끝낸다", ("finish", {"summary": "끝"})),
        ]
    )
    report = env.run(llm)
    assert report.reason == "agent_finished"
    nudge = llm.requests[-1].messages[-1].text
    assert "finish" in nudge and "shop.pay" not in nudge


class FakeGemini:
    """Gemini SDK 자리에 들어가는 대역. 받은 요청을 SDK 모델로 검증한다."""

    def __init__(self, *turns: list[types.Part]) -> None:
        self.turns = list(turns)
        self.contents: list[list[types.Content]] = []
        self.config: types.GenerateContentConfig | None = None
        self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=self.generate))

    async def generate(
        self, *, model: str, contents: list[types.Content], config: types.GenerateContentConfig
    ) -> types.GenerateContentResponse:
        self.contents.append(list(contents))
        self.config = config
        content = types.Content(role="model", parts=self.turns.pop(0))
        return types.GenerateContentResponse(
            candidates=[types.Candidate(content=content, finish_reason="STOP")],
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=100, candidates_token_count=10
            ),
        )


def call(name: str, args: dict[str, Any], signature: bytes | None = None) -> types.Part:
    return types.Part(
        function_call=types.FunctionCall(name=name, args=args), thought_signature=signature
    )


@pytest.mark.req("N7")
@pytest.mark.req("N8")
def test_whole_run_through_gemini_client(env: Env) -> None:
    name, args = write("example", "test_avg.py", EXAMPLE)
    sdk = FakeGemini(
        [types.Part(text="쓴다"), call(name, args, b"sig-1"), call("run_tests", {})],
        [call("finish", {"summary": "끝"})],
    )
    report = env.run(
        lambda bus: GeminiClient("key", lambda role: "model-x", env.counter, client=sdk)
    )
    assert report.reason == "agent_finished"
    assert report.tokens_by_agent == {"single": 220}
    assert env.orchestrator.state.requests_today == env.counter.today() == 2

    # 도구 스키마가 모두 JSON으로 나갈 수 있다
    assert sdk.config is not None and sdk.config.tools is not None
    declarations = sdk.config.tools[0].function_declarations or []
    assert {d.name for d in declarations} == {
        *("analyze_project", "get_function_context", "read_file", "write_test_file"),
        *("run_tests", "get_coverage", "report_bug", "finish"),
    }
    json.dumps([d.parameters_json_schema for d in declarations])

    # 둘째 요청: 서명이 붙은 응답이 그대로 가고, 결과 수가 호출 수와 같다
    _, model, results = sdk.contents[1]
    assert model.parts[1].thought_signature == b"sig-1"
    assert [part.function_response.name for part in results.parts] == [name, "run_tests"]
