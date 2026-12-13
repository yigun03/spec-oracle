"""커버리지 측정과 파싱 (tasks 2.5, R8.1, R8.2). design §11.

테스트 실행을 `coverage run`으로 감싸 라인·브랜치 커버리지와 라인별 실행 테스트를 기록하고,
`coverage json` 결과를 분석기가 아는 파일·함수 단위로 바꾼다.
"""

from __future__ import annotations

import ast
import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from agent.events import AgentName, EventBus
from agent.sandbox import RunResult, Sandbox
from agent.tools.analyzer import ModuleInfo, ProjectAnalysis
from agent.tools.registry import Tool, ToolInput, ToolRegistry, ToolResult

REPORT_TIMEOUT_SEC = 60
MAX_LISTED_FUNCTIONS = 30

COVERAGE_RC = """\
[run]
branch = true
source = .
relative_files = true
core = ctrace

[report]
include_namespace_packages = true
ignore_errors = true
exclude_lines =
    if (typing\\.)?TYPE_CHECKING:
partial_branches =
    (?!)

[json]
show_contexts = true
"""

# 샌드박스의 파이썬으로 실행된다. 테스트가 바뀔 때마다 커버리지 문맥을 테스트 ID로 바꾼다.
LAUNCHER = '''\
"""SpecOracle이 만든 파일: 테스트 ID를 커버리지 문맥으로 기록하며 pytest를 실행한다."""

import os
import sys

import coverage
import pytest


class ContextPlugin:
    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        current = coverage.Coverage.current()
        if current is not None:
            current.switch_context(item.nodeid.split("[", 1)[0])
        self.current_test = item.nodeid.split("[", 1)[0]
        yield
        if current is not None:
            current.switch_context("")

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef):
        # 여러 테스트가 함께 쓰는 fixture의 실행은 첫 테스트의 것으로 기록하지 않는다
        current = coverage.Coverage.current()
        shared = current is not None and fixturedef.scope != "function"
        if shared:
            current.switch_context("")
        yield
        if shared:
            current.switch_context(self.current_test)


if __name__ == "__main__":
    sys.path.insert(0, os.getcwd())  # `python -m pytest`와 같은 import 경로
    sys.exit(pytest.main(sys.argv[1:], plugins=[ContextPlugin()]))
'''


class FileCoverage(BaseModel):
    """파일 하나의 커버리지."""

    covered: list[int] = []
    missing: list[int] = []
    branches: int = 0
    covered_branches: int = 0
    missing_branches: list[tuple[int, int]] = []  # (분기 라인, 가지 않은 라인). 음수는 함수 끝
    tests: dict[int, list[str]] = {}  # 라인 → 그 라인을 실행한 테스트 ID
    shared: list[int] = []  # 어느 테스트에 속하는지 한정할 수 없는 라인


class FunctionCoverage(BaseModel):
    """함수 하나의 커버리지. 본문만 센다."""

    path: str
    line: float
    covered: list[int] = []
    missing: list[int] = []
    missing_branches: list[tuple[int, int]] = []


class CoverageReport(BaseModel):
    """프로젝트 커버리지. 비율은 0~1이다."""

    total_line: float
    total_branch: float
    files: dict[str, FileCoverage] = {}
    functions: dict[str, FunctionCoverage] = {}  # qualified_name → 커버리지
    complete: bool = True  # 전체 실행으로 잰 값인지. 부분 실행을 합친 값은 실제보다 높을 수 있다
    unmeasured: list[str] = []  # coverage가 결과를 내지 못한 소스 파일. 비율에서 빠진다

    def function_rates(self) -> dict[str, float]:
        """`analyze_project(coverage=...)`에 넘길 함수별 라인 커버리지 (R2.2)."""
        return {name: function.line for name, function in self.functions.items()}

    def tests_for(self, path: str, line: int) -> list[str] | None:
        """그 라인을 실행한 테스트. 한정할 수 없으면 None이고, 전체 테스트를 돌려야 한다."""
        file = self.files.get(path)
        if file is None or line in file.shared:
            return None
        return list(file.tests.get(line, []))

    def event_data(self) -> dict[str, Any]:
        """`coverage_update` 이벤트 데이터 (design §13)."""
        return {
            "total_line": self.total_line,
            "total_branch": self.total_branch,
            "complete": self.complete,
            "functions": self.function_rates(),
            "files": {
                path: {"covered": file.covered, "missing": file.missing}
                for path, file in self.files.items()
            },
        }


# ---------------------------------------------------------------------------
# 파싱
# ---------------------------------------------------------------------------


def parse_coverage(
    data: Mapping[str, Any], analysis: ProjectAnalysis, workspace: Path
) -> CoverageReport:
    """`coverage json` 결과를 분석기가 아는 파일과 함수 단위로 바꾼다.

    소스 파일이 있는데 하나도 측정되지 않았으면 `ValueError`. 100%로 잘못 보이지 않게 한다.
    """
    measured = {path.replace("\\", "/"): raw for path, raw in data.get("files", {}).items()}
    files: dict[str, FileCoverage] = {}
    functions: dict[str, FunctionCoverage] = {}
    for module in analysis.modules:
        raw = measured.get(module.path)
        if raw is None:
            continue
        bodies = _body_starts(workspace / module.path)
        file = _file_coverage(raw, module, bodies)
        files[module.path] = file
        functions |= _function_coverage(module, file, bodies)
    if analysis.modules and not files:
        raise ValueError("측정된 소스 파일이 없다")
    covered = sum(len(file.covered) for file in files.values())
    statements = covered + sum(len(file.missing) for file in files.values())
    branches = sum(file.branches for file in files.values())
    return CoverageReport(
        total_line=_ratio(covered, statements),
        total_branch=_ratio(sum(file.covered_branches for file in files.values()), branches),
        files=files,
        functions=functions,
        unmeasured=[m.path for m in analysis.modules if m.path not in files],
    )


def _file_coverage(
    raw: Mapping[str, Any], module: ModuleInfo, bodies: Mapping[int, int]
) -> FileCoverage:
    summary = raw.get("summary", {})
    contexts = {int(line): set(names) for line, names in raw.get("contexts", {}).items()}
    tests = {line: sorted(names - {""}) for line, names in contexts.items() if names - {""}}
    covered, missing = set(raw["executed_lines"]), set(raw["missing_lines"])
    inside: set[int] = set()
    unknown: set[int] = set()
    for function in module.functions:
        start = bodies.get(function.lineno, function.lineno)
        inside |= set(range(start, function.end_lineno + 1))
        if start == function.lineno and start in covered and start not in tests:
            # 한 줄 함수: import할 때 `def`만 실행된 것으로 본다. 테스트 파일을 읽는 중에
            # 본문까지 실행됐는지는 구분할 수 없으므로 테스트도 한정하지 않는다
            covered.remove(start)
            missing.add(start)
            unknown.add(start)
    return FileCoverage(
        covered=sorted(covered),
        missing=sorted(missing),
        branches=summary.get("num_branches", 0),
        covered_branches=summary.get("covered_branches", 0),
        missing_branches=raw.get("missing_branches", []),
        tests=tests,
        shared=sorted(
            unknown
            | {line for line in covered if line not in inside or "" in contexts.get(line, set())}
        ),
    )


def _function_coverage(
    module: ModuleInfo, file: FileCoverage, bodies: Mapping[int, int]
) -> dict[str, FunctionCoverage]:
    spans: dict[str, set[int]] = {}
    for function in module.functions:  # getter·setter처럼 이름이 같으면 합친다
        start = bodies.get(function.lineno, function.lineno)
        spans.setdefault(function.qualified_name, set()).update(
            range(start, function.end_lineno + 1)
        )
    result: dict[str, FunctionCoverage] = {}
    for name, span in spans.items():
        covered = [line for line in file.covered if line in span]
        missing = [line for line in file.missing if line in span]
        result[name] = FunctionCoverage(
            path=module.path,
            line=_ratio(len(covered), len(covered) + len(missing)),
            covered=covered,
            missing=missing,
            missing_branches=[arc for arc in file.missing_branches if arc[0] in span],
        )
    return result


def _body_starts(path: Path) -> dict[int, int]:
    """`def` 라인 → 본문 첫 라인. 본문이 시그니처와 같은 줄에 붙어 있으면 `def` 라인이다.

    coverage가 그런 본문을 `def` 문장의 첫 라인으로 세기 때문이다.
    """
    try:
        data = path.read_bytes()
        tree = ast.parse(data)
    except (OSError, SyntaxError, ValueError):
        return {}
    lines = data.splitlines()
    starts: dict[int, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0]
            attached = lines[first.lineno - 1][: first.col_offset].strip()
            starts[node.lineno] = node.lineno if attached else first.lineno
    return starts


def _ratio(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 1.0


def line_ranges(lines: Iterable[int]) -> str:
    """`[3, 4, 5, 9]` → `"3-5, 9"`."""
    ranges: list[list[int]] = []
    for line in sorted(set(lines)):
        if ranges and line == ranges[-1][1] + 1:
            ranges[-1][1] = line
        else:
            ranges.append([line, line])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


# ---------------------------------------------------------------------------
# 측정
# ---------------------------------------------------------------------------


class CoverageCollector:
    """실행 명령을 감싸고, 실행이 끝나면 결과를 합쳐 `latest`를 갱신한다."""

    def __init__(
        self,
        sandbox: Sandbox,
        analysis: ProjectAnalysis,
        python: str | Path | None = None,
        subdir: str = "reports",
    ) -> None:
        self._dir = sandbox.run_dir / subdir
        self.sandbox = sandbox
        self.analysis = analysis
        self.python = str(python or sandbox.python)
        self.latest: CoverageReport | None = None

    @property
    def _data(self) -> Path:
        return self._dir / "coverage.db"

    @property
    def _new_data(self) -> Path:
        return self._dir / "coverage.new.db"

    def command(self) -> list[str]:
        """`python -m pytest` 자리에 들어갈 명령. 뒤에 pytest 인자를 붙인다."""
        self._dir.mkdir(parents=True, exist_ok=True)
        self._new_data.unlink(missing_ok=True)
        rcfile = self._dir / "coveragerc"
        rcfile.write_text(COVERAGE_RC, encoding="utf-8")
        launcher = self._dir / "run_pytest.py"
        launcher.write_text(LAUNCHER, encoding="utf-8")
        return [
            # `-P`: 대상 루트의 `coverage.py`가 실제 coverage를 가리지 않게 한다
            *(self.python, "-u", "-P", "-m", "coverage", "run"),
            *(f"--rcfile={rcfile}", f"--data-file={self._new_data}"),
            str(launcher),
        ]

    def collect(self, full: bool) -> str | None:
        """방금 끝난 실행의 결과를 반영한다. 실패하면 이유를 돌려주고 앞선 결과를 그대로 둔다.

        `full`이면 새로 쓰고, 아니면 앞선 결과에 합친다.
        """
        if not self._new_data.is_file():
            return "커버리지 데이터가 만들어지지 않았다"
        if not full and self._data.is_file():
            combined = self._coverage(
                "combine", "--append", f"--data-file={self._data}", str(self._new_data)
            )
            if not combined.ok:
                return f"커버리지를 합치지 못했다: {self._reason(combined)}"
        else:
            os.replace(self._new_data, self._data)
        output = self._dir / "coverage.json"
        output.unlink(missing_ok=True)
        exported = self._coverage("json", f"--data-file={self._data}", "-o", str(output))
        if not exported.ok:
            return f"커버리지를 읽지 못했다: {self._reason(exported)}"
        try:
            raw = json.loads(output.read_text(encoding="utf-8"))
            report = parse_coverage(raw, self.analysis, self.sandbox.workspace)
            self.latest = report.model_copy(update={"complete": full})
        except (OSError, ValueError, KeyError) as exc:
            return f"커버리지 결과를 해석하지 못했다: {type(exc).__name__}"
        return None

    def _coverage(self, command: str, *args: str) -> RunResult:
        return self.sandbox.run(
            [
                *(self.python, "-P", "-m", "coverage", command),
                f"--rcfile={self._dir / 'coveragerc'}",
                *args,
            ],
            REPORT_TIMEOUT_SEC,
        )

    def _reason(self, result: RunResult) -> str:
        text = result.error or (result.stderr or result.stdout).strip()
        return text.replace(f"{self.sandbox.run_dir}/", "")[-300:]


# ---------------------------------------------------------------------------
# 도구
# ---------------------------------------------------------------------------


class GetCoverageInput(ToolInput):
    """`get_coverage` 입력."""

    scope: str | None = Field(
        None, description="모듈 이름, 파일 경로, 함수의 qualified_name 중 하나. 비우면 전체 요약"
    )


def get_coverage(collector: CoverageCollector, args: GetCoverageInput) -> ToolResult:
    """마지막 측정값을 보여준다 (R8.2)."""
    report = collector.latest
    if report is None:
        return ToolResult.fail("아직 커버리지를 재지 않았다. 먼저 run_tests를 실행한다")
    if args.scope is None:
        return _overview(report)
    if args.scope in report.functions:
        function = report.functions[args.scope]
        return ToolResult(
            ok=True,
            summary=f"{args.scope} 라인 {function.line:.0%}",
            data={
                "path": function.path,
                "line": function.line,
                **_gaps(function.missing, function.missing_branches),
            },
        )
    module = next((m for m in collector.analysis.modules if args.scope in (m.module, m.path)), None)
    if module is None or module.path not in report.files:
        return ToolResult.fail(f"모듈이나 함수를 찾을 수 없다: {args.scope}")
    file = report.files[module.path]
    line = _ratio(len(file.covered), len(file.covered) + len(file.missing))
    return ToolResult(
        ok=True,
        summary=f"{module.path} 라인 {line:.0%}",
        data={
            "path": module.path,
            "line": line,
            "branch": _ratio(file.covered_branches, file.branches),
            **_gaps(file.missing, file.missing_branches),
            "functions": {
                f.qualified_name: report.functions[f.qualified_name].line for f in module.functions
            },
        },
    )


def _overview(report: CoverageReport) -> ToolResult:
    incomplete = sorted(
        ((name, f) for name, f in report.functions.items() if f.missing or f.missing_branches),
        key=lambda pair: (-len(pair[1].missing), pair[0]),
    )
    data: dict[str, Any] = {
        "total_line": report.total_line,
        "total_branch": report.total_branch,
        "files": {
            path: _ratio(len(f.covered), len(f.covered) + len(f.missing))
            for path, f in report.files.items()
        },
        "incomplete_functions": {
            name: {"line": f.line, **_gaps(f.missing, f.missing_branches)}
            for name, f in incomplete[:MAX_LISTED_FUNCTIONS]
        },
    }
    if report.unmeasured:
        data["unmeasured"] = report.unmeasured
    if len(incomplete) > MAX_LISTED_FUNCTIONS:
        data["omitted_functions"] = len(incomplete) - MAX_LISTED_FUNCTIONS
    return ToolResult(ok=True, summary=coverage_summary(report), data=data)


def coverage_summary(report: CoverageReport) -> str:
    """한 줄 요약."""
    return f"라인 {report.total_line:.0%}, 브랜치 {report.total_branch:.0%}"


def _gaps(missing: list[int], branches: list[tuple[int, int]]) -> dict[str, Any]:
    return {
        "missing_lines": line_ranges(missing),
        "missing_branches": [
            f"{start}행 → {'함수·모듈 끝' if end < 0 else f'{end}행'}" for start, end in branches
        ],
    }


def emit_coverage(bus: EventBus, report: CoverageReport) -> None:
    """`coverage_update`를 발행한다."""
    bus.emit("coverage_update", report.event_data())


def register_coverage_tools(
    registry: ToolRegistry,
    collector: CoverageCollector,
    roles: Iterable[AgentName] = ("test", "single"),
) -> None:
    """`get_coverage`를 등록한다. 구현 구조가 드러나므로 spec 역할은 거부한다."""
    role_set = set(roles)
    if "spec" in role_set:
        raise ValueError("SpecAgent에는 커버리지 도구를 줄 수 없다")
    registry.register(
        Tool(
            "get_coverage",
            "마지막 테스트 실행의 라인·브랜치 커버리지와 실행되지 않은 라인·분기를 보여준다.",
            GetCoverageInput,
            lambda args: get_coverage(collector, args),
        ),
        role_set,
    )
