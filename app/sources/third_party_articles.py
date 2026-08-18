from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter, sleep
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

import anthropic
import httpx
import trafilatura
from DrissionPage import ChromiumOptions, ChromiumPage
from json_repair import repair_json
from lxml import html as lxml_html

from ..config import ROOT_DIR, Settings
from ..log_context import current_crawl_options, current_request_id
from ..schemas import CrawlItem
from ..services.llm import LLMError, create_message_with_retry
from ..utils.aggregation import ALLOWED_COMPANIES, infer_company, normalize_company, normalize_domain
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt, slugify
from ..utils.time_window import effective_since, format_for_log, is_date_only_timestamp, is_recent_window_match
from .exceptions import CrawlError, ParseError


logger = logging.getLogger("crawler")

ALLOWED_THIRD_PARTY_CATEGORIES = {"llm", "agent", "finance"}
ALLOWED_DOMAINS = {"agent", "llm", "other"}
ALLOWED_RELATION_TYPES = {"duplicate", "commentary", "benchmark", "tutorial", "independent", "unknown"}
ALLOWED_CONFIDENCE = {"low", "medium", "high"}
STRONG_LLM_TERMS = (
    "deepseek",
    "grok",
    "claude",
    "gpt",
    "gemini",
    "qwen",
    "通义",
    "kimi",
    "豆包",
    "llm",
    "大模型",
    "cursor",
    "copilot",
    "chatgpt",
    "codex",
    "模型",
    "模型平台",
    "api",
    "sdk",
    "推理",
    "训练",
    "微调",
    "多模态",
    "上下文",
    "token",
    "embedding",
    "向量",
)
STRONG_AGENT_TERMS = (
    "agent",
    "智能体",
    "multi-agent",
    "多agent",
    "mcp",
    "rag",
    "工具调用",
    "自动化工作流",
    "ai办公",
    "genflow",
)
STRONG_FINANCE_TERMS = (
    "金融ai",
    "金融 ai",
    "ai投研",
    "智能投研",
    "投研ai",
    "交易智能体",
    "ai交易",
    "智能交易",
    "风控ai",
    "智能风控",
    "金融数据智能",
)
STRICT_FINANCE_AI_TERMS = (
    "金融ai",
    "金融 ai",
    "ai投研",
    "投研ai",
    "智能投研",
    "交易智能体",
    "ai交易",
    "智能交易",
    "风控ai",
    "智能风控",
    "金融数据智能",
    "量化投研",
    "量化交易",
    "智能合规",
    "合规审查",
    "反欺诈",
    "信贷风控",
    "支付风控",
    "支付反欺诈",
    "银行智能化",
    "证券投研",
    "保险理赔",
    "资管投研",
)
COMPANY_MARKET_NEWS_TERMS = (
    "收购",
    "并购",
    "融资",
    "估值",
    "市值",
    "股价",
    "股票",
    "ipo",
    "上市",
    "财报",
    "营收",
    "利润",
    "投资",
    "领投",
    "跟投",
    "高管",
    "离职",
    "任命",
    "裁员",
    "组织调整",
)
HARDWARE_OR_EMBODIED_TERMS = (
    "机器人",
    "具身",
    "物理世界",
    "物理ai",
    "芯片",
    "硬件",
    "端侧算力",
    "算力",
    "传感器",
    "灵巧手",
)
WEAK_COMPANY_OR_MARKET_TERMS = (
    "ipo",
    "s-1",
    "sec",
    "股价",
    "股票",
    "市值",
    "估值",
    "融资",
    "投资",
    "营收",
    "收入",
    "高管",
    "离职",
    "任命",
    "首席",
    "ceo",
    "cfo",
    "coo",
    "cpo",
    "裁员",
    "并购",
    "收购",
    "组织架构",
    "安全团队",
    "董事",
    "诉讼",
    "监管",
)
DIRECT_AI_TECH_TERMS = (
    *STRONG_LLM_TERMS,
    *STRONG_AGENT_TERMS,
    *STRONG_FINANCE_TERMS,
    "开源",
    "评测",
    "测试",
    "跑分",
    "benchmark",
    "使用体验",
    "上手",
    "教程",
    "接入",
    "调用",
    "代码生成",
    "编程",
    "python库",
    "风险报告",
    "system card",
)


@dataclass(frozen=True, slots=True)
class ThirdPartySourceConfig:
    source_name: str
    source_url: str
    platform: str
    list_container_xpath: str
    article_url_regex: str
    default_max_candidates: int = 20
    default_max_items: int = 10
    default_max_pages: int = 1
    render_list_page: bool = False
    render_article_page: bool = False
    source_tags: tuple[str, ...] = ()
    blocked_url_keywords: tuple[str, ...] = ("tag/", "author=", "#", "javascript:")


@dataclass(slots=True)
class ArticleLink:
    title: str
    url: str
    rank: int


@dataclass(slots=True)
class ArticleDetail:
    title: str
    url: str
    published_at: str | None
    author: str | None
    content_text: str
    source_tags: list[str]
    important_images: list[dict[str, Any]]
    list_rank: int


DYNAMIC_SOURCE_CONFIG_PATH = ROOT_DIR / "data" / "third_party_sources.json"


BUILTIN_THIRD_PARTY_SOURCES: dict[str, ThirdPartySourceConfig] = {
    "qbitai": ThirdPartySourceConfig(
        source_name="qbitai",
        source_url="https://www.qbitai.com",
        platform="量子位",
        list_container_xpath="/html/body/div[2]/div[1]",
        article_url_regex=r"https?://www\.qbitai\.com/\d{4}/\d{2}/\d+\.html$",
        default_max_candidates=18,
        default_max_items=10,
        default_max_pages=1,
        source_tags=("量子位",),
    ),
}


def _config_to_dict(config: ThirdPartySourceConfig) -> dict[str, Any]:
    return {
        "source_name": config.source_name,
        "source_url": config.source_url,
        "platform": config.platform,
        "list_container_xpath": config.list_container_xpath,
        "article_url_regex": config.article_url_regex,
        "default_max_candidates": config.default_max_candidates,
        "default_max_items": config.default_max_items,
        "default_max_pages": config.default_max_pages,
        "render_list_page": config.render_list_page,
        "render_article_page": config.render_article_page,
        "source_tags": list(config.source_tags),
        "blocked_url_keywords": list(config.blocked_url_keywords),
    }


def _config_from_dict(data: dict[str, Any]) -> ThirdPartySourceConfig:
    source_name = str(data.get("source_name") or "").strip()
    source_url = str(data.get("source_url") or "").strip()
    platform = str(data.get("platform") or "").strip()
    list_container_xpath = str(data.get("list_container_xpath") or "").strip()
    article_url_regex = str(data.get("article_url_regex") or "").strip()

    if not re.fullmatch(r"[a-z0-9_]{2,64}", source_name):
        raise ValueError("source_name 只能包含小写字母、数字、下划线，长度 2-64")
    parsed_url = urlparse(source_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        raise ValueError("source_url 必须是合法 http/https URL")
    if not platform:
        raise ValueError("platform 不能为空")
    if not list_container_xpath:
        raise ValueError("list_container_xpath 不能为空")
    if not article_url_regex:
        raise ValueError("article_url_regex 不能为空")
    try:
        re.compile(article_url_regex)
    except re.error as exc:
        raise ValueError(f"article_url_regex 不是合法正则: {exc}") from exc

    source_tags = data.get("source_tags")
    if not isinstance(source_tags, list):
        source_tags = []
    blocked = data.get("blocked_url_keywords")
    if not isinstance(blocked, list):
        blocked = ["tag/", "author=", "#", "javascript:"]

    return ThirdPartySourceConfig(
        source_name=source_name,
        source_url=source_url,
        platform=platform,
        list_container_xpath=list_container_xpath,
        article_url_regex=article_url_regex,
        default_max_candidates=max(1, min(100, int(data.get("default_max_candidates") or 20))),
        default_max_items=max(1, min(50, int(data.get("default_max_items") or 10))),
        default_max_pages=max(1, min(10, int(data.get("default_max_pages") or 1))),
        render_list_page=bool(data.get("render_list_page")),
        render_article_page=bool(data.get("render_article_page")),
        source_tags=tuple(str(item).strip() for item in source_tags if str(item).strip()),
        blocked_url_keywords=tuple(str(item).strip() for item in blocked if str(item).strip()),
    )


def _read_dynamic_source_file() -> dict[str, dict[str, Any]]:
    if not DYNAMIC_SOURCE_CONFIG_PATH.exists():
        return {}
    try:
        payload = json.loads(DYNAMIC_SOURCE_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        logger.exception("动态三方信源配置读取失败 path=%s", DYNAMIC_SOURCE_CONFIG_PATH)
        return {}
    sources = payload.get("sources") if isinstance(payload, dict) else None
    return sources if isinstance(sources, dict) else {}


def _write_dynamic_source_file(sources: dict[str, dict[str, Any]]) -> None:
    DYNAMIC_SOURCE_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"sources": dict(sorted(sources.items()))}
    DYNAMIC_SOURCE_CONFIG_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_dynamic_third_party_sources() -> dict[str, ThirdPartySourceConfig]:
    configs: dict[str, ThirdPartySourceConfig] = {}
    for source_name, data in _read_dynamic_source_file().items():
        if not isinstance(data, dict):
            logger.warning("动态三方信源配置结构异常 source_name=%s", source_name)
            continue
        try:
            config = _config_from_dict({**data, "source_name": data.get("source_name") or source_name})
        except ValueError as exc:
            logger.warning("动态三方信源配置无效 source_name=%s error=%s", source_name, exc)
            continue
        configs[config.source_name] = config
    return configs


def is_builtin_third_party_source(source_name: str) -> bool:
    return source_name in BUILTIN_THIRD_PARTY_SOURCES


def is_dynamic_third_party_source(source_name: str) -> bool:
    return source_name in load_dynamic_third_party_sources()


def get_third_party_sources() -> dict[str, ThirdPartySourceConfig]:
    return {**BUILTIN_THIRD_PARTY_SOURCES, **load_dynamic_third_party_sources()}


def upsert_dynamic_third_party_source(data: dict[str, Any]) -> ThirdPartySourceConfig:
    config = _config_from_dict(data)
    if is_builtin_third_party_source(config.source_name):
        raise ValueError("不能覆盖内置三方信源")
    sources = _read_dynamic_source_file()
    sources[config.source_name] = _config_to_dict(config)
    _write_dynamic_source_file(sources)
    logger.info("动态三方信源配置已保存 source_name=%s source_url=%s", config.source_name, config.source_url)
    return config


def delete_dynamic_third_party_source(source_name: str) -> bool:
    sources = _read_dynamic_source_file()
    existed = source_name in sources
    if existed:
        del sources[source_name]
        _write_dynamic_source_file(sources)
        logger.info("动态三方信源配置已删除 source_name=%s", source_name)
    return existed


def list_third_party_source_configs() -> list[dict[str, Any]]:
    dynamic_names = set(load_dynamic_third_party_sources())
    rows: list[dict[str, Any]] = []
    for source_name, config in get_third_party_sources().items():
        rows.append(
            {
                **_config_to_dict(config),
                "source_type": "third_party_article",
                "config_origin": "dynamic" if source_name in dynamic_names else "builtin",
            }
        )
    return sorted(rows, key=lambda item: str(item["source_name"]))


THIRD_PARTY_SOURCES = get_third_party_sources()


def source_url_for(source_name: str) -> str | None:
    config = get_third_party_sources().get(source_name)
    return config.source_url if config else None


def test_third_party_source_config(data: dict[str, Any], settings: Settings) -> dict[str, Any]:
    config = _config_from_dict(data)
    index_html, final_url = _fetch_html(config.source_url, settings, render=config.render_list_page)
    links = _extract_article_links(index_html, config)
    preview_links = [
        {
            "title": link.title,
            "url": link.url,
            "rank": link.rank,
        }
        for link in links[:5]
    ]
    return {
        "status": "completed",
        "message": "三方文章源自测通过",
        "final_url": final_url,
        "html_chars": len(index_html),
        "article_count": len(links),
        "preview_links": preview_links,
    }


def make_third_party_handler(source_name: str):
    def handler(settings: Settings) -> list[CrawlItem]:
        return crawl_latest(source_name, settings)

    return handler


def _cn_tz_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)))
        return parsed
    except ValueError:
        return None


def _normalize_url(url: str, *, drop_query: bool = True) -> str:
    parsed = urlparse(url.strip())
    path = re.sub(r"/{2,}", "/", parsed.path)
    query = "" if drop_query else parsed.query
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path.rstrip("/") or "/", "", query, ""))


def _stable_article_id(url: str, title: str, published_at: str | None) -> str:
    slug = urlparse(url).path.rstrip("/").split("/")[-1]
    if slug:
        return slugify(slug.rsplit(".", 1)[0], sha256_text(url)[:12])
    return sha256_text(f"{url}\n{title}\n{published_at or ''}")[:16]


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


def _fetch_html_httpx(client: httpx.Client, url: str) -> tuple[str, str]:
    response = client.get(url)
    response.raise_for_status()
    return response.text, str(response.url)


def _fetch_html_browser(url: str, settings: Settings) -> tuple[str, str]:
    options = ChromiumOptions()
    options.headless(True)
    options.set_load_mode("none")
    seconds = max(5, settings.crawler_timeout_ms // 1000)
    options.set_timeouts(base=seconds, page_load=seconds, script=seconds)
    if settings.crawler_proxy_server:
        options.set_proxy(settings.crawler_proxy_server)

    page = ChromiumPage(options)
    try:
        page.get(url)
        if settings.crawler_render_wait_ms:
            sleep(settings.crawler_render_wait_ms / 1000)
        return page.html, page.url
    finally:
        page.quit()


def _fetch_html(url: str, settings: Settings, *, render: bool = False) -> tuple[str, str]:
    if render:
        return _fetch_html_browser(url, settings)
    with _http_client(settings) as client:
        return _fetch_html_httpx(client, url)


def _clean_title(value: str) -> str:
    text = compact_text(value)
    return re.sub(r"\s+", " ", text).strip()


def _extract_article_links(index_html: str, config: ThirdPartySourceConfig) -> list[ArticleLink]:
    doc = lxml_html.fromstring(index_html)
    containers = doc.xpath(config.list_container_xpath)
    if not containers:
        raise ParseError(f"{config.source_name} 列表容器未找到")

    url_pattern = re.compile(config.article_url_regex)
    article_map: dict[str, ArticleLink] = {}
    rank = 0
    for anchor in containers[0].xpath(".//a[@href]"):
        href = (anchor.get("href") or "").strip()
        if not href or any(token in href for token in config.blocked_url_keywords):
            continue
        url = _normalize_url(urljoin(config.source_url, href))
        if not url_pattern.match(url):
            continue
        title = _clean_title(anchor.text_content() or "")
        existing = article_map.get(url)
        if existing:
            if title and (not existing.title or len(title) > len(existing.title)):
                existing.title = title
            continue
        rank += 1
        article_map[url] = ArticleLink(title=title, url=url, rank=rank)

    links = list(article_map.values())
    logger.info(
        "三方源列表解析完成 request_id=%s source_name=%s article_count=%s",
        current_request_id(),
        config.source_name,
        len(links),
    )
    if not links:
        raise ParseError(f"{config.source_name} 列表页未解析到文章链接")
    return links


def _extract_title(doc, fallback: str) -> str:
    selectors = [
        '//meta[@property="og:title"]/@content',
        '//meta[@name="twitter:title"]/@content',
        "//h1[1]//text()",
        "//title/text()",
    ]
    for selector in selectors:
        values = [_clean_title(str(text)) for text in doc.xpath(selector) if _clean_title(str(text))]
        if values:
            title = values[0]
            return title.split("|", 1)[0].split("_", 1)[0].strip()
    return fallback


def _extract_author(doc) -> str | None:
    selectors = [
        '//meta[@name="author"]/@content',
        '//meta[@property="article:author"]/@content',
        '//*[contains(@class, "author")]//text()',
        '//*[contains(@class, "post-author")]//text()',
    ]
    for selector in selectors:
        values = [_clean_title(str(text)) for text in doc.xpath(selector) if _clean_title(str(text))]
        if values:
            author = re.sub(r"^(作者|编辑|来源)[:：]\s*", "", values[0]).strip()
            return author[:80] if author else None
    return None


def _parse_date_from_url(url: str) -> datetime | None:
    match = re.search(r"/(20\d{2})/(\d{2})/(\d{2})/", url)
    if not match:
        return None
    year, month, day = map(int, match.groups())
    return datetime(year, month, day, tzinfo=timezone(timedelta(hours=8)))


def _extract_published_at(doc, url: str) -> str | None:
    selectors = [
        '//meta[@property="article:published_time"]/@content',
        '//meta[@name="publishdate"]/@content',
        '//meta[@name="pubdate"]/@content',
        "//time/@datetime",
        "//time//text()",
        '//*[contains(@class, "time")]//text()',
        '//*[contains(@class, "date")]//text()',
    ]
    for selector in selectors:
        for raw in doc.xpath(selector):
            text = _clean_title(str(raw))
            if not text:
                continue
            parsed = _parse_iso_datetime(text)
            if not parsed:
                match = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
                if match:
                    year, month, day = map(int, match.groups())
                    parsed = datetime(year, month, day, tzinfo=timezone(timedelta(hours=8)))
            if parsed:
                return parsed.isoformat()

    parsed_from_url = _parse_date_from_url(url)
    return parsed_from_url.isoformat() if parsed_from_url else None


def _extract_source_tags(doc) -> list[str]:
    values = []
    values.extend(doc.xpath('//meta[@property="article:tag"]/@content'))
    values.extend(doc.xpath('//a[contains(@href, "/tag/")]//text()'))
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        tag = _clean_title(str(raw))
        if not tag or tag in seen:
            continue
        seen.add(tag)
        cleaned.append(tag[:40])
    return cleaned[:12]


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
    candidates = [
        'string(//*[contains(@class, "article")])',
        'string(//*[contains(@class, "post")])',
        'string(//main)',
        "string(//body)",
    ]
    for selector in candidates:
        body_text = compact_text(doc.xpath(selector) or "")
        if len(body_text) >= 200:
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
        "wechat",
        "weixin",
        "qrcode",
        "qr",
        "tracking",
        "pixel",
        "banner-ad",
        "advert",
    )
    return not any(token in lower for token in blocked)


def _score_image(src: str, alt: str, index: int) -> tuple[int, str]:
    lower = f"{src} {alt}".lower()
    if any(token in lower for token in ("chart", "benchmark", "eval", "score", "榜单", "评测")):
        return 100, "正文评测或图表类图片"
    if any(token in lower for token in ("model", "product", "api", "agent", "deepseek", "gpt")):
        return 92, "正文产品或模型相关图片"
    return max(55, 88 - index * 4), "正文内容图片"


def _extract_images(article_html: str, base_url: str) -> list[dict[str, Any]]:
    doc = lxml_html.fromstring(article_html)
    img_nodes = doc.xpath("//article//img | //main//img | //body//img")
    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, img in enumerate(img_nodes):
        src = (
            img.get("src")
            or img.get("data-src")
            or img.get("data-original")
            or img.get("data-lazy-src")
            or ""
        ).strip()
        if not src:
            continue
        src = _normalize_url(urljoin(base_url, src), drop_query=False)
        if src in seen:
            continue
        alt = _clean_title(img.get("alt") or "")
        if not _is_important_image(src, alt):
            continue
        seen.add(src)
        score, reason = _score_image(src, alt, index)
        images.append(
            {
                "url": src,
                "alt": alt or None,
                "source": "article_image",
                "score": score,
                "reason": reason,
            }
        )
    images.sort(key=lambda item: int(item.get("score") or 0), reverse=True)
    return images[:8]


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


def _fetch_article_detail(link: ArticleLink, config: ThirdPartySourceConfig, settings: Settings) -> ArticleDetail | None:
    started_at = perf_counter()
    logger.info(
        "三方源文章详情抓取开始 request_id=%s source_name=%s rank=%s url=%s",
        current_request_id(),
        config.source_name,
        link.rank,
        link.url,
    )
    try:
        article_html, final_url = _fetch_html(link.url, settings, render=config.render_article_page)
        doc = lxml_html.fromstring(article_html)
        title = _extract_title(doc, link.title)
        published_at = _extract_published_at(doc, final_url)
        author = _extract_author(doc)
        source_tags = _extract_source_tags(doc)
        content_text = _extract_text(article_html)
        important_images = _extract_images(article_html, final_url)
        if len(content_text) < 80:
            logger.warning(
                "三方源文章正文过短，跳过 request_id=%s source_name=%s url=%s chars=%s",
                current_request_id(),
                config.source_name,
                final_url,
                len(content_text),
            )
            return None
        logger.info(
            "三方源文章详情抓取完成 request_id=%s source_name=%s url=%s chars=%s image_count=%s elapsed_ms=%s",
            current_request_id(),
            config.source_name,
            final_url,
            len(content_text),
            len(important_images),
            int((perf_counter() - started_at) * 1000),
        )
        return ArticleDetail(
            title=title or link.title,
            url=_normalize_url(final_url),
            published_at=published_at,
            author=author,
            content_text=content_text,
            source_tags=source_tags,
            important_images=important_images,
            list_rank=link.rank,
        )
    except Exception as exc:
        logger.warning(
            "三方源文章详情抓取失败 request_id=%s source_name=%s url=%s error=%s",
            current_request_id(),
            config.source_name,
            link.url,
            exc,
            exc_info=True,
        )
        return None


def _fetch_details_parallel(
    links: list[ArticleLink],
    config: ThirdPartySourceConfig,
    settings: Settings,
) -> list[ArticleDetail]:
    if not links:
        return []
    max_workers = min(len(links), max(1, settings.crawler_article_concurrency))
    started_at = perf_counter()
    logger.info(
        "开始并发抓取三方源文章详情 request_id=%s source_name=%s article_count=%s concurrency=%s",
        current_request_id(),
        config.source_name,
        len(links),
        max_workers,
    )
    details_by_url: dict[str, ArticleDetail] = {}
    failed_count = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {}
        for link in links:
            context = copy_context()
            future = executor.submit(context.run, _fetch_article_detail, link, config, settings)
            future_map[future] = link
        for future in as_completed(future_map):
            link = future_map[future]
            try:
                detail = future.result()
            except Exception as exc:
                failed_count += 1
                logger.warning(
                    "三方源文章详情并发任务异常 request_id=%s source_name=%s url=%s error=%s",
                    current_request_id(),
                    config.source_name,
                    link.url,
                    exc,
                    exc_info=True,
                )
                continue
            if detail:
                details_by_url[detail.url] = detail
            else:
                failed_count += 1

    ordered = [details_by_url[_normalize_url(link.url)] for link in links if _normalize_url(link.url) in details_by_url]
    logger.info(
        "文章详情抓取完成 request_id=%s source_name=%s success_count=%s failed_count=%s elapsed_ms=%s",
        current_request_id(),
        config.source_name,
        len(ordered),
        failed_count,
        int((perf_counter() - started_at) * 1000),
    )
    return ordered


def _parse_llm_json(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        try:
            data = json.loads(repair_json(text))
        except Exception as exc:
            raise LLMError(f"LLM 返回内容不是合法 JSON，原始返回: {content[:500]}") from exc
    if not isinstance(data, dict):
        raise LLMError("LLM 返回 JSON 顶层不是对象")
    return data


def _normalize_key(value: Any) -> str | None:
    text = str(value or "").lower()
    text = re.sub(r"[^a-z0-9.]+", "", text)
    return text or None


def _clean_relation_type(value: Any) -> str:
    text = str(value or "unknown").strip()
    return text if text in ALLOWED_RELATION_TYPES else "unknown"


def _clean_confidence(value: Any) -> str:
    text = str(value or "medium").strip()
    return text if text in ALLOWED_CONFIDENCE else "medium"


def _contains_signal(text: str, term: str) -> bool:
    normalized = term.lower()
    if re.fullmatch(r"[a-z0-9]+", normalized) and len(normalized) <= 4:
        return re.search(rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])", text) is not None
    return normalized in text


def _contains_any_signal(text: str, terms: tuple[str, ...]) -> bool:
    return any(_contains_signal(text, term) for term in terms)


def _infer_category_from_text(text: str) -> str | None:
    lower = text.lower()
    if _contains_any_signal(lower, STRONG_FINANCE_TERMS):
        return "finance"
    if _contains_any_signal(lower, STRONG_AGENT_TERMS):
        return "agent"
    if _contains_any_signal(lower, STRONG_LLM_TERMS):
        return "llm"
    return None


def _has_direct_ai_subject(text: str) -> bool:
    lower = text.lower()
    return _contains_any_signal(lower, DIRECT_AI_TECH_TERMS)


def _is_company_or_market_news_without_direct_ai(title: str, text: str) -> bool:
    combined = f"{title}\n{text}".lower()
    if not _contains_any_signal(combined, WEAK_COMPANY_OR_MARKET_TERMS):
        return False
    return not _has_direct_ai_subject(combined)


def _is_company_market_news(title: str, text: str) -> bool:
    title_lower = title.lower()
    combined = f"{title}\n{text}".lower()
    if _contains_any_signal(title_lower, COMPANY_MARKET_NEWS_TERMS):
        return True
    matched = sum(1 for term in COMPANY_MARKET_NEWS_TERMS if _contains_signal(combined, term))
    return matched >= 2


def _has_strict_finance_ai_subject(text: str) -> bool:
    lower = text.lower()
    return _has_direct_ai_subject(lower) and _contains_any_signal(lower, STRICT_FINANCE_AI_TERMS)


def _infer_non_finance_category(text: str) -> str:
    lower = text.lower()
    if _contains_any_signal(lower, STRONG_AGENT_TERMS):
        return "agent"
    if _contains_any_signal(lower, STRONG_LLM_TERMS):
        return "llm"
    return "other"


def _infer_relation_type(text: str) -> str:
    lower = text.lower()
    if any(term in lower for term in ("评测", "测试", "跑分", "benchmark", "对比")):
        return "benchmark"
    if any(term in lower for term in ("教程", "实操", "上手", "怎么用", "指南")):
        return "tutorial"
    if any(term in lower for term in ("体验", "我", "观点", "评论", "解读", "涨价", "价格")):
        return "commentary"
    return "independent"


def _normalize_product_key_from_text(text: str) -> str | None:
    lower = text.lower()
    patterns = [
        r"deepseek\s*[- ]?\s*[a-z0-9.]+",
        r"grok\s*[- ]?\s*[a-z0-9.]+",
        r"claude\s*[- ]?\s*[a-z0-9.]+",
        r"gpt\s*[- ]?\s*[0-9a-z.]+",
        r"gemini\s*[- ]?\s*[0-9a-z.]+",
        r"qwen\s*[- ]?\s*[0-9a-z.]+",
    ]
    for pattern in patterns:
        match = re.search(pattern, lower)
        if match:
            return _normalize_key(match.group(0))
    for term in ("deepseek", "grok", "claude", "gpt", "gemini", "qwen", "cursor"):
        if term in lower:
            return term
    return None


def _rule_based_relevance(detail: ArticleDetail) -> dict[str, Any] | None:
    title_and_tags = compact_text(f"{detail.title}\n{' '.join(detail.source_tags)}")
    text = compact_text(
        f"{detail.title}\n{' '.join(detail.source_tags)}\n{excerpt(detail.content_text, 1200)}"
    )
    title_only_lower = detail.title.lower()
    title_lower = title_and_tags.lower()
    lower = text.lower()
    if _is_company_market_news(title_only_lower, lower):
        return None
    if not _has_direct_ai_subject(f"{title_lower}\n{lower}"):
        return None
    if _is_company_or_market_news_without_direct_ai(title_only_lower, lower):
        return None

    category = _infer_category_from_text(title_lower) or _infer_category_from_text(lower)
    if not category:
        return None
    if category == "finance" and not _has_strict_finance_ai_subject(f"{title_lower}\n{lower}"):
        category = _infer_non_finance_category(f"{title_lower}\n{lower}")
        if category == "other":
            return None

    has_hardware_signal = any(term in lower for term in HARDWARE_OR_EMBODIED_TERMS)
    title_has_hardware_signal = any(term in title_lower for term in HARDWARE_OR_EMBODIED_TERMS)
    title_has_named_llm_product = any(
        term in title_only_lower
        for term in (
            "deepseek",
            "grok",
            "claude",
            "gpt",
            "openai",
            "anthropic",
            "gemini",
            "qwen",
            "通义",
            "kimi",
            "豆包",
            "cursor",
        )
    )
    if title_has_hardware_signal and not title_has_named_llm_product:
        return None
    has_clear_llm_signal = any(term in lower for term in STRONG_LLM_TERMS)
    if has_hardware_signal and not has_clear_llm_signal and not title_has_named_llm_product:
        return None

    relation_type = _infer_relation_type(lower)
    product_key = _normalize_product_key_from_text(title_only_lower) or _normalize_product_key_from_text(lower)
    company = infer_company(title=detail.title, content=detail.content_text) or normalize_company(product_key)
    domain = normalize_domain(category)
    reason = "命中三方源强相关兜底规则：标题、标签或正文中出现明确的大模型、Agent 或金融 AI 产品/技术信号。"
    duplicate_check = {
        "is_likely_duplicate": False,
        "reason": "规则兜底只能判断强相关，是否转载仍由 LLM 增强和系统端最终确认。",
    }
    comment_summary = None
    if relation_type in {"commentary", "benchmark", "tutorial"}:
        comment_summary = "该文章包含三方体验、评测、教程或解读属性，适合系统端尝试与官方源聚合。"

    return {
        "article_id": _stable_article_id(detail.url, detail.title, detail.published_at),
        "is_relevant": True,
        "category": category,
        "event_type": "opinion" if relation_type == "commentary" else ("tutorial" if relation_type == "tutorial" else "research" if relation_type == "benchmark" else "other"),
        "reason": reason,
        "matched_domains": [category, "rule_based_strong_signal"],
        "company": company,
        "domain": domain,
        "relation_type": relation_type,
        "relation_confidence": "medium",
        "relation_reason": reason,
        "duplicate_check": duplicate_check,
        "comment": {
            "summary": comment_summary,
            "sentiment": "unknown",
        }
        if comment_summary
        else None,
        "filter_source": "rule_based_fallback",
    }


def _filter_relevant_articles(
    details: list[ArticleDetail],
    config: ThirdPartySourceConfig,
    settings: Settings,
) -> dict[str, dict[str, Any]]:
    if not details:
        return {}
    if not settings.openai_api_key or settings.openai_api_key == "your-key":
        logger.error(
            "三方源 LLM 相关性筛选失败：OPENAI_API_KEY 未配置 request_id=%s source_name=%s item_count=%s",
            current_request_id(),
            config.source_name,
            len(details),
        )
        raise LLMError("OPENAI_API_KEY 未配置", raw_count=len(details))

    client = anthropic.Anthropic(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url.rstrip("/").removesuffix("/v1"),
        timeout=max(10, settings.crawler_timeout_ms / 1000),
    )
    rule_selected_map: dict[str, dict[str, Any]] = {}
    for detail in details:
        fallback = _rule_based_relevance(detail)
        if fallback:
            rule_selected_map[str(fallback["article_id"])] = fallback

    all_candidates = [
        {
            "article_id": _stable_article_id(detail.url, detail.title, detail.published_at),
            "title": detail.title,
            "url": detail.url,
            "published_at": detail.published_at,
            "author": detail.author,
            "source_tags": detail.source_tags,
            "excerpt": excerpt(detail.content_text, 650),
        }
        for detail in details
    ]
    base_prompt_payload = {
        "task": "filter_and_classify_third_party_ai_articles",
        "source_name": config.source_name,
        "platform": config.platform,
        "allowed_categories": sorted(ALLOWED_THIRD_PARTY_CATEGORIES),
        "allowed_companies": sorted(ALLOWED_COMPANIES),
        "allowed_domains": sorted(ALLOWED_DOMAINS),
        "keep_scope": [
            "LLM、大模型产品、模型平台、API、模型发布、模型使用体验",
            "Agent 产品、Agent 应用、Agent runtime、工具调用、自动化工作流",
            "金融 AI 产品与技术，且必须是金融业务场景里的 AI 产品、模型或工程能力，比如投研、交易、风控、合规、信贷、反欺诈、金融数据智能化",
            "直接服务于大模型或 Agent 的重要基础设施，例如推理、评测、RAG、MCP、向量检索、可观测性",
        ],
        "drop_scope": [
            "只与 AI 公司、AI 圈人物、高管变动、IPO、股票、市值、融资、并购、投资、公司估值、收购、诉讼、监管、组织架构有关，但没有直接 AI 产品、模型、Agent、API、评测、教程或金融 AI 应用信息的文章",
            "物理、具身智能、机器人、硬件、芯片、传感器、端侧算力等文章，除非主体明确是 LLM/Agent 软件能力或金融 AI 应用",
            "普通科技、投融资、公司合作、营销软文，且没有明确 AI 技术或 AI 产品信息",
            "只出现 AI 关键词但正文主要不是大模型、Agent 或金融 AI 的文章",
            "对官方公告的纯转载、照搬或轻微改写，如果没有额外体验、评测、观点或教程价值，应标记 duplicate",
        ],
        "relation_rules": {
            "duplicate": "照搬或近似转载官方信息",
            "commentary": "评价、解读、体验、观点",
            "benchmark": "评测、对比、跑分、性能测试",
            "tutorial": "教程、实践步骤、使用说明",
            "independent": "与现有官方源没有直接对应，但本身有价值",
            "unknown": "无法判断",
        },
        "key_rules": {
            "company": "只能是 allowed_companies 之一；无法判断或不在值域内必须为 null",
            "domain": "只能是 agent/llm/other；金融 AI 仅指金融业务场景里的 AI 产品或工程实践，不要因为出现成本、计费、可观测性、支付公司、收购、估值、融资就判为 finance；成本追踪、路由、日志、仪表盘等 AI 平台工程内容通常归 llm 或 agent；只与公司经营、人事、股票相关但无直接 AI 产品信息时应丢弃，不要返回 other",
        },
        "required_output_schema": {
            "selected_articles": [
                {
                    "article_id": "必须原样返回候选里的 article_id",
                    "is_relevant": True,
                    "category": "llm/agent/finance",
                    "company": "string|null，只能是 allowed_companies 之一",
                    "domain": "agent/llm/other",
                    "event_type": "product_update/model_update/research/tutorial/opinion/other",
                    "reason": "为什么保留，中文 1-3 句",
                    "matched_domains": ["llm/agent/finance/agent_runtime/ai_infra"],
                    "relation_type": "duplicate/commentary/benchmark/tutorial/independent/unknown",
                    "relation_confidence": "low/medium/high",
                    "relation_reason": "中文说明关系判断依据",
                    "duplicate_check": {
                        "is_likely_duplicate": False,
                        "reason": "中文原因",
                    },
                    "comment": {
                        "summary": "如果是评价/体验/评测/教程，概括三方观点或贡献，中文 1-3 句；否则 null",
                        "sentiment": "positive/neutral/mixed/negative/unknown",
                    },
                }
            ],
            "dropped_articles": [
                {
                    "article_id": "候选 article_id",
                    "reason": "丢弃原因",
                }
            ],
        },
        "rules": {
            "output": "只输出 JSON 对象，不要 Markdown，不要解释",
            "strict_filter": "宁可少保留，也不要保留弱相关内容；AI 公司经营、人事、IPO、股票、市值、融资、并购、收购新闻默认丢弃；硬件、机器人、具身智能、物理世界数据默认丢弃",
            "direct_ai_only": "保留内容必须直接讨论 AI 产品、模型、Agent、模型 API、MCP/RAG/推理等大模型基础设施、评测/教程/使用体验，或金融 AI 应用；仅出现 OpenAI/Anthropic/英伟达等公司名不算相关；成本、计费、可观测性、路由、日志、仪表盘这类 AI 平台工程内容通常归 llm 或 agent，而不是 finance",
            "company_value_domain": "company 不允许自由创造新值；只能从 allowed_companies 选择，否则返回 null",
            "faithfulness": "只能根据候选标题、标签和正文片段判断，不要编造未出现的产品名或版本号",
        },
    }
    if config.source_name == "aihot":
        base_prompt_payload["target_audience"] = "金融 AI 科技公司的后端开发人员"
        base_prompt_payload["keep_scope"] = [
            "与 LLM 或 Agent 强相关的产品发布、平台能力、API、SDK、模型服务、Agent runtime、工具调用、MCP、RAG、推理、可观测性、成本追踪、工程集成和后端实践；这些工程内容通常归 llm 或 agent，不归 finance",
            "对金融 AI 科技公司的后端开发、模型接入、Agent 编排、成本监控、稳定性、安全性、权限/审计等工程工作有直接参考价值的内容；注意这只是目标读者，不等于内容分类为金融 AI",
            "具体产品或开发者平台的可用能力变化，例如模型 API、Analytics API、代码托管、Agent 支付、Claude Code、OpenRouter、Cursor、LangChain 等",
        ]
        base_prompt_payload["drop_scope"] = [
            "AI 相关股市、A 股、美股、IPO、市值、营收、融资、并购、收购、投资、公司估值等资本市场信息",
            "AI 公司高管变动、人物新闻、组织调整、访谈八卦、观点争议、招聘裁员等非产品/非工程内容",
            "机器人、具身智能、硬件、芯片、电力、数据中心、算力基础设施新闻，除非正文明确给出 LLM/Agent 后端开发可直接使用的产品/API/平台能力",
            "泛 AI 行业动态、营销软文、政策资讯、普通应用案例，且没有具体 LLM/Agent 产品能力或后端工程价值",
            "只出现 AI 公司名或模型名，但主体不是产品能力、API、Agent、模型平台、工程实践的文章",
        ]
        base_prompt_payload["rules"] = {
            **base_prompt_payload["rules"],
            "aihot_strict_business_context": (
                "AIHOT 候选只面向金融 AI 科技公司的后端开发人员。"
                "保留项必须同时满足：1) 与 LLM 或 Agent 强相关；2) 与具体产品/API/平台/工程实践相关；"
                "3) 对金融科技后端开发有帮助。注意：面向金融科技公司不等于 finance 分类，成本、计费、可观测性、路由、日志、仪表盘等 AI 平台工程内容通常归 llm 或 agent。"
                "AI 公司收购、融资、估值、股价、高管变动、人物新闻、公司合作、营销软文都默认丢弃。任一条件不满足就丢弃。"
            ),
        }

    started_at = perf_counter()
    batch_size = max(1, min(20, settings.crawler_filter_batch_size))
    logger.info(
        "开始 LLM 相关性筛选 request_id=%s source_name=%s item_count=%s batch_size=%s model=%s",
        current_request_id(),
        config.source_name,
        len(details),
        batch_size,
        settings.openai_model,
    )
    selected_map: dict[str, dict[str, Any]] = {}
    detail_by_id = {
        _stable_article_id(detail.url, detail.title, detail.published_at): detail
        for detail in details
    }
    dropped_count = 0
    llm_failed_batches = 0

    for batch_start in range(0, len(all_candidates), batch_size):
        batch = all_candidates[batch_start : batch_start + batch_size]
        batch_ids = [str(candidate["article_id"]) for candidate in batch]
        prompt_payload = {**base_prompt_payload, "candidates": batch}
        try:
            response = create_message_with_retry(
                client,
                settings,
                log_label=f"三方源 LLM 相关性筛选 source_name={config.source_name} batch_start={batch_start}",
                model=settings.openai_model,
                max_tokens=3072,
                temperature=0,
                system=(
                    "你是三方 AI 资讯筛选器，负责筛掉弱相关内容，并抽取与官方源聚合所需的候选关系。"
                    "必须返回严格 JSON。"
                ),
                messages=[{"role": "user", "content": json.dumps(prompt_payload, ensure_ascii=False)}],
            )
            content = response.content[0].text if response.content else ""
            data = _parse_llm_json(content)
            selected = data.get("selected_articles")
            if not isinstance(selected, list):
                raise LLMError("LLM 返回格式错误：selected_articles 不是数组")
            dropped = data.get("dropped_articles") if isinstance(data.get("dropped_articles"), list) else []
            dropped_count += len(dropped)
        except LLMError as exc:
            llm_failed_batches += 1
            fallback_batch = {
                article_id: fallback
                for article_id, fallback in rule_selected_map.items()
                if article_id in batch_ids
            }
            logger.warning(
                "三方源 LLM 筛选批次失败，使用严格规则兜底 request_id=%s source_name=%s batch_start=%s batch_size=%s fallback_count=%s error=%s",
                current_request_id(),
                config.source_name,
                batch_start,
                len(batch),
                len(fallback_batch),
                exc,
                exc_info=True,
            )
            selected = list(fallback_batch.values())

        for item in selected:
            if not isinstance(item, dict) or not item.get("is_relevant"):
                continue
            article_id = str(item.get("article_id") or "").strip()
            category = str(item.get("category") or "other").strip()
            if not article_id or category not in ALLOWED_THIRD_PARTY_CATEGORIES:
                continue
            detail = detail_by_id.get(article_id)
            if detail:
                combined_text = compact_text(
                    f"{detail.title}\n{' '.join(detail.source_tags)}\n{excerpt(detail.content_text, 1600)}"
                )
                if _is_company_market_news(detail.title, combined_text):
                    logger.info(
                        "丢弃三方源公司/资本市场新闻 request_id=%s source_name=%s article_id=%s title=%s",
                        current_request_id(),
                        config.source_name,
                        article_id,
                        detail.title,
                    )
                    continue
                if category == "finance" and not _has_strict_finance_ai_subject(combined_text):
                    corrected_category = _infer_non_finance_category(combined_text)
                    if corrected_category == "other":
                        logger.info(
                            "丢弃错误归类为金融 AI 的三方源文章 request_id=%s source_name=%s article_id=%s title=%s",
                            current_request_id(),
                            config.source_name,
                            article_id,
                            detail.title,
                        )
                        continue
                    logger.info(
                        "修正三方源 category finance -> %s request_id=%s source_name=%s article_id=%s title=%s",
                        corrected_category,
                        current_request_id(),
                        config.source_name,
                        article_id,
                        detail.title,
                    )
                    category = corrected_category
            item["category"] = category
            item["company"] = normalize_company(item.get("company"))
            item["domain"] = normalize_domain(item.get("domain") or category)
            item["relation_type"] = _clean_relation_type(item.get("relation_type"))
            item["relation_confidence"] = _clean_confidence(item.get("relation_confidence"))
            item["filter_source"] = item.get("filter_source") or "llm"
            selected_map[article_id] = item

    for article_id, selected_item in list(selected_map.items()):
        if selected_item.get("filter_source") == "llm":
            continue
        if article_id not in rule_selected_map:
            del selected_map[article_id]

    logger.info(
        "LLM 筛选完成 request_id=%s source_name=%s kept_count=%s dropped_count=%s failed_batch_count=%s rule_fallback_count=%s rule_fallback_ids=%s elapsed_ms=%s",
        current_request_id(),
        config.source_name,
        len(selected_map),
        dropped_count,
        llm_failed_batches,
        sum(1 for item in selected_map.values() if item.get("filter_source") == "rule_based_fallback"),
        [article_id for article_id, item in selected_map.items() if item.get("filter_source") == "rule_based_fallback"],
        int((perf_counter() - started_at) * 1000),
    )
    return selected_map


def _build_item(detail: ArticleDetail, filter_info: dict[str, Any], config: ThirdPartySourceConfig) -> CrawlItem:
    article_id = _stable_article_id(detail.url, detail.title, detail.published_at)
    content_text = compact_text(detail.content_text)
    content_hash = sha256_text(f"{detail.title}\n{detail.published_at or ''}\n{content_text}")
    primary_image = _to_primary_image(detail.important_images[0] if detail.important_images else None)
    image_candidates = _to_image_candidates(detail.important_images)
    now = _cn_tz_now().isoformat()

    duplicate_check = filter_info.get("duplicate_check") if isinstance(filter_info.get("duplicate_check"), dict) else {}
    comment = filter_info.get("comment") if isinstance(filter_info.get("comment"), dict) else None
    if comment:
        comment = {
            **comment,
            "source_url": detail.url,
            "source_name": config.source_name,
            "published_at": detail.published_at,
        }

    company = normalize_company(filter_info.get("company")) or infer_company(
        source_name=config.source_name,
        title=detail.title,
        content=content_text,
        metadata={"platform": config.platform},
    )
    domain = normalize_domain(filter_info.get("domain") or filter_info.get("category"))

    metadata = {
        "platform": config.platform,
        "source_rank": detail.list_rank,
        "source_tags": list(dict.fromkeys([*config.source_tags, *detail.source_tags])),
        "duplicate_check": duplicate_check,
        "comment": comment,
        "third_party_filter": {
            "is_relevant": True,
            "reason": filter_info.get("reason"),
            "matched_domains": filter_info.get("matched_domains")
            if isinstance(filter_info.get("matched_domains"), list)
            else [],
        },
        "important_images": detail.important_images,
        "important_image_urls": [image["url"] for image in detail.important_images if image.get("url")],
        "primary_image_url": detail.important_images[0]["url"] if detail.important_images else None,
        "parse_method": "generic_third_party_httpx_trafilatura",
        "content_depth": "rich" if len(content_text) >= 1500 else "normal",
        "crawled_at": now,
    }

    tags = list(
        dict.fromkeys(
            [
                config.platform,
                "三方资讯",
                str(filter_info.get("category") or "other"),
                *config.source_tags,
                *detail.source_tags[:5],
            ]
        )
    )

    return CrawlItem(
        external_id=f"{config.source_name}:article:{article_id}",
        source_name=config.source_name,
        source_type="third_party_article",
        source_url=config.source_url,
        original_url=detail.url,
        title=detail.title,
        summary=None,
        category=filter_info.get("category") or "other",
        event_type=filter_info.get("event_type") or "other",
        entities=[],
        tags=tags,
        published_at=detail.published_at,
        author=detail.author or config.platform,
        language="zh",
        content_hash=content_hash,
        content_excerpt=excerpt(content_text, 1200),
        raw_content={
            "article_title": detail.title,
            "article_url": detail.url,
            "published_at": detail.published_at,
            "author": detail.author,
            "full_text": content_text,
            "images": detail.important_images,
            "source_tags": detail.source_tags,
            "third_party_filter": filter_info,
        },
        key_points=[],
        technical_details=[],
        value_interpretation=None,
        impact_scope=[],
        risk_or_limitations=[],
        recommended_action=None,
        evidence_excerpts=[],
        information_gaps=[],
        content_depth=metadata["content_depth"],
        primary_image=primary_image,
        image_candidates=image_candidates,
        metadata=metadata,
        company=company,
        domain=domain,
        relation=None,
        llm_status="skipped",
        processing_status="normalized",
    )


def _apply_request_limits(
    details: list[ArticleDetail],
    source_name: str,
) -> list[ArticleDetail]:
    options = current_crawl_options()
    since_dt = effective_since(options.get("since"))
    before = len(details)
    details = [
        detail
        for detail in details
        if is_recent_window_match(
            detail.published_at,
            since_dt=since_dt,
            date_only=is_date_only_timestamp(detail.published_at),
        )
    ]
    logger.info(
        "三方源按时间窗口过滤完成 request_id=%s source_name=%s before_count=%s after_count=%s since=%s",
        current_request_id(),
        source_name,
        before,
        len(details),
        format_for_log(since_dt),
    )
    return details


def crawl_latest(source_name: str, settings: Settings) -> list[CrawlItem]:
    config = get_third_party_sources().get(source_name)
    if not config:
        raise CrawlError(f"未知三方信源: {source_name}")

    started_at = perf_counter()
    options = current_crawl_options()
    max_items = int(options.get("max_items") or config.default_max_items)
    max_candidates = max(max_items * 2, config.default_max_candidates)
    logger.info(
        "三方源抓取流程开始 request_id=%s source_name=%s source_url=%s max_candidates=%s max_items=%s",
        current_request_id(),
        config.source_name,
        config.source_url,
        max_candidates,
        max_items,
    )

    try:
        index_html, final_url = _fetch_html(config.source_url, settings, render=config.render_list_page)
        logger.info(
            "三方源列表页抓取完成 request_id=%s source_name=%s final_url=%s html_chars=%s",
            current_request_id(),
            config.source_name,
            final_url,
            len(index_html),
        )
        links = _extract_article_links(index_html, config)[:max_candidates]
    except ParseError:
        raise
    except httpx.HTTPError as exc:
        logger.exception("三方源列表页访问失败 request_id=%s source_name=%s", current_request_id(), config.source_name)
        raise CrawlError(f"无法访问三方源列表页: {config.source_name}") from exc
    except Exception as exc:
        logger.exception("三方源列表页抓取失败 request_id=%s source_name=%s", current_request_id(), config.source_name)
        raise CrawlError(f"无法抓取三方源列表页: {config.source_name}") from exc

    details = _fetch_details_parallel(links, config, settings)
    details = _apply_request_limits(details, config.source_name)
    if not details:
        logger.warning(
            "三方源没有可用文章详情 request_id=%s source_name=%s elapsed_ms=%s",
            current_request_id(),
            config.source_name,
            int((perf_counter() - started_at) * 1000),
        )
        return []

    filter_map = _filter_relevant_articles(details, config, settings)
    items: list[CrawlItem] = []
    seen_external_ids: set[str] = set()
    seen_hashes: set[str] = set()
    for detail in details:
        article_id = _stable_article_id(detail.url, detail.title, detail.published_at)
        filter_info = filter_map.get(article_id)
        if not filter_info:
            continue
        item = _build_item(detail, filter_info, config)
        if item.external_id in seen_external_ids or item.content_hash in seen_hashes:
            continue
        seen_external_ids.add(item.external_id)
        if item.content_hash:
            seen_hashes.add(item.content_hash)
        items.append(item)
        if len(items) >= max_items:
            break

    domain_counts: dict[str, int] = {}
    company_count = 0
    for item in items:
        domain_counts[item.domain] = domain_counts.get(item.domain, 0) + 1
        if item.company:
            company_count += 1
    logger.info(
        "三方源 company/domain 抽取完成 request_id=%s source_name=%s domain_counts=%s company_count=%s",
        current_request_id(),
        config.source_name,
        domain_counts,
        company_count,
    )
    logger.info(
        "三方源抓取流程完成 request_id=%s source_name=%s item_count=%s elapsed_ms=%s",
        current_request_id(),
        config.source_name,
        len(items),
        int((perf_counter() - started_at) * 1000),
    )
    return items
