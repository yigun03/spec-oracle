"""설정 로드. `.env`와 환경변수를 읽어 검증된 `Settings`로 만든다 (N4, N7, design §16)."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

AgentName = Literal["spec", "test", "judge", "single"]

DEFAULT_REQ_ID_PATTERNS = [r"R\d+(\.\d+)*", r"REQ-\d+", r"FR-\d+"]


class Settings(BaseSettings):
    """SpecOracle 설정. 필드 이름 옆의 별칭이 `.env`의 키다."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # `SO_LLM_RPM=`처럼 빈 값이면 기본값을 쓴다
        extra="ignore",
        populate_by_name=True,
    )

    # LLM
    gemini_api_key: SecretStr | None = Field(None, validation_alias="GEMINI_API_KEY")
    llm_provider: Literal["gemini", "scripted", "ollama"] = Field(
        "gemini", validation_alias="SO_LLM_PROVIDER"
    )
    gemini_model: str | None = Field(None, validation_alias="GEMINI_MODEL")
    model_spec: str | None = Field(None, validation_alias="SO_MODEL_SPEC")
    model_test: str | None = Field(None, validation_alias="SO_MODEL_TEST")
    model_judge: str | None = Field(None, validation_alias="SO_MODEL_JUDGE")

    # 실행 방식
    mode: Literal["split", "single"] = Field("split", validation_alias="SO_MODE")
    use_requirement_docs: bool = Field(True, validation_alias="SO_USE_REQUIREMENT_DOCS")
    req_id_patterns: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_REQ_ID_PATTERNS),
        validation_alias="SO_REQ_ID_PATTERNS",
    )

    # 종료 조건과 예산 (R14)
    target_line_coverage: float = Field(
        0.80, ge=0, le=1, validation_alias="SO_TARGET_LINE_COVERAGE"
    )
    max_iter_spec_per_module: int = Field(8, gt=0, validation_alias="SO_MAX_ITER_SPEC_PER_MODULE")
    max_iter_test: int = Field(40, gt=0, validation_alias="SO_MAX_ITER_TEST")
    max_iter_judge: int = Field(6, gt=0, validation_alias="SO_MAX_ITER_JUDGE")
    max_tokens_budget: int = Field(2_000_000, gt=0, validation_alias="SO_MAX_TOKENS_BUDGET")
    no_progress_limit: int = Field(5, gt=0, validation_alias="SO_NO_PROGRESS_LIMIT")

    # 타임아웃과 테스트 실행 (R13.2)
    test_timeout_sec: int = Field(120, gt=0, validation_alias="SO_TEST_TIMEOUT_SEC")
    mutant_timeout_sec: int = Field(30, gt=0, validation_alias="SO_MUTANT_TIMEOUT_SEC")
    max_mutants: int = Field(60, gt=0, validation_alias="SO_MAX_MUTANTS")
    hypothesis_max_examples: int = Field(200, gt=0, validation_alias="SO_HYPOTHESIS_MAX_EXAMPLES")
    hypothesis_seed: int | None = Field(None, validation_alias="SO_HYPOTHESIS_SEED")

    # 무료 등급 한도 (N7). 비어 있으면 제한하지 않는다
    llm_rpm: int | None = Field(None, gt=0, validation_alias="SO_LLM_RPM")
    llm_daily_request_limit: int | None = Field(
        None, gt=0, validation_alias="SO_LLM_DAILY_REQUEST_LIMIT"
    )
    llm_cache: bool = Field(False, validation_alias="SO_LLM_CACHE")

    # 검증 기준 (design §2, §8)
    leak_min_line_chars: int = Field(20, gt=0, validation_alias="SO_LEAK_MIN_LINE_CHARS")
    min_quote_chars: int = Field(8, gt=0, validation_alias="SO_MIN_QUOTE_CHARS")

    @field_validator("req_id_patterns", mode="before")
    @classmethod
    def _split_patterns(cls, value: object) -> object:
        """쉼표로 구분된 문자열을 패턴 목록으로 나눈다. 패턴 안에는 쉼표를 쓸 수 없다."""
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    def model_for(self, agent: AgentName) -> str | None:
        """역할에 쓸 모델 이름. 역할별 override가 없으면 `GEMINI_MODEL`을 쓴다."""
        override = {
            "spec": self.model_spec,
            "test": self.model_test,
            "judge": self.model_judge,
        }.get(agent)
        return override or self.gemini_model


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    """`.env`와 환경변수에서 설정을 읽는다. 환경변수가 `.env`보다 우선한다."""
    return Settings(_env_file=env_file)
