"""LLM 클라이언트 (tasks 3.4, N5, N7, N8). design §7.1, §16.1.

루프와 도구는 `LLMClient` 인터페이스와 이 파일의 중립 모델(`Message`, `LLMResponse`)만 쓴다.
Gemini 고유 타입은 `GeminiClient` 안에서만 다룬다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from agent.config import Settings
from agent.events import AgentName, EventBus
from agent.tools.registry import ToolSpec

WaitReason = Literal["rpm", "429", "server"]
OnWait = Callable[[float, WaitReason], None]
Sleep = Callable[[float], Awaitable[None]]

RPM_WINDOW_SEC = 60.0
MAX_ATTEMPTS = 6
BACKOFF_BASE_SEC = 2.0
BACKOFF_MAX_SEC = 60.0
MAX_SUGGESTED_WAIT_SEC = 300.0
REQUEST_TIMEOUT_MS = 180_000
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
QUOTA_TIMEZONE = "America/Los_Angeles"  # 일일 한도는 태평양 시간 자정에 초기화된다 (§16.1)
MAX_ERROR_CHARS = 500
LOG_FILE = "llm_log.jsonl"
USAGE_FILE = "llm_usage.json"
CACHE_DIR = ".llm_cache"
GEMINI = "gemini"
LOCAL_ID_PREFIX = "local-"  # 공급자가 호출 ID를 주지 않아 우리가 붙인 것


# ---------------------------------------------------------------------------
# 공급자 중립 모델
# ---------------------------------------------------------------------------


class ToolCall(BaseModel):
    """LLM이 요청한 도구 호출."""

    id: str
    name: str
    input: dict[str, Any] = {}


class ToolOutput(BaseModel):
    """도구 호출의 결과. `content`는 `ToolResult.for_llm()`이다."""

    call_id: str
    name: str
    content: dict[str, Any]


class Message(BaseModel):
    """대화의 한 차례. `raw`는 공급자의 원래 응답이고 그 공급자의 클라이언트만 읽는다."""

    role: Literal["user", "assistant"]
    text: str = ""
    tool_calls: list[ToolCall] = []
    tool_outputs: list[ToolOutput] = []
    raw: dict[str, Any] | None = None


class Usage(BaseModel):
    """호출 한 번의 토큰 수. 출력에는 모델의 내부 사고 토큰도 들어간다."""

    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total(self) -> int:
        """입력과 출력의 합."""
        return self.input_tokens + self.output_tokens


class LLMResponse(BaseModel):
    """LLM 호출 결과."""

    message: Message
    usage: Usage = Usage()
    requests: int = 1  # 실제로 보낸 요청 수 (재시도 포함, 캐시면 0)
    requests_today: int | None = None  # 클라이언트가 세고 있으면 오늘 보낸 총 요청 수
    stop_reason: str | None = None  # 정상 종료가 아니면 그 이유 (안전 필터, 길이 초과 등)
    cached: bool = False


class LLMError(Exception):
    """LLM을 부를 수 없을 때. 실패하기까지 보낸 요청 수도 담는다."""

    def __init__(self, message: str, requests: int = 0, requests_today: int | None = None) -> None:
        super().__init__(message)
        self.requests = requests
        self.requests_today = requests_today


class LLMConfigError(LLMError):
    """API 키나 모델 이름 같은 설정이 빠졌을 때."""


class DailyQuotaError(LLMError):
    """일일 요청 한도에 닿았을 때. 런을 정상 종료한다 (N7)."""


class LLMClient(Protocol):
    """공급자 중립 인터페이스 (N8)."""

    async def create(
        self,
        *,
        role: AgentName,
        system: str,
        tools: Sequence[ToolSpec],
        messages: Sequence[Message],
    ) -> LLMResponse:
        """대화를 이어 갈 응답 하나를 받는다."""
        ...


# ---------------------------------------------------------------------------
# 일일 요청 수
# ---------------------------------------------------------------------------


class DailyRequestCounter:
    """오늘(태평양 시간) 보낸 요청 수. 런이 바뀌어도 이어지도록 파일에 적는다."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock

    def _date(self) -> str:
        return datetime.fromtimestamp(self._clock(), ZoneInfo(QUOTA_TIMEZONE)).date().isoformat()

    def today(self) -> int:
        """오늘 보낸 요청 수. 파일이 없거나 깨졌으면 0."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return int(data["requests"]) if data["date"] == self._date() else 0
        except (OSError, ValueError, KeyError, TypeError):
            return 0

    def add(self) -> int:
        """요청 하나를 더하고 오늘의 합계를 돌려준다."""
        count = self.today() + 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps({"date": self._date(), "requests": count}), encoding="utf-8")
        temp.replace(self.path)
        return count


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------


class GeminiClient:
    """Gemini API 무료 등급 클라이언트. 분당·일일 한도와 재시도를 여기서 처리한다 (N7)."""

    def __init__(
        self,
        api_key: str,
        model_for: Callable[[AgentName], str | None],
        counter: DailyRequestCounter,
        *,
        rpm: int | None = None,
        daily_limit: int | None = None,
        on_wait: OnWait | None = None,
        client: Any = None,
        sleep: Sleep = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api_key = api_key
        self._model_for = model_for
        self._counter = counter
        self._rpm = rpm
        self._daily_limit = daily_limit
        self._on_wait = on_wait
        self._sleep = sleep
        self._monotonic = monotonic
        self._sent: deque[float] = deque()
        # vertexai=False: 환경변수가 있어도 유료인 Vertex AI로 넘어가지 않는다
        self._client = client or genai.Client(
            api_key=api_key,
            vertexai=False,
            http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
        )

    async def create(
        self,
        *,
        role: AgentName,
        system: str,
        tools: Sequence[ToolSpec],
        messages: Sequence[Message],
    ) -> LLMResponse:
        """요청을 보낸다. 한도에 걸리면 기다렸다가 다시 시도한다."""
        model = self._model_for(role)
        if not model:
            raise LLMConfigError("모델 이름이 없다. .env의 GEMINI_MODEL을 채운다")
        contents = to_gemini_contents(messages)
        config = to_gemini_config(system, tools)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            await self._throttle()
            if self._daily_limit is not None and self._counter.today() >= self._daily_limit:
                raise self._error(
                    DailyQuotaError, f"일일 요청 한도({self._daily_limit}회)에 닿았다", attempt - 1
                )
            self._sent.append(self._monotonic())
            self._counter.add()
            try:
                raw = await self._client.aio.models.generate_content(
                    model=model, contents=contents, config=config
                )
            except errors.APIError as exc:
                reason = f"Gemini 오류 {exc.code}: {exc.message or exc.status}"
                if exc.code == 429 and is_daily_quota(exc.details):
                    raise self._error(DailyQuotaError, reason, attempt) from exc
                if exc.code not in RETRY_STATUS:
                    raise self._error(LLMError, reason, attempt) from exc
                wait_reason: WaitReason = "429" if exc.code == 429 else "server"
                suggested = suggested_wait(exc.details)
            except (json.JSONDecodeError, errors.UnknownApiResponseError) as exc:
                reason = f"응답을 읽지 못했다: {type(exc).__name__}"
                wait_reason, suggested = "server", 0.0
            except (TypeError, ValueError) as exc:  # 요청을 만들 수 없는 오류는 반복해도 같다
                reason = f"요청 형식 오류: {type(exc).__name__}: {exc}"
                raise self._error(LLMError, reason, attempt) from exc
            except Exception as exc:  # 연결 끊김, 시간 초과
                reason = f"네트워크 오류: {type(exc).__name__}: {exc}"
                wait_reason, suggested = "server", 0.0
            else:
                response = from_gemini_response(raw)
                response.requests = attempt
                response.requests_today = self._counter.today()
                return response
            if attempt < MAX_ATTEMPTS:
                backoff = min(BACKOFF_BASE_SEC * 2 ** (attempt - 1), BACKOFF_MAX_SEC)
                await self._wait(max(backoff, suggested), wait_reason)
        raise self._error(LLMError, f"{MAX_ATTEMPTS}번 시도했지만 실패했다. {reason}", MAX_ATTEMPTS)

    async def _throttle(self) -> None:
        if self._rpm is None:
            return
        while True:
            now = self._monotonic()
            while self._sent and now - self._sent[0] >= RPM_WINDOW_SEC:
                self._sent.popleft()
            if len(self._sent) < self._rpm:
                return
            await self._wait(RPM_WINDOW_SEC - (now - self._sent[0]), "rpm")

    async def _wait(self, seconds: float, reason: WaitReason) -> None:
        if self._on_wait is not None:
            self._on_wait(round(seconds, 1), reason)
        await self._sleep(seconds)

    def _error(self, kind: type[LLMError], message: str, requests: int) -> LLMError:
        text = message.replace(self._api_key, "***") if self._api_key else message
        return kind(text[:MAX_ERROR_CHARS], requests, self._counter.today())


def to_gemini_config(system: str, tools: Sequence[ToolSpec]) -> types.GenerateContentConfig:
    """시스템 프롬프트와 도구 스키마를 Gemini 설정으로 바꾼다."""
    declarations = [
        types.FunctionDeclaration(
            name=tool.name,
            description=tool.description,
            parameters_json_schema=tool.parameters,
        )
        for tool in tools
    ]
    return types.GenerateContentConfig(
        system_instruction=system,
        tools=[types.Tool(function_declarations=declarations)] if declarations else None,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )


def to_gemini_contents(messages: Iterable[Message]) -> list[types.Content]:
    """대화를 Gemini의 `contents`로 바꾼다."""
    contents: list[types.Content] = []
    for message in messages:
        if message.role == "assistant":
            contents.append(_assistant_content(message))
            continue
        # 도구 결과와 글은 따로 보낸다. 결과의 수는 바로 앞 호출의 수와 같아야 한다
        if message.tool_outputs:
            parts = [_output_part(output) for output in message.tool_outputs]
            contents.append(types.Content(role="user", parts=parts))
        if message.text or not message.tool_outputs:
            contents.append(_text_content("user", message.text))
    return contents


def _assistant_content(message: Message) -> types.Content:
    if message.raw is not None and message.raw.get("provider") == GEMINI:
        return types.Content.model_validate(message.raw["content"])
    parts = [types.Part(text=message.text)] if message.text else []
    parts += [
        types.Part(
            function_call=types.FunctionCall(
                id=_provider_id(call.id), name=call.name, args=call.input
            )
        )
        for call in message.tool_calls
    ]
    return types.Content(role="model", parts=parts) if parts else _text_content("model", "")


def _text_content(role: str, text: str) -> types.Content:
    return types.Content(role=role, parts=[types.Part(text=text or "(빈 내용)")])


def _output_part(output: ToolOutput) -> types.Part:
    return types.Part(
        function_response=types.FunctionResponse(
            id=_provider_id(output.call_id), name=output.name, response=output.content
        )
    )


def _provider_id(call_id: str) -> str | None:
    return None if call_id.startswith(LOCAL_ID_PREFIX) else call_id


def from_gemini_response(raw: types.GenerateContentResponse) -> LLMResponse:
    """Gemini 응답을 중립 모델로 바꾼다."""
    candidate = raw.candidates[0] if raw.candidates else None
    content = candidate.content if candidate is not None else None
    parts = (content.parts if content is not None else None) or []
    calls = [
        ToolCall(
            id=part.function_call.id or f"{LOCAL_ID_PREFIX}{index}",
            name=part.function_call.name or "",
            input=dict(part.function_call.args or {}),
        )
        for index, part in enumerate(parts)
        if part.function_call is not None
    ]
    message = Message(
        role="assistant",
        text="".join(part.text for part in parts if part.text and not part.thought).strip(),
        tool_calls=calls,
    )
    if content is not None and parts:
        native = content.model_copy(update={"role": "model"})
        message.raw = {
            "provider": GEMINI,
            "content": native.model_dump(mode="json", exclude_none=True),
        }
    usage = raw.usage_metadata
    return LLMResponse(
        message=message,
        usage=Usage(
            input_tokens=(usage.prompt_token_count or 0) if usage else 0,
            output_tokens=(
                (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
                if usage
                else 0
            ),
        ),
        stop_reason=_stop_reason(raw, candidate),
    )


def _stop_reason(
    raw: types.GenerateContentResponse, candidate: types.Candidate | None
) -> str | None:
    if candidate is None:
        blocked = raw.prompt_feedback.block_reason if raw.prompt_feedback else None
        return f"응답 없음 ({_enum_name(blocked)})" if blocked else "응답 없음"
    reason = candidate.finish_reason
    return None if reason in (None, types.FinishReason.STOP) else _enum_name(reason)


def _enum_name(value: Any) -> str:
    return str(getattr(value, "value", value))


def is_daily_quota(details: Any) -> bool:
    """429가 일일 한도 초과인지. 이 경우 기다려도 오늘은 풀리지 않는다."""
    return any("perday" in str(quota).lower() for quota in _find(details, "quotaId"))


def suggested_wait(details: Any) -> float:
    """서버가 권한 대기 시간(초). 없으면 0."""
    for delay in _find(details, "retryDelay"):
        match = re.fullmatch(r"(\d+(?:\.\d+)?)s", str(delay))
        if match:
            return min(float(match.group(1)), MAX_SUGGESTED_WAIT_SEC)
    return 0.0


def _find(value: Any, key: str) -> list[Any]:
    if isinstance(value, Mapping):
        own = [value[key]] if key in value else []
        return own + [found for child in value.values() for found in _find(child, key)]
    if isinstance(value, list):
        return [found for child in value for found in _find(child, key)]
    return []


# ---------------------------------------------------------------------------
# 테스트용, 캐시, 기록
# ---------------------------------------------------------------------------


class LLMRequest(BaseModel):
    """`ScriptedLLM`이 받은 요청."""

    role: AgentName
    system: str
    tools: list[ToolSpec]
    messages: list[Message]


Step = LLMResponse | Exception | Callable[[LLMRequest], LLMResponse]


def reply(text: str = "", *calls: tuple[str, dict[str, Any]], tokens: int = 10) -> LLMResponse:
    """`ScriptedLLM`의 대본에 쓸 응답. `calls`는 `(도구 이름, 입력)`이다."""
    return LLMResponse(
        message=Message(
            role="assistant",
            text=text,
            tool_calls=[
                ToolCall(id=f"call-{index}", name=name, input=args)
                for index, (name, args) in enumerate(calls)
            ],
        ),
        usage=Usage(input_tokens=tokens),
    )


class ScriptedLLM:
    """미리 정한 응답을 순서대로 돌려주는 가짜 LLM (§20). 받은 요청은 `requests`에 남긴다."""

    def __init__(self, steps: Iterable[Step]) -> None:
        self._steps = iter(list(steps))
        self.requests: list[LLMRequest] = []

    async def create(
        self,
        *,
        role: AgentName,
        system: str,
        tools: Sequence[ToolSpec],
        messages: Sequence[Message],
    ) -> LLMResponse:
        """대본의 다음 응답. 대본이 끝났으면 `LLMError`."""
        # 루프가 나중에 메시지를 줄이므로 그때의 모습을 복사해 둔다
        request = LLMRequest(
            role=role,
            system=system,
            tools=list(tools),
            messages=[message.model_copy(deep=True) for message in messages],
        )
        self.requests.append(request)
        step = next(self._steps, None)
        if step is None:
            raise LLMError("ScriptedLLM의 대본이 끝났다")
        if isinstance(step, Exception):
            raise step
        response = step if isinstance(step, LLMResponse) else step(request)
        return response.model_copy(deep=True)


class CachedLLM:
    """같은 요청이면 저장한 응답을 돌려준다 (`SO_LLM_CACHE`). 개발용이다."""

    def __init__(
        self,
        inner: LLMClient,
        directory: Path,
        model_for: Callable[[AgentName], str | None] = lambda role: None,
    ) -> None:
        self._inner = inner
        self._directory = directory
        self._model_for = model_for

    async def create(
        self,
        *,
        role: AgentName,
        system: str,
        tools: Sequence[ToolSpec],
        messages: Sequence[Message],
    ) -> LLMResponse:
        """캐시에 있으면 요청을 보내지 않는다."""
        key = {
            "model": self._model_for(role),
            "system": system,
            "tools": [tool.model_dump() for tool in tools],
            "messages": [message.model_dump(exclude={"raw"}) for message in messages],
        }
        digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        path = self._directory / f"{digest}.json"
        try:
            hit = LLMResponse.model_validate_json(path.read_bytes())
        except (OSError, ValidationError):
            pass
        else:
            return hit.model_copy(update={"requests": 0, "requests_today": None, "cached": True})
        response = await self._inner.create(
            role=role, system=system, tools=tools, messages=messages
        )
        self._directory.mkdir(parents=True, exist_ok=True)
        path.write_text(response.model_dump_json(), encoding="utf-8")
        return response


class LoggedLLM:
    """모든 요청과 응답을 JSONL로 남긴다 (N5)."""

    def __init__(
        self, inner: LLMClient, path: Path, clock: Callable[[], float] = time.time
    ) -> None:
        self._inner = inner
        self._path = path
        self._clock = clock

    async def create(
        self,
        *,
        role: AgentName,
        system: str,
        tools: Sequence[ToolSpec],
        messages: Sequence[Message],
    ) -> LLMResponse:
        """부르고 기록한다. 실패도 기록한다."""
        entry: dict[str, Any] = {
            "ts": self._clock(),
            "agent": role,
            "request": {
                "system": system,
                "tools": [tool.model_dump() for tool in tools],
                # 원래 응답(raw)은 그 응답을 받은 줄에 이미 있다
                "messages": [message.model_dump(exclude={"raw"}) for message in messages],
            },
        }
        try:
            response = await self._inner.create(
                role=role, system=system, tools=tools, messages=messages
            )
        except (LLMError, asyncio.CancelledError) as exc:
            self._write({**entry, "error": f"{type(exc).__name__}: {exc}"})
            raise
        self._write({**entry, "response": response.model_dump()})
        return response

    def _write(self, entry: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def check_llm_settings(settings: Settings, roles: Iterable[AgentName]) -> None:
    """런을 시작하기 전에 빠진 설정을 알린다. 문제가 있으면 `LLMConfigError`."""
    if settings.llm_provider != "gemini":
        raise LLMConfigError(f"아직 지원하지 않는 LLM 공급자다: {settings.llm_provider}")
    if settings.gemini_api_key is None or not settings.gemini_api_key.get_secret_value().strip():
        raise LLMConfigError(
            "GEMINI_API_KEY가 없다. Google AI Studio에서 무료 키를 발급해 .env에 적는다"
        )
    missing = [role for role in roles if not settings.model_for(role)]
    if missing:
        raise LLMConfigError(
            f"모델 이름이 없다({', '.join(missing)}). .env의 GEMINI_MODEL을 채운다"
        )


def build_llm(
    settings: Settings,
    roles: Iterable[AgentName],
    counter: DailyRequestCounter,
    bus: EventBus,
    cache_dir: Path = Path(CACHE_DIR),
) -> LLMClient:
    """설정에 맞는 클라이언트. 대기하면 `llm_wait`를 발행한다. 기록은 런이 따로 씌운다."""
    check_llm_settings(settings, roles)
    assert settings.gemini_api_key is not None

    def on_wait(seconds: float, reason: WaitReason) -> None:
        bus.emit("llm_wait", {"seconds": seconds, "reason": reason})

    client: LLMClient = GeminiClient(
        settings.gemini_api_key.get_secret_value().strip(),
        settings.model_for,
        counter,
        rpm=settings.llm_rpm,
        daily_limit=settings.llm_daily_request_limit,
        on_wait=on_wait,
    )
    return CachedLLM(client, cache_dir, settings.model_for) if settings.llm_cache else client
