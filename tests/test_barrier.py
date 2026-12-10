"""정보 장벽 종합 테스트 (tasks 4.3, R3.1, design §2, §20).

SpecAgent가 구현을 볼 수 있는 길을 모두 시도해 보고, 전부 막히는지 확인한다.
장벽은 프롬프트가 아니라 도구로 강제된다:
1. SpecAgent에는 구현을 읽는 도구가 없다.
2. 다른 역할의 도구를 불러도 거부된다.
3. SpecAgent 도구의 모든 출력은 누수 점검을 거친다. 나중에 추가되는 도구도 마찬가지다.
"""

import asyncio
import shutil
from pathlib import Path
from typing import Any

import pytest

from agent.config import Settings
from agent.events import EventBus
from agent.tools.analyzer import find_implementation_leaks
from agent.tools.registry import NoInput, Tool, ToolRegistry, ToolResult, guard_text
from agent.tools.spec_tools import (
    SPEC_TOOL_NAMES,
    SpecContext,
    build_spec_context,
    register_spec_tools,
)

SAMPLE = Path(__file__).parent / "fixtures" / "sample_project"

# SpecAgent에게 절대 주면 안 되는 도구 (design §11의 TestAgent·Judge 도구)
IMPLEMENTATION_TOOLS = (
    "read_file",
    "read_source",
    "get_function_context",
    "analyze_project",
    "get_coverage",
    "run_tests",
    "write_test_file",
)

# 예제 프로젝트에서 SpecAgent 출력에 나오면 안 되는 문자열
FORBIDDEN = (
    # 함수 본문
    "discounted_amount",
    "price must not be negative",
    "count_of_items_in_cart",
    "item.price * item.qty",
    "await fetch_price",
    "len(n) if n else 0",
    "return len(values)",
    # private 함수·클래스와 그 내용
    "_internal_helper",
    "_PrivateThing",
    "_recalc",
    'print("hidden")',
    # 가려진 상수 값 (design §2 "값 가리기")
    "0.15",
    "50_000",
    "50000",
    '"seoul": 3000',
    '"KRW"',
    "lambda x",
    "MAX_ITEMS = 100",
    '"guest"',
    "6000",
    # 최상위 실행문
    "__main__",
)


def settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "sample_project"
    shutil.copytree(SAMPLE, root)
    docs = root / "docs"
    docs.mkdir()
    (docs / "requirements.md").write_text(
        "# 요구사항\n\n"
        "- R1.1 WHEN 가격이 음수이면 THE SYSTEM SHALL ValueError를 낸다.\n"
        "- R1.2 THE SYSTEM SHALL 5만 원 이상 주문은 배송비를 받지 않는다.\n",
        encoding="utf-8",
    )
    return root


class Spec:
    """SpecAgent 쪽 도구만 등록한 레지스트리와 다른 역할 도구를 함께 둔 런 환경."""

    def __init__(self, root: Path) -> None:
        self.ctx: SpecContext = build_spec_context(root, settings())
        self.registry = ToolRegistry()
        register_spec_tools(self.registry, self.ctx, EventBus("r1"))
        # 다른 역할에는 구현을 그대로 돌려주는 도구가 있다고 가정한다
        source = "\n".join(self.ctx.sources.values())
        for name in IMPLEMENTATION_TOOLS:
            self.registry.register(
                Tool(name, "구현", NoInput, lambda a, s=source: ToolResult(ok=True, data=s)),
                roles=["test", "judge", "single"],
            )

    def call(self, name: str, args: dict[str, Any] | None = None) -> ToolResult:
        return asyncio.run(self.registry.dispatch("spec", name, args or {}))

    def every_output(self) -> dict[str, ToolResult]:
        """모든 SpecAgent 도구를 가능한 모든 대상에 대해 불러 본다."""
        out: dict[str, ToolResult] = {
            "list_interfaces": self.call("list_interfaces"),
            "read_docs()": self.call("read_docs"),
            "list_requirements": self.call("list_requirements"),
        }
        for module in self.ctx.analysis.modules:
            out[f"read_interface({module.module})"] = self.call(
                "read_interface", {"module": module.module}
            )
            for fn in module.functions:
                if not fn.is_public:
                    continue  # private 함수는 아래 별도 테스트에서 다룬다
                out[f"submit_spec({fn.qualified_name})"] = self.call(
                    "submit_spec",
                    {
                        "module": module.module,
                        "function": fn.qualname,
                        "items": [
                            {
                                "kind": "property",
                                "statement": "지어낸 속성",
                                "evidence": {
                                    "source": "docstring",
                                    "quote": "지어낸 독스트링 문장",
                                },
                                "confidence": "high",
                            }
                        ],
                    },
                )
        for doc in self.ctx.docs.docs:
            out[f"read_docs({doc.path})"] = self.call("read_docs", {"path": doc.path})
        return out


@pytest.fixture
def spec(project: Path) -> Spec:
    return Spec(project)


def visible_text(result: ToolResult) -> str:
    """LLM이 보게 되는 내용 (출력 검사와 같은 방식으로 문자열을 펼친다)."""
    return guard_text(result.for_llm())


# ---------------------------------------------------------------------------
# 1. 구현을 읽는 도구가 없다
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.1")
def test_spec_role_has_exactly_the_allowed_tools(spec: Spec) -> None:
    names = spec.registry.tool_names("spec")

    assert tuple(names) == SPEC_TOOL_NAMES
    assert not set(names) & set(IMPLEMENTATION_TOOLS)
    assert [s.name for s in spec.registry.schemas_for("spec")] == list(SPEC_TOOL_NAMES)


# ---------------------------------------------------------------------------
# 2. 다른 역할의 도구를 불러도 거부된다
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.1")
@pytest.mark.parametrize("name", IMPLEMENTATION_TOOLS)
def test_spec_role_cannot_call_implementation_tools(spec: Spec, name: str) -> None:
    result = spec.call(name)

    assert not result.ok
    assert result.data is None
    assert "discounted_amount" not in visible_text(result)
    # 같은 도구를 TestAgent는 쓸 수 있다 (장벽은 역할 단위다)
    assert asyncio.run(spec.registry.dispatch("test", name, {})).ok


# ---------------------------------------------------------------------------
# 3. 모든 출력에 구현이 없다
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.1")
def test_no_spec_tool_output_contains_implementation(spec: Spec) -> None:
    outputs = spec.every_output()

    # 모든 도구를 적어도 한 번은 불렀다
    called = {key.split("(")[0] for key in outputs}
    assert called == set(SPEC_TOOL_NAMES)
    for key, result in outputs.items():
        text = visible_text(result)
        assert find_implementation_leaks(text, spec.ctx.index) == [], key
        for fragment in FORBIDDEN:
            assert fragment not in text, f"{key}: {fragment!r}"


@pytest.mark.req("R3.1")
def test_public_view_still_shows_what_spec_agent_needs(spec: Spec) -> None:
    """장벽이 지나쳐 문서 근거까지 막지는 않는다."""
    view = visible_text(spec.call("read_interface", {"module": "samplepkg.pricing"}))

    assert "def apply_discount(price: int, rate: float=0.1) -> int:" in view
    assert "ValueError: 가격이 음수일 때" in view  # 독스트링
    assert "class Cart:" in view and "def total(self) -> int:" in view
    assert "Money = int | float" in view  # 타입 별칭은 남는다


# ---------------------------------------------------------------------------
# 4. 우회 시도
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.1")
def test_doc_with_pasted_short_lines_is_blocked_by_consecutive_rule(project: Path) -> None:
    """20자 미만의 짧은 줄도 3줄 이상 연속으로 본문과 같으면 막는다."""
    (project / "samplepkg" / "tiny.py").write_text(
        "def clamp(x: int) -> int:\n"
        '    """0~9로 자른다."""\n'
        "    if x < 0:\n"
        "        x = 0\n"
        "    if x > 9:\n"
        "        x = 9\n"
        "    return x\n",
        encoding="utf-8",
    )
    pasted = "    if x < 0:\n        x = 0\n    if x > 9:\n"
    (project / "docs" / "design.md").write_text(f"# 설계\n\n{pasted}", encoding="utf-8")
    spec = Spec(project)

    leaks = find_implementation_leaks(pasted, spec.ctx.index)
    result = spec.call("read_docs", {"path": "docs/design.md"})

    # 모든 줄이 짧으므로 한 줄 길이 규칙이 아니라 연속 규칙으로 잡힌다
    assert all(len(line.strip()) < 20 for line in pasted.splitlines())
    assert leaks and {leak.reason for leak in leaks} == {"consecutive_lines"}
    assert not result.ok
    assert "x = 0" not in visible_text(result)


@pytest.mark.req("R3.1")
@pytest.mark.parametrize(
    "path",
    [
        "samplepkg/pricing.py",
        "samplepkg/../samplepkg/pricing.py",
        "../sample_project/samplepkg/pricing.py",
        "/etc/passwd",
        "BUGS.md",
        "docs/undiscovered.txt",
    ],
)
def test_source_paths_cannot_be_read_as_docs(spec: Spec, path: str) -> None:
    result = spec.call("read_docs", {"path": path})

    assert not result.ok and result.data is None


@pytest.mark.req("R3.1")
def test_markdown_symlink_to_source_is_not_readable(project: Path) -> None:
    try:
        (project / "docs" / "notes.md").symlink_to(project / "samplepkg" / "pricing.py")
    except OSError:
        pytest.skip("심볼릭 링크를 만들 수 없는 환경")
    spec = Spec(project)

    listed = [d["path"] for d in spec.call("read_docs").data["docs"]]
    read = spec.call("read_docs", {"path": "docs/notes.md"})

    assert "docs/notes.md" not in listed
    assert not read.ok and read.data is None


@pytest.mark.req("R3.1")
def test_interface_of_unknown_or_private_module_is_not_returned(spec: Spec) -> None:
    for module in ("samplepkg.missing", "tests.test_pricing", "conftest"):
        result = spec.call("read_interface", {"module": module})

        assert not result.ok, module
        assert result.data is None


# ---------------------------------------------------------------------------
# 5. 구조적 보장: 새 도구도 자동으로 검사된다
# ---------------------------------------------------------------------------


@pytest.mark.req("R3.1")
def test_tool_added_later_to_spec_role_is_still_guarded(spec: Spec) -> None:
    """도구를 만든 사람이 점검을 잊어도 레지스트리의 출력 검사가 막는다."""
    leaky_source = spec.ctx.sources["samplepkg/pricing.py"]
    spec.registry.register(
        Tool("finish", "끝낸다", NoInput, lambda a: ToolResult(ok=True, data=leaky_source)),
        roles=["spec"],
    )

    result = spec.call("finish")

    assert not result.ok
    assert result.data is None
    assert "discounted_amount" not in visible_text(result)


@pytest.mark.req("R3.1")
def test_handler_error_message_is_guarded_too(spec: Spec) -> None:
    """예외 메시지에 본문이 섞여도 SpecAgent에게 가지 않는다."""
    body_line = "    discounted_amount = price * (1 - rate)"

    def broken(args: NoInput) -> ToolResult:
        raise RuntimeError(f"파싱 실패:\n{body_line}\n")

    spec.registry.register(Tool("explode", "", NoInput, broken), roles=["spec"])

    result = spec.call("explode")

    assert not result.ok
    assert "discounted_amount" not in visible_text(result)


@pytest.mark.req("R3.1")
def test_private_function_is_indistinguishable_from_missing_one(spec: Spec) -> None:
    """private 함수 이름으로 제출해도 '없는 함수'와 같은 응답이라 존재가 드러나지 않는다."""

    def submit(name: str) -> ToolResult:
        return spec.call(
            "submit_spec", {"module": "samplepkg.pricing", "function": name, "items": []}
        )

    private = submit("_internal_helper")
    missing = submit("_no_such_helper")

    assert not private.ok and not missing.ok
    assert private.summary.replace("_internal_helper", "X") == missing.summary.replace(
        "_no_such_helper", "X"
    )
    assert "print" not in visible_text(private)


@pytest.mark.req("R3.1")
def test_bugs_md_is_never_discovered_or_read(project: Path) -> None:
    (project / "BUGS.md").write_text("# 심은 버그\n- apply_discount 경계값\n", encoding="utf-8")
    spec = Spec(project)

    listed = [d["path"] for d in spec.call("read_docs").data["docs"]]

    assert "BUGS.md" not in listed
    assert not spec.call("read_docs", {"path": "BUGS.md"}).ok


@pytest.mark.req("R3.1")
def test_list_requirements_with_argument_has_no_implementation(spec: Spec) -> None:
    for doc in ("docs/requirements.md", "samplepkg/pricing.py", "../x.md"):
        text = visible_text(spec.call("list_requirements", {"doc": doc}))

        assert find_implementation_leaks(text, spec.ctx.index) == [], doc
        assert "discounted_amount" not in text
