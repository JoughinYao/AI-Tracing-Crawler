import json
import logging
from time import sleep
from typing import Any

import anthropic
from json_repair import repair_json

from ..config import Settings
from ..schemas import CrawlItem
from ..utils.aggregation import ALLOWED_COMPANIES, normalize_company, normalize_domain


logger = logging.getLogger("crawler")

ALLOWED_CATEGORIES = {
    "runtime",
    "trending",
    "llm",
    "agent",
    "finance",
    "other",
}

CATEGORY_ALIASES = {
    "核心 Agent runtime 更新": "runtime",
    "GitHub 上升项目": "trending",
    "大模型产品与平台": "llm",
    "Agent 产品与应用": "agent",
    "金融 AI 产品与技术": "finance",
    "其他": "other",
}

ALLOWED_EVENT_TYPES = {
    "release",
    "major_feature",
    "breaking_change",
    "security_issue",
    "community_activity",
    "repo_metric_change",
    "product_update",
    "model_update",
    "research",
    "tutorial",
    "opinion",
    "other",
}

ALLOWED_TECHNICAL_DETAIL_TYPES = {
    "api_change",
    "model_change",
    "agent_runtime",
    "tooling",
    "performance",
    "security",
    "breaking_change",
    "dependency",
    "architecture",
    "other",
}

ALLOWED_CONFIDENCE = {"low", "medium", "high"}
ALLOWED_VALUE_LEVELS = {"low", "medium", "high"}
ALLOWED_RECOMMENDED_ACTIONS = {
    "ignore",
    "watch",
    "read",
    "test",
    "adopt",
    "upgrade",
    "investigate",
}
ALLOWED_CONTENT_DEPTH = {"thin", "normal", "rich"}


class LLMError(RuntimeError):
    def __init__(self, message: str, raw_count: int = 0) -> None:
        super().__init__(message)
        self.raw_count = raw_count


def create_message_with_retry(
    client: anthropic.Anthropic,
    settings: Settings,
    *,
    log_label: str,
    **kwargs: Any,
) -> Any:
    max_retries = max(0, settings.crawler_llm_max_retries)
    attempts = max_retries + 1
    last_exc: anthropic.APIError | None = None
    for attempt in range(1, attempts + 1):
        try:
            return client.messages.create(**kwargs)
        except anthropic.APIError as exc:
            last_exc = exc
            if attempt >= attempts:
                logger.exception(
                    "%s LLM 调用最终失败 model=%s attempt=%s/%s error=%s",
                    log_label,
                    settings.openai_model,
                    attempt,
                    attempts,
                    exc,
                )
                break
            wait_seconds = min(2 ** (attempt - 1), 8)
            logger.warning(
                "%s LLM 调用失败，准备重试 model=%s attempt=%s/%s wait_seconds=%s error=%s",
                log_label,
                settings.openai_model,
                attempt,
                attempts,
                wait_seconds,
                exc,
            )
            sleep(wait_seconds)
    raise LLMError(f"LLM 调用失败: {last_exc}") from last_exc


def _json_from_response(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # LLM sometimes emits unescaped quotes inside strings; try repair
        try:
            data = json.loads(repair_json(text))
        except Exception as exc:
            raise LLMError(f"LLM 返回内容不是合法 JSON，原始返回: {content[:500]}") from exc
    if not isinstance(data, dict):
        raise LLMError("LLM 返回 JSON 顶层不是对象")
    return data


def _normalize_text(value: str) -> str:
    return "".join(ch for ch in value if ch == "\n" or ch == "\t" or ord(ch) >= 32).strip()


def _clean_string_list(value: Any, fallback: list[str]) -> list[str]:
    if not isinstance(value, list):
        return fallback
    cleaned = [_normalize_text(str(item)) for item in value if str(item).strip()]
    return cleaned or fallback


def _clean_dict_list(value: Any, fallback: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return fallback
    cleaned = [item for item in value if isinstance(item, dict)]
    return cleaned[:limit]


def _clean_technical_details(value: Any, fallback: list[dict[str, Any]]) -> list[dict[str, Any]]:
    details = _clean_dict_list(value, fallback, 8)
    cleaned: list[dict[str, Any]] = []
    for item in details:
        detail_type = _normalize_text(str(item.get("type") or "other"))
        confidence = _normalize_text(str(item.get("confidence") or "medium"))
        cleaned.append(
            {
                **item,
                "type": detail_type if detail_type in ALLOWED_TECHNICAL_DETAIL_TYPES else "other",
                "detail": _normalize_text(str(item.get("detail") or ""))[:300],
                "evidence_index": item.get("evidence_index") if isinstance(item.get("evidence_index"), int) else None,
                "confidence": confidence if confidence in ALLOWED_CONFIDENCE else "medium",
            }
        )
    return [item for item in cleaned if item.get("detail")]


def _clean_value_interpretation(value: Any, fallback: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return fallback
    level = _normalize_text(str(value.get("value_level") or "medium"))
    return {
        **value,
        "value_level": level if level in ALLOWED_VALUE_LEVELS else "medium",
        "reason": _normalize_text(str(value.get("reason") or ""))[:300],
        "target_roles": _clean_string_list(value.get("target_roles"), []),
        "evidence_index": value.get("evidence_index") if isinstance(value.get("evidence_index"), int) else None,
    }


def _clean_recommended_action(value: Any, fallback: str | None) -> str | None:
    action = _normalize_text(str(value or ""))
    return action if action in ALLOWED_RECOMMENDED_ACTIONS else fallback


def _clean_category(value: Any) -> str:
    category = _normalize_text(str(value or ""))
    category = CATEGORY_ALIASES.get(category, category)
    return category if category in ALLOWED_CATEGORIES else "other"


def _clean_content_depth(value: Any, item: CrawlItem, update: dict[str, Any]) -> str:
    depth = _normalize_text(str(value or ""))
    if depth in ALLOWED_CONTENT_DEPTH:
        return depth
    evidence = update.get("evidence_excerpts", item.evidence_excerpts)
    technical = update.get("technical_details", item.technical_details)
    summary = update.get("summary", item.summary)
    value = update.get("value_interpretation", item.value_interpretation)
    if len(evidence) >= 3 and len(technical) >= 2 and value:
        return "rich"
    if len(evidence) >= 2 and len(technical) >= 1 and summary:
        return "normal"
    return item.content_depth or "thin"


def _clean_primary_image(value: Any, fallback: dict[str, Any] | None) -> dict[str, Any] | None:
    source = value if isinstance(value, dict) else fallback
    if not isinstance(source, dict) or not source.get("url"):
        return fallback
    return {
        "url": source.get("url"),
        "alt": source.get("alt"),
        "caption": source.get("caption") or source.get("reason") or source.get("selection_reason"),
        "source": source.get("source") or "unknown",
        "width": source.get("width"),
        "height": source.get("height"),
        "selection_score": source.get("selection_score") or source.get("score"),
        "selection_reason": source.get("selection_reason") or source.get("reason"),
        "confidence": source.get("confidence") or "medium",
    }


def _normalize_image_candidate(value: dict[str, Any], reject_reason: str | None = None) -> dict[str, Any] | None:
    if not value.get("url"):
        return None
    return {
        "url": value.get("url"),
        "alt": value.get("alt"),
        "caption": value.get("caption") or value.get("reason"),
        "source": value.get("source") or "unknown",
        "width": value.get("width"),
        "height": value.get("height"),
        "score": value.get("score") or value.get("selection_score") or 0,
        "reject_reason": value.get("reject_reason") if "reject_reason" in value else reject_reason,
    }


def _clean_image_candidates(value: Any, fallback: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw_candidates: list[dict[str, Any]] = []
    if isinstance(value, list):
        raw_candidates.extend(item for item in value if isinstance(item, dict))
    raw_candidates.extend(fallback)

    seen: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    for index, candidate in enumerate(raw_candidates):
        normalized = _normalize_image_candidate(candidate, None if index == 0 else candidate.get("reject_reason"))
        if not normalized:
            continue
        url = str(normalized["url"])
        if url in seen:
            continue
        seen.add(url)
        cleaned.append(normalized)
    return cleaned[:8]


def _truncate_summary(value: str | None) -> str | None:
    if not value:
        return None
    text = _normalize_text(value)
    if len(text) <= 500:
        return text
    return text[:499].rstrip() + "..."


def _apply_enrichment(item: CrawlItem, data: dict[str, Any], model: str) -> CrawlItem:
    update: dict[str, Any] = {}
    is_github_source = item.source_type in {"github_repository", "github_trending"}

    title = _normalize_text(str(data.get("title") or ""))
    if title:
        update["title"] = title[:120]

    update["summary"] = _truncate_summary(str(data.get("summary") or ""))

    if item.source_type == "github_repository":
        update["category"] = "runtime"
    elif item.source_type == "github_trending":
        update["category"] = "trending"
    elif item.source_type == "third_party_article":
        update["category"] = _clean_category(data.get("category"))
    else:
        update["category"] = _clean_category(data.get("category"))

    event_type = _normalize_text(str(data.get("event_type") or ""))
    update["event_type"] = event_type if event_type in ALLOWED_EVENT_TYPES else item.event_type

    update["entities"] = _clean_string_list(data.get("entities"), item.entities)
    update["tags"] = _clean_string_list(data.get("tags"), item.tags)

    language = _normalize_text(str(data.get("language") or ""))
    if language:
        update["language"] = language

    update["key_points"] = _clean_string_list(data.get("key_points"), item.key_points)[:6]
    update["technical_details"] = _clean_technical_details(data.get("technical_details"), item.technical_details)
    update["value_interpretation"] = _clean_value_interpretation(
        data.get("value_interpretation"),
        item.value_interpretation,
    )
    update["impact_scope"] = _clean_string_list(data.get("impact_scope"), item.impact_scope)[:6]
    update["risk_or_limitations"] = _clean_string_list(
        data.get("risk_or_limitations"),
        item.risk_or_limitations,
    )[:6]
    update["recommended_action"] = _clean_recommended_action(
        data.get("recommended_action"),
        item.recommended_action,
    )
    update["evidence_excerpts"] = _clean_dict_list(data.get("evidence_excerpts"), item.evidence_excerpts, 5)
    update["information_gaps"] = _clean_string_list(data.get("information_gaps"), item.information_gaps)[:6]
    if is_github_source:
        update["primary_image"] = None
        update["image_candidates"] = []
    else:
        update["primary_image"] = _clean_primary_image(data.get("primary_image"), item.primary_image)
        update["image_candidates"] = _clean_image_candidates(data.get("image_candidates"), item.image_candidates)
    update["content_depth"] = _clean_content_depth(data.get("content_depth"), item, update)
    update["company"] = normalize_company(data.get("company")) or item.company
    update["domain"] = normalize_domain(data.get("domain") or data.get("category") or item.domain)
    update["relation"] = item.relation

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
        raise LLMError("OPENAI_API_KEY 未配置")

    client = anthropic.Anthropic(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url.rstrip("/").removesuffix("/v1"),
        timeout=max(10, settings.crawler_timeout_ms / 1000),
    )
    source_material = {
        "source_name": item.source_name,
        "source_type": item.source_type,
        "source_url": item.source_url,
        "original_url": item.original_url,
        "title": item.title,
        "summary": item.summary,
        "content_excerpt": item.content_excerpt,
        "raw_content": item.raw_content,
        "metadata": item.metadata,
        "published_at": item.published_at,
        "author": item.author,
        "language": item.language,
        "content_hash": item.content_hash,
    }

    prompt_payload = {
        "allowed_category": sorted(ALLOWED_CATEGORIES),
        "allowed_companies": sorted(ALLOWED_COMPANIES),
        "allowed_event_type": sorted(ALLOWED_EVENT_TYPES),
        "required_json_schema": {
            "title": "中文标题，1-120 字，不添加原文没有的信息",
            "summary": "中文摘要，3-5 句，最多 500 个中文字符；必须覆盖原文的关键事实，不要只写一句笼统结论；尽量把发生了什么、涉及对象、关键变化/功能，以及必要时的限制或风险说完整。",
            "category": "必须是 allowed_category 之一，只允许 runtime/trending/llm/agent/finance/other；finance 仅限金融业务场景里的 AI 产品、模型或工程实践，例如投研、交易、风控、合规、信贷、反欺诈、金融数据智能化。成本、计费、可观测性、模型路由、日志、仪表盘、收购、融资、估值不属于 finance",
            "event_type": "必须是 allowed_event_type 之一",
            "entities": ["内容中出现的实体名"],
            "tags": ["短标签，1-8 个"],
            "language": "原文主要语言，如 en/zh/other",
            "company": "只能是 allowed_companies 之一；无法判断或不在值域内必须为 null",
            "domain": "只能是 agent/llm/other。Agent runtime、工具调用、自动化工作流归 agent；大模型、模型 API、模型平台、金融 AI 归 llm；其他归 other",
        },
        "rules": {
            "output": "只输出 JSON 对象，不要 Markdown，不要解释",
            "summary_language": "必须是中文，且要尽量完整概括原文，不要遗漏有信息量的部分",
            "title_language": "必须是中文",
            "faithfulness": "不要加入原文没有的信息，不要夸大，不要投资建议",
            "source_preference": "优先使用 raw_content，其次使用 content_excerpt、metadata、title 进行判断；不要只依赖截断摘要。",
            "company_value_domain": "company 不允许自由创造新值；只能从 allowed_companies 选择，否则返回 null",
            "category_boundary": "目标读者可能是金融科技或金融 AI 团队，但这不能影响内容 category。AI 平台的成本追踪、计费、可观测性、路由等工程能力应按实际内容归 llm 或 agent；AI 公司收购、融资、估值、股价、高管变动等资本新闻应归 other，且三方源通常应在筛选阶段丢弃",
        },
        "source_material": source_material,
        "enriched_fields_required": {
            "key_points": "array[string]，2-6 条，原文关键事实点，必须可由原文验证",
            "technical_details": [
                {
                    "type": "api_change/model_change/agent_runtime/tooling/performance/security/breaking_change/dependency/architecture/other",
                    "detail": "20-300 中文字符，说明具体技术变化或实现点",
                    "evidence_index": "integer|null，指向 evidence_excerpts 下标",
                    "confidence": "low/medium/high",
                }
            ],
            "value_interpretation": {
                "value_level": "low/medium/high",
                "reason": "30-300 中文字符，面向金融 AI、模型应用、Agent 研发团队说明价值",
                "target_roles": ["researcher", "agent_engineer", "backend_engineer", "product_manager", "security_engineer", "data_engineer", "other"],
                "evidence_index": "integer|null",
            },
            "impact_scope": "array[string]，0-6 条，可能影响的对象、系统或场景",
            "risk_or_limitations": "array[string]，风险、限制、Breaking Change、安全问题或不确定性；没有则 []",
            "recommended_action": "ignore/watch/read/test/adopt/upgrade/investigate/null",
            "evidence_excerpts": [
                {
                    "text": "原文关键短摘录，单条不超过 300 字符，不要返回完整原文",
                    "source_section": "标题名/段落名/Release section/README section/null",
                    "reason": "这段摘录支撑了什么判断",
                    "original_language": "en/zh/other/null",
                }
            ],
            "information_gaps": "array[string]，原文没说明、无法判断或需要后续确认的点；没有则 []",
            "content_depth": "thin/normal/rich",
            "primary_image": "object|null，优先从 metadata.important_images 或原文图片中选择",
            "image_candidates": "array[object]，候选图片列表；没有则 []",
            "company": "string|null，只能是 allowed_companies 之一",
            "domain": "agent/llm/other",
        },
        "enriched_rules": {
            "do_not_return_full_article": "不要在 evidence_excerpts 或任何字段中返回完整文章/完整 README/完整 Release note",
            "grounding": "技术解读、价值判断、风险判断必须尽量由 evidence_excerpts 支撑；不能判断时写入 information_gaps",
            "category_hint": "GitHub 仓库 release 类信源必须为 runtime；GitHub Trending 信源必须为 trending；DeepSeek 新闻信源应优先保持为 llm；三方文章源按实际技术主题选择 llm/agent/finance/other，不得因为目标读者是金融科技团队而选择 finance。finance 仅限金融业务场景里的 AI 技术或产品",
            "image_rule": "GitHub 类信源不要生成图片字段，primary_image 必须为 null，image_candidates 必须为 []；非 GitHub 信源如果 metadata.important_images 存在，应将最重要图片映射为 primary_image，并将候选图映射为 image_candidates",
        },
    }

    try:
        response = create_message_with_retry(
            client,
            settings,
            log_label=f"LLM 增强 item source_name={item.source_name} external_id={item.external_id}",
            model=settings.openai_model,
            max_tokens=4096,
            temperature=0,
            system=(
                "你是面向资讯入库的结构化信息抽取器。"
                "必须返回严格 JSON。title 和 summary 必须使用中文，summary 需要比普通短摘要更充实。"
            ),
            messages=[
                {
                    "role": "user",
                    "content": json.dumps(prompt_payload, ensure_ascii=False),
                },
            ],
        )
    except anthropic.APIError as exc:
        raise LLMError(f"LLM 调用失败: {exc}") from exc

    content = response.content[0].text if response.content else ""
    data = _json_from_response(content)
    return _apply_enrichment(item, data, settings.openai_model)


def mark_llm_failed(item: CrawlItem) -> CrawlItem:
    return item.model_copy(update={"llm_status": "failed", "processing_status": "normalized"})
