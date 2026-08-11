from typing import Any, Literal

from pydantic import BaseModel, Field


Status = Literal[
    "success",
    "partial_success",
    "crawl_failed",
    "llm_failed",
    "unsupported_source",
]

Category = Literal[
    "核心 Agent runtime 更新",
    "GitHub 上升项目",
    "大模型产品与平台",
    "Agent 产品与应用",
    "金融 AI 产品与技术",
    "其他",
]

EventType = Literal[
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
]


class CrawlRequest(BaseModel):
    source_name: str


class ErrorInfo(BaseModel):
    code: str
    message: str


class CrawlStats(BaseModel):
    raw_count: int = 0
    returned_count: int = 0
    duplicate_count: int = 0
    llm_success_count: int = 0
    llm_failed_count: int = 0


class CrawlItem(BaseModel):
    external_id: str
    source_name: str
    source_url: str
    original_url: str
    title: str
    summary: str | None = None
    category: Category | None = None
    event_type: EventType = "product_update"
    entities: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    published_at: str | None = None
    author: str = "OpenAI"
    language: str = "en"
    content_hash: str
    content_excerpt: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    llm_status: Literal["completed", "failed", "skipped"] = "skipped"
    processing_status: Literal["raw_only", "normalized", "enriched", "failed"] = "normalized"


class CrawlResponse(BaseModel):
    status: Status
    source_name: str
    source_url: str | None
    items: list[CrawlItem] = Field(default_factory=list)
    stats: CrawlStats = Field(default_factory=CrawlStats)
    error: ErrorInfo | None = None
