"""커버리지 측정과 파싱 (tasks 2.5, R8.1, R8.2, design §11). 실제 coverage를 샌드박스에서 돌린다."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from agent.events import Event, EventBus
from agent.sandbox import Sandbox
from agent.state import RunState
from agent.tools.analyzer import analyze_project
from agent.tools.coverage import (
    MAX_LISTED_FUNCTIONS,
    CoverageCollector,
    line_ranges,
    parse_coverage,
    register_coverage_tools,
)
from agent.tools.registry import ToolRegistry, ToolResult
from agent.tools.runner import PytestRunner, register_runner_tools

CORE = '''\
"""예제."""

RATE = 10


def grade(
    score: int,
) -> str:
    """등급."""
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    return "C"


class Cart:
    def total(self, items):
        def add(a, b):
            return a + b

        result = 0
        for item in items:
            result = add(result, item)
        return result


def unused():
    return 1
'''
GRADE, TOTAL, UNUSED = "pkg.core.grade", "pkg.core.Cart.total", "pkg.core.unused"
EXAMPLE = "tests/generated/example/test_a.py"
PROPERTY = "tests/generated/property/test_p.py"


class Env:
    def __init__(self, tmp_path: Path) -> None:
        source = tmp_path / "target"
        (source / "pkg/nested").mkdir(parents=True)
        (source / "pkg/__init__.py").write_text("")
        (source / "pkg/core.py").write_text(CORE, encoding="utf-8")
        # __init__.py가 없는 폴더의, 한 번도 import되지 않는 파일
        (source / "pkg/nested/never.py").write_text("def f():\n    return 1\n")
        (source / ".coveragerc").write_text("[run]\nomit = *\n")
        self.sandbox = Sandbox.create(source, tmp_path / "runs", "r1")
        self.workspace = self.sandbox.workspace
        self.collector = CoverageCollector(
            self.sandbox, analyze_project(self.workspace), sys.executable
        )
        self.runner = PytestRunner(
            self.sandbox, timeout=60, python=sys.executable, coverage=self.collector
        )
        self.bus = EventBus("r1")
        self.events: list[Event] = []
        self.bus.subscribe(self.events.append)
        self.state = RunState()
        self.state.bind(self.bus)
        self.registry = ToolRegistry()
        register_runner_tools(self.registry, self.runner, self.bus)
        register_coverage_tools(self.registry, self.collector)

    def add(self, content: str, path: str = EXAMPLE) -> None:
        file = self.workspace / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")

    def run(self, *targets: str) -> Any:
        report = self.runner.run(list(targets) or ["tests/generated"])
        assert report.ok and report.coverage_error is None, report
        return self.collector.latest

    def call(self, name: str, **args: Any) -> ToolResult:
        return asyncio.run(self.registry.dispatch("test", name, args))


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


HIGH = "from pkg.core import grade\n\ndef test_high():\n    assert grade(95) == 'A'\n"
LOW = "from pkg.core import grade\n\ndef test_low():\n    assert grade(10) == 'C'\n"


@pytest.mark.req("R8.1")
def test_lines_and_branches_per_file_and_function(env: Env) -> None:
    env.add(HIGH)
    report = env.run()
    core = report.files["pkg/core.py"]
    assert core.missing == [12, 13, 14, 19, 20, 22, 23, 24, 25, 29]
    assert (10, 12) in core.missing_branches
    # 본문 5문장 중 2개. def 줄과 독스트링은 세지 않는다
    assert report.functions[GRADE].line == 0.4
    assert report.functions[GRADE].missing == [12, 13, 14]
    assert report.functions[UNUSED].line == 0.0
    assert report.functions[TOTAL].missing == [19, 20, 22, 23, 24, 25]


@pytest.mark.req("R8.1")
def test_only_source_files_are_counted(env: Env) -> None:
    env.add(HIGH)
    report = env.run()
    assert set(report.files) == {"pkg/__init__.py", "pkg/core.py", "pkg/nested/never.py"}
    assert report.files["pkg/nested/never.py"].covered == []
    statements = sum(len(f.covered) + len(f.missing) for f in report.files.values())
    covered = sum(len(f.covered) for f in report.files.values())
    assert report.total_line == round(covered / statements, 4)
    assert 0 < report.total_branch < 1


@pytest.mark.req("R8.1")
def test_lines_know_which_tests_ran_them(env: Env) -> None:
    env.add(
        HIGH + "\nclass TestLow:\n    def test_low(self):\n        assert grade(10) == 'C'\n"
        "\nimport pytest\n\n@pytest.mark.parametrize('v', [80, 85])\n"
        "def test_mid(v):\n    assert grade(v) == 'B'\n"
    )
    env.add(
        "from hypothesis import given, strategies as st\nfrom pkg.core import grade\n\n"
        "@given(st.integers(90, 100))\ndef test_prop(n):\n    assert grade(n) == 'A'\n",
        PROPERTY,
    )
    report = env.run()
    high, low, mid = (f"{EXAMPLE}::{n}" for n in ("test_high", "TestLow::test_low", "test_mid"))
    prop = f"{PROPERTY}::test_prop"
    # 여러 테스트가 같은 라인을 실행해도 모두 남는다. 속성 테스트도 자기 이름으로 남는다
    assert report.tests_for("pkg/core.py", 10) == sorted([high, low, mid, prop])
    assert report.tests_for("pkg/core.py", 11) == sorted([high, prop])
    assert report.tests_for("pkg/core.py", 13) == [mid]
    assert report.tests_for("pkg/core.py", 14) == [low]
    assert report.tests_for("pkg/core.py", 25) == []  # 실행되지 않은 라인
    assert report.tests_for("pkg/core.py", 3) is None  # import 시점
    assert report.tests_for("none.py", 1) is None


@pytest.mark.req("R8.1")
@pytest.mark.parametrize(
    "content",
    [
        # 테스트 파일을 읽는 중에 실행
        "from pkg.core import grade\nR = grade(95)\n\ndef test_a(): grade(95)\n\n"
        "def test_b(): assert R == 'A'\n",
        # 여러 테스트가 함께 쓰는 fixture
        "import pytest\nfrom pkg.core import grade\n\n@pytest.fixture(scope='module')\n"
        "def r(): return grade(95)\n\ndef test_a(r): pass\n\ndef test_b(r): assert r == 'A'\n",
    ],
)
def test_shared_execution_is_not_credited_to_one_test(env: Env, content: str) -> None:
    env.add(content)
    assert env.run().tests_for("pkg/core.py", 11) is None


@pytest.mark.req("R8.1")
def test_import_inside_test_does_not_own_module_lines(env: Env) -> None:
    env.add("def test_a():\n    import pkg.core\n\ndef test_b():\n    import pkg.core\n")
    assert env.run().tests_for("pkg/core.py", 3) is None


@pytest.mark.req("R8.1")
def test_uncalled_code_is_never_counted_as_covered(env: Env) -> None:
    (env.workspace / "pkg/tricky.py").write_text(
        "class C:\n"
        "    @property\n    def v(self):\n        if self._v:\n            return 1\n"
        "        return 0\n\n"
        "    @v.setter\n    def v(self, x):\n        self._v = x\n\n\n"
        "def one(x): return x * 2\n\n\n"
        "def used(x): return x\n\n\n"
        "def wrapped(\n    a,\n    b=1,\n): return a\n\n\n"
        "def hidden():  # pragma: no cover\n    return 1\n"
    )
    env.collector.analysis = analyze_project(env.workspace)
    env.add("from pkg.tricky import C, used\n\ndef test_x():\n    C().v = used(1)\n")
    report = env.run()
    functions = report.functions
    assert functions["pkg.tricky.wrapped"].line == 0.0
    assert report.tests_for("pkg/tricky.py", 13) is None  # 한 줄 함수는 호출 여부를 알 수 없다
    assert functions["pkg.tricky.C.v"].missing == [4, 5, 6]  # getter가 setter에 가려지지 않는다
    assert functions["pkg.tricky.C.v"].line == 0.25
    assert functions["pkg.tricky.one"].line == 0.0
    assert functions["pkg.tricky.used"].line == 1.0
    assert functions["pkg.tricky.hidden"].line == 0.0


def test_target_module_named_coverage_does_not_block_runs(env: Env) -> None:
    (env.workspace / "coverage.py").write_text("raise RuntimeError('대상의 모듈')\n")
    env.add(HIGH)
    assert env.run().functions[GRADE].line == 0.4
    assert env.run(EXAMPLE).functions[GRADE].line == 0.4  # 합치기도 된다


@pytest.mark.req("R8.1")
def test_partial_runs_accumulate_and_full_run_resets(env: Env) -> None:
    env.add(HIGH)
    env.add(LOW, PROPERTY)
    assert env.run(EXAMPLE).functions[GRADE].missing == [12, 13, 14]
    assert env.run(PROPERTY).functions[GRADE].missing == [13]
    (env.workspace / PROPERTY).unlink()
    assert env.run().functions[GRADE].missing == [12, 13, 14]


@pytest.mark.req("R8.1")
def test_failed_run_keeps_previous_coverage(env: Env) -> None:
    env.add(HIGH)
    before = env.run()
    env.add("import os\n\ndef test_x(): os._exit(1)\n")
    assert not env.runner.run(["tests/generated"]).ok
    assert env.collector.latest == before
    env.add(LOW)
    assert env.run(EXAMPLE).functions[GRADE].missing == [13]  # 앞선 결과에 이어서 합쳐진다


def test_results_are_the_same_with_coverage(env: Env) -> None:
    env.add(HIGH + "\ndef test_bad():\n    assert grade(1) == 'A'\n")
    assert env.runner.run(["tests/generated"]).outcomes == {
        f"{EXAMPLE}::test_high": "passed",
        f"{EXAMPLE}::test_bad": "failed",
    }


@pytest.mark.req("R2.2")
def test_rates_feed_priority_scores(env: Env) -> None:
    env.add(HIGH)
    rates = env.run().function_rates()
    scores = {
        f.qualified_name: f.priority for f in analyze_project(env.workspace, rates).functions()
    }
    assert scores[GRADE] == pytest.approx(3 * 0.6)
    assert scores[UNUSED] == 1.0


def test_parse_without_statements(tmp_path: Path) -> None:
    for name in ("empty.py", "lost.py"):
        (tmp_path / name).write_text("")
    analysis = analyze_project(tmp_path)
    raw = {"files": {"empty.py": {"executed_lines": [], "missing_lines": []}}}
    report = parse_coverage(raw, analysis, tmp_path)
    assert (report.total_line, report.total_branch) == (1.0, 1.0)
    assert report.unmeasured == ["lost.py"]


@pytest.mark.req("R8.1")
def test_nothing_measured_is_not_full_coverage(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    with pytest.raises(ValueError):
        parse_coverage({"files": {}}, analyze_project(tmp_path), tmp_path)


@pytest.mark.parametrize(
    ("lines", "text"), [([], ""), ([3], "3"), ([5, 3, 4, 9, 9], "3-5, 9"), ([1, 3], "1, 3")]
)
def test_line_ranges(lines: list[int], text: str) -> None:
    assert line_ranges(lines) == text


# -- 도구 --------------------------------------------------------------------


@pytest.mark.req("R8.1")
def test_run_tests_emits_coverage_update(env: Env) -> None:
    env.add(HIGH)
    result = env.call("run_tests")
    assert "라인" in result.summary and "브랜치" in result.summary
    assert [e.type for e in env.events] == ["test_run", "coverage_update"]
    latest = env.collector.latest
    assert latest is not None
    assert env.state.line_coverage == latest.total_line
    assert env.state.branch_coverage == latest.total_branch
    assert env.state.function_coverage[GRADE] == 0.4
    assert env.events[-1].data["files"]["pkg/core.py"]["missing"][:3] == [12, 13, 14]


@pytest.mark.req("R8.2")
def test_get_coverage_shows_gaps(env: Env) -> None:
    assert not env.call("get_coverage").ok  # 아직 재지 않았다
    env.add(HIGH)
    env.call("run_tests")
    overview = env.call("get_coverage").data
    assert list(overview["incomplete_functions"])[0] == TOTAL  # 빠진 라인이 많은 순
    assert overview["incomplete_functions"][GRADE]["missing_lines"] == "12-14"
    function = env.call("get_coverage", scope=GRADE).data
    assert function["missing_branches"] == ["10행 → 12행", "12행 → 13행", "12행 → 14행"]
    for scope in ("pkg.core", "pkg/core.py"):
        assert env.call("get_coverage", scope=scope).data["functions"][GRADE] == 0.4
    assert not env.call("get_coverage", scope="pkg.none").ok


@pytest.mark.req("R8.1")
def test_measurement_failure_still_returns_test_results(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.add(HIGH)
    monkeypatch.setattr(env.collector, "collect", lambda full: "이유")
    result = env.call("run_tests")
    assert result.ok and "커버리지 측정 실패: 이유" in result.summary
    assert [e.type for e in env.events] == ["test_run"]


@pytest.mark.req("R8.1")
@pytest.mark.parametrize(
    ("broken", "reason"),
    [("missing", "만들어지지 않았다"), ("combine", "합치지 못했다"), ("json", "읽지 못했다")],
)
def test_collect_failures_keep_last_report(env: Env, broken: str, reason: str) -> None:
    env.add(HIGH)
    before = env.run()
    reports = env.sandbox.run_dir / "reports"
    new = reports / "coverage.new.db"
    if broken == "combine":
        (reports / "coverage.db").write_text("깨진 데이터")
    if broken != "missing":
        new.write_text("깨진 데이터")
    error = env.collector.collect(full=broken != "combine")
    assert error is not None and reason in error
    assert str(env.sandbox.run_dir) not in error
    assert env.collector.latest == before


def test_long_function_list_is_cut(env: Env) -> None:
    count = MAX_LISTED_FUNCTIONS + 5
    (env.workspace / "pkg/many.py").write_text(
        "\n".join(f"def f{i}():\n    return {i}" for i in range(count))
    )
    env.collector.analysis = analyze_project(env.workspace)
    env.add(HIGH)
    env.run()
    data = env.call("get_coverage").data
    assert len(data["incomplete_functions"]) == MAX_LISTED_FUNCTIONS
    assert data["omitted_functions"] == count + 4 - MAX_LISTED_FUNCTIONS


@pytest.mark.req("R3.1")
def test_spec_agent_cannot_see_coverage(env: Env) -> None:
    assert env.registry.tool_names("spec") == []
    with pytest.raises(ValueError):
        register_coverage_tools(ToolRegistry(), env.collector, roles=["spec"])
