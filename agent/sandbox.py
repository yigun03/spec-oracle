"""작업 디렉토리, 가상환경, subprocess 실행 (tasks 2.1, R1, R13). design §15.

대상 프로젝트는 `runs/{run_id}/workspace/`에 복사해 그 안에서만 실행한다. 원본은 읽기만 하고,
복사할 때 남긴 해시로 끝까지 바뀌지 않았는지 확인한다. 모든 subprocess는 `Sandbox.run()`을 거친다.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

EXCLUDED_DIR_NAMES = frozenset(
    {
        ".git",
        "runs",
        "__pycache__",
        ".pytest_cache",
        ".hypothesis",
        ".mypy_cache",
        ".ruff_cache",
    }
)
# 파일 이름은 대소문자를 무시하고 비교한다 (`bugs.md`, `BUGS.MD`도 뺀다).
EXCLUDED_FILE_NAMES = frozenset({"bugs.md", ".git", ".envrc", ".netrc", ".pypirc"})
ALLOWED_ENV_FILES = frozenset({".env.example"})
GENERATED_DIR = "tests/generated"  # 앞선 런이 만든 테스트. 이번 런의 것과 섞이지 않게 뺀다
TEST_TOOLS = ("pytest", "hypothesis", "coverage")

# 자식 프로세스에 넘기는 환경변수. 여기 없는 변수(API 키 등)는 어떤 이름이든 넘어가지 않는다.
ALLOWED_ENV_VARS = frozenset(
    {"PATH", "HOME", "LANG", "TMPDIR", "TEMP", "TMP", "TZ", "SYSTEMROOT", "COMSPEC", "PATHEXT"}
)
ALLOWED_ENV_PREFIXES = ("LC_",)

MAX_OUTPUT_BYTES = 1_000_000
INSTALL_TIMEOUT_SEC = 600
HASHES_FILE = "original_hashes.json"
KILL_GRACE_SEC = 5  # 그룹을 죽인 뒤 남은 출력을 기다리는 최대 시간


class SandboxError(Exception):
    """샌드박스를 만들 수 없을 때(대상 경로가 없거나 런 디렉토리가 이미 있을 때)."""


class RunResult(BaseModel):
    """subprocess 실행 결과. 실행 자체가 실패하면 `returncode=None`, `error`에 이유가 있다."""

    cmd: list[str]
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_sec: float = 0.0
    error: str | None = None

    @property
    def ok(self) -> bool:
        """정상 종료(종료 코드 0)했는지."""
        return self.returncode == 0 and not self.timed_out and self.error is None


class SetupResult(BaseModel):
    """venv 생성과 의존성 설치 결과. 실패하면 실패한 단계의 실행 결과를 담는다 (R1.3)."""

    ok: bool
    steps: list[RunResult] = []
    failed_step: str | None = None
    message: str = ""


class OriginalCheck(BaseModel):
    """원본 디렉토리가 복사 시점과 같은지 확인한 결과 (R13.1)."""

    changed: list[str] = []
    missing: list[str] = []
    added: list[str] = []

    @property
    def unchanged(self) -> bool:
        """원본이 그대로인지."""
        return not (self.changed or self.missing or self.added)


def new_run_id(now: datetime | None = None) -> str:
    """`20261201-153012-ab12` 형식의 런 ID를 만든다 (design §13)."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{secrets.token_hex(2)}"


def is_excluded(path: Path) -> bool:
    """복사·해시 대상에서 빼야 하는 경로인지. `path`는 실제 파일시스템 경로다."""
    name = path.name
    if path.is_symlink():
        return True
    if path.is_dir():
        return (
            name in EXCLUDED_DIR_NAMES
            or name.endswith(".egg-info")
            or (path / "pyvenv.cfg").is_file()
        )
    lowered = name.lower()
    if lowered in EXCLUDED_FILE_NAMES:
        return True
    return (lowered == ".env" or lowered.startswith(".env.")) and name not in ALLOWED_ENV_FILES


def collect_files(root: Path) -> tuple[list[Path], list[Path]]:
    """`root` 아래 복사할 파일(상대 경로)과 제외한 경로(상대 경로)를 정렬해 돌려준다."""
    files: list[Path] = []
    excluded: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept_dirs = []
        for name in sorted(dirnames):
            rel = (current / name).relative_to(root)
            if is_excluded(current / name) or rel.as_posix() == GENERATED_DIR:
                excluded.append((current / name).relative_to(root))
            else:
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            path = current / name
            if is_excluded(path) or not path.is_file():
                excluded.append(path.relative_to(root))
            else:
                files.append(path.relative_to(root))
    return sorted(files), sorted(excluded)


def file_sha256(path: Path) -> str:
    """파일 내용의 sha256 16진 문자열."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _child_env(venv_dir: Path, run_dir: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in ALLOWED_ENV_VARS or key.startswith(ALLOWED_ENV_PREFIXES)
    }
    env["PATH"] = os.pathsep.join([str(_bin_dir(venv_dir)), env.get("PATH", os.defpath)])
    env["VIRTUAL_ENV"] = str(venv_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # git이 런 디렉토리 위(예: SpecOracle 저장소)의 `.git`을 찾아 올라가지 못하게 한다.
    env["GIT_CEILING_DIRECTORIES"] = str(run_dir)
    return env


def _bin_dir(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts" if os.name == "nt" else "bin")


def _tail(data: bytes | str | None) -> str:
    if not data:
        return ""
    raw = data.encode("utf-8", "replace") if isinstance(data, str) else data
    return raw[-MAX_OUTPUT_BYTES:].decode("utf-8", "replace")


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


class Sandbox:
    """런 하나의 작업 디렉토리. `create()`로 만든다."""

    def __init__(self, run_dir: Path, source: Path, excluded: list[Path] | None = None) -> None:
        self.run_dir = run_dir
        self.source = source
        self.excluded = excluded or []
        self._lock = threading.Lock()
        self._running: set[subprocess.Popen[bytes]] = set()
        self._closed = False

    @property
    def workspace(self) -> Path:
        """대상 복사본. 모든 실행은 여기서 한다."""
        return self.run_dir / "workspace"

    @property
    def venv_dir(self) -> Path:
        """런 전용 가상환경 경로."""
        return self.run_dir / "venv"

    @property
    def python(self) -> Path:
        """venv의 파이썬 실행 파일."""
        return _bin_dir(self.venv_dir) / ("python.exe" if os.name == "nt" else "python")

    @property
    def hashes_path(self) -> Path:
        """원본 해시 파일 경로."""
        return self.run_dir / HASHES_FILE

    @classmethod
    def create(cls, source: str | Path, runs_dir: str | Path, run_id: str) -> Sandbox:
        """대상 프로젝트를 `runs_dir/run_id/workspace`에 복사하고 원본 해시를 기록한다 (R1.1)."""
        src = Path(source).resolve()
        if not src.is_dir():
            raise SandboxError(f"대상 디렉토리가 없다: {source}")
        run_dir = Path(runs_dir).resolve() / run_id
        if run_dir.exists():
            raise SandboxError(f"런 디렉토리가 이미 있다: {run_dir}")
        if run_dir.is_relative_to(src):
            # 대상 안에 둘 수는 있지만 복사·해시에서 빠지는 폴더(`runs/` 등) 아래여야 한다.
            inside = run_dir.relative_to(src).parts[:-1]
            if not any(part in EXCLUDED_DIR_NAMES for part in inside):
                raise SandboxError("런 디렉토리는 대상의 `runs/` 같은 제외 폴더 아래여야 한다")

        files, excluded = collect_files(src)
        workspace = run_dir / "workspace"
        workspace.mkdir(parents=True)
        hashes: dict[str, str] = {}
        for rel in files:
            dest = workspace / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / rel, dest)
            # 복사본을 해시한다: 복사 뒤 원본이 바뀌어도 기록이 워크스페이스 내용과 일치한다.
            hashes[rel.as_posix()] = file_sha256(dest)
        (run_dir / HASHES_FILE).write_text(
            json.dumps({"source": str(src), "files": hashes}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return cls(run_dir, src, excluded)

    def run(
        self,
        cmd: Sequence[str | Path],
        timeout: float,
        cwd: str | Path | None = None,
    ) -> RunResult:
        """워크스페이스에서 명령을 실행한다. 타임아웃이면 프로세스 그룹 전체를 죽인다 (R13.2).

        `cwd`는 워크스페이스 기준 상대 경로이며 워크스페이스 밖이면 실행하지 않는다.
        예외를 던지지 않고 결과를 돌려준다.
        """
        args = [str(part) for part in cmd]
        if timeout is None or timeout <= 0:
            return RunResult(cmd=args, returncode=None, error="타임아웃은 0보다 커야 한다")
        if not args:
            return RunResult(cmd=args, returncode=None, error="실행할 명령이 없다")
        workdir = (self.workspace / cwd).resolve() if cwd else self.workspace.resolve()
        if not workdir.is_relative_to(self.workspace.resolve()):
            return RunResult(cmd=args, returncode=None, error="워크스페이스 밖에서는 실행 불가")

        if self._closed:
            return RunResult(cmd=args, returncode=None, error="런이 중지됐다")

        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                args,
                cwd=workdir,
                env=_child_env(self.venv_dir, self.run_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            return RunResult(
                cmd=args,
                returncode=None,
                error=f"실행하지 못했다: {exc}",
                duration_sec=time.monotonic() - started,
            )

        with self._lock:
            self._running.add(proc)
            if self._closed:  # 시작하는 사이에 중지됐다
                _kill_group(proc)
        try:
            return self._collect(proc, args, timeout, started)
        finally:
            with self._lock:
                self._running.discard(proc)

    def terminate(self) -> None:
        """실행 중인 명령을 모두 죽이고 더는 실행하지 않는다. 다른 스레드에서 불러도 된다."""
        with self._lock:
            self._closed = True
            for proc in self._running:
                _kill_group(proc)

    def _collect(
        self, proc: subprocess.Popen[bytes], args: list[str], timeout: float, started: float
    ) -> RunResult:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            try:
                out, err = proc.communicate(timeout=KILL_GRACE_SEC)
            except subprocess.TimeoutExpired:
                # 그룹을 벗어난 손자가 파이프를 물고 있으면 출력을 포기하고 돌아온다.
                proc.kill()
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
                proc.wait()
                out, err = b"", b""
            return RunResult(
                cmd=args,
                returncode=None,
                stdout=_tail(out),
                stderr=_tail(err),
                timed_out=True,
                duration_sec=time.monotonic() - started,
                error=f"{timeout}초 안에 끝나지 않아 중단했다",
            )
        return RunResult(
            cmd=args,
            returncode=proc.returncode,
            stdout=_tail(out),
            stderr=_tail(err),
            duration_sec=time.monotonic() - started,
        )

    def install_plan(self) -> list[tuple[str, list[str]]]:
        """의존성 설치 단계 목록 `(이름, pip 인자)`. 워크스페이스의 파일을 보고 정한다 (R1.2)."""
        pip = [str(self.python), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
        plan: list[tuple[str, list[str]]] = []
        if (self.workspace / "requirements.txt").is_file():
            plan.append(("requirements", [*pip, "-r", "requirements.txt"]))
        if _is_installable(self.workspace):
            plan.append(("project", [*pip, "-e", "."]))
        plan.append(("test_tools", [*pip, *TEST_TOOLS]))
        return plan

    def setup_venv(
        self,
        timeout: float = INSTALL_TIMEOUT_SEC,
        base_python: str | Path | None = None,
    ) -> SetupResult:
        """런 전용 venv를 만들고 의존성과 테스트 도구를 설치한다. 실패하면 멈추고 이유를 준다."""
        steps: list[RunResult] = []
        create = self.run(
            [str(base_python or sys.executable), "-m", "venv", str(self.venv_dir)], timeout
        )
        steps.append(create)
        if not create.ok:
            return _failed(steps, "venv")
        for name, cmd in self.install_plan():
            result = self.run(cmd, timeout)
            steps.append(result)
            if not result.ok:
                return _failed(steps, name)
        return SetupResult(ok=True, steps=steps, message="설치 완료")

    def verify_original(self) -> OriginalCheck:
        """원본을 다시 해시해 복사 시점과 비교한다 (R13.1)."""
        recorded: dict[str, str] = json.loads(self.hashes_path.read_text(encoding="utf-8"))["files"]
        current_files, _ = collect_files(self.source)
        current = {rel.as_posix() for rel in current_files}
        changed: list[str] = []
        vanished: set[str] = set()
        for rel, digest in recorded.items():
            if rel not in current:
                continue
            try:
                if file_sha256(self.source / rel) != digest:
                    changed.append(rel)
            except OSError:
                vanished.add(rel)
        return OriginalCheck(
            changed=sorted(changed),
            missing=sorted((set(recorded) - current) | vanished),
            added=sorted(current - set(recorded)),
        )


def _is_installable(workspace: Path) -> bool:
    """`pip install -e .`로 설치할 수 있는 프로젝트인지. 도구 설정만 있는 pyproject는 아니다."""
    if (workspace / "setup.py").is_file():
        return True
    pyproject = workspace / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return True  # 판단할 수 없으면 설치를 시도하고, 실패는 설치 단계가 알린다
    return "project" in data or "build-system" in data


def _failed(steps: list[RunResult], name: str) -> SetupResult:
    last = steps[-1]
    detail = last.error or (last.stderr or last.stdout)[-2000:]
    return SetupResult(
        ok=False,
        steps=steps,
        failed_step=name,
        message=f"{name} 단계 실패: {' '.join(last.cmd)}\n{detail}".strip(),
    )
