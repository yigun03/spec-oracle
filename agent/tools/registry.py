"""역할별 도구 등록, 스키마, 디스패치 (tasks 3.3, design §7.1, §11).

- `ToolResult`: 모든 도구의 반환값. 도구는 예외를 던지지 않고 `ok=False`를 돌려준다.
- `ToolSpec`: 공급자 중립 도구 스키마. Gemini 등 고유 형식으로의 변환은 `llm.py`(3.4)가 한다.
- `ToolRegistry`: 역할마다 쓸 수 있는 도구를 정하고, 역할에 없는 도구 호출을 거부한다.
  역할별 출력 검사(`set_output_guard`)로 그 역할의 **모든** 도구 출력을 반환 전에 검사한다.
  정보 장벽(R3.1)은 프롬프트가 아니라 여기서 강제된다.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from agent.events import AgentName

ROLES: frozenset[str] = frozenset({"spec", "test", "judge", "single"})


class ToolResult(BaseModel):
    """도구 실행 결과."""

    ok: bool
    summary: str = ""  # 로그·이벤트·LLM에 보여줄 한두 줄
    data: Any = None  # LLM에 보낼 구조화된 내용 (JSON으로 바꿀 수 있어야 한다)
    terminal: bool = False  # 이 결과로 에이전트 루프를 끝낸다 (finish, submit_verdict)

    @classmethod
    def fail(cls, summary: str, data: Any = None) -> ToolResult:
        """실패 결과."""
        return cls(ok=False, summary=summary, data=data)

    def for_llm(self) -> dict[str, Any]:
        """LLM에 도구 결과로 보낼 내용."""
        out: dict[str, Any] = {"ok": self.ok, "summary": self.summary}
        if self.data is not None:
            out["data"] = self.data
        return out


class ToolSpec(BaseModel):
    """공급자 중립 도구 스키마. `parameters`는 JSON Schema다."""

    name: str
    description: str
    parameters: dict[str, Any]


class ToolInput(BaseModel):
    """도구 입력 모델의 기본 클래스. 모르는 필드는 거부한다 (LLM 오타를 무시하지 않는다)."""

    model_config = ConfigDict(extra="forbid")


class NoInput(ToolInput):
    """입력이 없는 도구."""


Handler = Callable[[Any], "ToolResult | Awaitable[ToolResult]"]
OutputGuard = Callable[[str], "str | None"]  # 출력 텍스트 → 차단 이유(없으면 None)


@dataclass(frozen=True)
class Tool:
    """도구 하나. `handler`는 검증된 `input_model` 인스턴스를 받는다."""

    name: str
    description: str
    input_model: type[BaseModel]
    handler: Handler
    terminal: bool = False

    def spec(self) -> ToolSpec:
        """공급자 중립 스키마."""
        schema = self.input_model.model_json_schema()
        schema.pop("title", None)
        schema.pop("description", None)
        return ToolSpec(name=self.name, description=self.description, parameters=schema)


class ToolRegistry:
    """도구와 역할의 연결, 디스패치, 역할별 출력 검사."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._roles: dict[str, set[str]] = {}
        self._guards: dict[str, OutputGuard] = {}

    # -- 등록 -----------------------------------------------------------------

    def register(self, tool: Tool, roles: Iterable[AgentName]) -> None:
        """도구를 역할에 등록한다. 같은 이름을 다시 쓰거나 모르는 역할이면 ValueError."""
        role_set = set(roles)
        if not role_set:
            raise ValueError(f"도구 '{tool.name}'에 역할이 없다")
        unknown = role_set - ROLES
        if unknown:
            raise ValueError(f"모르는 역할: {sorted(unknown)}")
        if tool.name in self._tools:
            raise ValueError(f"도구 이름 중복: {tool.name}")
        self._tools[tool.name] = tool
        self._roles[tool.name] = role_set

    def set_output_guard(self, role: AgentName, guard: OutputGuard) -> None:
        """역할의 모든 도구 출력을 반환 직전에 검사한다. 차단 이유를 돌려주면 결과를 막는다."""
        if role not in ROLES:
            raise ValueError(f"모르는 역할: {role}")
        self._guards[role] = guard

    # -- 조회 -----------------------------------------------------------------

    def tool_names(self, role: AgentName) -> list[str]:
        """역할이 쓸 수 있는 도구 이름 (등록 순서)."""
        return [name for name, roles in self._roles.items() if role in roles]

    def schemas_for(self, role: AgentName) -> list[ToolSpec]:
        """역할이 쓸 수 있는 도구의 스키마. LLM에는 이 목록만 보인다."""
        return [self._tools[name].spec() for name in self.tool_names(role)]

    # -- 실행 -----------------------------------------------------------------

    async def dispatch(
        self, role: AgentName, name: str, raw_input: Mapping[str, Any] | None
    ) -> ToolResult:
        """도구를 실행한다. 어떤 경우에도 예외를 던지지 않고 `ToolResult`를 돌려준다."""
        result = await self._run(role, name, raw_input)
        return self._guarded(role, result)

    async def _run(
        self, role: AgentName, name: str, raw_input: Mapping[str, Any] | None
    ) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None or role not in self._roles.get(name, set()):
            # 등록되지 않은 도구와 다른 역할의 도구를 같은 메시지로 거부한다
            return ToolResult.fail(f"'{name}'은 이 역할이 쓸 수 있는 도구가 아니다")
        try:
            args = tool.input_model.model_validate(dict(raw_input or {}))
        except ValidationError as exc:
            return ToolResult.fail(f"'{name}' 입력 오류 — {_brief(exc)}")
        try:
            result = tool.handler(args)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # 도구는 예외를 밖으로 던지지 않는다 (CLAUDE.md 코드 규칙)
            return ToolResult.fail(f"'{name}' 실행 오류: {type(exc).__name__}: {exc}")
        if not isinstance(result, ToolResult):
            return ToolResult.fail(f"'{name}'이 ToolResult가 아닌 값을 돌려줬다")
        # terminal은 도구 정의가 정하고, 성공했을 때만 루프를 끝낸다
        return result.model_copy(update={"terminal": tool.terminal and result.ok})

    def _guarded(self, role: AgentName, result: ToolResult) -> ToolResult:
        guard = self._guards.get(role)
        if guard is None:
            return result
        try:
            reason = guard(guard_text(result.for_llm()))
        except Exception as exc:  # 검사가 실패하면 통과시키지 않는다 (fail closed)
            reason = f"출력 검사 오류: {type(exc).__name__}"
        if reason is None:
            return result
        # 차단된 결과의 내용은 돌려주지 않는다
        return ToolResult.fail(f"출력이 차단됐다: {reason}")


def guard_text(value: Any) -> str:
    """출력 검사용 텍스트. 결과 안의 모든 문자열을 **실제 줄바꿈을 살려** 이어 붙인다.

    JSON으로 직렬화하면 문자열 속 줄바꿈이 `\\n`으로 바뀌어 한 줄이 되므로,
    줄 단위로 비교하는 누수 점검(§2)이 여러 줄 본문을 놓친다. 그래서 문자열을 그대로 꺼낸다.
    """
    parts: list[str] = []

    def walk(item: Any) -> None:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, BaseModel):
            walk(item.model_dump())
        elif isinstance(item, Mapping):
            for key, sub in item.items():
                parts.append(str(key))
                walk(sub)
        elif isinstance(item, (list, tuple, set, frozenset)):
            for sub in item:
                walk(sub)
        elif item is not None:
            parts.append(str(item))

    walk(value)
    return "\n".join(parts)


def _brief(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:3]:
        loc = ".".join(str(p) for p in err["loc"])
        parts.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return "; ".join(parts)
