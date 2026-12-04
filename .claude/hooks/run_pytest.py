"""PostToolUse 훅: .py 파일이 수정되면 pytest를 실행하고, 실패하면 결과를 Claude에게 돌려준다."""

import json
import os
import subprocess
import sys
from pathlib import Path

TIMEOUT_SEC = 120
TAIL_LINES = 40
EXIT_FEEDBACK = 2  # PostToolUse에서 exit 2는 stderr를 Claude에게 보여준다
PYTEST_OK = 0
PYTEST_NO_TESTS = 5


def project_root() -> Path:
    """프로젝트 루트. 환경변수가 없으면 이 파일 위치로 계산한다."""
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    return Path(env).resolve() if env else Path(__file__).resolve().parents[2]


def is_target(file_path: str, root: Path) -> bool:
    """프로젝트 안의 .py 파일인지 판단한다."""
    if not file_path.lower().endswith(".py"):
        return False
    return (root / file_path).resolve().is_relative_to(root)


def find_python(root: Path) -> str:
    """가상환경의 python을 우선 쓰고, 없으면 현재 python을 쓴다."""
    for venv in (".venv", "venv"):
        for rel in ("Scripts/python.exe", "bin/python"):
            candidate = root / venv / rel
            if candidate.exists():
                return str(candidate)
    return sys.executable


def report(message: str) -> int:
    """stderr로 메시지를 내보내고 피드백용 종료 코드를 돌려준다."""
    sys.stderr.buffer.write((message + "\n").encode("utf-8", "replace"))
    return EXIT_FEEDBACK


def main() -> int:
    """훅 입력을 읽어 대상이면 pytest를 실행한다."""
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        file_path = payload["tool_input"]["file_path"]
    except (ValueError, KeyError, TypeError) as exc:
        return report(f"[run_pytest] 훅 입력을 읽지 못해 테스트를 실행하지 않았다: {exc!r}")

    root = project_root()
    if not is_target(file_path, root):
        return 0

    try:
        result = subprocess.run(
            [find_python(root), "-m", "pytest", "-q", "-x", "-m", "not live"],
            cwd=root,
            env={**os.environ, "PYTHONUTF8": "1"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return report(f"[run_pytest] pytest가 {TIMEOUT_SEC}초 안에 끝나지 않았다.")

    if result.returncode in (PYTEST_OK, PYTEST_NO_TESTS):
        return 0

    tail = "\n".join(result.stdout.splitlines()[-TAIL_LINES:])
    return report(
        f"[run_pytest] pytest 실패 (exit {result.returncode}). "
        f"다음 작업으로 넘어가기 전에 고친다.\n{tail}"
    )


if __name__ == "__main__":
    sys.exit(main())
