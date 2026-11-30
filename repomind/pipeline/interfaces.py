"""Component protocols and stage handoff DTOs for extensible pipeline stages (D6.2.1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from repomind.jobs.models import AnalysisJob
from repomind.pipeline.models import (
    AnalysisPlan,
    AnalysisReport,
    SafetyGateDecision,
    StaticFreezeResult,
    TestExecution,
    ToolExecution,
)
from repomind.sandbox.models import SandboxLimits


class CancellationToken:
    """Thread/async-safe cooperative cancellation flag inspected between pipeline steps."""

    def __init__(self) -> None:
        self._cancelled = False

    def cancel(self) -> None:
        """Signal cooperative cancellation for the active job."""
        self._cancelled = True

    @property
    def is_cancelled(self) -> bool:
        """Return True once cancel() has been requested."""
        return self._cancelled


@dataclass(frozen=True)
class SnapshotOutput:
    """Typed output produced by SnapshotBuilderProtocol (implemented in D6.3)."""

    snapshot_id: str
    snapshot_sha256: str
    payload: Any = None


@dataclass(frozen=True)
class WorkerProvisionOutput:
    """Result of ephemeral Worker provisioning and external deny-all policy readback."""

    worker_name: str
    policy_config_verified: bool
    orphan_count: int = 0
    sandbox_job_id: str | None = None
    payload: Any = None


@dataclass(frozen=True)
class StaticPhaseOutput:
    """Typed output produced by StaticExecutorProtocol (implemented in D6.5)."""

    freeze_result: StaticFreezeResult
    executions: list[ToolExecution] = field(default_factory=list)
    payload: Any = None


@dataclass(frozen=True)
class TestPhaseOutput:
    """Typed output produced by TestExecutorProtocol (implemented in D6.6)."""

    __test__ = False

    executions: list[ToolExecution] = field(default_factory=list)
    test_executions: list[TestExecution] = field(default_factory=list)
    has_inconclusive_or_failed_runner: bool = False
    payload: Any = None


@dataclass(frozen=True)
class EvidenceCollectionOutput:
    """Typed output produced by EvidenceCollectorProtocol (implemented in D6.7)."""

    has_warnings: bool = False
    warnings: list[str] = field(default_factory=list)
    payload: Any = None


@runtime_checkable
class RefResolverProtocol(Protocol):
    """Resolves a mutable Git ref into an immutable 40-hex commit SHA."""

    async def resolve_commit_sha(self, repo: str, requested_ref: str) -> str: ...


@runtime_checkable
class SnapshotBuilderProtocol(Protocol):
    """Builds and sanitizes an immutable repository snapshot for Stage 2."""

    async def build_snapshot(self, job: AnalysisJob) -> SnapshotOutput: ...


@runtime_checkable
class DiscoveryProviderProtocol(Protocol):
    """Runs or wraps Stage A ProjectDiscoveryEngine pinned to resolved_commit_sha."""

    async def discover(self, job: AnalysisJob, snapshot: SnapshotOutput) -> Any: ...


@runtime_checkable
class AnalysisPlannerProtocol(Protocol):
    """Generates a deterministic AnalysisPlan honoring task_config.allow_tests."""

    async def plan(
        self,
        job: AnalysisJob,
        discovery: Any,
        snapshot: SnapshotOutput,
    ) -> AnalysisPlan: ...


@runtime_checkable
class SafetyGateProtocol(Protocol):
    """Fail-closed PreExecutionSafetyGate enforced before Sprite creation and upload."""

    def verify_pre_create(
        self,
        *,
        job: AnalysisJob,
        snapshot: SnapshotOutput,
        plan: AnalysisPlan,
        limits: SandboxLimits,
    ) -> SafetyGateDecision: ...

    def verify_pre_upload(
        self,
        *,
        job: AnalysisJob,
        current_worker_name: str | None,
        policy_config_verified: bool,
        orphan_count: int = 0,
    ) -> SafetyGateDecision: ...


@runtime_checkable
class WorkerProvisionerProtocol(Protocol):
    """Creates ephemeral Worker Sprite and applies + reads back deny-all policy."""

    async def create_and_apply_policy(
        self, job: AnalysisJob
    ) -> WorkerProvisionOutput: ...


@runtime_checkable
class WorkspaceTransferProtocol(Protocol):
    """Installs offline Path A tools and uploads sanitized snapshot ONLY after pre-upload gate."""

    async def install_and_upload(
        self,
        job: AnalysisJob,
        plan: AnalysisPlan,
        snapshot: SnapshotOutput,
        provision: WorkerProvisionOutput,
    ) -> None: ...


@runtime_checkable
class StaticExecutorProtocol(Protocol):
    """Executes static analyzers and commits the durable static-evidence freeze."""

    async def execute_static_and_freeze(
        self,
        job: AnalysisJob,
        plan: AnalysisPlan,
        snapshot: SnapshotOutput,
        cancellation_token: CancellationToken | None = None,
    ) -> StaticPhaseOutput: ...


@runtime_checkable
class TestExecutorProtocol(Protocol):
    """Executes allowlisted test_runner strictly after consent & static freeze."""

    async def execute_tests(
        self,
        job: AnalysisJob,
        plan: AnalysisPlan,
        freeze_result: StaticFreezeResult,
        *,
        snapshot: SnapshotOutput | None = None,
        cancellation_token: CancellationToken | None = None,
    ) -> TestPhaseOutput: ...


@runtime_checkable
class EvidenceCollectorProtocol(Protocol):
    """Normalizes Stage 8 findings, tool failures, and evidence provenance."""

    async def collect_and_normalize(
        self,
        job: AnalysisJob,
        static_output: StaticPhaseOutput,
        test_output: TestPhaseOutput | None,
        snapshot: SnapshotOutput | None = None,
        plan: AnalysisPlan | None = None,
    ) -> EvidenceCollectionOutput: ...


@runtime_checkable
class SynthesisProviderProtocol(Protocol):
    """Synthesizes validated Stage 8 evidence into grounded Stage 9 insights."""

    async def synthesize(
        self,
        job: AnalysisJob,
        evidence: EvidenceCollectionOutput,
    ) -> dict[str, Any] | None: ...


@runtime_checkable
class ReportRendererProtocol(Protocol):
    """Renders final Stage 10 JSON/Markdown AnalysisReport."""

    async def render(
        self,
        job: AnalysisJob,
        evidence: EvidenceCollectionOutput,
        synthesis: dict[str, Any] | None,
        *,
        overall_verdict: str,
        worker_destroyed: bool,
        policy_config_verified: bool,
    ) -> tuple[AnalysisReport, str, str]:
        """Return (AnalysisReport, markdown_path, json_path)."""
        ...


@runtime_checkable
class WorkerCleanupProtocol(Protocol):
    """Destroys ephemeral Worker resources and verifies absence."""

    async def cleanup_worker(self, job: AnalysisJob) -> bool: ...
