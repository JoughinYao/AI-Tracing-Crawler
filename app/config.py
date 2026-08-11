from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    openai_base_url: str = "https://new-api.finstep.cn/v1"
    openai_api_key: str = ""
    openai_model: str = "your-enabled-model"

    crawler_port: int = 8001
    crawler_timeout_ms: int = 60_000
    crawler_render_wait_ms: int = 3_000
    crawler_max_items: int = 1
    crawler_proxy_server: str | None = None

    model_config = SettingsConfigDict(
        env_file=ROOT_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
