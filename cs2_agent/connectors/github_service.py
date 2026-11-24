"""GitHub Service utilizing official Sprites GitHub Connector."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from cs2_agent.connectors.gateway_client import SpritesGatewayClient
from cs2_agent.core.config import settings
from cs2_agent.core.logging import get_logger

logger = get_logger("github_service")


@dataclass
class SteamInfVersion:
    """Parsed steam.inf game build version."""
    client_version: str | None = None
    server_version: str | None = None
    patch_version: str | None = None
    product_name: str | None = None
    raw_content: str = ""


@dataclass
class CommitFileInfo:
    """Metadata for a file modified in a commit."""
    filename: str
    status: str
    additions: int = 0
    deletions: int = 0
    patch: str = ""


@dataclass
class CommitDetail:
    """Full details of a GameTracking commit."""
    sha: str
    message: str
    date: str
    html_url: str = ""
    files: list[CommitFileInfo] = field(default_factory=list)
    steam_inf: SteamInfVersion | None = None
    total_files_count: int = 0


class GitHubService:
    """Interacts with GitHub API through Sprites Gateway (zero raw tokens)."""

    def __init__(self, client: SpritesGatewayClient | None = None) -> None:
        self.client = client or SpritesGatewayClient()
        self.base_url = settings.gateway_github_url.rstrip("/")

    async def get_authenticated_user(self) -> dict[str, Any]:
        """Fetch authenticated user info to verify connector health."""
        resp = await self.client.get(f"{self.base_url}/user")
        return resp.json()

    async def get_latest_commits(
        self,
        repo: str = "SteamTracking/GameTracking-CS2",
        per_page: int = 5,
    ) -> list[dict[str, Any]]:
        """Fetch recent commits from target repository."""
        url = f"{self.base_url}/repos/{repo}/commits"
        resp = await self.client.get(url, params={"per_page": per_page})
        return resp.json()

    async def get_commit(
        self,
        sha: str,
        repo: str = "SteamTracking/GameTracking-CS2",
    ) -> CommitDetail:
        """
        Fetch full commit details.
        
        Handles GitHub REST API truncation when files >= 300 by falling
        back to raw unified diff chunk parsing.
        """
        url = f"{self.base_url}/repos/{repo}/commits/{sha}"
        resp = await self.client.get(url)
        data = resp.json()

        commit_msg = data.get("commit", {}).get("message", "")
        commit_date = data.get("commit", {}).get("committer", {}).get("date", "")
        html_url = data.get("html_url", f"https://github.com/{repo}/commit/{sha}")
        raw_files = data.get("files", [])
        total_files = len(raw_files)

        parsed_files: list[CommitFileInfo] = []

        # If >= 300 files, GitHub JSON truncates file list! Fetch full raw unified diff
        if total_files >= 300:
            logger.info("large_commit_detected_fetching_raw_diff", sha=sha, json_files=total_files)
            try:
                diff_resp = await self.client.get(
                    url,
                    headers={"Accept": "application/vnd.github.v3.diff"},
                )
                if diff_resp.status_code == 200 and diff_resp.text:
                    diff_text = diff_resp.text
                    for chunk in diff_text.split("diff --git a/")[1:]:
                        lines = chunk.splitlines()
                        if not lines:
                            continue
                        filename = lines[0].split()[0]
                        patch_content = "\n".join(lines[1:])
                        parsed_files.append(
                            CommitFileInfo(
                                filename=filename,
                                status="modified",
                                patch=patch_content,
                            )
                        )
                    logger.info("raw_diff_parsed_successfully", sha=sha, total_parsed=len(parsed_files))
            except Exception as e:
                logger.warning("raw_diff_fallback_failed", error=str(e))

        if not parsed_files:
            for f in raw_files:
                parsed_files.append(
                    CommitFileInfo(
                        filename=f.get("filename", ""),
                        status=f.get("status", "modified"),
                        additions=f.get("additions", 0),
                        deletions=f.get("deletions", 0),
                        patch=f.get("patch", ""),
                    )
                )

        # Parse steam.inf if present
        steam_inf = await self._extract_steam_inf(parsed_files, repo, sha)

        return CommitDetail(
            sha=sha,
            message=commit_msg,
            date=commit_date,
            html_url=html_url,
            files=parsed_files,
            steam_inf=steam_inf,
            total_files_count=len(parsed_files),
        )

    async def get_raw_file(
        self,
        path: str,
        ref: str = "master",
        repo: str = "SteamTracking/GameTracking-CS2",
    ) -> str:
        """Fetch raw contents of a file via GitHub Contents API."""
        url = f"{self.base_url}/repos/{repo}/contents/{path}"
        resp = await self.client.get(
            url,
            params={"ref": ref},
            headers={"Accept": "application/vnd.github.v3.raw"},
        )
        return resp.text

    async def get_repo_tree(
        self,
        repo: str = "stalker023reg/cs2-instant-alert",
        ref: str = "main",
    ) -> list[dict[str, Any]]:
        """Fetch recursive repository file tree via GitHub Git Trees API."""
        url = f"{self.base_url}/repos/{repo}/git/trees/{ref}"
        resp = await self.client.get(url, params={"recursive": "1"})
        data = resp.json()
        return [item for item in data.get("tree", []) if item.get("type") == "blob"]

    async def get_file_lines(
        self,
        path: str,
        repo: str = "stalker023reg/cs2-instant-alert",
        ref: str = "main",
        start_line: int = 1,
        end_line: int = 250,
    ) -> dict[str, Any]:
        """Fetch raw file content and return numbered line slice."""
        raw = await self.get_raw_file(path=path, ref=ref, repo=repo)
        all_lines = raw.splitlines()
        total_lines = len(all_lines)
        start_idx = max(0, start_line - 1)
        end_idx = min(total_lines, end_line)
        numbered = [
            f"L{idx + 1}: {all_lines[idx]}"
            for idx in range(start_idx, end_idx)
        ]
        return {
            "path": path,
            "total_lines": total_lines,
            "start_line": start_idx + 1,
            "end_line": end_idx,
            "content": "\n".join(numbered),
            "raw_content": raw,
        }

    @staticmethod
    def parse_steam_inf(content: str) -> SteamInfVersion:
        """Parse raw steam.inf content into structured version info."""
        client_v = re.search(r"ClientVersion=(\d+)", content)
        server_v = re.search(r"ServerVersion=(\d+)", content)
        patch_v = re.search(r"PatchVersion=([0-9\.]+)", content)
        product = re.search(r"ProductName=([^\r\n]+)", content)

        return SteamInfVersion(
            client_version=client_v.group(1) if client_v else None,
            server_version=server_v.group(1) if server_v else None,
            patch_version=patch_v.group(1) if patch_v else None,
            product_name=product.group(1) if product else None,
            raw_content=content,
        )

    async def _extract_steam_inf(
        self,
        files: list[CommitFileInfo],
        repo: str,
        sha: str,
    ) -> SteamInfVersion | None:
        """Locate and parse game/csgo/steam.inf."""
        steam_inf_file = next(
            (f for f in files if f.filename.endswith("steam.inf")),
            None,
        )

        content = ""
        if steam_inf_file and steam_inf_file.patch:
            # Reconstruct content from additions
            added_lines = [
                line[1:] for line in steam_inf_file.patch.splitlines()
                if line.startswith("+") and not line.startswith("+++")
            ]
            if added_lines:
                content = "\n".join(added_lines)

        if not content:
            # Fetch directly by commit ref
            try:
                content = await self.get_raw_file("game/csgo/steam.inf", ref=sha, repo=repo)
            except Exception:
                pass

        if not content:
            return None

        return self.parse_steam_inf(content)
