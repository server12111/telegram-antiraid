from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DATA_DIR = "/app/data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_ignore_empty=True
    )

    bot_token: SecretStr | None = None
    api_id: int | None = Field(default=None, gt=0)
    api_hash: SecretStr | None = None
    service_admin_ids: set[int] = set()
    join_windows: tuple[int, ...] = (10, 30, 60, 300, 900, 3600, 86400)
    retention_days: int = Field(default=90, ge=35, le=365)
    blocked_domains: set[str] = set()
    photo_samples_per_page: int = Field(default=0, ge=0, le=12)

    @field_validator("join_windows")
    @classmethod
    def validate_windows(cls, values: tuple[int, ...]) -> tuple[int, ...]:
        if not values or any(not 10 <= value <= 86400 for value in values):
            raise ValueError(
                "JOIN_WINDOWS must contain windows between 10 and 86400 seconds"
            )
        return tuple(sorted(set(values)))

    @field_validator("blocked_domains")
    @classmethod
    def normalize_domains(cls, domains: set[str]) -> set[str]:
        result = {
            value.strip().lower().rstrip(".").encode("idna").decode("ascii")
            for value in domains
        }
        if any("." not in value or any(c in value for c in "/: @") for value in result):
            raise ValueError("BLOCKED_DOMAINS must contain hostnames")
        return result

    @property
    def data_dir(self) -> Path:
        return Path(DATA_DIR)

    @property
    def database_path(self) -> Path:
        return self.data_dir / "antiraid.sqlite3"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"

    def prepare_data_dir(self) -> None:
        if not self.data_dir.is_absolute():
            raise ValueError(
                "Для хранения в /app/data запустите AntiRaid в Linux-контейнере."
            )
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.reports_dir.mkdir(mode=0o700, exist_ok=True)
        self.sessions_dir.mkdir(mode=0o700, exist_ok=True)
