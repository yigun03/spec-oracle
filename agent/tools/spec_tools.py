"""SpecAgent 도구 (tasks 4.2b, R3.1, design §11).

SpecAgent는 구현을 볼 수 없다. 이 모듈은 그 제한을 도구로 강제한다.
- 구현 소스를 돌려주는 도구가 없다. 모듈은 `public_view`(본문·상수 값 제거)로만 보인다.
- 문서는 `DocsIndex`가 탐지한 `.md`만 읽힌다.
- spec 역할의 **모든** 도구 출력은 레지스트리의 출력 검사에서 함수 본문 누수를 점검받는다.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.config import Settings
from agent.docs_index import DocsIndex
from agent.events import EventBus
from agent.spec_store import SpecStore
from agent.tools.analyzer import (
    ImplementationIndex,
    ModuleInfo,
    ProjectAnalysis,
    analyze_project,
    find_implementation_leaks,
    public_view,
)
from agent.tools.registry import NoInput, OutputGuard, Tool, ToolInput, ToolRegistry, ToolResult

SPEC_TOOL_NAMES = (
    "list_interfaces",
    "read_interface",
    "read_docs",
    "list_requirements",
    "submit_spec",
)


@dataclass
class SpecContext:
    """SpecAgent 도구가 쓰는 객체.

    `sources`는 누수 색인과 공개 뷰 생성에만 쓰고 직접 돌려주지 않는다.
    """

    analysis: ProjectAnalysis
    sources: dict[str, str]  # 프로젝트 루트 기준 경로 → 소스
    index: ImplementationIndex
    docs: DocsIndex
    store: SpecStore

    def module(self, name: str) -> ModuleInfo | None:
        """분석된 모듈. 없으면 None."""
        return next((m for m in self.analysis.modules if m.module == name), None)

    def public_function_count(self) -> int:
        """스펙 커버리지(R3.5)의 분모: 공개 함수·메서드 수."""
        return sum(1 for f in self.analysis.functions() if f.is_public)


def build_spec_context(root: str | Path, settings: Settings) -> SpecContext:
    """대상 프로젝트(워크스페이스)에서 SpecAgent 도구에 필요한 객체를 만든다.

    설정값(`SO_USE_REQUIREMENT_DOCS`, `SO_REQ_ID_PATTERNS`, `SO_MIN_QUOTE_CHARS`,
    `SO_LEAK_MIN_LINE_CHARS`)을 여기서 연결한다.
    """
    root_path = Path(root).resolve()
    analysis = analyze_project(root_path)
    sources = {
        m.path: (root_path / m.path).read_text(encoding="utf-8-sig", errors="replace")
        for m in analysis.modules
    }
    index = ImplementationIndex.from_sources(sources, settings.leak_min_line_chars)
    docs = DocsIndex.build(root_path, settings.use_requirement_docs, settings.req_id_patterns)
    store = SpecStore(analysis, docs, min_quote_chars=settings.min_quote_chars)
    return SpecContext(analysis, sources, index, docs, store)


def leak_guard(index: ImplementationIndex) -> OutputGuard:
    """함수 본문 라인이 섞인 출력을 막는 검사기. 차단 이유에는 막힌 내용을 다시 넣지 않는다."""

    def guard(text: str) -> str | None:
        leaks = find_implementation_leaks(text, index)
        if not leaks:
            return None
        return f"구현 본문으로 보이는 {len(leaks)}줄이 포함되어 있다"

    return guard


# ---------------------------------------------------------------------------
# 도구 입력
# ---------------------------------------------------------------------------


class ModuleInput(ToolInput):
    module: str  # 점 표기 모듈 이름. 예: "shopcalc.discount"


class DocsInput(ToolInput):
    path: str | None = None  # 비우면 탐지된 문서 목록, 주면 그 문서 내용


class RequirementsInput(ToolInput):
    doc: str | None = None  # 비우면 모든 요구사항 문서


class SubmitSpecInput(ToolInput):
    module: str
    function: str  # 모듈 안 이름. 메서드는 "Cart.total"
    preconditions: list[str] | None = None
    items: list[dict[str, Any]] = []  # design §8 항목. 비우면 "스펙 없음"(R3.4)


# ---------------------------------------------------------------------------
# 등록
# ---------------------------------------------------------------------------


def register_spec_tools(registry: ToolRegistry, ctx: SpecContext, bus: EventBus) -> None:
    """SpecAgent 도구를 spec 역할에만 등록하고, spec 역할 출력에 누수 점검을 건다."""

    def list_interfaces(args: NoInput) -> ToolResult:
        modules = []
        for m in ctx.analysis.modules:
            public = [f.qualname for f in m.functions if f.is_public]
            status = {}
            for name in public:
                spec = ctx.store.function_spec(m.module, name)
                status[name] = spec.status if spec is not None else "pending"
            modules.append({"module": m.module, "public_functions": len(public), "spec": status})
        return ToolResult(ok=True, summary=f"모듈 {len(modules)}개", data={"modules": modules})

    def read_interface(args: ModuleInput) -> ToolResult:
        info = ctx.module(args.module)
        if info is None:
            return ToolResult.fail(f"모듈 '{args.module}'이 없다. list_interfaces로 확인하라")
        view = public_view(ctx.sources[info.path])
        return ToolResult(ok=True, summary=f"{args.module} 공개 인터페이스", data=view)

    def read_docs(args: DocsInput) -> ToolResult:
        if args.path is None:
            docs = [d.model_dump() for d in ctx.docs.docs]
            return ToolResult(
                ok=True,
                summary=f"문서 {len(docs)}개 (rank가 작을수록 우선하는 근거)",
                data={"docs": docs, "requirement_count": len(ctx.docs.requirements)},
            )
        content = ctx.docs.read(args.path)
        if content is None:
            return ToolResult.fail(
                f"'{args.path}'는 읽을 수 있는 문서가 아니다. 경로 없이 호출해 목록을 확인하라"
            )
        return ToolResult(ok=True, summary=args.path, data=content)

    def list_requirements(args: RequirementsInput) -> ToolResult:
        reqs = ctx.docs.requirements
        if args.doc is not None:
            reqs = [r for r in reqs if r.source == args.doc]
        if not reqs:
            note = "요구사항이 없다. README·docs·독스트링·시그니처를 근거로 삼아라"
            return ToolResult(ok=True, summary=note, data={"requirements": []})
        data = [r.model_dump() for r in reqs]
        return ToolResult(ok=True, summary=f"요구사항 {len(data)}개", data={"requirements": data})

    def submit_spec(args: SubmitSpecInput) -> ToolResult:
        result = ctx.store.submit(args.module, args.function, args.preconditions, args.items)
        if result.ok:
            bus.emit(
                "spec_submitted", _submitted_event(ctx, result.module, result.function, result)
            )
        if not result.ok:
            return ToolResult.fail(result.error or "제출 실패", data=result.model_dump())
        summary = (
            f"수락 {len(result.accepted)}, 거부 {len(result.rejected)}, 경고 {len(result.warnings)}"
        )
        return ToolResult(ok=True, summary=summary, data=result.model_dump())

    tools = [
        Tool(
            "list_interfaces",
            "모듈 목록과 모듈별 공개 함수 수, 함수별 스펙 작성 현황을 본다.",
            NoInput,
            list_interfaces,
        ),
        Tool(
            "read_interface",
            "모듈의 공개 인터페이스(시그니처, 타입 힌트, 독스트링, 클래스 구조)를 본다. "
            "함수 본문과 상수 값은 보이지 않는다.",
            ModuleInput,
            read_interface,
        ),
        Tool(
            "read_docs",
            "path 없이 부르면 근거 문서 목록(종류, 순위)을, path를 주면 그 문서 내용을 본다.",
            DocsInput,
            read_docs,
        ),
        Tool(
            "list_requirements",
            "요구사항 문서에서 뽑은 요구사항 ID와 문장을 본다. req_ref에는 이 ID만 쓸 수 있다.",
            RequirementsInput,
            list_requirements,
        ),
        Tool(
            "submit_spec",
            "함수 하나의 스펙(사전조건, 항목들)을 제출한다. 항목마다 근거 인용을 검증해 "
            "수락·거부와 이유를 돌려준다. items를 비우면 '스펙 없음'으로 기록된다.",
            SubmitSpecInput,
            submit_spec,
        ),
    ]
    for tool in tools:
        registry.register(tool, roles=["spec"])
    registry.set_output_guard("spec", leak_guard(ctx.index))


def _submitted_event(ctx: SpecContext, module: str, function: str, result: Any) -> dict[str, Any]:
    """`spec_submitted` 이벤트 데이터 (design §13)."""
    items = [ctx.store.item(item_id) for item_id in result.accepted]
    accepted_items = [i for i in items if i is not None]
    kinds = Counter(i.kind for i in accepted_items)
    total = ctx.public_function_count()
    return {
        "function": f"{module}.{function}",
        "accepted": result.accepted,
        "rejected": [r.model_dump() for r in result.rejected],
        "kinds": dict(kinds),
        "req_refs": sorted({i.req_ref for i in accepted_items if i.req_ref}),
        "conflicts": [
            {"item": i.id, "source": c.source, "quote": c.quote}
            for i in accepted_items
            for c in i.conflicts
        ],
        "spec_coverage": len(ctx.store.specified_functions()) / total if total else 0.0,
    }
