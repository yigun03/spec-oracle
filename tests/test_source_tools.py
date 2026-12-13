"""report_bug, finish, analyze_project, get_function_context, 단일 역할 테스트 (tasks 3.6)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent.events import EventBus
from agent.roles import single_role
from agent.state import RunLimits, RunState
from agent.tools import source_tools
from agent.tools.analyzer import analyze_project
from agent.tools.coverage import CoverageReport, FunctionCoverage
from agent.tools.registry import ToolRegistry, ToolResult
from agent.tools.report import register_finish, register_report_bug
from agent.tools.source_tools import register_source_tools

SOURCE = '''\
class Cart:
    def __init__(self, items):
        self.items = items

    def total(self):
        """합계."""
        return sum(price(i) for i in self.items)


def price(item):
    if item < 0:
        raise ValueError
    return item


def checkout(items):
    return Cart(items).total()
'''

BUG = {
    "location": "shop.price",
    "expected": "0 이상",
    "actual": "음수",
    "evidence": ["README"],
    "repro": "price(-1)",
}


class Env:
    def __init__(self, root: Path) -> None:
        (root / "shop.py").write_text(SOURCE, encoding="utf-8")
        self.bus = EventBus("r")
        self.state = RunState()
        self.state.bind(self.bus)
        self.registry = ToolRegistry()
        self.collector: Any = SimpleNamespace(latest=None)
        analysis = analyze_project(root)
        register_source_tools(self.registry, root, analysis, self.collector)
        register_report_bug(self.registry, self.bus, self.state, analysis)
        register_finish(self.registry, ["spec", "test", "single"])

    def call(self, name: str, role: str = "single", **args: Any) -> ToolResult:
        return asyncio.run(self.registry.dispatch(role, name, args))  # type: ignore[arg-type]

    def cover(self, **rates: float) -> None:
        self.collector.latest = CoverageReport(
            total_line=0.5,
            total_branch=0.5,
            functions={
                f"shop.{name}": FunctionCoverage(path="shop.py", line=rate, missing=[11, 12])
                for name, rate in rates.items()
            },
        )


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


@pytest.mark.req("R2.2")
def test_functions_are_listed_by_reference_priority(env: Env) -> None:
    names = [f["name"] for f in env.call("analyze_project").data["functions"]]
    assert names[0] == "shop.price" and len(names) == 4
    env.cover(price=1.0)
    result = env.call("analyze_project", module="shop")
    last = result.data["functions"][-1]
    assert (last["name"], last["coverage"], last["priority"]) == ("shop.price", 1.0, 0.0)
    assert not env.call("analyze_project", module="nope").ok


def test_long_project_is_cut(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_tools, "MAX_LISTED_FUNCTIONS", 1)
    data = env.call("analyze_project").data
    assert len(data["functions"]) == 1 and data["omitted_functions"] == 3


@pytest.mark.req("R4.1")
@pytest.mark.req("R8.2")
def test_context_has_source_calls_and_gaps(env: Env) -> None:
    env.cover(price=0.5)
    data = env.call("get_function_context", qualified_name="shop.price").data
    assert "10: def price(item):" in data["source"] and "class Cart" not in data["source"]
    assert data["called_by"] == ["shop.Cart.total"]
    assert (data["coverage"], data["missing_lines"]) == (0.5, "11-12")
    checkout = env.call("get_function_context", qualified_name="shop.checkout").data
    assert checkout["calls"] == ["shop.Cart.__init__", "shop.Cart.total"]
    assert "coverage" not in checkout
    assert not env.call("get_function_context", qualified_name="shop.nope").ok


@pytest.mark.req("R10.1")
def test_bug_is_recorded_once_with_location(env: Env) -> None:
    seen: list[Any] = []
    env.bus.subscribe(seen.append)
    assert env.call("report_bug", **BUG).data == {"id": "SO-BUG-001"}
    assert seen[0].data == {"id": "SO-BUG-001", "path": "shop.py", "tests": [], **BUG}
    again = env.call("report_bug", **BUG)
    assert not again.ok and "SO-BUG-001" in again.summary
    assert env.call("report_bug", **{**BUG, "actual": "다름"}).data == {"id": "SO-BUG-002"}
    assert len(env.state.bugs) == 2


@pytest.mark.req("R10.1")
@pytest.mark.parametrize(
    "change",
    [{"location": "shop.nope"}, {"expected": " "}, {"evidence": []}, {"evidence": [" "]}],
)
def test_incomplete_bug_is_rejected(env: Env, change: dict[str, Any]) -> None:
    assert not env.call("report_bug", **{**BUG, **change}).ok
    assert env.state.bugs == []


@pytest.mark.req("R10.1")
def test_bug_can_only_claim_failing_tests(env: Env) -> None:
    tests = [{"name": name, "target": "shop.price", "spec_ref": None} for name in ("a", "b")]
    env.bus.emit("test_written", {"file": "t.py", "kind": "example", "tests": tests})
    env.bus.emit("test_run", {"outcomes": {"t.py::a": "failed", "t.py::b": "passed"}})
    refused = env.call("report_bug", **BUG, tests=["t.py::b"])
    assert not refused.ok and "t.py::a" in refused.summary
    assert env.call("report_bug", **BUG).data["unhandled_failures"] == ["t.py::a"]
    assert env.call("report_bug", **BUG, tests=["t.py::a"]).data == {"id": "SO-BUG-001"}
    assert len(env.state.bugs) == 1 and env.state.unhandled_failures == []
    assert not env.call("report_bug", **BUG, tests=["t.py::a"]).ok
    # 보고한 뒤 테스트를 바꾸면 다시 보고해야 하고, 버그는 늘지 않는다
    env.bus.emit("test_written", {"file": "t.py", "kind": "example", "tests": tests})
    assert env.state.unhandled_failures == ["t.py::a"]
    assert env.call("report_bug", **BUG, tests=["t.py::a"]).ok
    assert len(env.state.bugs) == 1 and env.state.bugs[0]["tests"] == ["t.py::a"]


def test_wrong_location_suggests_names(env: Env) -> None:
    result = env.call("report_bug", **{**BUG, "location": "Cart.total"})
    assert "shop.Cart.total" in result.summary


def test_finish_is_terminal(env: Env) -> None:
    result = env.call("finish", summary="다 했다")
    assert result.terminal and result.summary == "다 했다"


@pytest.mark.req("R3.1")
def test_tools_respect_roles(env: Env) -> None:
    assert env.registry.tool_names("spec") == ["finish"]
    # 분리 모드의 버그는 Judge 판정으로만 나온다
    assert "report_bug" not in env.registry.tool_names("test")
    with pytest.raises(ValueError):
        register_source_tools(ToolRegistry(), Path("."), analyze_project("."), roles=["spec"])


@pytest.mark.req("R17.1")
def test_single_role_prompt() -> None:
    role = single_role(RunLimits(target_line_coverage=0.75, no_progress_limit=7))
    assert "75% 이상" in role.system_prompt and "7회가 지나면" in role.system_prompt
    assert "{" not in role.system_prompt
    assert role.nudge(RunState()) is not None
