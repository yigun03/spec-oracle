"""샌드박스: 복사·제외 규칙, 원본 해시, 격리 실행, venv 설치 계획 (tasks 2.1, design §15)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from agent.sandbox import (
    KILL_GRACE_SEC,
    MAX_OUTPUT_BYTES,
    RunResult,
    Sandbox,
    SandboxError,
    collect_files,
    new_run_id,
)

PY = sys.executable


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """복사 제외 대상이 골고루 섞인 대상 프로젝트."""
    root = tmp_path / "target"
    files = {
        "pkg/__init__.py": "",
        "pkg/core.py": "def add(a, b):\n    return a + b\n",
        "README.md": "# target\n",
        "docs/requirements.md": "R1 덧셈\n",
        ".env.example": "GEMINI_API_KEY=\n",
        "requirements.txt": "",
        # 제외 대상
        "BUGS.md": "정답지\n",
        "docs/BUGS.md": "깊은 곳의 정답지\n",
        "sub/Bugs.MD": "대소문자가 다른 정답지\n",
        ".envrc": "export GEMINI_API_KEY=secret\n",
        "vendor/.git": "gitdir: /원본/.git/worktrees/x\n",
        "vendor/lib.py": "",
        ".env": "GEMINI_API_KEY=secret\n",
        ".env.local": "TOKEN=secret\n",
        ".git/HEAD": "ref: refs/heads/main\n",
        "runs/old/events.jsonl": "{}\n",
        "pkg/__pycache__/core.cpython-312.pyc": "x",
        ".pytest_cache/v": "x",
        "pkg.egg-info/PKG-INFO": "x",
        "myenv/pyvenv.cfg": "home = /usr\n",
        "myenv/lib/site.py": "x",
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("밖의 비밀\n", encoding="utf-8")
    (root / "link_file.txt").symlink_to(outside)
    (root / "link_dir").symlink_to(tmp_path)
    return root


@pytest.fixture
def sandbox(project: Path, tmp_path: Path) -> Sandbox:
    return Sandbox.create(project, tmp_path / "runs", "run1")


def _rel_files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


# ---- 복사 (R1.1) ----


@pytest.mark.req("R1.1")
def test_copies_only_allowed_files(sandbox: Sandbox) -> None:
    assert _rel_files(sandbox.workspace) == {
        "pkg/__init__.py",
        "pkg/core.py",
        "README.md",
        "docs/requirements.md",
        ".env.example",
        "requirements.txt",
        "vendor/lib.py",
    }
    assert (sandbox.workspace / "pkg/core.py").read_text() == "def add(a, b):\n    return a + b\n"


@pytest.mark.req("R1.1")
def test_excluded_paths_are_recorded(sandbox: Sandbox) -> None:
    excluded = {p.as_posix() for p in sandbox.excluded}
    for rel in [
        "BUGS.md",
        "docs/BUGS.md",
        "sub/Bugs.MD",
        ".envrc",
        "vendor/.git",
        ".env",
        ".env.local",
        ".git",
        "runs",
        "pkg/__pycache__",
        ".pytest_cache",
        "pkg.egg-info",
        "myenv",
        "link_file.txt",
        "link_dir",
    ]:
        assert rel in excluded, rel


@pytest.mark.req("R1.1")
def test_bugs_md_and_secrets_never_reach_workspace(sandbox: Sandbox) -> None:
    contents = "".join(p.read_text(errors="replace") for p in sandbox.workspace.rglob("*.*"))
    contents += "".join(p.read_text(errors="replace") for p in sandbox.workspace.rglob(".*"))
    assert "정답지" not in contents
    assert "secret" not in contents
    assert "밖의 비밀" not in contents
    assert not (sandbox.workspace / ".git").exists()


@pytest.mark.req("R1.1")
def test_original_is_untouched_by_copy(project: Path, tmp_path: Path) -> None:
    before = {rel: (project / rel).read_bytes() for rel in _rel_files(project)}
    sb = Sandbox.create(project, tmp_path / "runs", "r")
    (sb.workspace / "pkg/core.py").write_text("수정\n")
    after = {rel: (project / rel).read_bytes() for rel in _rel_files(project)}
    assert before == after


def test_create_rejects_missing_source(tmp_path: Path) -> None:
    with pytest.raises(SandboxError):
        Sandbox.create(tmp_path / "nope", tmp_path / "runs", "r")


def test_create_rejects_existing_run_dir(project: Path, tmp_path: Path) -> None:
    Sandbox.create(project, tmp_path / "runs", "r")
    with pytest.raises(SandboxError):
        Sandbox.create(project, tmp_path / "runs", "r")


def test_run_dir_inside_target_only_under_excluded_folder(project: Path) -> None:
    with pytest.raises(SandboxError):
        Sandbox.create(project, project / "out", "r")
    sb = Sandbox.create(project, project / "runs", "r")
    assert "runs/r/workspace/pkg/core.py" not in _rel_files(sb.workspace)
    assert sb.verify_original().unchanged


def test_new_run_id_format() -> None:
    run_id = new_run_id(datetime(2026, 12, 1, 15, 30, 12))
    assert re.fullmatch(r"20261201-153012-[0-9a-f]{4}", run_id)
    assert new_run_id() != new_run_id()


def test_collect_files_is_sorted_and_relative(project: Path) -> None:
    files, _ = collect_files(project)
    assert files == sorted(files)
    assert all(not p.is_absolute() for p in files)


# ---- 원본 해시 (R13.1) ----


@pytest.mark.req("R13.1")
def test_hashes_file_lists_copied_files(sandbox: Sandbox) -> None:
    data = json.loads(sandbox.hashes_path.read_text())
    assert set(data["files"]) == _rel_files(sandbox.workspace)
    assert all(re.fullmatch(r"[0-9a-f]{64}", h) for h in data["files"].values())


@pytest.mark.req("R13.1")
def test_verify_original_detects_changes(sandbox: Sandbox, project: Path) -> None:
    assert sandbox.verify_original().unchanged
    (project / "pkg/core.py").write_text("def add(a, b):\n    return a - b\n")
    (project / "README.md").unlink()
    (project / "pkg/new.py").write_text("x = 1\n")
    check = sandbox.verify_original()
    assert check.changed == ["pkg/core.py"]
    assert check.missing == ["README.md"]
    assert check.added == ["pkg/new.py"]
    assert not check.unchanged


@pytest.mark.req("R13.1")
def test_verify_original_ignores_workspace_and_excluded(sandbox: Sandbox, project: Path) -> None:
    (sandbox.workspace / "pkg/core.py").write_text("뮤턴트\n")
    (sandbox.workspace / "tests").mkdir()
    (sandbox.workspace / "tests/test_x.py").write_text("")
    (project / "pkg/__pycache__/new.pyc").write_text("x")
    (project / "BUGS.md").write_text("바뀐 정답지\n")
    assert sandbox.verify_original().unchanged


# ---- 실행 (R13.1, R13.2) ----


@pytest.mark.req("R13.1")
def test_run_uses_workspace_as_cwd(sandbox: Sandbox) -> None:
    result = sandbox.run([PY, "-c", "import os; print(os.getcwd())"], timeout=30)
    assert result.ok, result
    assert Path(result.stdout.strip()).resolve() == sandbox.workspace.resolve()


@pytest.mark.req("R13.1")
def test_run_rejects_cwd_outside_workspace(sandbox: Sandbox) -> None:
    result = sandbox.run([PY, "-c", "print(1)"], timeout=30, cwd="..")
    assert result.returncode is None
    assert "워크스페이스 밖" in (result.error or "")


@pytest.mark.req("R13.1")
def test_run_allows_subdirectory_cwd(sandbox: Sandbox) -> None:
    result = sandbox.run([PY, "-c", "import os; print(os.getcwd())"], timeout=30, cwd="pkg")
    assert Path(result.stdout.strip()).resolve() == (sandbox.workspace / "pkg").resolve()


@pytest.mark.req("R13.1")
def test_run_strips_secrets_from_environment(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "real-key")
    monkeypatch.setenv("SOME_OTHER_TOKEN", "tok")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    code = "import json, os; print(json.dumps(dict(os.environ)))"
    env = json.loads(sandbox.run([PY, "-c", code], timeout=30).stdout)
    assert "GEMINI_API_KEY" not in env
    assert "SOME_OTHER_TOKEN" not in env
    assert env["LC_ALL"] == "C.UTF-8"
    assert env["VIRTUAL_ENV"] == str(sandbox.venv_dir)
    assert env["PATH"].startswith(str(sandbox.python.parent))


@pytest.mark.req("R13.2")
def test_run_times_out(sandbox: Sandbox) -> None:
    started = time.monotonic()
    result = sandbox.run([PY, "-c", "import time; time.sleep(30)"], timeout=0.5)
    assert result.timed_out
    assert result.returncode is None
    assert not result.ok
    assert time.monotonic() - started < 10


@pytest.mark.req("R13.2")
def test_timeout_kills_whole_process_group(sandbox: Sandbox, tmp_path: Path) -> None:
    marker = tmp_path / "grandchild_survived"
    grandchild = f"import time; time.sleep(1.5); open({str(marker)!r}, 'w').close()"
    parent = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); time.sleep(30)"
    )
    result = sandbox.run([PY, "-c", parent], timeout=0.5)
    assert result.timed_out
    time.sleep(2.5)
    assert not marker.exists()


@pytest.mark.req("R13.2")
def test_timeout_returns_even_if_escaped_child_holds_pipes(sandbox: Sandbox) -> None:
    # 손자가 새 세션으로 빠져나가 stdout을 물고 있어도 run()은 유한 시간 안에 돌아와야 한다.
    escaped = "import time; time.sleep(8)"
    parent = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {escaped!r}], start_new_session=True); "
        "time.sleep(30)"
    )
    started = time.monotonic()
    result = sandbox.run([PY, "-c", parent], timeout=0.5)
    assert result.timed_out
    assert time.monotonic() - started < 0.5 + KILL_GRACE_SEC + 2


@pytest.mark.req("R13.1")
@pytest.mark.skipif(shutil.which("git") is None, reason="git이 없다")
def test_git_cannot_climb_to_parent_repository(project: Path, tmp_path: Path) -> None:
    # 런 디렉토리가 다른 git 저장소(예: SpecOracle 자신) 안에 있어도 그 이력을 읽지 못한다.
    outer = tmp_path / "outer_repo"
    outer.mkdir()
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    sb = Sandbox.create(project, outer / "runs", "r")
    result = sb.run(["git", "rev-parse", "--git-dir"], timeout=30)
    assert result.returncode != 0
    assert "not a git repository" in result.stderr


@pytest.mark.req("R13.2")
@pytest.mark.parametrize("timeout", [0, -1])
def test_run_requires_positive_timeout(sandbox: Sandbox, timeout: float) -> None:
    result = sandbox.run([PY, "-c", "print(1)"], timeout=timeout)
    assert result.returncode is None
    assert result.error


def test_run_reports_failures_without_raising(sandbox: Sandbox) -> None:
    missing = sandbox.run(["definitely-not-a-command-xyz"], timeout=5)
    assert missing.returncode is None and "실행하지 못했다" in (missing.error or "")
    empty = sandbox.run([], timeout=5)
    assert empty.error
    failed = sandbox.run([PY, "-c", "import sys; print('bad', file=sys.stderr); sys.exit(3)"], 30)
    assert failed.returncode == 3 and not failed.ok
    assert "bad" in failed.stderr


def test_run_keeps_only_output_tail(sandbox: Sandbox) -> None:
    code = "import sys; sys.stdout.write('a' * 1_500_000 + 'END')"
    result = sandbox.run([PY, "-c", code], timeout=30)
    assert len(result.stdout.encode()) <= MAX_OUTPUT_BYTES
    assert result.stdout.endswith("END")


def test_venv_python_on_path_wins(sandbox: Sandbox) -> None:
    created = sandbox.run([PY, "-m", "venv", "--without-pip", sandbox.venv_dir], timeout=120)
    assert created.ok, created
    assert sandbox.python.is_file()
    result = sandbox.run(["python", "-c", "import sys; print(sys.prefix)"], timeout=30)
    assert Path(result.stdout.strip()).resolve() == sandbox.venv_dir.resolve()


# ---- venv와 설치 (R1.2, R1.3) ----


def _plan_names(sb: Sandbox) -> list[str]:
    return [name for name, _ in sb.install_plan()]


@pytest.mark.req("R1.2")
def test_install_plan_detects_dependency_files(sandbox: Sandbox) -> None:
    assert _plan_names(sandbox) == ["requirements", "test_tools"]
    (sandbox.workspace / "pyproject.toml").write_text("[project]\nname='t'\n")
    assert _plan_names(sandbox) == ["requirements", "project", "test_tools"]
    (sandbox.workspace / "requirements.txt").unlink()
    (sandbox.workspace / "pyproject.toml").unlink()
    assert _plan_names(sandbox) == ["test_tools"]
    (sandbox.workspace / "setup.py").write_text("")
    assert _plan_names(sandbox) == ["project", "test_tools"]


@pytest.mark.req("R1.2")
def test_install_plan_skips_tool_only_pyproject(sandbox: Sandbox) -> None:
    (sandbox.workspace / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    assert "project" not in _plan_names(sandbox)
    (sandbox.workspace / "pyproject.toml").write_text("[build-system]\nrequires = []\n")
    assert "project" in _plan_names(sandbox)
    (sandbox.workspace / "pyproject.toml").write_text("이건 toml이 아니다 [[")
    assert "project" in _plan_names(sandbox)  # 판단할 수 없으면 설치를 시도한다


@pytest.mark.req("R1.2")
def test_install_plan_uses_venv_pip_and_test_tools(sandbox: Sandbox) -> None:
    plan = dict(sandbox.install_plan())
    assert plan["requirements"][:4] == [str(sandbox.python), "-m", "pip", "install"]
    assert plan["requirements"][-2:] == ["-r", "requirements.txt"]
    assert plan["test_tools"][-3:] == ["pytest", "hypothesis", "coverage"]
    (sandbox.workspace / "pyproject.toml").write_text("[project]\nname = 't'\n")
    assert dict(sandbox.install_plan())["project"][-2:] == ["-e", "."]


class _FakeRun:
    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[list[str], float]] = []
        self.fail_on = fail_on

    def __call__(self, cmd: list[str], timeout: float, cwd: object = None) -> RunResult:
        args = [str(c) for c in cmd]
        self.calls.append((args, timeout))
        if self.fail_on and self.fail_on in args:
            return RunResult(cmd=args, returncode=1, stderr="ERROR: No matching distribution")
        return RunResult(cmd=args, returncode=0)


@pytest.mark.req("R1.2")
def test_setup_venv_runs_all_steps_with_timeout(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeRun()
    monkeypatch.setattr(sandbox, "run", fake)
    result = sandbox.setup_venv(timeout=42)
    assert result.ok
    assert [c[0][1:3] for c in fake.calls][0] == ["-m", "venv"]
    assert len(fake.calls) == 3  # venv, requirements, test_tools
    assert all(timeout == 42 for _, timeout in fake.calls)


@pytest.mark.req("R1.3")
def test_setup_venv_stops_and_reports_failure(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeRun(fail_on="requirements.txt")
    monkeypatch.setattr(sandbox, "run", fake)
    result = sandbox.setup_venv()
    assert not result.ok
    assert result.failed_step == "requirements"
    assert "No matching distribution" in result.message
    assert "requirements.txt" in result.message
    assert len(fake.calls) == 2  # test_tools 단계로 넘어가지 않는다


@pytest.mark.req("R1.3")
def test_setup_venv_reports_venv_creation_failure(sandbox: Sandbox) -> None:
    result = sandbox.setup_venv(base_python="/nonexistent/python")
    assert not result.ok
    assert result.failed_step == "venv"
    assert "실행하지 못했다" in result.message
