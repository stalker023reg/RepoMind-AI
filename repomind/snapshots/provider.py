"""Protocol interface for fetching commit-pinned repository archives."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from repomind.snapshots.models import ArchiveFetchResult


@runtime_checkable
class SnapshotProviderProtocol(Protocol):
    """Fetches raw repository archives strictly pinned to an immutable commit SHA."""

    async def fetch_archive(self, repo: str, commit_sha: str) -> ArchiveFetchResult: ...
