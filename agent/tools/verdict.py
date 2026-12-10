"""`submit_verdict` 형식·근거 검증 (tasks 4.6 일부, R7.3, R7.4, design §10).

Judge의 판정은 이 도구를 거쳐야만 나온다. 검증에 실패하면 `ok=False`로 Judge에게 돌아가고,
루프는 끝나지 않는다(성공했을 때만 terminal).

- 모든 판정은 근거 인용이 하나 이상 있어야 한다.
  인용은 최소 길이(§8, `SO_MIN_QUOTE_CHARS`)를 넘어야 한다.
- `SUSPECTED_BUG`는 `expected`, `actual`, `repro`가 있어야 하고, 인용 중 하나 이상이
  **문서**(탐지된 요구사항·설계·README·docs 문서, 공개 독스트링)에서 문자열 대조로 확인되어야 한다.
  구현 코드나 테스트 출력만 인용한 버그 주장은 거부한다.

판정 후 처리(수정 허가, 스펙 무효화, xfail)와 `verdict` 이벤트 발행은 판정 중계(4.7)가 맡는다.
`request_verdict`도 4.7과 함께 만든다.
"""

from __future__ import annotations

from pydantic import BaseModel

from agent.docs_index import DocsIndex
from agent.spec_store import DOCSTRING_SOURCE, normalize_quote, public_docstrings, quote_in
from agent.state import VerdictKind
from agent.tools.analyzer import ProjectAnalysis
from agent.tools.registry import Tool, ToolInput, ToolRegistry, ToolResult


class VerdictInput(ToolInput):
    """`submit_verdict` 입력 (design §10)."""

    verdict: VerdictKind
    reasoning: str
    evidence_quotes: list[str]
    expected: str | None = None  # SUSPECTED_BUG: 문서대로라면 나와야 하는 결과
    actual: str | None = None  # SUSPECTED_BUG: 실제 결과
    repro: str | None = None  # SUSPECTED_BUG: 최소 재현 코드 또는 반례


class VerifiedQuote(BaseModel):
    """문서에서 확인된 인용과 그 출처 (문서 경로 또는 "docstring")."""

    quote: str
    source: str


class VerdictCheck(BaseModel):
    """`validate_verdict` 결과."""

    ok: bool
    errors: list[str] = []
    verified: list[VerifiedQuote] = []  # 문서에서 확인된 인용


def find_quote_source(quote: str, docs: DocsIndex, analysis: ProjectAnalysis) -> str | None:
    """인용이 있는 문서 경로(근거 순위 순) 또는 "docstring". 어디에도 없으면 None."""
    for doc in sorted(docs.docs, key=lambda d: (d.rank, d.path)):
        content = docs.read(doc.path)
        if content is not None and quote_in(quote, content):
            return doc.path
    for module in analysis.modules:
        if any(quote_in(quote, text) for text in public_docstrings(module)):
            return DOCSTRING_SOURCE
    return None


def validate_verdict(
    verdict: VerdictInput,
    docs: DocsIndex,
    analysis: ProjectAnalysis,
    min_quote_chars: int = 8,
) -> VerdictCheck:
    """판정의 형식과 근거를 검증한다. 오류는 Judge가 고칠 수 있게 모두 모아 돌려준다."""
    errors: list[str] = []
    if not verdict.reasoning.strip():
        errors.append("reasoning이 비어 있다")

    # 길이와 빈칸 여부는 대조와 같은 정규화(마크다운 강조·공백 제거) 뒤에 잰다 (§8)
    quotes = [q for q in verdict.evidence_quotes if normalize_quote(q)]
    if not quotes:
        errors.append("evidence_quotes가 비어 있다. 판정에는 근거 인용이 하나 이상 필요하다(R7.4)")
    for quote in quotes:
        if len(normalize_quote(quote)) < min_quote_chars:
            errors.append(f"인용이 너무 짧다({min_quote_chars}자 이상): {quote!r}")

    verified: list[VerifiedQuote] = []
    for quote in quotes:
        source = find_quote_source(quote, docs, analysis)
        if source is not None:
            verified.append(VerifiedQuote(quote=quote, source=source))

    if verdict.verdict == "SUSPECTED_BUG":
        for field in ("expected", "actual", "repro"):
            value = getattr(verdict, field)
            if value is None or not value.strip():
                errors.append(f"SUSPECTED_BUG에는 {field}가 필요하다")
        long_enough = [v for v in verified if len(normalize_quote(v.quote)) >= min_quote_chars]
        if not long_enough:
            errors.append(
                "SUSPECTED_BUG는 문서(요구사항·설계·README·docs 문서 또는 공개 독스트링)에서 "
                "확인되는 인용이 하나 이상 필요하다. "
                "구현 코드나 테스트 출력만으로는 버그라고 할 수 없다"
            )

    return VerdictCheck(ok=not errors, errors=errors, verified=verified)


def register_verdict_tools(
    registry: ToolRegistry,
    docs: DocsIndex,
    analysis: ProjectAnalysis,
    min_quote_chars: int = 8,
) -> None:
    """`submit_verdict`를 judge 역할에 등록한다. 성공하면 Judge 루프를 끝낸다(terminal)."""

    def submit_verdict(args: VerdictInput) -> ToolResult:
        check = validate_verdict(args, docs, analysis, min_quote_chars)
        if not check.ok:
            return ToolResult.fail(
                "판정이 거부됐다. 고쳐서 다시 제출하라: " + "; ".join(check.errors),
                data=check.model_dump(),
            )
        data = {**args.model_dump(), "verified_quotes": [v.model_dump() for v in check.verified]}
        return ToolResult(ok=True, summary=f"판정 {args.verdict} 접수", data=data)

    registry.register(
        Tool(
            "submit_verdict",
            "판정을 제출한다. verdict, reasoning, evidence_quotes(근거 인용 목록)가 필요하고, "
            "SUSPECTED_BUG는 expected·actual·repro와 문서에서 확인되는 인용이 필요하다. "
            "검증에 실패하면 이유를 돌려주니 고쳐서 다시 제출하라.",
            VerdictInput,
            submit_verdict,
            terminal=True,
        ),
        roles=["judge"],
    )
