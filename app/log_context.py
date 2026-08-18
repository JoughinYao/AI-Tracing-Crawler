from contextvars import ContextVar
from typing import Any


request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
crawl_options_var: ContextVar[dict[str, Any]] = ContextVar("crawl_options", default={})


def current_request_id() -> str:
    return request_id_var.get() or "-"


def current_crawl_options() -> dict[str, Any]:
    return crawl_options_var.get() or {}
