"""Typed pipeline domain models matching D6.1.4 schemas & epistemic boundaries."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from repomind.jobs.models import (
    AnalysisOutcome,
    ExecutionStatus,
    FindingEpistemicStatus,
    TaskProfile,
    ToolFailureEpistemicStatus,
    _validate_iso_timestamp,
    parse_str_enum,
)
from repomind.sandbox.models import COMMIT_SHA_PATTERN


class PlannedToolStep(BaseModel):
    """Allowlisted deterministic analyzer/runner execution step inside AnalysisPlan."""

    model_config = ConfigDict(extra="forbid", strict=True)

    tool_id: str
    category: str
    command: tuple[str, ...]
    config_policy: str | None = None
    requires_static_evidence_frozen: bool = False
    requires_allow_tests_true: bool = False
    output_format: str = "json"
    result_file: str | None = None
    timeout_seconds: int = Field(default=60, ge=1, le=180)
    max_ram_mb: int = Field(default=256, ge=64, le=1024)
    ulimit_v_kb: int = Field(default=262144, ge=65536, le=1048576)

    @field_validator("command", mode="before")
    @classmethod
    def _validate_command_non_empty(cls, value: Any) -> tuple[str, ...]:
        if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
            raise ValueError("PlannedToolStep.command must be a sequence of non-empty strings")
        if not value or any(not isinstance(part, str) or not part or "\x00" in part for part in value):
            raise ValueError("PlannedToolStep.command must contain only non-empty strings")
        return tuple(value)


class SkippedToolEntry(BaseModel):
    """Represents a deliberately disabled phase/tool (e.g. allow_tests=false), never a failure."""

    model_config = ConfigDict(extra="forbid", strict=True)

    tool_id: str
    reason_code: str = "TEST_EXECUTION_DISABLED"
    analysis_outcome: Literal[AnalysisOutcome.NOT_APPLICABLE] = AnalysisOutcome.NOT_APPLICABLE
    counts_as_tool_failure: Literal[False] = False
    explanation: str

    @field_validator("analysis_outcome", mode="before")
    @classmethod
    def _validate_skipped_outcome(cls, value: Any) -> AnalysisOutcome:
        return parse_str_enum(AnalysisOutcome, value)


class UnavailableToolEntry(BaseModel):
    """Represents a catalog tool without an offline bundle, safe configuration, or resource budget."""

    model_config = ConfigDict(extra="forbid", strict=True)

    tool_id: str
    execution_status: Literal[ExecutionStatus.UNAVAILABLE] = ExecutionStatus.UNAVAILABLE
    analysis_outcome: Literal[
        AnalysisOutcome.NOT_APPLICABLE,
        AnalysisOutcome.INCONCLUSIVE,
    ] = AnalysisOutcome.NOT_APPLICABLE
    exit_code: Literal[None] = None
    reason_code: str = "DEFERRED_UNPROVISIONED_TOOLCHAIN"
    explanation: str

    @field_validator("execution_status", mode="before")
    @classmethod
    def _validate_unavail_exec_status(cls, value: Any) -> ExecutionStatus:
        return parse_str_enum(ExecutionStatus, value)

    @field_validator("analysis_outcome", mode="before")
    @classmethod
    def _validate_unavail_outcome(cls, value: Any) -> AnalysisOutcome:
        return parse_str_enum(AnalysisOutcome, value)

    @field_validator("exit_code")
    @classmethod
    def _validate_exit_code_strictly_none(cls, value: Any) -> None:
        if value is not None:
            raise ValueError(f"UnavailableToolEntry.exit_code must be strictly None, got {value!r}")
        return None


class AnalysisPlan(BaseModel):
    """Deterministic Stage 4 analysis plan partitioned into static and conditional test phases."""

    model_config = ConfigDict(extra="forbid", strict=True)

    plan_id: str
    job_id: str
    repo: str
    commit_sha: str
    task_profile: TaskProfile
    allow_tests: bool = False
    detected_profile: str
    worker_toolchain_profile: str = "path_a_python_3_13_offline"
    static_phase_steps: list[PlannedToolStep] = Field(default_factory=list)
    test_phase_steps: list[PlannedToolStep] = Field(default_factory=list)
    skipped_tools: list[SkippedToolEntry] = Field(default_factory=list)
    unavailable_tools: list[UnavailableToolEntry] = Field(default_factory=list)
    created_at: str = ""

    @field_validator("task_profile", mode="before")
    @classmethod
    def _validate_plan_task_profile(cls, value: Any) -> TaskProfile:
        return parse_str_enum(TaskProfile, value)

    @field_validator("commit_sha")
    @classmethod
    def _validate_commit_sha(cls, value: str) -> str:
        if not COMMIT_SHA_PATTERN.match(value):
            raise ValueError(f"commit_sha must be 40-char lowercase hex: {value!r}")
        return value

    @field_validator("created_at")
    @classmethod
    def _validate_created_at(cls, value: str) -> str:
        if value == "":
            return ""
        return _validate_iso_timestamp(value, "created_at")


class SafetyGateDecision(BaseModel):
    """Audit record produced by PreExecutionSafetyGate prior to Sprite creation/upload."""

    model_config = ConfigDict(extra="forbid", strict=True)

    gate_phase: Literal["PRE_CREATE", "PRE_UPLOAD"]
    job_id: str
    worker_name: str
    passed: bool
    checks: dict[str, bool | float | int] = Field(default_factory=dict)
    denial_reasons: list[str] = Field(default_factory=list)
    checked_at: str

    @field_validator("checked_at")
    @classmethod
    def _validate_checked_at(cls, value: str) -> str:
        return _validate_iso_timestamp(value, "checked_at")


class ToolExecution(BaseModel):
    """Operational execution record separating runtime status from analysis outcome."""

    model_config = ConfigDict(extra="forbid", strict=True)

    execution_id: str
    job_id: str
    tool_id: str
    tool_version: str = ""
    phase: Literal["static", "test"]
    execution_status: ExecutionStatus
    analysis_outcome: AnalysisOutcome
    exit_code: int | None = None
    duration_ms: int = Field(default=0, ge=0)
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    artifact_path: str | None = None
    artifact_sha256: str | None = None
    execution_metadata: dict[str, Any] = Field(default_factory=dict)
    started_at: str
    finished_at: str

    @field_validator("execution_status", mode="before")
    @classmethod
    def _validate_exec_status(cls, value: Any) -> ExecutionStatus:
        return parse_str_enum(ExecutionStatus, value)

    @field_validator("analysis_outcome", mode="before")
    @classmethod
    def _validate_analysis_outcome(cls, value: Any) -> AnalysisOutcome:
        return parse_str_enum(AnalysisOutcome, value)

    @field_validator("started_at", "finished_at")
    @classmethod
    def _validate_exec_timestamps(cls, value: str) -> str:
        return _validate_iso_timestamp(value, "execution_timestamp")


class TestExecution(BaseModel):
    """Structured test suite execution record with granular counts and outcomes."""

    model_config = ConfigDict(extra="forbid", strict=True)
    __test__ = False

    test_execution_id: str
    job_id: str
    execution_id: str
    tool_id: str = "python.pytest"
    tool_version: str = ""
    worker_name: str
    resolved_commit_sha: str
    execution_status: ExecutionStatus
    analysis_outcome: AnalysisOutcome
    exit_code: int | None = None
    tests_total: int = Field(default=0, ge=0)
    tests_passed: int = Field(default=0, ge=0)
    tests_failed: int = Field(default=0, ge=0)
    tests_skipped: int = Field(default=0, ge=0)
    tests_errors: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    artifact_path: str | None = None
    artifact_sha256: str | None = None
    resource_limits_applied: dict[str, str] = Field(default_factory=dict)
    test_summary: str = ""
    started_at: str
    finished_at: str

    @field_validator("execution_status", mode="before")
    @classmethod
    def _validate_test_exec_status(cls, value: Any) -> ExecutionStatus:
        return parse_str_enum(ExecutionStatus, value)

    @field_validator("analysis_outcome", mode="before")
    @classmethod
    def _validate_test_analysis_outcome(cls, value: Any) -> AnalysisOutcome:
        return parse_str_enum(AnalysisOutcome, value)

    @field_validator("resolved_commit_sha")
    @classmethod
    def _validate_test_commit_sha(cls, value: str) -> str:
        if not COMMIT_SHA_PATTERN.match(value):
            raise ValueError(f"resolved_commit_sha must be 40-char lowercase hex: {value!r}")
        return value

    @field_validator("started_at", "finished_at")
    @classmethod
    def _validate_test_timestamps(cls, value: str) -> str:
        return _validate_iso_timestamp(value, "test_execution_timestamp")


class StaticFreezeResult(BaseModel):
    """Durable Control-Plane checkpoint proving static evidence set is committed and frozen."""

    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: str
    freeze_succeeded: bool
    static_steps_total: int = Field(ge=0)
    static_steps_recorded: int = Field(ge=0)
    static_findings_count: int = Field(default=0, ge=0)
    static_tool_failures_count: int = Field(default=0, ge=0)
    artifact_sha256_manifest: dict[str, str] = Field(default_factory=dict)
    failure_reason: str | None = None
    frozen_at: str | None = None

    @field_validator("frozen_at")
    @classmethod
    def _validate_frozen_at(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_iso_timestamp(value, "frozen_at")


class EvidenceItem(BaseModel):
    """Verified normalized evidence slice grounded to SanitizedArchive & ToolExecution."""

    model_config = ConfigDict(extra="forbid", strict=True)

    evidence_id: str
    job_id: str
    execution_id: str
    tool_id: str
    file_path: str
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    raw_ref: str
    normalized_excerpt: str = ""
    source_commit_sha: str = ""
    source_artifact_sha256: str = ""
    created_at: str = ""

    @field_validator("created_at")
    @classmethod
    def _validate_evidence_created_at(cls, value: str) -> str:
        if value == "":
            return ""
        return _validate_iso_timestamp(value, "created_at")


class Finding(BaseModel):
    """Code/security/test finding (strictly forbids TOOL_FAILURE and INCONCLUSIVE)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    finding_id: str
    job_id: str
    evidence_id: str
    category: str
    severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]
    confidence: Literal["HIGH", "MEDIUM", "LOW"]
    epistemic_status: FindingEpistemicStatus
    title: str
    description: str
    file_path: str
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    tool_id: str
    tool_version: str = ""
    rule_id: str = ""
    finding_fingerprint: str = ""
    finding_instance_id: str = ""
    source_severity: str = ""
    source_commit_sha: str = ""
    source_artifact_sha256: str = ""
    created_at: str = ""

    @field_validator("epistemic_status", mode="before")
    @classmethod
    def _validate_finding_epistemic(cls, value: Any) -> FindingEpistemicStatus:
        return parse_str_enum(FindingEpistemicStatus, value)

    @field_validator("created_at")
    @classmethod
    def _validate_finding_created_at(cls, value: str) -> str:
        if value == "":
            return ""
        return _validate_iso_timestamp(value, "created_at")

    @field_validator("source_commit_sha")
    @classmethod
    def _validate_finding_commit_sha(cls, value: str) -> str:
        if value and not COMMIT_SHA_PATTERN.fullmatch(value):
            raise ValueError("source_commit_sha must be a 40-character lowercase hex SHA")
        return value

    @field_validator("source_artifact_sha256")
    @classmethod
    def _validate_finding_artifact_sha256(cls, value: str) -> str:
        if value and (
            len(value) != 64 or any(char not in "0123456789abcdef" for char in value)
        ):
            raise ValueError("source_artifact_sha256 must be a 64-character lowercase hex SHA")
        return value

    @field_validator("finding_fingerprint")
    @classmethod
    def _validate_finding_fingerprint(cls, value: str) -> str:
        if value and (
            len(value) != 64 or any(char not in "0123456789abcdef" for char in value)
        ):
            raise ValueError("finding_fingerprint must be a 64-character lowercase hex SHA")
        return value

    @field_validator("finding_instance_id")
    @classmethod
    def _validate_finding_instance_id(cls, value: str) -> str:
        if value and not re.fullmatch(r"fi_[0-9a-f]{32}", value):
            raise ValueError("finding_instance_id must use the fi_ plus 32-hex format")
        return value


class ToolFailure(BaseModel):
    """Separate record for tool crashes, timeouts, unsafe config skips, and missing deps."""

    model_config = ConfigDict(extra="forbid", strict=True)

    failure_id: str
    job_id: str
    execution_id: str
    tool_id: str
    tool_version: str = ""
    phase: Literal["static", "test"]
    execution_status: ExecutionStatus
    analysis_outcome: AnalysisOutcome
    exit_code: int | None = None
    epistemic_status: ToolFailureEpistemicStatus
    duration_ms: int = Field(default=0, ge=0)
    failure_reason: str
    counts_as_clean: Literal[False] = False
    created_at: str = ""

    @field_validator("execution_status", mode="before")
    @classmethod
    def _validate_failure_exec_status(cls, value: Any) -> ExecutionStatus:
        return parse_str_enum(ExecutionStatus, value)

    @field_validator("analysis_outcome", mode="before")
    @classmethod
    def _validate_failure_outcome(cls, value: Any) -> AnalysisOutcome:
        return parse_str_enum(AnalysisOutcome, value)

    @field_validator("epistemic_status", mode="before")
    @classmethod
    def _validate_failure_epistemic(cls, value: Any) -> ToolFailureEpistemicStatus:
        return parse_str_enum(ToolFailureEpistemicStatus, value)

    @field_validator("created_at")
    @classmethod
    def _validate_failure_created_at(cls, value: str) -> str:
        if value == "":
            return ""
        return _validate_iso_timestamp(value, "created_at")


ToolFailureRecord = ToolFailure


class AnalysisReport(BaseModel):
    """Canonical Stage 10 engineering report schema (version 1.3)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    report_id: str
    job_id: str
    schema_version: str = "1.3"
    repo: str
    commit_sha: str
    task_profile: TaskProfile
    allow_tests: bool = False
    overall_verdict: str
    worker_destroyed: bool
    policy_config_verified: bool
    severity_counts: dict[str, int] = Field(default_factory=dict)
    finding_epistemic_counts: dict[str, int] = Field(default_factory=dict)
    tool_failure_counts: dict[str, int] = Field(default_factory=dict)
    tool_executions: list[dict[str, Any]] = Field(default_factory=list)
    tool_failures: list[dict[str, Any]] = Field(default_factory=list)
    skipped_tools: list[dict[str, Any]] = Field(default_factory=list)
    sections: dict[str, str] = Field(default_factory=dict)
    synthesis_model: str = ""
    synthesis_status: str = "NOT_REQUESTED"
    synthesis_finding_coverage: dict[str, int] = Field(default_factory=dict)
    synthesis_usage_metadata: dict[str, int | str] = Field(default_factory=dict)
    remote_recovery_summary: dict[str, Any] = Field(default_factory=dict)
    report_sha256: str = ""
    generated_at: str

    @field_validator("task_profile", mode="before")
    @classmethod
    def _validate_report_task_profile(cls, value: Any) -> TaskProfile:
        return parse_str_enum(TaskProfile, value)

    @field_validator("commit_sha")
    @classmethod
    def _validate_report_commit_sha(cls, value: str) -> str:
        if not COMMIT_SHA_PATTERN.match(value):
            raise ValueError(f"commit_sha must be 40-char lowercase hex: {value!r}")
        return value

    @field_validator("generated_at")
    @classmethod
    def _validate_generated_at(cls, value: str) -> str:
        return _validate_iso_timestamp(value, "generated_at")


EngineeringReport = AnalysisReport
