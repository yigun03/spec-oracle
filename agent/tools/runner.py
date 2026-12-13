"""pytest 실행과 결과 파싱, Hypothesis 반례 추출 (tasks 2.3, 2.4, R5.3, R7.1). design §9, §11.

생성 테스트를 샌드박스에서 실행하고 JUnit XML을 읽어 테스트별 결과로 바꾼다.
대상 프로젝트나 상위 폴더의 설정에 결과가 흔들리지 않도록 pytest 설정을 고정한다.
"""

from __future__ import annotations

import ast
import asyncio
import configparser
import re
import shlex
import shutil
import tomllib
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from agent.events import AgentName, EventBus
from agent.sandbox import RunResult, Sandbox
from agent.state import TestOutcome
from agent.tools.analyzer import ProjectAnalysis
from agent.tools.coverage import (
    CoverageCollector,
    CoverageReport,
    coverage_summary,
    emit_coverage,
)
from agent.tools.fs import GENERATED_DIR, PathError, TestKind, list_test_names, safe_path
from agent.tools.registry import Tool, ToolInput, ToolRegistry, ToolResult

REPORTS_DIR = "reports"
TRACEBACK_LINES = 15  # design §7
MAX_MESSAGE_CHARS = 500
MAX_COUNTEREXAMPLE_CHARS = 2000
MAX_REPORTED_FAILURES = 10
SLOW_RUN_SEC = 10  # 매번 달라지는 시간을 늘 적으면 같은 요청이 되지 않아 LLM 캐시가 쓸모없다 (§7.1)
FINISHED_EXIT_CODES = (0, 1, 5)  # 5: 통과·실패한 테스트가 없다 (모두 건너뛴 경우 포함)
# 대상의 설정에서 옮겨 오는 항목. 나머지는 결과를 왜곡하거나 실행을 막을 수 있어 버린다.
KEPT_OPTIONS = ("pythonpath", "asyncio_mode")

# 같은 테스트의 여러 경우(파라미터, teardown)를 합칠 때 앞에 있는 결과가 이긴다.
SEVERITY: tuple[TestOutcome, ...] = (
    "failed",
    "error",
    "xpassed",
    "xfailed",
    "passed",
    "skipped",
)
STRICT_XPASS = "[XPASS(strict)]"
XPASS_PREFIX = "XPASS "
FIXTURE_ERROR_RE = re.compile(r'failed on (?:setup|teardown) with "(.*)"', re.DOTALL)
STARTED_LINE_RE = re.compile(r"^(\S+\.py::.+?)\s*$")
# 제목은 Hypothesis 버전마다 다르다. 앞부분은 pytest(`E   `)나 예외 묶음(`    | `)이 붙인 것이다.
COUNTEREXAMPLE_RE = re.compile(
    r"^(?P<prefix>[E|\s]*)"
    r"(?:Falsifying|Failing) (?P<explicit>explicit )?(?:test case|example): "
    r"(?P<call>(?P<name>[\w.]+)\(.*)$"
)
ARGUMENT_RE = re.compile(r"    [A-Za-z_]\w*=")
ERROR_TYPE_RE = re.compile(r"([A-Za-z_][\w.]*)(?::|\n|$)")


class Counterexample(BaseModel):
    """Hypothesis가 찾은 최소 반례 (R5.3)."""

    test: str  # 테스트 함수 이름
    text: str  # "test_x(\n    price=0,\n)"
    args: dict[str, str] = {}  # 인자 이름 → 값의 소스 텍스트. 파이썬 식이 아닌 값은 빠진다
    explicit: bool = False  # `@example`로 직접 준 입력인지


class TestFailure(BaseModel):
    """실패하거나 오류가 난 경우 하나."""

    __test__ = False

    test: str  # 테스트 ID (파라미터 제외)
    case: str  # 파라미터까지 포함한 node id
    kind: str
    outcome: TestOutcome
    error_type: str
    message: str
    traceback: str  # 마지막 몇 줄
    counterexamples: list[Counterexample] = []


class TestReport(BaseModel):
    """pytest 실행 한 번의 결과. 실행 자체가 실패하면 `error`에 이유가 있다."""

    __test__ = False

    outcomes: dict[str, TestOutcome] = {}
    failures: list[TestFailure] = []
    unregistered: list[str] = []  # 실행됐지만 파일에서 찾을 수 없는 테스트
    not_run: list[str] = []  # 실행 대상인데 결과가 없는 테스트
    duration_sec: float = 0.0
    timed_out: bool = False
    error: str | None = None
    coverage_error: str | None = None  # 커버리지를 갱신하지 못한 이유

    @property
    def ok(self) -> bool:
        """pytest가 끝까지 실행됐는지. 테스트 실패는 정상 실행이다."""
        return self.error is None

    def count(self, *outcomes: TestOutcome) -> int:
        """해당 결과인 테스트 수."""
        return sum(1 for value in self.outcomes.values() if value in outcomes)

    def event_data(self) -> dict[str, Any]:
        """`test_run` 이벤트 데이터 (design §13)."""
        return {
            "passed": self.count("passed"),
            "failed": self.count("failed", "error"),
            "xfailed": self.count("xfailed"),
            "failures": [_failure_event(failure) for failure in self.failures],
            "outcomes": dict(self.outcomes),
        }


def _failure_event(failure: TestFailure) -> dict[str, Any]:
    data = {"test": failure.test, "kind": failure.kind, "message": failure.message}
    if failure.counterexamples:
        data["counterexample"] = failure.counterexamples[0].text
    return data


# ---------------------------------------------------------------------------
# 결과 파싱
# ---------------------------------------------------------------------------


def parse_junit(xml_text: str, workspace: Path, stdout: str = "") -> TestReport:
    """JUnit XML을 테스트별 결과로 바꾼다. 깨진 XML이면 `ET.ParseError`를 던진다.

    비엄격 xpass는 JUnit에 통과로만 남으므로 `-rX` 출력(`stdout`)에서 찾는다.
    """
    root = ET.fromstring(xml_text)
    xpass_lines = [
        line.removeprefix(XPASS_PREFIX)
        for line in stdout.splitlines()
        if line.startswith(XPASS_PREFIX)
    ]
    found: dict[str, list[TestOutcome]] = {}
    failures: list[TestFailure] = []
    unregistered: set[str] = set()
    names_by_file: dict[str, list[str]] = {}

    for element in root.iter("testcase"):
        file = element.get("file", "").replace("\\", "/")
        name = element.get("name", "")
        if file not in names_by_file:
            names_by_file[file] = _names_in(workspace, file)
        failure = _failure_element(element)
        if not element.get("classname"):  # 파일을 수집하지 못했거나 통째로 건너뛰었다
            outcome = _outcome(element, failure, xpassed=False)
            tests = [f"{file}::{known}" for known in names_by_file[file]]
            for test in tests:
                found.setdefault(test, []).append(outcome)
            test = case = file
        else:
            scope = _class_scope(element.get("classname", ""), file)
            case = "::".join([file, *scope, name])
            test = "::".join([file, *scope, name.split("[", 1)[0]])
            # 파라미터에 " - "가 들어갈 수 있으므로 줄을 자르지 않고 앞부분을 비교한다
            xpassed = any(line == case or line.startswith(f"{case} - ") for line in xpass_lines)
            outcome = _outcome(element, failure, xpassed)
            found.setdefault(test, []).append(outcome)
            if test.removeprefix(f"{file}::") not in names_by_file[file]:
                unregistered.add(test)
        if failure is not None and outcome in ("failed", "error"):
            failures.append(_failure(failure, test, case, outcome, workspace))

    return TestReport(
        outcomes={test: min(seen, key=SEVERITY.index) for test, seen in found.items()},
        failures=failures,
        unregistered=sorted(unregistered),
    )


def _failure_element(element: ET.Element) -> ET.Element | None:
    failure = element.find("failure")
    return failure if failure is not None else element.find("error")


def _outcome(element: ET.Element, failure: ET.Element | None, xpassed: bool) -> TestOutcome:
    if failure is not None:
        if failure.tag == "error":
            return "error"
        return "xpassed" if failure.get("message", "").startswith(STRICT_XPASS) else "failed"
    skipped = element.find("skipped")
    if skipped is not None:
        return "xfailed" if skipped.get("type") == "pytest.xfail" else "skipped"
    return "xpassed" if xpassed else "passed"


def _class_scope(classname: str, file: str) -> list[str]:
    """`tests.generated.example.test_a.TestCart` → `["TestCart"]`."""
    module = file.removesuffix(".py").replace("/", ".")
    return [part for part in classname.removeprefix(module).split(".") if part]


def _names_in(workspace: Path, file: str) -> list[str]:
    try:
        return list_test_names(safe_path(workspace, file).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, PathError):
        return []


def _failure(
    element: ET.Element, test: str, case: str, outcome: TestOutcome, workspace: Path
) -> TestFailure:
    text = _strip_workspace(element.text or "", workspace)
    message = _strip_workspace(element.get("message", ""), workspace)
    if test == case and "::" not in test:  # 수집 실패는 message가 늘 같아서 본문의 오류를 쓴다
        errors = [line[1:].strip() for line in text.splitlines() if line.startswith("E  ")]
        message = errors[-1] if errors else message
    return TestFailure(
        test=test,
        case=case,
        kind=_kind_of(test),
        outcome=outcome,
        error_type=_error_type(message),
        message=_clip(message),
        traceback="\n".join(_clip(line) for line in text.splitlines()[-TRACEBACK_LINES:]),
        counterexamples=parse_counterexamples(text),
    )


def parse_counterexamples(text: str) -> list[Counterexample]:
    """실패 출력에서 Hypothesis 반례 블록을 모두 찾는다 (R5.3)."""
    lines = text.splitlines()
    found: list[Counterexample] = []
    index = 0
    while index < len(lines):
        match = COUNTEREXAMPLE_RE.match(lines[index])
        index += 1
        if match is None:
            continue
        # 같은 블록의 줄에는 같은 길이의 앞부분이 붙는다
        width = len(match["prefix"])
        block = [match["call"]]
        if not match["call"].rstrip().endswith(")"):
            closing = next(
                (i for i in range(index, len(lines)) if lines[i][width:].rstrip() == ")"), None
            )
            if closing is None:  # 잘린 출력
                continue
            block += [line[width:] for line in lines[index : closing + 1]]
            index = closing + 1
        args = _call_arguments(block)
        while index < len(lines) and lines[index][width:].startswith("Draw "):
            block.append(lines[index][width:])
            index += 1
        found.append(
            Counterexample(
                test=match["name"],
                text=_clip("\n".join(block), MAX_COUNTEREXAMPLE_CHARS),
                args=args,
                explicit=match["explicit"] is not None,
            )
        )
    return found


def _call_arguments(block: list[str]) -> dict[str, str]:
    """반례 블록의 인자. `self=<... object at 0x1>`처럼 식이 아닌 값은 그 인자만 뺀다."""
    if len(block) == 1:
        return _parse_call(block[0])
    chunks: list[list[str]] = []
    for line in block[1:-1]:
        if ARGUMENT_RE.match(line) or not chunks:
            chunks.append([])
        chunks[-1].append(line)
    args: dict[str, str] = {}
    for chunk in chunks:
        args |= _parse_call("\n".join(["f(", *chunk, ")"]))
    return args


def _parse_call(call: str) -> dict[str, str]:
    try:
        node = ast.parse(call, mode="eval").body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return {}
    if not isinstance(node, ast.Call):
        return {}
    return {
        keyword.arg: _clip(ast.get_source_segment(call, keyword.value) or "")
        for keyword in node.keywords
        if keyword.arg is not None
    }


def _strip_workspace(text: str, workspace: Path) -> str:
    """런 디렉토리의 절대 경로를 지운다."""
    for root in {workspace.resolve(), workspace}:
        for parent in (root, root.parent):
            text = text.replace(f"{parent}/", "").replace(f"{parent}\\", "")
            text = text.replace(str(parent), ".")
    return text


def _error_type(message: str) -> str:
    """메시지 앞의 예외 이름. pytest는 `assert` 실패에서 이름을 생략하기도 한다."""
    if wrapped := FIXTURE_ERROR_RE.match(message):
        message = wrapped.group(1)
    if message.startswith("assert"):
        return "AssertionError"
    match = ERROR_TYPE_RE.match(message)
    return match.group(1) if match else "Error"


def _clip(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    return text if len(text) <= limit else f"{text[:limit]}…"


def _kind_of(test: str) -> str:
    """`tests/generated/<kind>/...`의 종류."""
    parts = test.removeprefix(f"{GENERATED_DIR}/").split("/")
    return parts[0] if len(parts) > 1 else ""


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------


class PytestRunner:
    """샌드박스에서 생성 테스트를 실행한다."""

    import_mode = "importlib"
    subdir = REPORTS_DIR

    def __init__(
        self,
        sandbox: Sandbox,
        timeout: float = 120,
        python: str | Path | None = None,
        hypothesis_seed: int | None = None,
        coverage: CoverageCollector | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.timeout = timeout
        self.python = str(python or sandbox.python)
        self.hypothesis_seed = hypothesis_seed
        self.coverage = coverage

    @property
    def reports_dir(self) -> Path:
        """결과 파일을 두는 곳. 워크스페이스 밖이라 에이전트가 쓸 수 없다."""
        return self.sandbox.run_dir / self.subdir

    def run(self, targets: Sequence[str], timeout: float | None = None) -> TestReport:
        """`targets`(워크스페이스 기준 경로나 node id)를 실행하고 결과를 돌려준다.

        `coverage`가 있으면 커버리지도 잰다. 전체 실행이면 새로 쓰고, 일부면 앞선 결과에 합친다.
        """
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        junit = self.reports_dir / "junit.xml"
        junit.unlink(missing_ok=True)
        if self.hypothesis_seed is not None:
            # 앞선 실행이 남긴 실패 사례가 있으면 같은 시드라도 결과가 달라진다 (N3)
            shutil.rmtree(self.sandbox.workspace / ".hypothesis", ignore_errors=True)
        result = self.sandbox.run(self.command(targets, junit), timeout or self.timeout)
        report = self._report(result, junit)
        if report.ok:
            expected = expected_tests(self.sandbox.workspace, targets)
            report.not_run = sorted(expected - set(report.outcomes))
            if not report.outcomes and not report.failures:
                report.error = "실행된 테스트가 없다"
        if self.coverage is not None and report.ok:
            report.coverage_error = self.coverage.collect(full=list(targets) == [GENERATED_DIR])
        return report

    def command(self, targets: Sequence[str], junit: Path) -> list[str]:
        """pytest 실행 명령. 상위 폴더와 대상의 실행 옵션이 끼어들지 못하게 고정한다."""
        seed = self.hypothesis_seed
        seed_option = [] if seed is None else [f"--hypothesis-seed={seed}"]
        # `-u`: 타임아웃으로 죽어도 어느 테스트를 돌리던 중인지 출력에 남긴다
        pytest = [self.python, "-u", "-m", "pytest"]
        return [
            *(self.coverage.command() if self.coverage is not None else pytest),
            f"--rootdir={self.sandbox.workspace}",
            f"--confcutdir={self.sandbox.workspace}",
            "-c",
            str(self._config_file()),
            f"--import-mode={self.import_mode}",
            "--continue-on-collection-errors",
            "-p",
            "no:cacheprovider",
            "-v",
            "-rX",
            "--tb=short",
            "--color=no",
            f"--junitxml={junit}",
            f"--basetemp={self.reports_dir / 'tmp'}",
            *seed_option,
            *targets,
        ]

    def _config_file(self) -> Path:
        path = self.reports_dir / "pytest.ini"
        path.write_text(build_pytest_ini(self.sandbox.workspace), encoding="utf-8")
        return path

    def _report(self, result: RunResult, junit: Path) -> TestReport:
        if result.timed_out:
            started = _last_started(result.stdout)
            hint = f" 마지막으로 시작한 테스트: {started}" if started else ""
            return TestReport(
                error=f"{result.error}.{hint}", timed_out=True, duration_sec=result.duration_sec
            )
        if result.error is not None:
            return TestReport(error=result.error, duration_sec=result.duration_sec)
        if result.returncode not in FINISHED_EXIT_CODES:
            return TestReport(error=self._crash(result), duration_sec=result.duration_sec)
        try:
            report = parse_junit(
                junit.read_text(encoding="utf-8"), self.sandbox.workspace, result.stdout
            )
        except (OSError, ET.ParseError) as exc:
            return TestReport(
                error=f"결과 파일을 읽지 못했다: {type(exc).__name__}\n{self._crash(result)}",
                duration_sec=result.duration_sec,
            )
        report.duration_sec = result.duration_sec
        return report

    def _crash(self, result: RunResult) -> str:
        output = "\n".join(part for part in (result.stdout, result.stderr) if part.strip())
        tail = "\n".join(output.splitlines()[-TRACEBACK_LINES:])
        text = f"pytest가 비정상 종료했다 (코드 {result.returncode})\n{tail}"
        return _strip_workspace(text, self.sandbox.workspace)


class BaselineReport(BaseModel):
    """대상의 기존 테스트를 실행한 결과 (R1.4)."""

    tests: int = 0
    failed: int = 0
    coverage: CoverageReport | None = None
    error: str | None = None  # 커버리지를 재지 못한 이유

    def event_data(self) -> dict[str, Any]:
        """`baseline`을 단 `coverage_update` 데이터. 기존 테스트가 없으면 0이다."""
        measured = self.coverage or CoverageReport(total_line=0.0, total_branch=0.0)
        data = measured.event_data()
        return {**data, "baseline": True, "tests": self.tests, "failed": self.failed}


def find_existing_tests(workspace: Path) -> list[str]:
    """대상 프로젝트에 원래 있던 테스트 파일 (워크스페이스 기준 경로)."""
    found = []
    for path in sorted({*workspace.rglob("test_*.py"), *workspace.rglob("*_test.py")}):
        rel = path.relative_to(workspace)
        hidden = any(part.startswith(".") or part == "node_modules" for part in rel.parts)
        if not hidden and not rel.is_relative_to(GENERATED_DIR):
            found.append(rel.as_posix())
    return found


class BaselineRunner(PytestRunner):
    """기존 테스트로 시작 커버리지를 잰다. 생성 테스트의 결과와 섞이지 않게 폴더를 나눈다."""

    import_mode = "prepend"  # 기존 테스트는 pytest 기본 방식으로 서로를 import할 수 있다
    subdir = f"{REPORTS_DIR}/baseline"

    def measure(self, analysis: ProjectAnalysis) -> BaselineReport:
        """실행하고 잰다. 실패하는 테스트가 있어도 커버리지는 남는다."""
        files = find_existing_tests(self.sandbox.workspace)
        if not files:
            return BaselineReport()
        self.coverage = CoverageCollector(self.sandbox, analysis, self.python, self.subdir)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        junit = self.reports_dir / "junit.xml"
        result = self.sandbox.run(self.command(files, junit), self.timeout)
        report = self._report(result, junit)
        if not report.ok:
            return BaselineReport(error=report.error)
        error = self.coverage.collect(full=True)
        return BaselineReport(
            tests=len(report.outcomes),
            failed=report.count("failed", "error"),
            coverage=self.coverage.latest,
            error=error,
        )


def build_pytest_ini(workspace: Path) -> str:
    """실행에 쓸 pytest 설정. 대상의 설정에서는 `KEPT_OPTIONS`만 가져온다."""
    target = read_pytest_options(workspace)
    lines = [
        "[pytest]",
        "python_files = test_*.py",
        "python_classes = Test",
        "python_functions = test",
        "norecursedirs = __pycache__",
        "junit_family = xunit1",
    ]
    for name in KEPT_OPTIONS:
        value = target.get(name)
        if not value:
            continue
        if name == "pythonpath":  # 설정 파일의 위치가 달라지므로 절대 경로로 바꾼다
            parts = shlex.split(value) if isinstance(value, str) else [str(v) for v in value]
            value = " ".join(shlex.quote(str((workspace / part).resolve())) for part in parts)
        lines.append(f"{name} = {value}")
    return "\n".join(lines) + "\n"


def read_pytest_options(workspace: Path) -> dict[str, Any]:
    """대상 프로젝트 **루트**의 pytest 설정. 상위 폴더는 보지 않는다. 없으면 빈 사전."""
    for name in ("pytest.toml", ".pytest.toml"):
        if (workspace / name).is_file():
            return _read_toml(workspace / name).get("pytest", {})
    for name in ("pytest.ini", ".pytest.ini"):
        if (workspace / name).is_file():
            return _read_ini(workspace / name, "pytest") or {}
    tool = _read_toml(workspace / "pyproject.toml").get("tool", {}).get("pytest")
    if tool is not None:
        return tool.get("ini_options", tool)
    for name, section in (("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        options = _read_ini(workspace / name, section)
        if options is not None:
            return options
    return {}


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}


def _read_ini(path: Path, section: str) -> dict[str, Any] | None:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except (configparser.Error, UnicodeDecodeError):
        return None
    return dict(parser[section]) if parser.has_section(section) else None


def expected_tests(workspace: Path, targets: Sequence[str]) -> set[str]:
    """실행 대상에 들어 있는 테스트 ID."""
    root = workspace.resolve()
    found: set[str] = set()
    for target in targets:
        file, _, name = target.partition("::")
        base = name.split("[", 1)[0]
        path = root / file
        files = sorted(path.rglob("test_*.py")) if path.is_dir() else [path]
        for item in files:
            rel = item.relative_to(root).as_posix()
            found |= {
                f"{rel}::{test}"
                for test in _names_in(workspace, rel)
                if not base or test == base or test.startswith(f"{base}::")
            }
    return found


def _last_started(stdout: str) -> str | None:
    """`-v` 출력의 마지막 줄이 결과 없이 끝났으면 그 테스트가 실행 중이던 것이다."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    match = STARTED_LINE_RE.match(lines[-1]) if lines else None
    return match.group(1) if match else None


def resolve_targets(workspace: Path, paths: Sequence[str] | None, kind: str | None) -> list[str]:
    """실행 대상을 검사해 워크스페이스 기준 경로로 바꾼다. 잘못되면 `PathError`."""
    if paths and kind:
        raise PathError("paths와 kind는 하나만 쓴다")
    if not paths:
        paths = [f"{GENERATED_DIR}/{kind}" if kind else GENERATED_DIR]
        if not any((workspace / paths[0]).rglob("test_*.py")):
            raise PathError(f"{paths[0]}에 테스트가 없다. 먼저 write_test_file로 작성한다")
    root = workspace.resolve()
    targets = []
    for item in paths:
        file, separator, name = item.partition("::")
        resolved = safe_path(workspace, file)
        if not resolved.is_relative_to(root / GENERATED_DIR):
            raise PathError(f"{GENERATED_DIR}/ 안의 테스트만 실행할 수 있다: {item}")
        if not resolved.exists():
            raise PathError(f"파일이 없다: {file}")
        rel = resolved.relative_to(root).as_posix()
        if separator:
            base = name.split("[", 1)[0]
            known = _names_in(workspace, rel)
            if not any(test == base or test.startswith(f"{base}::") for test in known):
                raise PathError(f"{rel}에 없는 테스트다: {name}")
        targets.append(f"{rel}{separator}{name}")
    return targets


# ---------------------------------------------------------------------------
# 도구
# ---------------------------------------------------------------------------


class RunTestsInput(ToolInput):
    """`run_tests` 입력."""

    paths: list[str] | None = Field(
        None, description="실행할 파일, 폴더, 테스트 ID(`파일::이름`). 비우면 전부"
    )
    kind: TestKind | None = Field(None, description="이 종류의 테스트만 실행")


def report_result(report: TestReport) -> ToolResult:
    """실행 결과를 LLM에 보낼 요약으로 바꾼다."""
    if not report.ok:
        return ToolResult.fail(f"테스트를 실행하지 못했다: {report.error}")
    counts = Counter(report.outcomes.values())
    labels = {
        "passed": "통과",
        "failed": "실패",
        "error": "오류",
        "xfailed": "xfail",
        "xpassed": "xpass",
        "skipped": "건너뜀",
    }
    parts = [f"{label} {counts[key]}" for key, label in labels.items() if counts[key]]
    data: dict[str, Any] = {
        "counts": dict(counts),
        "failures": [
            f.model_dump(exclude={"kind"}, exclude_defaults=True) for f in report.failures
        ],
    }
    omitted = len(report.failures) - MAX_REPORTED_FAILURES
    if omitted > 0:
        data["failures"] = data["failures"][:MAX_REPORTED_FAILURES]
        data["omitted_failures"] = omitted
    if report.unregistered:
        data["unregistered"] = report.unregistered
        parts.append(f"등록되지 않은 테스트 {len(report.unregistered)}")
    if report.not_run:
        data["not_run"] = report.not_run
        parts.append(f"실행되지 않은 테스트 {len(report.not_run)}")
    if report.count("xpassed"):
        data["xpassed"] = sorted(t for t, o in report.outcomes.items() if o == "xpassed")
    summary = ", ".join(parts) or "수집하지 못한 파일이 있다"
    if report.duration_sec >= SLOW_RUN_SEC:
        summary += f" ({report.duration_sec:.0f}초)"
    return ToolResult(ok=True, summary=summary, data=data)


def publish_run(runner: PytestRunner, bus: EventBus, report: TestReport) -> str:
    """실행 결과를 이벤트로 남기고 커버리지 요약을 돌려준다. 실행에 실패했으면 남기지 않는다."""
    if not report.ok:
        return ""
    bus.emit("test_run", report.event_data())
    if runner.coverage is None:
        return ""
    if report.coverage_error is not None or runner.coverage.latest is None:
        return f"커버리지 측정 실패: {report.coverage_error}"
    emit_coverage(bus, runner.coverage.latest)
    return coverage_summary(runner.coverage.latest)


def register_runner_tools(
    registry: ToolRegistry,
    runner: PytestRunner,
    bus: EventBus,
    roles: Iterable[AgentName] = ("test", "single"),
) -> None:
    """`run_tests`를 등록한다. 실패 출력에 구현이 보이므로 spec 역할은 거부한다."""
    role_set = set(roles)
    if "spec" in role_set:
        raise ValueError("SpecAgent에는 테스트 실행 도구를 줄 수 없다")

    async def run_tests(args: RunTestsInput) -> ToolResult:
        try:
            targets = resolve_targets(runner.sandbox.workspace, args.paths, args.kind)
        except PathError as exc:
            return ToolResult.fail(str(exc))
        report = await asyncio.to_thread(runner.run, targets)
        note = publish_run(runner, bus, report)
        result = report_result(report)
        return result.model_copy(update={"summary": f"{result.summary}. {note}"} if note else {})

    registry.register(
        Tool(
            "run_tests",
            "생성한 테스트를 실행하고 통과·실패 수, 실패 내용, 속성 테스트의 최소 반례를 돌려준다.",
            RunTestsInput,
            run_tests,
        ),
        role_set,
    )
