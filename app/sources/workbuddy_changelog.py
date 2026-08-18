from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any

import httpx
from lxml import html as lxml_html

from ..config import Settings
from ..log_context import current_crawl_options, current_request_id
from ..schemas import CrawlItem
from ..utils.aggregation import build_aggregation_metadata, extract_version_key
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt, slugify
from ..utils.time_window import effective_since, format_for_log, is_recent_window_match
from .exceptions import CrawlError, ParseError


SOURCE_NAME = "workbuddy_changelog"
SOURCE_URL = "https://www.workbuddy.cn/docs/workbuddy/Changelog"
PLATFORM = "WorkBuddy"
AUTHOR = "腾讯云 CodeBuddy"
logger = logging.getLogger("crawler")

TITLE_RE = re.compile(r"(?P<version>\d+(?:\.\d+)+)\s*版本发布.*?[（(](?P<date>20\d{2}-\d{1,2}-\d{1,2})[）)]")


@dataclass(slots=True)
class WorkBuddyRelease:
    title: str
    version: str
    published_at: str
    content_text: str
    bullet_points: list[str]
    rank: int


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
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


def _fetch_html(settings: Settings) -> tuple[str, str]:
    with _http_client(settings) as client:
        response = client.get(SOURCE_URL)
        response.raise_for_status()
        return response.text, str(response.url)


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", compact_text(str(value or ""))).strip()


def _date_to_iso(value: str) -> str | None:
    match = re.fullmatch(r"\s*(20\d{2})-(\d{1,2})-(\d{1,2})\s*", value)
    if not match:
        return None
    year, month, day = map(int, match.groups())
    return datetime(year, month, day, tzinfo=timezone(timedelta(hours=8))).isoformat()


def _parse_releases(page_html: str) -> list[WorkBuddyRelease]:
    doc = lxml_html.fromstring(page_html)
    releases: list[WorkBuddyRelease] = []
    for h2 in doc.xpath('//main//h2 | //div[contains(@class, "vp-doc")]//h2'):
        title = _clean_text(h2.xpath("string(.)"))
        title = title.replace("\u200b", "").strip()
        match = TITLE_RE.search(title)
        if not match:
            continue
        published_at = _date_to_iso(match.group("date"))
        if not published_at:
            continue
        bullet_points: list[str] = []
        node = h2.getnext()
        while node is not None and node.tag not in {"h1", "h2"}:
            if node.tag == "ul":
                bullet_points.extend(_clean_text(li.xpath("string(.)")) for li in node.xpath(".//li"))
                break
            node = node.getnext()
        bullet_points = [point for point in bullet_points if point]
        if not bullet_points:
            continue
        content_text = compact_text(f"{title}\n" + "\n".join(f"- {point}" for point in bullet_points))
        releases.append(
            WorkBuddyRelease(
                title=title,
                version=match.group("version"),
                published_at=published_at,
                content_text=content_text,
                bullet_points=bullet_points,
                rank=len(releases) + 1,
            )
        )
    if not releases:
        raise ParseError("WorkBuddy 更新日志未解析到可用版本条目")
    logger.info("WorkBuddy 更新日志解析完成 request_id=%s release_count=%s", current_request_id(), len(releases))
    return releases


def _filter_recent(releases: list[WorkBuddyRelease]) -> list[WorkBuddyRelease]:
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
        "WorkBuddy 更新日志按日期级时间窗口过滤完成 request_id=%s before_count=%s after_count=%s since=%s",
        current_request_id(),
        before,
        len(releases),
        format_for_log(since_dt),
    )
    return releases


def _build_item(release: WorkBuddyRelease) -> CrawlItem:
    article_id = slugify(f"v{release.version}-{release.published_at[:10]}", sha256_text(release.title)[:12])
    content_hash = sha256_text(f"{release.title}\n{release.published_at}\n{release.content_text}")
    version_key = extract_version_key(release.title)
    aggregation_metadata = build_aggregation_metadata(
        source_origin="official",
        aggregation_role="official_anchor",
        product_key="workbuddy",
        model_key="workbuddy",
        version_key=version_key,
        relation_type="official",
        relation_confidence="high",
        relation_reason="WorkBuddy 官方更新日志源，作为三方内容聚合的官方锚点。",
    )
    content_depth = "rich" if len(release.bullet_points) >= 12 else "normal"
    return CrawlItem(
        external_id=f"{SOURCE_NAME}:release:{article_id}",
        source_name=SOURCE_NAME,
        source_type="official_changelog",
        source_url=SOURCE_URL,
        original_url=SOURCE_URL,
        title=release.title,
        summary=None,
        category="agent",
        event_type="release",
        entities=[PLATFORM, AUTHOR],
        tags=[PLATFORM, AUTHOR, "官方更新日志", "Agent 产品与应用"],
        published_at=release.published_at,
        author=AUTHOR,
        language="zh",
        content_hash=content_hash,
        content_excerpt=excerpt(release.content_text, 1200),
        raw_content={
            "release_title": release.title,
            "release_url": SOURCE_URL,
            "version": release.version,
            "published_at": release.published_at,
            "full_text": release.content_text,
            "bullet_points": release.bullet_points,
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
            "source_section": "Changelog",
            "source_rank": release.rank,
            "version": release.version,
            "article_slug": article_id,
            "content_depth": content_depth,
            "date_precision": "date",
            "parse_method": "workbuddy_vitepress_changelog",
            "important_images": [],
            "important_image_urls": [],
            "primary_image_url": None,
        },
        llm_status="skipped",
        processing_status="normalized",
    )


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    started_at = perf_counter()
    logger.info("WorkBuddy 官方更新日志抓取开始 request_id=%s source_url=%s", current_request_id(), SOURCE_URL)
    try:
        page_html, final_url = _fetch_html(settings)
        releases = _filter_recent(_parse_releases(page_html))
    except httpx.HTTPError as exc:
        logger.exception("WorkBuddy 更新日志访问失败 request_id=%s", current_request_id())
        raise CrawlError("无法访问 WorkBuddy 更新日志页面") from exc
    if not releases:
        logger.info("WorkBuddy 当前时间窗口无更新 request_id=%s elapsed_ms=%s", current_request_id(), int((perf_counter() - started_at) * 1000))
        return []
    items = [_build_item(release) for release in releases]
    logger.info(
        "WorkBuddy 官方更新日志抓取完成 request_id=%s item_count=%s final_url=%s elapsed_ms=%s",
        current_request_id(),
        len(items),
        final_url,
        int((perf_counter() - started_at) * 1000),
    )
    return items
