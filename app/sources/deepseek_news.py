from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import httpx
import trafilatura
from lxml import html as lxml_html

from ..config import Settings
from ..schemas import CrawlItem
from ..utils.aggregation import build_aggregation_metadata, extract_model_key, extract_product_key, extract_version_key
from ..utils.hashing import sha256_text
from ..utils.text import compact_text
from ..utils.time_window import is_recent_window_match
from .exceptions import CrawlError, ParseError


SOURCE_NAME = "deepseek_news"
SOURCE_URL = "https://api-docs.deepseek.com/zh-cn/"
NEWS_SECTION_LABEL = "新闻"


@dataclass(slots=True)
class DeepSeekNewsArticle:
    title: str
    url: str
    published_at: str
    content_text: str
    important_images: list[dict[str, str | int | None]]


def _cn_tz_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def _parse_date_from_text(text: str) -> datetime | None:
    m = re.search(r"(\d{4})/(\d{2})/(\d{2})", text)
    if not m:
        return None
    year, month, day = map(int, m.groups())
    return datetime(year, month, day, tzinfo=timezone(timedelta(hours=8)))


def _parse_date_from_slug(url: str) -> datetime | None:
    slug = urlparse(url).path.rstrip("/").split("/")[-1]
    m = re.search(r"news(\d{6})", slug)
    if m:
        code = m.group(1)
        year = 2000 + int(code[:2])
        month = int(code[2:4])
        day = int(code[4:6])
        return datetime(year, month, day, tzinfo=timezone(timedelta(hours=8)))
    m = re.search(r"news(\d{4})", slug)
    if m:
        code = m.group(1)
        month = int(code[:2])
        day = int(code[2:4])
        return datetime(_cn_tz_now().year, month, day, tzinfo=timezone(timedelta(hours=8)))
    return None


def _is_important_image(src: str, alt: str) -> bool:
    text = f"{src} {alt}".lower()
    blocked = (
        "favicon",
        "logo",
        "avatar",
        "icon",
        "sprite",
        "wechat",
        "official_account",
        "qr",
        "tracking",
        "pixel",
    )
    return not any(token in text for token in blocked)


def _score_image(src: str, alt: str, index: int) -> tuple[int, str]:
    lower = f"{src} {alt}".lower()
    if "benchmark" in lower:
        return 100, "benchmark 图，信息密度高"
    if "price" in lower or "pricing" in lower:
        return 95, "定价信息图，直接承载产品更新"
    if "hire" in lower:
        return 80, "正文内容相关图片"
    return max(60, 90 - index * 5), "正文内容图片"


def _to_primary_image(image: dict[str, str | int | None] | None) -> dict[str, str | int | float | None] | None:
    if not image:
        return None
    return {
        "url": image.get("url"),
        "alt": image.get("alt"),
        "caption": image.get("reason"),
        "source": image.get("source") or "article_image",
        "width": None,
        "height": None,
        "selection_score": image.get("score"),
        "selection_reason": image.get("reason"),
        "confidence": "high",
    }


def _to_image_candidates(
    images: list[dict[str, str | int | None]],
) -> list[dict[str, str | int | float | None]]:
    candidates: list[dict[str, str | int | float | None]] = []
    for index, image in enumerate(images):
        candidates.append(
            {
                "url": image.get("url"),
                "alt": image.get("alt"),
                "caption": image.get("reason"),
                "source": image.get("source") or "article_image",
                "width": None,
                "height": None,
                "score": image.get("score") or 0,
                "reject_reason": None if index == 0 else "不是最高优先级主图",
            }
        )
    return candidates


def _extract_images(article_html: str, base_url: str) -> list[dict[str, str | int | None]]:
    doc = lxml_html.fromstring(article_html)
    candidates = doc.xpath("//main//img")
    seen: set[str] = set()
    images: list[dict[str, str | int | None]] = []
    for idx, img in enumerate(candidates):
        src = (img.get("src") or img.get("data-src") or "").strip()
        if not src:
            continue
        src = urljoin(base_url, src)
        if src in seen:
            continue
        alt = (img.get("alt") or "").strip()
        if not _is_important_image(src, alt):
            continue
        seen.add(src)
        score, reason = _score_image(src, alt, idx)
        images.append(
            {
                "url": src,
                "alt": alt or None,
                "source": "article_image",
                "score": score,
                "reason": reason,
            }
        )
    return images


def _extract_text(article_html: str) -> str:
    text = trafilatura.extract(
        article_html,
        include_tables=True,
        include_comments=False,
        favor_recall=True,
    )
    if text:
        return compact_text(text)
    doc = lxml_html.fromstring(article_html)
    main_text = doc.xpath("string(//main)")
    if main_text:
        return compact_text(main_text)
    return ""


def _fetch_html(client: httpx.Client, url: str) -> tuple[str, str]:
    response = client.get(url)
    response.raise_for_status()
    return response.text, str(response.url)


def _find_latest_article(index_html: str) -> tuple[str, str]:
    doc = lxml_html.fromstring(index_html)
    anchors = doc.xpath('//a[contains(@href, "/news/")]')
    if not anchors:
        raise ParseError("DeepSeek 新闻栏未找到文章链接")

    first = anchors[0]
    href = (first.get("href") or "").strip()
    if not href:
        raise ParseError("DeepSeek 新闻栏文章链接为空")
    link_text = compact_text(first.text_content() or "")
    return urljoin(SOURCE_URL, href), link_text


def _extract_title(article_html: str, fallback: str) -> str:
    doc = lxml_html.fromstring(article_html)
    titles = [compact_text(text) for text in doc.xpath("//h1[1]//text()") if compact_text(text)]
    if titles:
        return " ".join(titles)
    title_text = compact_text(doc.xpath("string(//title)") or "")
    if title_text:
        return title_text.split("|", 1)[0].strip()
    return fallback


def _open_latest_article(settings: Settings) -> DeepSeekNewsArticle:
    timeout = max(10, settings.crawler_timeout_ms / 1000)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        )
    }
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
            index_html, _ = _fetch_html(client, SOURCE_URL)
            article_url, article_link_text = _find_latest_article(index_html)
            article_html, final_article_url = _fetch_html(client, article_url)

        date_from_text = _parse_date_from_text(article_link_text)
        date_from_slug = _parse_date_from_slug(final_article_url)
        published = date_from_text or date_from_slug or _cn_tz_now()
        published_at = published.strftime("%Y-%m-%dT00:00:00+08:00")

        title = _extract_title(article_html, article_link_text)
        content_text = _extract_text(article_html)
        important_images = _extract_images(article_html, final_article_url)

        if not content_text:
            raise ParseError("DeepSeek 文章正文为空")

        return DeepSeekNewsArticle(
            title=title or article_link_text,
            url=final_article_url,
            published_at=published_at,
            content_text=content_text,
            important_images=important_images,
        )
    except ParseError:
        raise
    except httpx.HTTPError as exc:
        raise CrawlError("无法访问 DeepSeek 新闻页面") from exc


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    article = _open_latest_article(settings)
    if not is_recent_window_match(article.published_at, date_only=True):
        return []
    slug = urlparse(article.url).path.rstrip("/").split("/")[-1]
    primary_image = _to_primary_image(article.important_images[0] if article.important_images else None)
    image_candidates = _to_image_candidates(article.important_images)
    content_hash = sha256_text(
        compact_text(
            f"{article.title}\n{article.published_at}\n{article.content_text}\n"
            f"{','.join(img['url'] for img in article.important_images)}"
        )
    )
    entities = ["DeepSeek", "DeepSeek API"]
    tags = ["DeepSeek", "大模型产品与平台", "API", "产品更新"]
    product_key = extract_product_key(article.title, article.content_text, fallback="deepseek")
    version_key = extract_version_key(article.title, article.content_text)
    model_key = extract_model_key(article.title, article.content_text, product_key=product_key)
    aggregation_metadata = build_aggregation_metadata(
        source_origin="official",
        aggregation_role="official_anchor",
        product_key=product_key,
        model_key=model_key,
        version_key=version_key,
        relation_type="official",
        relation_confidence="high",
        relation_reason="DeepSeek 官方新闻源，作为三方内容聚合的官方锚点。",
    )
    return [
        CrawlItem(
            external_id=f"{SOURCE_NAME}:{slug}",
            source_name=SOURCE_NAME,
            source_type="official_changelog",
            source_url=SOURCE_URL,
            original_url=article.url,
            title=article.title,
            summary=None,
            category="llm",
            event_type="product_update",
            entities=entities,
            tags=tags,
            published_at=article.published_at,
            author="DeepSeek",
            language="zh",
            content_hash=content_hash,
            content_excerpt=article.content_text,
            raw_content={
                "article_title": article.title,
                "article_url": article.url,
                "published_at": article.published_at,
                "full_text": article.content_text,
                "important_images": article.important_images,
            },
            key_points=[],
            technical_details=[],
            value_interpretation=None,
            impact_scope=[],
            risk_or_limitations=[],
            recommended_action=None,
            evidence_excerpts=[],
            information_gaps=[],
            content_depth="rich",
            primary_image=primary_image,
            image_candidates=image_candidates,
            metadata={
                "platform": "DeepSeek",
                "product": "DeepSeek API",
                "is_official": True,
                **aggregation_metadata,
                "source_section": NEWS_SECTION_LABEL,
                "article_slug": slug,
                "content_depth": "rich",
                "parse_method": "httpx_plus_trafilatura",
                "important_images": article.important_images,
                "important_image_urls": [img["url"] for img in article.important_images],
                "primary_image_url": article.important_images[0]["url"] if article.important_images else None,
            },
            llm_status="skipped",
            processing_status="normalized",
        )
    ]
