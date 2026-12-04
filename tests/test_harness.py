"""저장소 설정 테스트. 훅과 spec-reviewer가 실행하고 검토할 첫 대상이기도 하다.

N6 중 "키를 커밋하지 않음"만 다룬다. 샌드박스에서 키를 제거하는 부분은 tasks 2.1에서 검증한다.
"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.req("N6")
def test_env_file_is_ignored_and_example_has_no_key() -> None:
    """API 키가 든 .env는 커밋 대상이 아니고, .env.example의 키 값은 비어 있다."""
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in ignored

    example = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    key_lines = [line for line in example if line.startswith("GEMINI_API_KEY=")]
    assert len(key_lines) == 1
    value = key_lines[0].split("=", 1)[1].split("#", 1)[0].strip()
    assert value == ""
