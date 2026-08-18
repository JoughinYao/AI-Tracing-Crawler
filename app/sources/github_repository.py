from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from ..config import ROOT_DIR
from ..config import Settings
from ..schemas import CrawlItem
from ..services.github import GitHubAPIError, GitHubRepoConfig, github_get, utc_now_iso
from ..utils.aggregation import build_aggregation_metadata, extract_version_key, normalize_match_key
from ..utils.hashing import sha256_text
from ..utils.text import compact_text, excerpt
from ..utils.time_window import is_recent_datetime


GITHUB_SOURCES = {
    "github_codex": ("github_codex_repo", True),
    "github_pi_agent": ("github_pi_agent_repo", False),
    "github_hermes": ("github_hermes_repo", False),
    "github_opencode": ("github_opencode_repo", False),
}

DYNAMIC_GITHUB_SOURCE_CONFIG_PATH = ROOT_DIR / "data" / "github_repository_sources.json"


def _normalize_full_name(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("GitHub 仓库地址不能为空")
    if text.startswith(("http://", "https://")):
        parsed = urlparse(text)
        if parsed.netloc.lower() != "github.com":
            raise ValueError("repo_url 必须是 github.com 仓库地址")
        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) < 2:
            raise ValueError("repo_url 必须包含 owner/repo")
        text = "/".join(parts[:2])
    text = text.removesuffix(".git").strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text):
        raise ValueError("GitHub 仓库必须是 owner/repo 或 https://github.com/owner/repo")
    owner, repo = text.split("/", 1)
    return f"{owner}/{repo}"


def _config_to_dict(config: GitHubRepoConfig) -> dict[str, Any]:
    return {
        "source_name": config.source_name,
        "repo_url": config.source_url,
        "full_name": config.full_name,
        "is_official": config.is_official,
    }


def _config_from_dict(data: dict[str, Any]) -> GitHubRepoConfig:
    source_name = str(data.get("source_name") or "").strip()
    if not re.fullmatch(r"[a-z0-9_]{2,64}", source_name):
        raise ValueError("source_name 只能包含小写字母、数字、下划线，长度 2-64")
    repo_value = str(data.get("full_name") or data.get("repo_url") or "").strip()
    full_name = _normalize_full_name(repo_value)
    return GitHubRepoConfig(
        source_name=source_name,
        full_name=full_name,
        is_official=bool(data.get("is_official")),
    )


def _read_dynamic_source_file() -> dict[str, dict[str, Any]]:
    if not DYNAMIC_GITHUB_SOURCE_CONFIG_PATH.exists():
        return {}
    try:
        payload = json.loads(DYNAMIC_GITHUB_SOURCE_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    sources = payload.get("sources") if isinstance(payload, dict) else None
    return sources if isinstance(sources, dict) else {}


def _write_dynamic_source_file(sources: dict[str, dict[str, Any]]) -> None:
    DYNAMIC_GITHUB_SOURCE_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"sources": dict(sorted(sources.items()))}
    DYNAMIC_GITHUB_SOURCE_CONFIG_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_dynamic_github_sources() -> dict[str, GitHubRepoConfig]:
    configs: dict[str, GitHubRepoConfig] = {}
    for source_name, data in _read_dynamic_source_file().items():
        if not isinstance(data, dict):
            continue
        try:
            config = _config_from_dict({**data, "source_name": data.get("source_name") or source_name})
        except ValueError:
            continue
        configs[config.source_name] = config
    return configs


def get_github_sources() -> dict[str, GitHubRepoConfig | tuple[str, bool]]:
    return {**GITHUB_SOURCES, **load_dynamic_github_sources()}


def is_builtin_github_source(source_name: str) -> bool:
    return source_name in GITHUB_SOURCES


def is_dynamic_github_source(source_name: str) -> bool:
    return source_name in load_dynamic_github_sources()


def upsert_dynamic_github_source(data: dict[str, Any]) -> GitHubRepoConfig:
    config = _config_from_dict(data)
    if is_builtin_github_source(config.source_name):
        raise ValueError("不能覆盖内置 GitHub 仓库信源")
    sources = _read_dynamic_source_file()
    sources[config.source_name] = _config_to_dict(config)
    _write_dynamic_source_file(sources)
    return config


def delete_dynamic_github_source(source_name: str) -> bool:
    sources = _read_dynamic_source_file()
    existed = source_name in sources
    if existed:
        del sources[source_name]
        _write_dynamic_source_file(sources)
    return existed


def list_github_source_configs(settings: Settings) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for source_name in GITHUB_SOURCES:
        config = get_repo_config(source_name, settings)
        rows.append(
            {
                **_config_to_dict(config),
                "source_type": "github_repository",
                "config_origin": "builtin",
            }
        )
    for source_name, config in load_dynamic_github_sources().items():
        rows.append(
            {
                **_config_to_dict(config),
                "source_type": "github_repository",
                "config_origin": "dynamic",
            }
        )
    return sorted(rows, key=lambda item: str(item["source_name"]))


def test_github_source_config(data: dict[str, Any], settings: Settings) -> dict[str, Any]:
    config = _config_from_dict(data)
    repo = github_get(f"/repos/{config.full_name}", settings)
    return {
        "status": "completed",
        "message": "GitHub 仓库自测通过",
        "repo_full_name": repo.get("full_name") or config.full_name,
        "source_url": config.source_url,
        "stars": repo.get("stargazers_count"),
        "default_branch": repo.get("default_branch"),
    }


def get_repo_config(source_name: str, settings: Settings) -> GitHubRepoConfig:
    dynamic_config = load_dynamic_github_sources().get(source_name)
    if dynamic_config:
        return dynamic_config
    repo_attr, is_official = GITHUB_SOURCES[source_name]
    return GitHubRepoConfig(
        source_name=source_name,
        full_name=getattr(settings, repo_attr),
        is_official=is_official,
    )


def _release_body_text(release: dict) -> str:
    name = release.get("name") or release.get("tag_name") or "Release"
    body = release.get("body") or ""
    return compact_text(f"{name}\n{body}")


def _repo_metrics(repo: dict) -> dict[str, Any]:
    return {
        "stars": repo.get("stargazers_count"),
        "forks": repo.get("forks_count"),
        "watchers": repo.get("watchers_count"),
        "open_issues": repo.get("open_issues_count"),
    }


def _repo_raw_content(config: GitHubRepoConfig, repo: dict) -> dict[str, Any]:
    return {
        "repository": {
            "full_name": config.full_name,
            "owner": config.owner,
            "repo": config.repo,
            "description": repo.get("description"),
            "homepage": repo.get("homepage"),
            "topics": repo.get("topics") or [],
            "language": repo.get("language"),
            **_repo_metrics(repo),
            "subscribers": repo.get("subscribers_count"),
            "pushed_at": repo.get("pushed_at"),
            "updated_at": repo.get("updated_at"),
            "default_branch": repo.get("default_branch"),
            "license": repo.get("license"),
        },
    }


def _repo_metadata_base(config: GitHubRepoConfig, repo: dict) -> dict[str, Any]:
    metrics_snapshot_at = utc_now_iso()
    return {
        "platform": "GitHub",
        "owner": config.owner,
        "repo": config.repo,
        "full_name": config.full_name,
        "is_official": config.is_official,
        **_repo_aggregation_metadata(config),
        **_repo_metrics(repo),
        "subscribers": repo.get("subscribers_count"),
        "pushed_at": repo.get("pushed_at"),
        "updated_at": repo.get("updated_at"),
        "metrics_snapshot_at": metrics_snapshot_at,
        "metrics": {
            **_repo_metrics(repo),
            "metrics_snapshot_at": metrics_snapshot_at,
        },
    }


def _repo_aggregation_metadata(
    config: GitHubRepoConfig,
    *,
    release_name: str | None = None,
    tag_name: str | None = None,
) -> dict[str, Any]:
    product_key = normalize_match_key(config.repo)
    version_key = extract_version_key(tag_name, release_name)
    canonical_key = f"{product_key}{version_key}" if product_key and version_key else product_key
    return build_aggregation_metadata(
        source_origin="official" if config.is_official else "community",
        aggregation_role="official_anchor" if config.is_official else "repository_anchor",
        product_key=product_key,
        model_key=product_key,
        version_key=version_key,
        canonical_key=canonical_key,
        relation_type="official" if config.is_official else "repository",
        relation_confidence="high",
        relation_reason="GitHub 仓库 Release/快照，作为该仓库相关三方内容的聚合锚点。",
    )


def crawl_github_latest_release(source_name: str, settings: Settings) -> list[CrawlItem]:
    config = get_repo_config(source_name, settings)
    repo = github_get(f"/repos/{config.full_name}", settings)
    try:
        release = github_get(f"/repos/{config.full_name}/releases/latest", settings)
    except GitHubAPIError as exc:
        if exc.status_code != 404:
            raise
        return [_repo_metrics_item(source_name, config, repo, reason="no_release")]

    release_id = release.get("id")
    tag_name = release.get("tag_name") or "unknown-tag"
    release_name = release.get("name") or tag_name
    release_text = _release_body_text(release)
    content_hash = sha256_text(release_text)
    original_url = release.get("html_url") or f"{config.source_url}/releases/tag/{tag_name}"
    author = (release.get("author") or {}).get("login") or config.owner
    published_at = release.get("published_at") or release.get("created_at")
    if not is_recent_datetime(published_at):
        return [_repo_metrics_item(source_name, config, repo, reason="no_recent_release")]

    return [
        CrawlItem(
            external_id=f"{source_name}:release:{release_id or tag_name}",
            source_name=source_name,
            source_type="github_repository",
            source_url=config.source_url,
            original_url=original_url,
            title=release_name,
            summary=None,
            category="runtime",
            event_type="release",
            entities=[config.repo],
            tags=["GitHub", "Release"],
            published_at=published_at,
            author=author,
            language="en",
            content_hash=content_hash,
            content_excerpt=excerpt(release_text, 500),
            raw_content={
                **_repo_raw_content(config, repo),
                "release": {
                    "id": release_id,
                    "tag_name": tag_name,
                    "name": release_name,
                    "body": release.get("body") or "",
                    "body_text": release_text,
                    "html_url": original_url,
                    "published_at": published_at,
                    "created_at": release.get("created_at"),
                    "is_prerelease": release.get("prerelease"),
                    "is_draft": release.get("draft"),
                    "author": author,
                },
            },
            metadata={
                "platform": "GitHub",
                "owner": config.owner,
                "repo": config.repo,
                "full_name": config.full_name,
                "is_official": config.is_official,
                **_repo_aggregation_metadata(config, release_name=release_name, tag_name=tag_name),
                "release_id": release_id,
                "tag_name": tag_name,
                "release_name": release_name,
                "is_prerelease": release.get("prerelease"),
                "is_draft": release.get("draft"),
                **_repo_metrics(repo),
                "subscribers": repo.get("subscribers_count"),
                "pushed_at": repo.get("pushed_at"),
                "updated_at": repo.get("updated_at"),
                "metrics_snapshot_at": utc_now_iso(),
            },
            llm_status="skipped",
            processing_status="normalized",
        )
    ]


def _repo_metrics_item(
    source_name: str,
    config: GitHubRepoConfig,
    repo: dict,
    *,
    reason: str,
) -> CrawlItem:
    metrics_snapshot_at = utc_now_iso()
    snapshot_date = metrics_snapshot_at[:10]
    metrics = _repo_metrics(repo)
    content_hash = sha256_text(json.dumps({"date": snapshot_date, **metrics}, sort_keys=True))
    return CrawlItem(
        external_id=f"{source_name}:repo_metrics:{snapshot_date}",
        source_name=source_name,
        source_type="github_repository",
        source_url=config.source_url,
        original_url=config.source_url,
        title="",
        summary=None,
        category=None,
        event_type="repo_metric_change",
        entities=[],
        tags=[],
        published_at=metrics_snapshot_at,
        author=None,
        language=None,
        content_hash=content_hash,
        content_excerpt=None,
        raw_content=_repo_raw_content(config, repo),
        metadata={
            **_repo_metadata_base(config, repo),
            "release_id": None,
            "tag_name": None,
            "release_name": None,
            "is_prerelease": None,
            "is_draft": None,
            "metrics_only": True,
            "metrics_reason": reason,
            "activity_window": "current_snapshot",
        },
        key_points=[],
        technical_details=[],
        value_interpretation=None,
        impact_scope=[],
        risk_or_limitations=[],
        recommended_action=None,
        evidence_excerpts=[],
        information_gaps=[],
        content_depth="thin",
        primary_image=None,
        image_candidates=[],
        llm_status="skipped",
        processing_status="enriched",
    )


def make_github_handler(source_name: str):
    def handler(settings: Settings) -> list[CrawlItem]:
        return crawl_github_latest_release(source_name, settings)

    return handler
