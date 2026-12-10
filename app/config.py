import json
import os
from datetime import datetime
from errno import EROFS
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DATA_DIR = "/app/data"
TelegramUserId = Annotated[int, Field(strict=True, gt=0, lt=2**52)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_ignore_empty=True
    )

    bot_token: SecretStr | None = None
    api_id: int | None = Field(default=None, gt=0)
    api_hash: SecretStr | None = None
    operator_account_id: int | None = Field(default=None, gt=0, lt=2**52)
    operator_channel_id: int | None = Field(default=None, lt=0)
    operator_audit_start: datetime | None = None
    operator_audit_end: datetime | None = None
    service_admin_ids: Annotated[set[TelegramUserId], NoDecode] = Field(
        default_factory=set
    )
    join_windows: tuple[int, ...] = (10, 30, 60, 300, 900, 3600, 86400)
    retention_days: int = Field(default=90, ge=35, le=365)
    blocked_domains: set[str] = set()
    photo_samples_per_page: int = Field(default=0, ge=0, le=12)

    @field_validator("service_admin_ids", mode="before")
    @classmethod
    def parse_service_admin_ids(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                value = json.loads(text)
            else:
                value = text.replace(",", " ").split()
        if type(value) is int:
            return [value]
        if isinstance(value, (list, tuple, set, frozenset)):
            return [
                int(item)
                if isinstance(item, str) and item.isascii() and item.isdecimal()
                else item
                for item in value
            ]
        return value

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
                "Для хранения в /app/data запустите AntiRaid на Linux."
            )
        for directory in (self.data_dir, self.reports_dir, self.sessions_dir):
            try:
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not os.access(directory, os.W_OK | os.X_OK):
                    raise PermissionError
            except OSError as issue:
                if isinstance(issue, PermissionError) or issue.errno == EROFS:
                    user = "пользователю процесса AntiRaid"
                    if hasattr(os, "geteuid"):
                        user += f" (UID:GID {os.geteuid()}:{os.getegid()})"
                    raise ValueError(
                        f"Нет доступа на запись в {directory}. "
                        f"Дайте {user} право записи в этот каталог."
                    ) from None
                raise
