from __future__ import annotations

import base64
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import perf_counter
from urllib.parse import urlparse

import anthropic
from json_repair import repair_json
from DrissionPage import ChromiumOptions, ChromiumPage

from ..config import Settings
from ..log_context import current_request_id
from ..schemas import CrawlItem
from ..services.llm import LLMError
from ..services.github import GitHubAPIError, github_get
from ..utils.aggregation import build_aggregation_metadata, normalize_match_key
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt
from .exceptions import CrawlError, ParseError


SOURCE_NAME = "github_trending"
SOURCE_URL = "https://github.com/trending"
logger = logging.getLogger("crawler")


@dataclass(slots=True)
class TrendingRepo:
    rank: int
    full_name: str
    url: str
    description: str | None
    language: str | None
    stars: int | None
    forks: int | None
    stars_today: int | None


def _parse_int(text: str | None) -> int | None:
    if not text:
        return None
    cleaned = re.sub(r"[,\s]", "", text.strip())
    try:
        return int(cleaned)
    except ValueError:
        return None


def _fetch_readme_excerpt(full_name: str, settings: Settings) -> str | None:
    started_at = perf_counter()
    logger.info(
        "github_trending README 抓取开始 request_id=%s repo=%s",
        current_request_id(),
        full_name,
    )
    try:
        data = github_get(f"/repos/{full_name}/readme", settings)
    except GitHubAPIError as exc:
        logger.warning(
            "github_trending README 抓取失败 request_id=%s repo=%s error=%s",
            current_request_id(),
            full_name,
            exc,
            exc_info=True,
        )
        return None

    if not isinstance(data, dict):
        logger.warning(
            "github_trending README 返回结构异常 request_id=%s repo=%s payload_type=%s",
            current_request_id(),
            full_name,
            type(data).__name__,
        )
        return None

    content = data.get("content")
    encoding = str(data.get("encoding") or "").lower()
    if not isinstance(content, str) or not content.strip() or encoding != "base64":
        logger.warning(
            "github_trending README 无可用内容 request_id=%s repo=%s encoding=%s",
            current_request_id(),
            full_name,
            encoding,
        )
        return None

    try:
        raw_text = base64.b64decode(content).decode("utf-8", errors="replace")
    except Exception as exc:
        logger.warning(
            "github_trending README 解码失败 request_id=%s repo=%s error=%s",
            current_request_id(),
            full_name,
            exc,
            exc_info=True,
        )
        return None

    text = compact_text(raw_text)
    logger.info(
        "github_trending README 抓取完成 request_id=%s repo=%s chars=%s elapsed_ms=%s",
        current_request_id(),
        full_name,
        len(text),
        int((perf_counter() - started_at) * 1000),
    )
    return text if text else None


def _cn_tz_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def _parse_article(article, rank: int) -> TrendingRepo | None:
    link_elem = article.ele("css:h2 a", timeout=0)
    if not link_elem:
        return None
    raw_href = link_elem.attr("href") or ""
    # DrissionPage returns absolute URLs; extract just the path
    from urllib.parse import urlparse
    path = urlparse(raw_href).path.strip("/")
    if not path or "/" not in path:
        return None
    full_name = path
    url = f"https://github.com/{full_name}"

    desc_elem = article.ele("css:p", timeout=0)
    raw_desc = compact_text(desc_elem.text) if desc_elem else ""
    description = raw_desc if raw_desc else None

    lang_elem = article.ele("css:[itemprop='programmingLanguage']", timeout=0)
    language = lang_elem.text.strip() if lang_elem else None

    stars_link = article.ele(f'css:a[href="/{full_name}/stargazers"]', timeout=0)
    stars_forks_match = None
    if stars_link:
        m = re.search(r"([\d,]+)", stars_link.text or "")
        stars = _parse_int(m.group(1)) if m else None
    else:
        stars = None

    forks_link = article.ele(f'css:a[href="/{full_name}/forks"]', timeout=0)
    if forks_link:
        m = re.search(r"([\d,]+)", forks_link.text or "")
        forks = _parse_int(m.group(1)) if m else None
    else:
        forks = None

    article_text = article.text or ""
    m = re.search(r"([\d,]+)\s+stars?\s+today", article_text, re.IGNORECASE)
    stars_today = _parse_int(m.group(1)) if m else None

    return TrendingRepo(
        rank=rank,
        full_name=full_name,
        url=url,
        description=description,
        language=language,
        stars=stars,
        forks=forks,
        stars_today=stars_today,
    )


def _crawl_page(settings: Settings) -> list[TrendingRepo]:
    started_at = perf_counter()
    options = ChromiumOptions()
    options.headless(True)
    options.set_load_mode("none")
    seconds = max(5, settings.crawler_timeout_ms // 1000)
    options.set_timeouts(base=seconds, page_load=seconds, script=seconds)
    if settings.crawler_proxy_server:
        options.set_proxy(settings.crawler_proxy_server)

    page = ChromiumPage(options)
    try:
        logger.info(
            "github_trending 页面抓取开始 request_id=%s url=%s timeout_seconds=%s proxy_configured=%s",
            current_request_id(),
            SOURCE_URL,
            seconds,
            bool(settings.crawler_proxy_server),
        )
        page.get(SOURCE_URL)
        logger.info(
            "github_trending 页面已打开 request_id=%s url=%s",
            current_request_id(),
            SOURCE_URL,
        )
        page.wait.ele_displayed("css:article.Box-row", timeout=seconds)

        articles = page.eles("css:article.Box-row")
        logger.info(
            "github_trending 页面条目定位完成 request_id=%s article_count=%s",
            current_request_id(),
            len(articles),
        )
        if not articles:
            raise ParseError("GitHub Trending 页面未找到项目条目")

        repos: list[TrendingRepo] = []
        for i, article in enumerate(articles, start=1):
            repo = _parse_article(article, i)
            if repo:
                repos.append(repo)
        logger.info(
            "github_trending 页面抓取完成 request_id=%s parsed_repo_count=%s elapsed_ms=%s",
            current_request_id(),
            len(repos),
            int((perf_counter() - started_at) * 1000),
        )
        return repos
    except ParseError:
        logger.exception("github_trending 页面解析失败 request_id=%s", current_request_id())
        raise
    except Exception as exc:
        logger.exception(
            "github_trending 页面抓取失败 request_id=%s error=%s",
            current_request_id(),
            exc,
        )
        raise CrawlError("无法访问 GitHub Trending 页面") from exc
    finally:
        page.quit()


def _parse_llm_json(content: str) -> dict:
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
            raise LLMError(f"LLM 返回内容不是合法 JSON，原始返回: {content[:300]}") from exc
    if not isinstance(data, dict):
        raise LLMError("LLM 返回 JSON 顶层不是对象")
    return data


def _filter_ai_repos(candidates: list[TrendingRepo], settings: Settings) -> list[dict]:
    if not settings.openai_api_key or settings.openai_api_key == "your-key":
        logger.error(
            "github_trending AI 项目筛选跳过：LLM key 未配置 request_id=%s candidate_count=%s",
            current_request_id(),
            len(candidates),
        )
        raise LLMError("OPENAI_API_KEY 未配置", raw_count=len(candidates))

    client = anthropic.Anthropic(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url.rstrip("/").removesuffix("/v1"),
        timeout=max(10, settings.crawler_timeout_ms / 1000),
    )

    candidates_payload = [
        {
            "rank": r.rank,
            "full_name": r.full_name,
            "description": r.description or "",
            "language": r.language or "",
            "stars_today": r.stars_today,
        }
        for r in candidates
    ]

    prompt_payload = {
        "task": "filter_ai_related_github_trending",
        "ai_domains": ["AI Agent", "大模型应用", "AI 基础设施", "金融 AI"],
        "ai_domains_detail": {
            "AI Agent": "Agent runtime、Agent framework、Agent app、multi-agent、automation agent",
            "大模型应用": "LLM app、RAG、prompt、chatbot、模型应用工具",
            "AI 基础设施": "inference、serving、evaluation、observability、vector database、MCP、tool calling",
            "金融 AI": "finance AI、trading research tools、risk、quant AI、financial data AI",
        },
        "not_ai": [
            "普通前端框架（与 AI 无关的 UI、CSS、组件库）",
            "普通系统工具（与 AI 无关的 CLI、数据库、运维工具）",
            "普通游戏/娱乐项目（除非明确包含 AI 技术）",
            "仅名字疑似 AI 但 description 和 language 不支持时不命中",
        ],
        "required_output_schema": {
            "ai_related_repositories": [
                {
                    "full_name": "owner/repo",
                    "is_ai_related": True,
                    "ai_relevance_type": "AI Agent | 大模型应用 | AI 基础设施 | 金融 AI | 其他 AI",
                    "reason": "命中理由，1-3 句，不超过 200 字符",
                    "summary_zh": "将 description 生成更完整的中文概括；优先写清项目用途、核心功能、适用场景和与 AI 的关系，2-4 句，最多 500 个中文字符；原 description 为空时返回空字符串",
                }
            ]
        },
        "rules": {
            "output": "只输出 JSON 对象，不要 Markdown，不要解释",
            "faithfulness": "严格依据 description 和 language 判断，不命中时 ai_related_repositories 返回空数组",
            "summary_language": "summary_zh 必须是中文；尽量概括得更完整，但不得添加 description 中没有的信息",
        },
        "candidates": candidates_payload,
    }

    started_at = perf_counter()
    logger.info(
        "github_trending AI 项目筛选开始 request_id=%s candidate_count=%s model=%s",
        current_request_id(),
        len(candidates),
        settings.openai_model,
    )
    try:
        response = client.messages.create(
            model=settings.openai_model,
            max_tokens=2048,
            temperature=0,
            system=(
                "你是 AI 相关项目筛选器，从 GitHub Trending 候选仓库中识别与 AI 相关的项目。"
                "必须返回严格 JSON。"
            ),
            messages=[
                {
                    "role": "user",
                    "content": json.dumps(prompt_payload, ensure_ascii=False),
                },
            ],
        )
    except anthropic.APIError as exc:
        logger.exception(
            "github_trending AI 项目筛选 LLM 调用失败 request_id=%s candidate_count=%s model=%s error=%s",
            current_request_id(),
            len(candidates),
            settings.openai_model,
            exc,
        )
        raise LLMError(f"LLM 调用失败: {exc}", raw_count=len(candidates)) from exc

    content = response.content[0].text if response.content else ""
    try:
        data = _parse_llm_json(content)
    except LLMError as exc:
        logger.exception(
            "github_trending AI 项目筛选结果解析失败 request_id=%s candidate_count=%s raw_response_excerpt=%s",
            current_request_id(),
            len(candidates),
            content[:300],
        )
        raise LLMError(str(exc), raw_count=len(candidates)) from exc

    ai_repos = data.get("ai_related_repositories")
    if not isinstance(ai_repos, list):
        logger.error(
            "github_trending AI 项目筛选返回结构不合法 request_id=%s candidate_count=%s keys=%s",
            current_request_id(),
            len(candidates),
            list(data.keys()),
        )
        raise LLMError(
            "LLM 返回格式错误，ai_related_repositories 不是数组",
            raw_count=len(candidates),
        )
    filtered = [r for r in ai_repos if isinstance(r, dict) and r.get("is_ai_related")]
    logger.info(
        "github_trending AI 项目筛选完成 request_id=%s candidate_count=%s matched_count=%s elapsed_ms=%s matched_repos=%s",
        current_request_id(),
        len(candidates),
        len(filtered),
        int((perf_counter() - started_at) * 1000),
        [r.get("full_name") for r in filtered if isinstance(r, dict)],
    )
    return filtered


def _summarize_trending_repo(
    repo: TrendingRepo,
    ai_info: dict,
    settings: Settings,
    readme_excerpt: str | None,
) -> str | None:
    fallback = compact_text(str(ai_info.get("summary_zh") or ""))
    source_text = compact_text(readme_excerpt or repo.description or "")
    if not source_text:
        logger.warning(
            "github_trending 摘要回退：无可用原文 request_id=%s repo=%s",
            current_request_id(),
            repo.full_name,
        )
        return fallback or None

    if not settings.openai_api_key or settings.openai_api_key == "your-key":
        logger.warning(
            "github_trending 摘要回退：LLM key 未配置 request_id=%s repo=%s",
            current_request_id(),
            repo.full_name,
        )
        return fallback or None

    client = anthropic.Anthropic(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url.rstrip("/").removesuffix("/v1"),
        timeout=max(10, settings.crawler_timeout_ms / 1000),
    )

    prompt_payload = {
        "task": "summarize_github_trending_repository",
        "source_type": "readme" if readme_excerpt else "description",
        "repository": {
            "full_name": repo.full_name,
            "language": repo.language or "",
            "stars_today": repo.stars_today,
            "trending_rank": repo.rank,
        },
        "ai_context": {
            "ai_relevance_type": str(ai_info.get("ai_relevance_type") or ""),
            "ai_relevance_reason": str(ai_info.get("reason") or ""),
        },
        "source_material": {
            "description": repo.description or "",
            "readme_excerpt": readme_excerpt or "",
        },
        "requirements": {
            "summary_zh": (
                "必须是中文，2-4 句，最多 500 个中文字符；"
                "尽量覆盖项目主要功能、技术实现/架构、适用场景，以及 README 或 description 中有信息量的部分；"
                "如果只有 description，就基于 description 做保守概括；不得编造原文没有的内容。"
            ),
        },
    }

    started_at = perf_counter()
    logger.info(
        "github_trending 摘要生成开始 request_id=%s repo=%s source_type=%s model=%s",
        current_request_id(),
        repo.full_name,
        "readme" if readme_excerpt else "description",
        settings.openai_model,
    )
    try:
        response = client.messages.create(
            model=settings.openai_model,
            max_tokens=1024,
            temperature=0,
            system=(
                "你是 GitHub Trending 项目的中文摘要生成器。"
                "必须返回严格 JSON，且 summary_zh 要比普通摘要更充实。"
            ),
            messages=[
                {
                    "role": "user",
                    "content": json.dumps(prompt_payload, ensure_ascii=False),
                },
            ],
        )
    except anthropic.APIError as exc:
        logger.warning(
            "github_trending 摘要 LLM 调用失败，使用回退摘要 request_id=%s repo=%s error=%s",
            current_request_id(),
            repo.full_name,
            exc,
            exc_info=True,
        )
        return fallback or None

    content = response.content[0].text if response.content else ""
    try:
        data = _parse_llm_json(content)
    except LLMError as exc:
        logger.warning(
            "github_trending 摘要结果解析失败，使用回退摘要 request_id=%s repo=%s error=%s raw_response_excerpt=%s",
            current_request_id(),
            repo.full_name,
            exc,
            content[:300],
            exc_info=True,
        )
        return fallback or None

    summary = compact_text(str(data.get("summary_zh") or ""))
    if summary:
        logger.info(
            "github_trending 摘要生成完成 request_id=%s repo=%s chars=%s elapsed_ms=%s",
            current_request_id(),
            repo.full_name,
            len(summary),
            int((perf_counter() - started_at) * 1000),
        )
        return summary
    logger.warning(
        "github_trending 摘要为空，使用回退摘要 request_id=%s repo=%s",
        current_request_id(),
        repo.full_name,
    )
    return fallback or None


def _build_tags(ai_type: str, language: str | None) -> list[str]:
    tags = ["GitHub Trending", "AI"]
    if "Agent" in ai_type:
        tags.append("Agent")
    if "大模型" in ai_type or "LLM" in ai_type:
        tags.append("LLM")
    if "基础设施" in ai_type:
        tags.append("AI 基础设施")
    if "金融" in ai_type:
        tags.append("金融AI")
    if language:
        tags.append(language)
    return tags


def _build_item(
    repo: TrendingRepo,
    ai_info: dict,
    crawl_date: str,
    published_at: str,
    settings: Settings,
    readme_excerpt: str | None,
) -> CrawlItem:
    logger.info(
        "github_trending item 组装开始 request_id=%s repo=%s rank=%s stars=%s stars_today=%s",
        current_request_id(),
        repo.full_name,
        repo.rank,
        repo.stars,
        repo.stars_today,
    )
    owner, _, repo_name = repo.full_name.partition("/")
    repo_key = normalize_match_key(repo_name)
    ai_type = str(ai_info.get("ai_relevance_type") or "其他 AI").strip()
    ai_reason = str(ai_info.get("reason") or "").strip()[:200]
    summary_zh = _summarize_trending_repo(repo, ai_info, settings, readme_excerpt)

    content_text = compact_text(
        f"{repo.full_name}\n{repo.description or ''}\n{readme_excerpt or ''}\nstars_today={repo.stars_today}\ndate={crawl_date}"
    )
    content_hash = sha256_text(content_text)

    item = CrawlItem(
        external_id=f"{SOURCE_NAME}:{crawl_date}:{repo.full_name}",
        source_name=SOURCE_NAME,
        source_type="github_trending",
        source_url=SOURCE_URL,
        original_url=repo.url,
        title=f"{repo.full_name} 进入 GitHub Trending",
        summary=excerpt(summary_zh, 500) if summary_zh else None,
        category="trending",
        event_type="community_activity",
        entities=[repo.full_name, owner],
        tags=_build_tags(ai_type, repo.language),
        published_at=published_at,
        author=owner,
        language=repo.language,
        content_hash=content_hash,
        content_excerpt=excerpt(content_text, 1200) if content_text else None,
        raw_content={
            "repository": {
                "full_name": repo.full_name,
                "owner": owner,
                "repo": repo_name,
                "url": repo.url,
                "description": repo.description,
                "language": repo.language,
                "stars": repo.stars,
                "forks": repo.forks,
                "stars_today": repo.stars_today,
                "trending_rank": repo.rank,
                "trending_period": "daily",
                "crawl_date": crawl_date,
            },
            "ai_filter_result": {
                "ai_relevance_type": ai_type,
                "ai_relevance_reason": ai_reason,
                "summary_zh_from_filter": ai_info.get("summary_zh"),
            },
            "readme_text": readme_excerpt or "",
            "summary_source_text": content_text,
        },
        metadata={
            "platform": "GitHub",
            **build_aggregation_metadata(
                source_origin="community",
                aggregation_role="community_signal",
                product_key=repo_key,
                model_key=repo_key,
                version_key=None,
                canonical_key=repo_key,
                relation_type="community_activity",
                relation_confidence="medium",
                relation_reason="GitHub Trending 社区热度信号，可辅助系统端识别项目热度，但默认不作为官方源。",
            ),
            "trending_period": "daily",
            "trending_rank": repo.rank,
            "owner": owner,
            "repo": repo_name,
            "full_name": repo.full_name,
            "stars": repo.stars,
            "forks": repo.forks,
            "stars_today": repo.stars_today,
            "ai_relevance_type": ai_type,
            "ai_relevance_reason": ai_reason,
            "description_original": repo.description,
            "readme_excerpt_used": bool(readme_excerpt),
            "date_precision": "date",
            "parse_method": "drissionpage_css_browser",
        },
        llm_status="skipped",
        processing_status="normalized",
    )
    logger.info(
        "github_trending item 组装完成 request_id=%s repo=%s external_id=%s readme_used=%s summary_chars=%s",
        current_request_id(),
        repo.full_name,
        item.external_id,
        bool(readme_excerpt),
        len(item.summary or ""),
    )
    return item


def _fetch_readmes_parallel(repos: list[TrendingRepo], settings: Settings) -> dict[str, str | None]:
    if not repos:
        return {}

    max_workers = min(len(repos), max(1, settings.crawler_readme_concurrency))
    started_at = perf_counter()
    logger.info(
        "github_trending README 并发抓取开始 request_id=%s repo_count=%s concurrency=%s",
        current_request_id(),
        len(repos),
        max_workers,
    )

    readmes: dict[str, str | None] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {}
        for repo in repos:
            context = copy_context()
            future = executor.submit(context.run, _fetch_readme_excerpt, repo.full_name, settings)
            future_map[future] = repo.full_name
        for future in as_completed(future_map):
            full_name = future_map[future]
            try:
                readmes[full_name] = future.result()
            except Exception as exc:
                logger.warning(
                    "github_trending README 并发抓取单项失败 request_id=%s repo=%s error=%s",
                    current_request_id(),
                    full_name,
                    exc,
                    exc_info=True,
                )
                readmes[full_name] = None

    logger.info(
        "github_trending README 并发抓取完成 request_id=%s repo_count=%s readme_success_count=%s elapsed_ms=%s",
        current_request_id(),
        len(repos),
        sum(1 for value in readmes.values() if value),
        int((perf_counter() - started_at) * 1000),
    )
    return readmes


def crawl_latest(settings: Settings) -> list[CrawlItem]:
    started_at = perf_counter()
    logger.info("github_trending 信源抓取流程开始 request_id=%s", current_request_id())
    candidates = _crawl_page(settings)
    logger.info(
        "github_trending 候选仓库抓取完成 request_id=%s candidate_count=%s",
        current_request_id(),
        len(candidates),
    )
    now = _cn_tz_now()
    crawl_date = now.strftime("%Y-%m-%d")
    published_at = now.strftime("%Y-%m-%dT00:00:00+08:00")

    ai_results = _filter_ai_repos(candidates, settings)
    logger.info(
        "github_trending AI 候选仓库筛选完成 request_id=%s selected_count=%s",
        current_request_id(),
        len(ai_results),
    )

    repo_map = {r.full_name: r for r in candidates}
    selected_pairs: list[tuple[TrendingRepo, dict]] = []
    items: list[CrawlItem] = []
    for ai_info in ai_results:
        full_name = str(ai_info.get("full_name") or "").strip()
        repo = repo_map.get(full_name)
        if repo:
            selected_pairs.append((repo, ai_info))
        else:
            logger.warning(
                "github_trending 已筛选仓库不在候选列表中 request_id=%s repo=%s",
                current_request_id(),
                full_name,
            )

    readme_map = _fetch_readmes_parallel([repo for repo, _ in selected_pairs], settings)
    if selected_pairs:
        max_workers = min(len(selected_pairs), max(1, settings.crawler_trending_item_concurrency))
        logger.info(
            "github_trending item 并发组装开始 request_id=%s repo_count=%s concurrency=%s",
            current_request_id(),
            len(selected_pairs),
            max_workers,
        )
        item_map: dict[str, CrawlItem] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {}
            for repo, ai_info in selected_pairs:
                readme_excerpt = readme_map.get(repo.full_name)
                context = copy_context()
                future = executor.submit(
                    context.run,
                    _build_item,
                    repo,
                    ai_info,
                    crawl_date,
                    published_at,
                    settings,
                    readme_excerpt,
                )
                future_map[future] = repo.full_name
            for future in as_completed(future_map):
                full_name = future_map[future]
                try:
                    item_map[full_name] = future.result()
                except Exception as exc:
                    logger.exception(
                        "github_trending item 并发组装失败 request_id=%s repo=%s error=%s",
                        current_request_id(),
                        full_name,
                        exc,
                    )
        for repo, _ in selected_pairs:
            item = item_map.get(repo.full_name)
            if item:
                items.append(item)
        logger.info(
            "github_trending item 并发组装完成 request_id=%s item_count=%s",
            current_request_id(),
            len(items),
        )
    logger.info(
        "github_trending 信源抓取流程完成 request_id=%s item_count=%s elapsed_ms=%s",
        current_request_id(),
        len(items),
        int((perf_counter() - started_at) * 1000),
    )
    return items
