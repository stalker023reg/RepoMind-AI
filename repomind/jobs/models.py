"""Strict typed data models, normalization, and canonical fingerprinting for D6.2 jobs."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from enum import Enum
from typing import Any, TypeVar
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from repomind.sandbox.models import COMMIT_SHA_PATTERN, WORKER_NAME_PATTERN, SandboxLimits

_EnumT = TypeVar("_EnumT", bound=Enum)


def parse_str_enum(enum_cls: type[_EnumT], value: Any) -> _EnumT:
    """Parse an exact enum member or matching str value while rejecting wrong enum families/types."""
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, Enum):
        raise ValueError(f"Expected {enum_cls.__name__}, got {type(value).__name__}")
    if not isinstance(value, str):
        raise ValueError(f"Expected str or {enum_cls.__name__}, got {type(value).__name__}")
    return enum_cls(value)

# Strict GitHub slug regexes per D6.1.4
GITHUB_OWNER_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
SAFE_REF_PATTERN = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")
JOB_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{3,47}$")

RESERVED_REQUEST_KEYS = frozenset({
    "job_id",
    "status",
    "worker_name",
    "resolved_commit_sha",
    "idempotency_key",
})
RESERVED_TASK_CONFIG_KEYS = frozenset({
    "job_id",
    "status",
    "worker_name",
    "resolved_commit_sha",
    "idempotency_key",
    "force",
})
MAX_USER_INSTRUCTIONS_CHARS = 1000


class TaskProfile(str, Enum):
    """Supported deterministic analysis task profiles."""

    FULL_AUDIT = "full_audit"
    SECURITY_AUDIT = "security_audit"
    TEST_ONLY = "test_only"
    STATIC_ANALYSIS = "static_analysis"


class JobStatus(str, Enum):
    """Authoritative AnalysisJob lifecycle states (D6.1.4)."""

    CREATED = "CREATED"
    SNAPSHOTTING = "SNAPSHOTTING"
    DISCOVERING = "DISCOVERING"
    PLANNING = "PLANNING"
    SAFETY_CHECK = "SAFETY_CHECK"
    QUEUED = "QUEUED"
    EXECUTING_STATIC = "EXECUTING_STATIC"
    EXECUTING_TESTS = "EXECUTING_TESTS"
    COLLECTING_EVIDENCE = "COLLECTING_EVIDENCE"
    AI_SYNTHESIS = "AI_SYNTHESIS"
    REPORTING = "REPORTING"

    COMPLETED = "COMPLETED"
    COMPLETED_WITH_WARNINGS = "COMPLETED_WITH_WARNINGS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"

    def is_terminal(self) -> bool:
        """Return True if this state permits no further transitions."""
        return self in TERMINAL_JOB_STATUSES

    def is_active(self) -> bool:
        """Return True if the job is currently in progress (non-terminal)."""
        return self in ACTIVE_JOB_STATUSES

    def is_eligible_completed(self) -> bool:
        """Return True if completed cleanly or with warnings (cache-eligible for force=false)."""
        return self in ELIGIBLE_COMPLETED_JOB_STATUSES


ACTIVE_JOB_STATUSES: frozenset[JobStatus] = frozenset({
    JobStatus.CREATED,
    JobStatus.SNAPSHOTTING,
    JobStatus.DISCOVERING,
    JobStatus.PLANNING,
    JobStatus.SAFETY_CHECK,
    JobStatus.QUEUED,
    JobStatus.EXECUTING_STATIC,
    JobStatus.EXECUTING_TESTS,
    JobStatus.COLLECTING_EVIDENCE,
    JobStatus.AI_SYNTHESIS,
    JobStatus.REPORTING,
})
ELIGIBLE_COMPLETED_JOB_STATUSES: frozenset[JobStatus] = frozenset({
    JobStatus.COMPLETED,
    JobStatus.COMPLETED_WITH_WARNINGS,
})
TERMINAL_JOB_STATUSES: frozenset[JobStatus] = frozenset({
    JobStatus.COMPLETED,
    JobStatus.COMPLETED_WITH_WARNINGS,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
})


class ExecutionStatus(str, Enum):
    """Independent runtime execution state for a planned analyzer/runner."""

    COMPLETED = "COMPLETED"
    TIMED_OUT = "TIMED_OUT"
    CRASHED = "CRASHED"
    UNAVAILABLE = "UNAVAILABLE"
    CANCELLED = "CANCELLED"


class AnalysisOutcome(str, Enum):
    """Domain analysis outcome independent of tool process runtime status."""

    CLEAN = "CLEAN"
    FINDINGS = "FINDINGS"
    NO_TESTS_COLLECTED = "NO_TESTS_COLLECTED"
    INCONCLUSIVE = "INCONCLUSIVE"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    PASS = "PASS"
    FAIL = "FAIL"


class FindingEpistemicStatus(str, Enum):
    """Epistemic classifications permitted strictly in findings / Finding rows."""

    CONFIRMED_FINDING = "CONFIRMED_FINDING"
    POTENTIAL_FINDING = "POTENTIAL_FINDING"
    INFORMATIONAL = "INFORMATIONAL"


class ToolFailureEpistemicStatus(str, Enum):
    """Epistemic classifications permitted strictly in tool_failures / ToolFailure rows."""

    TOOL_FAILURE = "TOOL_FAILURE"
    INCONCLUSIVE = "INCONCLUSIVE"


def _validate_iso_timestamp(value: str, field_name: str = "timestamp") -> str:
    """Require strict non-empty ISO-8601 timestamp with timezone offset."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} is not valid ISO-8601: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field_name} must include timezone info (UTC): {value!r}")
    return value


def validate_and_canonicalize_repo(requested_url: str) -> str:
    """Validate GitHub URL or OWNER/REPO slug and return canonical 'OWNER/REPO'."""
    if not isinstance(requested_url, str) or not requested_url:
        raise ValueError("requested_url must be a non-empty string")
    if any(ch.isspace() for ch in requested_url) or "\x00" in requested_url:
        raise ValueError("requested_url must not contain whitespace or null bytes")
    if "@" in requested_url:
        raise ValueError("Embedded credentials in requested_url are forbidden")

    raw_slug: str
    if "://" in requested_url:
        parsed = urlparse(requested_url)
        if parsed.scheme.lower() != "https":
            raise ValueError("Only HTTPS github.com URLs are permitted")
        if parsed.netloc.lower() != "github.com":
            raise ValueError("Only github.com host is permitted")
        if parsed.port is not None or parsed.username or parsed.password:
            raise ValueError("URLs with ports or credentials are forbidden")
        if parsed.query or parsed.fragment or parsed.params:
            raise ValueError("Query strings, parameters, and fragments are forbidden in repository URLs")
        path = parsed.path.lstrip("/")
        if path.endswith(".git"):
            path = path[:-4]
        raw_slug = path
    else:
        raw_slug = requested_url[:-4] if requested_url.endswith(".git") else requested_url

    parts = raw_slug.split("/")
    if len(parts) != 2:
        raise ValueError(f"Repository must resolve strictly to OWNER/REPO, got: {requested_url!r}")
    owner, repo_name = parts
    if not GITHUB_OWNER_PATTERN.match(owner) or "--" in owner:
        raise ValueError(f"Invalid GitHub owner slug: {owner!r}")
    if repo_name in {".", ".."} or ".." in repo_name or not GITHUB_REPO_PATTERN.match(repo_name):
        raise ValueError(f"Invalid GitHub repository slug: {repo_name!r}")
    return f"{owner}/{repo_name}"


def normalize_user_instructions(value: Any) -> str:
    """Normalize user instructions per D6.1.4 (None -> '', CRLF/CR -> LF, preserve text)."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("user_instructions must be a string or null")
    if "\x00" in value:
        raise ValueError("user_instructions must not contain null bytes")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    for ch in normalized:
        code = ord(ch)
        if code == 127 or (code < 32 and ch not in ("\n", "\t")):
            raise ValueError(f"user_instructions contains forbidden control character: {ch!r}")
    if len(normalized) > MAX_USER_INSTRUCTIONS_CHARS:
        raise ValueError(
            f"user_instructions length {len(normalized)} exceeds limit {MAX_USER_INSTRUCTIONS_CHARS}"
        )
    return normalized


class TaskConfig(BaseModel):
    """Strictly validated task configuration with D6.1.4 approved fields only."""

    model_config = ConfigDict(extra="forbid", strict=True)

    allow_tests: bool = False
    use_ai_discovery: bool = True
    use_ai_synthesis: bool = True
    max_job_timeout_seconds: int = Field(default_factory=lambda: SandboxLimits().job_timeout_seconds)

    @model_validator(mode="before")
    @classmethod
    def _reject_reserved_or_non_dict_input(cls, data: Any) -> Any:
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError("task_config must be a mapping")
        reserved_hits = RESERVED_TASK_CONFIG_KEYS.intersection(data.keys())
        if reserved_hits:
            raise ValueError(f"Reserved keys not allowed in task_config: {sorted(reserved_hits)}")
        return data

    @field_validator("max_job_timeout_seconds")
    @classmethod
    def _validate_timeout_within_sandbox_limits(cls, value: int) -> int:
        ceiling = SandboxLimits().job_timeout_seconds
        if value <= 0 or value > ceiling:
            raise ValueError(
                f"max_job_timeout_seconds must be between 1 and {ceiling}, got {value}"
            )
        return value

    def canonical_dict(self) -> dict[str, Any]:
        """Return materialized defaults ordered canonically for JSON fingerprinting."""
        return {
            "allow_tests": self.allow_tests,
            "max_job_timeout_seconds": self.max_job_timeout_seconds,
            "use_ai_discovery": self.use_ai_discovery,
            "use_ai_synthesis": self.use_ai_synthesis,
        }


class AnalysisJobRequest(BaseModel):
    """User-controlled intake request model (server-generated IDs strictly forbidden)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    requested_url: str
    requested_ref: str = "main"
    task_profile: TaskProfile = TaskProfile.FULL_AUDIT
    user_instructions: str = ""
    task_config: TaskConfig = Field(default_factory=TaskConfig)

    @model_validator(mode="before")
    @classmethod
    def _preprocess_and_reject_reserved(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            raise ValueError("AnalysisJobRequest input must be a mapping")
        reserved_hits = RESERVED_REQUEST_KEYS.intersection(data.keys())
        if reserved_hits:
            raise ValueError(f"Server-reserved keys forbidden in request: {sorted(reserved_hits)}")
        copied = dict(data)
        if "user_instructions" not in copied or copied["user_instructions"] is None:
            copied["user_instructions"] = ""
        if "task_config" not in copied or copied["task_config"] is None:
            copied["task_config"] = {}
        return copied

    @field_validator("task_profile", mode="before")
    @classmethod
    def _validate_task_profile(cls, value: Any) -> TaskProfile:
        return parse_str_enum(TaskProfile, value)

    @field_validator("requested_url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        validate_and_canonicalize_repo(value)
        return value

    @field_validator("requested_ref")
    @classmethod
    def _validate_ref(cls, value: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError("requested_ref must be a non-empty string")
        if any(ch.isspace() for ch in value) or "\x00" in value or ".." in value:
            raise ValueError(f"Invalid requested_ref: {value!r}")
        if value.startswith("/") or value.endswith("/") or value.startswith("-"):
            raise ValueError(f"Invalid requested_ref syntax: {value!r}")
        if not SAFE_REF_PATTERN.match(value):
            raise ValueError(f"Unsupported characters in requested_ref: {value!r}")
        return value

    @field_validator("user_instructions")
    @classmethod
    def _validate_instructions(cls, value: str) -> str:
        return normalize_user_instructions(value)

    @property
    def canonical_repo(self) -> str:
        """Return validated 'OWNER/REPO' slug."""
        return validate_and_canonicalize_repo(self.requested_url)

    def canonical_fingerprint_payload(self, resolved_commit_sha: str) -> dict[str, Any]:
        """Build the unambiguous D6.1.4 JSON fingerprint object."""
        if not isinstance(resolved_commit_sha, str) or not COMMIT_SHA_PATTERN.match(resolved_commit_sha):
            raise ValueError(
                f"resolved_commit_sha must be 40-char lowercase hex SHA, got: {resolved_commit_sha!r}"
            )
        return {
            "repo": self.canonical_repo,
            "resolved_commit_sha": resolved_commit_sha,
            "task_profile": self.task_profile.value,
            "user_instructions": self.user_instructions,
            "task_config": self.task_config.canonical_dict(),
        }

    def canonical_fingerprint_bytes(self, resolved_commit_sha: str) -> bytes:
        """Serialize canonical JSON payload to UTF-8 bytes per D6.1.4 specification."""
        payload = self.canonical_fingerprint_payload(resolved_commit_sha)
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")

    def compute_idempotency_key(self, resolved_commit_sha: str) -> str:
        """Compute lowercase 64-hex SHA-256 fingerprint for atomic duplicate detection."""
        return hashlib.sha256(self.canonical_fingerprint_bytes(resolved_commit_sha)).hexdigest()


class AnalysisJob(BaseModel):
    """Server-generated persisted job identity and lifecycle state record."""

    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: str
    worker_name: str
    repo: str
    requested_ref: str
    resolved_commit_sha: str
    task_profile: TaskProfile
    user_instructions: str = ""
    task_config: TaskConfig = Field(default_factory=TaskConfig)
    idempotency_key: str
    status: JobStatus = JobStatus.CREATED
    snapshot_id: str | None = None
    plan_id: str | None = None
    sandbox_job_id: str | None = None
    static_evidence_frozen: bool = False
    overall_verdict: str | None = None
    policy_config_verified: bool = False
    worker_destroyed: bool = False
    error_code: str | None = None
    error_summary: str | None = None
    created_at: str
    updated_at: str
    started_at: str | None = None
    finished_at: str | None = None

    @field_validator("task_profile", mode="before")
    @classmethod
    def _validate_job_task_profile(cls, value: Any) -> TaskProfile:
        return parse_str_enum(TaskProfile, value)

    @field_validator("status", mode="before")
    @classmethod
    def _validate_job_status(cls, value: Any) -> JobStatus:
        return parse_str_enum(JobStatus, value)

    @field_validator("job_id")
    @classmethod
    def _validate_job_id(cls, value: str) -> str:
        if not JOB_ID_PATTERN.match(value):
            raise ValueError(f"Invalid job_id: {value!r}")
        return value

    @field_validator("worker_name")
    @classmethod
    def _validate_worker_name(cls, value: str) -> str:
        if not WORKER_NAME_PATTERN.match(value) or value.startswith("cs2-intelligence-agent"):
            raise ValueError(f"Invalid worker_name: {value!r}")
        return value

    @field_validator("repo")
    @classmethod
    def _validate_repo_slug(cls, value: str) -> str:
        return validate_and_canonicalize_repo(value)

    @field_validator("resolved_commit_sha")
    @classmethod
    def _validate_commit_sha(cls, value: str) -> str:
        if not COMMIT_SHA_PATTERN.match(value):
            raise ValueError(f"resolved_commit_sha must be 40-char lowercase hex: {value!r}")
        return value

    @field_validator("idempotency_key")
    @classmethod
    def _validate_idem_key(cls, value: str) -> str:
        if not SHA256_HEX_PATTERN.match(value):
            raise ValueError(f"idempotency_key must be 64-char lowercase hex SHA-256: {value!r}")
        return value

    @field_validator("user_instructions")
    @classmethod
    def _validate_job_instructions(cls, value: str) -> str:
        return normalize_user_instructions(value)

    @field_validator("created_at", "updated_at")
    @classmethod
    def _validate_required_timestamps(cls, value: str) -> str:
        return _validate_iso_timestamp(value, "timestamp")

    @field_validator("started_at", "finished_at")
    @classmethod
    def _validate_optional_timestamps(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_iso_timestamp(value, "optional_timestamp")

    @model_validator(mode="after")
    def _validate_worker_matches_job(self) -> AnalysisJob:
        expected = f"repomind-worker-{self.job_id}"
        if self.worker_name != expected:
            raise ValueError(f"worker_name {self.worker_name!r} must equal {expected!r}")
        return self


class AnalysisJobResult(BaseModel):
    """Terminal/summary result descriptor for a pipeline AnalysisJob."""

    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: str
    status: JobStatus
    overall_verdict: str
    report_id: str | None = None
    markdown_path: str | None = None
    json_path: str | None = None
    policy_config_verified: bool = False
    worker_destroyed: bool = False
    error_code: str | None = None
    error_summary: str | None = None
    finished_at: str | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _validate_result_status(cls, value: Any) -> JobStatus:
        return parse_str_enum(JobStatus, value)

    @field_validator("finished_at")
    @classmethod
    def _validate_finished_at(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_iso_timestamp(value, "finished_at")


class IntakeSubmissionResult(BaseModel):
    """Deterministic atomic result returned by JobIntakeService.submit()."""

    model_config = ConfigDict(extra="forbid", strict=True)

    outcome: str  # CREATED | DUPLICATE_IN_FLIGHT | CACHED_COMPLETED
    job: AnalysisJob
    created_new: bool
    cached_result: AnalysisJobResult | None = None

    @field_validator("outcome")
    @classmethod
    def _validate_outcome(cls, value: str) -> str:
        allowed = {"CREATED", "DUPLICATE_IN_FLIGHT", "CACHED_COMPLETED"}
        if value not in allowed:
            raise ValueError(f"outcome must be one of {sorted(allowed)}, got {value!r}")
        return value
