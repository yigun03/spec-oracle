"""agent.llm 테스트 (tasks 3.4, N5, N7, N8). 실제 API는 부르지 않는다."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors, types

from agent.config import Settings
from agent.events import EventBus
from agent.llm import (
    MAX_ATTEMPTS,
    CachedLLM,
    DailyQuotaError,
    DailyRequestCounter,
    GeminiClient,
    LLMConfigError,
    LLMError,
    LLMResponse,
    LoggedLLM,
    Message,
    ScriptedLLM,
    ToolCall,
    ToolOutput,
    build_llm,
    from_gemini_response,
    reply,
    to_gemini_config,
    to_gemini_contents,
)
from agent.tools.registry import ToolSpec

KEY = "secret-key-123"
TOOL = ToolSpec(
    name="read_file",
    description="읽는다",
    parameters={"type": "object", "properties": {"path": {"type": "string"}}},
)
USER = Message(role="user", text="시작")


def gemini(
    *parts: types.Part, finish: str = "STOP", usage: tuple[int, int, int] = (100, 20, 5)
) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=list(parts)), finish_reason=finish
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=usage[0],
            candidates_token_count=usage[1],
            thoughts_token_count=usage[2],
        ),
    )


def api_error(code: int, *details: dict[str, Any], message: str = "실패") -> errors.APIError:
    body = {"error": {"code": code, "message": message, "status": "X", "details": list(details)}}
    return errors.APIError(code, body)


DAILY = {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}
MINUTE = {"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]}


class Fake:
    """가짜 Gemini SDK와 시계. 기다리면 시계만 앞으로 간다."""

    def __init__(self, tmp_path: Path, *steps: Any, **options: Any) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []
        self.waits: list[tuple[float, str]] = []
        self.now = 0.0
        self.counter = DailyRequestCounter(tmp_path / "usage.json", clock=lambda: 1_800_000_000.0)
        models = SimpleNamespace(generate_content=self.generate)
        self.client = GeminiClient(
            KEY,
            lambda role: "model-x",
            self.counter,
            client=SimpleNamespace(aio=SimpleNamespace(models=models)),
            on_wait=lambda seconds, reason: self.waits.append((seconds, reason)),
            sleep=self.sleep,
            monotonic=lambda: self.now,
            **options,
        )

    async def generate(self, **kwargs: Any) -> types.GenerateContentResponse:
        self.calls.append(kwargs)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, Exception):
            raise step
        return step

    async def sleep(self, seconds: float) -> None:
        self.now += seconds

    def ask(self) -> LLMResponse:
        return ask(self.client)


def ask(client: Any, *messages: Message, system: str = "시스템") -> LLMResponse:
    return asyncio.run(
        client.create(role="single", system=system, tools=[TOOL], messages=list(messages) or [USER])
    )


OK = gemini(types.Part(text="좋다"))


# -- 변환 ----------------------------------------------------------------------


@pytest.mark.req("N8")
def test_response_becomes_neutral_model() -> None:
    response = from_gemini_response(
        gemini(
            types.Part(text="속으로 생각", thought=True),
            types.Part(text="읽어 보겠다"),
            types.Part(function_call=types.FunctionCall(id="a1", name="read_file", args={"p": 1})),
            types.Part(function_call=types.FunctionCall(name="finish")),
        )
    )
    assert response.message.text == "읽어 보겠다"
    assert response.message.tool_calls[0] == ToolCall(id="a1", name="read_file", input={"p": 1})
    assert response.message.tool_calls[1].input == {}
    assert (response.usage.input_tokens, response.usage.output_tokens) == (100, 25)
    assert response.stop_reason is None


@pytest.mark.req("N8")
def test_signature_survives_log_round_trip() -> None:
    call = types.FunctionCall(name="read_file", args={"path": "a"})
    original = gemini(types.Part(function_call=call, thought_signature=b"\xff\x00sig"))
    message = from_gemini_response(original).message
    restored = Message.model_validate_json(message.model_dump_json())
    output = ToolOutput(call_id=message.tool_calls[0].id, name="read_file", content={"ok": True})
    contents = to_gemini_contents(
        [USER, restored, Message(role="user", text="이어서", tool_outputs=[output])]
    )
    assert contents[1] == original.candidates[0].content
    # 도구 결과와 글은 나눠 보내고, 우리가 붙인 ID는 보내지 않는다
    assert [c.role for c in contents] == ["user", "model", "user", "user"]
    assert len(contents[2].parts) == 1
    assert contents[2].parts[0].function_response.id is None
    assert contents[2].parts[0].function_response.response == {"ok": True}


def test_other_provider_messages_are_rebuilt() -> None:
    message = reply("이유", ("read_file", {"path": "a"})).message
    message.raw = {"provider": "ollama", "content": {"엉뚱한": 1}}
    (content,) = to_gemini_contents([message])
    assert content.parts[0].text == "이유"
    assert content.parts[1].function_call.args == {"path": "a"}
    assert content.parts[1].function_call.id == "call-0"


def test_empty_messages_still_have_a_part() -> None:
    contents = to_gemini_contents([Message(role="assistant"), Message(role="user")])
    assert all(content.parts[0].text for content in contents)


def test_config_disables_automatic_calls() -> None:
    config = to_gemini_config("시스템", [TOOL])
    assert config.automatic_function_calling.disable is True
    declaration = config.tools[0].function_declarations[0]
    assert declaration.parameters_json_schema == TOOL.parameters
    assert to_gemini_config("시스템", []).tools is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (gemini(finish="MALFORMED_FUNCTION_CALL"), "MALFORMED_FUNCTION_CALL"),
        (types.GenerateContentResponse(candidates=[]), "응답 없음"),
        (
            types.GenerateContentResponse(
                prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason="SAFETY")
            ),
            "응답 없음 (SAFETY)",
        ),
    ],
)
def test_empty_response_keeps_reason(raw: types.GenerateContentResponse, expected: str) -> None:
    response = from_gemini_response(raw)
    assert response.stop_reason == expected
    assert response.message.raw is None and not response.message.tool_calls


# -- 한도와 재시도 ---------------------------------------------------------------


@pytest.mark.req("N7")
def test_rpm_waits_for_a_free_slot(tmp_path: Path) -> None:
    fake = Fake(tmp_path, OK, rpm=2)
    fake.ask()
    fake.now = 10.0
    fake.ask()
    fake.ask()
    assert fake.waits == [(50.0, "rpm")]
    assert len(fake.calls) == 3


@pytest.mark.req("N7")
def test_429_backs_off_then_succeeds(tmp_path: Path) -> None:
    fake = Fake(
        tmp_path, api_error(429, MINUTE), api_error(429, MINUTE, {"retryDelay": "34.5s"}), OK
    )
    response = fake.ask()
    assert fake.waits == [(2.0, "429"), (34.5, "429")]
    assert (response.requests, response.requests_today) == (3, 3)


@pytest.mark.req("N7")
@pytest.mark.parametrize(
    "failure",
    [
        api_error(503),
        ConnectionError("끊김"),
        TimeoutError(),
        json.JSONDecodeError("깨짐", "", 0),
    ],
)
def test_server_trouble_is_retried_with_a_limit(tmp_path: Path, failure: Exception) -> None:
    fake = Fake(tmp_path, failure)
    with pytest.raises(LLMError) as caught:
        fake.ask()
    assert not isinstance(caught.value, DailyQuotaError)
    assert caught.value.requests == len(fake.calls) == MAX_ATTEMPTS
    assert [seconds for seconds, _ in fake.waits] == [2, 4, 8, 16, 32]


@pytest.mark.req("N7")
def test_daily_429_stops_without_waiting(tmp_path: Path) -> None:
    fake = Fake(tmp_path, api_error(429, DAILY, {"retryDelay": "3600s"}))
    with pytest.raises(DailyQuotaError) as caught:
        fake.ask()
    assert caught.value.requests == 1 and fake.waits == []


@pytest.mark.req("N7")
def test_daily_limit_blocks_before_sending(tmp_path: Path) -> None:
    fake = Fake(tmp_path, OK, daily_limit=2)
    fake.ask()
    fake.ask()
    with pytest.raises(DailyQuotaError) as caught:
        fake.ask()
    assert len(fake.calls) == 2
    assert (caught.value.requests, caught.value.requests_today) == (0, 2)


@pytest.mark.parametrize("failure", [api_error(400), api_error(404), ValueError("형식")])
def test_permanent_errors_are_not_retried(tmp_path: Path, failure: Exception) -> None:
    fake = Fake(tmp_path, failure)
    with pytest.raises(LLMError):
        fake.ask()
    assert len(fake.calls) == 1


@pytest.mark.req("N6")
def test_key_is_removed_from_errors(tmp_path: Path) -> None:
    fake = Fake(tmp_path, api_error(400, message=f"bad key {KEY}"))
    with pytest.raises(LLMError) as caught:
        fake.ask()
    assert KEY not in str(caught.value)


@pytest.mark.req("N7")
def test_counter_survives_runs_and_resets_at_pacific_midnight(tmp_path: Path) -> None:
    now = [1_797_062_340.0]  # 태평양 시간 2026-12-11 23:59
    path = tmp_path / "runs" / "usage.json"
    DailyRequestCounter(path, clock=lambda: now[0]).add()
    counter = DailyRequestCounter(path, clock=lambda: now[0])
    assert counter.add() == 2
    now[0] += 120
    assert counter.today() == 0
    path.write_text("깨진 파일", encoding="utf-8")
    assert counter.today() == 0


@pytest.mark.req("N7")
def test_client_never_uses_paid_vertex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    client = GeminiClient(KEY, lambda role: "m", DailyRequestCounter(tmp_path / "u.json"))
    assert not client._client.vertexai


# -- 가짜 LLM, 캐시, 기록 ---------------------------------------------------------


def test_scripted_llm_records_snapshots() -> None:
    llm = ScriptedLLM([reply("하나"), lambda request: reply(request.messages[-1].text)])
    messages = [Message(role="user", text="처음")]
    ask(llm, *messages)
    messages[0].text = "바뀜"
    assert ask(llm, *messages).message.text == "바뀜"
    assert llm.requests[0].messages[0].text == "처음"
    with pytest.raises(LLMError):
        ask(llm)


@pytest.mark.req("N7")
def test_cache_avoids_repeated_requests(tmp_path: Path) -> None:
    inner = ScriptedLLM([reply("하나", tokens=7), reply("둘"), reply("셋")])
    model = ["a"]
    cached = CachedLLM(inner, tmp_path / "cache", lambda role: model[0])
    assert ask(cached).requests == 1
    hit = ask(cached)
    assert (hit.message.text, hit.requests, hit.cached, hit.usage.total) == ("하나", 0, True, 7)
    assert ask(cached, system="다른 프롬프트").message.text == "둘"
    model[0] = "b"
    assert ask(cached).message.text == "셋"


def test_broken_cache_file_is_a_miss(tmp_path: Path) -> None:
    cached = CachedLLM(ScriptedLLM([reply("하나"), reply("둘")]), tmp_path)
    ask(cached)
    next(tmp_path.glob("*.json")).write_text("{")
    assert ask(cached).message.text == "둘"


@pytest.mark.req("N5")
def test_log_has_every_request_and_failure(tmp_path: Path) -> None:
    path = tmp_path / "llm_log.jsonl"
    llm = LoggedLLM(ScriptedLLM([reply("하나"), LLMError("터짐")]), path)
    ask(llm)
    with pytest.raises(LLMError):
        ask(llm)
    first, second = (json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())
    assert first["agent"] == "single"
    assert first["request"]["messages"][0]["text"] == "시작"
    assert first["request"]["tools"][0]["name"] == "read_file"
    assert first["response"]["message"]["text"] == "하나"
    assert "터짐" in second["error"]


@pytest.mark.req("N5")
def test_cancelled_request_is_logged(tmp_path: Path) -> None:
    class Hang:
        async def create(self, **kwargs: Any) -> LLMResponse:
            await asyncio.sleep(60)
            raise AssertionError

    async def scenario() -> None:
        llm = LoggedLLM(Hang(), tmp_path / "log.jsonl")
        task = asyncio.create_task(llm.create(role="single", system="", tools=[], messages=[USER]))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert "CancelledError" in (tmp_path / "log.jsonl").read_text(encoding="utf-8")


# -- 설정 -----------------------------------------------------------------------


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **{"gemini_api_key": KEY, "gemini_model": "m", **values})


@pytest.mark.parametrize(
    "values",
    [{"gemini_api_key": None}, {"gemini_api_key": " "}, {"gemini_model": None}]
    + [{"llm_provider": "ollama"}],
)
def test_missing_settings_are_explained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, values: dict[str, Any]
) -> None:
    for name in ("GEMINI_API_KEY", "GEMINI_MODEL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(LLMConfigError):
        build_llm(
            settings(**values), ["single"], DailyRequestCounter(tmp_path / "u"), EventBus("r")
        )


@pytest.mark.req("N7")
def test_build_llm_wires_limits_and_wait_events(tmp_path: Path) -> None:
    bus = EventBus("r")
    seen: list[Any] = []
    bus.subscribe(seen.append)
    counter = DailyRequestCounter(tmp_path / "u.json")
    llm = build_llm(settings(llm_rpm=3, llm_daily_request_limit=9), ["single"], counter, bus)
    assert isinstance(llm, GeminiClient)
    assert (llm._rpm, llm._daily_limit) == (3, 9)
    asyncio.run(llm._wait(0, "rpm"))
    assert seen[0].type == "llm_wait" and seen[0].data == {"seconds": 0, "reason": "rpm"}
    cached = build_llm(settings(llm_cache=True), ["single"], counter, bus, tmp_path)
    assert isinstance(cached, CachedLLM)
