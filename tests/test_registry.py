"""agent.tools.registry 테스트 (R3.1, R16.2, N8, design §7.1, §11)."""

import asyncio
import json
from typing import Any

import pytest

from agent.tools.registry import NoInput, Tool, ToolInput, ToolRegistry, ToolResult


class EchoInput(ToolInput):
    text: str
    times: int = 1


def echo(args: EchoInput) -> ToolResult:
    return ToolResult(ok=True, summary="echo", data={"text": args.text * args.times})


async def async_echo(args: EchoInput) -> ToolResult:
    await asyncio.sleep(0)
    return ToolResult(ok=True, summary="async", data={"text": args.text})


def boom(args: NoInput) -> ToolResult:
    raise RuntimeError("디스크 없음")


def finish(args: NoInput) -> ToolResult:
    return ToolResult(ok=True, summary="끝", terminal=False)


def run(registry: ToolRegistry, role: Any, name: str, raw: Any = None) -> ToolResult:
    return asyncio.run(registry.dispatch(role, name, raw))


@pytest.fixture
def registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(Tool("echo", "따라 말한다", EchoInput, echo), roles=["test", "single"])
    reg.register(Tool("async_echo", "비동기", EchoInput, async_echo), roles=["test"])
    reg.register(Tool("read_docs", "문서", NoInput, lambda a: ToolResult(ok=True)), roles=["spec"])
    reg.register(Tool("boom", "터진다", NoInput, boom), roles=["test"])
    reg.register(Tool("finish", "끝낸다", NoInput, finish, terminal=True), roles=["test", "spec"])
    return reg


# ---------------------------------------------------------------------------
# 역할별 도구 세트 (R16.2, R3.1)
# ---------------------------------------------------------------------------


@pytest.mark.req("R16.2")
def test_each_role_sees_only_its_tools(registry: ToolRegistry) -> None:
    assert registry.tool_names("spec") == ["read_docs", "finish"]
    assert registry.tool_names("test") == ["echo", "async_echo", "boom", "finish"]
    assert registry.tool_names("judge") == []
    assert [s.name for s in registry.schemas_for("single")] == ["echo"]


@pytest.mark.req("R3.1")
def test_calling_another_roles_tool_is_refused(registry: ToolRegistry) -> None:
    other_role = run(registry, "spec", "echo", {"text": "x"})
    unknown = run(registry, "spec", "read_file", {"path": "shop/pricing.py"})

    assert not other_role.ok and not unknown.ok
    # 없는 도구와 권한 없는 도구를 같은 말로 거부해 도구 존재 여부를 알려주지 않는다
    assert other_role.summary.replace("echo", "X") == unknown.summary.replace("read_file", "X")


def test_register_rejects_duplicates_unknown_roles_and_empty_roles() -> None:
    reg = ToolRegistry()
    reg.register(Tool("a", "", NoInput, finish), roles=["test"])

    with pytest.raises(ValueError, match="중복"):
        reg.register(Tool("a", "", NoInput, finish), roles=["spec"])
    with pytest.raises(ValueError, match="역할"):
        reg.register(Tool("b", "", NoInput, finish), roles=["admin"])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="역할"):
        reg.register(Tool("c", "", NoInput, finish), roles=[])
    with pytest.raises(ValueError, match="역할"):
        reg.set_output_guard("admin", lambda text: None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 공급자 중립 스키마 (N8)
# ---------------------------------------------------------------------------


@pytest.mark.req("N8")
def test_schema_is_json_schema_from_pydantic_input(registry: ToolRegistry) -> None:
    spec = registry.schemas_for("test")[0]

    assert spec.name == "echo"
    assert spec.description == "따라 말한다"
    assert spec.parameters["type"] == "object"
    assert spec.parameters["properties"]["text"]["type"] == "string"
    assert spec.parameters["properties"]["times"]["default"] == 1
    assert spec.parameters["required"] == ["text"]
    assert spec.parameters["additionalProperties"] is False
    json.dumps([s.model_dump() for s in registry.schemas_for("test")])  # 직렬화 가능


# ---------------------------------------------------------------------------
# 디스패치: 예외를 던지지 않는다 (CLAUDE.md 코드 규칙)
# ---------------------------------------------------------------------------


def test_dispatch_validates_input_and_runs_sync_and_async(registry: ToolRegistry) -> None:
    sync = run(registry, "test", "echo", {"text": "ab", "times": 2})
    asynchronous = run(registry, "test", "async_echo", {"text": "z"})

    assert sync.ok and sync.data == {"text": "abab"}
    assert asynchronous.ok and asynchronous.data == {"text": "z"}


def test_invalid_input_returns_failure(registry: ToolRegistry) -> None:
    missing = run(registry, "test", "echo", {})
    wrong_type = run(registry, "test", "echo", {"text": "a", "times": "many"})
    extra = run(registry, "test", "echo", {"text": "a", "path": "../x"})

    for result in (missing, wrong_type, extra):
        assert not result.ok
        assert "입력 오류" in result.summary
    assert "times" in wrong_type.summary
    assert "path" in extra.summary


def test_handler_exception_becomes_failure(registry: ToolRegistry) -> None:
    result = run(registry, "test", "boom")

    assert not result.ok
    assert "RuntimeError" in result.summary and "디스크 없음" in result.summary


def test_handler_returning_wrong_type_becomes_failure() -> None:
    reg = ToolRegistry()
    reg.register(Tool("bad", "", NoInput, lambda a: {"ok": True}), roles=["test"])

    assert not run(reg, "test", "bad").ok


def test_terminal_comes_from_tool_definition_and_only_on_success() -> None:
    reg = ToolRegistry()
    reg.register(Tool("done", "", NoInput, finish, terminal=True), roles=["judge"])
    reg.register(
        Tool("reject", "", NoInput, lambda a: ToolResult.fail("근거 없음"), terminal=True),
        roles=["judge"],
    )
    reg.register(
        Tool("sneaky", "", NoInput, lambda a: ToolResult(ok=True, terminal=True)), roles=["judge"]
    )

    assert run(reg, "judge", "done").terminal
    assert not run(reg, "judge", "reject").terminal  # 실패하면 Judge에게 돌려보낸다
    assert not run(reg, "judge", "sneaky").terminal  # 도구가 스스로 루프를 끝낼 수 없다


def test_for_llm_omits_empty_data() -> None:
    assert ToolResult(ok=True, summary="s").for_llm() == {"ok": True, "summary": "s"}
    assert ToolResult.fail("x", data={"a": 1}).for_llm() == {
        "ok": False,
        "summary": "x",
        "data": {"a": 1},
    }


# ---------------------------------------------------------------------------
# 역할별 출력 검사 (R3.1: 모든 SpecAgent 도구 출력 점검의 기반)
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.1")
def test_output_guard_checks_every_tool_of_the_role() -> None:
    reg = ToolRegistry()
    secret = "return int(price * (1 - rate))"
    reg.register(
        Tool("leaky", "", NoInput, lambda a: ToolResult(ok=True, data={"src": secret})),
        roles=["spec", "test"],
    )
    reg.register(Tool("clean", "", NoInput, lambda a: ToolResult(ok=True, data="문서")), ["spec"])
    reg.set_output_guard("spec", lambda text: "구현 누수" if secret in text else None)

    blocked = run(reg, "spec", "leaky")
    allowed = run(reg, "spec", "clean")
    other_role = run(reg, "test", "leaky")

    assert not blocked.ok
    assert "구현 누수" in blocked.summary
    assert secret not in json.dumps(blocked.for_llm(), ensure_ascii=False)
    assert allowed.ok
    assert other_role.ok  # TestAgent는 구현을 봐도 된다


@pytest.mark.req("R3.1")
def test_output_guard_also_checks_failure_messages() -> None:
    reg = ToolRegistry()

    def leak_in_error(args: NoInput) -> ToolResult:
        raise ValueError("price must not be negative")

    reg.register(Tool("t", "", NoInput, leak_in_error), roles=["spec"])
    reg.set_output_guard("spec", lambda text: "누수" if "must not be negative" in text else None)

    result = run(reg, "spec", "t")

    assert not result.ok
    assert "must not be negative" not in result.summary


@pytest.mark.req("R3.1")
def test_failing_guard_blocks_output() -> None:
    reg = ToolRegistry()
    reg.register(Tool("t", "", NoInput, lambda a: ToolResult(ok=True, data="x")), roles=["spec"])

    def broken_guard(text: str) -> str | None:
        raise RuntimeError("색인 없음")

    reg.set_output_guard("spec", broken_guard)

    result = run(reg, "spec", "t")

    assert not result.ok and "출력 검사 오류" in result.summary
