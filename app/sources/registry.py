from collections.abc import Callable

from ..config import Settings
from ..schemas import CrawlItem
from .openai_codex_changelog import SOURCE_NAME, SOURCE_URL, crawl_latest


SourceHandler = Callable[[Settings], list[CrawlItem]]

SOURCE_REGISTRY: dict[str, SourceHandler] = {
    SOURCE_NAME: crawl_latest,
}

SOURCE_URLS: dict[str, str] = {
    SOURCE_NAME: SOURCE_URL,
}
