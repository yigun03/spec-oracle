"""`analyze_project`, `get_function_context` 도구 (tasks 3.6, R2.2, R4.1). design §11.

우선순위는 참고 정보로만 준다. 어떤 함수를 다룰지는 에이전트가 고른다 (design §3).
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import Field

from agent.events import AgentName
from agent.tools.analyzer import FunctionInfo, ModuleInfo, ProjectAnalysis, priority_score
from agent.tools.coverage import CoverageCollector, line_ranges
from agent.tools.fs import ReadFileInput, read_file
from agent.tools.registry import Tool, ToolInput, ToolRegistry, ToolResult

MAX_LISTED_FUNCTIONS = 60


class AnalyzeProjectInput(ToolInput):
    """`analyze_project` 입력."""

    module: str | None = Field(None, description="이 모듈만 본다. 비우면 프로젝트 전체")


class FunctionContextInput(ToolInput):
    """`get_function_context` 입력."""

    qualified_name: str = Field(description="예: shop.cart.Cart.total")


def describe_project(
    analysis: ProjectAnalysis, rates: dict[str, float], module: str | None
) -> ToolResult:
    """함수 목록을 우선순위 점수가 높은 순으로 보여준다."""
    modules = [m for m in analysis.modules if module in (None, m.module, m.path)]
    if not modules:
        known = ", ".join(m.module for m in analysis.modules)
        return ToolResult.fail(f"없는 모듈이다: {module}. 모듈: {known}")
    functions = [
        {
            "name": function.qualified_name,
            "branches": function.branches,
            "coverage": rates.get(function.qualified_name),
            "priority": priority_score(function.branches, rates.get(function.qualified_name)),
        }
        for item in modules
        for function in item.functions
    ]
    functions.sort(key=lambda item: (-item["priority"], item["name"]))
    data: dict[str, Any] = {
        "modules": {m.module: {"path": m.path, "functions": len(m.functions)} for m in modules},
        "functions": functions[:MAX_LISTED_FUNCTIONS],
    }
    if len(functions) > MAX_LISTED_FUNCTIONS:
        data["omitted_functions"] = len(functions) - MAX_LISTED_FUNCTIONS
    if analysis.errors:
        data["unreadable_files"] = analysis.errors
    summary = f"모듈 {len(modules)}개, 함수 {len(functions)}개 (우선순위는 참고용)"
    return ToolResult(ok=True, summary=summary, data=data)


def function_context(
    workspace: Path, analysis: ProjectAnalysis, collector: CoverageCollector | None, name: str
) -> ToolResult:
    """함수의 소스, 호출 관계, 실행되지 않은 라인."""
    found = [(m, f) for m in analysis.modules for f in m.functions if f.qualified_name == name]
    if not found:
        return ToolResult.fail(f"프로젝트에 없는 함수다: {name}")
    calls = _called_names(workspace, analysis)
    data: dict[str, Any] = {
        "path": found[0][0].path,
        "signature": found[0][1].signature,
        "decorators": sorted({name for _, function in found for name in function.decorators}),
        # 프로퍼티의 getter·setter처럼 이름이 같은 정의는 모두 보여준다
        "source": "\n...\n".join(
            _source(workspace, module, function) for module, function in found
        ),
        "calls": sorted(
            f.qualified_name
            for f in analysis.functions()
            if f.qualified_name != name and _simple_name(f) in calls.get(name, set())
        ),
        "called_by": sorted(
            caller
            for caller, names in calls.items()
            if caller != name and _simple_name(found[0][1]) in names
        ),
    }
    report = collector.latest if collector is not None else None
    if report is not None and name in report.functions:
        coverage = report.functions[name]
        data["coverage"] = coverage.line
        data["missing_lines"] = line_ranges(coverage.missing)
    return ToolResult(ok=True, summary=f"{name} ({data['path']})", data=data)


def _source(workspace: Path, module: ModuleInfo, function: FunctionInfo) -> str:
    args = ReadFileInput(path=module.path, start_line=function.lineno, end_line=function.end_lineno)
    result = read_file(workspace, args)
    if not result.ok:
        return result.summary
    more = "" if "next_start_line" not in result.data else f"\n({result.summary})"
    return result.data["content"] + more


def _simple_name(function: FunctionInfo) -> str:
    """호출할 때 쓰는 이름. 생성자는 클래스 이름으로 부른다."""
    parts = function.qualname.split(".")
    return parts[-2] if parts[-1] == "__init__" and len(parts) > 1 else parts[-1]


def _called_names(workspace: Path, analysis: ProjectAnalysis) -> dict[str, set[str]]:
    """함수별로 본문에서 부르는 이름. 이름만 보므로 같은 이름의 다른 메서드가 섞일 수 있다."""
    calls: dict[str, set[str]] = {}
    for module in analysis.modules:
        try:
            tree = ast.parse((workspace / module.path).read_bytes())
        except (OSError, SyntaxError, ValueError):
            continue
        by_line = {f.lineno: f.qualified_name for f in module.functions}
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            owner = by_line.get(node.lineno)
            if owner is None:
                continue
            names = calls.setdefault(owner, set())
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    if isinstance(child.func, ast.Name):
                        names.add(child.func.id)
                    elif isinstance(child.func, ast.Attribute):
                        names.add(child.func.attr)
    return calls


def register_source_tools(
    registry: ToolRegistry,
    workspace: Path,
    analysis: ProjectAnalysis,
    collector: CoverageCollector | None = None,
    roles: Iterable[AgentName] = ("test", "single"),
) -> None:
    """두 도구를 등록한다. 구현이 보이므로 spec 역할은 거부한다."""
    role_set = set(roles)
    if "spec" in role_set:
        raise ValueError("SpecAgent에는 구현을 보여주는 도구를 줄 수 없다")

    def rates() -> dict[str, float]:
        report = collector.latest if collector is not None else None
        return report.function_rates() if report is not None else {}

    registry.register(
        Tool(
            "analyze_project",
            "모듈과 함수 목록, 분기 수, 커버리지, 우선순위 점수(참고용)를 보여준다.",
            AnalyzeProjectInput,
            lambda args: describe_project(analysis, rates(), args.module),
        ),
        role_set,
    )
    registry.register(
        Tool(
            "get_function_context",
            "함수 하나의 소스, 호출 관계, 실행되지 않은 라인을 보여준다.",
            FunctionContextInput,
            lambda args: function_context(workspace, analysis, collector, args.qualified_name),
        ),
        role_set,
    )
