"""문서 탐지·순위, 요구사항 ID 추출 (tasks 4.1, R3.6, R3.10). 규칙은 design §2.1이다.

- `discover`: 대상 프로젝트의 `.md` 문서를 종류와 근거 순위로 분류한다.
- `extract_requirements`: 요구사항 문서 하나에서 요구사항 ID와 문장을 뽑는다.
- `DocsIndex`: 탐지한 문서, 내용, 요구사항을 묶어 SpecAgent 도구(4.2b)와 SpecStore(4.2)에 준다.

이 모듈은 `.md` 파일만 읽는다. 구현 소스(`.py`)를 읽는 경로를 만들지 않는다 (R3.1).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from agent.config import DEFAULT_REQ_ID_PATTERNS
from agent.tools.analyzer import EXCLUDED_DIRS

DocKind = Literal["requirements", "design", "agent_instructions", "readme", "docs"]
SourceKind = Literal[
    "requirements", "design", "agent_instructions", "readme", "docs", "docstring", "signature"
]

# 근거 신뢰 순위. 숫자가 작을수록 우선한다 (R3.6, design §2.1)
RANK: dict[SourceKind, int] = {
    "requirements": 1,
    "design": 2,
    "agent_instructions": 2,
    "readme": 3,
    "docs": 3,
    "docstring": 4,
    "signature": 5,
}

# 어떤 프롬프트에도 들어가면 안 되는 파일 (CLAUDE.md "절대 하지 말 것")
FORBIDDEN_NAMES = frozenset({"bugs.md"})
# 숨김 디렉토리지만 들어가서 찾는 곳
ALLOWED_HIDDEN_DIRS = frozenset({".kiro"})


class DocInfo(BaseModel):
    """탐지된 문서 하나."""

    path: str  # 프로젝트 루트 기준 POSIX 경로
    kind: DocKind
    rank: int


class Requirement(BaseModel):
    """요구사항 문서에서 뽑은 요구사항 하나."""

    id: str  # "R3.2", "REQ-12", 또는 헤더 경로 "docs/requirements.md#할인-규칙"
    text: str
    source: str  # 문서 경로
    line: int  # 1부터 시작
    is_ears: bool


# ---------------------------------------------------------------------------
# 문서 탐지 (R3.6)
# ---------------------------------------------------------------------------


def classify(rel_path: str) -> DocKind | None:
    """프로젝트 루트 기준 경로로 문서 종류를 정한다. 근거 후보가 아니면 None."""
    parts = rel_path.split("/")
    name = parts[-1]
    lower = name.lower()
    top = parts[0] if len(parts) > 1 else ""

    if not lower.endswith(".md") or lower in FORBIDDEN_NAMES:
        return None
    if (
        lower == "requirements.md"
        or name.startswith("SPEC")
        or (top == "docs" and lower.startswith("requirements"))
        or (parts[:2] == [".kiro", "specs"] and lower == "requirements.md")
    ):
        return "requirements"
    if lower == "design.md" or (top == "docs" and lower.startswith("design")):
        return "design"
    if lower in ("claude.md", "agents.md") or top == "prompts":
        return "agent_instructions"
    if lower.startswith("readme"):
        return "readme"
    if top == "docs":
        return "docs"
    return None


def discover(root: str | Path, use_requirement_docs: bool = True) -> list[DocInfo]:
    """프로젝트의 근거 문서를 순위, 경로 순으로 돌려준다.

    `use_requirement_docs=False`면 requirements 종류를 뺀다 (비교 실험, design §19).
    """
    root_path = Path(root).resolve()
    docs: list[DocInfo] = []
    for path in _iter_markdown(root_path):
        rel = path.relative_to(root_path).as_posix()
        kind = classify(rel)
        if kind is None or (kind == "requirements" and not use_requirement_docs):
            continue
        docs.append(DocInfo(path=rel, kind=kind, rank=RANK[kind]))
    return sorted(docs, key=lambda d: (d.rank, d.path))


def _iter_markdown(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() != ".md":
            continue
        # 심볼릭 링크는 따라가지 않는다. `.md` 이름으로 구현 소스나 루트 밖을 가리킬 수 있다
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            continue
        rel_dirs = path.relative_to(root).parts[:-1]
        if any(_is_excluded_dir(root, rel_dirs[: i + 1]) for i in range(len(rel_dirs))):
            continue
        yield path


def _is_excluded_dir(root: Path, rel_parts: tuple[str, ...]) -> bool:
    name = rel_parts[-1]
    if name in ALLOWED_HIDDEN_DIRS and len(rel_parts) == 1:
        return False
    if name.startswith(".") or name in EXCLUDED_DIRS:
        return True
    return (root.joinpath(*rel_parts) / "pyvenv.cfg").exists()


# ---------------------------------------------------------------------------
# 요구사항 ID 추출 (design §2.1)
# ---------------------------------------------------------------------------

_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
# 줄 앞의 목록 기호, 헤더 기호, 굵게/기울임 표시
_LEADING_MARKUP = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+)?(?:\*\*|__|\*|_)?")
_EARS = re.compile(r"\bSHALL\b")


def compile_id_pattern(patterns: Sequence[str]) -> re.Pattern[str]:
    """요구사항 ID 패턴 목록을 하나의 정규식으로 묶는다. ID 뒤에 글자가 붙으면 맞지 않는다."""
    joined = "|".join(f"(?:{p})" for p in patterns)
    return re.compile(rf"(?:{joined})(?!\w)")


def extract_requirements(
    text: str, source: str, patterns: Sequence[str] = DEFAULT_REQ_ID_PATTERNS
) -> list[Requirement]:
    """문서 하나에서 요구사항을 뽑는다. 패턴 ID가 없으면 헤더 경로를 ID로 쓴다."""
    id_re = compile_id_pattern(patterns)
    lines = _strip_code_blocks(text.splitlines())
    found = _extract_pattern_ids(lines, source, id_re)
    if found:
        return found
    return _extract_header_paths(lines, source)


def _strip_code_blocks(lines: list[str]) -> list[str]:
    """코드 블록 안의 줄을 빈 줄로 바꾼다. 줄 번호는 그대로 둔다."""
    out: list[str] = []
    in_fence = False
    for line in lines:
        if _FENCE.match(line):
            in_fence = not in_fence
            out.append("")
        else:
            out.append("" if in_fence else line)
    return out


def _extract_pattern_ids(
    lines: list[str], source: str, id_re: re.Pattern[str]
) -> list[Requirement]:
    found: dict[str, Requirement] = {}
    for i, line in enumerate(lines):
        hit = _table_row_id(line, id_re) or _line_id(line, id_re)
        if hit is None or hit[0] in found:
            continue
        req_id, rest = hit
        if not line.lstrip().startswith("|"):
            rest = " ".join([rest, *_continuation(lines, i, id_re)]).strip()
        found[req_id] = Requirement(
            id=req_id, text=rest, source=source, line=i + 1, is_ears=bool(_EARS.search(rest))
        )
    return list(found.values())


def _line_id(line: str, id_re: re.Pattern[str]) -> tuple[str, str] | None:
    """줄 맨 앞(마크다운 기호 제외)에 ID가 있으면 (ID, 나머지 문장)."""
    body = _LEADING_MARKUP.sub("", line.strip(), count=1)
    match = id_re.match(body)
    if match is None:
        return None
    rest = body[match.end() :]
    rest = re.sub(r"^(?:\*\*|__|\*|_)?[.:)\]]?(?:\*\*|__|\*|_)?\s*", "", rest)
    return match.group(0), _clean(rest)


def _table_row_id(line: str, id_re: re.Pattern[str]) -> tuple[str, str] | None:
    """표 행의 첫 칸이 ID 하나뿐이면 (ID, 나머지 칸)."""
    stripped = line.strip()
    if not stripped.startswith("|"):
        return None
    cells = [c.strip() for c in stripped.strip("|").split("|")]
    first = _clean(cells[0])
    if not first or id_re.fullmatch(first) is None:
        return None
    return first, " | ".join(_clean(c) for c in cells[1:] if c)


def _continuation(lines: list[str], index: int, id_re: re.Pattern[str]) -> list[str]:
    """ID 줄 바로 아래, 더 깊게 들여쓴 줄들(하위 목록). 하위 줄이 다른 ID를 정의하면 멈춘다."""
    base = _indent(lines[index])
    out: list[str] = []
    for line in lines[index + 1 :]:
        if not line.strip() or _indent(line) <= base or _line_id(line, id_re):
            break
        out.append(_clean(_LEADING_MARKUP.sub("", line.strip(), count=1)))
    return out


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _clean(text: str) -> str:
    """굵게 표시를 지우고 공백을 하나로 모은다."""
    text = re.sub(r"\*\*|__", "", text)
    return " ".join(text.split())


def _extract_header_paths(lines: list[str], source: str) -> list[Requirement]:
    found: list[Requirement] = []
    used: dict[str, int] = {}
    heading: tuple[str, int] | None = None  # (앵커, 줄 번호)
    body: list[str] = []

    def flush() -> None:
        text = _clean(" ".join(body))
        if heading is not None and text:
            found.append(
                Requirement(
                    id=f"{source}#{heading[0]}",
                    text=text,
                    source=source,
                    line=heading[1],
                    is_ears=bool(_EARS.search(text)),
                )
            )

    for i, line in enumerate(lines):
        match = _HEADING.match(line.strip())
        if match is None:
            if line.strip():
                body.append(_LEADING_MARKUP.sub("", line.strip(), count=1))
            continue
        flush()
        heading = (_unique(slugify(match.group(2)), used), i + 1)
        body = []
    flush()
    return found


def slugify(heading: str) -> str:
    """GitHub 방식 헤더 앵커. 소문자, 공백은 `-`, 글자·숫자·`-`·`_` 외 제거."""
    text = _clean(heading).lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _unique(slug: str, used: dict[str, int]) -> str:
    count = used.get(slug, 0)
    used[slug] = count + 1
    return slug if count == 0 else f"{slug}-{count}"


# ---------------------------------------------------------------------------
# 색인
# ---------------------------------------------------------------------------


class DocsIndex:
    """탐지한 문서와 그 내용, 요구사항 목록."""

    def __init__(self, docs: Iterable[DocInfo], contents: dict[str, str]) -> None:
        self.docs: list[DocInfo] = list(docs)
        self.contents: dict[str, str] = contents
        self.requirements: list[Requirement] = []

    @classmethod
    def build(
        cls,
        root: str | Path,
        use_requirement_docs: bool = True,
        patterns: Sequence[str] = DEFAULT_REQ_ID_PATTERNS,
    ) -> DocsIndex:
        """프로젝트를 탐지하고 문서를 읽어 요구사항을 추출한다."""
        root_path = Path(root).resolve()
        docs = discover(root_path, use_requirement_docs)
        contents = {d.path: _read_text(root_path / d.path) for d in docs}
        index = cls(docs, contents)
        for doc in docs:
            if doc.kind == "requirements":
                index.requirements.extend(
                    extract_requirements(contents[doc.path], doc.path, patterns)
                )
        return index

    def get(self, path: str) -> DocInfo | None:
        """탐지된 문서 정보. 탐지 목록에 없는 경로면 None."""
        return next((d for d in self.docs if d.path == path), None)

    def read(self, path: str) -> str | None:
        """탐지된 문서의 내용. 탐지 목록에 없는 경로(구현 소스 포함)는 None."""
        return self.contents.get(path)

    def requirement_ids(self) -> set[str]:
        """`req_ref` 검증용 요구사항 ID 집합 (R3.7)."""
        return {r.id for r in self.requirements}

    def has_requirement_docs(self) -> bool:
        """요구사항 문서가 하나라도 있는지. 없으면 순위 3~5만으로 동작한다 (R3.10)."""
        return any(d.kind == "requirements" for d in self.docs)

    def summary(self) -> dict[str, object]:
        """`docs_discovered` 이벤트 데이터 (design §13)."""
        return {
            "docs": [d.model_dump() for d in self.docs],
            "requirement_count": len(self.requirements),
        }


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace")
