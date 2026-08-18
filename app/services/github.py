from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from ..config import Settings


class GitHubAPIError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GitHubRateLimitError(GitHubAPIError):
    pass


@dataclass(slots=True)
class GitHubRepoConfig:
    source_name: str
    full_name: str
    is_official: bool = False

    @property
    def owner(self) -> str:
        return self.full_name.split("/", 1)[0]

    @property
    def repo(self) -> str:
        return self.full_name.split("/", 1)[1]

    @property
    def source_url(self) -> str:
        return f"https://github.com/{self.full_name}"


def utc_now_iso() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def github_headers(settings: Settings) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "AI-Tracing-Crawler",
    }
    if settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"
    return headers


def github_get(path: str, settings: Settings) -> Any:
    url = f"https://api.github.com{path}"
    try:
        with httpx.Client(timeout=max(10, settings.crawler_timeout_ms / 1000)) as client:
            response = client.get(url, headers=github_headers(settings))
    except httpx.HTTPError as exc:
        raise GitHubAPIError(f"GitHub API 请求失败: {exc}") from exc

    if response.status_code in (403, 429) and response.headers.get("x-ratelimit-remaining") == "0":
        raise GitHubRateLimitError("GitHub API rate limit exceeded")
    if response.status_code == 404:
        raise GitHubAPIError(f"GitHub API 资源不存在: {path}", status_code=404)
    if response.status_code >= 400:
        raise GitHubAPIError(
            f"GitHub API 返回错误 {response.status_code}: {response.text[:300]}",
            status_code=response.status_code,
        )
    return response.json()
