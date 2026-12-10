"""agent.tools.spec_tools 테스트 (R3.1, R3.3, R3.6, R3.7, R3.10, design §11)."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agent.config import Settings
from agent.events import Event, EventBus
from agent.state import RunState
from agent.tools.registry import ToolRegistry, ToolResult, guard_text
from agent.tools.spec_tools import (
    SPEC_TOOL_NAMES,
    SpecContext,
    build_spec_context,
    register_spec_tools,
)

REQUIREMENTS = """\
# 쇼핑몰 요구사항

- R2.1 WHEN 주문 금액이 10만 원 이상이면 THE SYSTEM SHALL 10% 할인한다.
- R2.3 THE SYSTEM SHALL 할인 금액은 원 단위로 내림한다.
"""

SOURCE = '''\
"""가격 계산 모듈."""

VIP_RATE = 0.15


def apply_discount(price: int, rate: float = 0.1) -> int:
    """할인을 적용한다. 10만 원 초과 주문에만 할인한다."""
    if price < 0:
        raise ValueError("price must not be negative")
    discounted_amount = price * (1 - rate)
    return int(discounted_amount)


class Cart:
    """장바구니."""

    def total(self) -> int:
        """합계."""
        return sum(item.price * item.qty for item in self.items)
'''


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    files = {
        "docs/requirements.md": REQUIREMENTS,
        "README.md": "# shop\n할인 후 금액은 원가를 넘거나 음수가 될 수 없다.\n",
        "shop/__init__.py": "",
        "shop/pricing.py": SOURCE,
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


class Harness:
    def __init__(self, root: Path, **overrides: Any) -> None:
        self.ctx: SpecContext = build_spec_context(root, settings(**overrides))
        self.bus = EventBus("r1")
        self.events: list[Event] = []
        self.bus.subscribe(self.events.append)
        self.state = RunState()
        self.state.bind(self.bus)
        self.registry = ToolRegistry()
        register_spec_tools(self.registry, self.ctx, self.bus)

    def call(self, name: str, args: dict[str, Any] | None = None) -> ToolResult:
        return asyncio.run(self.registry.dispatch("spec", name, args or {}))


@pytest.fixture
def h(project: Path) -> Harness:
    return Harness(project)


def discount_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": "example",
        "req_ref": "R2.1",
        "input": {"price": 100000},
        "expected": 90000,
        "evidence": {
            "source": "docs/requirements.md",
            "quote": "주문 금액이 10만 원 이상이면 THE SYSTEM SHALL 10% 할인한다",
        },
        "conflicts": [{"source": "docstring", "quote": "10만 원 초과 주문에만 할인한다"}],
        "confidence": "high",
    }
    item.update(overrides)
    return item


# ---------------------------------------------------------------------------
# 등록
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.1")
def test_tools_are_registered_only_for_spec_role(h: Harness) -> None:
    assert tuple(h.registry.tool_names("spec")) == SPEC_TOOL_NAMES
    for role in ("test", "judge", "single"):
        assert h.registry.tool_names(role) == []  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 각 도구
# ---------------------------------------------------------------------------


def test_list_interfaces_shows_public_functions_and_spec_status(h: Harness) -> None:
    result = h.call("list_interfaces")

    assert result.ok
    modules = {m["module"]: m for m in result.data["modules"]}
    pricing = modules["shop.pricing"]
    assert pricing["public_functions"] == 2
    assert pricing["spec"] == {"apply_discount": "pending", "Cart.total": "pending"}


@pytest.mark.req("R3.1")
def test_read_interface_returns_public_view_without_bodies_or_values(h: Harness) -> None:
    result = h.call("read_interface", {"module": "shop.pricing"})

    assert result.ok
    view = result.data
    assert "def apply_discount(price: int, rate: float=0.1) -> int:" in view
    assert "10만 원 초과 주문에만 할인한다" in view  # 독스트링은 보인다
    assert "discounted_amount" not in view
    assert "price must not be negative" not in view
    assert "0.15" not in view  # 상수 값은 가려진다


def test_read_interface_unknown_module_fails(h: Harness) -> None:
    assert not h.call("read_interface", {"module": "shop.nowhere"}).ok


@pytest.mark.req("R3.6")
def test_read_docs_lists_ranked_docs_and_reads_content(h: Harness) -> None:
    listing = h.call("read_docs")
    content = h.call("read_docs", {"path": "docs/requirements.md"})

    assert listing.ok
    assert [(d["path"], d["rank"]) for d in listing.data["docs"]] == [
        ("docs/requirements.md", 1),
        ("README.md", 3),
    ]
    assert listing.data["requirement_count"] == 2
    assert content.ok and "10만 원 이상" in content.data


@pytest.mark.req("R3.1")
def test_read_docs_refuses_sources_and_undiscovered_paths(h: Harness) -> None:
    for path in ("shop/pricing.py", "../README.md", "CHANGELOG.md", "/etc/passwd"):
        result = h.call("read_docs", {"path": path})

        assert not result.ok, path
        assert result.data is None


@pytest.mark.req("R3.6")
def test_list_requirements_all_and_by_doc(h: Harness) -> None:
    all_reqs = h.call("list_requirements")
    by_doc = h.call("list_requirements", {"doc": "README.md"})

    assert [r["id"] for r in all_reqs.data["requirements"]] == ["R2.1", "R2.3"]
    assert all_reqs.data["requirements"][0]["is_ears"] is True
    assert by_doc.ok and by_doc.data["requirements"] == []


@pytest.mark.req("R3.10")
def test_works_when_requirement_docs_are_hidden(project: Path) -> None:
    h = Harness(project, use_requirement_docs=False)

    listing = h.call("read_docs")
    reqs = h.call("list_requirements")

    assert [d["path"] for d in listing.data["docs"]] == ["README.md"]
    assert reqs.ok and reqs.data["requirements"] == []
    assert not h.call("read_docs", {"path": "docs/requirements.md"}).ok


# ---------------------------------------------------------------------------
# submit_spec
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.3")
def test_submit_spec_returns_per_item_result(h: Harness) -> None:
    fake = discount_item(evidence={"source": "README.md", "quote": "VIP는 추가로 20% 할인된다"})

    result = h.call(
        "submit_spec",
        {
            "module": "shop.pricing",
            "function": "apply_discount",
            "preconditions": ["price >= 0"],
            "items": [discount_item(), fake],
        },
    )

    assert result.ok
    assert result.data["accepted"] == ["shop.pricing.apply_discount#E1"]
    assert result.data["rejected"][0]["index"] == 1
    assert "수락 1, 거부 1" in result.summary


@pytest.mark.req("R3.5")
def test_submit_spec_emits_event_and_updates_run_state(h: Harness) -> None:
    h.call(
        "submit_spec",
        {"module": "shop.pricing", "function": "apply_discount", "items": [discount_item()]},
    )

    events = [e for e in h.events if e.type == "spec_submitted"]
    assert len(events) == 1
    data = events[0].data
    assert data["function"] == "shop.pricing.apply_discount"
    assert data["kinds"] == {"example": 1}
    assert data["req_refs"] == ["R2.1"]
    assert data["conflicts"][0]["source"] == "docstring"
    assert data["spec_coverage"] == 0.5  # 공개 함수 2개 중 1개
    assert h.state.spec_coverage == 0.5
    modules = {m["module"]: m for m in h.call("list_interfaces").data["modules"]}
    assert modules["shop.pricing"]["spec"]["apply_discount"] == "specified"


@pytest.mark.req("R3.7")
def test_submit_spec_rejects_unknown_req_ref(h: Harness) -> None:
    result = h.call(
        "submit_spec",
        {
            "module": "shop.pricing",
            "function": "apply_discount",
            "items": [discount_item(req_ref="R9.9")],
        },
    )

    assert result.data["accepted"] == []
    assert "R9.9" in result.data["rejected"][0]["reason"]


def test_submit_spec_unknown_function_fails_without_event(h: Harness) -> None:
    result = h.call("submit_spec", {"module": "shop.pricing", "function": "_secret", "items": []})

    assert not result.ok
    assert "찾을 수 없다" in result.summary
    assert [e for e in h.events if e.type == "spec_submitted"] == []


def test_min_quote_chars_comes_from_settings(project: Path) -> None:
    h = Harness(project, min_quote_chars=200)

    result = h.call(
        "submit_spec",
        {"module": "shop.pricing", "function": "apply_discount", "items": [discount_item()]},
    )

    assert result.data["accepted"] == []
    assert "너무 짧다" in result.data["rejected"][0]["reason"]


# ---------------------------------------------------------------------------
# 출력 누수 점검 (R3.1)
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.1")
def test_doc_with_pasted_function_body_is_blocked(project: Path) -> None:
    (project / "docs" / "design.md").write_text(
        "# 설계\n\n```python\n"
        "    if price < 0:\n"
        '        raise ValueError("price must not be negative")\n'
        "    discounted_amount = price * (1 - rate)\n"
        "    return int(discounted_amount)\n"
        "```\n",
        encoding="utf-8",
    )
    h = Harness(project)

    result = h.call("read_docs", {"path": "docs/design.md"})

    assert not result.ok
    assert "차단" in result.summary
    # 차단 이유에 막힌 내용을 다시 넣지 않는다
    for fragment in ("price < 0", "must not be negative", "discounted_amount", "return int"):
        assert fragment not in result.summary
    assert result.data is None


@pytest.mark.req("R3.1")
def test_guard_sees_real_newlines_not_json_escapes(h: Harness) -> None:
    """여러 줄 문자열이 JSON 한 줄로 바뀌어 검사를 통과하는 일이 없다."""
    payload = {"data": "설명\n    discounted_amount = price * (1 - rate)\n끝"}

    text = guard_text(payload)

    assert "\n    discounted_amount = price * (1 - rate)\n" in text
    assert h.registry._guards["spec"](text) is not None
