"""agent.tools.verdict 테스트 (R7.3, R7.4, design §10)."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agent.docs_index import DocsIndex
from agent.tools.analyzer import analyze_project
from agent.tools.registry import ToolRegistry, ToolResult
from agent.tools.verdict import (
    VerdictInput,
    find_quote_source,
    register_verdict_tools,
    validate_verdict,
)

REQUIREMENTS = """\
# 요구사항

- R2.1 WHEN 주문 금액이 10만 원 이상이면 THE SYSTEM SHALL 10% 할인한다.
"""

SOURCE = '''\
"""가격 계산 모듈."""


def apply_discount(price: int) -> int:
    """할인을 적용한다. 할인 후 금액은 음수가 될 수 없다."""
    if price > 100000:
        return int(price * 0.9)
    return price


def _helper() -> None:
    """내부 전용 규칙: 모든 금액은 정수 원 단위다."""
'''

BUG = {
    "verdict": "SUSPECTED_BUG",
    "reasoning": "문서는 10만 원 '이상'인데 구현은 초과만 할인한다.",
    "evidence_quotes": ["주문 금액이 10만 원 이상이면 THE SYSTEM SHALL 10% 할인한다"],
    "expected": "apply_discount(100000) == 90000",
    "actual": "100000",
    "repro": "assert apply_discount(100000) == 90000",
}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    files = {
        "docs/requirements.md": REQUIREMENTS,
        "README.md": "# shop\n주문은 장바구니 단위로 계산한다.\n",
        "shop/__init__.py": "",
        "shop/pricing.py": SOURCE,
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


class Judge:
    def __init__(self, root: Path, min_quote_chars: int = 8) -> None:
        self.docs = DocsIndex.build(root)
        self.analysis = analyze_project(root)
        self.min_quote_chars = min_quote_chars
        self.registry = ToolRegistry()
        register_verdict_tools(self.registry, self.docs, self.analysis, min_quote_chars)

    def check(self, **overrides: Any) -> Any:
        verdict = VerdictInput.model_validate({**BUG, **overrides})
        return validate_verdict(verdict, self.docs, self.analysis, self.min_quote_chars)

    def submit(self, role: str = "judge", **overrides: Any) -> ToolResult:
        args = {**BUG, **overrides}
        return asyncio.run(self.registry.dispatch(role, "submit_verdict", args))  # type: ignore[arg-type]


@pytest.fixture
def judge(project: Path) -> Judge:
    return Judge(project)


# ---------------------------------------------------------------------------
# SUSPECTED_BUG: 문서 인용 필수 (R7.4)
# ---------------------------------------------------------------------------


@pytest.mark.req("R7.4")
def test_suspected_bug_with_requirement_quote_is_accepted(judge: Judge) -> None:
    check = judge.check()

    assert check.ok, check.errors
    assert check.verified[0].source == "docs/requirements.md"


@pytest.mark.req("R7.4")
def test_quote_matching_ignores_markdown_and_whitespace(judge: Judge) -> None:
    check = judge.check(evidence_quotes=["주문 금액이 **10만 원 이상**이면\n  THE SYSTEM SHALL"])

    assert check.ok, check.errors


@pytest.mark.req("R7.4")
def test_suspected_bug_with_public_docstring_quote_is_accepted(judge: Judge) -> None:
    check = judge.check(evidence_quotes=["할인 후 금액은 음수가 될 수 없다"])

    assert check.ok, check.errors
    assert check.verified[0].source == "docstring"


@pytest.mark.req("R7.4")
def test_suspected_bug_with_fabricated_quote_is_rejected(judge: Judge) -> None:
    check = judge.check(evidence_quotes=["VIP 고객은 항상 20% 할인받는다"])

    assert not check.ok
    assert any("문서" in e for e in check.errors)
    assert check.verified == []


@pytest.mark.req("R7.4")
def test_suspected_bug_citing_only_implementation_is_rejected(judge: Judge) -> None:
    """구현 코드나 실패 출력만으로는 버그라고 할 수 없다."""
    check = judge.check(
        evidence_quotes=["if price > 100000:", "AssertionError: assert 100000 == 90000"]
    )

    assert not check.ok
    assert check.verified == []


@pytest.mark.req("R7.4")
def test_private_docstring_is_not_evidence(judge: Judge) -> None:
    check = judge.check(evidence_quotes=["모든 금액은 정수 원 단위다"])

    assert not check.ok


@pytest.mark.req("R7.4")
def test_one_documented_quote_is_enough_among_others(judge: Judge) -> None:
    check = judge.check(
        evidence_quotes=["if price > 100000:", "주문 금액이 10만 원 이상이면 THE SYSTEM SHALL"]
    )

    assert check.ok, check.errors
    assert [v.source for v in check.verified] == ["docs/requirements.md"]


@pytest.mark.req("R7.4")
def test_short_quote_is_rejected(judge: Judge) -> None:
    check = judge.check(evidence_quotes=["10만 원"])

    assert not check.ok
    assert any("너무 짧다" in e for e in check.errors)


@pytest.mark.req("R7.4")
@pytest.mark.parametrize("quote", ["**10만 원**", "``````할인", "__10% 할인__"])
def test_markup_cannot_inflate_short_quote(judge: Judge, quote: str) -> None:
    """길이는 마크다운 강조를 지운 뒤에 잰다 (대조와 같은 기준)."""
    check = judge.check(evidence_quotes=[quote])

    assert not check.ok
    assert any("너무 짧다" in e for e in check.errors)


@pytest.mark.req("R7.4")
def test_markup_only_quote_counts_as_no_quote(judge: Judge) -> None:
    check = judge.check(verdict="TEST_ERROR", evidence_quotes=["********", "``  ``"])

    assert not check.ok
    assert any("evidence_quotes" in e for e in check.errors)


@pytest.mark.req("R7.4")
def test_min_quote_chars_is_configurable(project: Path) -> None:
    judge = Judge(project, min_quote_chars=100)

    assert not judge.check().ok


@pytest.mark.req("R7.4")
def test_hidden_requirement_doc_is_not_evidence(project: Path) -> None:
    """요구사항 문서를 끈 런(R3.10)에서는 그 문서를 근거로 쓸 수 없다."""
    judge = Judge(project)
    judge.docs = DocsIndex.build(project, use_requirement_docs=False)

    assert not judge.check().ok
    assert find_quote_source("주문 금액이 10만 원 이상이면", judge.docs, judge.analysis) is None


@pytest.mark.req("R7.3")
@pytest.mark.parametrize("field", ["expected", "actual", "repro"])
def test_suspected_bug_requires_expected_actual_repro(judge: Judge, field: str) -> None:
    missing = judge.check(**{field: None})
    blank = judge.check(**{field: "  "})

    assert not missing.ok and not blank.ok
    assert any(field in e for e in missing.errors)


# ---------------------------------------------------------------------------
# 다른 판정 (R7.3, R7.4)
# ---------------------------------------------------------------------------


@pytest.mark.req("R7.3")
@pytest.mark.parametrize("kind", ["TEST_ERROR", "SPEC_ERROR", "INCONCLUSIVE"])
def test_other_verdicts_may_cite_test_or_source(judge: Judge, kind: str) -> None:
    """TEST_ERROR 등은 테스트 코드·실패 출력·구현을 인용해도 된다. expected 등도 필요 없다."""
    check = judge.check(
        verdict=kind,
        evidence_quotes=["assert apply_discount(100000) == 9000"],
        expected=None,
        actual=None,
        repro=None,
    )

    assert check.ok, check.errors


@pytest.mark.req("R7.4")
@pytest.mark.parametrize("kind", ["TEST_ERROR", "SPEC_ERROR", "SUSPECTED_BUG", "INCONCLUSIVE"])
def test_every_verdict_requires_a_quote(judge: Judge, kind: str) -> None:
    for quotes in ([], ["   "]):
        check = judge.check(verdict=kind, evidence_quotes=quotes)

        assert not check.ok
        assert any("evidence_quotes" in e for e in check.errors)


@pytest.mark.req("R7.3")
def test_empty_reasoning_is_rejected(judge: Judge) -> None:
    check = judge.check(verdict="TEST_ERROR", reasoning=" ")

    assert not check.ok


# ---------------------------------------------------------------------------
# 도구
# ---------------------------------------------------------------------------


@pytest.mark.req("R7.3")
def test_tool_is_judge_only(judge: Judge) -> None:
    assert judge.registry.tool_names("judge") == ["submit_verdict"]
    for role in ("spec", "test", "single"):
        assert not judge.submit(role=role).ok


@pytest.mark.req("R7.4")
def test_accepted_verdict_ends_the_judge_loop(judge: Judge) -> None:
    result = judge.submit()

    assert result.ok and result.terminal
    assert result.data["verdict"] == "SUSPECTED_BUG"
    assert result.data["verified_quotes"][0]["source"] == "docs/requirements.md"


@pytest.mark.req("R7.4")
def test_rejected_verdict_goes_back_to_judge(judge: Judge) -> None:
    result = judge.submit(evidence_quotes=["VIP 고객은 항상 20% 할인받는다"])

    assert not result.ok
    assert not result.terminal  # 루프는 끝나지 않고 Judge가 다시 제출한다
    assert "다시 제출" in result.summary


@pytest.mark.req("R7.3")
def test_unknown_verdict_kind_is_input_error(judge: Judge) -> None:
    result = judge.submit(verdict="PROBABLY_FINE")

    assert not result.ok and not result.terminal
    assert "입력 오류" in result.summary
