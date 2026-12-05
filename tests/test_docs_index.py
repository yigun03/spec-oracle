"""agent.docs_index 테스트 (R3.6, R3.10, design §2.1)."""

from pathlib import Path

import pytest

from agent.docs_index import (
    RANK,
    DocsIndex,
    classify,
    discover,
    extract_requirements,
    slugify,
)

ROOT = Path(__file__).resolve().parent.parent


def _make(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


REQ_DOC = """\
# 요구사항

## R2. 할인
**사용자 스토리**: 할인을 받고 싶다.

- R2.1 WHEN 주문 금액이 10만 원 이상이면 THE SYSTEM SHALL 10% 할인한다.
- R2.3 THE SYSTEM SHALL 할인 금액은 원 단위로 내림한다.
  - 예: 8,550.5원 → 8,550원
- **REQ-7**: 쿠폰은 1회만 적용한다.
- R2.4 할인 규칙은 R2.1과 R2.3을 따른다.

R2.1과 R2.3은 같이 적용된다.

| ID | 내용 |
|---|---|
| FR-1 | 배송비는 3,000원 |

```python
R9.9 = "코드 블록 안의 ID는 요구사항이 아니다"
```
"""


# ---------------------------------------------------------------------------
# 문서 탐지와 순위 (R3.6)
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.6")
@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("requirements.md", "requirements"),
        ("REQUIREMENTS.md", "requirements"),
        ("SPEC.md", "requirements"),
        ("SPEC-cart.md", "requirements"),
        ("pkg/requirements.md", "requirements"),
        ("docs/requirements-v2.md", "requirements"),
        ("docs/sub/requirements.md", "requirements"),
        (".kiro/specs/cart/requirements.md", "requirements"),
        ("design.md", "design"),
        ("docs/design-notes.md", "design"),
        (".kiro/specs/cart/design.md", "design"),
        ("CLAUDE.md", "agent_instructions"),
        ("AGENTS.md", "agent_instructions"),
        ("prompts/first.md", "agent_instructions"),
        ("README.md", "readme"),
        ("README.ko.md", "readme"),
        ("docs/README.md", "readme"),
        ("docs/guide/usage.md", "docs"),
        ("CHANGELOG.md", None),
        ("notes/todo.md", None),
        ("special.md", None),  # SPEC*는 대소문자를 구분한다
        ("requirements.txt", None),
        ("BUGS.md", None),
        ("docs/BUGS.md", None),
    ],
)
def test_classify_follows_design_table(path: str, kind: str | None) -> None:
    assert classify(path) == kind


@pytest.mark.req("R3.6")
def test_rank_order_requirements_over_docstring_over_signature() -> None:
    assert RANK["requirements"] < RANK["design"] == RANK["agent_instructions"]
    assert RANK["agent_instructions"] < RANK["readme"] == RANK["docs"]
    assert RANK["docs"] < RANK["docstring"] < RANK["signature"]


@pytest.mark.req("R3.6")
def test_discover_sorts_by_rank_and_skips_excluded_dirs(tmp_path: Path) -> None:
    root = _make(
        tmp_path,
        {
            "README.md": "# 소개",
            "docs/usage.md": "# 사용법",
            "docs/requirements.md": REQ_DOC,
            "CLAUDE.md": "# 지시",
            ".kiro/specs/a/requirements.md": "- R1 THE SYSTEM SHALL x",
            ".github/requirements.md": "숨김 디렉토리",
            "tests/requirements.md": "테스트 디렉토리",
            "node_modules/pkg/README.md": "의존성",
            "venv2/pyvenv.cfg": "",
            "venv2/README.md": "가상환경",
            "BUGS.md": "정답지",
        },
    )

    docs = discover(root)

    assert [(d.path, d.kind, d.rank) for d in docs] == [
        (".kiro/specs/a/requirements.md", "requirements", 1),
        ("docs/requirements.md", "requirements", 1),
        ("CLAUDE.md", "agent_instructions", 2),
        ("README.md", "readme", 3),
        ("docs/usage.md", "docs", 3),
    ]


@pytest.mark.req("R3.6")
def test_discover_can_hide_requirement_docs(tmp_path: Path) -> None:
    root = _make(tmp_path, {"docs/requirements.md": REQ_DOC, "README.md": "# 소개"})

    docs = discover(root, use_requirement_docs=False)

    assert [d.path for d in docs] == ["README.md"]


@pytest.mark.req("R3.6")
def test_index_reads_only_discovered_markdown(tmp_path: Path) -> None:
    root = _make(
        tmp_path,
        {"README.md": "# 소개\n본문", "pkg/core.py": "def f():\n    return 1\n"},
    )

    index = DocsIndex.build(root)

    assert index.read("README.md") == "# 소개\n본문"
    assert index.read("pkg/core.py") is None
    assert index.read("../README.md") is None
    assert index.get("README.md") is not None


# ---------------------------------------------------------------------------
# 요구사항 ID 추출 (design §2.1)
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.6")
def test_extracts_ids_defined_at_line_start() -> None:
    reqs = {r.id: r for r in extract_requirements(REQ_DOC, "docs/requirements.md")}

    assert list(reqs) == ["R2", "R2.1", "R2.3", "REQ-7", "R2.4", "FR-1"]
    assert reqs["R2"].text == "할인"
    assert reqs["R2.1"].text == "WHEN 주문 금액이 10만 원 이상이면 THE SYSTEM SHALL 10% 할인한다."
    assert reqs["R2.1"].line == 6
    assert reqs["R2.1"].source == "docs/requirements.md"
    assert reqs["REQ-7"].text == "쿠폰은 1회만 적용한다."
    assert reqs["FR-1"].text == "배송비는 3,000원"


@pytest.mark.req("R3.6")
def test_mid_sentence_and_code_block_ids_are_not_definitions() -> None:
    reqs = extract_requirements(REQ_DOC, "docs/requirements.md")
    ids = [r.id for r in reqs]

    # "R2.4 ... R2.1과 R2.3을 따른다", "R2.1과 R2.3은 같이" 는 R2.1을 다시 정의하지 않는다
    assert ids.count("R2.1") == 1
    assert next(r for r in reqs if r.id == "R2.1").line == 6
    assert "R9.9" not in ids


@pytest.mark.req("R3.6")
def test_sub_bullets_are_appended_and_ears_is_marked() -> None:
    reqs = {r.id: r for r in extract_requirements(REQ_DOC, "docs/requirements.md")}

    assert reqs["R2.3"].text.endswith("예: 8,550.5원 → 8,550원")
    assert reqs["R2.1"].is_ears and reqs["R2.3"].is_ears
    assert not reqs["REQ-7"].is_ears
    assert not reqs["R2"].is_ears


@pytest.mark.req("R3.6")
def test_custom_id_patterns() -> None:
    text = "- US-12 사용자는 로그인할 수 있다.\n- R1 무시된다\n"

    reqs = extract_requirements(text, "SPEC.md", patterns=[r"US-\d+"])

    assert [r.id for r in reqs] == ["US-12"]


@pytest.mark.req("R3.6")
def test_id_must_not_be_prefix_of_longer_word() -> None:
    text = "- R2D2 로봇\n- REQ-3a 이상한 ID\n- R5 정상\n"

    assert [r.id for r in extract_requirements(text, "requirements.md")] == ["R5"]


@pytest.mark.req("R3.6")
def test_header_paths_are_ids_when_doc_has_no_pattern_ids() -> None:
    text = (
        "# 쇼핑몰 요구사항\n\n"
        "## 할인 규칙\n10만 원 이상 구매 시 10% 할인한다.\n\n"
        "## 빈 섹션\n\n"
        "## 할인 규칙\n쿠폰은 1회만.\n"
    )

    reqs = extract_requirements(text, "requirements.md")

    assert [(r.id, r.text, r.line) for r in reqs] == [
        ("requirements.md#할인-규칙", "10만 원 이상 구매 시 10% 할인한다.", 3),
        ("requirements.md#할인-규칙-1", "쿠폰은 1회만.", 8),
    ]


def test_slugify_matches_github_anchor_style() -> None:
    assert slugify("할인 규칙") == "할인-규칙"
    assert slugify("R3. 스펙 추출 (블랙박스)") == "r3-스펙-추출-블랙박스"


@pytest.mark.req("R3.6")
def test_index_extracts_only_from_requirement_docs(tmp_path: Path) -> None:
    root = _make(
        tmp_path,
        {
            "docs/requirements.md": REQ_DOC,
            "README.md": "- R8.1 README에 있는 ID는 요구사항이 아니다",
        },
    )

    index = DocsIndex.build(root)

    assert index.has_requirement_docs()
    assert "R2.1" in index.requirement_ids()
    assert "R8.1" not in index.requirement_ids()
    summary = index.summary()
    assert summary["requirement_count"] == 6
    assert summary["docs"][0] == {"path": "docs/requirements.md", "kind": "requirements", "rank": 1}


@pytest.mark.req("R3.6")
def test_extracts_from_spec_oracle_own_requirements() -> None:
    """실제 EARS 문서에서도 동작하는지 SpecOracle 자신의 요구사항으로 확인한다."""
    index = DocsIndex.build(ROOT)
    reqs = {r.id: r for r in index.requirements}

    assert {"R3.6", "R3.10", "R7.5", "R17.2"} <= set(reqs)
    assert reqs["R3.6"].is_ears
    assert "TEST_ERROR" in reqs["R7.3"].text  # 하위 목록이 이어 붙는다


# ---------------------------------------------------------------------------
# 요구사항 문서가 없을 때 (R3.10)
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.10")
def test_works_without_requirement_docs(tmp_path: Path) -> None:
    root = _make(tmp_path, {"README.md": "# shop\n- R1 README의 목록", "docs/usage.md": "# 사용"})

    index = DocsIndex.build(root)

    assert not index.has_requirement_docs()
    assert index.requirements == []
    assert index.requirement_ids() == set()
    assert [d.rank for d in index.docs] == [3, 3]


@pytest.mark.req("R3.10")
def test_works_with_no_docs_at_all(tmp_path: Path) -> None:
    root = _make(tmp_path, {"pkg/core.py": "def f() -> int:\n    return 1\n"})

    index = DocsIndex.build(root)

    assert index.docs == []
    assert index.summary() == {"docs": [], "requirement_count": 0}


@pytest.mark.req("R3.10")
def test_hidden_requirement_docs_give_no_requirements(tmp_path: Path) -> None:
    root = _make(tmp_path, {"docs/requirements.md": REQ_DOC, "README.md": "# 소개"})

    index = DocsIndex.build(root, use_requirement_docs=False)

    assert not index.has_requirement_docs()
    assert index.requirements == []


@pytest.mark.req("R3.6")
def test_nested_id_bullet_is_not_appended_to_parent() -> None:
    text = "- R1 장바구니\n  - R1.1 WHEN 담으면 THE SYSTEM SHALL 저장한다\n  - 보충 설명\n"

    reqs = {r.id: r for r in extract_requirements(text, "requirements.md")}

    assert reqs["R1"].text == "장바구니"
    assert not reqs["R1"].is_ears
    assert reqs["R1.1"].is_ears


@pytest.mark.req("R3.6")
def test_markdown_symlinks_are_not_followed(tmp_path: Path) -> None:
    """`.md` 이름의 심볼릭 링크로 구현 소스나 루트 밖 파일이 새지 않는다 (R3.1)."""
    outside = tmp_path / "outside.md"
    outside.write_text("- R9 루트 밖", encoding="utf-8")
    root = _make(tmp_path / "proj", {"pkg/core.py": "def f():\n    return 1\n"})
    try:
        (root / "README.md").symlink_to(root / "pkg" / "core.py")
        (root / "requirements.md").symlink_to(outside)
    except OSError:
        pytest.skip("심볼릭 링크를 만들 수 없는 환경")

    index = DocsIndex.build(root)

    assert index.docs == []
    assert index.contents == {}
