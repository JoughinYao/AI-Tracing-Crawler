from collections.abc import Callable

from ..config import Settings
from ..schemas import CrawlItem
from .aihot import SOURCE_NAME as AIHOT_SOURCE_NAME
from .aihot import SOURCE_URL as AIHOT_SOURCE_URL
from .aihot import crawl_latest as aihot_crawl_latest
from .bytedance_seed_blog import SOURCE_NAME as SEED_BLOG_SOURCE_NAME
from .bytedance_seed_blog import SOURCE_URL as SEED_BLOG_SOURCE_URL
from .bytedance_seed_blog import crawl_latest as seed_blog_crawl_latest
from .deepseek_news import SOURCE_NAME as DEEPSEEK_NEWS_SOURCE_NAME
from .deepseek_news import SOURCE_URL as DEEPSEEK_NEWS_SOURCE_URL
from .deepseek_news import crawl_latest as deepseek_news_crawl_latest
from .github_repository import GITHUB_SOURCES, get_github_sources, get_repo_config, list_github_source_configs, make_github_handler
from .github_trending import SOURCE_NAME as TRENDING_SOURCE_NAME
from .github_trending import SOURCE_URL as TRENDING_SOURCE_URL
from .github_trending import crawl_latest as trending_crawl_latest
from .glm_new_releases import SOURCE_NAME as GLM_NEW_RELEASES_SOURCE_NAME
from .glm_new_releases import SOURCE_URL as GLM_NEW_RELEASES_SOURCE_URL
from .glm_new_releases import crawl_latest as glm_new_releases_crawl_latest
from .huggingface_blog import SOURCE_NAME as HUGGINGFACE_BLOG_SOURCE_NAME
from .huggingface_blog import SOURCE_URL as HUGGINGFACE_BLOG_SOURCE_URL
from .huggingface_blog import crawl_latest as huggingface_blog_crawl_latest
from .kimi_blog import SOURCE_NAME as KIMI_BLOG_SOURCE_NAME
from .kimi_blog import SOURCE_URL as KIMI_BLOG_SOURCE_URL
from .kimi_blog import crawl_latest as kimi_blog_crawl_latest
from .minimax_news import SOURCE_NAME as MINIMAX_NEWS_SOURCE_NAME
from .minimax_news import SOURCE_URL as MINIMAX_NEWS_SOURCE_URL
from .minimax_news import crawl_latest as minimax_news_crawl_latest
from .qwen_research import SOURCE_NAME as QWEN_RESEARCH_SOURCE_NAME
from .qwen_research import SOURCE_URL as QWEN_RESEARCH_SOURCE_URL
from .qwen_research import crawl_latest as qwen_research_crawl_latest
from .third_party_articles import get_third_party_sources
from .third_party_articles import list_third_party_source_configs
from .third_party_articles import make_third_party_handler
from .third_party_articles import source_url_for as third_party_source_url_for
from .workbuddy_changelog import SOURCE_NAME as WORKBUDDY_CHANGELOG_SOURCE_NAME
from .workbuddy_changelog import SOURCE_URL as WORKBUDDY_CHANGELOG_SOURCE_URL
from .workbuddy_changelog import crawl_latest as workbuddy_changelog_crawl_latest


SourceHandler = Callable[[Settings], list[CrawlItem]]

STATIC_SOURCE_REGISTRY: dict[str, SourceHandler] = {
    DEEPSEEK_NEWS_SOURCE_NAME: deepseek_news_crawl_latest,
    MINIMAX_NEWS_SOURCE_NAME: minimax_news_crawl_latest,
    SEED_BLOG_SOURCE_NAME: seed_blog_crawl_latest,
    GLM_NEW_RELEASES_SOURCE_NAME: glm_new_releases_crawl_latest,
    KIMI_BLOG_SOURCE_NAME: kimi_blog_crawl_latest,
    QWEN_RESEARCH_SOURCE_NAME: qwen_research_crawl_latest,
    WORKBUDDY_CHANGELOG_SOURCE_NAME: workbuddy_changelog_crawl_latest,
    HUGGINGFACE_BLOG_SOURCE_NAME: huggingface_blog_crawl_latest,
    AIHOT_SOURCE_NAME: aihot_crawl_latest,
    TRENDING_SOURCE_NAME: trending_crawl_latest,
    **{source_name: make_github_handler(source_name) for source_name in GITHUB_SOURCES},
}

# Backward-compatible snapshot. Runtime code should use get_source_handler()
# because third-party sources can be added while the service is running.
SOURCE_REGISTRY: dict[str, SourceHandler] = {
    **STATIC_SOURCE_REGISTRY,
    **{source_name: make_github_handler(source_name) for source_name in get_github_sources() if source_name not in STATIC_SOURCE_REGISTRY},
    **{source_name: make_third_party_handler(source_name) for source_name in get_third_party_sources()},
}


def get_source_handler(source_name: str) -> SourceHandler | None:
    handler = STATIC_SOURCE_REGISTRY.get(source_name)
    if handler:
        return handler
    if source_name in get_github_sources():
        return make_github_handler(source_name)
    if source_name in get_third_party_sources():
        return make_third_party_handler(source_name)
    return None


def list_source_names() -> list[str]:
    names = [*STATIC_SOURCE_REGISTRY.keys(), *get_github_sources().keys(), *get_third_party_sources().keys()]
    return list(dict.fromkeys(names))


def list_source_configs(settings: Settings) -> list[dict]:
    rows: list[dict] = [
        {
            "source_name": DEEPSEEK_NEWS_SOURCE_NAME,
            "source_type": "official_changelog",
            "source_url": DEEPSEEK_NEWS_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
        {
            "source_name": TRENDING_SOURCE_NAME,
            "source_type": "github_trending",
            "source_url": TRENDING_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
        {
            "source_name": MINIMAX_NEWS_SOURCE_NAME,
            "source_type": "official_changelog",
            "source_url": MINIMAX_NEWS_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
        {
            "source_name": SEED_BLOG_SOURCE_NAME,
            "source_type": "official_changelog",
            "source_url": SEED_BLOG_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
        {
            "source_name": GLM_NEW_RELEASES_SOURCE_NAME,
            "source_type": "official_changelog",
            "source_url": GLM_NEW_RELEASES_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
        {
            "source_name": HUGGINGFACE_BLOG_SOURCE_NAME,
            "source_type": "third_party_article",
            "source_url": HUGGINGFACE_BLOG_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
        {
            "source_name": AIHOT_SOURCE_NAME,
            "source_type": "third_party_article",
            "source_url": AIHOT_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
        {
            "source_name": KIMI_BLOG_SOURCE_NAME,
            "source_type": "official_changelog",
            "source_url": KIMI_BLOG_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
        {
            "source_name": QWEN_RESEARCH_SOURCE_NAME,
            "source_type": "official_changelog",
            "source_url": QWEN_RESEARCH_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
        {
            "source_name": WORKBUDDY_CHANGELOG_SOURCE_NAME,
            "source_type": "official_changelog",
            "source_url": WORKBUDDY_CHANGELOG_SOURCE_URL,
            "config_origin": "builtin",
            "editable": False,
        },
    ]
    for config in list_github_source_configs(settings):
        rows.append({**config, "editable": config.get("config_origin") == "dynamic"})
    for config in list_third_party_source_configs():
        rows.append({**config, "editable": config.get("config_origin") == "dynamic"})
    return sorted(rows, key=lambda item: str(item["source_name"]))


def source_url_for(source_name: str, settings: Settings) -> str | None:
    if source_name == DEEPSEEK_NEWS_SOURCE_NAME:
        return DEEPSEEK_NEWS_SOURCE_URL
    if source_name == MINIMAX_NEWS_SOURCE_NAME:
        return MINIMAX_NEWS_SOURCE_URL
    if source_name == SEED_BLOG_SOURCE_NAME:
        return SEED_BLOG_SOURCE_URL
    if source_name == GLM_NEW_RELEASES_SOURCE_NAME:
        return GLM_NEW_RELEASES_SOURCE_URL
    if source_name == HUGGINGFACE_BLOG_SOURCE_NAME:
        return HUGGINGFACE_BLOG_SOURCE_URL
    if source_name == AIHOT_SOURCE_NAME:
        return AIHOT_SOURCE_URL
    if source_name == KIMI_BLOG_SOURCE_NAME:
        return KIMI_BLOG_SOURCE_URL
    if source_name == QWEN_RESEARCH_SOURCE_NAME:
        return QWEN_RESEARCH_SOURCE_URL
    if source_name == WORKBUDDY_CHANGELOG_SOURCE_NAME:
        return WORKBUDDY_CHANGELOG_SOURCE_URL
    if source_name == TRENDING_SOURCE_NAME:
        return TRENDING_SOURCE_URL
    if source_name in get_github_sources():
        return get_repo_config(source_name, settings).source_url
    third_party_url = third_party_source_url_for(source_name)
    if third_party_url:
        return third_party_url
    return None
