from __future__ import annotations

import email.utils
import logging
import re
import xml.etree.ElementTree as ET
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
from .exceptions import CrawlError, ParseError


SOURCE_NAME = "huggingface_blog"
SOURCE_URL = "https://huggingface.co/blog/feed.xml"
PLATFORM = "Hugging Face"
RECENT_WINDOW_HOURS = 24

logger = logging.getLogger("crawler")


@dataclass(slots=True)
class RssArticleLink:
    title: str
    url: str
    published_at: str
    description: str | None
    rank: int


@dataclass(slots=True)
class HuggingFaceArticle:
    title: str
    url: str
    published_at: str
    author: str | None
    content_text: str
    source_tags: list[str]
    important_images: list[dict[str, Any]]
    list_rank: int
    rss_description: str | None


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept": "application/rss+xml, application/xml, text/xml, text/html;q=0.8",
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


def _fetch_text(client: httpx.Client, url: str) -> tuple[str, str]:
    response = client.get(url)
    response.raise_for_status()
    return response.text, str(response.url)


def _parse_rss_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value.strip())
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _clean_text(value: object) -> str:
    return re.sub(r"\s+", " ", compact_text(str(value or ""))).strip()


def _parse_feed(feed_xml: str) -> list[RssArticleLink]:
    try:
        root = ET.fromstring(feed_xml.encode("utf-8"))
    except ET.ParseError as exc:
        raise ParseError("Hugging Face RSS 解析失败") from exc

    channel = root.find("channel")
    if channel is None:
        raise ParseError("Hugging Face RSS 缺少 channel")

    links: list[RssArticleLink] = []
    for rank, item in enumerate(channel.findall("item"), start=1):
        title = _clean_text(item.findtext("title"))
        url = _clean_text(item.findtext("link"))
        published = _parse_rss_datetime(item.findtext("pubDate"))
        description = _clean_text(item.findtext("description")) or None
        if not title or not url or not published:
            continue
        links.append(
            RssArticleLink(
                title=title,
                url=url,
                published_at=published.isoformat().replace("+00:00", "Z"),
                description=description,
                rank=rank,
            )
        )
    if not links:
        raise ParseError("Hugging Face RSS 未解析到文章")
    return links


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _filter_recent_links(links: list[RssArticleLink], *, now: datetime | None = None) -> list[RssArticleLink]:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = current - timedelta(hours=RECENT_WINDOW_HOURS)
    recent = [
        link
        for link in links
        if (published := _parse_iso_datetime(link.published_at)) and cutoff <= published <= current
    ]
    logger.info(
        "Hugging Face RSS 最近 24 小时过滤完成 request_id=%s before_count=%s after_count=%s cutoff=%s",
        current_request_id(),
        len(links),
        len(recent),
        cutoff.isoformat(),
    )
    return recent


def _extract_title(doc, fallback: str) -> str:
    selectors = (
        '//meta[@property="og:title"]/@content',
        '//meta[@name="twitter:title"]/@content',
        "//h1[1]//text()",
        "//title/text()",
    )
    for selector in selectors:
        values = [_clean_text(value) for value in doc.xpath(selector) if _clean_text(value)]
        if values:
            return values[0].split("|", 1)[0].strip()
    return fallback


def _extract_author(doc) -> str | None:
    selectors = (
        '//meta[@name="author"]/@content',
        '//meta[@property="article:author"]/@content',
        '//*[contains(@class, "author")]//text()',
    )
    for selector in selectors:
        values = [_clean_text(value) for value in doc.xpath(selector) if _clean_text(value)]
        if values:
            author = re.sub(r"^(by|author)[:：]\s*", "", values[0], flags=re.I).strip()
            return author[:120] if author else None
    return None


def _extract_source_tags(doc) -> list[str]:
    values: list[str] = []
    values.extend(str(value) for value in doc.xpath('//meta[@property="article:tag"]/@content'))
    values.extend(str(value) for value in doc.xpath('//a[contains(@href, "/blog?tag=")]//text()'))
    tags: list[str] = []
    seen: set[str] = set()
    for value in values:
        tag = _clean_text(value)
        if not tag or tag in seen:
            continue
        seen.add(tag)
        tags.append(tag[:50])
    return tags[:12]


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
    for selector in ('string(//article)', 'string(//main)', 'string(//body)'):
        body_text = compact_text(doc.xpath(selector) or "")
        if len(body_text) >= 120:
            return body_text
    return ""


def _is_important_image(src: str, alt: str) -> bool:
    lower = f"{src} {alt}".lower()
    blocked = (
        "favicon",
        "logo",
        "avatar",
        "icon",
        "sprite",
        "qrcode",
        "qr",
        "tracking",
        "pixel",
        "badge",
    )
    return not any(token in lower for token in blocked)


def _score_image(src: str, alt: str, index: int) -> tuple[int, str]:
    lower = f"{src} {alt}".lower()
    if any(token in lower for token in ("benchmark", "leaderboard", "eval", "chart", "model")):
        return 96, "正文评测、模型或图表相关图片"
    return max(55, 88 - index * 4), "正文内容图片"


def _extract_images(article_html: str, base_url: str) -> list[dict[str, Any]]:
    doc = lxml_html.fromstring(article_html)
    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, img in enumerate(doc.xpath("//article//img | //main//img | //body//img")):
        src = (
            img.get("src")
            or img.get("data-src")
            or img.get("data-original")
            or img.get("data-lazy-src")
            or ""
        ).strip()
        if not src:
            srcset = img.get("srcset") or ""
            src = srcset.split(" ", 1)[0].strip()
        if not src:
            continue
        src = urljoin(base_url, src)
        if src in seen:
            continue
        alt = _clean_text(img.get("alt"))
        if not _is_important_image(src, alt):
            continue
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


def _fetch_article_detail(link: RssArticleLink, settings: Settings) -> HuggingFaceArticle | None:
    started_at = perf_counter()
    logger.info(
        "Hugging Face 文章详情抓取开始 request_id=%s rank=%s url=%s",
        current_request_id(),
        link.rank,
        link.url,
    )
    try:
        with _http_client(settings) as client:
            article_html, final_url = _fetch_text(client, link.url)
        doc = lxml_html.fromstring(article_html)
        title = _extract_title(doc, link.title)
        content_text = _extract_text(article_html)
        if len(content_text) < 80 and link.description:
            content_text = link.description
        if len(content_text) < 80:
            logger.warning(
                "Hugging Face 文章正文过短，跳过 request_id=%s url=%s chars=%s",
                current_request_id(),
                final_url,
                len(content_text),
            )
            return None
        images = _extract_images(article_html, final_url)
        logger.info(
            "Hugging Face 文章详情抓取完成 request_id=%s url=%s chars=%s image_count=%s elapsed_ms=%s",
            current_request_id(),
            final_url,
            len(content_text),
            len(images),
            int((perf_counter() - started_at) * 1000),
        )
        return HuggingFaceArticle(
            title=title,
            url=final_url,
            published_at=link.published_at,
            author=_extract_author(doc),
            content_text=content_text,
            source_tags=_extract_source_tags(doc),
            important_images=images,
            list_rank=link.rank,
            rss_description=link.description,
        )
    except Exception as exc:
        logger.warning(
            "Hugging Face 文章详情抓取失败 request_id=%s url=%s error=%s",
            current_request_id(),
            link.url,
            exc,
            exc_info=True,
        )
        return None


def _fetch_details_parallel(links: list[RssArticleLink], settings: Settings) -> list[HuggingFaceArticle]:
    if not links:
        return []
    max_workers = min(len(links), max(1, settings.crawler_article_concurrency))
    started_at = perf_counter()
    details_by_url: dict[str, HuggingFaceArticle] = {}
    failed_count = 0
    logger.info(
        "开始并发抓取 Hugging Face 文章详情 request_id=%s article_count=%s concurrency=%s",
        current_request_id(),
        len(links),
        max_workers,
    )
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {}
        for link in links:
            context = copy_context()
            future = executor.submit(context.run, _fetch_article_detail, link, settings)
            future_map[future] = link
        for future in as_completed(future_map):
            link = future_map[future]
            try:
                detail = future.result()
            except Exception as exc:
                failed_count += 1
                logger.warning(
                    "Hugging Face 文章详情并发任务异常 request_id=%s url=%s error=%s",
                    current_request_id(),
                    link.url,
                    exc,
                    exc_info=True,
                )
                continue
            if detail:
                details_by_url[_normalize_url(detail.url)] = detail
            else:
                failed_count += 1
    ordered = [details_by_url[_normalize_url(link.url)] for link in links if _normalize_url(link.url) in details_by_url]
    logger.info(
        "Hugging Face 文章详情抓取完成 request_id=%s success_count=%s failed_count=%s elapsed_ms=%s",
        current_request_id(),
        len(ordered),
        failed_count,
        int((perf_counter() - started_at) * 1000),
    )
    return ordered


def _normalize_url(url: str) -> str:
    parsed = urlparse(url.strip())
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/') or '/'}"


def _stable_article_id(article: HuggingFaceArticle) -> str:
    slug = urlparse(article.url).path.rstrip("/").split("/")[-1]
    if slug:
        return slugify(slug, sha256_text(article.url)[:12])
    return sha256_text(f"{article.url}\n{article.title}\n{article.published_at}")[:16]


def _build_item(article: HuggingFaceArticle) -> CrawlItem:
    article_id = _stable_article_id(article)
    content_text = compact_text(article.content_text)
    content_hash = sha256_text(f"{article.title}\n{article.published_at}\n{content_text}")
    primary_image = _to_primary_image(article.important_images[0] if article.important_images else None)
    image_candidates = _to_image_candidates(article.important_images)
    product_key = extract_product_key(article.title, content_text)
    model_key = extract_model_key(article.title, content_text, product_key=product_key)
    version_key = extract_version_key(article.title)
    aggregation_metadata = build_aggregation_metadata(
        source_origin="third_party",
        aggregation_role="third_party_reference",
        product_key=product_key,
        model_key=model_key,
        version_key=version_key,
        relation_type="unknown",
        relation_confidence="low",
        relation_reason="Hugging Face Blog RSS 三方资讯源未做相关性筛选，系统端可结合标题、摘要和聚合键二次判断。",
        official_candidate_hints=[],
    )
    now = datetime.now(timezone(timedelta(hours=8))).isoformat()

    return CrawlItem(
        external_id=f"{SOURCE_NAME}:article:{article_id}",
        source_name=SOURCE_NAME,
        source_type="third_party_article",
        source_url=SOURCE_URL,
        original_url=article.url,
        title=article.title,
        summary=None,
        category="other",
        event_type="other",
        entities=[],
        tags=list(dict.fromkeys([PLATFORM, "三方资讯", "RSS", *article.source_tags[:8]])),
        published_at=article.published_at,
        author=article.author or PLATFORM,
        language="en",
        content_hash=content_hash,
        content_excerpt=excerpt(content_text, 1200),
        raw_content={
            "article_title": article.title,
            "article_url": article.url,
            "published_at": article.published_at,
            "author": article.author,
            "rss_description": article.rss_description,
            "full_text": content_text,
            "images": article.important_images,
            "source_tags": article.source_tags,
            "filter_policy": "no_relevance_filter_recent_24h_only",
        },
        key_points=[],
        technical_details=[],
        value_interpretation=None,
        impact_scope=[],
        risk_or_limitations=[],
        recommended_action=None,
        evidence_excerpts=[],
        information_gaps=[],
        content_depth="rich" if len(content_text) >= 1500 else "normal",
        primary_image=primary_image,
        image_candidates=image_candidates,
        metadata={
            "platform": PLATFORM,
            "source_rank": article.list_rank,
            "source_tags": article.source_tags,
            **aggregation_metadata,
            "duplicate_check": {"is_likely_duplicate": False, "reason": "未做三方相关性筛选"},
            "comment": None,
            "third_party_filter": {
                "is_relevant": True,
                "reason": "该信源按 RSS 最近 24 小时全量保留，不做 LLM/Agent/金融 AI 相关性筛选。",
                "matched_domains": [],
                "filter_source": "rss_recent_24h_no_filter",
            },
            "important_images": article.important_images,
            "important_image_urls": [image["url"] for image in article.important_images if image.get("url")],
            "primary_image_url": article.important_images[0]["url"] if article.important_images else None,
            "parse_method": "rss_feed_plus_httpx_trafilatura",
            "content_depth": "rich" if len(content_text) >= 1500 else "normal",
            "recent_window_hours": RECENT_WINDOW_HOURS,
            "crawled_at": now,
        },
        llm_status="skipped",
        processing_status="normalized",
    )


def _apply_request_limits(links: list[RssArticleLink]) -> list[RssArticleLink]:
    options = current_crawl_options()
    since_dt = _parse_iso_datetime(options.get("since"))
    if since_dt:
        before = len(links)
        links = [
            link
            for link in links
            if (published := _parse_iso_datetime(link.published_at)) and published >= since_dt
        ]
        logger.info(
            "Hugging Face RSS 按 since 二次过滤完成 request_id=%s before_count=%s after_count=%s since=%s",
            current_request_id(),
            before,
            len(links),
            since_dt.isoformat(),
        )
    max_items = options.get("max_items")
    if max_items:
        links = links[: max(1, int(max_items))]
    return links


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    started_at = perf_counter()
    logger.info(
        "Hugging Face RSS 三方信源抓取开始 request_id=%s source_url=%s recent_window_hours=%s",
        current_request_id(),
        SOURCE_URL,
        RECENT_WINDOW_HOURS,
    )
    try:
        with _http_client(settings) as client:
            feed_xml, final_url = _fetch_text(client, SOURCE_URL)
        links = _parse_feed(feed_xml)
        recent_links = _apply_request_limits(_filter_recent_links(links))
        logger.info(
            "Hugging Face RSS 抓取解析完成 request_id=%s final_url=%s feed_count=%s recent_count=%s",
            current_request_id(),
            final_url,
            len(links),
            len(recent_links),
        )
    except ParseError:
        raise
    except httpx.HTTPError as exc:
        logger.exception("Hugging Face RSS 访问失败 request_id=%s", current_request_id())
        raise CrawlError("无法访问 Hugging Face RSS") from exc

    if not recent_links:
        logger.info(
            "Hugging Face RSS 最近 24 小时无文章 request_id=%s elapsed_ms=%s",
            current_request_id(),
            int((perf_counter() - started_at) * 1000),
        )
        return []

    details = _fetch_details_parallel(recent_links, settings)
    items = [_build_item(detail) for detail in details]
    logger.info(
        "Hugging Face RSS 三方信源抓取完成 request_id=%s item_count=%s elapsed_ms=%s",
        current_request_id(),
        len(items),
        int((perf_counter() - started_at) * 1000),
    )
    return items
