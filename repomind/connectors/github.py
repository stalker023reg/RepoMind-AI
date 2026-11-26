"""Universal GitHub Client utilizing official Fly.io Sprites GitHub Connector."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from repomind.connectors.gateway import SpritesGatewayClient
from repomind.core.config import settings
from repomind.core.logging import get_logger

logger = get_logger("github_connector")


@dataclass
class RepoMetadata:
    """High-level metadata for a GitHub repository."""
    full_name: str
    default_branch: str
    description: str
    primary_language: str | None
    topics: list[str]
    stars: int
    html_url: str


class GitHubConnectorClient:
    """Read-only GitHub API client via Fly.io Sprites Gateway (zero raw tokens)."""

    def __init__(self, client: SpritesGatewayClient | None = None) -> None:
        self.client = client or SpritesGatewayClient()
        self.base_url = settings.gateway_github_url.rstrip("/")

    async def get_authenticated_user(self) -> dict[str, Any]:
        """Verify GitHub Connector authentication health."""
        resp = await self.client.get(f"{self.base_url}/user")
        return resp.json()

    async def get_repo_metadata(self, repo: str) -> RepoMetadata:
        """Fetch repository metadata including default_branch, description, and language."""
        url = f"{self.base_url}/repos/{repo}"
        resp = await self.client.get(url)
        data = resp.json()
        return RepoMetadata(
            full_name=data.get("full_name", repo),
            default_branch=data.get("default_branch", "main"),
            description=data.get("description") or "",
            primary_language=data.get("language"),
            topics=data.get("topics") or [],
            stars=int(data.get("stargazers_count", 0)),
            html_url=data.get("html_url", f"https://github.com/{repo}"),
        )

    async def get_repo_tree(
        self,
        repo: str,
        ref: str | None = None,
    ) -> tuple[str, list[dict[str, Any]], bool]:
        """
        Fetch recursive Git tree for a repository.

        Returns:
            (resolved_ref, blob_items, truncated)
        """
        resolved_ref = ref
        if not resolved_ref:
            meta = await self.get_repo_metadata(repo)
            resolved_ref = meta.default_branch

        url = f"{self.base_url}/repos/{repo}/git/trees/{resolved_ref}"
        resp = await self.client.get(url, params={"recursive": "1"})
        data = resp.json()
        blobs = [item for item in data.get("tree", []) if item.get("type") == "blob"]
        truncated = bool(data.get("truncated", False))
        return resolved_ref, blobs, truncated

    async def get_raw_file(
        self,
        path: str,
        repo: str,
        ref: str = "main",
    ) -> str:
        """Fetch raw contents of a repository file."""
        url = f"{self.base_url}/repos/{repo}/contents/{path}"
        resp = await self.client.get(
            url,
            params={"ref": ref},
            headers={"Accept": "application/vnd.github.v3.raw"},
        )
        return resp.text

    async def get_file_lines(
        self,
        path: str,
        repo: str,
        ref: str = "main",
        start_line: int = 1,
        end_line: int = 300,
    ) -> dict[str, Any]:
        """Fetch raw file content and return numbered line slice."""
        raw = await self.get_raw_file(path=path, repo=repo, ref=ref)
        all_lines = raw.splitlines()
        total_lines = len(all_lines)
        start_idx = max(0, start_line - 1)
        end_idx = min(total_lines, end_line)
        numbered = [f"L{idx + 1}: {all_lines[idx]}" for idx in range(start_idx, end_idx)]
        return {
            "path": path,
            "total_lines": total_lines,
            "start_line": start_idx + 1,
            "end_line": end_idx,
            "content": "\n".join(numbered),
            "raw_content": raw,
        }

    async def get_latest_commits(
        self,
        repo: str,
        per_page: int = 5,
    ) -> list[dict[str, Any]]:
        """Fetch recent commits for a repository."""
        url = f"{self.base_url}/repos/{repo}/commits"
        resp = await self.client.get(url, params={"per_page": per_page})
        return resp.json()
