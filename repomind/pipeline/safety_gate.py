"""Fail-closed PreExecutionSafetyGate enforcing D6.1.4 execution, ToolCatalog & SandboxLimits invariants."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from repomind.jobs.models import SHA256_HEX_PATTERN, AnalysisJob
from repomind.pipeline.interfaces import SnapshotOutput
from repomind.pipeline.models import AnalysisPlan, PlannedToolStep, SafetyGateDecision
from repomind.sandbox.models import (
    COMMIT_SHA_PATTERN,
    WORKER_NAME_PATTERN,
    SandboxLimits,
)

if TYPE_CHECKING:
    from repomind.tools.catalog import ToolCatalog
    from repomind.tools.models import ToolDefinition

SHELL_METACHARS = frozenset({";", "|", "&", "`", "$(", ">", "<", "\n", "\r", "\x00"})

# Approved D6.1.4 isolated configuration templates beyond bare ToolDefinition.planned_command_template
HARDENED_MYPY_COMMAND: tuple[str, ...] = (
    "mypy",
    "--config-file",
    "/tmp/.repomind-mypy.ini",
    "--no-incremental",
    "--no-error-summary",
    ".",
)

# Authoritative Stage D hard ceilings (must never be weakened)
HARD_MAX_CONCURRENT_WORKERS = 1
HARD_MIN_RAM_MB = 64
HARD_MAX_RAM_MB = 1024
HARD_MAX_JOB_TIMEOUT_SECONDS = 180
HARD_MAX_PER_TOOL_TIMEOUT_SECONDS = 60
HARD_MAX_CREATE_TIMEOUT_SECONDS = 20
HARD_MAX_POLICY_TIMEOUT_SECONDS = 15
HARD_MAX_TRANSFER_TIMEOUT_SECONDS = 60
HARD_MAX_INSTALL_TIMEOUT_SECONDS = 60
HARD_MAX_VERIFY_TOOLS_TIMEOUT_SECONDS = 15
HARD_MAX_CLEANUP_TIMEOUT_SECONDS = 15
HARD_MAX_COMPRESSED_BYTES = 10 * 1024 * 1024
HARD_MAX_EXTRACTED_BYTES = 50 * 1024 * 1024
HARD_MAX_FILES = 5000
HARD_MAX_COMPRESSION_RATIO = 20.0
HARD_MAX_STDOUT_BYTES = 256 * 1024
HARD_MAX_STDERR_BYTES = 128 * 1024
HARD_MAX_OUTPUT_BYTES = 2 * 1024 * 1024
HARD_MAX_RESULT_JSON_BYTES = 2 * 1024 * 1024


class SafetyGateError(RuntimeError):
    """Raised when PreExecutionSafetyGate denies execution."""


def validate_sandbox_limits(limits: SandboxLimits, *, requested_job_timeout: int) -> list[str]:
    """Validate every SandboxLimits field against approved Stage D hard ceilings."""
    denials: list[str] = []

    if limits.max_concurrent_workers != HARD_MAX_CONCURRENT_WORKERS:
        denials.append(
            f"SandboxLimits.max_concurrent_workers must equal {HARD_MAX_CONCURRENT_WORKERS}, "
            f"got {limits.max_concurrent_workers}"
        )
    if not (HARD_MIN_RAM_MB <= limits.max_ram_mb <= HARD_MAX_RAM_MB):
        denials.append(
            f"SandboxLimits.max_ram_mb must be within [{HARD_MIN_RAM_MB}, {HARD_MAX_RAM_MB}], "
            f"got {limits.max_ram_mb}"
        )
    if not (1 <= limits.job_timeout_seconds <= HARD_MAX_JOB_TIMEOUT_SECONDS):
        denials.append(
            f"SandboxLimits.job_timeout_seconds must be within [1, {HARD_MAX_JOB_TIMEOUT_SECONDS}], "
            f"got {limits.job_timeout_seconds}"
        )
    if limits.job_timeout_seconds < requested_job_timeout:
        denials.append(
            "SandboxLimits.job_timeout_seconds is smaller than task_config.max_job_timeout_seconds"
        )
    if not (
        1 <= limits.per_tool_timeout_seconds <= min(HARD_MAX_PER_TOOL_TIMEOUT_SECONDS, limits.job_timeout_seconds)
    ):
        denials.append(
            f"SandboxLimits.per_tool_timeout_seconds invalid: {limits.per_tool_timeout_seconds}"
        )

    phase_caps = (
        ("create_timeout_seconds", limits.create_timeout_seconds, HARD_MAX_CREATE_TIMEOUT_SECONDS),
        ("policy_timeout_seconds", limits.policy_timeout_seconds, HARD_MAX_POLICY_TIMEOUT_SECONDS),
        ("transfer_timeout_seconds", limits.transfer_timeout_seconds, HARD_MAX_TRANSFER_TIMEOUT_SECONDS),
        ("install_timeout_seconds", limits.install_timeout_seconds, HARD_MAX_INSTALL_TIMEOUT_SECONDS),
        (
            "verify_tools_timeout_seconds",
            limits.verify_tools_timeout_seconds,
            HARD_MAX_VERIFY_TOOLS_TIMEOUT_SECONDS,
        ),
        ("cleanup_timeout_seconds", limits.cleanup_timeout_seconds, HARD_MAX_CLEANUP_TIMEOUT_SECONDS),
    )
    for name, val, cap in phase_caps:
        if not (1 <= val <= cap):
            denials.append(f"SandboxLimits.{name} must be within [1, {cap}], got {val}")

    if limits.lock_ttl_seconds <= limits.job_timeout_seconds:
        denials.append("SandboxLimits.lock_ttl_seconds must exceed job_timeout_seconds")
    if limits.orphan_ttl_seconds <= limits.job_timeout_seconds:
        denials.append("SandboxLimits.orphan_ttl_seconds must exceed job_timeout_seconds")

    if not (1 <= limits.max_compressed_bytes <= HARD_MAX_COMPRESSED_BYTES):
        denials.append(f"SandboxLimits.max_compressed_bytes out of bounds: {limits.max_compressed_bytes}")
    if not (
        limits.max_compressed_bytes <= limits.max_extracted_bytes <= HARD_MAX_EXTRACTED_BYTES
    ):
        denials.append(f"SandboxLimits.max_extracted_bytes out of bounds: {limits.max_extracted_bytes}")
    if not (1 <= limits.max_files <= HARD_MAX_FILES):
        denials.append(f"SandboxLimits.max_files out of bounds: {limits.max_files}")
    if not (1.0 <= limits.max_compression_ratio <= HARD_MAX_COMPRESSION_RATIO):
        denials.append(f"SandboxLimits.max_compression_ratio out of bounds: {limits.max_compression_ratio}")
    if not (1 <= limits.max_stdout_bytes <= HARD_MAX_STDOUT_BYTES):
        denials.append(f"SandboxLimits.max_stdout_bytes out of bounds: {limits.max_stdout_bytes}")
    if not (1 <= limits.max_stderr_bytes <= HARD_MAX_STDERR_BYTES):
        denials.append(f"SandboxLimits.max_stderr_bytes out of bounds: {limits.max_stderr_bytes}")
    if not (1 <= limits.max_output_bytes <= HARD_MAX_OUTPUT_BYTES):
        denials.append(f"SandboxLimits.max_output_bytes out of bounds: {limits.max_output_bytes}")
    if not (1 <= limits.max_result_json_bytes <= HARD_MAX_RESULT_JSON_BYTES):
        denials.append(
            f"SandboxLimits.max_result_json_bytes out of bounds: {limits.max_result_json_bytes}"
        )

    return denials


def _validate_step_against_catalog(
    step: PlannedToolStep,
    *,
    is_test_phase: bool,
    catalog: ToolCatalog,
    limits: SandboxLimits,
) -> list[str]:
    """Strictly validate one PlannedToolStep against the authoritative Stage B ToolCatalog."""
    denials: list[str] = []
    tool_def: ToolDefinition | None = catalog.get(step.tool_id)
    if tool_def is None:
        return [f"Tool {step.tool_id!r} is not registered in ToolCatalog"]

    if step.category != tool_def.category:
        denials.append(
            f"Tool {step.tool_id!r} category {step.category!r} mismatches catalog category "
            f"{tool_def.category!r}"
        )
    if is_test_phase and step.category != "test_runner":
        denials.append(f"Non-test tool {step.tool_id!r} forbidden in test_phase_steps")
    if not is_test_phase and step.category == "test_runner":
        denials.append(f"test_runner {step.tool_id!r} forbidden in static_phase_steps")

    for token in step.command:
        if any(meta in token for meta in SHELL_METACHARS):
            denials.append(
                f"Disallowed shell metacharacter in command token for {step.tool_id!r}"
            )

    expected_exec = tool_def.version_strategy.executable
    if step.command[0] != expected_exec or step.command[0] != tool_def.planned_command_template[0]:
        denials.append(
            f"Executable {step.command[0]!r} does not match ToolCatalog executable "
            f"{expected_exec!r} for {step.tool_id!r}"
        )

    allowed_commands: tuple[tuple[str, ...], ...]
    if step.tool_id == "python.mypy":
        # Per D6.1.4 Section 4.1: mypy MUST use hardened RepoMind config without repo plugins
        if step.config_policy != "REPOMIND_CONTROLLED_NO_PLUGINS":
            denials.append("python.mypy requires config_policy='REPOMIND_CONTROLLED_NO_PLUGINS'")
        allowed_commands = (HARDENED_MYPY_COMMAND,)
    else:
        allowed_commands = (tool_def.planned_command_template,)

    if step.command not in allowed_commands:
        denials.append(
            f"Command args {step.command!r} do not match approved ToolCatalog command "
            f"for {step.tool_id!r}"
        )

    if step.max_ram_mb > limits.max_ram_mb or step.ulimit_v_kb != step.max_ram_mb * 1024:
        denials.append(
            f"Step {step.tool_id!r} memory cap ({step.max_ram_mb} MB / {step.ulimit_v_kb} KB) "
            f"exceeds or mismatches SandboxLimits ({limits.max_ram_mb} MB)"
        )
    if step.timeout_seconds > limits.per_tool_timeout_seconds:
        denials.append(
            f"Step {step.tool_id!r} timeout {step.timeout_seconds}s exceeds per_tool ceiling "
            f"{limits.per_tool_timeout_seconds}s"
        )

    return denials


class PreExecutionSafetyGate:
    """Enforces fail-closed security invariants prior to Sprite creation and code upload."""

    def __init__(self, *, catalog: ToolCatalog | None = None) -> None:
        if catalog is None:
            if "repomind.tools" not in sys.modules:
                # Initialize discovery before tools to respect pre-existing Stage A/B import order.
                import repomind.discovery.engine  # noqa: F401
            from repomind.tools.catalog import ToolCatalog

            catalog = ToolCatalog()
        self.catalog = catalog

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(UTC).isoformat()

    def verify_pre_create(
        self,
        *,
        job: AnalysisJob,
        snapshot: SnapshotOutput,
        plan: AnalysisPlan,
        limits: SandboxLimits,
    ) -> SafetyGateDecision:
        """Validate commit SHA, snapshot hash, consent, SandboxLimits, and ToolCatalog commands."""
        denials: list[str] = []

        commit_ok = bool(COMMIT_SHA_PATTERN.match(job.resolved_commit_sha))
        if not commit_ok:
            denials.append("resolved_commit_sha is missing or not a 40-hex SHA")

        snapshot_ok = bool(
            snapshot.snapshot_id and SHA256_HEX_PATTERN.match(snapshot.snapshot_sha256)
        )
        if not snapshot_ok:
            denials.append("snapshot_sha256 is missing or invalid")
        payload_obj = getattr(snapshot, "payload", None)
        if payload_obj is not None and hasattr(payload_obj, "job_id"):
            if payload_obj.job_id != job.job_id:
                snapshot_ok = False
                denials.append(
                    f"Snapshot payload job_id {payload_obj.job_id!r} != current job_id {job.job_id!r}"
                )

        expected_worker = f"repomind-worker-{job.job_id}"
        worker_name_ok = (
            job.worker_name == expected_worker
            and bool(WORKER_NAME_PATTERN.match(job.worker_name))
            and not job.worker_name.startswith("cs2-intelligence-agent")
        )
        if not worker_name_ok:
            denials.append(f"Invalid worker_name {job.worker_name!r}")

        limit_denials = validate_sandbox_limits(
            limits, requested_job_timeout=job.task_config.max_job_timeout_seconds
        )
        limits_ok = len(limit_denials) == 0
        denials.extend(limit_denials)

        plan_binding_ok = (
            plan.job_id == job.job_id
            and plan.commit_sha == job.resolved_commit_sha
            and plan.repo == job.repo
        )
        if not plan_binding_ok:
            denials.append("AnalysisPlan identity does not match pinned AnalysisJob")

        consent_ok = True
        if not job.task_config.allow_tests and plan.test_phase_steps:
            consent_ok = False
            denials.append("test_phase_steps present while task_config.allow_tests=False")
        if plan.allow_tests != job.task_config.allow_tests:
            consent_ok = False
            denials.append("AnalysisPlan.allow_tests diverges from AnalysisJob.task_config.allow_tests")

        test_guards_ok = True
        for step in plan.test_phase_steps:
            if not step.requires_static_evidence_frozen or not step.requires_allow_tests_true:
                test_guards_ok = False
                denials.append(
                    f"Test step {step.tool_id!r} missing freeze or explicit consent guard"
                )

        catalog_denials: list[str] = []
        for step in plan.static_phase_steps:
            catalog_denials.extend(
                _validate_step_against_catalog(
                    step, is_test_phase=False, catalog=self.catalog, limits=limits
                )
            )
        for step in plan.test_phase_steps:
            catalog_denials.extend(
                _validate_step_against_catalog(
                    step, is_test_phase=True, catalog=self.catalog, limits=limits
                )
            )
        commands_ok = len(catalog_denials) == 0
        denials.extend(catalog_denials)

        checks: dict[str, bool | float | int] = {
            "commit_sha_pinned": commit_ok,
            "snapshot_hash_valid": snapshot_ok,
            "worker_name_isolated": worker_name_ok,
            "sandbox_limits_valid": limits_ok,
            "plan_identity_matched": plan_binding_ok,
            "allow_tests_consent_enforced": consent_ok,
            "test_freeze_guards_present": test_guards_ok,
            "allowlist_catalog_commands_only": commands_ok,
        }
        return SafetyGateDecision(
            gate_phase="PRE_CREATE",
            job_id=job.job_id,
            worker_name=job.worker_name,
            passed=len(denials) == 0,
            checks=checks,
            denial_reasons=denials,
            checked_at=self._utc_now(),
        )

    def verify_pre_upload(
        self,
        *,
        job: AnalysisJob,
        current_worker_name: str | None,
        policy_config_verified: bool,
        orphan_count: int = 0,
    ) -> SafetyGateDecision:
        """Fail-closed barrier verifying policy readback, 0 orphans, and Worker->Job match."""
        denials: list[str] = []

        policy_ok = policy_config_verified is True
        if not policy_ok:
            denials.append("policy_config_verified is not confirmed True; upload denied")

        orphans_ok = (
            isinstance(orphan_count, int)
            and not isinstance(orphan_count, bool)
            and orphan_count == 0
        )
        if not orphans_ok:
            denials.append(f"Pre-existing orphan workers must be 0, got {orphan_count!r}")

        worker_matches_job = (
            isinstance(current_worker_name, str)
            and current_worker_name == job.worker_name
            and bool(WORKER_NAME_PATTERN.match(current_worker_name))
            and not current_worker_name.startswith("cs2-intelligence-agent")
        )
        if not worker_matches_job:
            denials.append(
                f"Worker mismatch: current_worker_name={current_worker_name!r}, "
                f"expected={job.worker_name!r}"
            )

        return SafetyGateDecision(
            gate_phase="PRE_UPLOAD",
            job_id=job.job_id,
            worker_name=job.worker_name,
            passed=len(denials) == 0,
            checks={
                "policy_config_verified": policy_ok,
                "orphan_workers_zero": orphans_ok,
                "worker_matches_job": worker_matches_job,
            },
            denial_reasons=denials,
            checked_at=self._utc_now(),
        )
