"""agent.spec_store 테스트 (R3.3, R3.7, R3.8, design §8)."""

from pathlib import Path
from typing import Any

import pytest

from agent.docs_index import DocsIndex
from agent.spec_store import SpecStore, normalize_quote, quote_in
from agent.tools.analyzer import analyze_project

REQUIREMENTS = """\
# 쇼핑몰 요구사항

## R2. 할인
- R2.1 WHEN 주문 금액이 **10만 원 이상**이면 THE SYSTEM SHALL 10% 할인한다.
- R2.3 THE SYSTEM SHALL 할인 금액은 원 단위로 내림한다.
"""

README = "# shop\n\n할인 후 금액은 원가를 넘거나 음수가 될 수 없다.\n"

SOURCE = '''\
"""가격 계산 모듈."""


def apply_discount(price: int, rate: float = 0.1) -> int:
    """할인을 적용한다. 10만 원 초과 주문에만 할인한다.

    Raises:
        ValueError: 가격이 음수일 때
    """
    if price < 0:
        raise ValueError("price must not be negative")
    return int(price * (1 - rate))


class Cart:
    """여러 상품을 담는 장바구니."""

    def total(self) -> int:
        """수량을 반영한 합계를 돌려준다."""
        return 0


def _secret(x: int) -> int:
    """비공개 함수의 독스트링은 근거가 될 수 없다."""
    return x
'''


@pytest.fixture
def project(tmp_path: Path) -> Path:
    files = {
        "docs/requirements.md": REQUIREMENTS,
        "README.md": README,
        "shop/__init__.py": "",
        "shop/pricing.py": SOURCE,
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


@pytest.fixture
def store(project: Path) -> SpecStore:
    return SpecStore(analyze_project(project), DocsIndex.build(project))


def example(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": "example",
        "req_ref": "R2.1",
        "input": {"price": 100000},
        "expected": 90000,
        "evidence": {
            "source": "docs/requirements.md",
            "quote": "주문 금액이 10만 원 이상이면 THE SYSTEM SHALL 10% 할인한다",
        },
        "confidence": "high",
    }
    item.update(overrides)
    return item


# ---------------------------------------------------------------------------
# 인용 대조 (R3.3)
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.3")
def test_normalize_ignores_whitespace_and_markdown_emphasis() -> None:
    assert normalize_quote("  10만 원\n  **이상**이면 `x`  ") == "10만 원 이상이면 x"
    assert quote_in("10만 원 이상이면", "주문 금액이 **10만 원 이상**이면 할인")
    assert not quote_in("10만 원 초과", "주문 금액이 10만 원 이상이면")
    assert not quote_in("   ", "아무 문서")


@pytest.mark.req("R3.3")
def test_accepts_item_whose_quote_exists_in_document(store: SpecStore) -> None:
    result = store.submit("shop.pricing", "apply_discount", ["price >= 0"], [example()])

    assert result.ok
    assert result.accepted == ["shop.pricing.apply_discount#E1"]
    assert result.rejected == []
    item = store.active_item("shop.pricing.apply_discount#E1")
    assert item is not None and item.kind == "example" and item.expected == 90000
    spec = store.function_spec("shop.pricing", "apply_discount")
    assert spec is not None
    assert spec.status == "specified"
    assert spec.preconditions == ["price >= 0"]
    assert spec.signature == "(price: int, rate: float=0.1) -> int"


@pytest.mark.req("R3.3")
def test_rejects_fabricated_quote(store: SpecStore) -> None:
    fake = example(
        evidence={"source": "docs/requirements.md", "quote": "VIP 회원은 20% 추가 할인한다"}
    )

    result = store.submit("shop.pricing", "apply_discount", None, [fake])

    assert result.accepted == []
    assert result.rejected[0].index == 0
    assert "없다" in result.rejected[0].reason
    assert store.specified_functions() == set()


@pytest.mark.req("R3.3")
def test_rejects_too_short_quote(store: SpecStore) -> None:
    short = example(evidence={"source": "docs/requirements.md", "quote": " 할인 "})

    result = store.submit("shop.pricing", "apply_discount", None, [short])

    assert "너무 짧다" in result.rejected[0].reason


@pytest.mark.req("R3.3")
def test_min_quote_chars_is_configurable(project: Path) -> None:
    store = SpecStore(analyze_project(project), DocsIndex.build(project), min_quote_chars=100)

    result = store.submit("shop.pricing", "apply_discount", None, [example()])

    assert "너무 짧다" in result.rejected[0].reason


@pytest.mark.req("R3.3")
def test_rejects_missing_evidence_and_unknown_kind(store: SpecStore) -> None:
    no_evidence = example()
    del no_evidence["evidence"]
    unknown_kind = example(kind="guess")
    no_confidence = example()
    del no_confidence["confidence"]

    result = store.submit(
        "shop.pricing", "apply_discount", None, [no_evidence, unknown_kind, no_confidence]
    )

    assert result.accepted == []
    assert [r.index for r in result.rejected] == [0, 1, 2]
    assert all(r.reason.startswith("형식 오류") for r in result.rejected)


@pytest.mark.req("R3.3")
def test_rejects_source_outside_discovered_docs(store: SpecStore) -> None:
    for source in ("shop/pricing.py", "CHANGELOG.md", "../README.md"):
        item = example(evidence={"source": source, "quote": "price must not be negative"})

        result = store.submit("shop.pricing", "apply_discount", None, [item])

        assert "알 수 없는 출처" in result.rejected[0].reason, source


@pytest.mark.req("R3.3")
def test_docstring_evidence_uses_only_public_docstrings(store: SpecStore) -> None:
    own = example(
        req_ref=None,
        evidence={"source": "docstring", "quote": "ValueError: 가격이 음수일 때"},
        confidence="high",
        kind="raises",
        when="price < 0",
        exception="ValueError",
    )
    class_doc = example(
        req_ref=None,
        evidence={"source": "docstring", "quote": "여러 상품을 담는 장바구니"},
        confidence="medium",
    )
    private_doc = example(
        req_ref=None,
        evidence={"source": "docstring", "quote": "비공개 함수의 독스트링은 근거가 될 수 없다"},
    )
    body_text = example(
        req_ref=None,
        evidence={"source": "docstring", "quote": "price must not be negative"},
    )

    result = store.submit(
        "shop.pricing", "apply_discount", None, [own, class_doc, private_doc, body_text]
    )

    assert result.accepted == [
        "shop.pricing.apply_discount#X1",
        "shop.pricing.apply_discount#E1",
    ]
    assert [r.index for r in result.rejected] == [2, 3]


@pytest.mark.req("R3.3")
def test_signature_only_evidence_must_be_low_confidence(store: SpecStore) -> None:
    sig = {"source": "signature", "quote": "apply_discount(price: int"}
    high = example(req_ref=None, evidence=sig, confidence="high")
    low = example(req_ref=None, evidence=sig, confidence="low")
    wrong = example(
        req_ref=None,
        evidence={"source": "signature", "quote": "total(self) -> int"},
        confidence="low",
    )

    result = store.submit("shop.pricing", "apply_discount", None, [high, low, wrong])

    assert result.accepted == ["shop.pricing.apply_discount#E1"]
    assert "low" in result.rejected[0].reason
    assert result.rejected[1].index == 2  # 다른 함수의 시그니처는 근거가 아니다


@pytest.mark.req("R3.3")
def test_all_item_kinds_are_stored_with_kind_prefixed_ids(store: SpecStore) -> None:
    readme = {"source": "README.md", "quote": "할인 후 금액은 원가를 넘거나 음수가 될 수 없다"}
    items = [
        example(),
        {
            "kind": "property",
            "statement": "0 <= 결과 <= price",
            "evidence": readme,
            "confidence": "high",
        },
        {
            "kind": "metamorphic",
            "transform": "rate를 0으로",
            "relation": "결과 == price",
            "evidence": readme,
            "confidence": "medium",
        },
        example(input={"price": 200000}, expected=180000),
    ]

    result = store.submit("shop.pricing", "apply_discount", None, items)

    assert result.accepted == [
        "shop.pricing.apply_discount#E1",
        "shop.pricing.apply_discount#P1",
        "shop.pricing.apply_discount#M1",
        "shop.pricing.apply_discount#E2",
    ]


# ---------------------------------------------------------------------------
# 대상 함수와 상태
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.3")
def test_rejects_unknown_or_private_function(store: SpecStore) -> None:
    for module, function in [
        ("shop.pricing", "no_such"),
        ("shop.pricing", "_secret"),
        ("shop.nowhere", "apply_discount"),
    ]:
        result = store.submit(module, function, None, [example()])

        assert not result.ok
        assert result.error is not None
    assert store.modules() == []


@pytest.mark.req("R3.4")
def test_submitting_no_items_marks_function_as_no_spec(store: SpecStore) -> None:
    result = store.submit("shop.pricing", "Cart.total", None, [])

    assert result.ok
    spec = store.function_spec("shop.pricing", "Cart.total")
    assert spec is not None and spec.status == "no_spec"


@pytest.mark.req("R3.4")
def test_all_rejected_submission_is_not_recorded_as_no_spec(store: SpecStore) -> None:
    """근거가 없어 전부 거부된 것과 일부러 낸 "스펙 없음"을 구분한다."""
    fake = example(evidence={"source": "docs/requirements.md", "quote": "지어낸 문장입니다만"})

    result = store.submit("shop.pricing", "apply_discount", ["price >= 0"], [fake])

    assert result.rejected
    assert store.function_spec("shop.pricing", "apply_discount") is None
    assert store.modules() == []


def test_resubmission_with_no_items_keeps_specified_status(store: SpecStore) -> None:
    store.submit("shop.pricing", "apply_discount", None, [example()])

    store.submit("shop.pricing", "apply_discount", ["price >= 0"], [])

    spec = store.function_spec("shop.pricing", "apply_discount")
    assert spec is not None and spec.status == "specified"
    assert spec.preconditions == ["price >= 0"]


def test_resubmission_appends_and_keeps_existing_ids(store: SpecStore) -> None:
    store.submit("shop.pricing", "apply_discount", None, [example()])

    second = store.submit("shop.pricing", "apply_discount", None, [example(expected=1)])

    assert second.accepted == ["shop.pricing.apply_discount#E2"]
    assert store.active_item("shop.pricing.apply_discount#E1") is not None


@pytest.mark.req("R7.3")
def test_invalidate_hides_item_from_read_but_keeps_record(store: SpecStore) -> None:
    store.submit("shop.pricing", "apply_discount", None, [example()])
    item_id = "shop.pricing.apply_discount#E1"

    assert store.invalidate(item_id, "SPEC_ERROR: 이상/초과 해석 오류")
    assert not store.invalidate("nope#E1", "x")

    assert store.active_item(item_id) is None
    assert store.item(item_id) is not None
    assert store.item(item_id).status == "invalidated"
    visible = store.module_spec("shop.pricing")
    assert visible is not None and visible.functions[0].items == []
    full = store.module_spec("shop.pricing", include_invalidated=True)
    assert full is not None and full.functions[0].items[0].invalidated_reason
    assert store.specified_functions() == set()
    # 무효화된 번호는 다시 쓰지 않는다
    again = store.submit("shop.pricing", "apply_discount", None, [example()])
    assert again.accepted == ["shop.pricing.apply_discount#E2"]


def test_save_and_load_round_trip(store: SpecStore, project: Path, tmp_path: Path) -> None:
    store.submit("shop.pricing", "apply_discount", ["price >= 0"], [example()])
    store.invalidate("shop.pricing.apply_discount#E1", "SPEC_ERROR")
    store.submit("shop.pricing", "apply_discount", None, [example(expected=1)])

    written = store.save(tmp_path / "specs")

    assert [p.name for p in written] == ["shop.pricing.json"]
    loaded = SpecStore(analyze_project(project), DocsIndex.build(project))
    loaded.load(tmp_path / "specs")
    assert loaded.module_spec("shop.pricing", include_invalidated=True) == store.module_spec(
        "shop.pricing", include_invalidated=True
    )
    assert loaded.active_item("shop.pricing.apply_discount#E2") is not None
    assert loaded.active_item("shop.pricing.apply_discount#E1") is None


# ---------------------------------------------------------------------------
# 요구사항 연결 (R3.7)
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.7")
def test_rejects_unknown_req_ref(store: SpecStore) -> None:
    result = store.submit("shop.pricing", "apply_discount", None, [example(req_ref="R9.9")])

    assert result.accepted == []
    assert "R9.9" in result.rejected[0].reason


@pytest.mark.req("R3.7")
def test_warns_when_requirement_evidence_has_no_req_ref(store: SpecStore) -> None:
    readme_item = example(
        req_ref=None,
        evidence={"source": "README.md", "quote": "할인 후 금액은 원가를 넘거나 음수가 될 수 없다"},
    )

    result = store.submit(
        "shop.pricing", "apply_discount", None, [example(req_ref=None), readme_item]
    )

    assert len(result.accepted) == 2
    assert len(result.warnings) == 1
    assert result.warnings[0].startswith("items[0]")


@pytest.mark.req("R3.7")
def test_req_ref_is_rejected_when_requirement_docs_are_hidden(project: Path) -> None:
    store = SpecStore(
        analyze_project(project), DocsIndex.build(project, use_requirement_docs=False)
    )

    hidden_doc = store.submit("shop.pricing", "apply_discount", None, [example()])
    readme_ref = store.submit(
        "shop.pricing",
        "apply_discount",
        None,
        [example(evidence={"source": "README.md", "quote": "원가를 넘거나 음수가 될 수 없다"})],
    )

    assert "알 수 없는 출처" in hidden_doc.rejected[0].reason
    # README 인용은 진짜지만, 요구사항 문서를 숨겼으므로 R2.1은 없는 ID다
    assert "R2.1" in readme_ref.rejected[0].reason


@pytest.mark.req("R3.7")
def test_header_path_ids_are_valid_req_refs(tmp_path: Path) -> None:
    (tmp_path / "requirements.md").write_text(
        "## 할인 규칙\n10만 원 이상 구매 시 10% 할인한다.\n", encoding="utf-8"
    )
    (tmp_path / "shop.py").write_text(
        "def apply_discount(price: int) -> int:\n    return price\n", encoding="utf-8"
    )
    store = SpecStore(analyze_project(tmp_path), DocsIndex.build(tmp_path))

    result = store.submit(
        "shop",
        "apply_discount",
        None,
        [
            example(
                req_ref="requirements.md#할인-규칙",
                evidence={"source": "requirements.md", "quote": "10만 원 이상 구매 시 10% 할인"},
            )
        ],
    )

    assert result.accepted == ["shop.apply_discount#E1"]


# ---------------------------------------------------------------------------
# 문서 불일치 (R3.8)
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.8")
def test_records_conflict_with_lower_ranked_docstring(store: SpecStore) -> None:
    item = example(conflicts=[{"source": "docstring", "quote": "10만 원 초과 주문에만 할인한다"}])

    result = store.submit("shop.pricing", "apply_discount", None, [item])

    assert result.accepted == ["shop.pricing.apply_discount#E1"]
    stored = store.active_item("shop.pricing.apply_discount#E1")
    assert stored is not None
    assert stored.conflicts[0].quote == "10만 원 초과 주문에만 할인한다"


@pytest.mark.req("R3.8")
def test_rejects_conflict_quote_that_does_not_exist(store: SpecStore) -> None:
    item = example(conflicts=[{"source": "docstring", "quote": "10만 원 미만이면 할증한다"}])

    result = store.submit("shop.pricing", "apply_discount", None, [item])

    assert "conflicts[0].quote" in result.rejected[0].reason


@pytest.mark.req("R3.8")
def test_rejects_when_higher_ranked_doc_is_only_a_conflict(store: SpecStore) -> None:
    """독스트링을 기준으로 삼고 요구사항을 conflicts로 밀어내면 거부한다."""
    item = example(
        req_ref=None,
        expected=100000,
        evidence={"source": "docstring", "quote": "10만 원 초과 주문에만 할인한다"},
        conflicts=[
            {"source": "docs/requirements.md", "quote": "주문 금액이 10만 원 이상이면 THE SYSTEM"}
        ],
    )

    result = store.submit("shop.pricing", "apply_discount", None, [item])

    assert result.accepted == []
    assert "순위가 높다" in result.rejected[0].reason
