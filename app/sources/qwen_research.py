from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any
from urllib.parse import urljoin

import httpx
import trafilatura
from lxml import html as lxml_html

from ..config import Settings
from ..log_context import current_crawl_options, current_request_id
from ..schemas import CrawlItem
from ..utils.aggregation import build_aggregation_metadata, extract_model_key, extract_product_key, extract_version_key
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt, slugify
from ..utils.time_window import effective_since, format_for_log, parse_datetime
from .exceptions import CrawlError, ParseError


SOURCE_NAME = "qwen_research"
SOURCE_URL = "https://qwen.ai/research#research_latest_advancements"
API_URL = "https://qwen.ai/api/v2/article/retrieval"
PLATFORM = "Qwen"
logger = logging.getLogger("crawler")


@dataclass(slots=True)
class QwenArticle:
    article_id: str
    title: str
    path: str
    url: str
    published_at: str
    content_text: str
    important_images: list[dict[str, Any]]
    rank: int


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://qwen.ai/research",
    }


def _http_client(settings: Settings) -> httpx.Client:
    kwargs: dict[str, Any] = {
        "timeout": max(10, settings.crawler_timeout_ms / 1000),
        "follow_redirects": True,
        "headers": _headers(),
    }
    if settings.crawler_proxy_server:
        kwargs["proxy"] = settings.crawler_proxy_server
    return httpx.Client(**kwargs)


def _clean_text(value: object) -> str:
    return re.sub(r"\s+", " ", compact_text(str(value or ""))).strip()


def _extract_published_at(doc) -> str | None:
    for selector in (
        '//meta[@property="article:published_time"]/@content',
        '//time/@datetime',
    ):
        for value in doc.xpath(selector):
            parsed = parse_datetime(_clean_text(value))
            if parsed:
                return parsed.isoformat().replace("+00:00", "Z")
    for raw in doc.xpath('//*[contains(@title, "CST")]/@title'):
        text = _clean_text(raw).replace(" CST", "+08:00")
        parsed = parse_datetime(text)
        if parsed:
            return parsed.isoformat().replace("+00:00", "Z")
    return None


def _extract_text(content_html: str) -> str:
    text = trafilatura.extract(content_html, include_tables=True, include_comments=False, favor_recall=True)
    if text:
        return compact_text(text)
    doc = lxml_html.fromstring(content_html)
    body_text = compact_text(doc.xpath("string(//body)") or "")
    return body_text


def _extract_images(content_html: str, base_url: str) -> list[dict[str, Any]]:
    doc = lxml_html.fromstring(content_html)
    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, img in enumerate(doc.xpath("//article//img | //main//img | //body//img")):
        src = (img.get("src") or img.get("data-src") or "").strip()
        if not src:
            continue
        src = urljoin(base_url, src)
        if src in seen:
            continue
        if any(token in src.lower() for token in ("favicon", "logo", "avatar", "icon", "qr")):
            continue
        alt = _clean_text(img.get("alt"))
        score = 96 if any(token in f"{src} {alt}".lower() for token in ("benchmark", "chart", "model", "eval")) else max(55, 88 - index * 4)
        reason = "正文评测、模型或图表相关图片" if score >= 96 else "正文内容图片"
        seen.add(src)
        images.append({"url": src, "alt": alt or None, "source": "article_image", "score": score, "reason": reason})
    return sorted(images, key=lambda item: int(item.get("score") or 0), reverse=True)[:8]


def _to_primary_image(image: dict[str, Any] | None) -> dict[str, Any] | None:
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
        "confidence": "medium",
    }


def _to_image_candidates(images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "url": image.get("url"),
            "alt": image.get("alt"),
            "caption": image.get("reason"),
            "source": image.get("source") or "article_image",
            "width": None,
            "height": None,
            "score": image.get("score") or 0,
            "reject_reason": None if index == 0 else "非最高优先级主图",
        }
        for index, image in enumerate(images)
    ]


def _fetch_articles(settings: Settings) -> list[QwenArticle]:
    with _http_client(settings) as client:
        response = client.get(API_URL, params={"type": "qwen_ai", "language": "en-US"})
        response.raise_for_status()
    payload = response.json()
    rows = ((payload.get("data") or {}).get("articles") or []) if isinstance(payload, dict) else []
    if not isinstance(rows, list):
        raise ParseError("Qwen Research API 返回结构异常")
    articles: list[QwenArticle] = []
    for rank, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        content_html = str(row.get("content") or "")
        if not content_html:
            continue
        doc = lxml_html.fromstring(content_html)
        published_at = _extract_published_at(doc)
        if not published_at:
            continue
        content_text = _extract_text(content_html)
        if len(content_text) < 80:
            intro = ((row.get("extra") or {}).get("introduction") or "") if isinstance(row.get("extra"), dict) else ""
            content_text = compact_text(lxml_html.fromstring(f"<div>{intro}</div>").text_content() if intro else "")
        if len(content_text) < 80:
            continue
        article_id = _clean_text(row.get("id"))
        path = _clean_text(row.get("path")) or article_id
        title = _clean_text(row.get("title")) or path
        articles.append(
            QwenArticle(
                article_id=article_id or path,
                title=title,
                path=path,
                url=f"https://qwen.ai/blog?id={article_id or path}",
                published_at=published_at,
                content_text=content_text,
                important_images=_extract_images(content_html, "https://qwen.ai/"),
                rank=rank,
            )
        )
    if not articles:
        raise ParseError("Qwen Research API 未解析到可用文章")
    return articles


def _filter_recent(articles: list[QwenArticle]) -> list[QwenArticle]:
    options = current_crawl_options()
    since_dt = effective_since(options.get("since"))
    before = len(articles)
    articles = [article for article in articles if (published := parse_datetime(article.published_at)) and published >= since_dt]
    max_items = options.get("max_items")
    if max_items:
        articles = articles[: max(1, int(max_items))]
    logger.info(
        "Qwen Research 按最近 24 小时过滤完成 request_id=%s before_count=%s after_count=%s since=%s",
        current_request_id(),
        before,
        len(articles),
        format_for_log(since_dt),
    )
    return articles


def _build_item(article: QwenArticle) -> CrawlItem:
    article_slug = slugify(article.path, sha256_text(article.url)[:12])
    content_hash = sha256_text(f"{article.title}\n{article.published_at}\n{article.content_text}")
    primary_image = _to_primary_image(article.important_images[0] if article.important_images else None)
    image_candidates = _to_image_candidates(article.important_images)
    product_key = extract_product_key(article.title, article.content_text, fallback="qwen")
    version_key = extract_version_key(article.title)
    model_key = extract_model_key(article.title, article.content_text, product_key=product_key)
    content_depth = "rich" if len(article.content_text) >= 1500 else "normal"
    aggregation_metadata = build_aggregation_metadata(
        source_origin="official",
        aggregation_role="official_anchor",
        product_key=product_key,
        model_key=model_key,
        version_key=version_key,
        relation_type="official",
        relation_confidence="high",
        relation_reason="Qwen 官方 Research 源，作为三方内容聚合的官方锚点。",
    )
    return CrawlItem(
        external_id=f"{SOURCE_NAME}:article:{article.article_id}",
        source_name=SOURCE_NAME,
        source_type="official_changelog",
        source_url=SOURCE_URL,
        original_url=article.url,
        title=article.title,
        summary=None,
        category="llm",
        event_type="model_update",
        entities=[PLATFORM, model_key or product_key or PLATFORM],
        tags=[PLATFORM, "官方研究", "大模型产品与平台"],
        published_at=article.published_at,
        author="Qwen Team",
        language="en",
        content_hash=content_hash,
        content_excerpt=excerpt(article.content_text, 1200),
        raw_content={
            "article_id": article.article_id,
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
        content_depth=content_depth,
        primary_image=primary_image,
        image_candidates=image_candidates,
        metadata={
            "platform": PLATFORM,
            "product": PLATFORM,
            "is_official": True,
            **aggregation_metadata,
            "source_section": "Research",
            "source_rank": article.rank,
            "article_id": article.article_id,
            "article_slug": article_slug,
            "content_depth": content_depth,
            "parse_method": "qwen_article_api",
            "important_images": article.important_images,
            "important_image_urls": [image["url"] for image in article.important_images if image.get("url")],
            "primary_image_url": article.important_images[0]["url"] if article.important_images else None,
        },
        llm_status="skipped",
        processing_status="normalized",
    )


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    started_at = perf_counter()
    logger.info("Qwen Research 官方信源抓取开始 request_id=%s source_url=%s", current_request_id(), SOURCE_URL)
    try:
        articles = _filter_recent(_fetch_articles(settings))
    except httpx.HTTPError as exc:
        logger.exception("Qwen Research API 访问失败 request_id=%s", current_request_id())
        raise CrawlError("无法访问 Qwen Research API") from exc
    if not articles:
        logger.info("Qwen Research 最近 24 小时无文章 request_id=%s elapsed_ms=%s", current_request_id(), int((perf_counter() - started_at) * 1000))
        return []
    items = [_build_item(article) for article in articles]
    logger.info("Qwen Research 官方信源抓取完成 request_id=%s item_count=%s elapsed_ms=%s", current_request_id(), len(items), int((perf_counter() - started_at) * 1000))
    return items
