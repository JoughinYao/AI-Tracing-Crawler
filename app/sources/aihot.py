from __future__ import annotations

import logging
from dataclasses import dataclass
from time import perf_counter
from typing import Any

import httpx

from ..config import Settings
from ..log_context import current_crawl_options, current_request_id
from ..schemas import CrawlItem
from ..utils.hashing import sha256_text
from ..utils.text import compact_text
from ..utils.time_window import effective_since, format_for_log, is_recent_window_match, parse_datetime
from .exceptions import CrawlError, ParseError
from .third_party_articles import (
    ArticleDetail,
    ThirdPartySourceConfig,
    _build_item,
    _filter_relevant_articles,
    _stable_article_id,
)


SOURCE_NAME = "aihot"
SOURCE_URL = "https://aihot.virxact.com/daily"
DAILY_API_URL = "https://aihot.virxact.com/api/v1/dailies/latest"
PLATFORM = "AIHOT"
logger = logging.getLogger("crawler")


@dataclass(slots=True)
class DailyCandidate:
    title: str
    summary: str
    section: str
    source_name: str
    aihot_url: str | None
    original_url: str | None
    published_at: str | None
    rank: int


def _headers() -> dict[str, str]:
    return {
        "User-Agent": "AI-Tracing-Crawler/1.0 (+https://aihot.virxact.com/daily)",
        "Accept": "application/json",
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


def _fetch_daily_payload(settings: Settings) -> dict[str, Any]:
    with _http_client(settings) as client:
        response = client.get(DAILY_API_URL)
        response.raise_for_status()
        return response.json()


def _clean_text(value: Any) -> str:
    return compact_text(str(value or "")).strip()


def _parse_daily_candidates(payload: dict[str, Any]) -> tuple[list[DailyCandidate], dict[str, Any]]:
    report = payload.get("report")
    if not isinstance(report, dict):
        raise ParseError("AIHOT daily API 返回结构缺少 report")

    generated_at = _clean_text(report.get("generatedAt")) or None
    window_end = _clean_text(report.get("windowEnd")) or None
    published_at = generated_at or window_end
    sections = report.get("sections")
    if not isinstance(sections, list):
        raise ParseError("AIHOT daily API 返回结构缺少 sections")

    candidates: list[DailyCandidate] = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        section_label = _clean_text(section.get("label")) or "unknown"
        rows = section.get("items")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = _clean_text(row.get("title"))
            summary = _clean_text(row.get("summary"))
            links = row.get("links") if isinstance(row.get("links"), dict) else {}
            source = row.get("source") if isinstance(row.get("source"), dict) else {}
            original_url = _clean_text(links.get("original")) or None
            aihot_url = _clean_text(links.get("aihot")) or None
            if not title or not (summary or original_url or aihot_url):
                continue
            candidates.append(
                DailyCandidate(
                    title=title,
                    summary=summary,
                    section=section_label,
                    source_name=_clean_text(source.get("name")) or PLATFORM,
                    aihot_url=aihot_url,
                    original_url=original_url,
                    published_at=published_at,
                    rank=len(candidates) + 1,
                )
            )
    logger.info(
        "AIHOT daily 列表解析完成 request_id=%s report_date=%s candidate_count=%s",
        current_request_id(),
        report.get("date"),
        len(candidates),
    )
    return candidates, report


def _apply_request_limits(candidates: list[DailyCandidate]) -> list[DailyCandidate]:
    options = current_crawl_options()
    since_dt = effective_since(options.get("since"))
    before = len(candidates)
    filtered = [
        candidate
        for candidate in candidates
        if candidate.published_at and is_recent_window_match(candidate.published_at, since_dt=since_dt)
    ]
    max_items = options.get("max_items")
    max_candidates = max(int(max_items or 10) * 3, 30)
    filtered = filtered[:max_candidates]
    logger.info(
        "AIHOT daily 按时间窗口过滤完成 request_id=%s before_count=%s after_count=%s since=%s max_candidates=%s",
        current_request_id(),
        before,
        len(filtered),
        format_for_log(since_dt),
        max_candidates,
    )
    return filtered


def _candidate_to_detail(candidate: DailyCandidate) -> ArticleDetail:
    url = candidate.original_url or candidate.aihot_url or f"{SOURCE_URL}#rank-{candidate.rank}"
    content_text = compact_text(
        "\n".join(
            part
            for part in (
                candidate.title,
                f"栏目：{candidate.section}",
                f"来源：{candidate.source_name}",
                f"摘要：{candidate.summary}" if candidate.summary else None,
                f"AIHOT 链接：{candidate.aihot_url}" if candidate.aihot_url else None,
                f"原文链接：{candidate.original_url}" if candidate.original_url else None,
            )
            if part
        )
    )
    return ArticleDetail(
        title=candidate.title,
        url=url,
        published_at=candidate.published_at,
        author=candidate.source_name,
        content_text=content_text,
        source_tags=[PLATFORM, candidate.section, candidate.source_name],
        important_images=[],
        list_rank=candidate.rank,
    )


def _source_config() -> ThirdPartySourceConfig:
    return ThirdPartySourceConfig(
        source_name=SOURCE_NAME,
        source_url=SOURCE_URL,
        platform=PLATFORM,
        list_container_xpath="/html/body",
        article_url_regex=r"https?://.*",
        default_max_candidates=30,
        default_max_items=10,
        default_max_pages=1,
        render_list_page=False,
        render_article_page=False,
        source_tags=(PLATFORM, "日报", "金融AI后端开发筛选"),
    )


def _build_aihot_item(detail: ArticleDetail, filter_info: dict[str, Any], config: ThirdPartySourceConfig) -> CrawlItem:
    item = _build_item(detail, filter_info, config)
    content_hash = sha256_text(f"{detail.title}\n{detail.published_at or ''}\n{detail.content_text}")
    metadata = {
        **item.metadata,
        "parse_method": "aihot_daily_api_latest",
        "filter_policy": "llm_agent_product_backend_strict_for_fintech_developers",
        "aihot_daily_url": SOURCE_URL,
        "content_depth": item.content_depth,
    }
    return item.model_copy(
        update={
            "external_id": f"{SOURCE_NAME}:daily:{content_hash[:16]}",
            "source_url": SOURCE_URL,
            "content_hash": content_hash,
            "metadata": metadata,
        }
    )


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    started_at = perf_counter()
    options = current_crawl_options()
    max_items = int(options.get("max_items") or 10)
    config = _source_config()
    logger.info(
        "AIHOT daily 信源抓取开始 request_id=%s source_url=%s max_items=%s",
        current_request_id(),
        SOURCE_URL,
        max_items,
    )
    try:
        payload = _fetch_daily_payload(settings)
        candidates, report = _parse_daily_candidates(payload)
    except httpx.HTTPError as exc:
        logger.exception("AIHOT daily API 访问失败 request_id=%s", current_request_id())
        raise CrawlError("无法访问 AIHOT daily API") from exc

    candidates = _apply_request_limits(candidates)
    if not candidates:
        logger.info(
            "AIHOT daily 当前时间窗口无候选 request_id=%s elapsed_ms=%s",
            current_request_id(),
            int((perf_counter() - started_at) * 1000),
        )
        return []

    details = [_candidate_to_detail(candidate) for candidate in candidates]
    selected_map = _filter_relevant_articles(details, config, settings)
    if not selected_map:
        logger.info(
            "AIHOT daily 严格筛选后无保留条目 request_id=%s candidate_count=%s elapsed_ms=%s",
            current_request_id(),
            len(details),
            int((perf_counter() - started_at) * 1000),
        )
        return []

    items: list[CrawlItem] = []
    for detail in details:
        article_id = _stable_article_id(detail.url, detail.title, detail.published_at)
        filter_info = selected_map.get(article_id)
        if not filter_info:
            continue
        item = _build_aihot_item(detail, filter_info, config)
        metadata = {
            **item.metadata,
            "report_date": report.get("date"),
            "report_generated_at": report.get("generatedAt"),
            "report_window_start": report.get("windowStart"),
            "report_window_end": report.get("windowEnd"),
        }
        items.append(item.model_copy(update={"metadata": metadata}))
        if len(items) >= max_items:
            break

    logger.info(
        "AIHOT daily 信源抓取完成 request_id=%s candidate_count=%s returned_count=%s elapsed_ms=%s",
        current_request_id(),
        len(details),
        len(items),
        int((perf_counter() - started_at) * 1000),
    )
    return items
