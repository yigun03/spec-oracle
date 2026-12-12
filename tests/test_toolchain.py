"""Phase 2 도구를 이어 붙인 흐름: 복사 → 작성 → 실행 → 커버리지 → 수정 (tasks 2.8).

각 도구의 세부 사례는 도구별 테스트에 있다. 여기서는 도구끼리 주고받는 값(테스트 ID, 경로,
이벤트)이 맞물리는지, 런 로그로 같은 상태가 복원되는지 본다.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from agent.events import EventBus, read_events
from agent.sandbox import Sandbox
from agent.state import RunState
from agent.tools.analyzer import analyze_project
from agent.tools.coverage import CoverageCollector, register_coverage_tools
from agent.tools.fs import register_file_tools
from agent.tools.registry import ToolRegistry, ToolResult
from agent.tools.runner import PytestRunner, register_runner_tools

SOURCE = '''\
def apply_discount(price: int, rate: float) -> int:
    """할인한다. 음수 가격은 ValueError."""
    if price < 0:
        raise ValueError("음수")
    return int(price * (1 + rate))
'''

TESTS = """\
from hypothesis import given, strategies as st

from shop.pricing import apply_discount


# so: kind=property target=shop.pricing.apply_discount spec_ref=pricing.apply_discount#P1
@given(price=st.integers(0, 10_000), rate=st.floats(0, 1))
def test_never_exceeds_price(price, rate):
    assert apply_discount(price, rate) <= price


# so: kind=property target=shop.pricing.apply_discount spec_ref=pricing.apply_discount#P2
@given(price=st.integers(0, 10_000))
def test_zero_rate_keeps_price(price):
    assert apply_discount(price, 0) == price
"""

FILE = "tests/generated/property/test_discount.py"
BUGGY, FINE = f"{FILE}::test_never_exceeds_price", f"{FILE}::test_zero_rate_keeps_price"


class Run:
    def __init__(self, tmp_path: Path) -> None:
        source = tmp_path / "target"
        (source / "shop").mkdir(parents=True)
        (source / "shop/__init__.py").write_text("")
        (source / "shop/pricing.py").write_text(SOURCE, encoding="utf-8")
        (source / "BUGS.md").write_text("정답지\n", encoding="utf-8")
        self.sandbox = Sandbox.create(source, tmp_path / "runs", "r1")
        self.log = self.sandbox.run_dir / "events.jsonl"
        self.bus = EventBus("r1", self.log)
        self.state = RunState()
        self.state.bind(self.bus)
        self.registry = ToolRegistry()
        self.collector = CoverageCollector(
            self.sandbox, analyze_project(self.sandbox.workspace), sys.executable
        )
        runner = PytestRunner(
            self.sandbox, python=sys.executable, hypothesis_seed=0, coverage=self.collector
        )
        register_file_tools(self.registry, self.sandbox.workspace, self.bus)
        register_runner_tools(self.registry, runner, self.bus)
        register_coverage_tools(self.registry, self.collector)

    def call(self, name: str, role: str = "test", **args: Any) -> ToolResult:
        return asyncio.run(self.registry.dispatch(role, name, args))  # type: ignore[arg-type]

    def write(self, content: str) -> ToolResult:
        return self.call(
            "write_test_file", kind="property", filename="test_discount.py", content=content
        )


@pytest.fixture
def run(tmp_path: Path) -> Run:
    return Run(tmp_path)


@pytest.mark.req("R7.1")
@pytest.mark.req("R5.3")
@pytest.mark.req("R8.1")
def test_failure_flows_from_source_bug_to_state(run: Run) -> None:
    assert run.write(TESTS).ok
    result = run.call("run_tests")
    assert result.ok
    (failure,) = result.data["failures"]
    assert failure["test"] == BUGGY
    assert set(failure["counterexamples"][0]["args"]) == {"price", "rate"}
    # 작성 때 등록한 ID와 실행 결과의 ID가 같아야 잠금 대상이 된다
    assert run.state.failing_spec_tests == {BUGGY}
    assert run.state.tests[FINE].outcome == "passed"
    assert run.state.modification_block_reason(BUGGY) is not None
    # 커버리지의 라인별 테스트도 같은 ID를 쓴다
    assert run.collector.latest is not None
    assert run.collector.latest.tests_for("shop/pricing.py", 5) == [BUGGY, FINE]
    gaps = run.call("get_coverage", scope="shop.pricing.apply_discount").data
    assert gaps["missing_lines"] == "4"


@pytest.mark.req("R7.7")
def test_only_edited_failing_test_counts_as_fix(run: Run) -> None:
    run.write(TESTS)
    run.call("run_tests")
    run.write(TESTS.replace("<= price", "<= price * 2"))
    run.call("run_tests")
    assert run.state.tests[BUGGY].fix_count == 1
    assert run.state.tests[FINE].fix_count == 0
    assert run.state.failing_spec_tests == set()


@pytest.mark.req("R12.1")
def test_log_replays_to_same_state(run: Run) -> None:
    run.write(TESTS)
    run.call("run_tests")
    replayed = RunState.from_events(read_events(run.log))
    assert replayed.tests == run.state.tests
    assert replayed.line_coverage == run.state.line_coverage
    assert replayed.function_coverage == run.state.function_coverage


@pytest.mark.req("R13.1")
def test_original_is_untouched_and_answers_do_not_leak(run: Run) -> None:
    run.write(TESTS)
    run.call("run_tests")
    assert run.sandbox.verify_original().unchanged
    assert not run.call("read_file", path="BUGS.md").ok
    assert "BUGS" not in run.log.read_text(encoding="utf-8")


@pytest.mark.req("R3.1")
def test_spec_role_gets_none_of_these_tools(run: Run) -> None:
    assert run.registry.tool_names("spec") == []
    assert run.registry.tool_names("test") == run.registry.tool_names("single")
