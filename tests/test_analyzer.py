"""agent.tools.analyzer 테스트 (R2.1~R2.4, design §2)."""

import ast
from pathlib import Path

import pytest

from agent.tools.analyzer import (
    ImplementationIndex,
    ImplementationLeakError,
    analyze_project,
    assert_no_implementation,
    build_code_map,
    count_branches,
    find_implementation_leaks,
    public_view,
)

SAMPLE = Path(__file__).parent / "fixtures" / "sample_project"
PRICING = SAMPLE / "samplepkg" / "pricing.py"


@pytest.fixture(scope="module")
def pricing_source() -> str:
    return PRICING.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def pricing_view(pricing_source: str) -> str:
    return public_view(pricing_source)


@pytest.fixture(scope="module")
def pricing_index(pricing_source: str) -> ImplementationIndex:
    return ImplementationIndex.from_sources({"samplepkg/pricing.py": pricing_source})


def _functions_by_name(root: Path = SAMPLE) -> dict:
    return {fn.qualified_name: fn for fn in analyze_project(root).functions()}


# ---------------------------------------------------------------------------
# R2.1 코드 분석
# ---------------------------------------------------------------------------


@pytest.mark.req("R2.1")
def test_extracts_functions_methods_signatures_hints_and_docstrings() -> None:
    fns = _functions_by_name()

    discount = fns["samplepkg.pricing.apply_discount"]
    assert discount.kind == "function"
    assert discount.signature == "(price: int, rate: float=0.1) -> int"
    assert discount.param_annotations == {"price": "int", "rate": "float"}
    assert discount.return_annotation == "int"
    assert discount.docstring is not None and "ValueError" in discount.docstring

    total = fns["samplepkg.pricing.Cart.total"]
    assert total.kind == "method"
    assert total.docstring == "수량을 반영한 합계."

    assert fns["samplepkg.pricing.Cart.refresh"].is_async
    assert fns["samplepkg.pricing.Cart.average_price"].decorators == ["property"]


@pytest.mark.req("R2.1")
def test_extracts_classes_and_marks_private_definitions() -> None:
    analysis = analyze_project(SAMPLE)
    pricing = next(m for m in analysis.modules if m.module == "samplepkg.pricing")
    classes = {c.qualname: c for c in pricing.classes}

    assert classes["Cart"].methods == ["__init__", "total", "refresh", "_recalc", "average_price"]
    assert classes["Item"].decorators == ["dataclass"]
    assert not classes["_PrivateThing"].is_public

    fns = _functions_by_name()
    assert fns["samplepkg.pricing.Cart.__init__"].is_public  # dunder는 인터페이스
    assert not fns["samplepkg.pricing.Cart._recalc"].is_public
    assert not fns["samplepkg.pricing._PrivateThing.method"].is_public  # private 클래스 안
    assert "samplepkg.pricing.nested" not in fns  # 함수 안의 함수는 따로 세지 않는다


@pytest.mark.req("R2.1")
def test_skips_tests_and_names_modules_from_paths() -> None:
    analysis = analyze_project(SAMPLE)

    assert [m.module for m in analysis.modules] == [
        "samplepkg",
        "samplepkg.pricing",
        "samplepkg.stats",
    ]
    assert all("test" not in m.path for m in analysis.modules)
    assert all(m.path != "conftest.py" for m in analysis.modules)


@pytest.mark.req("R2.1")
def test_skips_virtualenv_and_hidden_dirs_and_strips_src(tmp_path: Path) -> None:
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "core.py").write_text("def f() -> None: ...\n", encoding="utf-8")
    (tmp_path / "myenv").mkdir()
    (tmp_path / "myenv" / "pyvenv.cfg").write_text("", encoding="utf-8")
    (tmp_path / "myenv" / "lib.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "secret.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "core_test.py").write_text("x = 1\n", encoding="utf-8")

    analysis = analyze_project(tmp_path)

    assert [m.module for m in analysis.modules] == ["pkg.core"]


@pytest.mark.req("R2.1")
def test_records_unparsable_files_instead_of_failing(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("def f() -> int:\n    return 1\n", encoding="utf-8")
    (tmp_path / "broken.py").write_text("def f(:\n", encoding="utf-8")

    analysis = analyze_project(tmp_path)

    assert [m.module for m in analysis.modules] == ["ok"]
    assert "broken.py" in analysis.errors
    assert analysis.errors["broken.py"].startswith("SyntaxError")


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("def f(x):\n    return x\n", 0),
        ("def f(x):\n    if x:\n        return 1\n    elif x > 1:\n        return 2\n", 2),
        ("def f(x):\n    return 1 if x else 2\n", 1),
        ("def f(a, b, c):\n    return a and b or c\n", 2),
        ("def f(xs):\n    for x in xs:\n        while x:\n            x -= 1\n", 2),
        ("def f():\n    try:\n        pass\n    except ValueError:\n        pass\n", 1),
        ("def f(xs):\n    return [x for x in xs if x if x > 1]\n", 2),
        (
            "def f(x):\n    match x:\n"
            "        case 1:\n            pass\n"
            "        case _:\n            pass\n",
            2,
        ),
        ("def f(x):\n    def g(y):\n        return y if y else 0\n    return g(x)\n", 1),
    ],
)
@pytest.mark.req("R2.1")
def test_count_branches(code: str, expected: int) -> None:
    func = ast.parse(code).body[0]

    assert count_branches(func) == expected


# ---------------------------------------------------------------------------
# R2.2 우선순위 점수
# ---------------------------------------------------------------------------


@pytest.mark.req("R2.2")
def test_priority_combines_branches_and_coverage() -> None:
    plain = analyze_project(SAMPLE)
    covered = analyze_project(
        SAMPLE,
        coverage={
            "samplepkg.pricing.shipping_fee": 0.5,
            "samplepkg.pricing.apply_discount": 1.0,
        },
    )
    before = {fn.qualified_name: fn.priority for fn in plain.functions()}
    after = {fn.qualified_name: fn.priority for fn in covered.functions()}

    assert before["samplepkg.pricing.shipping_fee"] == 4.0  # 분기 3, 커버리지 모름 → 0
    assert after["samplepkg.pricing.shipping_fee"] == 2.0
    assert after["samplepkg.pricing.apply_discount"] == 0.0
    # 분기가 많을수록 점수가 높다
    assert before["samplepkg.pricing.shipping_fee"] > before["samplepkg.pricing.apply_discount"]


# ---------------------------------------------------------------------------
# R2.3 코드 지도
# ---------------------------------------------------------------------------


@pytest.mark.req("R2.3")
def test_code_map_is_project_file_function_tree() -> None:
    analysis = analyze_project(SAMPLE)
    tree = build_code_map(analysis)

    assert tree.kind == "project"
    assert [f.name for f in tree.children] == [
        "samplepkg/__init__.py",
        "samplepkg/pricing.py",
        "samplepkg/stats.py",
    ]
    pricing = tree.children[1]
    assert pricing.kind == "file"
    assert all(child.kind == "function" for child in pricing.children)
    assert "samplepkg.pricing.Cart.total" in {child.id for child in pricing.children}

    shipping = next(c for c in pricing.children if c.name == "shipping_fee")
    assert shipping.loc == 7
    assert shipping.branches == 3
    assert tree.loc == sum(f.loc for f in tree.children)
    assert all(not c.children for c in pricing.children)  # 함수가 잎 노드


# ---------------------------------------------------------------------------
# R2.4 공개 인터페이스 뷰
# ---------------------------------------------------------------------------


@pytest.mark.req("R2.4")
def test_public_view_removes_function_bodies(pricing_view: str) -> None:
    for body_fragment in [
        "raise ValueError",
        "discounted_amount",
        "return 0",
        "SHIPPING_TABLE[region]",
        "self.items = list",
        "fetch_price(item.name)",
        "count_of_items_in_cart",
        "def nested",
    ]:
        assert body_fragment not in pricing_view


@pytest.mark.req("R2.4")
def test_public_view_keeps_signatures_and_docstrings(pricing_view: str) -> None:
    assert "def apply_discount(price: int, rate: float=0.1) -> int:" in pricing_view
    assert "ValueError: 가격이 음수일 때" in pricing_view
    assert "def __init__(self, items: list[Item] | None=None) -> None:" in pricing_view
    assert "async def refresh(self) -> None:" in pricing_view
    assert "@property" in pricing_view
    assert "@dataclass" in pricing_view
    assert '"""가격 계산."""' in pricing_view


@pytest.mark.req("R2.4")
def test_public_view_drops_private_definitions_and_executable_code(pricing_view: str) -> None:
    assert "_internal_helper" not in pricing_view
    assert "_recalc" not in pricing_view
    assert "_PrivateThing" not in pricing_view
    assert "_cache" not in pricing_view
    assert "__main__" not in pricing_view
    assert "noqa" not in pricing_view  # 주석은 남지 않는다


@pytest.mark.req("R2.4")
def test_public_view_masks_values_that_are_not_types(pricing_view: str) -> None:
    for masked in [
        "VIP_DISCOUNT_RATE = ...",
        "FREE_SHIPPING_THRESHOLD = ...",
        "SHIPPING_TABLE = ...",
        "round_won = ...",
        "MAX_ITEMS = ...",
        "qty: int = ...",
        "CURRENCY = ...",
        "owner_type: str = ...",
    ]:
        assert masked in pricing_view
    for value in ["0.15", "50000", "50_000", "3000", "lambda", "100", "KRW", "guest"]:
        assert value not in pricing_view

    # 타입 표현은 남긴다
    assert "T = TypeVar('T')" in pricing_view
    assert "Money = int | float" in pricing_view


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        # 가린다: 타입 표현이 아닌 값
        ('VIP_RATE = Decimal("0.1")', "VIP_RATE = ..."),
        ('PATTERN = re.compile("^W[0-9]+$")', "PATTERN = ..."),
        ('COUPON_PREFIX = "WELCOME"', "COUPON_PREFIX = ..."),
        ("DEBUG = False", "DEBUG = ..."),
        ("LIMITS = (1, 2)", "LIMITS = ..."),
        ('NAMES = ["a", "b"]', "NAMES = ..."),
        ("SCALE = 10 ** 3", "SCALE = ..."),
        ("TOTAL = compute_total(ITEMS)", "TOTAL = ..."),
        ("ROUNDING = ROUND_HALF_UP", "ROUNDING = ..."),
        ("ROUNDING = decimal.ROUND_DOWN", "ROUNDING = ..."),
        ("DEFAULT_GRADE = Grade.GOLD", "DEFAULT_GRADE = ..."),
        ("Money = decimal.Decimal", "Money = decimal.Decimal"),
        ("Opt = typing.Optional[int]", "Opt = typing.Optional[int]"),
        # 남긴다: 타입 표현
        ("Money = Decimal", "Money = Decimal"),
        ("MaybeInt = int | None", "MaybeInt = int | None"),
        ("Prices = dict[str, list[int]]", "Prices = dict[str, list[int]]"),
        ('Grade = Literal["gold", "silver"]', "Grade = Literal['gold', 'silver']"),
        ('UserId = NewType("UserId", int)', "UserId = NewType('UserId', int)"),
        ('P = typing.ParamSpec("P")', "P = typing.ParamSpec('P')"),
        ("Handler = Callable[[int], str]", "Handler = Callable[[int], str]"),
        ("DEFAULT = None", "DEFAULT = None"),
    ],
)
@pytest.mark.req("R2.4")
def test_public_view_value_masking_rules(statement: str, expected: str) -> None:
    view = public_view(statement + "\n")

    assert view.strip() == expected


@pytest.mark.req("R2.4")
def test_public_view_is_valid_python(pricing_view: str) -> None:
    ast.parse(pricing_view)


@pytest.mark.req("R2.4")
def test_public_view_keeps_class_with_only_private_members_valid() -> None:
    view = public_view("class A:\n    def _hidden(self):\n        return 1\n")

    assert "class A:" in view
    assert "_hidden" not in view
    ast.parse(view)


# ---------------------------------------------------------------------------
# 누수 점검 (design §2, R3.1의 기반)
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.1")
def test_public_view_passes_leak_check(
    pricing_view: str, pricing_index: ImplementationIndex
) -> None:
    assert_no_implementation(pricing_view, pricing_index)


@pytest.mark.req("R3.1")
def test_full_source_is_blocked(pricing_source: str, pricing_index: ImplementationIndex) -> None:
    with pytest.raises(ImplementationLeakError) as excinfo:
        assert_no_implementation(pricing_source, pricing_index)

    assert excinfo.value.leaks
    assert "samplepkg/pricing.py" in str(excinfo.value)


@pytest.mark.req("R3.1")
def test_long_body_line_is_blocked_even_with_other_indentation(
    pricing_index: ImplementationIndex,
) -> None:
    text = "문서 설명\n  discounted_amount   =   price * (1 - rate)\n끝"

    leaks = find_implementation_leaks(text, pricing_index)

    assert [(leak.text_line, leak.reason) for leak in leaks] == [(2, "long_line")]
    assert leaks[0].source == "samplepkg/pricing.py:24"


@pytest.mark.req("R3.1")
def test_short_common_lines_alone_are_allowed(pricing_index: ImplementationIndex) -> None:
    text = "예시:\nreturn 0\n설명 문장\ncontinue\n"

    assert find_implementation_leaks(text, pricing_index) == []


SHORT_LINES_SOURCE = "def sign(x: int) -> int:\n    if x < 0:\n        return -1\n    return 1\n"


@pytest.mark.req("R3.1")
def test_three_consecutive_short_body_lines_are_blocked() -> None:
    index = ImplementationIndex.from_sources({"sign.py": SHORT_LINES_SOURCE})
    text = "참고:\nif x < 0:\n  return -1\nreturn 1\n끝"

    leaks = find_implementation_leaks(text, index)

    assert [leak.text_line for leak in leaks] == [2, 3, 4]
    assert {leak.reason for leak in leaks} == {"consecutive_lines"}
    assert leaks[0].source == "sign.py:2"


@pytest.mark.req("R3.1")
def test_two_consecutive_short_body_lines_are_allowed() -> None:
    index = ImplementationIndex.from_sources({"sign.py": SHORT_LINES_SOURCE})

    assert find_implementation_leaks("if x < 0:\n    return -1\n", index) == []


@pytest.mark.req("R3.1")
def test_docstrings_and_signatures_are_not_treated_as_body(
    pricing_index: ImplementationIndex,
) -> None:
    text = (
        "def apply_discount(price: int, rate: float = 0.1) -> int:\n"
        "    할인을 적용한다.\n"
        "    Raises:\n"
        "        ValueError: 가격이 음수일 때\n"
    )

    assert find_implementation_leaks(text, pricing_index) == []


@pytest.mark.req("R3.1")
def test_min_line_chars_is_configurable(pricing_source: str) -> None:
    strict = ImplementationIndex.from_sources({"p.py": pricing_source}, min_line_chars=8)
    loose = ImplementationIndex.from_sources({"p.py": pricing_source}, min_line_chars=20)
    text = "return 3000\n"  # 정규화 후 11자

    assert find_implementation_leaks(text, strict)
    assert not find_implementation_leaks(text, loose)


def test_index_skips_unparsable_sources() -> None:
    index = ImplementationIndex.from_sources({"broken.py": "def f(:\n"})

    assert find_implementation_leaks("anything at all, long enough line", index) == []
