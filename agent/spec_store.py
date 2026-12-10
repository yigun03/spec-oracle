"""스펙 저장·조회·검증 (tasks 4.2, R3.3, R3.7, R3.8). 형식과 규칙은 design §8이다.

SpecAgent가 낸 스펙 항목마다 근거 인용이 실제 출처(문서, 공개 독스트링, 시그니처)에
있는지 문자열 대조로 확인하고, 근거 없는 항목은 거부한다. 이 모듈은 상태만 가지며
이벤트는 호출하는 도구 계층이 발행한다 (design §8 "구현 세부").
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from agent.docs_index import RANK, DocsIndex
from agent.tools.analyzer import FunctionInfo, ModuleInfo, ProjectAnalysis

Confidence = Literal["high", "medium", "low"]
ItemStatus = Literal["active", "invalidated"]
ItemKind = Literal["example", "property", "metamorphic", "raises"]

KIND_PREFIX: dict[str, str] = {"example": "E", "property": "P", "metamorphic": "M", "raises": "X"}
DOCSTRING_SOURCE = "docstring"
SIGNATURE_SOURCE = "signature"


# ---------------------------------------------------------------------------
# 스펙 모델 (design §8)
# ---------------------------------------------------------------------------


class Evidence(BaseModel):
    """근거 인용. `source`는 문서 경로, "docstring", "signature" 중 하나."""

    source: str
    quote: str


class _ItemBase(BaseModel):
    id: str = ""  # SpecStore가 매긴다
    req_ref: str | None = None
    evidence: Evidence
    conflicts: list[Evidence] = []
    confidence: Confidence
    status: ItemStatus = "active"
    invalidated_reason: str | None = None


class ExampleItem(_ItemBase):
    """입출력 예시."""

    kind: Literal["example"]
    input: dict[str, Any]
    expected: Any


class PropertyItem(_ItemBase):
    """항상 성립해야 하는 속성."""

    kind: Literal["property"]
    statement: str


class MetamorphicItem(_ItemBase):
    """입력 변형과 출력 사이의 관계."""

    kind: Literal["metamorphic"]
    transform: str
    relation: str


class RaisesItem(_ItemBase):
    """예외 조건."""

    kind: Literal["raises"]
    when: str
    exception: str


SpecItem = Annotated[
    ExampleItem | PropertyItem | MetamorphicItem | RaisesItem, Field(discriminator="kind")
]
_ITEM_ADAPTER: TypeAdapter[SpecItem] = TypeAdapter(SpecItem)


class FunctionSpec(BaseModel):
    """함수 하나의 스펙."""

    name: str  # 모듈 안 qualname. 메서드는 "Cart.total"
    signature: str
    status: Literal["specified", "no_spec"]
    preconditions: list[str] = []
    items: list[SpecItem] = []


class ModuleSpec(BaseModel):
    """`specs/<module>.json` 한 파일."""

    module: str
    functions: list[FunctionSpec] = []


class Rejection(BaseModel):
    """거부된 항목과 이유. `index`는 제출한 items 목록의 위치."""

    index: int
    reason: str


class SubmitResult(BaseModel):
    """`submit` 결과. `submit_spec` 도구의 출력과 `spec_submitted` 이벤트의 재료다."""

    ok: bool
    module: str
    function: str
    accepted: list[str] = []  # 수락된 항목 ID
    rejected: list[Rejection] = []
    warnings: list[str] = []
    error: str | None = None  # 제출 전체가 거부된 이유


# ---------------------------------------------------------------------------
# 인용 대조
# ---------------------------------------------------------------------------

_MARKUP = re.compile(r"\*\*|__|`")


def normalize_quote(text: str) -> str:
    """대조용 정규화: 마크다운 강조 표시를 지우고 공백 묶음을 한 칸으로 바꾼다."""
    return " ".join(_MARKUP.sub("", text).split())


def quote_in(quote: str, text: str) -> bool:
    """정규화한 `quote`가 정규화한 `text` 안에 있는지."""
    needle = normalize_quote(quote)
    return bool(needle) and needle in normalize_quote(text)


def public_docstrings(info: ModuleInfo) -> list[str]:
    """공개 인터페이스 뷰에 보이는 독스트링만. private 함수의 독스트링은 근거로 쓰지 않는다.

    스펙 항목(§8)과 `SUSPECTED_BUG` 판정(§10)의 근거 대조가 같이 쓴다.
    """
    texts = [info.docstring] if info.docstring else []
    texts += [c.docstring for c in info.classes if c.is_public and c.docstring]
    texts += [f.docstring for f in info.functions if f.is_public and f.docstring]
    return texts


# ---------------------------------------------------------------------------
# 저장소
# ---------------------------------------------------------------------------


class SpecStore:
    """스펙 항목의 검증, 저장, 조회, 무효화."""

    def __init__(
        self, analysis: ProjectAnalysis, docs: DocsIndex, min_quote_chars: int = 8
    ) -> None:
        self.analysis = analysis
        self.docs = docs
        self.min_quote_chars = min_quote_chars
        self._modules: dict[str, ModuleInfo] = {m.module: m for m in analysis.modules}
        self._specs: dict[str, ModuleSpec] = {}
        self._items: dict[str, SpecItem] = {}

    # -- 제출 ---------------------------------------------------------------

    def submit(
        self,
        module: str,
        function: str,
        preconditions: list[str] | None = None,
        items: list[dict[str, Any]] | None = None,
    ) -> SubmitResult:
        """함수 하나의 스펙을 검증해 저장한다. 근거가 확인된 항목만 수락한다 (R3.3)."""
        result = SubmitResult(ok=True, module=module, function=function)
        target = self._find_function(module, function)
        if target is None:
            result.ok = False
            result.error = (
                f"공개 함수 '{module}.{function}'를 찾을 수 없다. list_interfaces로 확인하라"
            )
            return result

        passed: list[SpecItem] = []
        for index, raw in enumerate(items or []):
            try:
                item = _ITEM_ADAPTER.validate_python(raw)
            except ValidationError as exc:
                result.rejected.append(Rejection(index=index, reason=_brief(exc)))
                continue
            reason = self._check_item(item, module, target)
            if reason is not None:
                result.rejected.append(Rejection(index=index, reason=reason))
                continue
            warning = self._req_ref_warning(item)
            if warning is not None:
                result.warnings.append(f"items[{index}]: {warning}")
            passed.append(item)

        # 항목을 냈는데 전부 거부됐으면 아무것도 저장하지 않는다.
        # 일부러 낸 "스펙 없음"(빈 items, R3.4)과 근거 부족을 구분하기 위해서다.
        if items and not passed:
            return result

        spec = self._function_spec(module, target)
        if preconditions is not None:
            spec.preconditions = list(preconditions)
        for item in passed:
            item.id = self._next_id(module, target, spec, item.kind)
            item.status = "active"
            item.invalidated_reason = None
            spec.items.append(item)
            self._items[item.id] = item
            result.accepted.append(item.id)

        spec.status = "specified" if spec.items else "no_spec"
        return result

    def _find_function(self, module: str, qualname: str) -> FunctionInfo | None:
        info = self._modules.get(module)
        if info is None:
            return None
        return next((f for f in info.functions if f.qualname == qualname and f.is_public), None)

    def _function_spec(self, module: str, target: FunctionInfo) -> FunctionSpec:
        mod_spec = self._specs.setdefault(module, ModuleSpec(module=module))
        for spec in mod_spec.functions:
            if spec.name == target.qualname:
                return spec
        spec = FunctionSpec(name=target.qualname, signature=target.signature, status="no_spec")
        mod_spec.functions.append(spec)
        return spec

    def _next_id(self, module: str, target: FunctionInfo, spec: FunctionSpec, kind: str) -> str:
        prefix = KIND_PREFIX[kind]
        count = sum(1 for item in spec.items if item.kind == kind)
        return f"{module}.{target.qualname}#{prefix}{count + 1}"

    # -- 항목 검증 ------------------------------------------------------------

    def _check_item(self, item: SpecItem, module: str, target: FunctionInfo) -> str | None:
        """항목을 거부할 이유. 문제가 없으면 None."""
        reason = self._check_evidence(item.evidence, module, target, "evidence")
        if reason is not None:
            return reason
        if item.evidence.source == SIGNATURE_SOURCE and item.confidence != "low":
            return "근거가 시그니처뿐인 항목은 confidence가 low여야 한다"

        if item.req_ref is not None and item.req_ref not in self.docs.requirement_ids():
            return (
                f"req_ref '{item.req_ref}'는 요구사항 문서에 없는 ID다. "
                "list_requirements로 확인하라"
            )

        base_rank = self._rank(item.evidence.source)
        for i, conflict in enumerate(item.conflicts):
            reason = self._check_evidence(conflict, module, target, f"conflicts[{i}]")
            if reason is not None:
                return reason
            if self._rank(conflict.source) < base_rank:
                return (
                    f"conflicts[{i}]의 출처 '{conflict.source}'가 evidence보다 순위가 높다. "
                    "순위 높은 문서를 evidence로 삼고 다른 쪽을 conflicts에 적어라"
                )
        return None

    def _check_evidence(
        self, evidence: Evidence, module: str, target: FunctionInfo, label: str
    ) -> str | None:
        quote = normalize_quote(evidence.quote)
        if len(quote) < self.min_quote_chars:
            return (
                f"{label}.quote가 너무 짧다 ({len(quote)}자). "
                f"출처의 문장을 {self.min_quote_chars}자 이상 그대로 옮겨라"
            )
        texts = self._source_texts(evidence.source, module, target)
        if texts is None:
            return (
                f"{label}.source '{evidence.source}'는 알 수 없는 출처다. "
                "read_docs의 문서 경로, 'docstring', 'signature' 중 하나를 써라"
            )
        if not any(quote_in(evidence.quote, text) for text in texts):
            return f"{label}.quote가 '{evidence.source}'에 없다. 지어내지 말고 그대로 옮겨라"
        return None

    def _source_texts(self, source: str, module: str, target: FunctionInfo) -> list[str] | None:
        """출처에서 대조할 텍스트들. 알 수 없는 출처면 None."""
        if source == SIGNATURE_SOURCE:
            return [f"{target.qualname}{target.signature}"]
        if source == DOCSTRING_SOURCE:
            return self._public_docstrings(module)
        content = self.docs.read(source)
        return None if content is None else [content]

    def _public_docstrings(self, module: str) -> list[str]:
        return public_docstrings(self._modules[module])

    def _rank(self, source: str) -> int:
        if source == DOCSTRING_SOURCE:
            return RANK["docstring"]
        if source == SIGNATURE_SOURCE:
            return RANK["signature"]
        doc = self.docs.get(source)
        return doc.rank if doc is not None else RANK["signature"]

    def _req_ref_warning(self, item: SpecItem) -> str | None:
        doc = self.docs.get(item.evidence.source)
        if item.req_ref is not None or doc is None or doc.kind != "requirements":
            return None
        if not any(r.source == doc.path for r in self.docs.requirements):
            return None
        return "요구사항 문서를 근거로 삼았지만 req_ref가 없다. 해당 요구사항 ID를 달아라"

    # -- 조회와 무효화 ---------------------------------------------------------

    def item(self, item_id: str) -> SpecItem | None:
        """ID로 항목 하나. 무효화된 항목도 돌려준다."""
        return self._items.get(item_id)

    def active_item(self, item_id: str) -> SpecItem | None:
        """`spec_ref` 검증용. 활성 항목만 돌려준다 (R4.2)."""
        item = self._items.get(item_id)
        return item if item is not None and item.status == "active" else None

    def function_spec(self, module: str, qualname: str) -> FunctionSpec | None:
        """함수의 스펙. 아직 제출되지 않았으면 None."""
        mod_spec = self._specs.get(module)
        if mod_spec is None:
            return None
        return next((f for f in mod_spec.functions if f.name == qualname), None)

    def module_spec(self, module: str, include_invalidated: bool = False) -> ModuleSpec | None:
        """모듈의 스펙. 기본은 무효화 항목을 뺀 사본이다 (`read_spec`용)."""
        mod_spec = self._specs.get(module)
        if mod_spec is None:
            return None
        if include_invalidated:
            return mod_spec.model_copy(deep=True)
        copy = mod_spec.model_copy(deep=True)
        for fn in copy.functions:
            fn.items = [i for i in fn.items if i.status == "active"]
        return copy

    def modules(self) -> list[str]:
        """스펙이 하나라도 제출된 모듈."""
        return sorted(self._specs)

    def specified_functions(self) -> set[str]:
        """활성 항목이 하나 이상인 함수의 qualified name. 스펙 커버리지(R3.5) 재료."""
        return {
            f"{m.module}.{fn.name}"
            for m in self._specs.values()
            for fn in m.functions
            if any(i.status == "active" for i in fn.items)
        }

    def invalidate(self, item_id: str, reason: str) -> bool:
        """`SPEC_ERROR` 판정 뒤 항목을 무효화한다. 없는 ID면 False."""
        item = self._items.get(item_id)
        if item is None:
            return False
        item.status = "invalidated"
        item.invalidated_reason = reason
        return True

    # -- 저장과 불러오기 -------------------------------------------------------

    def save(self, specs_dir: str | Path) -> list[Path]:
        """`specs/<module>.json`으로 저장한다. 무효화 항목도 상태와 함께 남긴다."""
        out_dir = Path(specs_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        written = []
        for module, spec in sorted(self._specs.items()):
            path = out_dir / f"{module}.json"
            path.write_text(spec.model_dump_json(indent=2), encoding="utf-8")
            written.append(path)
        return written

    def load(self, specs_dir: str | Path) -> None:
        """저장한 스펙을 다시 읽는다 (리포트·리플레이용). 검증은 다시 하지 않는다."""
        for path in sorted(Path(specs_dir).glob("*.json")):
            spec = ModuleSpec.model_validate(json.loads(path.read_text(encoding="utf-8")))
            self._specs[spec.module] = spec
            for fn in spec.functions:
                for item in fn.items:
                    self._items[item.id] = item


def _brief(exc: ValidationError) -> str:
    """LLM에게 돌려줄 짧은 검증 오류 요약."""
    parts = []
    for err in exc.errors()[:3]:
        loc = ".".join(str(p) for p in err["loc"])
        parts.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return "형식 오류 — " + "; ".join(parts)
