from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    openai_base_url: str = "https://new-api.finstep.cn/v1"
    openai_api_key: str = ""
    openai_model: str = "your-enabled-model"

    github_token: str | None = None
    github_codex_repo: str = "openai/codex"
    github_pi_agent_repo: str = "earendil-works/pi"
    github_hermes_repo: str = "NousResearch/hermes-agent"
    github_opencode_repo: str = "anomalyco/opencode"

    crawler_port: int = 8001
    crawler_timeout_ms: int = 60_000
    crawler_render_wait_ms: int = 3_000
    crawler_max_items: int = 1
    crawler_source_concurrency: int = 6
    crawler_readme_concurrency: int = 5
    crawler_trending_item_concurrency: int = 4
    crawler_llm_concurrency: int = 4
    crawler_llm_max_retries: int = 2
    crawler_filter_batch_size: int = 8
    crawler_article_concurrency: int = 5
    crawler_proxy_server: str | None = None
    system_backend_url: str | None = None
    system_internal_token: str | None = None

    model_config = SettingsConfigDict(
        env_file=ROOT_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
