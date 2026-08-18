from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any
from urllib.parse import urljoin

import httpx

from ..config import Settings
from ..log_context import current_crawl_options, current_request_id
from ..schemas import CrawlItem
from ..utils.aggregation import build_aggregation_metadata, extract_model_key, extract_version_key
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt, slugify
from ..utils.time_window import effective_since, format_for_log, is_recent_window_match
from .exceptions import CrawlError, ParseError


SOURCE_NAME = "glm_new_releases"
SOURCE_URL = "https://docs.bigmodel.cn/cn/update/new-releases"
MARKDOWN_URL = f"{SOURCE_URL}.md"
PLATFORM = "GLM"
AUTHOR = "智谱 AI"
logger = logging.getLogger("crawler")

UPDATE_RE = re.compile(
    r"<Update\s+label=\"(?P<label>[^\"]+)\"\s+description=\"(?P<description>[^\"]+)\"\s*>(?P<body>.*?)</Update>",
    re.DOTALL,
)
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


@dataclass(slots=True)
class GlmRelease:
    title: str
    published_at: str
    content_text: str
    original_url: str
    links: list[dict[str, str]]
    rank: int


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept": "text/markdown,text/plain,*/*",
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


def _fetch_markdown(settings: Settings) -> tuple[str, str]:
    with _http_client(settings) as client:
        response = client.get(MARKDOWN_URL)
        response.raise_for_status()
        return response.text, str(response.url)


def _date_to_iso(value: str) -> str | None:
    match = re.fullmatch(r"\s*(20\d{2})-(\d{1,2})-(\d{1,2})\s*", value)
    if not match:
        return None
    year, month, day = map(int, match.groups())
    return datetime(year, month, day, tzinfo=timezone(timedelta(hours=8))).isoformat()


def _anchor_for(label: str, duplicate_index: int) -> str:
    if duplicate_index <= 1:
        return label
    return f"{label}-{duplicate_index}"


def _clean_markdown_text(value: str) -> str:
    text = html.unescape(value or "")
    text = MARKDOWN_LINK_RE.sub(lambda match: match.group(1), text)
    text = re.sub(r"[*_`#>]+", "", text)
    text = re.sub(r"^\s*[-+*]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return compact_text(text)


def _extract_links(body: str) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in MARKDOWN_LINK_RE.finditer(body):
        text = re.sub(r"[*_`]+", "", html.unescape(match.group(1))).strip()
        href = html.unescape(match.group(2)).strip()
        if not href:
            continue
        url = urljoin(SOURCE_URL, href)
        if url in seen:
            continue
        seen.add(url)
        links.append({"title": text, "url": url})
    return links


def _parse_releases(markdown: str) -> list[GlmRelease]:
    releases: list[GlmRelease] = []
    label_counts: dict[str, int] = {}
    for match in UPDATE_RE.finditer(markdown):
        label = html.unescape(match.group("label")).strip()
        title = html.unescape(match.group("description")).strip()
        body = match.group("body").strip()
        published_at = _date_to_iso(label)
        if not title or not published_at:
            continue
        label_counts[label] = label_counts.get(label, 0) + 1
        content_text = compact_text(f"{title}\n{_clean_markdown_text(body)}")
        if len(content_text) < 30:
            continue
        releases.append(
            GlmRelease(
                title=title,
                published_at=published_at,
                content_text=content_text,
                original_url=f"{SOURCE_URL}#{_anchor_for(label, label_counts[label])}",
                links=_extract_links(body),
                rank=len(releases) + 1,
            )
        )
    if not releases:
        raise ParseError("GLM 新品发布页未解析到可用更新条目")
    logger.info("GLM 新品发布列表解析完成 request_id=%s release_count=%s", current_request_id(), len(releases))
    return releases


def _filter_recent(releases: list[GlmRelease]) -> list[GlmRelease]:
    options = current_crawl_options()
    since_dt = effective_since(options.get("since"))
    before = len(releases)
    releases = [
        release
        for release in releases
        if is_recent_window_match(release.published_at, since_dt=since_dt, date_only=True)
    ]
    max_items = options.get("max_items")
    if max_items:
        releases = releases[: max(1, int(max_items))]
    logger.info(
        "GLM 新品发布按日期级时间窗口过滤完成 request_id=%s before_count=%s after_count=%s since=%s",
        current_request_id(),
        before,
        len(releases),
        format_for_log(since_dt),
    )
    return releases


def _event_type(title: str) -> str:
    if any(keyword in title.lower() for keyword in ("plan", "团队版", "订阅", "平台")):
        return "product_update"
    return "model_update"


def _build_item(release: GlmRelease) -> CrawlItem:
    article_id = slugify(release.original_url.rsplit("#", 1)[-1], sha256_text(release.original_url)[:12])
    content_hash = sha256_text(f"{release.title}\n{release.published_at}\n{release.content_text}")
    product_key = "glm"
    version_key = extract_version_key(release.title)
    model_key = extract_model_key(release.title, release.content_text, product_key=product_key)
    content_depth = "normal" if len(release.content_text) >= 120 else "thin"
    aggregation_metadata = build_aggregation_metadata(
        source_origin="official",
        aggregation_role="official_anchor",
        product_key=product_key,
        model_key=model_key,
        version_key=version_key,
        relation_type="official",
        relation_confidence="high",
        relation_reason="GLM 官方新品发布源，作为三方内容聚合的官方锚点。",
    )
    return CrawlItem(
        external_id=f"{SOURCE_NAME}:release:{article_id}",
        source_name=SOURCE_NAME,
        source_type="official_changelog",
        source_url=SOURCE_URL,
        original_url=release.original_url,
        title=release.title,
        summary=None,
        category="llm",
        event_type=_event_type(release.title),
        entities=[AUTHOR, PLATFORM, model_key or product_key or PLATFORM],
        tags=[PLATFORM, AUTHOR, "官方发布", "大模型产品与平台"],
        published_at=release.published_at,
        author=AUTHOR,
        language="zh",
        content_hash=content_hash,
        content_excerpt=excerpt(release.content_text, 1200),
        raw_content={
            "release_title": release.title,
            "release_url": release.original_url,
            "published_at": release.published_at,
            "full_text": release.content_text,
            "links": release.links,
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
        primary_image=None,
        image_candidates=[],
        metadata={
            "platform": PLATFORM,
            "product": PLATFORM,
            "is_official": True,
            **aggregation_metadata,
            "source_section": "新品发布",
            "source_rank": release.rank,
            "article_slug": article_id,
            "content_depth": content_depth,
            "parse_method": "bigmodel_new_releases_markdown",
            "links": release.links,
            "important_images": [],
            "important_image_urls": [],
            "primary_image_url": None,
        },
        llm_status="skipped",
        processing_status="normalized",
    )


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    started_at = perf_counter()
    logger.info("GLM 新品发布官方信源抓取开始 request_id=%s source_url=%s", current_request_id(), SOURCE_URL)
    try:
        markdown, final_url = _fetch_markdown(settings)
        releases = _filter_recent(_parse_releases(markdown))
    except httpx.HTTPError as exc:
        logger.exception("GLM 新品发布访问失败 request_id=%s", current_request_id())
        raise CrawlError("无法访问 GLM 新品发布页面") from exc
    if not releases:
        logger.info("GLM 新品发布当前时间窗口无文章 request_id=%s elapsed_ms=%s", current_request_id(), int((perf_counter() - started_at) * 1000))
        return []
    items = [_build_item(release) for release in releases]
    logger.info(
        "GLM 新品发布官方信源抓取完成 request_id=%s item_count=%s final_url=%s elapsed_ms=%s",
        current_request_id(),
        len(items),
        final_url,
        int((perf_counter() - started_at) * 1000),
    )
    return items
