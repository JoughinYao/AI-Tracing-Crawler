from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
import trafilatura
from lxml import html as lxml_html

from ..config import Settings
from ..log_context import current_crawl_options, current_request_id
from ..schemas import CrawlItem
from ..utils.aggregation import build_aggregation_metadata, extract_model_key, extract_product_key, extract_version_key
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt, slugify
from ..utils.time_window import effective_since, format_for_log, is_recent_window_match
from .exceptions import CrawlError, ParseError


SOURCE_NAME = "kimi_blog"
SOURCE_URL = "https://www.kimi.com/blog/"
PLATFORM = "Kimi"
logger = logging.getLogger("crawler")


@dataclass(slots=True)
class KimiArticleLink:
    title: str
    url: str
    published_at: str
    rank: int


@dataclass(slots=True)
class KimiArticle:
    title: str
    url: str
    published_at: str
    content_text: str
    important_images: list[dict[str, Any]]
    list_rank: int


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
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


def _fetch_html(client: httpx.Client, url: str) -> tuple[str, str]:
    response = client.get(url)
    response.raise_for_status()
    return response.text, str(response.url)


def _clean_text(value: object) -> str:
    return re.sub(r"\s+", " ", compact_text(str(value or ""))).strip()


def _date_to_iso(value: str) -> str | None:
    match = re.search(r"(20\d{2})-(\d{2})-(\d{2})", value)
    if not match:
        return None
    year, month, day = map(int, match.groups())
    return datetime(year, month, day, tzinfo=timezone(timedelta(hours=8))).isoformat()


def _extract_card_date(anchor) -> str | None:
    node = anchor
    for _ in range(6):
        text = _clean_text(node.text_content() if node is not None else "")
        published_at = _date_to_iso(text)
        if published_at:
            return published_at
        node = node.getparent() if node is not None else None
    return None


def _title_from_text(raw: str) -> str:
    text = _clean_text(raw)
    text = re.sub(r"20\d{2}-\d{2}-\d{2}.*$", "", text).strip()
    if not text:
        return ""
    # Hub cards often concatenate title and subtitle without a delimiter.
    for marker in (
        "Open Frontier Intelligence",
        "Atomic Visual Perception",
        "Advancing Open-Source Coding",
        "Scale Out",
        "Atomic World Knowledge",
        "Open Agentic Intelligence",
        "Visual Agentic Intelligence",
        "Rebuilding the Chain of Trust",
        "Open-source thinking model",
    ):
        if marker in text and not text.startswith(marker):
            return text.split(marker, 1)[0].strip()
    return text[:160]


def _extract_article_links(index_html: str) -> list[KimiArticleLink]:
    doc = lxml_html.fromstring(index_html)
    rows: list[KimiArticleLink] = []
    seen: set[str] = set()
    title_by_url: dict[str, str] = {}
    anchors = doc.xpath("//a[contains(@href, '/blog/')]")
    for anchor in anchors:
        href = (anchor.get("href") or "").strip()
        url = urljoin(SOURCE_URL, href)
        title = _title_from_text(anchor.text_content() or "")
        if title and url not in title_by_url:
            title_by_url[url] = title
    for anchor in anchors:
        href = (anchor.get("href") or "").strip()
        if not href or href.rstrip("/") == "/blog":
            continue
        url = urljoin(SOURCE_URL, href)
        path = urlparse(url).path.rstrip("/")
        if not re.fullmatch(r"/blog/[a-z0-9-]+", path):
            continue
        if url in seen:
            continue
        published_at = _extract_card_date(anchor)
        if not published_at:
            continue
        title = _title_from_text(anchor.text_content() or "") or title_by_url.get(url) or path.rsplit("/", 1)[-1]
        seen.add(url)
        rows.append(KimiArticleLink(title=title, url=url, published_at=published_at, rank=len(rows) + 1))
    if not rows:
        raise ParseError("Kimi Blog 列表未解析到带日期的文章")
    logger.info("Kimi Blog 列表解析完成 request_id=%s article_count=%s", current_request_id(), len(rows))
    return rows


def _extract_json_ld_images(doc) -> list[str]:
    images: list[str] = []
    for script in doc.xpath('//script[@type="application/ld+json"]'):
        text = script.text or ""
        if not text.strip():
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        rows = data.get("@graph") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or row.get("@type") != "Article":
                continue
            raw_images = row.get("image")
            if isinstance(raw_images, str):
                images.append(raw_images)
            elif isinstance(raw_images, list):
                images.extend(str(item) for item in raw_images if str(item).startswith("http"))
    return images


def _extract_title(doc, fallback: str) -> str:
    for selector in ("//h1[1]//text()", '//meta[@property="og:title"]/@content', "//title/text()"):
        values = [_clean_text(value) for value in doc.xpath(selector) if _clean_text(value)]
        if values:
            return values[0].split("|", 1)[0].strip()
    return fallback


def _extract_text(article_html: str) -> str:
    text = trafilatura.extract(article_html, include_tables=True, include_comments=False, favor_recall=True)
    if text:
        return compact_text(text)
    doc = lxml_html.fromstring(article_html)
    for selector in ("string(//main)", "string(//article)", "string(//body)"):
        body_text = compact_text(doc.xpath(selector) or "")
        if len(body_text) >= 120:
            return body_text
    return ""


def _score_image(src: str, alt: str, index: int) -> tuple[int, str]:
    lower = f"{src} {alt}".lower()
    if any(token in lower for token in ("benchmark", "chart", "score", "model")):
        return 96, "正文评测、模型或图表相关图片"
    return max(55, 90 - index * 4), "正文内容图片"


def _extract_images(article_html: str, base_url: str) -> list[dict[str, Any]]:
    doc = lxml_html.fromstring(article_html)
    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    for src in _extract_json_ld_images(doc):
        if src not in seen:
            seen.add(src)
            images.append({"url": src, "alt": None, "source": "json_ld_image", "score": 98, "reason": "文章结构化主图"})
    for index, img in enumerate(doc.xpath("//main//img | //article//img | //body//img")):
        src = (img.get("src") or img.get("data-src") or "").strip()
        if not src:
            continue
        src = urljoin(base_url, src)
        if src in seen:
            continue
        lower = src.lower()
        if any(token in lower for token in ("favicon", "logo", "avatar", "icon", "qr")):
            continue
        alt = _clean_text(img.get("alt"))
        seen.add(src)
        score, reason = _score_image(src, alt, index)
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


def _fetch_article_detail(link: KimiArticleLink, settings: Settings) -> KimiArticle | None:
    started_at = perf_counter()
    try:
        with _http_client(settings) as client:
            article_html, final_url = _fetch_html(client, link.url)
        doc = lxml_html.fromstring(article_html)
        content_text = _extract_text(article_html)
        if len(content_text) < 120:
            logger.warning("Kimi Blog 正文过短，跳过 request_id=%s url=%s chars=%s", current_request_id(), final_url, len(content_text))
            return None
        images = _extract_images(article_html, final_url)
        logger.info(
            "Kimi Blog 详情抓取完成 request_id=%s url=%s chars=%s image_count=%s elapsed_ms=%s",
            current_request_id(),
            final_url,
            len(content_text),
            len(images),
            int((perf_counter() - started_at) * 1000),
        )
        return KimiArticle(
            title=_extract_title(doc, link.title),
            url=final_url,
            published_at=link.published_at,
            content_text=content_text,
            important_images=images,
            list_rank=link.rank,
        )
    except Exception as exc:
        logger.warning("Kimi Blog 详情抓取失败 request_id=%s url=%s error=%s", current_request_id(), link.url, exc, exc_info=True)
        return None


def _filter_recent_links(links: list[KimiArticleLink]) -> list[KimiArticleLink]:
    options = current_crawl_options()
    since_dt = effective_since(options.get("since"))
    before = len(links)
    links = [
        link
        for link in links
        if is_recent_window_match(link.published_at, since_dt=since_dt, date_only=True)
    ]
    max_items = options.get("max_items")
    if max_items:
        links = links[: max(1, int(max_items))]
    logger.info(
        "Kimi Blog 按日期级时间窗口过滤完成 request_id=%s before_count=%s after_count=%s since=%s",
        current_request_id(),
        before,
        len(links),
        format_for_log(since_dt),
    )
    return links


def _fetch_details_parallel(links: list[KimiArticleLink], settings: Settings) -> list[KimiArticle]:
    if not links:
        return []
    max_workers = min(len(links), max(1, settings.crawler_article_concurrency))
    details_by_url: dict[str, KimiArticle] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {}
        for link in links:
            context = copy_context()
            future = executor.submit(context.run, _fetch_article_detail, link, settings)
            future_map[future] = link
        for future in as_completed(future_map):
            detail = future.result()
            if detail:
                details_by_url[detail.url.rstrip("/")] = detail
    return [details_by_url[link.url.rstrip("/")] for link in links if link.url.rstrip("/") in details_by_url]


def _build_item(article: KimiArticle) -> CrawlItem:
    article_id = slugify(urlparse(article.url).path.rstrip("/").split("/")[-1], sha256_text(article.url)[:12])
    content_hash = sha256_text(f"{article.title}\n{article.published_at}\n{article.content_text}")
    primary_image = _to_primary_image(article.important_images[0] if article.important_images else None)
    image_candidates = _to_image_candidates(article.important_images)
    product_key = extract_product_key(article.title, article.content_text, fallback="kimi")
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
        relation_reason="Kimi 官方 Blog 源，作为三方内容聚合的官方锚点。",
    )
    return CrawlItem(
        external_id=f"{SOURCE_NAME}:article:{article_id}",
        source_name=SOURCE_NAME,
        source_type="official_changelog",
        source_url=SOURCE_URL,
        original_url=article.url,
        title=article.title,
        summary=None,
        category="llm",
        event_type="model_update",
        entities=[PLATFORM, model_key or product_key or PLATFORM],
        tags=[PLATFORM, "官方博客", "大模型产品与平台"],
        published_at=article.published_at,
        author=PLATFORM,
        language="en",
        content_hash=content_hash,
        content_excerpt=excerpt(article.content_text, 1200),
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
        content_depth=content_depth,
        primary_image=primary_image,
        image_candidates=image_candidates,
        metadata={
            "platform": PLATFORM,
            "product": PLATFORM,
            "is_official": True,
            **aggregation_metadata,
            "source_section": "Blog",
            "source_rank": article.list_rank,
            "article_slug": article_id,
            "content_depth": content_depth,
            "parse_method": "httpx_next_static_plus_trafilatura",
            "important_images": article.important_images,
            "important_image_urls": [image["url"] for image in article.important_images if image.get("url")],
            "primary_image_url": article.important_images[0]["url"] if article.important_images else None,
        },
        llm_status="skipped",
        processing_status="normalized",
    )


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    started_at = perf_counter()
    logger.info("Kimi Blog 官方信源抓取开始 request_id=%s source_url=%s", current_request_id(), SOURCE_URL)
    try:
        with _http_client(settings) as client:
            index_html, final_url = _fetch_html(client, SOURCE_URL)
        links = _filter_recent_links(_extract_article_links(index_html))
        logger.info("Kimi Blog 列表页抓取完成 request_id=%s final_url=%s recent_count=%s", current_request_id(), final_url, len(links))
    except ParseError:
        raise
    except httpx.HTTPError as exc:
        logger.exception("Kimi Blog 访问失败 request_id=%s", current_request_id())
        raise CrawlError("无法访问 Kimi Blog") from exc
    if not links:
        logger.info("Kimi Blog 当前时间窗口无文章 request_id=%s elapsed_ms=%s", current_request_id(), int((perf_counter() - started_at) * 1000))
        return []
    items = [_build_item(article) for article in _fetch_details_parallel(links, settings)]
    logger.info("Kimi Blog 官方信源抓取完成 request_id=%s item_count=%s elapsed_ms=%s", current_request_id(), len(items), int((perf_counter() - started_at) * 1000))
    return items
