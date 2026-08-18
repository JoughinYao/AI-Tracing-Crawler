import asyncio
import logging
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .config import get_settings
from .log_context import crawl_options_var, request_id_var
from .schemas import (
    CrawlBatchRequest,
    CrawlBatchResponse,
    CrawlRequest,
    CrawlResponse,
    CrawlStats,
    ErrorInfo,
    GitHubRepositorySourceUpsertRequest,
    SourceConfigResponse,
    SourceListResponse,
    ThirdPartySourceUpsertRequest,
)
from .services.llm import LLMError, enrich_item, mark_llm_failed
from .services.relation import resolve_relations
from .services.github import GitHubAPIError, GitHubRateLimitError
from .sources.exceptions import CrawlError, ParseError
from .sources.github_repository import (
    delete_dynamic_github_source,
    is_dynamic_github_source,
    test_github_source_config,
    upsert_dynamic_github_source,
)
from .sources.registry import get_source_handler, list_source_configs, list_source_names, source_url_for
from .sources.third_party_articles import (
    delete_dynamic_third_party_source,
    get_third_party_sources,
    is_dynamic_third_party_source,
    test_third_party_source_config,
    upsert_dynamic_third_party_source,
)
from .utils.aggregation import infer_company, infer_domain, strip_legacy_aggregation_metadata



class UTF8JSONResponse(JSONResponse):
    media_type = "application/json; charset=utf-8"


app = FastAPI(
    title="AI Tracing Crawler Backend",
    default_response_class=UTF8JSONResponse,
)
logger = logging.getLogger("crawler")
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    )
    logger.addHandler(handler)
logger.propagate = False


def _normalize_output_item(item):
    metadata = strip_legacy_aggregation_metadata(item.metadata)
    raw_text = ""
    if isinstance(item.raw_content, dict):
        raw_text = str(
            item.raw_content.get("full_text")
            or item.raw_content.get("body_text")
            or item.raw_content.get("snapshot_text")
            or ""
        )
    company = item.company or infer_company(
        source_name=item.source_name,
        title=item.title,
        content=raw_text or item.content_excerpt,
        metadata=metadata,
    )
    domain = infer_domain(
        source_name=item.source_name,
        category=item.domain if item.domain != "other" else item.category,
        title=item.title,
        content=raw_text or item.content_excerpt,
    )
    relation = item.relation if item.source_type == "third_party_article" else None
    return item.model_copy(
        update={
            "metadata": metadata,
            "company": company,
            "domain": domain,
            "relation": relation,
        }
    )


def _log_response_returning(
    request_id: str,
    response: CrawlResponse,
    started_at: float,
) -> CrawlResponse:
    elapsed_ms = int((perf_counter() - started_at) * 1000)
    error_code = response.error.code if response.error else None
    error_message = response.error.message if response.error else None
    logger.info(
        "准备返回爬虫响应 request_id=%s source_name=%s status=%s raw_count=%s returned_count=%s "
        "llm_success_count=%s llm_failed_count=%s elapsed_ms=%s error_code=%s",
        request_id,
        response.source_name,
        response.status,
        response.stats.raw_count,
        response.stats.returned_count,
        response.stats.llm_success_count,
        response.stats.llm_failed_count,
        elapsed_ms,
        error_code,
    )
    if response.status in {"success", "partial_success"} and response.items:
        logger.info(
            "已返回信源 %s 的数据 request_id=%s returned_count=%s status=%s",
            response.source_name,
            request_id,
            len(response.items),
            response.status,
        )
    elif response.status == "success" and response.stats.returned_count == 0:
        logger.info(
            "信源 %s 本次无新增数据 request_id=%s status=%s returned_count=0",
            response.source_name,
            request_id,
            response.status,
        )
    else:
        logger.warning(
            "未返回信源 %s 的数据 request_id=%s status=%s returned_count=%s error_code=%s error_message=%s",
            response.source_name,
            request_id,
            response.status,
            response.stats.returned_count,
            error_code,
            error_message,
        )
    return response


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/internal/crawl", response_model=CrawlResponse)
async def crawl(request: CrawlRequest) -> CrawlResponse:
    request_id = uuid4().hex[:12]
    request_token = request_id_var.set(request_id)
    options_token = crawl_options_var.set(
        {
            "since": request.since,
            "max_pages": request.max_pages,
            "max_items": request.max_items,
        }
    )
    started_at = perf_counter()
    settings = get_settings()
    source_url = source_url_for(request.source_name, settings)
    handler = get_source_handler(request.source_name)

    logger.info(
        "收到爬虫请求 request_id=%s source_name=%s source_url=%s",
        request_id,
        request.source_name,
        source_url,
    )

    try:
        if handler is None:
            logger.warning("不支持的信源 request_id=%s source_name=%s", request_id, request.source_name)
            return _log_response_returning(
                request_id,
                CrawlResponse(
                    status="unsupported_source",
                    source_name=request.source_name,
                    source_url=None,
                    items=[],
                    stats=CrawlStats(),
                    error=ErrorInfo(
                        code="UNSUPPORTED_SOURCE",
                        message="当前爬虫后端不支持该信源",
                    ),
                ),
                started_at,
            )

        logger.info(
            "开始抓取信源数据 request_id=%s source_name=%s source_url=%s",
            request_id,
            request.source_name,
            source_url,
        )
        fetch_started_at = perf_counter()
        try:
            raw_items = await asyncio.to_thread(handler, settings)
            fetch_elapsed_ms = int((perf_counter() - fetch_started_at) * 1000)
            logger.info(
                "信源数据抓取完成 request_id=%s source_name=%s raw_count=%s elapsed_ms=%s",
                request_id,
                request.source_name,
                len(raw_items),
                fetch_elapsed_ms,
            )
            if raw_items:
                logger.info(
                    "已拿到信源原始数据 request_id=%s source_name=%s external_ids=%s",
                    request_id,
                    request.source_name,
                    [item.external_id for item in raw_items],
                )
            else:
                logger.info(
                    "信源原始数据为空 request_id=%s source_name=%s elapsed_ms=%s",
                    request_id,
                    request.source_name,
                    fetch_elapsed_ms,
                )
        except CrawlError:
            logger.exception("信源数据抓取失败 request_id=%s source_name=%s", request_id, request.source_name)
            return _log_response_returning(
                request_id,
                CrawlResponse(
                    status="crawl_failed",
                    source_name=request.source_name,
                    source_url=source_url,
                    items=[],
                    stats=CrawlStats(),
                    error=ErrorInfo(code="FETCH_ERROR", message="无法访问信源页面"),
                ),
                started_at,
            )
        except ParseError:
            logger.exception("信源页面解析失败 request_id=%s source_name=%s", request_id, request.source_name)
            return _log_response_returning(
                request_id,
                CrawlResponse(
                    status="crawl_failed",
                    source_name=request.source_name,
                    source_url=source_url,
                    items=[],
                    stats=CrawlStats(),
                    error=ErrorInfo(code="PARSE_ERROR", message="无法解析信源页面内容"),
                ),
                started_at,
            )
        except LLMError as exc:
            logger.exception("信源内部 LLM 处理失败 request_id=%s source_name=%s error=%s", request_id, request.source_name, exc)
            return _log_response_returning(
                request_id,
                CrawlResponse(
                    status="llm_failed",
                    source_name=request.source_name,
                    source_url=source_url,
                    items=[],
                    stats=CrawlStats(raw_count=exc.raw_count, llm_failed_count=1),
                    error=ErrorInfo(code="LLM_ERROR", message=str(exc) or "LLM 未能完成 AI 相关项目筛选"),
                ),
                started_at,
            )
        except GitHubRateLimitError:
            logger.exception("GitHub API 达到限流 request_id=%s source_name=%s", request_id, request.source_name)
            return _log_response_returning(
                request_id,
                CrawlResponse(
                    status="crawl_failed",
                    source_name=request.source_name,
                    source_url=source_url,
                    items=[],
                    stats=CrawlStats(),
                    error=ErrorInfo(code="GITHUB_RATE_LIMIT", message="GitHub API 调用达到限流"),
                ),
                started_at,
            )
        except GitHubAPIError:
            logger.exception("GitHub API 调用失败 request_id=%s source_name=%s", request_id, request.source_name)
            return _log_response_returning(
                request_id,
                CrawlResponse(
                    status="crawl_failed",
                    source_name=request.source_name,
                    source_url=source_url,
                    items=[],
                    stats=CrawlStats(),
                    error=ErrorInfo(code="GITHUB_API_ERROR", message="GitHub API 调用失败"),
                ),
                started_at,
            )
        except Exception:
            logger.exception("爬虫处理发生未知异常 request_id=%s source_name=%s", request_id, request.source_name)
            return _log_response_returning(
                request_id,
                CrawlResponse(
                    status="crawl_failed",
                    source_name=request.source_name,
                    source_url=source_url,
                    items=[],
                    stats=CrawlStats(),
                    error=ErrorInfo(code="UNKNOWN_ERROR", message="爬取过程发生未知错误"),
                ),
                started_at,
            )

        items = []
        llm_success_count = 0
        llm_failed_count = 0
        llm_error = None

        pre_enriched = [item for item in raw_items if item.processing_status == "enriched"]
        to_enrich = [item for item in raw_items if item.processing_status != "enriched"]
        items.extend(pre_enriched)
        llm_success_count += sum(1 for item in pre_enriched if item.llm_status == "completed")
        logger.info(
            "开始准备 LLM 增强队列 request_id=%s source_name=%s pre_enriched_count=%s to_enrich_count=%s",
            request_id,
            request.source_name,
            len(pre_enriched),
            len(to_enrich),
        )

        llm_concurrency = max(1, settings.crawler_llm_concurrency)
        llm_semaphore = asyncio.Semaphore(llm_concurrency)
        logger.info(
            "LLM 增强并发执行开始 request_id=%s source_name=%s item_count=%s concurrency=%s",
            request_id,
            request.source_name,
            len(to_enrich),
            llm_concurrency,
        )

        async def enrich_one(index: int, item):
            async with llm_semaphore:
                try:
                    logger.info(
                        "开始 LLM 增强 item request_id=%s source_name=%s external_id=%s model=%s",
                        request_id,
                        request.source_name,
                        item.external_id,
                        settings.openai_model,
                    )
                    item_started_at = perf_counter()
                    enriched = await asyncio.to_thread(enrich_item, item, settings)
                    logger.info(
                        "LLM 增强 item 完成 request_id=%s source_name=%s external_id=%s elapsed_ms=%s",
                        request_id,
                        request.source_name,
                        item.external_id,
                        int((perf_counter() - item_started_at) * 1000),
                    )
                    return index, enriched, True, None
                except LLMError as exc:
                    logger.exception(
                        "LLM 增强 item 失败 request_id=%s source_name=%s external_id=%s model=%s error=%s",
                        request_id,
                        request.source_name,
                        item.external_id,
                        settings.openai_model,
                        exc,
                    )
                    return index, mark_llm_failed(item), False, str(exc)
                except Exception as exc:
                    logger.exception(
                        "LLM 增强 item 发生未知异常 request_id=%s source_name=%s external_id=%s model=%s error=%s",
                        request_id,
                        request.source_name,
                        item.external_id,
                        settings.openai_model,
                        exc,
                    )
                    return index, mark_llm_failed(item), False, "LLM 摘要生成失败，但基础内容已返回"

        enrich_results = await asyncio.gather(
            *(enrich_one(index, item) for index, item in enumerate(to_enrich))
        )
        for _, enriched_item, success, item_error in sorted(enrich_results, key=lambda result: result[0]):
            items.append(enriched_item)
            if success:
                llm_success_count += 1
            else:
                llm_failed_count += 1
                llm_error = item_error or llm_error

        items = [_normalize_output_item(item) for item in items]
        if any(item.source_type == "third_party_article" for item in items):
            relation_started_at = perf_counter()
            items = await asyncio.to_thread(resolve_relations, items, settings)
            items = [_normalize_output_item(item) for item in items]
            logger.info(
                "三方源 relation 聚合判断完成 request_id=%s source_name=%s elapsed_ms=%s related_count=%s",
                request_id,
                request.source_name,
                int((perf_counter() - relation_started_at) * 1000),
                sum(1 for item in items if item.relation),
            )

        logger.info(
            "LLM 增强并发执行完成 request_id=%s source_name=%s success_count=%s failed_count=%s",
            request_id,
            request.source_name,
            llm_success_count,
            llm_failed_count,
        )

        status = "success"
        error = None
        if llm_failed_count and llm_success_count:
            status = "partial_success"
            error = ErrorInfo(code="LLM_ERROR", message=llm_error or "部分内容 LLM 处理失败")
        elif llm_failed_count:
            status = "llm_failed"
            error = ErrorInfo(code="LLM_ERROR", message=llm_error or "LLM 摘要生成失败，但基础内容已返回")

        logger.info(
            "爬虫响应已生成 request_id=%s source_name=%s status=%s raw_count=%s returned_count=%s llm_success_count=%s llm_failed_count=%s",
            request_id,
            request.source_name,
            status,
            len(raw_items),
            len(items),
            llm_success_count,
            llm_failed_count,
        )

        return _log_response_returning(
            request_id,
            CrawlResponse(
                status=status,
                source_name=request.source_name,
                source_url=source_url,
                items=items,
                stats=CrawlStats(
                    raw_count=len(raw_items),
                    returned_count=len(items),
                    duplicate_count=0,
                    llm_success_count=llm_success_count,
                    llm_failed_count=llm_failed_count,
                ),
                error=error,
            ),
            started_at,
        )
    finally:
        crawl_options_var.reset(options_token)
        request_id_var.reset(request_token)


@app.post("/internal/crawl/batch", response_model=CrawlBatchResponse)
async def crawl_batch(request: CrawlBatchRequest) -> CrawlBatchResponse:
    batch_id = uuid4().hex[:12]
    started_at = perf_counter()
    settings = get_settings()
    source_names = request.source_names or list_source_names()
    source_names = list(dict.fromkeys(source_names))
    concurrency = max(1, settings.crawler_source_concurrency)
    semaphore = asyncio.Semaphore(concurrency)

    logger.info(
        "收到批量爬虫请求 batch_id=%s source_names=%s concurrency=%s",
        batch_id,
        source_names,
        concurrency,
    )

    async def run_source(source_name: str) -> CrawlResponse:
        async with semaphore:
            logger.info("批量爬取信源开始 batch_id=%s source_name=%s", batch_id, source_name)
            response = await crawl(
                CrawlRequest(
                    source_name=source_name,
                    since=request.since,
                    max_pages=request.max_pages,
                    max_items=request.max_items,
                )
            )
            logger.info(
                "批量爬取信源结束 batch_id=%s source_name=%s status=%s returned_count=%s",
                batch_id,
                source_name,
                response.status,
                response.stats.returned_count,
            )
            return response

    responses = await asyncio.gather(*(run_source(source_name) for source_name in source_names))

    stats = CrawlStats(
        raw_count=sum(response.stats.raw_count for response in responses),
        returned_count=sum(response.stats.returned_count for response in responses),
        duplicate_count=sum(response.stats.duplicate_count for response in responses),
        llm_success_count=sum(response.stats.llm_success_count for response in responses),
        llm_failed_count=sum(response.stats.llm_failed_count for response in responses),
    )

    if all(response.status == "success" for response in responses):
        status = "success"
        error = None
    elif any(response.items or response.status in {"success", "partial_success"} for response in responses):
        status = "partial_success"
        failed_sources = [response.source_name for response in responses if response.status not in {"success", "partial_success"}]
        error = ErrorInfo(
            code="BATCH_PARTIAL_FAILED",
            message=f"部分信源爬取失败或未返回数据：{', '.join(failed_sources)}",
        )
    else:
        status = "failed"
        error = ErrorInfo(code="BATCH_FAILED", message="所有信源均未成功返回数据")

    logger.info(
        "批量爬虫响应已生成 batch_id=%s status=%s source_count=%s raw_count=%s returned_count=%s elapsed_ms=%s",
        batch_id,
        status,
        len(source_names),
        stats.raw_count,
        stats.returned_count,
        int((perf_counter() - started_at) * 1000),
    )

    return CrawlBatchResponse(
        status=status,
        source_names=source_names,
        responses=responses,
        stats=stats,
        error=error,
    )


@app.get("/internal/sources", response_model=SourceListResponse)
def list_sources() -> SourceListResponse:
    settings = get_settings()
    sources = list_source_configs(settings)
    logger.info("已返回信源配置列表 source_count=%s", len(sources))
    return SourceListResponse(status="success", sources=sources)


@app.post("/internal/sources/third-party", response_model=SourceConfigResponse)
def upsert_third_party_source(request: ThirdPartySourceUpsertRequest) -> SourceConfigResponse:
    logger.info(
        "收到三方信源配置同步请求 source_name=%s source_url=%s platform=%s",
        request.source_name,
        request.source_url,
        request.platform,
    )
    if get_source_handler(request.source_name) and (
        request.source_name not in get_third_party_sources()
        or not is_dynamic_third_party_source(request.source_name)
    ):
        logger.warning("三方信源配置使用了内置保留名 source_name=%s", request.source_name)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test={"status": "failed", "reason": "该 source_name 已被内置信源占用"},
            error=ErrorInfo(code="SOURCE_NAME_RESERVED", message="该 source_name 已被内置信源占用"),
        )
    request_data = request.model_dump()
    try:
        self_test = test_third_party_source_config(request_data, get_settings())
        logger.info(
            "三方信源配置自测已完成 source_name=%s article_count=%s",
            request.source_name,
            self_test.get("article_count"),
        )
    except ValueError as exc:
        logger.warning("三方信源配置校验失败 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test={"status": "failed", "reason": str(exc)},
            error=ErrorInfo(code="SOURCE_CONFIG_INVALID", message=str(exc)),
        )
    except Exception as exc:
        logger.exception("三方信源配置自测失败 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test={"status": "failed", "reason": str(exc) or "三方信源配置自测失败"},
            error=ErrorInfo(code="SOURCE_SELF_TEST_FAILED", message=str(exc) or "三方信源配置自测失败"),
        )
    try:
        config = upsert_dynamic_third_party_source(request_data)
    except ValueError as exc:
        logger.warning("三方信源配置校验失败 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            error=ErrorInfo(code="SOURCE_CONFIG_INVALID", message=str(exc)),
        )
    except Exception as exc:
        logger.exception("三方信源配置保存失败 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            error=ErrorInfo(code="SOURCE_CONFIG_SAVE_FAILED", message="三方信源配置保存失败"),
        )

    payload = {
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
        "config_origin": "dynamic",
    }
    logger.info(
        "三方信源配置已同步并可立即抓取 source_name=%s source_url=%s",
        config.source_name,
        config.source_url,
    )
    return SourceConfigResponse(
        status="success",
        source_name=config.source_name,
        source_type="third_party_article",
        source_url=config.source_url,
        config=payload,
        self_test=self_test,
    )


@app.post("/internal/sources/github-repository", response_model=SourceConfigResponse)
def upsert_github_repository_source(request: GitHubRepositorySourceUpsertRequest) -> SourceConfigResponse:
    logger.info(
        "收到 GitHub 仓库信源配置同步请求 source_name=%s repo_url=%s",
        request.source_name,
        request.repo_url,
    )
    if get_source_handler(request.source_name) and not is_dynamic_github_source(request.source_name):
        logger.warning("GitHub 仓库信源配置使用了内置或其他类型保留名 source_name=%s", request.source_name)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test={"status": "failed", "reason": "该 source_name 已被其他信源占用"},
            error=ErrorInfo(code="SOURCE_NAME_RESERVED", message="该 source_name 已被其他信源占用"),
        )
    request_data = request.model_dump()
    try:
        self_test = test_github_source_config(request_data, get_settings())
        logger.info(
            "GitHub 仓库信源配置自测已完成 source_name=%s repo=%s stars=%s",
            request.source_name,
            self_test.get("repo_full_name"),
            self_test.get("stars"),
        )
    except ValueError as exc:
        logger.warning("GitHub 仓库信源配置校验失败 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test={"status": "failed", "reason": str(exc)},
            error=ErrorInfo(code="SOURCE_CONFIG_INVALID", message=str(exc)),
        )
    except GitHubRateLimitError as exc:
        logger.exception("GitHub 仓库信源配置自测达到限流 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test={"status": "failed", "reason": str(exc) or "GitHub API 达到限流"},
            error=ErrorInfo(code="GITHUB_RATE_LIMIT", message=str(exc) or "GitHub API 达到限流"),
        )
    except GitHubAPIError as exc:
        logger.exception("GitHub 仓库信源配置自测失败 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test={"status": "failed", "reason": str(exc) or "GitHub API 调用失败"},
            error=ErrorInfo(code="GITHUB_API_ERROR", message=str(exc) or "GitHub API 调用失败"),
        )
    except Exception as exc:
        logger.exception("GitHub 仓库信源配置自测发生未知异常 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test={"status": "failed", "reason": str(exc) or "GitHub 仓库信源配置自测失败"},
            error=ErrorInfo(code="SOURCE_SELF_TEST_FAILED", message=str(exc) or "GitHub 仓库信源配置自测失败"),
        )

    try:
        config = upsert_dynamic_github_source(request_data)
    except ValueError as exc:
        logger.warning("GitHub 仓库信源配置保存前校验失败 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test=self_test,
            error=ErrorInfo(code="SOURCE_CONFIG_INVALID", message=str(exc)),
        )
    except Exception as exc:
        logger.exception("GitHub 仓库信源配置保存失败 source_name=%s error=%s", request.source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=request.source_name,
            self_test=self_test,
            error=ErrorInfo(code="SOURCE_CONFIG_SAVE_FAILED", message="GitHub 仓库信源配置保存失败"),
        )

    payload = {
        "source_name": config.source_name,
        "repo_url": config.source_url,
        "full_name": config.full_name,
        "is_official": config.is_official,
        "config_origin": "dynamic",
    }
    logger.info(
        "GitHub 仓库信源配置已同步并可立即抓取 source_name=%s repo=%s",
        config.source_name,
        config.full_name,
    )
    return SourceConfigResponse(
        status="success",
        source_name=config.source_name,
        source_type="github_repository",
        source_url=config.source_url,
        config=payload,
        self_test=self_test,
    )


@app.delete("/internal/sources/third-party/{source_name}", response_model=SourceConfigResponse)
def delete_third_party_source(source_name: str) -> SourceConfigResponse:
    logger.info("收到三方信源删除请求 source_name=%s", source_name)
    try:
        deleted = delete_dynamic_third_party_source(source_name)
    except Exception as exc:
        logger.exception("三方信源配置删除失败 source_name=%s error=%s", source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=source_name,
            error=ErrorInfo(code="SOURCE_CONFIG_DELETE_FAILED", message="三方信源配置删除失败"),
        )
    if not deleted:
        logger.warning("三方信源配置不存在或属于内置信源，未删除 source_name=%s", source_name)
        return SourceConfigResponse(
            status="failed",
            source_name=source_name,
            error=ErrorInfo(code="SOURCE_CONFIG_NOT_FOUND", message="动态三方信源配置不存在"),
        )
    logger.info("三方信源配置已删除 source_name=%s", source_name)
    return SourceConfigResponse(status="success", source_name=source_name, source_type="third_party_article")


@app.delete("/internal/sources/github-repository/{source_name}", response_model=SourceConfigResponse)
def delete_github_repository_source(source_name: str) -> SourceConfigResponse:
    logger.info("收到 GitHub 仓库信源删除请求 source_name=%s", source_name)
    try:
        deleted = delete_dynamic_github_source(source_name)
    except Exception as exc:
        logger.exception("GitHub 仓库信源配置删除失败 source_name=%s error=%s", source_name, exc)
        return SourceConfigResponse(
            status="failed",
            source_name=source_name,
            error=ErrorInfo(code="SOURCE_CONFIG_DELETE_FAILED", message="GitHub 仓库信源配置删除失败"),
        )
    if not deleted:
        logger.warning("GitHub 仓库信源配置不存在或属于内置信源，未删除 source_name=%s", source_name)
        return SourceConfigResponse(
            status="failed",
            source_name=source_name,
            error=ErrorInfo(code="SOURCE_CONFIG_NOT_FOUND", message="动态 GitHub 仓库信源配置不存在"),
        )
    logger.info("GitHub 仓库信源配置已删除 source_name=%s", source_name)
    return SourceConfigResponse(status="success", source_name=source_name, source_type="github_repository")
