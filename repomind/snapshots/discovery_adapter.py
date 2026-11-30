"""Read-only adapter bridging sanitized RepositorySnapshot to Stage A ProjectDiscoveryEngine."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from repomind.connectors.gemini import GeminiConnectorClient
from repomind.connectors.github import RepoMetadata
from repomind.core.config import settings
from repomind.discovery.engine import ProjectDiscoveryEngine
from repomind.discovery.models import ProjectDiscoveryResult
from repomind.jobs.models import AnalysisJob
from repomind.pipeline.interfaces import SnapshotOutput
from repomind.sandbox.models import COMMIT_SHA_PATTERN
from repomind.snapshots.manifest import verify_snapshot_manifest
from repomind.snapshots.models import (
    CommitVerificationError,
    DiscoveryExecutionError,
    RepositorySnapshot,
    SnapshotArchiveError,
    SnapshotError,
    SnapshotPersistenceError,
)
from repomind.tools.manager import ToolManager

if TYPE_CHECKING:
    from repomind.memory.store import MemoryStore


class _SnapshotReadOnlyGitHubAdapter:
    """
    In-memory read-only GitHub client backed strictly by a sanitized RepositorySnapshot.

    Zero network calls, zero mutable state, zero raw tokens, and zero unsanitized files.
    """

    def __init__(self, snapshot: RepositorySnapshot) -> None:
        self._snapshot = snapshot
        self._files = MappingProxyType(dict(snapshot.files))
        self._sorted_paths = tuple(sorted(self._files.keys(), key=lambda p: p.encode("utf-8")))

    def _assert_same_repo_and_commit(self, repo: str, ref: str | None) -> None:
        if repo != self._snapshot.repo:
            raise DiscoveryExecutionError(
                f"Adapter refused repo mismatch: requested {repo!r}, snapshot {self._snapshot.repo!r}",
                error_code="SNAPSHOT_REPO_MISMATCH",
            )
        if ref != self._snapshot.commit_sha:
            raise CommitVerificationError(
                f"Adapter refused unpinned or mismatched ref {ref!r} (expected {self._snapshot.commit_sha!r})",
                error_code="COMMIT_SHA_MISMATCH",
            )

    async def get_repo_metadata(self, repo: str) -> RepoMetadata:
        """Return repository metadata strictly for the snapshot's repo without network access."""
        if repo != self._snapshot.repo:
            raise DiscoveryExecutionError(
                f"Adapter refused metadata lookup for foreign repo {repo!r}",
                error_code="SNAPSHOT_REPO_MISMATCH",
            )
        return RepoMetadata(
            full_name=self._snapshot.repo,
            default_branch=self._snapshot.commit_sha,
            description=self._snapshot.description,
            primary_language=None,
            topics=[],
            stars=0,
            html_url=self._snapshot.html_url or f"https://github.com/{self._snapshot.repo}",
        )

    async def get_repo_tree(
        self,
        repo: str,
        ref: str | None = None,
    ) -> tuple[str, list[dict[str, Any]], bool]:
        """Return sanitized blob tree strictly pinned to snapshot.commit_sha."""
        self._assert_same_repo_and_commit(repo, ref)
        blobs = [
            {"path": path, "type": "blob", "size": len(self._files[path])}
            for path in self._sorted_paths
        ]
        return self._snapshot.commit_sha, blobs, False

    async def get_raw_file(
        self,
        path: str,
        repo: str,
        ref: str = "",
    ) -> str:
        """Return bounded UTF-8 file content from sanitized snapshot memory only."""
        self._assert_same_repo_and_commit(repo, ref)
        if path not in self._files:
            raise KeyError(f"Path not present in sanitized snapshot: {path!r}")
        raw_bytes = self._files[path]
        return raw_bytes[: settings.max_discovery_file_chars * 4].decode("utf-8", errors="replace")


class SnapshotDiscoveryProvider:
    """Implements DiscoveryProviderProtocol reusing Stage A ProjectDiscoveryEngine safely."""

    def __init__(
        self,
        *,
        store: MemoryStore,
        gemini: GeminiConnectorClient | None = None,
        tool_manager: ToolManager | None = None,
        require_persisted_snapshot: bool = True,
    ) -> None:
        self.store = store
        self.gemini = gemini or GeminiConnectorClient()
        self.tool_manager = tool_manager or ToolManager()
        self.require_persisted_snapshot = require_persisted_snapshot

    def _validate_snapshot_for_job(
        self,
        job: AnalysisJob,
        snapshot: SnapshotOutput | None,
    ) -> RepositorySnapshot:
        if snapshot is None:
            raise DiscoveryExecutionError(
                "Discovery requires a valid RepositorySnapshot; received None",
                error_code="DISCOVERY_MISSING_SNAPSHOT",
            )
        if not isinstance(snapshot.payload, RepositorySnapshot):
            raise DiscoveryExecutionError(
                "Discovery requires SnapshotOutput.payload to be a validated RepositorySnapshot",
                error_code="DISCOVERY_INVALID_SNAPSHOT",
            )
        snap = snapshot.payload
        if not snap.sanitization_passed:
            raise SnapshotArchiveError(
                "Refusing Discovery on unsanitized RepositorySnapshot",
                error_code="DISCOVERY_UNSANITIZED_SNAPSHOT",
            )
        if snap.job_id != job.job_id:
            raise DiscoveryExecutionError(
                f"Cross-job snapshot forbidden: job {job.job_id!r} cannot use snapshot from {snap.job_id!r}",
                error_code="SNAPSHOT_JOB_MISMATCH",
            )
        if job.snapshot_id is not None and job.snapshot_id != snap.snapshot_id:
            raise DiscoveryExecutionError(
                f"Job snapshot_id {job.snapshot_id!r} mismatches snapshot {snap.snapshot_id!r}",
                error_code="SNAPSHOT_JOB_MISMATCH",
            )
        if snap.repo != job.repo or snap.manifest.repo != job.repo:
            raise DiscoveryExecutionError(
                f"Snapshot/manifest repo ({snap.repo!r}/{snap.manifest.repo!r}) mismatches job repo {job.repo!r}",
                error_code="SNAPSHOT_REPO_MISMATCH",
            )
        if (
            not COMMIT_SHA_PATTERN.match(snap.commit_sha)
            or snap.commit_sha != job.resolved_commit_sha
            or snap.manifest.commit_sha != job.resolved_commit_sha
        ):
            raise CommitVerificationError(
                f"Snapshot/manifest commit SHA ({snap.commit_sha!r}/{snap.manifest.commit_sha!r}) "
                f"mismatches job resolved_commit_sha {job.resolved_commit_sha!r}",
                error_code="COMMIT_SHA_MISMATCH",
            )
        if snap.stripped_count != len(snap.stripped_entries):
            raise SnapshotArchiveError(
                "Snapshot stripped_count diverges from stripped_entries length",
                error_code="SNAPSHOT_INTEGRITY_FAILED",
            )
        if (
            snapshot.snapshot_id != snap.snapshot_id
            or snapshot.snapshot_sha256 != snap.snapshot_sha256
        ):
            raise SnapshotArchiveError(
                "SnapshotOutput identity diverges from RepositorySnapshot payload",
                error_code="SNAPSHOT_INTEGRITY_FAILED",
            )
        if not verify_snapshot_manifest(
            snap.manifest,
            snap.files,
            expected_repo=job.repo,
            expected_commit_sha=job.resolved_commit_sha,
            expected_stripped_entries=snap.stripped_entries,
        ):
            raise SnapshotArchiveError(
                "SnapshotManifest integrity check failed before Discovery",
                error_code="SNAPSHOT_INTEGRITY_FAILED",
            )

        if self.require_persisted_snapshot:
            persisted = self.store.get_snapshot_for_job(job.job_id)
            if persisted is None:
                raise SnapshotPersistenceError(
                    f"No persisted snapshot bound to job {job.job_id!r}",
                    error_code="SNAPSHOT_NOT_FOUND",
                )
            if (
                persisted["snapshot_id"] != snap.snapshot_id
                or persisted["snapshot_sha256"] != snap.snapshot_sha256
                or persisted["commit_sha"] != job.resolved_commit_sha
            ):
                raise SnapshotPersistenceError(
                    f"Persisted snapshot for job {job.job_id!r} diverges from in-memory snapshot",
                    error_code="SNAPSHOT_PERSISTENCE_MISMATCH",
                )

        return snap

    async def discover(self, job: AnalysisJob, snapshot: SnapshotOutput) -> ProjectDiscoveryResult:
        """
        Execute Stage A ProjectDiscoveryEngine strictly against the job's sanitized snapshot
        and persist the immutable commit-pinned discovery result.
        """
        snap = self._validate_snapshot_for_job(job, snapshot)
        adapter = _SnapshotReadOnlyGitHubAdapter(snap)
        engine = ProjectDiscoveryEngine(
            github=adapter,  # type: ignore[arg-type]
            gemini=self.gemini,
            memory_store=self.store,
            tool_manager=self.tool_manager,
        )
        try:
            result = await engine.discover(
                repo=job.repo,
                branch=job.resolved_commit_sha,
                commit_sha=job.resolved_commit_sha,
                use_ai=job.task_config.use_ai_discovery,
                save_report=False,
                include_tool_plan=True,
                analysis_task=job.task_profile.value,
            )
        except SnapshotError:
            raise
        except Exception as exc:
            err_code = (
                "DISCOVERY_AI_FAILED"
                if job.task_config.use_ai_discovery
                else "DISCOVERY_EXECUTION_FAILED"
            )
            raise DiscoveryExecutionError(
                f"Stage A discovery failed for {job.repo}@{job.resolved_commit_sha}: {exc}",
                error_code=err_code,
            ) from exc

        try:
            self.store.save_job_discovery(
                job_id=job.job_id,
                snapshot_id=snap.snapshot_id,
                result=result,
                expected_snapshot_sha256=snap.snapshot_sha256,
            )
        except SnapshotError:
            raise
        except Exception as exc:
            raise SnapshotPersistenceError(
                f"Failed to persist discovery for job {job.job_id!r}: {exc}",
                error_code="DISCOVERY_PERSISTENCE_ERROR",
            ) from exc

        return result
