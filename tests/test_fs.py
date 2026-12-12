"""파일 도구: 경로 제한, 읽기, 테스트 저장과 메타데이터 (tasks 2.2, design §9, §11)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agent.events import Event, EventBus
from agent.state import RunState
from agent.tools.fs import (
    MAX_READ_LINES,
    PathError,
    fingerprint_tests,
    list_test_names,
    register_file_tools,
    safe_path,
)
from agent.tools.registry import ToolRegistry, ToolResult

META = "# so: kind=example target=pkg.core.add spec_ref=core.add#E1\n"
GOOD = f"from pkg.core import add\n\n\n{META}def test_add():\n    assert add(1, 2) == 3\n"


class Env:
    """도구를 등록한 레지스트리와 이벤트 기록."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.bus = EventBus("run")
        self.events: list[Event] = []
        self.bus.subscribe(self.events.append)
        self.state = RunState()
        self.state.bind(self.bus)
        self.registry = ToolRegistry()
        register_file_tools(self.registry, workspace, self.bus)

    def call(self, name: str, role: str = "test", **args: Any) -> ToolResult:
        return asyncio.run(self.registry.dispatch(role, name, args))  # type: ignore[arg-type]

    def write(self, content: str, kind: str = "example", filename: str = "test_a.py") -> ToolResult:
        return self.call("write_test_file", kind=kind, filename=filename, content=content)

    def generated(self) -> list[str]:
        root = self.workspace / "tests/generated"
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


@pytest.fixture
def env(tmp_path: Path) -> Env:
    workspace = tmp_path / "workspace"
    (workspace / "pkg").mkdir(parents=True)
    (workspace / "pkg/core.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "outside.txt").write_text("밖\n")
    return Env(workspace)


# -- safe_path ---------------------------------------------------------------


@pytest.mark.req("R13.3")
@pytest.mark.parametrize(
    "path",
    ["../outside.txt", "pkg/../../outside.txt", "/etc/passwd", "a\0b", "../workspace-evil/x.py"],
)
def test_path_outside_workspace_is_rejected(env: Env, path: str) -> None:
    with pytest.raises(PathError):
        safe_path(env.workspace, path)


@pytest.mark.req("R13.3")
@pytest.mark.parametrize(
    "path",
    [
        "pkg/core.py",
        "tests/test_x.py",
        "tests/generated",
        "tests/generated/../test_x.py",
        "tests/generated_evil/test_x.py",
        "tests/generated/conftest.py",
        "tests/generated/example/conftest.py",
        "tests/generated/Conftest.PY",
        "tests/generated/xfail.json",
        "tests/generated/example/__init__.py",
    ],
)
def test_write_is_limited_to_generated_and_not_system_files(env: Env, path: str) -> None:
    with pytest.raises(PathError):
        safe_path(env.workspace, path, write=True)


@pytest.mark.req("R13.3")
def test_symlink_escape_is_rejected(env: Env, tmp_path: Path) -> None:
    generated = env.workspace / "tests/generated"
    generated.mkdir(parents=True)
    (generated / "example").symlink_to(tmp_path)
    (env.workspace / "link.txt").symlink_to(tmp_path / "outside.txt")
    with pytest.raises(PathError):
        safe_path(env.workspace, "link.txt")
    assert not env.write(GOOD).ok
    assert not (tmp_path / "test_a.py").exists()


@pytest.mark.req("R4.4")
def test_symlink_to_another_kind_is_rejected(env: Env) -> None:
    generated = env.workspace / "tests/generated"
    (generated / "property").mkdir(parents=True)
    (generated / "example").symlink_to(generated / "property")
    assert not env.write(GOOD).ok
    assert env.generated() == []


def test_allowed_paths(env: Env) -> None:
    root = env.workspace.resolve()
    assert safe_path(env.workspace, "pkg/core.py") == root / "pkg/core.py"
    target = safe_path(env.workspace, "tests/generated/strategies.py", write=True)
    assert target == root / "tests/generated/strategies.py"


# -- read_file ---------------------------------------------------------------


def test_read_file_numbers_lines(env: Env) -> None:
    result = env.call("read_file", path="pkg/core.py")
    assert result.ok
    assert result.data["content"] == "1: def add(a, b):\n2:     return a + b"
    assert result.data["total_lines"] == 2
    assert env.call("read_file", path="pkg/core.py", start_line=2).data["content"].startswith("2: ")


def test_read_file_is_paged(env: Env) -> None:
    (env.workspace / "big.py").write_text("\n".join(f"x{i} = 1" for i in range(1, 1001)) + "\n")
    first = env.call("read_file", path="big.py")
    assert first.data["end_line"] == MAX_READ_LINES
    second = env.call("read_file", path="big.py", start_line=first.data["next_start_line"])
    assert second.data["content"].startswith(f"{MAX_READ_LINES + 1}: x{MAX_READ_LINES + 1} ")
    exact = env.call("read_file", path="big.py", start_line=5, end_line=6)
    assert exact.data["content"] == "5: x5 = 1\n6: x6 = 1"
    assert "next_start_line" not in exact.data


def test_read_file_line_numbers_match_python(env: Env) -> None:
    (env.workspace / "ff.py").write_text("a = 1\n\x0c\nb = 2\n")
    assert env.call("read_file", path="ff.py", start_line=3).data["content"] == "3: b = 2"


@pytest.mark.parametrize(
    "args",
    [
        {"path": "none.py"},
        {"path": "pkg"},
        {"path": "bin.dat"},
        {"path": "../outside.txt"},
        {"path": "pkg/core.py", "start_line": 99},
        {"path": "pkg/core.py", "start_line": 2, "end_line": 1},
        {"path": "pkg/core.py", "start_line": 0},
    ],
)
def test_read_file_failures_are_results(env: Env, args: dict[str, Any]) -> None:
    (env.workspace / "bin.dat").write_bytes(b"\xff\xfe\x00")
    assert not env.call("read_file", **args).ok


# -- write_test_file ---------------------------------------------------------


@pytest.mark.req("R4.4")
@pytest.mark.parametrize("kind", ["example", "property", "metamorphic", "characterization"])
def test_file_goes_to_kind_directory(env: Env, kind: str) -> None:
    extra = "oracle=implementation" if kind == "characterization" else "spec_ref=core.add#E1"
    content = f"# so: kind={kind} target=pkg.core.add {extra}\ndef test_x():\n    pass\n"
    result = env.write(content, kind=kind)
    assert result.ok, result.summary
    assert env.generated() == [f"{kind}/test_a.py"]


@pytest.mark.req("R4.4")
@pytest.mark.parametrize(
    "filename",
    [
        "../test_a.py",
        "sub/test_a.py",
        "a.py",
        "conftest.py",
        "test_A.py",
        "test_a.txt",
        "test_.py\n",
        "/test_a.py",
    ],
)
def test_bad_filenames_are_rejected(env: Env, filename: str) -> None:
    assert not env.write(GOOD, filename=filename).ok
    assert env.generated() == []


def test_unknown_kind_is_rejected(env: Env) -> None:
    assert not env.write(GOOD, kind="other").ok


@pytest.mark.req("R4.5")
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (f"{META}def test_x(:\n    pass\n", "2행"),
        ("x = 1\nreturn x\n", "2행"),
        ("x = '\0'\n", "null bytes"),
        ("x = '\ud800'\n", "파이썬 파일로 읽을 수 없다"),
    ],
)
def test_syntax_errors_are_returned_before_saving(env: Env, content: str, expected: str) -> None:
    result = env.write(content)
    assert not result.ok
    assert any(expected in p for p in result.data["problems"]), result.data
    assert env.generated() == []
    assert env.events == []


@pytest.mark.req("R4.5")
def test_rejected_rewrite_keeps_previous_file(env: Env) -> None:
    env.write(GOOD)
    assert not env.write("def broken(:\n").ok
    path = env.workspace / "tests/generated/example/test_a.py"
    assert path.read_text(encoding="utf-8") == GOOD


def test_event_and_state_registration(env: Env) -> None:
    content = (
        "import pytest\n\n\nclass TestAdd:\n"
        "    # so: kind=example target=pkg.core.add spec_ref=core.add#E2\n"
        "    @pytest.mark.parametrize('x', [1])\n"
        "    def test_one(self, x):\n        assert x\n\n\n"
        f"{META}async def test_two():\n    pass\n"
    )
    result = env.write(content)
    assert result.ok, result.data
    assert [e.type for e in env.events] == ["test_written"]
    assert env.events[0].data == {
        "file": "tests/generated/example/test_a.py",
        "kind": "example",
        "tests": result.data["tests"],
    }
    record = env.state.tests["tests/generated/example/test_a.py::TestAdd::test_one"]
    assert (record.kind, record.target, record.spec_ref) == (
        "example",
        "pkg.core.add",
        "core.add#E2",
    )


BODY = "def test_x():\n    pass\n"


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (BODY, "없다"),
        (f"{META}x = 1\n{BODY}", "어떤 테스트에도 붙지 않은"),
        (f"{META}{META}{BODY}", "둘 이상"),
        (f'TEXT = """\n{META}"""\n{BODY}', "없다"),
        (f"# so: kind=property target=a.b\n{BODY}", "다르다"),
        (f"# so: target=a.b\n{BODY}", "다르다"),
        (f"# so: kind=example\n{BODY}", "target이 없다"),
        (f"# so: kind=example target=a.b target=c.d\n{BODY}", "중복"),
        (f"# so: kind=example target=a.b specref=x\n{BODY}", "모르는 키"),
        (f"# so: kind=example target=a.b spec_ref=\n{BODY}", "형식이 아니다"),
        (f"# so: kind=example target=a.b oracle=implementation\n{BODY}", "특성화 테스트에만"),
        (f"{META}{BODY}{META}{BODY}", "같은 이름"),
        (f"if True:\n    {META}    def test_x():\n        pass\n", "블록 안"),
        ("try:\n    class TestX:\n        pass\nfinally:\n    pass\n", "블록 안"),
        ("x = 1\n", "테스트 함수가 없다"),
    ],
)
def test_bad_metadata_is_rejected(env: Env, content: str, problem: str) -> None:
    result = env.write(content)
    assert not result.ok
    assert any(problem in p for p in result.data["problems"]), result.data
    assert env.generated() == []


@pytest.mark.parametrize(
    ("meta", "problem"),
    [
        ("kind=characterization target=a.b", "oracle=implementation"),
        (
            "kind=characterization target=a.b oracle=implementation spec_ref=x#E1",
            "spec_ref를 달 수 없다",
        ),
    ],
)
def test_characterization_metadata(env: Env, meta: str, problem: str) -> None:
    result = env.write(f"# so: {meta}\n{BODY}", kind="characterization")
    assert any(problem in p for p in result.data["problems"])


def test_all_problems_are_reported_at_once(env: Env) -> None:
    result = env.write("def test_a():\n    pass\n\n\ndef test_b():\n    pass\n")
    assert len(result.data["problems"]) == 2


@pytest.mark.req("R7.5")
@pytest.mark.parametrize(
    "extra",
    [
        "def h(): assert 0\ntest_h = h\n",
        "test_l = lambda: 1 / 0\n",
        "class H:\n    def test_h(self): assert 0\nTestH = H\n",
        "class B:\n    def test_h(self): assert 0\nclass TestA(B):\n    pass\n",
        "from unittest import TestCase as T\nclass Foo(T):\n    def test_h(self): assert 0\n",
        "class TestA:\n    test_h = lambda self: 1 / 0\n",
        "if True:\n    class TestA:\n        if True:\n            def test_h(self): assert 0\n",
        "class Foo:\n    __test__ = True\n",
        "from os import getcwd as test_y\n",
        "from pkg.tests_data import test_y\n",
        "for test_h in [print]:\n    pass\n",
        "TestM = Machine.TestCase\n",
        "test_add = lambda: 1\n",
        "del test_add\n",
        "__test__ = False\n",
        "from pkg.core import *\n",
        "from tests.generated.example.test_b import EXPECTED\n",
        "from .test_b import EXPECTED\n",
        "(test_w := print)\n",
        "class TestA:\n    def __init__(self): pass\n",
        "import pytest\n# so: kind=example target=a.b\n@pytest.fixture\ndef test_f(): pass\n",
    ],
)
def test_unregistered_tests_cannot_be_saved(env: Env, extra: str) -> None:
    result = env.write(GOOD + extra)
    assert not result.ok, extra
    assert env.generated() == []


def test_unittest_classes_are_rejected(env: Env) -> None:
    content = (
        "import unittest\n\n\nclass Cases(unittest.TestCase):\n"
        "    def test_x(self):\n        pass\n"
    )
    assert "Cases" in env.write(content).data["problems"][0]


def test_list_test_names() -> None:
    assert list_test_names(GOOD + "\n\nclass TestA:\n    def test_b(self): pass\n") == [
        "test_add",
        "TestA::test_b",
    ]
    assert list_test_names("def (") == []


# -- 수정 여부 ---------------------------------------------------------------

BASE = f"""import math

EXPECTED = 3
LIMIT = EXPECTED * 2


def helper():
    return LIMIT


{META}def test_uses_helper():
    assert helper() == 6


{META.replace("E1", "E2")}def test_plain():
    assert 1 + 1 == 2
"""


def changed(old: str, new: str) -> set[str]:
    before, after = fingerprint_tests(old), fingerprint_tests(new)
    return {name for name in after if before.get(name) != after[name]}


@pytest.mark.req("R7.5")
@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("import math\n", "# 주석 추가\nimport math\n", set()),
        ("== 6", "==   6  # 서식만", set()),
        ("== 6", "== 7", {"test_uses_helper"}),
        ("EXPECTED = 3", "EXPECTED = 4", {"test_uses_helper"}),  # 상수로 뺀 기대값
        ("import math\n", "import math\nimport os\n", set()),
        ("import math\n", "import math\nprint('x')\n", {"test_uses_helper", "test_plain"}),
        ("import math\n", "import math\nEXPECTED2 = 1\n", set()),
        ("#E2", "#E3", {"test_plain"}),
        (
            "import math\n",
            "import math\nimport pytest\n\n\n@pytest.fixture(autouse=True)\ndef f(): ...\n",
            {"test_uses_helper", "test_plain"},
        ),
    ],
)
def test_changed_follows_dependencies(old: str, new: str, expected: set[str]) -> None:
    assert changed(BASE, BASE.replace(old, new)) == expected


@pytest.mark.req("R7.5")
def test_changed_follows_fixtures_and_class_members() -> None:
    fixture = (
        "import pytest\n\n\n@pytest.fixture(name='want')\ndef _want():\n    return 1\n\n\n"
        f"{META}def test_f(want):\n    assert want\n"
    )
    assert changed(fixture, fixture.replace("return 1", "return 2")) == {"test_f"}
    klass = (
        "class TestA:\n    want = 1\n\n"
        "    def test_x(self):\n        assert self.want\n\n"
        "    def test_y(self):\n        pass\n"
    )
    assert changed(klass, klass.replace("want = 1", "want = 2")) == {
        "TestA::test_x",
        "TestA::test_y",
    }


@pytest.mark.req("R7.5")
@pytest.mark.parametrize(
    ("before", "old", "new"),
    [
        ("def setup_module():\n    global E\n    E = 3\n", "E = 3", "E = 4"),
        ("def setUpModule():\n    helper(3)\n", "3", "4"),
        ("def setup_module():\n    fill()\ndef fill():\n    E.append(3)\n", "3", "4"),
        ("def pytest_generate_tests(metafunc):\n    use([3])\n", "3", "4"),
        ("pytest_plugins = ['a3']\n", "3", "4"),
        ("@pytest.fixture(**{'autouse': True})\ndef f():\n    return 3\n", "3", "4"),
        ("class Box:\n    want = 3\n", "3", "4"),
        ("_ = E.append(3)\n", "3", "4"),
        ("E['a'] = y = 3\n", "3", "4"),
        ("def reg(v):\n    E.append(v)\n    return print\n@reg(3)\ndef z(): ...\n", "3", "4"),
        ("class TestK:\n    want = 3\n", "3", "4"),
        ("def test_h():\n    return 3\n", "3", "4"),
        ("def test_z():\n    global E\n    E = 3\n", "E = 3", "E = 4"),
        ("def test_z():\n    E.append(3)\n", "3", "4"),
        ("def test_z():\n    E[0]['a'] = 3\n", "3", "4"),
        ("class Box:\n    E.append(3)\n", "3", "4"),
        ("def z(a=E.append(3)): ...\n", "3", "4"),
    ],
)
def test_changed_sees_indirect_edits(before: str, old: str, new: str) -> None:
    test = "def test_t():\n    assert E == Box.want == TestK.want == test_h()\n"
    content = f"E = []\n{before}{test}"
    assert "test_t" in changed(content, content.replace(old, new))


@pytest.mark.req("R7.5")
def test_changed_sees_sibling_methods() -> None:
    content = (
        "class TestA:\n    def test_h(self):\n        return 3\n\n"
        "    def test_t(self):\n        assert self.test_h()\n\n"
        "    def test_u(self):\n        pass\n"
    )
    assert changed(content, content.replace("3", "4")) == {"TestA::test_h", "TestA::test_t"}


SHARED = """\
import pytest

LIMIT = Box(3)


@pytest.fixture
def cart():
    return Cart()


def test_a(cart):
    assert cart.total() == LIMIT.value()


def test_b(cart):
    cart.add(2)
    rows = []
    rows.append(1)
    assert cart.total() == 2
"""


@pytest.mark.req("R7.7")
@pytest.mark.parametrize(
    "new",
    [
        SHARED.replace("cart.add(2)", "cart.add(3)"),
        SHARED.replace("== 2", "== LIMIT.value()"),
        SHARED + "\n\ndef test_c(cart):\n    cart.items = []\n    cart.add(LIMIT.value())\n",
        SHARED + "\n\ndef test_c():\n    LIMIT = []\n    LIMIT.append(3)\n",
    ],
)
def test_sharing_a_fixture_or_constant_is_not_a_change(new: str) -> None:
    assert changed(SHARED, new) <= {"test_b", "test_c"}
    assert changed(SHARED, SHARED.replace("return Cart()", "return Cart(1)")) == {
        "test_a",
        "test_b",
    }


@pytest.mark.req("R4.4")
@pytest.mark.parametrize(
    "decorator",
    ["@pytest.mark.usefixtures('db')", "@pytest.mark.parametrize('fixture_name', ['a'])"],
)
def test_decorators_mentioning_fixture_are_allowed(env: Env, decorator: str) -> None:
    content = f"import pytest\n\n\n{META}{decorator}\ndef test_x(fixture_name=1):\n    pass\n"
    assert env.write(content).ok


@pytest.mark.req("R7.5")
@pytest.mark.parametrize("line", ["TestA.want = 2\n", "_ = setattr(TestA, 'want', 2)\n"])
def test_changed_sees_class_patching(line: str) -> None:
    content = "class TestA:\n    want = 1\n\n    def test_t(self):\n        assert self.want\n"
    assert changed(content, content + line) == {"TestA::test_t"}


def test_adding_a_strategy_does_not_mark_other_tests() -> None:
    old = (
        "from hypothesis import strategies as st\n"
        "prices = st.integers()\ndef test_t(): use(prices)\n"
    )
    assert changed(old, old + "names = st.text()\ndef test_n(): use(names)\n") == {"test_n"}


@pytest.mark.req("R7.7")
def test_unchanged_tests_do_not_count_as_fixes(env: Env) -> None:
    env.write(BASE)
    file = "tests/generated/example/test_a.py"
    ids = [f"{file}::test_uses_helper", f"{file}::test_plain"]
    env.bus.emit("test_run", {"outcomes": dict.fromkeys(ids, "failed")})
    result = env.write(BASE.replace("== 6", "== 7"))
    assert [t["changed"] for t in result.data["tests"]] == [True, False]
    assert [env.state.tests[i].fix_count for i in ids] == [1, 0]


# -- 역할 --------------------------------------------------------------------


@pytest.mark.req("R3.1")
def test_spec_agent_cannot_get_file_tools(env: Env) -> None:
    assert env.registry.tool_names("spec") == []
    assert not env.call("read_file", role="spec", path="pkg/core.py").ok
    with pytest.raises(ValueError):
        register_file_tools(ToolRegistry(), env.workspace, env.bus, roles=["test", "spec"])
