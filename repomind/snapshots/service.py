"""SnapshotBuilderProtocol service coordinating fetch, sanitization, manifest, and SQLite."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from repomind.jobs.models import AnalysisJob, JobStatus
from repomind.jobs.state_machine import JobStateMachine, TransitionContext
from repomind.pipeline.interfaces import DiscoveryProviderProtocol, SnapshotOutput
from repomind.sandbox.models import COMMIT_SHA_PATTERN, SandboxLimits
from repomind.snapshots.github_provider import GitHubSnapshotProvider
from repomind.snapshots.models import (
    CommitVerificationError,
    D63StageResult,
    RepositorySnapshot,
    SnapshotError,
    SnapshotPersistenceError,
    redact_sensitive_text,
)
from repomind.snapshots.provider import SnapshotProviderProtocol
from repomind.snapshots.sanitizer import SnapshotSanitizer

if TYPE_CHECKING:
    from repomind.memory.store import MemoryStore


class RepositorySnapshotService:
    """Implements SnapshotBuilderProtocol for immutable, reproducible, persisted D6.3 snapshots."""

    def __init__(
        self,
        *,
        store: MemoryStore,
        provider: SnapshotProviderProtocol | None = None,
        sanitizer: SnapshotSanitizer | None = None,
        limits: SandboxLimits | None = None,
    ) -> None:
        self.store = store
        self.limits = limits or SandboxLimits()
        self.provider = provider or GitHubSnapshotProvider(limits=self.limits)
        self.sanitizer = sanitizer or SnapshotSanitizer(limits=self.limits)

    async def build_snapshot(self, job: AnalysisJob) -> SnapshotOutput:
        """
        Build a sanitized, manifest-hashed RepositorySnapshot strictly for job.resolved_commit_sha
        and persist it atomically linked to job.job_id.
        """
        if not COMMIT_SHA_PATTERN.match(job.resolved_commit_sha):
            raise CommitVerificationError(
                f"AnalysisJob {job.job_id!r} missing valid immutable 40-hex commit SHA: "
                f"{job.resolved_commit_sha!r}",
                error_code="INVALID_COMMIT_SHA",
            )

        fetched = await self.provider.fetch_archive(job.repo, job.resolved_commit_sha)
        if fetched.repo != job.repo:
            raise CommitVerificationError(
                f"Snapshot provider returned wrong repo {fetched.repo!r} != {job.repo!r}",
                error_code="SNAPSHOT_REPO_MISMATCH",
            )
        if (
            fetched.requested_commit_sha != job.resolved_commit_sha
            or fetched.verified_commit_sha != job.resolved_commit_sha
        ):
            raise CommitVerificationError(
                f"Snapshot commit SHA mismatch: expected {job.resolved_commit_sha!r}, "
                f"got verified={fetched.verified_commit_sha!r}",
                error_code="COMMIT_SHA_MISMATCH",
            )

        bundle = self.sanitizer.sanitize_tarball(
            repo=job.repo,
            commit_sha=job.resolved_commit_sha,
            raw_tarball_bytes=fetched.raw_tarball_bytes,
            strip_top_dir=fetched.strip_top_dir,
        )

        snapshot_id = f"snap_{job.resolved_commit_sha[:8]}_{bundle.manifest.snapshot_sha256[:8]}"
        created_at = datetime.now(UTC).isoformat()

        snapshot = RepositorySnapshot(
            snapshot_id=snapshot_id,
            job_id=job.job_id,
            repo=job.repo,
            commit_sha=job.resolved_commit_sha,
            snapshot_sha256=bundle.manifest.snapshot_sha256,
            compressed_bytes=bundle.archive.compressed_bytes,
            extracted_bytes=bundle.archive.extracted_bytes,
            file_count=bundle.manifest.file_count,
            stripped_count=len(bundle.archive.stripped_entries),
            stripped_entries=bundle.manifest.stripped_entries,
            file_modes=dict(bundle.file_modes),
            sanitization_passed=True,
            manifest=bundle.manifest,
            created_at=created_at,
            description=fetched.description,
            html_url=fetched.html_url or f"https://github.com/{job.repo}",
            files=dict(bundle.archive.files),
        )

        try:
            persisted_snapshot_id = self.store.save_repository_snapshot(
                job_id=job.job_id,
                snapshot=snapshot,
            )
        except SnapshotError:
            raise
        except Exception as exc:
            raise SnapshotPersistenceError(
                f"Failed to persist snapshot for job {job.job_id!r}: {exc}",
                error_code="SNAPSHOT_PERSISTENCE_ERROR",
            ) from exc

        if persisted_snapshot_id != snapshot.snapshot_id:
            snapshot = snapshot.model_copy(update={"snapshot_id": persisted_snapshot_id})

        return SnapshotOutput(
            snapshot_id=snapshot.snapshot_id,
            snapshot_sha256=snapshot.snapshot_sha256,
            payload=snapshot,
        )


async def run_snapshot_and_discovery(
    *,
    job: AnalysisJob,
    store: MemoryStore,
    snapshot_service: RepositorySnapshotService,
    discovery_provider: DiscoveryProviderProtocol,
    advance_to_planning: bool = True,
) -> tuple[AnalysisJob, D63StageResult]:
    """
    Execute Stage D6.3 strictly through D6.2 state transitions (CREATED -> SNAPSHOTTING -> DISCOVERING [-> PLANNING]).

    Persists every critical state change and returns a structured D63StageResult.
    """
    current = job
    try:
        current = JobStateMachine.apply(
            current,
            JobStatus.SNAPSHOTTING,
            updated_at=datetime.now(UTC).isoformat(),
            context=TransitionContext(allow_tests=current.task_config.allow_tests),
        )
        store.update_analysis_job(current)

        snap_out = await snapshot_service.build_snapshot(current)
        if not isinstance(snap_out.payload, RepositorySnapshot):
            raise SnapshotPersistenceError(
                "Snapshot service returned unexpected payload type",
                error_code="DISCOVERY_INVALID_SNAPSHOT",
            )
        snap = snap_out.payload
        current = current.model_copy(
            update={"snapshot_id": snap.snapshot_id, "updated_at": datetime.now(UTC).isoformat()}
        )
        store.update_analysis_job(current)

        current = JobStateMachine.apply(
            current,
            JobStatus.DISCOVERING,
            updated_at=datetime.now(UTC).isoformat(),
            context=TransitionContext(allow_tests=current.task_config.allow_tests),
        )
        store.update_analysis_job(current)

        discovery = await discovery_provider.discover(current, snap_out)
        persisted_disc = store.get_discovery_for_job(current.job_id)
        if not persisted_disc or not persisted_disc.get("discovery_snapshot_id"):
            raise SnapshotPersistenceError(
                f"Discovery completed without a persisted discovery row for job {current.job_id!r}",
                error_code="DISCOVERY_PERSISTENCE_ERROR",
            )
        disc_row_id = int(persisted_disc["discovery_snapshot_id"])
        if disc_row_id <= 0:
            raise SnapshotPersistenceError(
                f"Invalid persisted discovery_snapshot_id {disc_row_id!r} for job {current.job_id!r}",
                error_code="DISCOVERY_PERSISTENCE_ERROR",
            )

        if advance_to_planning:
            current = JobStateMachine.apply(
                current,
                JobStatus.PLANNING,
                updated_at=datetime.now(UTC).isoformat(),
                context=TransitionContext(allow_tests=current.task_config.allow_tests),
            )
            store.update_analysis_job(current)

        completed_at = datetime.now(UTC).isoformat()
        profile = (
            discovery.architecture.recommended_profile
            if discovery.architecture is not None
            else "generic"
        )
        return current, D63StageResult(
            job_id=current.job_id,
            repo=current.repo,
            resolved_commit_sha=current.resolved_commit_sha,
            snapshot_id=snap.snapshot_id,
            snapshot_sha256=snap.snapshot_sha256,
            file_count=snap.file_count,
            compressed_bytes=snap.compressed_bytes,
            extracted_bytes=snap.extracted_bytes,
            stripped_count=snap.stripped_count,
            sanitization_passed=snap.sanitization_passed,
            discovery_snapshot_id=disc_row_id,
            discovery_profile=profile,
            discovery_languages_count=len(discovery.languages),
            discovery_frameworks_count=len(discovery.frameworks),
            discovery_dependencies_count=len(discovery.dependencies),
            job_status=current.status.value,
            completed_at=completed_at,
        )
    except Exception as exc:
        domain_code = getattr(exc, "error_code", None)
        err_code = (
            domain_code
            if isinstance(domain_code, str) and domain_code
            else "D63_PIPELINE_ERROR"
        )
        if not current.status.is_terminal():
            current = JobStateMachine.apply(
                current,
                JobStatus.FAILED,
                updated_at=datetime.now(UTC).isoformat(),
                context=TransitionContext(allow_tests=current.task_config.allow_tests),
                error_code=err_code,
                error_summary=redact_sensitive_text(str(exc)),
                overall_verdict=JobStatus.FAILED.value,
            )
            store.update_analysis_job(current)
        raise
