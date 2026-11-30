"""Typed data models for Stage D Ephemeral Sprite Sandbox."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from repomind.tools.models import ToolPlan

WORKER_NAME_PREFIX = "repomind-worker-"
WORKER_NAME_PATTERN = re.compile(r"^repomind-worker-[a-z0-9][a-z0-9_-]{3,47}$")
COMMIT_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
REPO_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# User-writable paths for uid=1001(sprite) (never relies on root or /opt)
WORKER_WHEELS_DIR = "/home/sprite/.repomind-wheels"
WORKER_TOOLS_VENV = "/home/sprite/.repomind-tools"
WORKER_TOOLS_BIN = "/home/sprite/.repomind-tools/bin"

DENY_ALL_EGRESS_RULES: tuple[dict[str, str], ...] = (
    {"domain": "*", "action": "deny"},
)


class WorkerState(str, Enum):
    """Strict fail-closed lifecycle states for an ephemeral Worker Sprite."""

    PENDING = "PENDING"
    CREATED = "CREATED"
    POLICY_APPLIED = "POLICY_APPLIED"
    POLICY_VERIFIED = "POLICY_VERIFIED"
    TRANSFERRED = "TRANSFERRED"
    EXECUTING = "EXECUTING"
    COLLECTED = "COLLECTED"
    DESTROYING = "DESTROYING"
    DESTROYED = "DESTROYED"
    FAILED = "FAILED"

    def is_terminal(self) -> bool:
        """Return True when the Worker has reached a terminal state."""
        return self in (WorkerState.DESTROYED, WorkerState.FAILED)


@dataclass(frozen=True)
class NetworkPolicyRule:
    """Single Sprites L7 network policy rule."""

    domain: str
    action: str  # "allow" | "deny"

    def to_dict(self) -> dict[str, str]:
        return {"domain": self.domain, "action": self.action}


@dataclass(frozen=True)
class SandboxLimits:
    """Hard security, resource, and output limits for Stage D execution."""

    max_concurrent_workers: int = 1
    job_timeout_seconds: int = 180
    create_timeout_seconds: int = 20
    policy_timeout_seconds: int = 15
    transfer_timeout_seconds: int = 60
    install_timeout_seconds: int = 60
    verify_tools_timeout_seconds: int = 15
    per_tool_timeout_seconds: int = 60
    cleanup_timeout_seconds: int = 15
    max_ram_mb: int = 1024
    max_compressed_bytes: int = 10 * 1024 * 1024
    max_extracted_bytes: int = 50 * 1024 * 1024
    max_files: int = 5000
    max_compression_ratio: float = 20.0
    max_stdout_bytes: int = 256 * 1024
    max_stderr_bytes: int = 128 * 1024
    max_output_bytes: int = 2 * 1024 * 1024
    max_result_json_bytes: int = 2 * 1024 * 1024
    orphan_ttl_seconds: int = 600
    lock_ttl_seconds: int = 300


@dataclass(frozen=True)
class SanitizedArchive:
    """Validated in-memory repository files ready for upload (zero secrets/traversal)."""

    repo: str
    commit_sha: str
    files: dict[str, bytes]
    compressed_bytes: int
    extracted_bytes: int
    stripped_entries: tuple[str, ...] = ()

    @property
    def file_count(self) -> int:
        return len(self.files)


@dataclass(frozen=True)
class SandboxJobRequest:
    """Input contract for executing a Stage B ToolPlan in an isolated Sprite."""

    job_id: str
    repo: str
    commit_sha: str
    tool_plan: ToolPlan
    limits: SandboxLimits = field(default_factory=SandboxLimits)

    def sprite_name(self) -> str:
        """Return validated worker Sprite name never colliding with Control Plane."""
        name = f"{WORKER_NAME_PREFIX}{self.job_id.lower()}"
        if not WORKER_NAME_PATTERN.match(name):
            raise ValueError(f"Invalid worker sprite name: {name}")
        if name.startswith("cs2-intelligence-agent"):
            raise ValueError("Worker sprite name must never match Control Plane prefix")
        return name

    def validate(self) -> None:
        """Validate job parameters and security/resource invariants before provisioning."""
        self.sprite_name()
        if not REPO_NAME_PATTERN.match(self.repo):
            raise ValueError(f"repo must be in OWNER/REPO format, got: {self.repo!r}")
        if not COMMIT_SHA_PATTERN.match(self.commit_sha):
            raise ValueError(f"commit_sha must be an immutable 40-hex SHA, got: {self.commit_sha!r}")
        if self.limits.max_concurrent_workers != 1:
            raise ValueError("Stage D enforces max_concurrent_workers == 1")
        if self.limits.job_timeout_seconds <= 0 or self.limits.per_tool_timeout_seconds <= 0:
            raise ValueError("Sandbox timeouts must be positive integers")
        if self.limits.max_ram_mb < 64:
            raise ValueError("max_ram_mb must be at least 64 MB")
        if self.limits.lock_ttl_seconds <= self.limits.job_timeout_seconds:
            raise ValueError("lock_ttl_seconds must be strictly greater than job_timeout_seconds")


@dataclass(frozen=True)
class WorkerHandle:
    """Metadata handle for an active or completed Worker Sprite."""

    job_id: str
    sprite_name: str
    state: WorkerState
    created_at: str
    policy_verified: bool = False


@dataclass(frozen=True)
class ToolExecutionResult:
    """Result of running a single allowlisted Stage B tool inside the Worker."""

    tool_id: str
    command: list[str]
    exit_code: int
    status: str  # PASSED | FAILED | TIMED_OUT | SKIPPED_RESOURCE_LIMIT | PARSE_ERROR
    duration_ms: int
    stdout: str
    stderr: str
    truncated_stdout: bool = False
    truncated_stderr: bool = False
    truncated_result: bool = False
    parsed_payload: dict[str, Any] | list[Any] | None = None
    evidence_items: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class SandboxResult:
    """Final bounded result of a Stage D Sandbox job."""

    job_id: str
    sprite_name: str
    repo: str
    commit_sha: str
    overall_status: str  # COMPLETED | PARTIAL | TIMED_OUT | POLICY_ABORTED | TRANSFER_ABORTED | FAILED | LOCK_CONTENTION
    worker_destroyed: bool
    policy_verified: bool
    tool_results: list[ToolExecutionResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize SandboxResult to JSON-safe dict."""
        return asdict(self)
