from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import anthropic
import httpx

from ..config import Settings
from ..schemas import CrawlItem
from .llm import LLMError, create_message_with_retry


logger = logging.getLogger("crawler")


def _headers(settings: Settings) -> dict[str, str]:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if settings.system_internal_token:
        headers["Authorization"] = f"Bearer {settings.system_internal_token}"
    return headers


def _system_url(settings: Settings, path: str) -> str | None:
    if not settings.system_backend_url:
        return None
    return f"{settings.system_backend_url.rstrip('/')}{path}"


def _post_system(settings: Settings, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    url = _system_url(settings, path)
    if not url:
        return None
    try:
        with httpx.Client(timeout=max(10, settings.crawler_timeout_ms / 1000)) as client:
            logger.info("向系统端发送聚合请求 path=%s url=%s", path, url)
            response = client.post(url, headers=_headers(settings), json=payload)
            response.raise_for_status()
            data = response.json()
    except Exception:
        logger.exception("系统端聚合接口调用失败 path=%s", path)
        return None
    return data if isinstance(data, dict) else None


def _candidate_queries(items: list[CrawlItem]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    queries: list[dict[str, Any]] = []
    for item in items:
        if item.source_type != "third_party_article" or not item.company:
            continue
        key = (item.company, item.domain)
        if key in seen:
            continue
        seen.add(key)
        queries.append({"company": item.company, "domain": item.domain, "since_days": 7})
    return queries


def _candidate_key(candidate: dict[str, Any]) -> tuple[str | None, str]:
    company = candidate.get("company")
    domain = str(candidate.get("domain") or "other")
    return str(company) if company else None, domain


def _group_candidates(candidates: list[dict[str, Any]]) -> dict[tuple[str | None, str], list[dict[str, Any]]]:
    grouped: dict[tuple[str | None, str], list[dict[str, Any]]] = defaultdict(list)
    for candidate in candidates:
        candidate_id = candidate.get("id")
        if not candidate_id:
            continue
        grouped[_candidate_key(candidate)].append(
            {
                "id": str(candidate_id),
                "title": str(candidate.get("title") or ""),
                "published_at": candidate.get("published_at"),
                "source_name": candidate.get("source_name"),
            }
        )
    return grouped


def _select_candidate_ids(
    item: CrawlItem,
    candidates: list[dict[str, Any]],
    settings: Settings,
) -> list[str]:
    if not candidates:
        return []
    client = anthropic.Anthropic(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url.rstrip("/").removesuffix("/v1"),
        timeout=max(10, settings.crawler_timeout_ms / 1000),
    )
    payload = {
        "task": "select_possible_official_items_for_third_party_article",
        "rules": {
            "output": "只输出 JSON 对象，不要 Markdown",
            "goal": "只做初筛，宁可多给少量疑似候选，也不要做最终合并结论",
            "candidate_fields": "候选只有 id/title/published_at/source_name，没有 summary；标题疑似相关即可选择",
        },
        "third_party_item": {
            "title": item.title,
            "published_at": item.published_at,
            "source_name": item.source_name,
            "company": item.company,
            "domain": item.domain,
            "content_excerpt": item.content_excerpt,
        },
        "official_candidates": candidates[:30],
        "required_schema": {"candidate_ids": ["official item id"]},
    }
    try:
        response = create_message_with_retry(
            client,
            settings,
            log_label=f"三方源合并初筛 external_id={item.external_id}",
            model=settings.openai_model,
            max_tokens=1024,
            temperature=0,
            system="你是资讯聚合候选初筛器，必须返回严格 JSON。",
            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        )
        content = response.content[0].text if response.content else "{}"
        data = json.loads(content.strip().strip("`").removeprefix("json").strip())
    except Exception:
        logger.exception("三方源合并初筛失败 external_id=%s", item.external_id)
        return []
    ids = data.get("candidate_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return []
    allowed = {candidate["id"] for candidate in candidates}
    return [str(candidate_id) for candidate_id in ids if str(candidate_id) in allowed][:5]


def _judge_relation(
    item: CrawlItem,
    official_details: list[dict[str, Any]],
    settings: Settings,
) -> dict[str, Any] | None:
    if not official_details:
        return None
    client = anthropic.Anthropic(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url.rstrip("/").removesuffix("/v1"),
        timeout=max(10, settings.crawler_timeout_ms / 1000),
    )
    payload = {
        "task": "judge_third_party_relation_to_official_item",
        "rules": {
            "output": "只输出 JSON 对象，不要 Markdown",
            "merge_policy": "只有三方文章明确评测、解读、教程、体验或补充同一官方内容时才合并；不可合并返回 relation=null",
            "duplicate_policy": "如果三方文章只是照搬官方内容，应返回 relation_type=duplicate",
        },
        "third_party_item": {
            "title": item.title,
            "summary": item.summary,
            "published_at": item.published_at,
            "source_name": item.source_name,
            "original_url": item.original_url,
            "company": item.company,
            "domain": item.domain,
            "content_excerpt": item.content_excerpt,
        },
        "official_details": official_details,
        "required_schema": {
            "relation": {
                "target_id": "official item id|null",
                "relation_type": "commentary/benchmark/tutorial/duplicate/related/null",
                "confidence": "low/medium/high",
                "reason": "中文原因",
            }
        },
    }
    try:
        response = create_message_with_retry(
            client,
            settings,
            log_label=f"三方源合并精判 external_id={item.external_id}",
            model=settings.openai_model,
            max_tokens=1536,
            temperature=0,
            system="你是资讯聚合关系判断器，必须返回严格 JSON。",
            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        )
        content = response.content[0].text if response.content else "{}"
        data = json.loads(content.strip().strip("`").removeprefix("json").strip())
    except Exception:
        logger.exception("三方源合并精判失败 external_id=%s", item.external_id)
        return None
    relation = data.get("relation") if isinstance(data, dict) else None
    if not isinstance(relation, dict) or not relation.get("target_id"):
        return None
    allowed_ids = {str(detail.get("id")) for detail in official_details if detail.get("id")}
    target_id = str(relation.get("target_id"))
    if target_id not in allowed_ids:
        return None
    relation_type = str(relation.get("relation_type") or "related")
    if relation_type not in {"commentary", "benchmark", "tutorial", "duplicate", "related"}:
        relation_type = "related"
    confidence = str(relation.get("confidence") or "medium")
    if confidence not in {"low", "medium", "high"}:
        confidence = "medium"
    matched = next((detail for detail in official_details if str(detail.get("id")) == target_id), {})
    return {
        "target_id": target_id,
        "relation_type": relation_type,
        "confidence": confidence,
        "reason": str(relation.get("reason") or ""),
        "matched_title": matched.get("title"),
        "matched_source_name": matched.get("source_name"),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def resolve_relations(items: list[CrawlItem], settings: Settings) -> list[CrawlItem]:
    third_party_count = sum(1 for item in items if item.source_type == "third_party_article")
    company_count = sum(1 for item in items if item.source_type == "third_party_article" and item.company)
    logger.info(
        "开始三方源 relation 聚合判断 third_party_count=%s company_count=%s system_backend_configured=%s",
        third_party_count,
        company_count,
        bool(settings.system_backend_url),
    )
    if not settings.system_backend_url:
        logger.info("未配置 SYSTEM_BACKEND_URL，跳过三方源 relation 聚合判断")
        return items
    if not settings.openai_api_key or settings.openai_api_key == "your-key":
        logger.warning("未配置 LLM key，跳过三方源 relation 聚合判断")
        return items

    queries = _candidate_queries(items)
    if not queries:
        logger.info("没有可用于聚合的三方源 company/domain 候选，跳过 relation 聚合判断")
        return items
    logger.info("准备向系统端申请官方候选列表 query_count=%s queries=%s", len(queries), queries)

    candidate_payload = _post_system(settings, "/internal/crawler/official-candidates", {"queries": queries})
    candidate_items = candidate_payload.get("items") if isinstance(candidate_payload, dict) else None
    if not isinstance(candidate_items, list):
        logger.warning("系统端未返回官方候选列表，跳过 relation 聚合判断")
        return items

    grouped_candidates = _group_candidates(candidate_items)
    logger.info(
        "系统端官方候选列表已返回 source_item_count=%s query_count=%s",
        len(candidate_items),
        len(queries),
    )
    selected_ids_by_external_id: dict[str, list[str]] = {}
    all_selected_ids: list[str] = []
    for item in items:
        if item.source_type != "third_party_article" or not item.company:
            continue
        candidates = grouped_candidates.get((item.company, item.domain), [])
        selected_ids = _select_candidate_ids(item, candidates, settings)
        if not selected_ids:
            continue
        selected_ids_by_external_id[item.external_id] = selected_ids
        all_selected_ids.extend(selected_ids)

    detail_ids = list(dict.fromkeys(all_selected_ids))
    if not detail_ids:
        logger.info("初筛未命中任何候选，跳过官方详情请求")
        return items

    detail_payload = _post_system(settings, "/internal/crawler/official-items/detail", {"ids": detail_ids})
    details = detail_payload.get("items") if isinstance(detail_payload, dict) else None
    if not isinstance(details, list):
        logger.warning("系统端未返回官方详情，跳过 relation 聚合判断")
        return items
    logger.info("系统端官方详情已返回 detail_count=%s", len(details))
    detail_map = {str(detail.get("id")): detail for detail in details if isinstance(detail, dict) and detail.get("id")}

    resolved: list[CrawlItem] = []
    for item in items:
        selected_ids = selected_ids_by_external_id.get(item.external_id)
        if not selected_ids:
            resolved.append(item)
            continue
        item_details = [detail_map[selected_id] for selected_id in selected_ids if selected_id in detail_map]
        relation = _judge_relation(item, item_details, settings)
        resolved.append(item.model_copy(update={"relation": relation}))
    return resolved
