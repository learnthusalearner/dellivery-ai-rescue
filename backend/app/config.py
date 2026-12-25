from functools import lru_cache
from typing import List

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Application
    app_name: str = "Dellivery NDR Rescue Pilot"
    app_env: str = Field(default="development", pattern="^(development|test|staging|production)$")
    app_debug: bool = False
    log_level: str = "INFO"
    api_prefix: str = "/api/v1"
    enable_eval_endpoints: bool = False
    frontend_url: str = ""
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Database (SQLite locally; Supabase PostgreSQL on Render)
    database_url: str = "sqlite:///./data/dellivery_ndr.db"
    db_use_null_pool: bool = False

    # Security & PII
    pii_encryption_key: SecretStr = SecretStr("")
    pii_hash_salt: SecretStr = SecretStr("dev-only-change-me-salt")

    # Operations Dashboard Authentication & RBAC (loaded from env only; never stored in DB)
    ops_admin_token: SecretStr = SecretStr("dev-ops-admin-token")
    ops_agent_token: SecretStr = SecretStr("dev-ops-agent-token")
    ops_viewer_token: SecretStr = SecretStr("dev-ops-viewer-token")

    # Scheduling / Timezone
    delivery_timezone: str = "Asia/Kolkata"
    reattempt_max_days_ahead: int = Field(default=3, ge=1, le=7)

    # TMS (loaded from env only; never persisted to DB)
    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: SecretStr = SecretStr("")
    tms_rate_limit_per_min: int = Field(default=28, ge=1, le=30)
    webhook_verify_with_tms: bool = True

    # External AI & Messaging
    llm_provider: str = "none"  # none | openai | gemini
    llm_model: str = "gpt-4o-mini"
    llm_api_key: SecretStr = SecretStr("")
    llm_temperature: float = Field(default=0.0, ge=0.0, le=1.0)
    llm_timeout_seconds: float = Field(default=12.0, ge=1.0, le=60.0)
    nlu_confidence_threshold: float = Field(default=0.70, ge=0.0, le=1.0)
    messaging_provider: str = "simulator"
    # Configurable pricing (leave unset/None if unavailable -> reported as unknown, never 0)
    llm_input_cost_per_1k_inr: float | None = Field(default=None, ge=0.0)
    llm_output_cost_per_1k_inr: float | None = Field(default=None, ge=0.0)
    messaging_cost_per_conversation_inr: float | None = Field(default=None, ge=0.0)
    infra_cost_per_ndr_inr: float | None = Field(default=None, ge=0.0)
    ops_other_cost_per_ndr_inr: float | None = Field(default=None, ge=0.0)
    cost_alert_threshold_inr: float = Field(default=10.00, ge=0.0)

    @field_validator(
        "llm_input_cost_per_1k_inr",
        "llm_output_cost_per_1k_inr",
        "messaging_cost_per_conversation_inr",
        "infra_cost_per_ndr_inr",
        "ops_other_cost_per_ndr_inr",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v):
        if isinstance(v, str) and v.strip() == "":
            return None
        return v

    @field_validator("log_level")
    @classmethod
    def normalize_log_level(cls, v: str) -> str:
        level = v.upper().strip()
        valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if level not in valid:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(valid)}")
        return level

    @property
    def cors_origin_list(self) -> List[str]:
        origins = [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]
        if self.frontend_url and self.frontend_url.strip():
            fe = self.frontend_url.strip().rstrip("/")
            if fe not in origins:
                origins.append(fe)
        return origins


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
