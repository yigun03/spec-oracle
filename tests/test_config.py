"""agent.config 테스트 (N4, N7)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent.config import DEFAULT_REQ_ID_PATTERNS, load_settings

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """개발자 PC의 환경변수가 테스트 결과에 섞이지 않게 지운다."""
    import os

    for key in list(os.environ):
        if key.startswith(("SO_", "GEMINI_")):
            monkeypatch.delenv(key)


@pytest.mark.req("N4")
def test_env_example_loads_with_design_defaults() -> None:
    """.env.example을 그대로 읽으면 design §16의 기본값이 된다."""
    s = load_settings(ROOT / ".env.example")

    assert s.gemini_api_key is None
    assert s.mode == "split"
    assert s.target_line_coverage == 0.80
    assert s.max_iter_test == 40
    assert s.max_iter_spec_per_module == 8
    assert s.test_timeout_sec == 120
    assert s.mutant_timeout_sec == 30
    assert s.leak_min_line_chars == 20
    assert s.min_quote_chars == 8
    assert s.req_id_patterns == DEFAULT_REQ_ID_PATTERNS
    assert s.llm_rpm is None  # 비어 있으면 제한 없음


@pytest.mark.req("N4")
def test_env_file_values_override_defaults(tmp_path: Path) -> None:
    """모드, 목표 커버리지, 예산, 타임아웃을 .env로 바꿀 수 있다."""
    env = tmp_path / ".env"
    env.write_text(
        "SO_MODE=single\n"
        "SO_TARGET_LINE_COVERAGE=0.9\n"
        "SO_MAX_TOKENS_BUDGET=1000\n"
        "SO_TEST_TIMEOUT_SEC=60\n"
        "SO_REQ_ID_PATTERNS=US-\\d+, R\\d+\n",
        encoding="utf-8",
    )
    s = load_settings(env)

    assert s.mode == "single"
    assert s.target_line_coverage == 0.9
    assert s.max_tokens_budget == 1000
    assert s.test_timeout_sec == 60
    assert s.req_id_patterns == [r"US-\d+", r"R\d+"]


@pytest.mark.req("N4")
def test_environment_variable_beats_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("SO_MODE=single\n", encoding="utf-8")
    monkeypatch.setenv("SO_MODE", "split")

    assert load_settings(env).mode == "split"


@pytest.mark.req("N4")
def test_role_model_override_falls_back_to_default(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("GEMINI_MODEL=flash\nSO_MODEL_JUDGE=pro\n", encoding="utf-8")
    s = load_settings(env)

    assert s.model_for("judge") == "pro"
    assert s.model_for("spec") == "flash"
    assert s.model_for("test") == "flash"
    assert s.model_for("single") == "flash"


@pytest.mark.req("N7")
def test_free_tier_limits_are_configurable(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("SO_LLM_RPM=8\nSO_LLM_DAILY_REQUEST_LIMIT=200\n", encoding="utf-8")
    s = load_settings(env)

    assert s.llm_rpm == 8
    assert s.llm_daily_request_limit == 200


@pytest.mark.req("N6")
def test_api_key_is_hidden_when_printed(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("GEMINI_API_KEY=secret-value-123\n", encoding="utf-8")
    s = load_settings(env)

    assert s.gemini_api_key is not None
    assert s.gemini_api_key.get_secret_value() == "secret-value-123"
    assert "secret-value-123" not in repr(s)
    assert "secret-value-123" not in s.model_dump_json()


@pytest.mark.parametrize(
    "line",
    ["SO_MODE=both", "SO_TARGET_LINE_COVERAGE=1.5", "SO_MAX_ITER_TEST=0", "SO_LLM_RPM=-1"],
)
@pytest.mark.req("N4")
def test_invalid_values_are_rejected(tmp_path: Path, line: str) -> None:
    env = tmp_path / ".env"
    env.write_text(line + "\n", encoding="utf-8")

    with pytest.raises(ValidationError):
        load_settings(env)


def test_missing_env_file_uses_defaults(tmp_path: Path) -> None:
    s = load_settings(tmp_path / "does-not-exist.env")

    assert s.mode == "split"
    assert s.gemini_model is None
