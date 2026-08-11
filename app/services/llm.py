import json
from typing import Any

from openai import OpenAI, OpenAIError

from ..config import Settings
from ..schemas import CrawlItem


ALLOWED_CATEGORIES = {
    "核心 Agent runtime 更新",
    "GitHub 上升项目",
    "大模型产品与平台",
    "Agent 产品与应用",
    "金融 AI 产品与技术",
    "其他",
}

ALLOWED_EVENT_TYPES = {
    "product_update",
    "model_update",
    "release",
    "breaking_change",
    "security_issue",
    "pricing_change",
    "research",
    "funding",
    "partnership",
    "tutorial",
    "opinion",
    "other",
}


class LLMError(RuntimeError):
    pass


def _json_from_response(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError("LLM returned invalid JSON.") from exc
    if not isinstance(data, dict):
        raise LLMError("LLM JSON root must be an object.")
    return data


def _clean_string_list(value: Any, fallback: list[str]) -> list[str]:
    if not isinstance(value, list):
        return fallback
    cleaned = [str(item).strip() for item in value if str(item).strip()]
    return cleaned or fallback


def _apply_enrichment(item: CrawlItem, data: dict[str, Any], model: str) -> CrawlItem:
    update: dict[str, Any] = {}

    title = str(data.get("title") or "").strip()
    if title:
        update["title"] = title

    summary = str(data.get("summary") or "").strip()
    update["summary"] = summary or None

    category = str(data.get("category") or "").strip()
    update["category"] = category if category in ALLOWED_CATEGORIES else "其他"

    event_type = str(data.get("event_type") or "").strip()
    update["event_type"] = event_type if event_type in ALLOWED_EVENT_TYPES else item.event_type

    update["entities"] = _clean_string_list(data.get("entities"), item.entities)
    update["tags"] = _clean_string_list(data.get("tags"), item.tags)

    language = str(data.get("language") or "").strip()
    if language:
        update["language"] = language

    return item.model_copy(
        update={
            **update,
            "llm_status": "completed",
            "processing_status": "enriched",
            "metadata": {**item.metadata, "llm_model": model},
        }
    )


def enrich_item(item: CrawlItem, settings: Settings) -> CrawlItem:
    if not settings.openai_api_key or settings.openai_api_key == "your-key":
        raise LLMError("OPENAI_API_KEY is not configured.")

    client = OpenAI(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url,
        timeout=max(10, settings.crawler_timeout_ms / 1000),
    )
    try:
        response = client.chat.completions.create(
            model=settings.openai_model,
            temperature=0,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "你是信息抽取器。只输出 JSON，不要 Markdown。"
                        "根据原文提取适合资讯系统展示的字段，不要加入原文没有的信息，"
                        "summary 必须是简洁中文摘要。"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "allowed_category": sorted(ALLOWED_CATEGORIES),
                            "allowed_event_type": sorted(ALLOWED_EVENT_TYPES),
                            "required_json_schema": {
                                "title": "string",
                                "summary": "string|null",
                                "category": "one allowed category",
                                "event_type": "one allowed event_type",
                                "entities": ["string"],
                                "tags": ["string"],
                                "language": "en|zh|other",
                            },
                            "source_name": item.source_name,
                            "source_url": item.source_url,
                            "published_at": item.published_at,
                            "content": item.content_excerpt,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
        )
    except OpenAIError as exc:
        raise LLMError(f"LLM call failed: {exc}") from exc

    content = response.choices[0].message.content or ""
    data = _json_from_response(content)
    return _apply_enrichment(item, data, settings.openai_model)


def mark_llm_failed(item: CrawlItem) -> CrawlItem:
    return item.model_copy(update={"llm_status": "failed", "processing_status": "normalized"})
