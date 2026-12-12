"""pytest 실행과 결과 파싱, 반례 추출 (tasks 2.3, 2.4, design §9, §11).

실제 pytest를 샌드박스에서 돌린다.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from agent.events import Event, EventBus
from agent.sandbox import Sandbox
from agent.state import RunState
from agent.tools.fs import PathError, register_file_tools
from agent.tools.registry import ToolRegistry, ToolResult
from agent.tools.runner import (
    MAX_REPORTED_FAILURES,
    PytestRunner,
    parse_counterexamples,
    parse_junit,
    read_pytest_options,
    register_runner_tools,
    resolve_targets,
)

EXAMPLE = "tests/generated/example"


class Env:
    """샌드박스와 도구."""

    def __init__(self, tmp_path: Path) -> None:
        source = tmp_path / "target"
        (source / "pkg").mkdir(parents=True)
        (source / "pkg/__init__.py").write_text("")
        (source / "pkg/core.py").write_text("def add(a, b):\n    return a + b\n")
        self.sandbox = Sandbox.create(source, tmp_path / "runs", "r1")
        self.workspace = self.sandbox.workspace
        # 테스트에서는 venv를 만들지 않고 지금 파이썬을 쓴다
        self.runner = PytestRunner(self.sandbox, timeout=60, python=sys.executable)
        self.bus = EventBus("r1")
        self.events: list[Event] = []
        self.bus.subscribe(self.events.append)
        self.state = RunState()
        self.state.bind(self.bus)
        self.registry = ToolRegistry()
        register_file_tools(self.registry, self.workspace, self.bus)
        register_runner_tools(self.registry, self.runner, self.bus)

    def add(self, content: str, path: str = "example/test_a.py") -> None:
        file = self.workspace / "tests/generated" / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")

    def call(self, name: str, role: str = "test", **args: Any) -> ToolResult:
        return asyncio.run(self.registry.dispatch(role, name, args))  # type: ignore[arg-type]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


ALL_OUTCOMES = """\
import pytest
from pkg.core import add

def test_ok():
    assert add(1, 2) == 3

def test_bad():
    assert add(1, 2) == 4

def test_raises():
    raise KeyError("k")

@pytest.mark.parametrize("v", ["a b", "x::y", "- z"])
def test_param(v):
    assert v != "x::y"

@pytest.mark.xfail(reason="이유")
def test_xfail():
    assert 0

@pytest.mark.xfail(reason="이유", strict=False)
def test_xpass():
    pass

@pytest.mark.xfail(reason="이유", strict=True)
def test_xpass_strict():
    pass

def test_skip():
    pytest.skip("나중에")

class TestAdd:
    class TestInner:
        def test_method(self):
            assert add(1, 1) == 2

@pytest.fixture
def broken():
    yield
    raise RuntimeError("정리 실패")

def test_teardown(broken):
    pass
"""


@pytest.mark.req("R7.1")
def test_every_outcome_is_classified(env: Env) -> None:
    env.add(ALL_OUTCOMES)
    report = env.runner.run(["tests/generated"])
    assert report.error is None
    prefix = f"{EXAMPLE}/test_a.py::"
    assert {k.removeprefix(prefix): v for k, v in report.outcomes.items()} == {
        "test_ok": "passed",
        "test_bad": "failed",
        "test_raises": "failed",
        "test_param": "failed",
        "test_xfail": "xfailed",
        "test_xpass": "xpassed",
        "test_xpass_strict": "xpassed",
        "test_skip": "skipped",
        "TestAdd::TestInner::test_method": "passed",
        "test_teardown": "error",
    }
    assert report.unregistered == []


@pytest.mark.req("R7.1")
def test_failures_are_structured(env: Env) -> None:
    env.add(ALL_OUTCOMES)
    failures = {f.case.split("::", 1)[1]: f for f in env.runner.run(["tests/generated"]).failures}
    assert set(failures) == {"test_bad", "test_raises", "test_param[x::y]", "test_teardown"}
    bad = failures["test_bad"]
    assert (bad.error_type, bad.kind, bad.outcome) == ("AssertionError", "example", "failed")
    assert "assert 3 == 4" in bad.message
    assert "assert add(1, 2) == 4" in bad.traceback
    assert failures["test_raises"].error_type == "KeyError"
    assert failures["test_teardown"].error_type == "RuntimeError"
    assert failures["test_param[x::y]"].test == f"{EXAMPLE}/test_a.py::test_param"


@pytest.mark.req("R7.1")
def test_collection_error_marks_all_tests_in_file(env: Env) -> None:
    env.add("import nope\n\ndef test_x(): pass\n\ndef test_y(): pass\n", "example/test_broken.py")
    env.add("def test_ok(): pass\n", "property/test_fine.py")
    report = env.runner.run(["tests/generated"])
    assert report.outcomes == {
        f"{EXAMPLE}/test_broken.py::test_x": "error",
        f"{EXAMPLE}/test_broken.py::test_y": "error",
        "tests/generated/property/test_fine.py::test_ok": "passed",
    }
    assert report.failures[0].error_type == "ModuleNotFoundError"
    assert str(env.workspace) not in report.failures[0].model_dump_json()


def test_same_filename_in_two_kinds(env: Env) -> None:
    env.add("def test_x(): pass\n", "example/test_same.py")
    env.add("def test_x(): assert 0\n", "property/test_same.py")
    assert env.runner.run(["tests/generated"]).outcomes == {
        f"{EXAMPLE}/test_same.py::test_x": "passed",
        "tests/generated/property/test_same.py::test_x": "failed",
    }


def test_settings_above_workspace_are_ignored(env: Env) -> None:
    """런 디렉토리 위에는 SpecOracle 자신의 pytest 설정과 conftest가 있다."""
    top = env.sandbox.run_dir.parent
    (top / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '--no-such-option'\n")
    (env.sandbox.run_dir / "conftest.py").write_text("raise RuntimeError('읽으면 안 된다')\n")
    env.add("def test_ok(): pass\n")
    assert env.runner.run(["tests/generated"]).count("passed") == 1


def test_target_settings_keep_paths_but_not_options(env: Env) -> None:
    (env.workspace / "pytest.ini").write_text(
        "[pytest]\naddopts = --no-such-option\npythonpath = lib\npython_functions = check\n"
        "norecursedirs = example docs\nrequired_plugins = no-such-plugin\n"
        "filterwarnings = error\nasyncio_mode = auto\n"
    )
    (env.workspace / "lib").mkdir()
    (env.workspace / "lib/helper.py").write_text("X = 1\n")
    env.add("import helper\n\ndef test_ok(): assert helper.X == 1\n")
    report = env.runner.run(["tests/generated"])
    assert report.count("passed") == 1, report


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("pytest.ini", "[pytest]\npythonpath = a b\n", "a b"),
        ("pytest.toml", "[pytest]\npythonpath = ['a']\n", ["a"]),
        ("pyproject.toml", "[tool.pytest.ini_options]\npythonpath = 'a'\n", "a"),
        ("pyproject.toml", "[tool.pytest]\npythonpath = ['a']\n", ["a"]),
        ("pyproject.toml", "[project]\nname='x'\n", None),
        ("pyproject.toml", "깨진 = = 파일", None),
        ("tox.ini", "[pytest]\npythonpath = a\n", "a"),
        ("setup.cfg", "[tool:pytest]\npythonpath = a\n", "a"),
        ("setup.cfg", "[metadata\nname = %(x\n", None),
    ],
)
def test_read_pytest_options(tmp_path: Path, name: str, text: str, expected: Any) -> None:
    (tmp_path / name).write_text(text, encoding="utf-8")
    assert read_pytest_options(tmp_path).get("pythonpath") == expected


@pytest.mark.req("R7.1")
@pytest.mark.parametrize(
    ("conftest", "test"),
    [
        ("collect_ignore_glob = ['tests/generated/example/*']\n", "def test_lost(): assert 0\n"),
        (
            "def pytest_collection_modifyitems(items):\n"
            "    items[:] = [i for i in items if i.name != 'test_lost']\n",
            "def test_lost(): assert 0\n",
        ),
        ("", "class TestA:\n    def __init__(self): pass\n    def test_lost(self): assert 0\n"),
        ("", "import pytest\ndef test_lost(): pytest.exit('끝', returncode=0)\n"),
    ],
)
def test_tests_that_did_not_run_are_reported(env: Env, conftest: str, test: str) -> None:
    (env.workspace / "conftest.py").write_text(conftest, encoding="utf-8")
    env.add(test)
    env.add("def test_ok(): pass\n", "characterization/test_ok.py")
    report = env.runner.run(["tests/generated"])
    assert [t.split("::")[-1] for t in report.not_run] == ["test_lost"]
    assert "실행되지 않은 테스트 1" in env.call("run_tests").summary
    # 지정한 테스트만 비교한다
    assert env.runner.run(["tests/generated/characterization"]).not_run == []


def test_run_that_ends_before_any_result_is_an_error(env: Env) -> None:
    env.add("import pytest\ndef test_x(): pytest.exit('끝', returncode=0)\n")
    assert not env.runner.run(["tests/generated"]).ok


@pytest.mark.req("R7.1")
def test_skipped_module_is_skipped_not_error(env: Env) -> None:
    env.add("import pytest\npytest.importorskip('no_such_module')\n\ndef test_x(): pass\n")
    report = env.runner.run(["tests/generated"])
    assert report.outcomes == {f"{EXAMPLE}/test_a.py::test_x": "skipped"}
    assert report.not_run == [] and report.error is None


def test_xpass_with_dash_in_parameter(env: Env) -> None:
    env.add(
        "import pytest\n\n@pytest.mark.xfail(reason='r - s', strict=False)\n"
        "@pytest.mark.parametrize('v', ['a - b'])\ndef test_x(v): pass\n"
    )
    assert env.runner.run(["tests/generated"]).count("xpassed") == 1


@pytest.mark.req("R13.2")
def test_timeout_names_the_running_test(env: Env) -> None:
    env.add("def test_first(): pass\n\ndef test_hang():\n    while True: pass\n")
    report = env.runner.run(["tests/generated"], timeout=5)
    assert report.timed_out and not report.ok
    assert "test_a.py::test_hang" in (report.error or "")


def test_crash_is_an_error_not_a_pass(env: Env) -> None:
    env.add("import os\n\ndef test_x(): os._exit(0)\n")
    assert not env.runner.run(["tests/generated"]).ok
    env.add("import os\n\ndef test_x(): os._exit(3)\n")
    error = env.runner.run(["tests/generated"]).error or ""
    assert "코드 3" in error
    assert str(env.sandbox.run_dir) not in error


def test_stale_result_is_not_reused(env: Env) -> None:
    env.add("def test_x(): pass\n")
    assert env.runner.run(["tests/generated"]).ok
    env.add("import os\n\ndef test_x(): os._exit(0)\n")
    assert not env.runner.run(["tests/generated"]).ok


@pytest.mark.req("R7.5")
def test_dynamic_tests_are_reported_as_unregistered(env: Env) -> None:
    env.add("def test_ok(): pass\n\ndef h(): pass\n\nglobals()['test_hidden'] = h\n")
    report = env.runner.run(["tests/generated"])
    assert report.unregistered == [f"{EXAMPLE}/test_a.py::test_hidden"]
    assert "등록되지 않은" in env.call("run_tests").summary


def test_parse_handles_empty_suite(tmp_path: Path) -> None:
    assert parse_junit("<testsuites><testsuite/></testsuites>", tmp_path).outcomes == {}


# -- Hypothesis 반례 ---------------------------------------------------------

PROPERTY = """\
from hypothesis import example, given, strategies as st

@given(x=st.integers(), s=st.text())
def test_small(x, s):
    assert x < 10

@given(x=st.integers())
def test_two_bugs(x):
    if x > 100:
        raise ValueError("크다")
    if x < -100:
        raise KeyError("작다")

@example(x=7)
@given(x=st.integers())
def test_explicit(x):
    assert x != 7

@given(st.data())
def test_draw(data):
    assert data.draw(st.integers()) < 3

@given(s=st.just("a\\n)\\nFailing test case: z("))
def test_tricky(s):
    assert 0
"""


@pytest.mark.req("R5.3")
def test_minimal_counterexamples_from_real_hypothesis(env: Env) -> None:
    env.add(PROPERTY, "property/test_p.py")
    report = env.runner.run(["tests/generated"])
    found = {f.test.split("::")[1]: f.counterexamples for f in report.failures}
    assert found["test_small"][0].args == {"x": "10", "s": "''"}
    assert found["test_small"][0].text.startswith("test_small(\n    x=10,")
    assert sorted(c.args["x"] for c in found["test_two_bugs"]) == ["-101", "101"]
    assert found["test_explicit"][0].explicit and found["test_explicit"][0].args == {"x": "7"}
    assert found["test_draw"][0].text.endswith("Draw 1: 3")
    assert len(found["test_tricky"]) == 1
    event = {f["test"].split("::")[1]: f for f in report.event_data()["failures"]}
    assert event["test_small"]["counterexample"] == found["test_small"][0].text


@pytest.mark.req("R5.3")
def test_tool_returns_counterexample(env: Env) -> None:
    env.add(PROPERTY, "property/test_p.py")
    result = env.call("run_tests", paths=["tests/generated/property/test_p.py::test_small"])
    (failure,) = result.data["failures"]
    assert failure["counterexamples"][0]["args"]["x"] == "10"


@pytest.mark.req("R5.3")
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 이전 버전의 표기
        ("E   Falsifying example: test_x(\nE       n=0,\nE   )", [("test_x", {"n": "0"})]),
        ("Falsifying example: test_x(n=0)", [("test_x", {"n": "0"})]),
        ("E   Failing test case: test_x()", [("test_x", {})]),
        (
            "    | Falsifying explicit example: test_x(\n    |     n=[1, 2],  # 설명\n    | )",
            [("test_x", {"n": "[1, 2]"})],
        ),
        ("Falsifying example: test_x(\n    o=<O object at 0x1>,\n)", [("test_x", {})]),
        (
            "Falsifying example: test_x(\n    self=<A object at 0x1>,\n    n=[1,\n     2],\n)",
            [("test_x", {"n": "[1,\n     2]"})],
        ),
        ("Falsifying example: test_x(\n    n=0,", []),  # 잘린 출력
        ("E   assert 'Falsifying example: test_x(' == 1", []),
        ("assert 0", []),
    ],
)
def test_parse_counterexamples(text: str, expected: list[tuple[str, dict[str, str]]]) -> None:
    assert [(c.test, c.args) for c in parse_counterexamples(text)] == expected


@pytest.mark.req("R5.3")
def test_property_test_in_class(env: Env) -> None:
    env.add(
        "from hypothesis import given, strategies as st\n\nclass TestA:\n"
        "    @given(x=st.integers())\n    def test_m(self, x):\n        assert x < 10\n"
    )
    (failure,) = env.runner.run(["tests/generated"]).failures
    assert failure.counterexamples[0].args == {"x": "10"}


def test_huge_counterexample_is_clipped(env: Env) -> None:
    env.add(
        "from hypothesis import given, strategies as st\n\n"
        "@given(x=st.just('a' * 300_000))\ndef test_x(x): assert 0\n"
    )
    assert len(env.call("run_tests").model_dump_json()) < 10_000
    assert len(env.events[-1].model_dump_json()) < 10_000


def test_failures_without_hypothesis_have_no_counterexample(env: Env) -> None:
    env.add("def test_x(): assert 0\n")
    report = env.runner.run(["tests/generated"])
    assert report.failures[0].counterexamples == []
    assert "counterexample" not in report.event_data()["failures"][0]


@pytest.mark.req("N3")
def test_seed_makes_inputs_reproducible(env: Env) -> None:
    env.add(
        "from pathlib import Path\n"
        "from hypothesis import given, strategies as st\n\n"
        "@given(st.integers())\n"
        "def test_x(n):\n"
        "    with Path('seen.txt').open('a') as f: f.write(f'{n} ')\n"
        "    assert n < 1000\n",
        "property/test_seed.py",
    )
    seen = env.workspace / "seen.txt"

    def inputs(seed: int) -> str:
        seen.unlink(missing_ok=True)
        runner = PytestRunner(env.sandbox, python=sys.executable, hypothesis_seed=seed)
        assert runner.run(["tests/generated"]).count("failed") == 1
        return seen.read_text()

    first = inputs(1)
    assert inputs(1) == first
    assert inputs(2) != first


# -- 실행 대상 ---------------------------------------------------------------


def test_targets(env: Env) -> None:
    env.add("def test_x(): pass\n\nclass TestA:\n    def test_y(self): pass\n")
    file = f"{EXAMPLE}/test_a.py"
    resolve = lambda paths=None, kind=None: resolve_targets(env.workspace, paths, kind)  # noqa: E731
    assert resolve() == ["tests/generated"]
    assert resolve(kind="example") == [EXAMPLE]
    for target in (file, f"{file}::test_x", f"{file}::test_x[1]", f"{file}::TestA"):
        assert resolve([target]) == [target]


@pytest.mark.parametrize(
    ("paths", "kind"),
    [
        (["pkg/core.py"], None),
        (["../x.py"], None),
        (["--version"], None),
        ([f"{EXAMPLE}/none.py"], None),
        ([f"{EXAMPLE}/test_a.py::test_none"], None),
        ([EXAMPLE], "example"),
        (None, "property"),
    ],
)
def test_bad_targets_are_rejected(env: Env, paths: list[str] | None, kind: str | None) -> None:
    env.add("def test_x(): pass\n")
    with pytest.raises(PathError):
        resolve_targets(env.workspace, paths, kind)
    assert not env.call("run_tests", paths=paths, kind=kind).ok


# -- 도구 --------------------------------------------------------------------


@pytest.mark.req("R7.1")
def test_tool_updates_state_through_events(env: Env) -> None:
    content = (
        "# so: kind=example target=pkg.core.add spec_ref=core.add#E1\n"
        "def test_bad():\n    assert 1 == 2\n"
    )
    assert env.call("write_test_file", kind="example", filename="test_a.py", content=content).ok
    result = env.call("run_tests")
    assert result.ok and result.summary.startswith("실패 1")
    assert [e.type for e in env.events] == ["test_written", "test_run"]
    data = env.events[-1].data
    test = f"{EXAMPLE}/test_a.py::test_bad"
    assert (data["passed"], data["failed"], data["xfailed"]) == (0, 1, 0)
    assert data["failures"][0]["test"] == test
    assert env.state.failing_spec_tests == {test}


@pytest.mark.req("R7.1")
def test_failed_run_does_not_change_state(env: Env) -> None:
    env.add("import os\nos._exit(1)\n")
    assert not env.call("run_tests").ok
    assert env.events == []


def test_failures_sent_to_llm_are_limited(env: Env) -> None:
    env.add("\n".join(f"def test_{i}(): assert 0" for i in range(MAX_REPORTED_FAILURES + 3)))
    result = env.call("run_tests")
    assert len(result.data["failures"]) == MAX_REPORTED_FAILURES
    assert result.data["omitted_failures"] == 3
    assert len(env.events[-1].data["failures"]) == MAX_REPORTED_FAILURES + 3


@pytest.mark.req("R3.1")
def test_spec_agent_cannot_run_tests(env: Env) -> None:
    assert env.registry.tool_names("spec") == []
    with pytest.raises(ValueError):
        register_runner_tools(ToolRegistry(), env.runner, env.bus, roles=["spec"])
