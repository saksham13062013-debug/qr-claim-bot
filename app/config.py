from functools import lru_cache
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    bot_token: str = ""
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/qrclaim"
    secret_key: str = "change-me-in-production-32chars-minimum"
    jwt_secret: str = ""
    csrf_secret: str = ""
    owner_telegram_id: int = 0
    admin_username: str = "admin"
    admin_password: str = ""
    log_channel_id: int = 0
    public_base_url: str = ""
    port: int = 8080
    host: str = "0.0.0.0"
    run_bot: bool = True
    upload_dir: str = "uploads"

    @field_validator("database_url")
    @classmethod
    def normalize_db(cls, v: str) -> str:
        if v.startswith("postgres://"):
            return "postgresql+asyncpg://" + v[len("postgres://"):]
        if v.startswith("postgresql://"):
            return "postgresql+asyncpg://" + v[len("postgresql://"):]
        return v

    @property
    def jwt_key(self) -> str:
        return self.jwt_secret or self.secret_key

    @property
    def csrf_key(self) -> str:
        return self.csrf_secret or self.secret_key


@lru_cache
def get_settings() -> Settings:
    return Settings()
