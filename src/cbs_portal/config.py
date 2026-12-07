"""Application settings, read from environment variables (prefix CBS_) or a local .env file."""

from functools import lru_cache

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CBS_", env_file=".env", extra="ignore")

    env: str = "local"
    database_url: str = "postgresql+psycopg://cbs:cbs_local_password@localhost:5432/cbs_portal"
    session_secret: SecretStr = SecretStr("local-only-change-me")
    # Session cookie sent over HTTPS only. Unset: on for any env other than local/test.
    # Set to false to log in over plain HTTP (LAN or Tailscale address without HTTPS).
    cookie_secure: bool | None = None

    @field_validator("cookie_secure", mode="before")
    @classmethod
    def _blank_means_unset(cls, value: object) -> object:
        # docker-compose passes an empty string when the variable is not set in .env.
        return None if value == "" else value

    # Envelope key for bank account numbers: 32 random bytes, base64-encoded.
    # Generate one with: python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"
    bank_data_key: SecretStr | None = None
    bank_data_key_id: str = "local-1"

    # Attachments: local disk for now (an S3 bucket later). Relative paths resolve from the working folder.
    storage_dir: str = "var/storage"
    attachment_max_bytes: int = 10 * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()
