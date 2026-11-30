"""Production composition and narrow Sprite adapters for the D6 pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from repomind.connectors.gemini import GeminiConnectorClient
from repomind.connectors.github import GitHubConnectorClient
from repomind.core.config import settings
from repomind.evidence.collector import EvidenceCollector
from repomind.jobs.service import JobIntakeService
from repomind.memory.store import MemoryStore
from repomind.pipeline.interfaces import WorkerProvisionOutput
from repomind.pipeline.orchestrator import AnalysisPipelineOrchestrator
from repomind.pipeline.planner import PipelinePlanner
from repomind.pipeline.safety_gate import PreExecutionSafetyGate
from repomind.pipeline.static_executor import StaticPhaseExecutor
from repomind.pipeline.test_executor import ControlledTestExecutor
from repomind.reports.renderer import ReportRenderer
from repomind.reports.synthesizer import GeminiReportSynthesizer
from repomind.sandbox.client import SpritesClientError, SpritesClientProtocol
from repomind.sandbox.models import (
    DENY_ALL_EGRESS_RULES,
    SandboxLimits,
    SanitizedArchive,
)
from repomind.sandbox.recovery import (
    RemoteExecutionJournal,
    RemoteExecutionRecoveryManager,
)
from repomind.sandbox.transfer import SpriteTransferManager
from repomind.sandbox.wheels import WheelBundle, WheelBundleManager
from repomind.snapshots.discovery_adapter import SnapshotDiscoveryProvider
from repomind.snapshots.github_provider import GitHubSnapshotProvider
from repomind.snapshots.manifest import verify_snapshot_manifest
from repomind.snapshots.models import RepositorySnapshot
from repomind.snapshots.service import RepositorySnapshotService


class SpriteWorkerProvisioner:
    """Create an empty worker and confirm deny-all policy before any transfer."""

    def __init__(
        self,
        client: SpritesClientProtocol,
        store: MemoryStore,
        limits: SandboxLimits | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.limits = limits or SandboxLimits()

    async def create_and_apply_policy(self, job: Any) -> WorkerProvisionOutput:
        unresolved_workers = self.store.list_recoverable_worker_ids()
        if unresolved_workers:
            raise RuntimeError(
                "Unresolved remote execution prevents provisioning another Worker"
            )
        if not self.store.acquire_worker_lock(
            owner_id=job.job_id, ttl_seconds=float(self.limits.lock_ttl_seconds)
        ):
            raise RuntimeError("Another RepoMind worker owns the single-worker lock")
        await asyncio.wait_for(
            self.client.create_sprite(job.worker_name),
            timeout=self.limits.create_timeout_seconds,
        )
        await asyncio.wait_for(
            self.client.set_network_policy(
                job.worker_name, [dict(rule) for rule in DENY_ALL_EGRESS_RULES]
            ),
            timeout=self.limits.policy_timeout_seconds,
        )
        actual = await asyncio.wait_for(
            self.client.get_network_policy(job.worker_name),
            timeout=self.limits.policy_timeout_seconds,
        )
        expected = [dict(rule) for rule in DENY_ALL_EGRESS_RULES]
        if actual != expected:
            raise RuntimeError(
                "Worker network policy readback did not match deny-all policy"
            )
        return WorkerProvisionOutput(
            worker_name=job.worker_name,
            policy_config_verified=True,
            sandbox_job_id=job.job_id,
        )


class SpriteWorkspaceTransfer:
    """Upload only a manifest-verified snapshot and install from verified local wheels."""

    def __init__(
        self,
        *,
        client: SpritesClientProtocol,
        limits: SandboxLimits,
        wheel_bundle: WheelBundle,
    ) -> None:
        self.client = client
        self.limits = limits
        self.wheel_bundle = wheel_bundle
        self.wheel_manager = WheelBundleManager()
        self._verify_bundle()
        self.transfer = SpriteTransferManager(client, limits)

    def _verify_bundle(self) -> None:
        lock_pattern = re.compile(
            r"^([A-Za-z0-9_.-]+)==([^\s]+)\s+--hash=sha256:([0-9a-f]{64})$"
        )
        actual_lock: set[tuple[str, str, str]] = set()
        for raw_line in self.wheel_bundle.lockfile_bytes.decode(
            "utf-8", errors="strict"
        ).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            match = lock_pattern.fullmatch(line)
            if match is None:
                raise ValueError("Worker bundle contains malformed lockfile bytes")
            actual_lock.add(
                (
                    match.group(1).lower().replace("-", "_").replace(".", "_"),
                    match.group(2),
                    match.group(3),
                )
            )
        expected_lock = {
            (entry.normalized_name, entry.version, entry.sha256)
            for entry in self.wheel_bundle.lock_entries
        }
        if actual_lock != expected_lock:
            raise ValueError(
                "Worker bundle lockfile bytes disagree with verified entries"
            )
        entries = {
            (item.normalized_name, item.version): item
            for item in self.wheel_bundle.lock_entries
        }
        seen: set[tuple[str, str]] = set()
        for wheel in self.wheel_bundle.wheels:
            key = (
                wheel.package_name.lower().replace("-", "_").replace(".", "_"),
                wheel.version,
            )
            expected = entries.get(key)
            if expected is None or key in seen:
                raise ValueError(
                    f"Worker wheel bundle contains unexpected or duplicate entry: {wheel.filename}"
                )
            if (
                hashlib.sha256(wheel.data).hexdigest() != expected.sha256
                or wheel.sha256 != expected.sha256
            ):
                raise ValueError(
                    f"Worker wheel bundle SHA-256 mismatch: {wheel.filename}"
                )
            seen.add(key)
        if seen != set(entries):
            raise ValueError(
                "Worker wheel bundle is missing one or more pinned lock entries"
            )
        if (
            sum(len(wheel.data) for wheel in self.wheel_bundle.wheels)
            != self.wheel_bundle.total_bytes
        ):
            raise ValueError("Worker wheel bundle byte total is inconsistent")

    async def install_and_upload(
        self, job: Any, plan: Any, snapshot: Any, provision: Any
    ) -> None:
        if (
            provision.worker_name != job.worker_name
            or provision.policy_config_verified is not True
        ):
            raise RuntimeError(
                "Refusing transfer without matching worker and verified policy"
            )
        snap = snapshot.payload
        if not isinstance(snap, RepositorySnapshot) or snap.job_id != job.job_id:
            raise RuntimeError("Refusing transfer without job-owned RepositorySnapshot")
        if not verify_snapshot_manifest(
            snap.manifest,
            snap.files,
            expected_repo=job.repo,
            expected_commit_sha=job.resolved_commit_sha,
            expected_stripped_entries=snap.stripped_entries,
        ):
            raise RuntimeError(
                "Refusing transfer: full snapshot manifest verification failed"
            )
        archive = SanitizedArchive(
            repo=snap.repo,
            commit_sha=snap.commit_sha,
            files=dict(snap.files),
            compressed_bytes=snap.compressed_bytes,
            extracted_bytes=snap.extracted_bytes,
            stripped_entries=snap.stripped_entries,
        )
        await asyncio.wait_for(
            self.wheel_manager.upload_verified_wheels(
                client=self.client,
                sprite_name=job.worker_name,
                bundle=self.wheel_bundle,
                policy_verified=True,
            ),
            timeout=self.limits.transfer_timeout_seconds,
        )
        await asyncio.wait_for(
            self.transfer.upload_archive(
                sprite_name=job.worker_name,
                archive=archive,
                policy_verified=True,
            ),
            timeout=self.limits.transfer_timeout_seconds,
        )
        timeout = self.limits.install_timeout_seconds
        code, _, stderr = await asyncio.wait_for(
            self.client.run_command(
                job.worker_name,
                WheelBundleManager.build_offline_install_command(),
                timeout,
                max_stdout_bytes=self.limits.max_stdout_bytes,
                max_stderr_bytes=self.limits.max_stderr_bytes,
            ),
            timeout=timeout,
        )
        if code != 0:
            raise RuntimeError(
                f"Offline worker tool installation failed (exit={code}): {stderr[:300]}"
            )
        code, _, stderr = await asyncio.wait_for(
            self.client.run_command(
                job.worker_name,
                WheelBundleManager.build_offline_verify_command(),
                self.limits.verify_tools_timeout_seconds,
                max_stdout_bytes=self.limits.max_stdout_bytes,
                max_stderr_bytes=self.limits.max_stderr_bytes,
            ),
            timeout=self.limits.verify_tools_timeout_seconds,
        )
        if code != 0:
            raise RuntimeError(
                f"Offline worker tool verification failed (exit={code}): {stderr[:300]}"
            )


class SpriteWorkerCleanup:
    """Destroy worker and confirm it is absent from authoritative Sprite listing."""

    def __init__(
        self,
        client: SpritesClientProtocol,
        store: MemoryStore,
        limits: SandboxLimits | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.limits = limits or SandboxLimits()

    async def cleanup_worker(self, job: Any) -> bool:
        destroy_error: Exception | None = None
        from repomind.sandbox.recovery import RemoteExecutionStatus

        rows = self.store.list_remote_executions(worker_id=job.worker_name)
        safe_states = {
            RemoteExecutionStatus.VERIFIED,
            RemoteExecutionStatus.FAILED,
            RemoteExecutionStatus.CANCELLED,
            RemoteExecutionStatus.CLEANUP_PENDING,
            RemoteExecutionStatus.CLEANED,
        }
        if any(RemoteExecutionStatus(row["status"]) not in safe_states for row in rows):
            # UNKNOWN/EXPIRED/active executions may still own the only remote result copy.
            self.store.release_worker_lock(job.job_id)
            return False
        try:
            for row in rows:
                if row["status"] in {
                    RemoteExecutionStatus.VERIFIED.value,
                    RemoteExecutionStatus.FAILED.value,
                    RemoteExecutionStatus.CANCELLED.value,
                }:
                    self.store.transition_remote_execution(
                        row["execution_id"],
                        RemoteExecutionStatus.CLEANUP_PENDING.value,
                        occurred_at=datetime.now(UTC).isoformat(),
                    )
        except Exception:  # noqa: BLE001 - a failed journal intent must prevent destruction
            # A durable cleanup intent is required before destroying a Worker.
            self.store.release_worker_lock(job.job_id)
            return False
        try:
            await asyncio.wait_for(
                self.client.destroy_sprite(job.worker_name),
                timeout=self.limits.cleanup_timeout_seconds,
            )
        except SpritesClientError as exc:
            destroy_error = exc
        try:
            remaining = await asyncio.wait_for(
                self.client.list_sprites(prefix=job.worker_name),
                timeout=self.limits.cleanup_timeout_seconds,
            )
            absent = not any(item.get("name") == job.worker_name for item in remaining)
            if absent:
                for row in rows:
                    current = self.store.get_remote_execution(row["execution_id"])
                    if current and current["status"] == RemoteExecutionStatus.CLEANUP_PENDING.value:
                        self.store.transition_remote_execution(
                            row["execution_id"],
                            RemoteExecutionStatus.CLEANED.value,
                            occurred_at=datetime.now(UTC).isoformat(),
                        )
            else:
                for row in rows:
                    current = self.store.get_remote_execution(row["execution_id"])
                    if current and current["status"] == RemoteExecutionStatus.CLEANUP_PENDING.value:
                        self.store.transition_remote_execution(
                            row["execution_id"],
                            RemoteExecutionStatus.UNKNOWN.value,
                            occurred_at=datetime.now(UTC).isoformat(),
                            last_error="WORKER_CLEANUP_UNCONFIRMED; worker retained",
                        )
            if not absent and destroy_error is not None:
                raise RuntimeError(
                    "Worker destroy failed and worker remains present"
                ) from destroy_error
            return absent
        finally:
            self.store.release_worker_lock(job.job_id)


def load_verified_worker_bundle(
    *, wheel_dir: str | Path, lock_path: str | Path
) -> WheelBundle:
    """Load exact hash-verified wheels; no network or fallback bundle is permitted."""
    wheel_path = Path(wheel_dir)
    lock_file = Path(lock_path)
    bundle = WheelBundleManager().verify_local_wheels(
        wheel_dir=wheel_path, lock_path=lock_file
    )
    for wheel in bundle.wheels:
        if not _wheel_supports_linux_x86_64_cp313(wheel.filename):
            raise ValueError(
                f"Worker wheel is incompatible with linux-x86_64-cp313: {wheel.filename}"
            )
    manifest_path = wheel_path / "wheel-manifest.json"
    if not manifest_path.is_file():
        raise ValueError("Verified Worker wheel bundle requires wheel-manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Worker wheel manifest is unreadable or malformed") from exc
    expected = {
        "schema_version": 1,
        "target": "linux-x86_64-cp313",
        "lock_sha256": hashlib.sha256(lock_file.read_bytes()).hexdigest(),
        "wheels": [
            {
                "filename": wheel.filename,
                "size_bytes": len(wheel.data),
                "sha256": wheel.sha256,
            }
            for wheel in sorted(
                bundle.wheels, key=lambda item: item.filename.encode("utf-8")
            )
        ],
    }
    if manifest != expected:
        raise ValueError(
            "Worker wheel manifest does not match verified wheel files and lock"
        )
    return bundle


def _wheel_supports_linux_x86_64_cp313(filename: str) -> bool:
    """Accept only universal, CPython 3.13, or older stable-ABI Linux x86_64 wheels."""
    if not filename.endswith(".whl"):
        return False
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return False
    python_tags, abi_tags, platform_tags = parts[-3:]

    compatible_python_abi = any(
        (python_tag == "py3" and abi_tag == "none")
        or (python_tag == "cp313" and abi_tag in {"cp313", "abi3"})
        or (
            python_tag.startswith("cp")
            and abi_tag == "abi3"
            and python_tag[2:].isdigit()
            and int(python_tag[2:]) <= 313
        )
        for python_tag in python_tags.split(".")
        for abi_tag in abi_tags.split(".")
    )

    compatible_platform = any(
        tag == "any"
        or tag == "linux_x86_64"
        or (
            tag.startswith("manylinux")
            and tag.endswith("_x86_64")
        )
        for tag in platform_tags.split(".")
    )
    return compatible_python_abi and compatible_platform


def build_production_pipeline(
    *,
    store: MemoryStore,
    sprites_client: SpritesClientProtocol,
    wheel_bundle: WheelBundle,
    limits: SandboxLimits | None = None,
    report_dir: str | Path = "reports",
    artifact_dir: str | Path | None = None,
    github_client: GitHubConnectorClient | None = None,
    gemini_client: GeminiConnectorClient | None = None,
) -> AnalysisPipelineOrchestrator:
    """Compose existing implementations without creating infrastructure here."""
    limits = limits or SandboxLimits()
    github = github_client or GitHubConnectorClient()
    gemini = gemini_client or GeminiConnectorClient()
    artifacts = (
        Path(artifact_dir) if artifact_dir else Path(store.db_path).parent / "artifacts"
    )
    artifacts.mkdir(parents=True, exist_ok=True)
    remote_journal = RemoteExecutionJournal(store, sprites_client)
    recovery_manager = RemoteExecutionRecoveryManager(
        client=sprites_client,
        store=store,
        artifact_root=artifacts,
    )
    return AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=RepositorySnapshotService(
            store=store,
            provider=GitHubSnapshotProvider(github=github, limits=limits),
            limits=limits,
        ),
        discovery_provider=SnapshotDiscoveryProvider(store=store, gemini=gemini),
        planner=PipelinePlanner(limits=limits),
        worker_provisioner=SpriteWorkerProvisioner(sprites_client, store, limits),
        workspace_transfer=SpriteWorkspaceTransfer(
            client=sprites_client, limits=limits, wheel_bundle=wheel_bundle
        ),
        static_executor=StaticPhaseExecutor(
            client=sprites_client,
            store=store,
            limits=limits,
            artifacts_dir=artifacts,
            remote_journal=remote_journal,
        ),
        test_executor=ControlledTestExecutor(
            client=sprites_client,
            store=store,
            limits=limits,
            artifacts_dir=artifacts,
            remote_journal=remote_journal,
        ),
        evidence_collector=EvidenceCollector(store=store, artifact_roots=[artifacts]),
        synthesizer=GeminiReportSynthesizer(gemini),
        report_renderer=ReportRenderer(report_dir=report_dir),
        cleanup_handler=SpriteWorkerCleanup(sprites_client, store, limits),
        safety_gate=PreExecutionSafetyGate(),
        remote_recovery_manager=recovery_manager,
        limits=limits,
    )


def build_job_intake(
    *, store: MemoryStore, ref_resolver: GitHubConnectorClient | None = None
) -> JobIntakeService:
    """Compose normal job intake around the existing GitHub ref resolver."""
    return JobIntakeService(
        store=store, ref_resolver=ref_resolver or GitHubConnectorClient()
    )


def create_sprites_client() -> SpritesClientProtocol:
    """Create the real control-plane client; fail closed when no token is configured."""
    if not settings.sprites_api_token:
        raise RuntimeError("SPRITES_API_TOKEN is required for full analyze execution")
    from repomind.sandbox.client import SpritesPyAdapter

    return SpritesPyAdapter(settings.sprites_api_token)
