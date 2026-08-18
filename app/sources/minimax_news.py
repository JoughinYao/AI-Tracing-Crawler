from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import sleep
from urllib.parse import urljoin, urlparse

import httpx
import trafilatura
from DrissionPage import ChromiumOptions, ChromiumPage
from lxml import html as lxml_html

from ..config import Settings
from ..log_context import current_crawl_options, current_request_id
from ..schemas import CrawlItem
from ..utils.aggregation import build_aggregation_metadata, extract_model_key, extract_version_key
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt, slugify
from ..utils.time_window import effective_since, format_for_log, is_date_only_timestamp, is_recent_window_match
from .exceptions import CrawlError, ParseError


SOURCE_NAME = "minimax_news"
SOURCE_URL = "https://www.minimaxi.com/news"
PLATFORM = "MiniMax"
logger = logging.getLogger("crawler")


@dataclass(slots=True)
class MiniMaxArticleLink:
    title: str
    url: str
    rank: int


@dataclass(slots=True)
class MiniMaxArticle:
    title: str
    url: str
    published_at: str | None
    content_text: str
    important_images: list[dict[str, str | int | None]]
    list_rank: int


def _cn_tz_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    date_only = bool(re.fullmatch(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}", text))
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)) if date_only else timezone.utc)
        return parsed
    except ValueError:
        return None


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }


def _fetch_html(client: httpx.Client, url: str) -> tuple[str, str]:
    response = client.get(url)
    response.raise_for_status()
    return response.text, str(response.url)


def _fetch_index_html_browser(settings: Settings) -> tuple[str, str]:
    options = ChromiumOptions()
    options.headless(True)
    options.set_load_mode("none")
    seconds = max(5, settings.crawler_timeout_ms // 1000)
    options.set_timeouts(base=seconds, page_load=seconds, script=seconds)
    if settings.crawler_proxy_server:
        options.set_proxy(settings.crawler_proxy_server)

    page = ChromiumPage(options)
    try:
        page.get(SOURCE_URL)
        sleep(max(2, settings.crawler_render_wait_ms / 1000))
        return page.html, page.url
    finally:
        page.quit()


def _clean_title(value: str) -> str:
    text = compact_text(value)
    return re.sub(r"\s+", " ", text).strip()


def _title_from_anchor_text(value: str) -> str:
    text = _clean_title(value)
    text = re.sub(r"^文章\s+", "", text)
    text = re.sub(r"^20\d{2}-\d{2}-\d{2}\s+", "", text)
    text = re.sub(r"\s*阅读更多\s*$", "", text)
    return text.strip()


def _extract_article_links(index_html: str) -> list[MiniMaxArticleLink]:
    doc = lxml_html.fromstring(index_html)
    article_map: dict[str, MiniMaxArticleLink] = {}
    news_card_urls: set[str] = set()
    rank = 0
    for anchor in doc.xpath('//a[@href]'):
        href = (anchor.get("href") or "").strip()
        url = urljoin(SOURCE_URL, href)
        path = urlparse(url).path
        if not re.search(r"^/news/[^/?#]+$", path, re.IGNORECASE):
            continue
        raw_text = _clean_title(anchor.text_content() or "")
        # The navigation menu also contains /news/... links. Real news cards
        # on this page include dates, so prefer those and fall back only if no
        # dated links are available.
        is_news_card = bool(re.search(r"20\d{2}-\d{2}-\d{2}", raw_text))
        title = _title_from_anchor_text(raw_text)
        if not title:
            continue
        if is_news_card:
            news_card_urls.add(url)
        if url in article_map:
            if is_news_card:
                article_map[url].title = title
            continue
        rank += 1
        article_map[url] = MiniMaxArticleLink(title=title, url=url, rank=rank)

    if news_card_urls:
        links = [link for link in article_map.values() if link.url in news_card_urls]
    else:
        links = list(article_map.values())

    logger.info(
        "MiniMax 新闻列表解析完成 request_id=%s article_count=%s",
        current_request_id(),
        len(links),
    )
    if not links:
        raise ParseError("MiniMax 新闻列表页未解析到文章链接")
    return links


def _iter_json_ld(doc) -> list[dict]:
    rows: list[dict] = []
    for script in doc.xpath('//script[@type="application/ld+json"]'):
        text = script.text or ""
        if not text.strip():
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            graph = data.get("@graph")
            if isinstance(graph, list):
                rows.extend(item for item in graph if isinstance(item, dict))
            else:
                rows.append(data)
    return rows


def _extract_news_article_schema(doc) -> dict:
    for row in _iter_json_ld(doc):
        row_type = row.get("@type")
        if row_type == "NewsArticle" or (isinstance(row_type, list) and "NewsArticle" in row_type):
            return row
    return {}


def _extract_title(doc, fallback: str) -> str:
    schema = _extract_news_article_schema(doc)
    schema_title = _clean_title(str(schema.get("headline") or ""))
    if schema_title:
        return schema_title
    for selector in ("//h1[1]//text()", '//meta[@property="og:title"]/@content', "//title/text()"):
        values = [_clean_title(str(text)) for text in doc.xpath(selector) if _clean_title(str(text))]
        if values:
            return values[0].split(" - ", 1)[0].strip()
    return fallback


def _extract_published_at(doc) -> str | None:
    schema = _extract_news_article_schema(doc)
    for key in ("datePublished", "dateModified"):
        parsed = _parse_iso_datetime(str(schema.get(key) or ""))
        if parsed:
            return parsed.isoformat()
    for selector in (
        '//meta[@property="article:published_time"]/@content',
        '//meta[@name="publishdate"]/@content',
        "//time/@datetime",
        "//time//text()",
    ):
        for value in doc.xpath(selector):
            parsed = _parse_iso_datetime(str(value))
            if parsed:
                return parsed.isoformat()
    return None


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
    )
    return not any(token in lower for token in blocked)


def _score_image(src: str, alt: str, index: int) -> tuple[int, str]:
    lower = f"{src} {alt}".lower()
    if any(token in lower for token in ("benchmark", "score", "eval", "table", "chart")):
        return 100, "正文评测或图表类图片"
    if any(token in lower for token in ("speech", "audio", "voice", "model", "minimax")):
        return 92, "正文产品或模型相关图片"
    return max(55, 88 - index * 4), "正文内容图片"


def _extract_images(article_html: str, base_url: str) -> list[dict[str, str | int | None]]:
    doc = lxml_html.fromstring(article_html)
    images: list[dict[str, str | int | None]] = []
    seen: set[str] = set()
    for index, img in enumerate(doc.xpath("//main//img | //article//img | //body//img")):
        src = (
            img.get("src")
            or img.get("data-src")
            or img.get("data-original")
            or img.get("data-lazy-src")
            or ""
        ).strip()
        if not src:
            srcset = img.get("srcset") or img.get("srcSet") or ""
            src = srcset.split(" ", 1)[0].strip()
        if not src:
            continue
        src = urljoin(base_url, src)
        if src in seen:
            continue
        alt = _clean_title(img.get("alt") or "")
        if not _is_important_image(src, alt):
            continue
        seen.add(src)
        score, reason = _score_image(src, alt, index)
        images.append({"url": src, "alt": alt or None, "source": "article_image", "score": score, "reason": reason})
    return sorted(images, key=lambda item: int(item.get("score") or 0), reverse=True)[:8]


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
        "confidence": "medium",
    }


def _to_image_candidates(images: list[dict[str, str | int | None]]) -> list[dict[str, str | int | float | None]]:
    return [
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
        for index, image in enumerate(images)
    ]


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
    for selector in ("string(//main)", "string(//article)", "string(//body)"):
        body_text = compact_text(doc.xpath(selector) or "")
        if len(body_text) >= 200:
            return body_text
    return ""


def _fetch_article_detail(client: httpx.Client, link: MiniMaxArticleLink) -> MiniMaxArticle | None:
    started_at = datetime.now()
    try:
        article_html, final_url = _fetch_html(client, link.url)
        doc = lxml_html.fromstring(article_html)
        title = _extract_title(doc, link.title)
        content_text = _extract_text(article_html)
        if len(content_text) < 120:
            logger.warning(
                "MiniMax 新闻正文过短，跳过 request_id=%s url=%s chars=%s",
                current_request_id(),
                final_url,
                len(content_text),
            )
            return None
        images = _extract_images(article_html, final_url)
        logger.info(
            "MiniMax 新闻详情抓取完成 request_id=%s url=%s chars=%s image_count=%s elapsed_ms=%s",
            current_request_id(),
            final_url,
            len(content_text),
            len(images),
            int((datetime.now() - started_at).total_seconds() * 1000),
        )
        return MiniMaxArticle(
            title=title,
            url=final_url,
            published_at=_extract_published_at(doc),
            content_text=content_text,
            important_images=images,
            list_rank=link.rank,
        )
    except httpx.HTTPError as exc:
        logger.warning("MiniMax 新闻详情访问失败 request_id=%s url=%s error=%s", current_request_id(), link.url, exc)
        return None


def _apply_request_limits(articles: list[MiniMaxArticle]) -> list[MiniMaxArticle]:
    options = current_crawl_options()
    since_dt = effective_since(options.get("since"))
    before = len(articles)
    articles = [
        article
        for article in articles
        if is_recent_window_match(
            article.published_at,
            since_dt=since_dt,
            date_only=is_date_only_timestamp(article.published_at),
        )
    ]
    logger.info(
        "MiniMax 新闻按时间窗口过滤完成 request_id=%s before_count=%s after_count=%s since=%s",
        current_request_id(),
        before,
        len(articles),
        format_for_log(since_dt),
    )
    return articles


def _stable_article_id(article: MiniMaxArticle) -> str:
    slug = urlparse(article.url).path.rstrip("/").split("/")[-1]
    if slug:
        return slugify(slug, sha256_text(article.url)[:12])
    return sha256_text(f"{article.url}\n{article.title}\n{article.published_at or ''}")[:16]


def _build_item(article: MiniMaxArticle) -> CrawlItem:
    content_hash = sha256_text(f"{article.title}\n{article.published_at or ''}\n{article.content_text}")
    primary_image = _to_primary_image(article.important_images[0] if article.important_images else None)
    image_candidates = _to_image_candidates(article.important_images)
    product_key = "minimax"
    version_key = extract_version_key(article.title)
    model_key = extract_model_key(article.title, product_key=product_key)
    aggregation_metadata = build_aggregation_metadata(
        source_origin="official",
        aggregation_role="official_anchor",
        product_key=product_key,
        model_key=model_key,
        version_key=version_key,
        relation_type="official",
        relation_confidence="high",
        relation_reason="MiniMax 官方新闻源，作为三方内容聚合的官方锚点。",
    )
    article_id = _stable_article_id(article)

    return CrawlItem(
        external_id=f"{SOURCE_NAME}:article:{article_id}",
        source_name=SOURCE_NAME,
        source_type="official_changelog",
        source_url=SOURCE_URL,
        original_url=article.url,
        title=article.title,
        summary=None,
        category="llm",
        event_type="product_update",
        entities=[PLATFORM, model_key or product_key or PLATFORM],
        tags=[PLATFORM, "官方新闻", "大模型产品与平台"],
        published_at=article.published_at,
        author=PLATFORM,
        language="zh",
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
        content_depth="rich" if len(article.content_text) >= 1500 else "normal",
        primary_image=primary_image,
        image_candidates=image_candidates,
        metadata={
            "platform": PLATFORM,
            "product": PLATFORM,
            "is_official": True,
            **aggregation_metadata,
            "source_section": "News",
            "source_rank": article.list_rank,
            "content_depth": "rich" if len(article.content_text) >= 1500 else "normal",
            "parse_method": "httpx_plus_trafilatura",
            "important_images": article.important_images,
            "important_image_urls": [image["url"] for image in article.important_images if image.get("url")],
            "primary_image_url": article.important_images[0]["url"] if article.important_images else None,
        },
        llm_status="skipped",
        processing_status="normalized",
    )


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    timeout = max(10, settings.crawler_timeout_ms / 1000)
    options = current_crawl_options()
    max_items = int(options.get("max_items") or 10)
    max_candidates = max(max_items * 2, 10)

    logger.info(
        "MiniMax 新闻信源抓取开始 request_id=%s source_url=%s max_candidates=%s max_items=%s",
        current_request_id(),
        SOURCE_URL,
        max_candidates,
        max_items,
    )
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=_headers()) as client:
            try:
                index_html, final_url = _fetch_index_html_browser(settings)
                parse_method = "drissionpage_browser"
            except Exception:
                logger.warning("MiniMax 新闻列表页浏览器渲染失败，回退 httpx request_id=%s", current_request_id(), exc_info=True)
                index_html, final_url = _fetch_html(client, SOURCE_URL)
                parse_method = "httpx"
            logger.info(
                "MiniMax 新闻列表页抓取完成 request_id=%s final_url=%s html_chars=%s parse_method=%s",
                current_request_id(),
                final_url,
                len(index_html),
                parse_method,
            )
            links = _extract_article_links(index_html)[:max_candidates]
            articles = [
                article
                for link in links
                if (article := _fetch_article_detail(client, link)) is not None
            ]
    except ParseError:
        raise
    except httpx.HTTPError as exc:
        logger.exception("MiniMax 新闻列表页访问失败 request_id=%s", current_request_id())
        raise CrawlError("无法访问 MiniMax 新闻页面") from exc

    articles = _apply_request_limits(articles)
    items: list[CrawlItem] = []
    seen: set[str] = set()
    for article in articles:
        item = _build_item(article)
        if item.external_id in seen:
            continue
        seen.add(item.external_id)
        items.append(item)
        if len(items) >= max_items:
            break

    logger.info(
        "MiniMax 新闻信源抓取完成 request_id=%s raw_article_count=%s item_count=%s",
        current_request_id(),
        len(articles),
        len(items),
    )
    return items
