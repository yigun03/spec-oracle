"""`report_bug`, `finish` 도구 (tasks 3.6, R10.1, R16.1). design §11."""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field, field_validator

from agent.events import AgentName, EventBus
from agent.state import RunState
from agent.tools.analyzer import ProjectAnalysis
from agent.tools.registry import Tool, ToolInput, ToolRegistry, ToolResult

BUG_KEY = ("location", "expected", "actual")  # 이 값이 모두 같으면 같은 보고로 본다


class ReportBugInput(ToolInput):
    """`report_bug` 입력. `tests` 말고는 비울 수 없다."""

    location: str = Field(description="버그가 있는 함수의 qualified_name. 예: shop.cart.Cart.total")
    expected: str = Field(description="나와야 하는 동작")
    actual: str = Field(description="실제 동작")
    evidence: list[str] = Field(min_length=1, description="그렇게 판단한 근거")
    repro: str = Field(description="최소 재현 코드 또는 반례")

    tests: list[str] = Field(
        default=[], description="이 버그 때문에 실패하는 테스트 ID. 적어야 처리한 실패로 본다"
    )

    @field_validator("location", "expected", "actual", "repro")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("비워 둘 수 없다")
        return value.strip()

    @field_validator("evidence")
    @classmethod
    def _has_evidence(cls, value: list[str]) -> list[str]:
        kept = [item.strip() for item in value if item.strip()]
        if not kept:
            raise ValueError("근거가 하나 이상 필요하다")
        return kept


class FinishInput(ToolInput):
    """`finish` 입력."""

    summary: str = Field(description="한 일과 남은 일을 두세 문장으로")


def report_bug(
    bus: EventBus, state: RunState, analysis: ProjectAnalysis, args: ReportBugInput
) -> ToolResult:
    """버그를 기록하고 `bug_reported`를 발행한다 (R10.1)."""
    paths = {
        function.qualified_name: module.path
        for module in analysis.modules
        for function in module.functions
    }
    if args.location not in paths:
        name = args.location.rsplit(".", 1)[-1]
        similar = sorted(known for known in paths if known.rsplit(".", 1)[-1] == name)
        hint = f" 비슷한 이름: {', '.join(similar)}" if similar else ""
        return ToolResult.fail(f"프로젝트에 없는 함수다: {args.location}.{hint}")
    failing = {test_id for test_id, record in state.tests.items() if record.failing}
    wrong = sorted(set(args.tests) - failing)
    if wrong:
        listed = ", ".join(sorted(failing)) or "없음"
        return ToolResult.fail(f"실패 중인 테스트가 아니다: {', '.join(wrong)}. 실패 중: {listed}")
    data = args.model_dump()
    for bug in state.bugs:
        if all(bug.get(key) == data[key] for key in BUG_KEY):
            added = [t for t in dict.fromkeys(args.tests) if t not in state.reported_tests]
            if not added:
                return ToolResult.fail(f"이미 보고한 버그다: {bug['id']}")
            bus.emit(
                "bug_reported",
                {**bug, "tests": list(dict.fromkeys([*bug.get("tests", []), *added]))},
            )
            return _recorded(state, bug["id"], f"{bug['id']}에 테스트 {len(added)}개 연결")
    bug_id = f"SO-BUG-{len(state.bugs) + 1:03}"
    bus.emit("bug_reported", {"id": bug_id, "path": paths[args.location], **data})
    return _recorded(state, bug_id, f"{bug_id} 기록")


def _recorded(state: RunState, bug_id: str, summary: str) -> ToolResult:
    data: dict[str, object] = {"id": bug_id}
    left = state.unhandled_failures
    if left:
        summary += f". 아직 처리하지 않은 실패 {len(left)}개"
        data["unhandled_failures"] = left
    return ToolResult(ok=True, summary=summary, data=data)


def register_report_bug(
    registry: ToolRegistry, bus: EventBus, state: RunState, analysis: ProjectAnalysis
) -> None:
    """`report_bug`를 단일 모드에만 등록한다. 분리 모드의 버그는 Judge의 판정으로만 나온다."""
    registry.register(
        Tool(
            "report_bug",
            "구현의 버그로 판단한 것을 보고한다. 소스는 고치지 않는다.",
            ReportBugInput,
            lambda args: report_bug(bus, state, analysis, args),
        ),
        ["single"],
    )


def register_finish(registry: ToolRegistry, roles: Iterable[AgentName]) -> None:
    """`finish`를 등록한다. 언제 충분한지는 에이전트가 정한다 (design §3)."""
    registry.register(
        Tool(
            "finish",
            "할 일을 마쳤을 때 부른다. 작업이 끝난다.",
            FinishInput,
            lambda args: ToolResult(ok=True, summary=args.summary),
            terminal=True,
        ),
        roles,
    )
