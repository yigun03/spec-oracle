"""대상 프로젝트의 코드 분석, 공개 인터페이스 뷰, 구현 누수 점검.

- `analyze_project`: 모듈별 함수·클래스·시그니처·독스트링·분기 수와 우선순위 점수 (R2.1, R2.2)
- `build_code_map`: 시각화용 프로젝트 → 파일 → 함수 트리 (R2.3)
- `public_view`: 본문과 값을 지운 공개 인터페이스 소스 (R2.4)
- `assert_no_implementation`: SpecAgent 도구 출력에 함수 본문이 섞였는지 점검 (R3.1)

규칙의 근거는 design §2다.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from importlib.util import decode_source
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

EXCLUDED_DIRS = frozenset(
    {
        "tests",
        "test",
        "venv",
        "env",
        "__pycache__",
        "node_modules",
        "site-packages",
        "build",
        "dist",
    }
)
TEST_CONFIG_FILES = frozenset({"conftest.py"})
TYPE_CONSTRUCTORS = frozenset({"TypeVar", "NewType", "ParamSpec", "TypeVarTuple"})


# ---------------------------------------------------------------------------
# 분석 결과 모델
# ---------------------------------------------------------------------------


class FunctionInfo(BaseModel):
    """함수 또는 메서드 하나의 분석 결과."""

    module: str
    qualname: str  # 메서드는 "Cart.total"
    kind: Literal["function", "method"]
    is_async: bool
    is_public: bool
    signature: str  # "(price: int, rate: float=0.1) -> int"
    param_annotations: dict[str, str | None]
    return_annotation: str | None
    docstring: str | None
    decorators: list[str]
    lineno: int
    end_lineno: int
    loc: int
    branches: int
    priority: float

    @property
    def qualified_name(self) -> str:
        """모듈까지 포함한 이름. 예: "samplepkg.pricing.Cart.total"."""
        return f"{self.module}.{self.qualname}"


class ClassInfo(BaseModel):
    """클래스 하나의 분석 결과."""

    module: str
    qualname: str
    is_public: bool
    bases: list[str]
    decorators: list[str]
    docstring: str | None
    lineno: int
    end_lineno: int
    methods: list[str]


class ModuleInfo(BaseModel):
    """모듈(파일) 하나의 분석 결과."""

    module: str  # "samplepkg.pricing"
    path: str  # 프로젝트 루트 기준 POSIX 경로
    docstring: str | None
    loc: int
    functions: list[FunctionInfo]
    classes: list[ClassInfo]


class ProjectAnalysis(BaseModel):
    """프로젝트 전체 분석 결과."""

    root: str
    modules: list[ModuleInfo]
    errors: dict[str, str]  # 읽지 못한 파일 경로 → 이유

    def functions(self) -> list[FunctionInfo]:
        """모든 모듈의 함수와 메서드."""
        return [fn for module in self.modules for fn in module.functions]


class CodeMapNode(BaseModel):
    """코드 지도(트리맵)의 노드.

    파일·프로젝트의 `loc`는 전체 줄 수다. 트리맵 크기는 잎(함수) 노드의 `loc`로만 계산한다.
    """

    name: str
    kind: Literal["project", "file", "function"]
    id: str
    loc: int = 0
    branches: int = 0
    children: list[CodeMapNode] = []


# ---------------------------------------------------------------------------
# 코드 분석 (R2.1, R2.2)
# ---------------------------------------------------------------------------


def analyze_project(
    root: str | Path, coverage: Mapping[str, float] | None = None
) -> ProjectAnalysis:
    """프로젝트의 소스 모듈을 분석한다.

    `coverage`는 함수의 qualified_name → 라인 커버리지(0~1)이며, 우선순위 점수에만 쓴다.
    """
    root_path = Path(root).resolve()
    coverage = coverage or {}
    modules: list[ModuleInfo] = []
    errors: dict[str, str] = {}

    for path in iter_source_files(root_path):
        rel = path.relative_to(root_path).as_posix()
        try:
            source = decode_source(path.read_bytes())
            modules.append(analyze_module(source, module_name(root_path, path), rel, coverage))
        except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
            errors[rel] = f"{type(exc).__name__}: {exc}"

    return ProjectAnalysis(root=root_path.name, modules=modules, errors=errors)


def iter_source_files(root: Path) -> Iterator[Path]:
    """분석 대상 .py 파일. 테스트·가상환경·숨김 디렉토리는 뺀다."""
    for path in sorted(root.rglob("*.py")):
        rel_dirs = path.relative_to(root).parts[:-1]
        if any(_is_excluded_dir(root, rel_dirs[: i + 1]) for i in range(len(rel_dirs))):
            continue
        if _is_test_file(path.name):
            continue
        yield path


def _is_excluded_dir(root: Path, rel_parts: tuple[str, ...]) -> bool:
    name = rel_parts[-1]
    if name.startswith(".") or name in EXCLUDED_DIRS:
        return True
    return (root.joinpath(*rel_parts) / "pyvenv.cfg").exists()


def _is_test_file(name: str) -> bool:
    return name in TEST_CONFIG_FILES or name.startswith("test_") or name.endswith("_test.py")


def module_name(root: Path, path: Path) -> str:
    """파일 경로를 점 표기 모듈 이름으로 바꾼다. `src/` 레이아웃이면 `src`를 뺀다."""
    parts = list(path.relative_to(root).with_suffix("").parts)
    if len(parts) > 1 and parts[0] == "src":
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or root.name


def analyze_module(
    source: str, module: str, path: str, coverage: Mapping[str, float] | None = None
) -> ModuleInfo:
    """소스 하나를 분석한다. 문법 오류면 SyntaxError를 그대로 던진다."""
    tree = ast.parse(source)
    functions: list[FunctionInfo] = []
    classes: list[ClassInfo] = []
    _collect(tree.body, module, "", True, functions, classes, coverage or {})
    return ModuleInfo(
        module=module,
        path=path,
        docstring=ast.get_docstring(tree),
        loc=len(source.splitlines()),
        functions=functions,
        classes=classes,
    )


def _collect(
    body: list[ast.stmt],
    module: str,
    prefix: str,
    parent_public: bool,
    functions: list[FunctionInfo],
    classes: list[ClassInfo],
    coverage: Mapping[str, float],
) -> None:
    """모듈·클래스 본문에서 함수와 클래스를 모은다. 함수 안의 함수는 모으지 않는다."""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(_function_info(node, module, prefix, parent_public, coverage))
        elif isinstance(node, ast.ClassDef):
            qualname = prefix + node.name
            public = parent_public and is_public_name(node.name)
            classes.append(
                ClassInfo(
                    module=module,
                    qualname=qualname,
                    is_public=public,
                    bases=[ast.unparse(b) for b in node.bases],
                    decorators=[ast.unparse(d) for d in node.decorator_list],
                    docstring=ast.get_docstring(node),
                    lineno=node.lineno,
                    end_lineno=node.end_lineno or node.lineno,
                    methods=[
                        n.name
                        for n in node.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    ],
                )
            )
            _collect(node.body, module, qualname + ".", public, functions, classes, coverage)


def _function_info(
    node: FunctionNode,
    module: str,
    prefix: str,
    parent_public: bool,
    coverage: Mapping[str, float],
) -> FunctionInfo:
    qualname = prefix + node.name
    branches = count_branches(node)
    end = node.end_lineno or node.lineno
    args = node.args
    all_args = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    all_args += [a for a in (args.vararg, args.kwarg) if a is not None]
    return FunctionInfo(
        module=module,
        qualname=qualname,
        kind="method" if prefix else "function",
        is_async=isinstance(node, ast.AsyncFunctionDef),
        is_public=parent_public and is_public_name(node.name),
        signature=signature_of(node),
        param_annotations={
            a.arg: ast.unparse(a.annotation) if a.annotation else None for a in all_args
        },
        return_annotation=ast.unparse(node.returns) if node.returns else None,
        docstring=ast.get_docstring(node),
        decorators=[ast.unparse(d) for d in node.decorator_list],
        lineno=node.lineno,
        end_lineno=end,
        loc=end - node.lineno + 1,
        branches=branches,
        priority=priority_score(branches, coverage.get(f"{module}.{qualname}")),
    )


def signature_of(node: FunctionNode) -> str:
    """시그니처 문자열. 예: "(price: int, rate: float=0.1) -> int"."""
    returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"({ast.unparse(node.args)}){returns}"


def is_public_name(name: str) -> bool:
    """`_`로 시작하지 않거나 `__init__` 같은 dunder 이름이면 public이다."""
    is_dunder = name.startswith("__") and name.endswith("__") and len(name) > 4
    return not name.startswith("_") or is_dunder


def count_branches(node: ast.AST) -> int:
    """결정 지점 수 (design §2). 함수 안에 정의된 함수의 분기도 포함한다."""
    count = 0
    for child in ast.walk(node):
        if isinstance(child, (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While)):
            count += 1
        elif isinstance(child, (ast.ExceptHandler, ast.match_case)):
            count += 1
        elif isinstance(child, ast.comprehension):
            count += len(child.ifs)
        elif isinstance(child, ast.BoolOp):
            count += len(child.values) - 1
    return count


def priority_score(branches: int, line_coverage: float | None) -> float:
    """테스트 우선순위 참고 점수: (1 + 분기 수) × (1 - 라인 커버리지)."""
    covered = min(max(line_coverage or 0.0, 0.0), 1.0)
    return round((1 + branches) * (1 - covered), 4)


# ---------------------------------------------------------------------------
# 코드 지도 (R2.3)
# ---------------------------------------------------------------------------


def build_code_map(analysis: ProjectAnalysis) -> CodeMapNode:
    """프로젝트 → 파일 → 함수 트리를 만든다. 함수 노드의 id는 qualified_name이다."""
    files = [
        CodeMapNode(
            name=module.path,
            kind="file",
            id=module.path,
            loc=module.loc,
            branches=sum(fn.branches for fn in module.functions),
            children=[
                CodeMapNode(
                    name=fn.qualname,
                    kind="function",
                    id=fn.qualified_name,
                    loc=fn.loc,
                    branches=fn.branches,
                )
                for fn in module.functions
            ],
        )
        for module in analysis.modules
    ]
    return CodeMapNode(
        name=analysis.root,
        kind="project",
        id=analysis.root,
        loc=sum(f.loc for f in files),
        branches=sum(f.branches for f in files),
        children=files,
    )


# ---------------------------------------------------------------------------
# 공개 인터페이스 뷰 (R2.4)
# ---------------------------------------------------------------------------


def public_view(source: str) -> str:
    """함수 본문, private 정의, 실행문, 상수 값을 지운 소스를 돌려준다 (design §2)."""
    tree = ast.parse(source)
    tree.body = _public_body(tree.body, in_class=False)
    return ast.unparse(tree) + "\n"


def _public_body(body: list[ast.stmt], in_class: bool) -> list[ast.stmt]:
    kept: list[ast.stmt] = []
    for index, node in enumerate(body):
        if index == 0 and _is_docstring(node):
            kept.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and not in_class:
            kept.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if is_public_name(node.name):
                kept.append(_stub_function(node))
        elif isinstance(node, ast.ClassDef):
            if is_public_name(node.name):
                node.body = _public_body(node.body, in_class=True)
                kept.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) or _is_type_alias(node):
            masked = _masked_assignment(node)
            if masked is not None:
                kept.append(masked)
        # 그 밖의 문장(if __name__ == ..., try, 최상위 호출 등)은 실행 코드라 뺀다.
    if in_class and not kept:
        kept.append(ast.Expr(ast.Constant(...)))
    return kept


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_type_alias(node: ast.stmt) -> bool:
    type_alias = getattr(ast, "TypeAlias", None)  # Python 3.12+
    return type_alias is not None and isinstance(node, type_alias)


def _stub_function(node: FunctionNode) -> FunctionNode:
    """본문을 독스트링과 `...`만 남긴다. 시그니처와 데코레이터는 그대로 둔다."""
    stub: list[ast.stmt] = []
    if node.body and _is_docstring(node.body[0]):
        stub.append(node.body[0])
    stub.append(ast.Expr(ast.Constant(...)))
    node.body = stub
    return node


def _masked_assignment(node: ast.stmt) -> ast.stmt | None:
    """public 이름의 대입문만 남기고, 타입·이름을 나타내지 않는 값은 `...`로 가린다."""
    if isinstance(node, ast.Assign):
        if not all(_is_simple_target(t) for t in node.targets):
            return None  # os.environ["X"] = ... 같은 대입은 실행 코드다
        names = [name for target in node.targets for name in _target_names(target)]
        if not any(is_public_name(n) for n in names):
            return None
        if not is_type_like(node.value):
            node.value = ast.Constant(...)
        return node
    if isinstance(node, ast.AnnAssign):
        if not isinstance(node.target, ast.Name) or not is_public_name(node.target.id):
            return None
        if node.value is not None and not is_type_like(node.value):
            node.value = ast.Constant(...)
        return node
    # type X = ... (3.12+)
    if not is_public_name(node.name.id):  # type: ignore[attr-defined]
        return None
    if not is_type_like(node.value):  # type: ignore[attr-defined]
        node.value = ast.Constant(...)  # type: ignore[attr-defined]
    return node


def _is_simple_target(target: ast.expr) -> bool:
    if isinstance(target, ast.Name):
        return True
    if isinstance(target, (ast.Tuple, ast.List)):
        return all(_is_simple_target(e) for e in target.elts)
    return False


def _target_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for e in target.elts for name in _target_names(e)]
    return []


def is_type_like(node: ast.expr, in_type_args: bool = False) -> bool:
    """값이 타입 표현이면 True (design §2 값 가리기). 그 밖의 값은 모두 가린다.

    `in_type_args`는 `Literal["gold"]`, `TypeVar("T")`처럼 타입 표현의 인자 안인지를 뜻한다.
    문자열·bool 상수는 그 안에서만 허용한다.
    """
    if isinstance(node, ast.Constant):
        if node.value is None or node.value is Ellipsis:
            return True
        return in_type_args and isinstance(node.value, (str, bool))
    if isinstance(node, ast.Name):
        return not _is_constant_name(node.id)
    if isinstance(node, ast.Attribute):
        return (
            not _is_constant_name(node.attr)
            and isinstance(node.value, (ast.Name, ast.Attribute))
            and is_type_like(node.value)
        )
    if isinstance(node, ast.Subscript):
        return is_type_like(node.value) and is_type_like(node.slice, in_type_args=True)
    if isinstance(node, (ast.Tuple, ast.List)):
        return in_type_args and all(is_type_like(e, in_type_args=True) for e in node.elts)
    if isinstance(node, ast.BinOp):
        return (
            isinstance(node.op, ast.BitOr)
            and is_type_like(node.left, in_type_args)
            and is_type_like(node.right, in_type_args)
        )
    if isinstance(node, ast.Call):
        return (
            _call_name(node.func) in TYPE_CONSTRUCTORS
            and all(is_type_like(a, in_type_args=True) for a in node.args)
            and all(is_type_like(k.value, in_type_args=True) for k in node.keywords)
        )
    return False


def _is_constant_name(name: str) -> bool:
    """`ROUND_HALF_UP`, `GOLD`처럼 전부 대문자인 이름이면 상수로 본다."""
    return name.isupper()


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


# ---------------------------------------------------------------------------
# 구현 누수 점검 (design §2, R3.1)
# ---------------------------------------------------------------------------


class Leak(BaseModel):
    """출력 텍스트에서 찾은 구현 본문 라인."""

    text_line: int  # 출력 텍스트의 줄 번호 (1부터)
    content: str
    source: str  # "경로:줄"
    reason: Literal["long_line", "consecutive_lines"]


class ImplementationLeakError(Exception):
    """출력에 함수 본문이 섞여 있을 때 던진다."""

    def __init__(self, leaks: list[Leak]) -> None:
        self.leaks = leaks
        where = ", ".join(f"{leak.text_line}행({leak.source})" for leak in leaks[:5])
        super().__init__(f"구현 본문 {len(leaks)}줄이 출력에 포함되어 차단했다: {where}")


def normalize_line(line: str) -> str:
    """공백 묶음을 한 칸으로 줄이고 앞뒤 공백을 지운다."""
    return " ".join(line.split())


@dataclass(frozen=True)
class ImplementationIndex:
    """원본 소스의 함수 본문 라인 색인."""

    long_lines: Mapping[str, str]  # 정규화된 긴 본문 라인 → "경로:줄"
    trigrams: Mapping[tuple[str, str, str], str]  # 연속 3줄 → 첫 줄의 "경로:줄"
    min_line_chars: int

    @classmethod
    def from_sources(
        cls, sources: Mapping[str, str], min_line_chars: int = 20
    ) -> ImplementationIndex:
        """`경로 → 소스`에서 모든 함수의 본문 라인을 색인한다. 문법 오류 파일은 건너뛴다."""
        long_lines: dict[str, str] = {}
        trigrams: dict[tuple[str, str, str], str] = {}
        for path, source in sources.items():
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            lines = source.splitlines()
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                body = _body_lines(node, lines)
                for lineno, text in body:
                    if len(text) >= min_line_chars:
                        long_lines.setdefault(text, f"{path}:{lineno}")
                for i in range(len(body) - 2):
                    key = (body[i][1], body[i + 1][1], body[i + 2][1])
                    trigrams.setdefault(key, f"{path}:{body[i][0]}")
        return cls(long_lines, trigrams, min_line_chars)


def _body_lines(node: FunctionNode, lines: list[str]) -> list[tuple[int, str]]:
    """독스트링을 뺀 본문의 (줄 번호, 정규화된 내용). 빈 줄은 뺀다."""
    statements = node.body[1:] if node.body and _is_docstring(node.body[0]) else node.body
    if not statements:
        return []
    first = statements[0]
    start = min([first.lineno] + [d.lineno for d in getattr(first, "decorator_list", [])])
    end = node.end_lineno or first.lineno
    result = []
    for lineno in range(start, end + 1):
        text = normalize_line(lines[lineno - 1])
        if text:
            result.append((lineno, text))
    return result


def find_implementation_leaks(text: str, index: ImplementationIndex) -> list[Leak]:
    """텍스트에서 원본 함수 본문과 일치하는 라인을 찾는다."""
    numbered = [(i, normalize_line(line)) for i, line in enumerate(text.splitlines(), start=1)]
    numbered = [(i, line) for i, line in numbered if line]
    found: dict[int, Leak] = {}

    for lineno, line in numbered:
        if len(line) >= index.min_line_chars and line in index.long_lines:
            found[lineno] = Leak(
                text_line=lineno, content=line, source=index.long_lines[line], reason="long_line"
            )

    for i in range(len(numbered) - 2):
        window = numbered[i : i + 3]
        key = (window[0][1], window[1][1], window[2][1])
        if key in index.trigrams:
            for lineno, line in window:
                found.setdefault(
                    lineno,
                    Leak(
                        text_line=lineno,
                        content=line,
                        source=index.trigrams[key],
                        reason="consecutive_lines",
                    ),
                )

    return [found[k] for k in sorted(found)]


def assert_no_implementation(text: str, index: ImplementationIndex) -> None:
    """텍스트에 함수 본문이 있으면 `ImplementationLeakError`를 던진다."""
    leaks = find_implementation_leaks(text, index)
    if leaks:
        raise ImplementationLeakError(leaks)
