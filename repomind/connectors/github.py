"""Universal GitHub Client utilizing official Fly.io Sprites GitHub Connector."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

from repomind.connectors.gateway import SpritesGatewayClient, SpritesGatewayError
from repomind.core.config import settings
from repomind.core.logging import get_logger

logger = get_logger("github_connector")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class TarballDownloadResult:
    """Verified repository tarball download bound to an immutable commit SHA."""

    repo: str
    commit_sha: str
    verified_commit_sha: str
    raw_bytes: bytes
    source_url: str
    headers: dict[str, str] = field(default_factory=dict)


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

    async def resolve_commit_sha(self, repo: str, requested_ref: str | None = None) -> str:
        """Resolve a branch/tag/SHA ref into an immutable lowercase 40-hex commit SHA."""
        ref = requested_ref
        if not ref:
            meta = await self.get_repo_metadata(repo)
            ref = meta.default_branch
        if not ref or any(ch.isspace() for ch in ref) or "\x00" in ref:
            raise ValueError(f"Invalid git ref: {ref!r}")

        url = f"{self.base_url}/repos/{repo}/commits/{ref}"
        resp = await self.client.get(url)
        data = resp.json()
        sha = str(data.get("sha") or "") if isinstance(data, dict) else ""
        if not _COMMIT_SHA_RE.match(sha):
            raise ValueError(
                f"GitHub gateway did not return a valid 40-hex commit SHA for {repo}@{ref!r}: {sha!r}"
            )
        return sha

    async def verify_commit_sha(self, repo: str, commit_sha: str) -> str:
        """Confirm that commit_sha is an immutable 40-hex SHA resolving cleanly on the repo."""
        if not _COMMIT_SHA_RE.match(commit_sha):
            raise ValueError(
                f"Immutable 40-hex commit_sha required (never mutable ref/HEAD): {commit_sha!r}"
            )
        url = f"{self.base_url}/repos/{repo}/commits/{commit_sha}"
        resp = await self.client.get(url)
        data = resp.json()
        returned_sha = str(data.get("sha") or "") if isinstance(data, dict) else ""
        if returned_sha != commit_sha:
            raise ValueError(
                f"Commit SHA mismatch for {repo}: expected {commit_sha!r}, got {returned_sha!r}"
            )
        return returned_sha

    async def download_tarball(
        self,
        repo: str,
        commit_sha: str,
        *,
        max_bytes: int = 10 * 1024 * 1024,
        verify_commit: bool = True,
    ) -> TarballDownloadResult:
        """
        Download tarball strictly pinned to an immutable 40-hex commit_sha.

        Never falls back to HEAD or a branch ref; verifies commit identity first when enabled
        and enforces compressed size ceiling <= max_bytes.
        """
        if not _COMMIT_SHA_RE.match(commit_sha):
            raise ValueError(
                f"download_tarball requires immutable 40-hex commit_sha, got: {commit_sha!r}"
            )
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")

        verified_sha = (
            await self.verify_commit_sha(repo, commit_sha) if verify_commit else commit_sha
        )
        if verified_sha != commit_sha:
            raise ValueError(
                f"Verified commit SHA {verified_sha!r} != requested {commit_sha!r}"
            )

        url = f"{self.base_url}/repos/{repo}/tarball/{commit_sha}"
        has_custom_get_bytes = isinstance(self.client, SpritesGatewayClient) or (
            "get_bytes" in type(self.client).__dict__
            or "get_bytes" in getattr(self.client, "__dict__", {})
        )
        if has_custom_get_bytes:
            raw_bytes, headers = await self.client.get_bytes(url, max_bytes=max_bytes)
        else:
            resp = await self.client.get(url)
            headers = {
                str(k).lower(): str(v)
                for k, v in (getattr(resp, "headers", None) or {}).items()
            }
            content_len = headers.get("content-length")
            if content_len is not None:
                try:
                    advertised = int(content_len)
                except ValueError:
                    advertised = -1
                if advertised > max_bytes:
                    raise SpritesGatewayError(
                        f"Tarball Content-Length {advertised} exceeds max_bytes {max_bytes}",
                        status_code=413,
                    )
            raw_bytes = bytes(getattr(resp, "content", b"") or b"")

        if len(raw_bytes) > max_bytes:
            raise SpritesGatewayError(
                f"Downloaded tarball size {len(raw_bytes)} exceeds max_bytes {max_bytes}",
                status_code=413,
            )

        header_sha = headers.get("x-github-commit")
        if header_sha is not None and header_sha != commit_sha:
            raise ValueError(
                f"Tarball response commit header mismatch: {header_sha!r} != {commit_sha!r}"
            )

        return TarballDownloadResult(
            repo=repo,
            commit_sha=commit_sha,
            verified_commit_sha=verified_sha,
            raw_bytes=raw_bytes,
            source_url=url,
            headers=headers,
        )
