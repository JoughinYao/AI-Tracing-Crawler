from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin, urlparse

import httpx
import trafilatura
from lxml import html as lxml_html

from ..config import Settings
from ..log_context import current_request_id
from ..schemas import CrawlItem
from ..utils.aggregation import build_aggregation_metadata, extract_model_key, extract_product_key, extract_version_key
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt, slugify
from ..utils.time_window import is_recent_datetime
from .exceptions import CrawlError, ParseError


SOURCE_NAME = "bytedance_seed_blog"
SOURCE_URL = "https://seed.bytedance.com/zh/blog?order_desc=true&offset=36"
PLATFORM = "ByteDance Seed"
SOURCE_SECTION = "Blog"

logger = logging.getLogger("crawler")


@dataclass(slots=True)
class SeedArticleLink:
    article_id: str
    title: str
    title_key: str
    abstract: str | None
    url: str
    published_at: str | None
    author: str | None
    research_areas: list[str]
    cover: str | None
    thumbnail: str | None
    rank: int


@dataclass(slots=True)
class SeedArticle:
    article_id: str
    title: str
    title_key: str
    abstract: str | None
    url: str
    published_at: str | None
    author: str | None
    research_areas: list[str]
    content_text: str
    important_images: list[dict[str, str | int | None]]
    list_rank: int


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


def _extract_router_data(page_html: str) -> dict:
    match = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", page_html, re.S)
    if not match:
        raise ParseError("Seed 页面未找到 _ROUTER_DATA")
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise ParseError("Seed 页面 _ROUTER_DATA 解析失败") from exc
    if not isinstance(data, dict):
        raise ParseError("Seed 页面 _ROUTER_DATA 结构异常")
    return data


def _page_loader(data: dict, suffix: str) -> dict:
    loader_data = data.get("loaderData")
    if not isinstance(loader_data, dict):
        raise ParseError("Seed 页面 loaderData 结构异常")
    for key, value in loader_data.items():
        if str(key).endswith(suffix) and isinstance(value, dict):
            return value
    raise ParseError(f"Seed 页面未找到 {suffix} loader")


def _ms_to_iso(value: object) -> str | None:
    if value in (None, ""):
        return None
    try:
        timestamp = int(value) / 1000
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(timestamp, timezone(timedelta(hours=8))).isoformat()


def _clean_title(value: object) -> str:
    return re.sub(r"\s+", " ", compact_text(str(value or ""))).strip()


def _extract_research_areas(meta: dict) -> list[str]:
    rows = meta.get("ResearchArea")
    if not isinstance(rows, list):
        return []
    areas: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        label = _clean_title(row.get("ResearchAreaNameZh") or row.get("ResearchAreaName"))
        if label:
            areas.append(label)
    return areas


def _article_url(title_key: str) -> str:
    return f"https://seed.bytedance.com/zh/blog/{quote(title_key)}"


def _extract_first_article_link(index_html: str) -> SeedArticleLink:
    data = _extract_router_data(index_html)
    page = _page_loader(data, "/blog/page")
    article_list = page.get("article_list")
    if not isinstance(article_list, list) or not article_list:
        raise ParseError("Seed Blog 列表未解析到文章")

    first = article_list[0]
    if not isinstance(first, dict):
        raise ParseError("Seed Blog 第一条文章结构异常")

    meta = first.get("ArticleMeta") if isinstance(first.get("ArticleMeta"), dict) else {}
    content = first.get("ArticleSubContentZh") if isinstance(first.get("ArticleSubContentZh"), dict) else {}
    title = _clean_title(content.get("Title"))
    title_key = _clean_title(content.get("TitleKey"))
    article_id = _clean_title(meta.get("ArticleID") or meta.get("ID"))
    if not title or not title_key or not article_id:
        raise ParseError("Seed Blog 第一条文章缺少标题、TitleKey 或 ArticleID")

    cover = _clean_title(content.get("Cover") or meta.get("Cover")) or None
    thumbnail = _clean_title(content.get("Thumbnail") or meta.get("Thumbnail")) or None
    link = SeedArticleLink(
        article_id=article_id,
        title=title,
        title_key=title_key,
        abstract=_clean_title(content.get("Abstract")) or None,
        url=_article_url(title_key),
        published_at=_ms_to_iso(meta.get("PublishDate")),
        author=_clean_title(meta.get("Author")) or None,
        research_areas=_extract_research_areas(meta),
        cover=cover,
        thumbnail=thumbnail,
        rank=1,
    )
    logger.info(
        "Seed Blog 列表解析完成 request_id=%s article_id=%s title=%s published_at=%s",
        current_request_id(),
        link.article_id,
        link.title,
        link.published_at,
    )
    return link


def _extract_article_payload(article_html: str) -> dict:
    data = _extract_router_data(article_html)
    page = _page_loader(data, "/blog/(id)/page")
    payload = page.get("data")
    if not isinstance(payload, dict) or not isinstance(payload.get("article"), dict):
        raise ParseError("Seed Blog 详情页未解析到 article")
    return payload["article"]


def _text_from_content_html(content_html: str) -> str:
    if not content_html:
        return ""
    text = trafilatura.extract(
        content_html,
        include_tables=True,
        include_comments=False,
        favor_recall=True,
    )
    if text:
        return compact_text(text)
    try:
        doc = lxml_html.fromstring(f"<article>{content_html}</article>")
    except (ValueError, lxml_html.ParserError):
        return compact_text(re.sub(r"<[^>]+>", " ", content_html))
    return compact_text(doc.text_content() or "")


def _image_reason(source: str) -> str:
    if source == "cover":
        return "文章封面图，适合作为详情页主图"
    if source == "thumbnail":
        return "文章缩略图，作为封面候选补充"
    return "正文图片，和文章内容直接相关"


def _to_image(url: str, *, source: str, index: int, alt: str | None = None) -> dict[str, str | int | None]:
    return {
        "url": url,
        "alt": alt,
        "source": source,
        "score": max(60, 96 - index * 6) if source == "cover" else max(45, 82 - index * 5),
        "reason": _image_reason(source),
    }


def _extract_images(content_html: str, base_url: str, link: SeedArticleLink) -> list[dict[str, str | int | None]]:
    images: list[dict[str, str | int | None]] = []
    seen: set[str] = set()

    for source, url in (("cover", link.cover), ("thumbnail", link.thumbnail)):
        if not url or url in seen:
            continue
        seen.add(url)
        images.append(_to_image(url, source=source, index=len(images), alt=link.title))

    try:
        doc = lxml_html.fromstring(f"<article>{content_html}</article>")
    except (ValueError, lxml_html.ParserError):
        doc = None
    if doc is not None:
        for img in doc.xpath("//img"):
            src = (
                img.get("src")
                or img.get("data-src")
                or img.get("data-original")
                or img.get("data-lazy-src")
                or ""
            ).strip()
            if not src:
                continue
            src = urljoin(base_url, src)
            if src in seen:
                continue
            seen.add(src)
            alt = _clean_title(img.get("alt")) or link.title
            images.append(_to_image(src, source="article_image", index=len(images), alt=alt))

    for raw_url in re.findall(r"https?://[^\"'<>\\s)]+", content_html):
        clean_url = raw_url.rstrip(".,;")
        if not re.search(r"\.(?:png|jpe?g|webp|gif)(?:\?|$)", clean_url, re.I):
            continue
        if clean_url in seen:
            continue
        seen.add(clean_url)
        images.append(_to_image(clean_url, source="article_image", index=len(images), alt=link.title))

    return images[:8]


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
        "confidence": "high" if image.get("source") == "cover" else "medium",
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


def _fetch_article_detail(client: httpx.Client, link: SeedArticleLink) -> SeedArticle:
    article_html, final_url = _fetch_html(client, link.url)
    payload = _extract_article_payload(article_html)
    content_html = str(payload.get("ContentZh") or "")
    text = _text_from_content_html(content_html)
    if not text and link.abstract:
        text = link.abstract
    if len(text) < 80:
        raise ParseError("Seed Blog 第一条文章正文过短")

    sub_article = payload.get("SubArticle") if isinstance(payload.get("SubArticle"), dict) else {}
    meta = sub_article.get("ArticleMeta") if isinstance(sub_article.get("ArticleMeta"), dict) else {}
    sub_content = sub_article.get("ArticleSubContentZh") if isinstance(sub_article.get("ArticleSubContentZh"), dict) else {}
    title = _clean_title(sub_content.get("Title")) or link.title
    article = SeedArticle(
        article_id=_clean_title(meta.get("ArticleID") or link.article_id),
        title=title,
        title_key=_clean_title(sub_content.get("TitleKey")) or link.title_key,
        abstract=_clean_title(sub_content.get("Abstract")) or link.abstract,
        url=final_url,
        published_at=_ms_to_iso(meta.get("PublishDate")) or link.published_at,
        author=_clean_title(meta.get("Author")) or link.author or PLATFORM,
        research_areas=_extract_research_areas(meta) or link.research_areas,
        content_text=text,
        important_images=_extract_images(content_html, final_url, link),
        list_rank=link.rank,
    )
    logger.info(
        "Seed Blog 详情抓取完成 request_id=%s article_id=%s url=%s chars=%s image_count=%s",
        current_request_id(),
        article.article_id,
        final_url,
        len(article.content_text),
        len(article.important_images),
    )
    return article


def _stable_article_id(article: SeedArticle) -> str:
    if article.article_id:
        return article.article_id
    slug = urlparse(article.url).path.rstrip("/").split("/")[-1]
    return slugify(slug, sha256_text(article.url)[:12])


def _build_item(article: SeedArticle) -> CrawlItem:
    content_hash = sha256_text(f"{article.title}\n{article.published_at or ''}\n{article.content_text}")
    primary_image = _to_primary_image(article.important_images[0] if article.important_images else None)
    image_candidates = _to_image_candidates(article.important_images)
    product_key = extract_product_key(article.title, article.content_text, fallback="seed")
    # Seed 官方文章正文里常有评测分数、次数等普通数字，版本号只从标题提取更稳。
    version_key = extract_version_key(article.title)
    model_key = extract_model_key(article.title, article.content_text, product_key=product_key)
    aggregation_metadata = build_aggregation_metadata(
        source_origin="official",
        aggregation_role="official_anchor",
        product_key=product_key,
        model_key=model_key,
        version_key=version_key,
        relation_type="official",
        relation_confidence="high",
        relation_reason="ByteDance Seed 官方 Blog 源，作为三方内容聚合的官方锚点。",
    )
    article_id = _stable_article_id(article)
    content_depth = "rich" if len(article.content_text) >= 1500 else "normal"
    research_tags = article.research_areas or ["模型发布"]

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
        entities=[PLATFORM, model_key or product_key or "Seed"],
        tags=[PLATFORM, "官方博客", *research_tags],
        published_at=article.published_at,
        author=article.author or PLATFORM,
        language="zh",
        content_hash=content_hash,
        content_excerpt=excerpt(article.content_text, 1200),
        raw_content={
            "article_id": article.article_id,
            "article_title": article.title,
            "article_url": article.url,
            "published_at": article.published_at,
            "abstract": article.abstract,
            "research_areas": article.research_areas,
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
            "product": "Seed",
            "is_official": True,
            **aggregation_metadata,
            "source_section": SOURCE_SECTION,
            "source_rank": article.list_rank,
            "article_id": article.article_id,
            "article_slug": article.title_key,
            "abstract": article.abstract,
            "research_areas": article.research_areas,
            "content_depth": content_depth,
            "parse_method": "router_data_plus_trafilatura",
            "important_images": article.important_images,
            "important_image_urls": [image["url"] for image in article.important_images if image.get("url")],
            "primary_image_url": article.important_images[0]["url"] if article.important_images else None,
        },
        llm_status="skipped",
        processing_status="normalized",
    )


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    timeout = max(10, settings.crawler_timeout_ms / 1000)
    logger.info("Seed Blog 官方信源抓取开始 request_id=%s source_url=%s limit=1", current_request_id(), SOURCE_URL)
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=_headers()) as client:
            index_html, final_url = _fetch_html(client, SOURCE_URL)
            logger.info(
                "Seed Blog 列表页抓取完成 request_id=%s final_url=%s html_chars=%s",
                current_request_id(),
                final_url,
                len(index_html),
            )
            link = _extract_first_article_link(index_html)
            article = _fetch_article_detail(client, link)
    except ParseError:
        raise
    except httpx.HTTPError as exc:
        logger.exception("Seed Blog 页面访问失败 request_id=%s", current_request_id())
        raise CrawlError("无法访问 Seed Blog 页面") from exc

    item = _build_item(article)
    if not is_recent_datetime(article.published_at):
        logger.info(
            "Seed Blog 最近 24 小时无新文章 request_id=%s published_at=%s",
            current_request_id(),
            article.published_at,
        )
        return []
    logger.info(
        "Seed Blog 官方信源抓取完成 request_id=%s item_count=1 external_id=%s",
        current_request_id(),
        item.external_id,
    )
    return [item]
