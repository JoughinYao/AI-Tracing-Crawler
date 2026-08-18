from typing import Any, Literal

from pydantic import BaseModel, Field


Status = Literal[
    "success",
    "partial_success",
    "crawl_failed",
    "llm_failed",
    "unsupported_source",
]

BatchStatus = Literal["success", "partial_success", "failed"]

SourceType = Literal["official_changelog", "github_repository", "github_trending", "third_party_article"]

Category = Literal[
    "runtime",
    "trending",
    "llm",
    "agent",
    "finance",
    "other",
]

Domain = Literal["agent", "llm", "other"]

EventType = Literal[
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
]


class CrawlRequest(BaseModel):
    source_name: str
    since: str | None = None
    max_pages: int | None = None
    max_items: int | None = None


class CrawlBatchRequest(BaseModel):
    source_names: list[str] | None = None
    since: str | None = None
    max_pages: int | None = None
    max_items: int | None = None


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
    source_type: SourceType
    source_url: str | None
    original_url: str | None
    title: str
    summary: str | None = None
    category: Category | None = None
    event_type: EventType | None = "other"
    entities: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    published_at: str | None = None
    author: str | None = None
    language: str | None = "en"
    content_hash: str | None = None
    content_excerpt: str | None = None
    raw_content: dict[str, Any] = Field(default_factory=dict, exclude=True)
    key_points: list[str] = Field(default_factory=list)
    technical_details: list[dict[str, Any]] = Field(default_factory=list)
    value_interpretation: dict[str, Any] | None = None
    impact_scope: list[str] = Field(default_factory=list)
    risk_or_limitations: list[str] = Field(default_factory=list)
    recommended_action: str | None = None
    evidence_excerpts: list[dict[str, Any]] = Field(default_factory=list)
    information_gaps: list[str] = Field(default_factory=list)
    content_depth: Literal["thin", "normal", "rich"] = "thin"
    primary_image: dict[str, Any] | None = None
    image_candidates: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    company: str | None = None
    domain: Domain = "other"
    relation: dict[str, Any] | None = None
    llm_status: Literal["completed", "failed", "skipped"] = "skipped"
    processing_status: Literal["normalized", "enriched", "failed"] = "normalized"


class CrawlResponse(BaseModel):
    status: Status
    source_name: str
    source_url: str | None
    items: list[CrawlItem] = Field(default_factory=list)
    stats: CrawlStats = Field(default_factory=CrawlStats)
    error: ErrorInfo | None = None


class CrawlBatchResponse(BaseModel):
    status: BatchStatus
    source_names: list[str]
    responses: list[CrawlResponse] = Field(default_factory=list)
    stats: CrawlStats = Field(default_factory=CrawlStats)
    error: ErrorInfo | None = None


class ThirdPartySourceUpsertRequest(BaseModel):
    source_name: str = Field(pattern=r"^[a-z0-9_]{2,64}$")
    source_url: str
    platform: str
    list_container_xpath: str
    article_url_regex: str
    default_max_candidates: int = Field(default=20, ge=1, le=100)
    default_max_items: int = Field(default=10, ge=1, le=50)
    default_max_pages: int = Field(default=1, ge=1, le=10)
    render_list_page: bool = False
    render_article_page: bool = False
    source_tags: list[str] = Field(default_factory=list)
    blocked_url_keywords: list[str] | None = None


class GitHubRepositorySourceUpsertRequest(BaseModel):
    source_name: str = Field(pattern=r"^[a-z0-9_]{2,64}$")
    repo_url: str
    is_official: bool = False


class SourceConfigResponse(BaseModel):
    status: Literal["success", "failed"]
    source_name: str
    source_type: SourceType | None = None
    source_url: str | None = None
    config: dict[str, Any] | None = None
    self_test: dict[str, Any] | None = None
    error: ErrorInfo | None = None


class SourceListResponse(BaseModel):
    status: Literal["success"]
    sources: list[dict[str, Any]] = Field(default_factory=list)
