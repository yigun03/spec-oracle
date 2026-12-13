"""safe_path, read_file, write_test_file (tasks 2.2, R4.4, R4.5, R13.3). design §9, §11.

에이전트가 쓸 수 있는 곳은 `tests/generated/` 아래뿐이고, 그 안에서도 시스템 파일은 쓸 수 없다.
생성 테스트는 `# so:` 메타데이터로 종류·대상·스펙 항목을 밝혀야 저장된다.
"""

from __future__ import annotations

import ast
import io
import os
import re
import tokenize
import warnings
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field

from agent.events import AgentName, EventBus
from agent.sandbox import GENERATED_DIR
from agent.tools.registry import Tool, ToolInput, ToolRegistry, ToolResult

TestKind = Literal["example", "property", "metamorphic", "characterization"]
TEST_KINDS: tuple[str, ...] = get_args(TestKind)

# 어느 깊이에 있어도 에이전트가 쓸 수 없는 파일. 소문자로 비교한다.
PROTECTED_FILE_NAMES = frozenset({"conftest.py", "xfail.json", "__init__.py"})
# 소문자만 받는다. 대소문자를 구분하지 않는 파일시스템에서 파일 하나가 ID를 둘 갖지 않게 한다.
FILENAME_RE = re.compile(r"test_[a-z0-9_]+\.py", re.ASCII)
# 참조되지 않아도 pytest가 이름으로 찾아 부르는 정의
PYTEST_HOOK_RE = re.compile(r"(setup|teardown|pytest)(_\w+)?|(setUp|tearDown)Module")

METADATA_RE = re.compile(r"#\s*so:(.*)")
METADATA_KEYS = frozenset({"kind", "target", "spec_ref", "oracle"})

MUTATING_METHODS = frozenset(
    {
        *("append", "extend", "insert", "remove", "pop", "clear", "sort", "reverse"),
        *("add", "discard", "update", "setdefault", "popitem", "__setitem__", "__delitem__"),
    }
)

MAX_READ_LINES = 400
MAX_READ_BYTES = 2_000_000
MAX_LINE_CHARS = 500

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
# 이름을 묶기만 하는 문장. 나머지(표현식, 반복문 등)는 파일 전체에 영향을 준다고 본다.
PLAIN_BINDINGS = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Import,
    ast.ImportFrom,
    ast.Assign,
    ast.AnnAssign,
    ast.AugAssign,
)


class PathError(ValueError):
    """허용되지 않은 경로."""


class InvalidTestFileError(ValueError):
    """저장할 수 없는 테스트 파일. `problems`에 이유를 모두 담는다."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class GeneratedTest(BaseModel):
    """생성 테스트 파일 안의 테스트 하나."""

    name: str  # 클래스 안이면 "TestCart::test_total"
    lineno: int
    kind: str
    target: str
    spec_ref: str | None = None


# ---------------------------------------------------------------------------
# 경로 제한 (R13.3)
# ---------------------------------------------------------------------------


def safe_path(workspace: Path, path: str | Path, write: bool = False) -> Path:
    """워크스페이스 안의 실제 경로를 돌려준다. 벗어나거나 쓸 수 없는 곳이면 `PathError`."""
    root = workspace.resolve()
    try:
        resolved = (root / path).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise PathError(f"잘못된 경로: {path!r}") from exc
    if not resolved.is_relative_to(root):
        raise PathError(f"워크스페이스 밖의 경로다: {path}")
    if write:
        generated = root / GENERATED_DIR
        if not resolved.is_relative_to(generated) or resolved == generated:
            raise PathError(f"쓰기는 {GENERATED_DIR}/ 아래만 된다: {path}")
        if resolved.name.lower() in PROTECTED_FILE_NAMES:
            raise PathError(f"시스템이 관리하는 파일이라 쓸 수 없다: {resolved.name}")
    return resolved


# ---------------------------------------------------------------------------
# 생성 테스트 파싱 (R4.4, R4.5)
# ---------------------------------------------------------------------------


def parse_test_file(content: str, kind: str) -> list[GeneratedTest]:
    """생성 테스트의 문법과 메타데이터를 검사하고 테스트 목록을 돌려준다.

    문제가 있으면 모두 모아 `InvalidTestFileError`로 알린다.
    """
    tree = _parse(content)
    comments = _metadata_comments(content)
    problems = [f"{line}행: {reason}" for line, reason in _structure_problems(tree.body)]
    tests: list[GeneratedTest] = []
    used: set[int] = set()
    seen: set[str] = set()
    for name, node, previous_end in _iter_tests(tree.body):
        if any(_decorator_name(d).split(".")[-1] == "fixture" for d in node.decorator_list):
            problems.append(f"{node.lineno}행: {name}은 fixture라서 테스트로 실행되지 않는다")
        if name in seen:
            problems.append(f"{node.lineno}행: 같은 이름의 테스트가 이미 있다({name})")
        seen.add(name)
        lines = [n for n in comments if previous_end < n < node.lineno]
        used.update(lines)
        if len(lines) != 1:
            reason = "없다" if not lines else "둘 이상이다"
            problems.append(f"{node.lineno}행: {name} 위의 `# so:` 메타데이터가 {reason}")
            continue
        meta, errors = _parse_metadata(comments[lines[0]], kind)
        problems += [f"{lines[0]}행: {name}: {error}" for error in errors]
        if not errors:
            tests.append(
                GeneratedTest(
                    name=name,
                    lineno=node.lineno,
                    kind=kind,
                    target=meta["target"],
                    spec_ref=meta.get("spec_ref"),
                )
            )
    problems += [
        f"{line}행: 어떤 테스트에도 붙지 않은 `# so:` 메타데이터다"
        for line in comments
        if line not in used
    ]
    if not seen and not problems:
        problems.append("테스트 함수가 없다 (이름은 `test`로 시작해야 한다)")
    if problems:
        raise InvalidTestFileError(problems)
    return tests


def list_test_names(content: str) -> list[str]:
    """파일 안의 테스트 이름 (메타데이터는 보지 않는다). 문법 오류면 빈 목록."""
    try:
        return [name for name, _, _ in _iter_tests(_parse(content).body)]
    except InvalidTestFileError:
        return []


def _parse(content: str) -> ast.Module:
    try:
        data = content.encode("utf-8")  # 파일로 저장될 바이트 그대로 검사한다
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            # ast.parse가 놓치는 오류(함수 밖의 return 등)까지 잡으려고 compile도 한다.
            compile(data, "<generated>", "exec", dont_inherit=True)
            return ast.parse(data)
    except SyntaxError as exc:
        line = f"{exc.lineno}행: " if exc.lineno else ""
        source = f" → {exc.text.strip()}" if exc.text and exc.text.strip() else ""
        raise InvalidTestFileError([f"{line}문법 오류: {exc.msg}{source}"]) from exc
    except (ValueError, RecursionError, MemoryError) as exc:
        raise InvalidTestFileError([f"파이썬 파일로 읽을 수 없다: {exc}"]) from exc


def _metadata_comments(content: str) -> dict[int, str]:
    """`# so:` 주석의 라인 번호 → 내용. 문자열 안의 글자는 주석으로 보지 않는다."""
    found: dict[int, str] = {}
    for token in tokenize.generate_tokens(io.StringIO(content).readline):
        if token.type == tokenize.COMMENT and (match := METADATA_RE.match(token.string)):
            found[token.start[0]] = match.group(1).strip()
    return found


def _parse_metadata(text: str, kind: str) -> tuple[dict[str, str], list[str]]:
    meta: dict[str, str] = {}
    errors: list[str] = []
    for part in text.split():
        key, sep, value = part.partition("=")
        if not sep or not value:
            errors.append(f"`키=값` 형식이 아니다: {part}")
        elif key not in METADATA_KEYS:
            errors.append(f"모르는 키: {key} (쓸 수 있는 키: {', '.join(sorted(METADATA_KEYS))})")
        elif key in meta:
            errors.append(f"키가 중복됐다: {key}")
        else:
            meta[key] = value
    if errors:
        return meta, errors
    if meta.get("kind") != kind:
        errors.append(f"kind가 저장하려는 종류({kind})와 다르다: {meta.get('kind')}")
    if "target" not in meta:
        errors.append("target이 없다")
    if kind == "characterization":
        if meta.get("oracle") != "implementation":
            errors.append("특성화 테스트에는 oracle=implementation이 필요하다")
        if "spec_ref" in meta:
            errors.append("특성화 테스트에는 spec_ref를 달 수 없다")
    elif "oracle" in meta:
        errors.append("oracle은 특성화 테스트에만 쓴다")
    return meta, errors


def _is_test(node: ast.stmt) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
        "test"
    )


def _is_test_class(node: ast.AST) -> bool:
    return isinstance(node, ast.ClassDef) and node.name.startswith("Test")


def _iter_tests(
    body: list[ast.stmt], prefix: str = "", start: int = 0
) -> Iterator[tuple[str, FunctionNode, int]]:
    """`(이름, 노드, 바로 앞 문장의 마지막 라인)`을 순서대로 돌려준다."""
    previous_end = start
    for node in body:
        if _is_test(node):
            yield f"{prefix}{node.name}", node, previous_end
        elif _is_test_class(node):
            yield from _iter_tests(node.body, f"{prefix}{node.name}::", node.lineno)
        previous_end = node.end_lineno or node.lineno


def _structure_problems(body: list[ast.stmt]) -> Iterator[tuple[int, str]]:
    """pytest가 수집하는 테스트와 `_iter_tests`가 찾는 테스트가 달라지는 형태를 거부한다.

    테스트는 최상위나 `Test*` 클래스 바로 아래의 `def`로만 만들 수 있다. 별칭, 상속, 대입, import,
    블록 안의 정의로 생긴 테스트는 등록되지 않아 수정 잠금(R7.5)을 피해 가기 때문이다.
    """
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield from _import_problems(node)
        elif isinstance(node, ast.ClassDef):
            yield from _class_problems(node)
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in (node, *_scope_walk(node)):
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    yield from _import_problems(child)
                elif _is_test(child) or _is_test_class(child):
                    yield child.lineno, f"블록 안의 테스트({child.name})는 쓸 수 없다"  # type: ignore[attr-defined]
                elif isinstance(child, ast.ClassDef):
                    yield from _class_problems(child)
                elif isinstance(child, ast.Name) and not isinstance(child.ctx, ast.Load):
                    if _is_reserved(child.id):
                        yield (
                            child.lineno,
                            f"`{child.id}`에는 대입할 수 없다. `test`·`Test`로 시작하는 이름은 "
                            "def와 class에만 쓴다",
                        )


def _class_problems(node: ast.ClassDef) -> Iterator[tuple[int, str]]:
    if _is_test_class(node):
        if node.bases or node.keywords:
            yield node.lineno, f"테스트 클래스({node.name})는 상속할 수 없다"
        for child in node.body:
            if isinstance(child, FunctionNode) and child.name in ("__init__", "__new__"):
                yield child.lineno, f"{child.name}이 있는 클래스({node.name})는 수집되지 않는다"
        yield from _structure_problems(node.body)
        return
    for child in _scope_walk(node):
        if _is_test(child):
            yield (
                child.lineno,  # type: ignore[attr-defined]
                f"테스트는 이름이 `Test`로 시작하는 클래스에만 쓸 수 있다({node.name})",
            )
        elif isinstance(child, ast.Name) and child.id == "__test__":
            yield child.lineno, "`__test__`는 쓸 수 없다"


def _import_problems(node: ast.Import | ast.ImportFrom) -> Iterator[tuple[int, str]]:
    module = (node.module or "") if isinstance(node, ast.ImportFrom) else ""
    for alias in node.names:
        source = module or alias.name
        if getattr(node, "level", 0) or source.split(".")[0] == "tests":
            yield node.lineno, "다른 테스트 파일은 import할 수 없다"
        elif alias.name == "*":
            yield node.lineno, f"`from {module} import *`는 쓸 수 없다. 이름을 적는다"
        elif _is_reserved((alias.asname or alias.name).split(".")[0]):
            yield (
                node.lineno,
                f"`{alias.asname or alias.name}`은 pytest가 테스트로 수집한다. "
                "`as`로 다른 이름을 붙인다",
            )


def _is_reserved(name: str) -> bool:
    return name.startswith(("test", "Test")) or name == "__test__"


def _scope_walk(node: ast.AST) -> Iterator[ast.AST]:
    """함수·클래스 안으로 들어가지 않고 같은 스코프의 노드를 훑는다."""
    for child in ast.iter_child_nodes(node):
        yield child
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            yield from _scope_walk(child)


# ---------------------------------------------------------------------------
# 수정 여부 비교 (R7.5, R7.7)
# ---------------------------------------------------------------------------


def fingerprint_tests(content: str) -> dict[str, str]:
    """테스트 이름 → 그 테스트의 동작을 정하는 코드의 지문. 문법 오류면 빈 사전.

    테스트 본문, 메타데이터, 이름으로 참조하는 같은 파일의 정의(연쇄 포함), 그 정의를 바꿀 수 있는
    문장, 파일 전체에 영향을 주는 문장을 합친다. 애매하면 "바뀌었다" 쪽으로 기운다.
    주석과 서식은 들어가지 않는다.
    """
    try:
        tree = _parse(content)
    except InvalidTestFileError:
        return {}
    comments = _metadata_comments(content)
    module = _module_scope(tree.body)
    merged = {
        name: _unique([*nodes, *module.mutators.get(name, [])])
        for name, nodes in module.bindings.items()
    }
    contexts = dict(_class_contexts(tree.body))
    prints: dict[str, str] = {}
    for name, node, previous_end in _iter_tests(tree.body):
        scope = merged
        context, siblings = contexts.get(name.rpartition("::")[0], ([], {}))
        if siblings:
            scope = {**merged}
            for sibling, method in siblings.items():
                scope[sibling] = [*scope.get(sibling, []), method]
        meta = [comments[n] for n in comments if previous_end < n < node.lineno]
        # `TestA.want = 2`처럼 클래스를 바꾸는 문장은 이름이 아니라 소속으로 찾는다
        owner = module.mutators.get(name.split("::")[0], []) if "::" in name else []
        roots = _unique([node, *context, *module.shared, *owner])
        parts = [*meta, *(ast.dump(root) for root in roots)]
        parts += [
            f"{used}={ast.dump(definition)}"
            for used in sorted(_closure(roots, scope))
            for definition in scope[used]
        ]
        prints[name] = "\n".join(parts)
    return prints


@dataclass
class _Scope:
    """모듈 최상위 문장을 테스트에 미치는 영향에 따라 나눈 것."""

    shared: list[ast.stmt]  # 모든 테스트에 영향을 주는 문장
    bindings: dict[str, list[ast.stmt]]  # 이름 → 그 이름의 정의
    mutators: dict[str, list[ast.stmt]]  # 이름 → 그 값을 바꿀 수 있는 문장


def _module_scope(body: list[ast.stmt]) -> _Scope:
    shared: list[ast.stmt] = []
    bindings: dict[str, list[ast.stmt]] = {}
    imported: set[str] = set()
    for node in body:
        names = _bound_names(node)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imported |= names
        if not isinstance(node, PLAIN_BINDINGS) or not names or _is_hook(node, names):
            shared.append(node)
        for name in names:
            bindings.setdefault(name, []).append(node)
    # `_ = E.append(5)`처럼 다른 이름의 값을 바꿀 수 있는 문장은 그 이름에도 묶는다.
    original = {name: list(nodes) for name, nodes in bindings.items()}
    mutators: dict[str, list[ast.stmt]] = {}
    for node in body:
        mutated = _mutated_names(node, _local_names(node, frozenset()))
        for name in _closure(_executed_parts(node), original) | mutated:
            if name in original and name not in imported:
                mutators.setdefault(name, []).append(node)
    return _Scope(shared, bindings, mutators)


def _mutated_names(node: ast.AST, local: frozenset[str]) -> set[str]:
    """문장 안 어디서든(함수 본문 포함) 값을 바꿀 수 있는 모듈 이름.

    다른 테스트가 실행되면서 공유 상수를 바꾸는 것(`global E`, `E.append(3)`)까지 잡는다.
    함수의 인자와 지역 변수(`local`)는 모듈 이름이 아니므로 뺀다. fixture를 인자로 받아 쓰는 것은
    그 fixture의 정의를 바꾸는 것이 아니다.
    """
    names: set[str] = set()
    for child in ast.iter_child_nodes(node):
        names |= _mutated_names(child, _local_names(child, local))
    if isinstance(node, ast.Global):
        names.update(node.names)
    elif isinstance(node, (ast.Attribute, ast.Subscript)):
        if not isinstance(node.ctx, ast.Load):
            names |= _root_name(node)
    elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
        if isinstance(node.value.func, ast.Attribute):  # 결과를 쓰지 않는 호출은 값을 바꾸려는 것
            names |= _root_name(node.value.func)
    elif isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in MUTATING_METHODS:
            names |= _root_name(node.func)
        elif isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr"):
            names |= _root_name(node.args[0]) if node.args else set()
    return names - local


def _local_names(node: ast.AST, outer: frozenset[str]) -> frozenset[str]:
    """`node` 안에서 모듈 이름을 가리는 지역 이름."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return outer
    arguments = node.args
    names = {a.arg for a in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)}
    names |= {a.arg for a in (arguments.vararg, arguments.kwarg) if a is not None}
    declared: set[str] = set()
    for child in _scope_walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            names.add(child.id)
        elif isinstance(child, ast.Global):
            declared.update(child.names)
    return frozenset((outer | names) - declared)


def _root_name(node: ast.expr) -> set[str]:
    """`E["a"].items.append` → `{"E"}`."""
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return {node.id} if isinstance(node, ast.Name) else set()


def _executed_parts(node: ast.stmt) -> list[ast.AST]:
    """정의 문장이 실행될 때 부작용을 낼 수 있는 부분 (데코레이터, 호출·첨자 대입)."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [d for d in node.decorator_list if not _is_known_decorator(d)]
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and any(
        isinstance(child, ast.Call)
        or (
            isinstance(child, (ast.Subscript, ast.Attribute))
            and not isinstance(child.ctx, ast.Load)
        )
        for child in ast.walk(node)
    ):
        return [node]
    return []


def _decorator_name(node: ast.expr) -> str:
    """`@pytest.fixture(name="x")` → `"pytest.fixture"`."""
    return ast.unparse(node.func if isinstance(node, ast.Call) else node)


def _is_known_decorator(node: ast.expr) -> bool:
    """pytest·Hypothesis 데코레이터처럼 다른 값을 바꾸지 않는 것."""
    text = _decorator_name(node)
    return text.split(".")[-1] in {"given", "settings", "example", "fixture", "composite"} or (
        text.startswith("pytest.mark.")
    )


def _is_hook(node: ast.stmt, names: set[str]) -> bool:
    """참조되지 않아도 pytest가 쓰는 정의: `setup_*`, `pytest_*`, `pytestmark`, autouse fixture."""
    if any(PYTEST_HOOK_RE.fullmatch(name) or name == "pytestmark" for name in names):
        return True
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
        isinstance(decorator, ast.Call)
        and any(keyword.arg in (None, "autouse") for keyword in decorator.keywords)
        for decorator in node.decorator_list
    )


def _unique(nodes: Iterable[ast.AST]) -> list[Any]:
    """순서를 지키며 같은 노드의 중복을 뺀다."""
    return list({id(node): node for node in nodes}.values())


def _class_contexts(
    body: list[ast.stmt], prefix: str = "", outer: Iterable[ast.AST] = ()
) -> Iterator[tuple[str, tuple[list[ast.AST], dict[str, ast.stmt]]]]:
    """테스트 클래스 이름 → `(테스트를 뺀 나머지 부분(바깥 클래스 포함), 테스트 메서드)`."""
    for node in body:
        if not isinstance(node, ast.ClassDef) or not _is_test_class(node):
            continue
        rest = [n for n in node.body if not _is_test(n) and not _is_test_class(n)]
        context = [*outer, *node.decorator_list, *rest]
        name = f"{prefix}{node.name}"
        yield name, (context, {n.name: n for n in node.body if _is_test(n)})  # type: ignore[attr-defined]
        yield from _class_contexts(node.body, f"{name}::", context)


def _closure(roots: Iterable[ast.AST], bindings: dict[str, list[ast.stmt]]) -> set[str]:
    """`roots`가 참조하는 이름을 정의를 따라가며 모은다."""
    pending = list(roots)
    seen: set[str] = set()
    while pending:
        for name in _referenced_names(pending.pop()):
            if name in bindings and name not in seen:
                seen.add(name)
                pending.extend(bindings[name])
    return seen


def _referenced_names(node: ast.AST) -> set[str]:
    """노드가 쓰는 이름. fixture는 인자 이름이나 `usefixtures("이름")`으로 참조된다."""
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)  # `self.test_h()`
        elif isinstance(child, ast.arg):
            names.add(child.arg)
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            if child.value.isidentifier():
                names.add(child.value)
    return names


def _bound_names(node: ast.stmt) -> set[str]:
    """최상위 문장이 모듈에 묶는 이름."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name, *_fixture_aliases(node)}
    names: set[str] = set()
    for child in (node, *_scope_walk(node)):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(child.name)
        elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            names.add(child.id)
        elif isinstance(child, ast.alias):
            names.add((child.asname or child.name).split(".")[0])
    return names


def _fixture_aliases(node: FunctionNode | ast.ClassDef) -> set[str]:
    """`@pytest.fixture(name="별칭")`의 별칭."""
    return {
        keyword.value.value
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        for keyword in decorator.keywords
        if keyword.arg == "name"
        and isinstance(keyword.value, ast.Constant)
        and isinstance(keyword.value.value, str)
    }


# ---------------------------------------------------------------------------
# 도구
# ---------------------------------------------------------------------------


class ReadFileInput(ToolInput):
    """`read_file` 입력."""

    path: str = Field(description="워크스페이스 기준 경로")
    start_line: int = Field(1, ge=1, description="읽기 시작할 라인 (1부터)")
    end_line: int | None = Field(None, ge=1, description="마지막 라인 (포함)")


class WriteTestFileInput(ToolInput):
    """`write_test_file` 입력."""

    kind: TestKind = Field(description="테스트 종류. 저장 폴더를 정한다")
    filename: str = Field(description="`test_`로 시작하는 파일 이름. 폴더는 쓰지 않는다")
    content: str = Field(description="파일 전체 내용. 테스트마다 위에 `# so:` 메타데이터를 단다")


def read_file(workspace: Path, args: ReadFileInput) -> ToolResult:
    """파일을 라인 번호와 함께 읽는다. 한 번에 `MAX_READ_LINES`줄까지."""
    try:
        path = safe_path(workspace, args.path)
    except PathError as exc:
        return ToolResult.fail(str(exc))
    if not path.is_file():
        return ToolResult.fail(f"파일이 없다: {args.path}")
    try:
        if path.stat().st_size > MAX_READ_BYTES:
            return ToolResult.fail(f"파일이 너무 크다: {args.path}")
        # splitlines()는 \\f 같은 문자에서도 나눠 파이썬의 라인 번호와 어긋난다
        lines = path.read_text(encoding="utf-8-sig").removesuffix("\n").split("\n")
    except UnicodeDecodeError:
        return ToolResult.fail(f"UTF-8 텍스트 파일이 아니다: {args.path}")
    except OSError as exc:
        return ToolResult.fail(f"파일을 읽지 못했다: {args.path} ({exc.strerror})")

    total = len(lines)
    start = args.start_line
    if args.end_line is not None and args.end_line < start:
        return ToolResult.fail("end_line이 start_line보다 작다")
    if total and start > total:
        return ToolResult.fail(f"start_line이 파일 길이({total}줄)를 넘는다")
    wanted = min(args.end_line or total, total)
    end = min(wanted, start + MAX_READ_LINES - 1)
    rel = path.relative_to(workspace.resolve()).as_posix()
    numbered = "\n".join(
        f"{number}: {_clip(line)}"
        for number, line in enumerate(lines[start - 1 : end], start=start)
    )
    data = {"path": rel, "start_line": start, "end_line": end, "total_lines": total}
    summary = f"{rel} {start}~{end}행 (전체 {total}줄)"
    if end < wanted:
        data["next_start_line"] = end + 1
        summary += f". 이어서 읽으려면 start_line={end + 1}"
    return ToolResult(ok=True, summary=summary, data={**data, "content": numbered})


def _clip(line: str) -> str:
    return line if len(line) <= MAX_LINE_CHARS else f"{line[:MAX_LINE_CHARS]}… (잘림)"


def write_test_file(workspace: Path, bus: EventBus, args: WriteTestFileInput) -> ToolResult:
    """검사를 통과한 테스트 파일을 종류별 폴더에 저장하고 `test_written`을 발행한다."""
    if not FILENAME_RE.fullmatch(args.filename):
        return ToolResult.fail(
            "파일 이름은 `test_이름.py`(영문·숫자·밑줄)여야 하고 "
            f"폴더는 쓸 수 없다: {args.filename}"
        )
    rel = f"{GENERATED_DIR}/{args.kind}/{args.filename}"
    try:
        path = safe_path(workspace, rel, write=True)
        if path != workspace.resolve() / rel:
            raise PathError(f"다른 곳을 가리키는 경로다: {rel}")
        tests = parse_test_file(args.content, args.kind)
    except PathError as exc:
        return ToolResult.fail(str(exc))
    except InvalidTestFileError as exc:
        return ToolResult.fail(
            f"{args.filename}을 저장하지 않았다. 문제 {len(exc.problems)}개: {exc.problems[0]}",
            data={"problems": exc.problems},
        )

    try:
        before = fingerprint_tests(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, UnicodeDecodeError):
        before = {}
    after = fingerprint_tests(args.content)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.tmp")
        temp.write_bytes(args.content.encode("utf-8"))
        os.replace(temp, path)  # 쓰다가 끊겨도 반쪽 파일이 남지 않는다
    except OSError as exc:
        return ToolResult.fail(f"{rel}을 쓰지 못했다: {exc.strerror}")

    records = [
        {
            "name": test.name,
            "target": test.target,
            "spec_ref": test.spec_ref,
            "changed": before.get(test.name) != after[test.name],
        }
        for test in tests
    ]
    bus.emit("test_written", {"file": rel, "kind": args.kind, "tests": records})
    return ToolResult(
        ok=True,
        summary=f"{rel} 저장, 테스트 {len(tests)}개 등록",
        data={"file": rel, "tests": records},
    )


def register_file_tools(
    registry: ToolRegistry,
    workspace: Path,
    bus: EventBus,
    roles: Iterable[AgentName] = ("test", "single"),
) -> None:
    """`read_file`, `write_test_file`을 등록한다. 구현을 읽을 수 있으므로 spec 역할은 거부한다."""
    role_set = set(roles)
    if "spec" in role_set:
        raise ValueError("SpecAgent에는 구현을 읽는 도구를 줄 수 없다")
    registry.register(
        Tool(
            "read_file",
            "워크스페이스의 파일을 라인 번호와 함께 읽는다.",
            ReadFileInput,
            lambda args: read_file(workspace, args),
        ),
        role_set,
    )
    registry.register(
        Tool(
            "write_test_file",
            "테스트 파일을 종류별 폴더에 저장한다. 같은 이름이면 파일 전체를 바꾼다. "
            "각 테스트 위에 `# so: kind=... target=... spec_ref=...` 주석이 필요하다.",
            WriteTestFileInput,
            lambda args: write_test_file(workspace, bus, args),
        ),
        role_set,
    )
