from dataclasses import dataclass
from datetime import datetime

import trafilatura
from DrissionPage import ChromiumOptions, ChromiumPage

from ..config import Settings
from ..schemas import CrawlItem
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt, slugify


SOURCE_NAME = "openai_codex_changelog"
SOURCE_URL = "https://developers.openai.com/codex/changelog"
CRAWL_URL = "https://learn.chatgpt.com/docs/changelog"
FIRST_ITEM_XPATH = "/html/body/div[5]/div/main/div/div/div[2]/div[3]/div/section[1]"
FIRST_ITEM_DATE_XPATH = (
    "/html/body/div[5]/div/main/div/div/div[2]/div[3]/div/section[1]/ul/li/div/div/time"
)


class CrawlError(RuntimeError):
    pass


class ParseError(RuntimeError):
    pass


@dataclass(slots=True)
class RawChangelogItem:
    html: str
    text: str
    date_text: str
    final_url: str


def _extract_text(html: str) -> str:
    extracted = trafilatura.extract(
        html,
        output_format="txt",
        include_comments=False,
        include_tables=True,
        favor_precision=True,
    )
    return compact_text(extracted or "")


def _parse_published_at(date_text: str) -> tuple[str | None, dict[str, str]]:
    text = compact_text(date_text)
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, fmt)
            return (
                parsed.strftime("%Y-%m-%dT00:00:00+08:00"),
                {
                    "entry_date": parsed.strftime("%Y-%m-%d"),
                    "published_at_granularity": "date_only",
                },
            )
        except ValueError:
            continue
    return None, {"entry_date_raw": text, "published_at_granularity": "unknown"}


def _title_from_text(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ParseError("Cannot parse changelog item text.")
    first = lines[0]
    if len(first) <= 80:
        return first
    return first[:77].rstrip() + "..."


def _raw_fetch(settings: Settings) -> RawChangelogItem:
    options = ChromiumOptions()
    options.headless(True)
    options.set_load_mode("none")
    seconds = max(5, settings.crawler_timeout_ms // 1000)
    options.set_timeouts(base=seconds, page_load=seconds, script=seconds)
    if settings.crawler_proxy_server:
        options.set_proxy(settings.crawler_proxy_server)

    page = ChromiumPage(options)
    try:
        page.get(CRAWL_URL)
        page.wait.ele_displayed(f"xpath:{FIRST_ITEM_XPATH}", timeout=seconds)
        page.wait.ele_displayed(f"xpath:{FIRST_ITEM_DATE_XPATH}", timeout=seconds)

        item = page.ele(f"xpath:{FIRST_ITEM_XPATH}")
        date_item = page.ele(f"xpath:{FIRST_ITEM_DATE_XPATH}")
        if not item:
            raise ParseError("Cannot locate first changelog item.")
        if not date_item:
            raise ParseError("Cannot locate first changelog date.")

        html = item.html
        text = _extract_text(html)
        if not text:
            raise ParseError("First changelog item text is empty.")

        return RawChangelogItem(
            html=html,
            text=text,
            date_text=date_item.text,
            final_url=page.url,
        )
    except ParseError:
        raise
    except Exception as exc:
        raise CrawlError("Cannot access source page.") from exc
    finally:
        page.quit()


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    raw = _raw_fetch(settings)
    published_at, date_metadata = _parse_published_at(raw.date_text)
    title = _title_from_text(raw.text)
    content_hash = sha256_text(raw.text)
    entry_key = date_metadata.get("entry_date") or date_metadata.get("entry_date_raw") or "unknown-date"
    entry_slug = slugify(title, content_hash[:12])

    return [
        CrawlItem(
            external_id=f"{SOURCE_NAME}:{entry_key}:{entry_slug}",
            source_name=SOURCE_NAME,
            source_url=SOURCE_URL,
            original_url=SOURCE_URL,
            title=title,
            summary=None,
            category=None,
            event_type="product_update",
            entities=["OpenAI", "Codex"],
            tags=["OpenAI", "Codex"],
            published_at=published_at,
            author="OpenAI",
            language="en",
            content_hash=content_hash,
            content_excerpt=excerpt(raw.text, 500),
            metadata={
                "source_platform": "OpenAI Developers",
                "product": "Codex",
                "is_official": True,
                "entry_slug": entry_slug,
                "parse_method": "drissionpage_xpath_trafilatura",
                "content_changed": False,
                "crawl_url": CRAWL_URL,
                "final_url": raw.final_url,
                **date_metadata,
            },
            llm_status="skipped",
            processing_status="normalized",
        )
    ]
