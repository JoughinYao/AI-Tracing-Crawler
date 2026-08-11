import asyncio

from fastapi import FastAPI

from .config import get_settings
from .schemas import CrawlRequest, CrawlResponse, CrawlStats, ErrorInfo
from .services.llm import LLMError, enrich_item, mark_llm_failed
from .sources.openai_codex_changelog import CrawlError, ParseError
from .sources.registry import SOURCE_REGISTRY, SOURCE_URLS


app = FastAPI(title="AI Tracing Crawler Backend")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/internal/crawl", response_model=CrawlResponse)
async def crawl(request: CrawlRequest) -> CrawlResponse:
    settings = get_settings()
    source_url = SOURCE_URLS.get(request.source_name)
    handler = SOURCE_REGISTRY.get(request.source_name)

    if handler is None:
        return CrawlResponse(
            status="unsupported_source",
            source_name=request.source_name,
            source_url=None,
            items=[],
            stats=CrawlStats(),
            error=ErrorInfo(
                code="UNSUPPORTED_SOURCE",
                message="当前爬虫后端不支持该信源",
            ),
        )

    try:
        raw_items = await asyncio.to_thread(handler, settings)
    except CrawlError:
        return CrawlResponse(
            status="crawl_failed",
            source_name=request.source_name,
            source_url=source_url,
            items=[],
            stats=CrawlStats(),
            error=ErrorInfo(code="FETCH_ERROR", message="无法访问信源页面"),
        )
    except ParseError:
        return CrawlResponse(
            status="crawl_failed",
            source_name=request.source_name,
            source_url=source_url,
            items=[],
            stats=CrawlStats(),
            error=ErrorInfo(code="PARSE_ERROR", message="无法解析信源页面内容"),
        )
    except Exception:
        return CrawlResponse(
            status="crawl_failed",
            source_name=request.source_name,
            source_url=source_url,
            items=[],
            stats=CrawlStats(),
            error=ErrorInfo(code="UNKNOWN_ERROR", message="爬取过程发生未知错误"),
        )

    items = []
    llm_success_count = 0
    llm_failed_count = 0
    llm_error = None

    for item in raw_items:
        try:
            enriched = await asyncio.to_thread(enrich_item, item, settings)
            items.append(enriched)
            llm_success_count += 1
        except LLMError as exc:
            items.append(mark_llm_failed(item))
            llm_failed_count += 1
            llm_error = str(exc)
        except Exception:
            items.append(mark_llm_failed(item))
            llm_failed_count += 1
            llm_error = "LLM 摘要生成失败，但基础内容已返回"

    status = "success"
    error = None
    if llm_failed_count and llm_success_count:
        status = "partial_success"
        error = ErrorInfo(code="LLM_ERROR", message=llm_error or "部分内容 LLM 处理失败")
    elif llm_failed_count:
        status = "llm_failed"
        error = ErrorInfo(code="LLM_ERROR", message=llm_error or "LLM 摘要生成失败，但基础内容已返回")

    return CrawlResponse(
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
    )
