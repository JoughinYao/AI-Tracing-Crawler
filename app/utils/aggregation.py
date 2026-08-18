from __future__ import annotations

import re
from typing import Any


LEGACY_AGGREGATION_METADATA_KEYS = {
    "canonical_key",
    "product_key",
    "model_key",
    "version_key",
    "match_keys",
    "relation_type",
    "relation_confidence",
    "relation_reason",
    "official_candidate_hints",
    "duplicate_check",
    "comment",
}

SOURCE_COMPANY_DEFAULTS = {
    "deepseek_news": "deepseek",
    "minimax_news": "minimax",
    "bytedance_seed_blog": "bytedance",
    "glm_new_releases": "zhipu",
    "kimi_blog": "moonshot",
    "qwen_research": "alibaba",
    "workbuddy_changelog": "workbuddy",
    "github_codex": "openai",
    "github_pi_agent": "earendilworks",
    "github_hermes": "nousresearch",
    "github_opencode": "anomalyco",
    "huggingface_blog": "huggingface",
}

SOURCE_DOMAIN_DEFAULTS = {
    "deepseek_news": "llm",
    "minimax_news": "llm",
    "bytedance_seed_blog": "llm",
    "glm_new_releases": "llm",
    "kimi_blog": "llm",
    "qwen_research": "llm",
    "workbuddy_changelog": "agent",
    "github_codex": "agent",
    "github_pi_agent": "agent",
    "github_hermes": "agent",
    "github_opencode": "agent",
    "github_trending": "other",
    "huggingface_blog": "other",
    "aihot": "other",
    "qbitai": "other",
}

ALLOWED_COMPANIES = {
    "openai",
    "deepseek",
    "anthropic",
    "google",
    "alibaba",
    "moonshot",
    "minimax",
    "bytedance",
    "zhipu",
    "workbuddy",
    "huggingface",
    "earendilworks",
    "nousresearch",
    "anomalyco",
    "openrouter",
    "cursor",
    "xai",
}

COMPANY_ALIASES: tuple[tuple[str, str], ...] = (
    ("deepseek", "deepseek"),
    ("openai", "openai"),
    ("chatgpt", "openai"),
    ("anthropic", "anthropic"),
    ("claude", "anthropic"),
    ("google", "google"),
    ("gemini", "google"),
    ("alibaba", "alibaba"),
    ("qwen", "alibaba"),
    ("通义", "alibaba"),
    ("moonshot", "moonshot"),
    ("kimi", "moonshot"),
    ("minimax", "minimax"),
    ("mini max", "minimax"),
    ("bytedance", "bytedance"),
    ("byte dance", "bytedance"),
    ("字节", "bytedance"),
    ("doubao", "bytedance"),
    ("豆包", "bytedance"),
    ("zhipu", "zhipu"),
    ("bigmodel", "zhipu"),
    ("glm", "zhipu"),
    ("workbuddy", "workbuddy"),
    ("hugging face", "huggingface"),
    ("huggingface", "huggingface"),
    ("openrouter", "openrouter"),
    ("cursor", "cursor"),
    ("xai", "xai"),
    ("grok", "xai"),
)


COMMON_PRODUCT_ALIASES: tuple[tuple[str, str], ...] = (
    ("deepseek", "deepseek"),
    ("minimax", "minimax"),
    ("mini max", "minimax"),
    ("bytedance seed", "seed"),
    ("byte seed", "seed"),
    ("seedrealtime", "seed"),
    ("seedance", "seed"),
    ("seedream", "seed"),
    ("seed audio", "seed"),
    ("seed", "seed"),
    ("hugging face", "huggingface"),
    ("huggingface", "huggingface"),
    ("transformers", "transformers"),
    ("diffusers", "diffusers"),
    ("codex", "codex"),
    ("pi-agent", "piagent"),
    ("pi agent", "piagent"),
    ("hermes", "hermes"),
    ("opencode", "opencode"),
    ("workbuddy", "workbuddy"),
    ("codebuddy", "workbuddy"),
    ("gpt", "gpt"),
    ("claude", "claude"),
    ("gemini", "gemini"),
    ("bigmodel", "glm"),
    ("zhipu", "glm"),
    ("glm", "glm"),
    ("qwen", "qwen"),
    ("通义", "qwen"),
    ("kimi", "kimi"),
    ("doubao", "doubao"),
    ("豆包", "doubao"),
)


def normalize_match_key(value: Any, *, allow_dot: bool = False) -> str | None:
    text = str(value or "").lower().strip()
    if not text:
        return None
    text = text.replace("_", "").replace("-", "").replace(" ", "")
    pattern = r"[^a-z0-9.]+" if allow_dot else r"[^a-z0-9]+"
    normalized = re.sub(pattern, "", text)
    if not allow_dot:
        normalized = normalized.replace(".", "")
    normalized = normalized.strip(".")
    return normalized or None


def normalize_company(value: Any) -> str | None:
    text = str(value or "").lower().strip()
    if not text or text in {"null", "none", "unknown", "未知", "未记录"}:
        return None
    for alias, company in COMPANY_ALIASES:
        if alias in text:
            return company if company in ALLOWED_COMPANIES else None
    normalized = normalize_match_key(text)
    return normalized if normalized in ALLOWED_COMPANIES else None


def infer_company(
    *,
    source_name: str | None = None,
    title: str | None = None,
    content: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> str | None:
    metadata = metadata or {}
    direct = normalize_company(metadata.get("company"))
    if direct:
        return direct
    if source_name and source_name in SOURCE_COMPANY_DEFAULTS:
        return SOURCE_COMPANY_DEFAULTS[source_name]
    owner = normalize_company(metadata.get("owner"))
    if owner and owner not in {"github"}:
        return owner
    joined = f"{title or ''}\n{content or ''}"
    return normalize_company(joined)


def normalize_domain(value: Any) -> str:
    text = str(value or "").lower().strip()
    if text in {"agent", "runtime"}:
        return "agent"
    if text in {"llm", "finance"}:
        return "llm"
    return "other"


def infer_domain(
    *,
    source_name: str | None = None,
    category: str | None = None,
    title: str | None = None,
    content: str | None = None,
) -> str:
    category_domain = normalize_domain(category)
    if category_domain != "other":
        return category_domain
    if source_name and source_name in SOURCE_DOMAIN_DEFAULTS:
        return SOURCE_DOMAIN_DEFAULTS[source_name]
    joined = f"{title or ''}\n{content or ''}".lower()
    if any(term in joined for term in ("agent", "智能体", "mcp", "工具调用", "自动化工作流", "codex", "cursor")):
        return "agent"
    if any(term in joined for term in ("llm", "大模型", "模型", "api", "deepseek", "gpt", "claude", "gemini", "qwen", "kimi", "glm")):
        return "llm"
    return "other"


def strip_legacy_aggregation_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in metadata.items()
        if key not in LEGACY_AGGREGATION_METADATA_KEYS
    }


def extract_product_key(*texts: str | None, fallback: str | None = None) -> str | None:
    joined = " ".join(text or "" for text in texts).lower()
    for alias, key in COMMON_PRODUCT_ALIASES:
        if alias in joined:
            return key
    return normalize_match_key(fallback)


def extract_version_key(*texts: str | None) -> str | None:
    joined = " ".join(text or "" for text in texts).lower()
    patterns = (
        r"\bv?\d+(?:\.\d+)*(?:[a-z])?(?:[\s\-_]*(?:pro|max|plus|turbo|mini|preview|beta|reasoner|chat|flash|clone))?\b",
        r"\b\d{4}\.\d{1,2}\.\d{1,2}\b",
    )
    for pattern in patterns:
        match = re.search(pattern, joined)
        if not match:
            continue
        raw = re.sub(r"\s+", ".", match.group(0).strip())
        if raw and raw[0].isdigit():
            raw = f"v{raw}"
        return normalize_match_key(raw, allow_dot=True)
    return None


def extract_model_key(*texts: str | None, product_key: str | None = None) -> str | None:
    joined = " ".join(text or "" for text in texts).lower()
    product = product_key or extract_product_key(joined)
    if product == "deepseek":
        match = re.search(r"deepseek[\s\-_]*(?:v?\d+(?:\.\d+)?)(?:[\s\-_]*(?:pro|max|plus|reasoner|chat))?", joined)
        if match:
            return normalize_match_key(match.group(0))
    if product == "minimax":
        match = re.search(r"minimax[\s\-_]*(speech|music)[\s\-_]*(\d+(?:\.\d+)?)", joined)
        if match:
            return normalize_match_key(f"minimax{match.group(1)}{match.group(2)}")
        match = re.search(r"minimax.{0,24}?([mh]\d+(?:\.\d+)?)", joined)
        if match:
            return normalize_match_key(f"minimax{match.group(1)}")
    if product == "seed":
        match = re.search(
            r"seed[\s\-_]*(?:realtime|ance|ream|audio)?(?:[\s\-_]*(?:v?\d+(?:\.\d+)?|pro))?",
            joined,
        )
        if match:
            return normalize_match_key(match.group(0))
    if product == "workbuddy":
        return "workbuddy"
    if product == "glm":
        for pattern in (
            r"autoglm[\s\-_]*(?:phone)?",
            r"glm[\s\-_]*(?:\d+(?:\.\d+)?[a-z]?|ocr|image|tts|coding)(?:[\s\-_]*(?:pro|max|plus|turbo|mini|preview|flash|clone|plan))?",
        ):
            match = re.search(pattern, joined)
            if match:
                return normalize_match_key(match.group(0))
    if product in {"gpt", "claude", "gemini", "glm", "qwen", "kimi", "doubao"}:
        match = re.search(rf"{re.escape(product)}[\s\-_]*(?:v?\d+(?:\.\d+)?)(?:[\s\-_]*(?:pro|max|plus|mini|preview))?", joined)
        if match:
            return normalize_match_key(match.group(0))
    return product


def build_canonical_key(
    *,
    product_key: str | None,
    model_key: str | None = None,
    version_key: str | None = None,
    fallback: str | None = None,
) -> str | None:
    if model_key and model_key != product_key:
        return model_key
    if product_key and version_key:
        return normalize_match_key(f"{product_key}{version_key}")
    return model_key or product_key or normalize_match_key(fallback)


def build_match_keys(
    *,
    canonical_key: str | None,
    product_key: str | None,
    model_key: str | None,
    version_key: str | None,
) -> list[str]:
    values = [
        canonical_key,
        product_key,
        model_key,
        version_key,
        f"{product_key}:{version_key}" if product_key and version_key else None,
        f"{model_key}:{version_key}" if model_key and version_key else None,
    ]
    seen: set[str] = set()
    keys: list[str] = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        keys.append(value)
    return keys


def build_aggregation_metadata(
    *,
    source_origin: str,
    aggregation_role: str,
    product_key: str | None,
    model_key: str | None = None,
    version_key: str | None = None,
    canonical_key: str | None = None,
    relation_type: str | None = None,
    relation_confidence: str | None = None,
    relation_reason: str | None = None,
    official_candidate_hints: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    # Legacy aggregation metadata is intentionally no longer emitted.
    # Keep the function as a compatibility shim for source modules that still call it.
    return {}
