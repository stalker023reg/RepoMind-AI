"""Stage D6.4 — Deterministic Analysis Planner for RepoMind AI.

Transforms validated Stage A ``ProjectDiscoveryResult``, ``AnalysisJob``, sanitized
``RepositorySnapshot`` files, offline Path A Worker capabilities, ``ToolManager`` /
``ToolCatalog``, and ``SandboxLimits`` into a byte-deterministic ``AnalysisPlan``.

This module is strictly planning-only: zero subprocess execution, zero Worker
provisioning, zero package installation, zero network I/O, and zero repository code
execution.
"""

from __future__ import annotations

import configparser
from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import PurePosixPath
import re
import tomllib
from typing import Any, ClassVar, Mapping

from repomind.discovery.models import ProjectDiscoveryResult
from repomind.jobs.models import (
    SHA256_HEX_PATTERN,
    AnalysisJob,
    AnalysisOutcome,
    ExecutionStatus,
)
from repomind.pipeline.interfaces import SnapshotOutput
from repomind.pipeline.models import (
    AnalysisPlan,
    PlannedToolStep,
    SkippedToolEntry,
    UnavailableToolEntry,
)
from repomind.pipeline.safety_gate import (
    HARDENED_MYPY_COMMAND,
    validate_sandbox_limits,
)
from repomind.sandbox.models import (
    COMMIT_SHA_PATTERN,
    SandboxLimits,
)
from repomind.snapshots.manifest import verify_snapshot_manifest
from repomind.snapshots.models import RepositorySnapshot
from repomind.tools.catalog import ToolCatalog
from repomind.tools.manager import ToolManager, sanitize_untrusted_text
from repomind.tools.models import PlannedToolEntry, ToolDefinition

PLANNER_VERSION = "d6.4-v1"
PATH_A_WORKER_PROFILE = "path_a_python_3_13_offline"

# Control Plane & Worker hard safety ceilings (D6.1.4 / D6.4 Section 8)
CONTROL_PLANE_MAX_JOB_TIMEOUT_SECONDS = 180
WORKER_MAX_RAM_MB = 1024
WORKER_MAX_ULIMIT_V_KB = 1_048_576  # 1024 MB in KiB (ulimit -v 1048576)
WORKER_MAX_PROCESSES = 64  # ulimit -u 64
WORKER_MAX_TOOL_TIMEOUT_SECONDS = 60  # timeout --kill-after=5s 60
WORKER_KILL_AFTER_SECONDS = 5
MIN_STEP_RAM_MB = 64

_SHELL_METACHARS_RE = re.compile(r"[;|&$`><\n\r\x00]")
_INI_MYPY_CONFIG_BASENAMES: frozenset[str] = frozenset({"mypy.ini", ".mypy.ini"})
_INI_SHARED_CONFIG_BASENAMES: frozenset[str] = frozenset({"setup.cfg", "tox.ini"})
_TOML_CONFIG_BASENAMES: frozenset[str] = frozenset({"pyproject.toml", "mypy.toml", ".mypy.toml"})
_UNSAFE_MYPY_OPTIONS: frozenset[str] = frozenset({"plugins", "plugin", "python_executable"})


class PlannerError(ValueError):
    """Fail-closed planning error with machine-readable error_code."""

    def __init__(self, message: str, *, error_code: str = "PLANNING_FAILED") -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class WorkerProfileCapabilities:
    """Explicit offline toolchain capabilities provisioned inside an ephemeral Worker."""

    profile_id: str
    python_version: str
    os_name: str
    supported_tool_ids: frozenset[str]
    binary_paths: Mapping[str, str]
    result_files: Mapping[str, str] = field(default_factory=dict)
    max_ram_mb: int = WORKER_MAX_RAM_MB
    max_processes: int = WORKER_MAX_PROCESSES
    max_tool_timeout_seconds: int = WORKER_MAX_TOOL_TIMEOUT_SECONDS
    kill_after_seconds: int = WORKER_KILL_AFTER_SECONDS


PATH_A_CAPABILITIES = WorkerProfileCapabilities(
    profile_id=PATH_A_WORKER_PROFILE,
    python_version="3.13",
    os_name="linux",
    supported_tool_ids=frozenset({
        "python.ruff",
        "python.bandit",
        "python.mypy",
        "python.pytest",
    }),
    binary_paths={
        "ruff": "/home/sprite/.repomind-tools/bin/ruff",
        "bandit": "/home/sprite/.repomind-tools/bin/bandit",
        "mypy": "/home/sprite/.repomind-tools/bin/mypy",
        "pytest": "/home/sprite/.repomind-tools/bin/pytest",
    },
    result_files={
        "python.ruff": "/workspace/results/python_ruff.json",
        "python.bandit": "/workspace/results/python_bandit.json",
    },
)


@dataclass(frozen=True)
class MypyConfigInspection:
    """Result of static, zero-execution inspection of repository Mypy configuration."""

    safe: bool
    reason: str
    inspected_files: tuple[str, ...] = ()
    unsafe_files: tuple[str, ...] = ()


def _canonical_json_bytes(payload: Any) -> bytes:
    """Serialize payload canonically as sorted compact UTF-8 JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _has_nonempty_directive_value(value: Any) -> bool:
    """Return True if a TOML/INI directive value is non-empty or malformed."""
    if value is None:
        return True
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set)):
        if len(value) == 0:
            return False
        # Even blank string entries inside lists indicate suspicious/malformed config.
        return any(not isinstance(item, str) or bool(item.strip()) or item == "" for item in value)
    if isinstance(value, dict):
        return len(value) > 0
    return True


def _scan_toml_mypy_table(node: Any, *, file_path: str, prefix: str = "tool.mypy") -> str | None:
    """Recursively inspect [tool.mypy] structures for plugin or executable overrides."""
    if isinstance(node, dict):
        for raw_key, val in sorted(node.items(), key=lambda kv: str(kv[0])):
            key_str = str(raw_key).strip().lower()
            if key_str in _UNSAFE_MYPY_OPTIONS:
                if _has_nonempty_directive_value(val):
                    return (
                        f"Disallowed mypy directive '{prefix}.{key_str}' detected in '{file_path}'."
                    )
                continue
            if isinstance(val, (dict, list)):
                nested = _scan_toml_mypy_table(val, file_path=file_path, prefix=f"{prefix}.{key_str}")
                if nested is not None:
                    return nested
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            if isinstance(item, (dict, list)):
                nested = _scan_toml_mypy_table(item, file_path=file_path, prefix=f"{prefix}[{idx}]")
                if nested is not None:
                    return nested
    return None


def _is_mypy_ini_section(section_name: str, *, allow_all_sections: bool) -> bool:
    """Determine whether an INI section governs mypy settings."""
    if allow_all_sections:
        return True
    normalized = section_name.strip().lower()
    return (
        normalized == "mypy"
        or normalized.startswith("mypy-")
        or normalized.startswith("mypy:")
        or normalized.startswith("mypy.")
    )


def _inspect_ini_mypy_file(file_path: str, raw_bytes: bytes, *, is_dedicated_mypy_ini: bool) -> str | None:
    """Parse INI bytes safely with interpolation disabled; return failure reason or None if safe."""
    try:
        text = raw_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return f"Unable to decode '{file_path}' as valid UTF-8 for mypy safety verification."

    parser = configparser.ConfigParser(interpolation=None, allow_no_value=True)
    try:
        parser.read_string(text, source=file_path)
    except configparser.Error as exc:
        return f"Unable to safely parse INI config '{file_path}': {type(exc).__name__}."

    for section in parser.sections():
        if not _is_mypy_ini_section(section, allow_all_sections=is_dedicated_mypy_ini):
            continue
        for option, value in parser.items(section):
            if option.strip().lower() in _UNSAFE_MYPY_OPTIONS:
                if value is None or value.strip():
                    return (
                        f"Disallowed mypy directive '{option}' in section [{section}] of '{file_path}'."
                    )

    # Check DEFAULT section too in case a dedicated mypy.ini places plugins under [DEFAULT]
    if is_dedicated_mypy_ini:
        for option, value in parser.defaults().items():
            if option.strip().lower() in _UNSAFE_MYPY_OPTIONS:
                if value is None or value.strip():
                    return (
                        f"Disallowed mypy directive '{option}' in [DEFAULT] section of '{file_path}'."
                    )
    return None


def _inspect_toml_mypy_file(file_path: str, raw_bytes: bytes) -> str | None:
    """Parse TOML bytes safely using stdlib tomllib; return failure reason or None if safe."""
    try:
        text = raw_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return f"Unable to decode '{file_path}' as valid UTF-8 for mypy safety verification."

    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return f"Unable to safely parse TOML config '{file_path}': {exc}."

    if not isinstance(parsed, dict):
        return f"Unexpected TOML root type in '{file_path}'."

    tool_table = parsed.get("tool")
    if tool_table is None:
        return None
    if not isinstance(tool_table, dict):
        return f"Malformed [tool] table in '{file_path}'."

    mypy_table = tool_table.get("mypy")
    if mypy_table is None:
        return None
    if not isinstance(mypy_table, dict):
        return f"Malformed [tool.mypy] table in '{file_path}'; cannot verify plugin safety."

    return _scan_toml_mypy_table(mypy_table, file_path=file_path)


def inspect_mypy_configurations(
    snapshot_files: Mapping[str, bytes] | None,
    *,
    extra_paths: tuple[str, ...] = (),
) -> MypyConfigInspection:
    """Statically inspect sanitized snapshot configuration files for mypy plugin directives.

    Fail-closed: returns ``safe=False`` whenever snapshot files are missing, unreadable,
    malformed, or contain non-empty plugin/executable directives.
    """
    if snapshot_files is None:
        return MypyConfigInspection(
            safe=False,
            reason=(
                "Snapshot file contents unavailable; mypy configuration cannot be verified "
                "safe against repository plugins (fail-closed)."
            ),
        )

    extra_normalized = {p.strip().lower() for p in extra_paths if p.strip()}
    sorted_paths = sorted(snapshot_files.keys(), key=lambda p: p.encode("utf-8"))
    inspected: list[str] = []
    unsafe: list[str] = []
    reasons: list[str] = []

    for rel_path in sorted_paths:
        basename = PurePosixPath(rel_path).name.lower()
        norm_path = rel_path.strip().lower()
        is_ini_mypy = basename in _INI_MYPY_CONFIG_BASENAMES
        is_ini_shared = basename in _INI_SHARED_CONFIG_BASENAMES
        is_toml = basename in _TOML_CONFIG_BASENAMES
        is_extra = norm_path in extra_normalized

        if not (is_ini_mypy or is_ini_shared or is_toml or is_extra):
            continue

        raw_bytes = snapshot_files[rel_path]
        if not isinstance(raw_bytes, (bytes, bytearray)):
            unsafe.append(rel_path)
            reasons.append(f"Config '{rel_path}' is not readable binary bytes.")
            continue

        inspected.append(rel_path)
        if is_toml:
            err = _inspect_toml_mypy_file(rel_path, bytes(raw_bytes))
        else:
            err = _inspect_ini_mypy_file(
                rel_path,
                bytes(raw_bytes),
                is_dedicated_mypy_ini=(is_ini_mypy or is_extra),
            )
        if err is not None:
            unsafe.append(rel_path)
            reasons.append(err)

    if unsafe:
        return MypyConfigInspection(
            safe=False,
            reason="; ".join(reasons),
            inspected_files=tuple(inspected),
            unsafe_files=tuple(unsafe),
        )

    return MypyConfigInspection(
        safe=True,
        reason=(
            "Mypy configuration verified free of plugin directives; hardened isolated "
            "RepoMind config policy applies."
        ),
        inspected_files=tuple(inspected),
        unsafe_files=(),
    )


def _canonical_discovery_signature(discovery: ProjectDiscoveryResult) -> dict[str, Any]:
    """Extract a clock-free, order-independent canonical representation of Discovery."""
    languages = [
        {
            "extensions": sorted(lang.extensions),
            "file_count": int(lang.file_count),
            "name": str(lang.name),
            "share_percent": float(lang.share_percent),
        }
        for lang in sorted(
            discovery.languages,
            key=lambda lang: (str(lang.name), -float(lang.share_percent), -int(lang.file_count)),
        )
    ]
    dependencies = sorted(
        (
            {
                "ecosystem": str(dep.ecosystem),
                "group": str(dep.group),
                "name": str(dep.name),
                "source_file": str(dep.source_file),
                "specifier": str(dep.specifier),
            }
            for dep in discovery.dependencies
        ),
        key=lambda item: (
            item["ecosystem"],
            item["name"],
            item["source_file"],
            item["specifier"],
            item["group"],
        ),
    )
    frameworks = sorted(
        (
            {
                "category": str(fw.category),
                "confidence": str(fw.confidence),
                "evidence": str(fw.evidence),
                "name": str(fw.name),
            }
            for fw in discovery.frameworks
        ),
        key=lambda item: (item["category"], item["name"], item["confidence"], item["evidence"]),
    )
    test_frameworks = sorted(
        (
            {
                "category": str(tf.category),
                "confidence": str(tf.confidence),
                "evidence": str(tf.evidence),
                "name": str(tf.name),
            }
            for tf in discovery.test_frameworks
        ),
        key=lambda item: (item["category"], item["name"], item["confidence"], item["evidence"]),
    )
    ci_configs = sorted(
        (
            {
                "file_path": str(ci.file_path),
                "provider": str(ci.provider),
                "summary": str(ci.summary),
            }
            for ci in discovery.ci_configs
        ),
        key=lambda item: (item["provider"], item["file_path"], item["summary"]),
    )
    entry_points = sorted(
        (
            {
                "evidence": str(ep.evidence),
                "kind": str(ep.kind),
                "path": str(ep.path),
            }
            for ep in discovery.entry_points
        ),
        key=lambda item: (item["kind"], item["path"], item["evidence"]),
    )
    arch = None
    if discovery.architecture is not None:
        arch = {
            "has_ci": bool(discovery.architecture.has_ci),
            "has_docker": bool(discovery.architecture.has_docker),
            "has_tests": bool(discovery.architecture.has_tests),
            "layout_type": str(discovery.architecture.layout_type),
            "recommended_profile": str(discovery.architecture.recommended_profile),
            "top_level_modules": {
                str(k): int(v) for k, v in sorted(discovery.architecture.top_level_modules.items())
            },
        }
    return {
        "architecture": arch,
        "branch": str(discovery.branch),
        "ci_configs": ci_configs,
        "commit_sha": str(discovery.commit_sha),
        "dependencies": dependencies,
        "entry_points": entry_points,
        "frameworks": frameworks,
        "inspected_manifests": sorted(str(m) for m in discovery.inspected_manifests),
        "languages": languages,
        "repo": str(discovery.repo),
        "test_frameworks": test_frameworks,
        "total_files": int(discovery.total_files),
    }


def _extract_verified_snapshot_files(
    snapshot: SnapshotOutput | None,
    *,
    job: AnalysisJob,
) -> dict[str, bytes]:
    """Validate SnapshotOutput identity/integrity and return verified file bytes.

    Strictly accepts only an approved, validated RepositorySnapshot payload from Stage D6.3.
    Raw mappings, unverified archives, missing payloads, or mismatched digest/repo/commit SHA
    records immediately raise PlannerError (fail-closed).
    """
    if snapshot is None:
        raise PlannerError(
            "PipelinePlanner requires a valid SnapshotOutput bound to the job.",
            error_code="MISSING_SNAPSHOT",
        )
    if not snapshot.snapshot_id or not SHA256_HEX_PATTERN.match(snapshot.snapshot_sha256):
        raise PlannerError(
            "SnapshotOutput contains missing or invalid snapshot identity/digest.",
            error_code="INVALID_SNAPSHOT_OUTPUT",
        )
    if job.snapshot_id is not None and job.snapshot_id != snapshot.snapshot_id:
        raise PlannerError(
            f"Job snapshot_id {job.snapshot_id!r} mismatches SnapshotOutput {snapshot.snapshot_id!r}.",
            error_code="SNAPSHOT_JOB_MISMATCH",
        )

    payload = snapshot.payload
    if payload is None:
        raise PlannerError(
            "SnapshotOutput payload is missing; verified RepositorySnapshot is required.",
            error_code="MISSING_SNAPSHOT_PAYLOAD",
        )

    if not isinstance(payload, RepositorySnapshot):
        raise PlannerError(
            f"SnapshotOutput payload must be a verified RepositorySnapshot, got {type(payload).__name__}.",
            error_code="UNSUPPORTED_SNAPSHOT_PAYLOAD",
        )

    if not payload.sanitization_passed:
        raise PlannerError(
            "Refusing to plan against an unsanitized RepositorySnapshot.",
            error_code="UNSANITIZED_SNAPSHOT",
        )
    if payload.job_id != job.job_id:
        raise PlannerError(
            f"Cross-job snapshot forbidden: job {job.job_id!r} cannot use {payload.job_id!r}.",
            error_code="SNAPSHOT_JOB_MISMATCH",
        )
    if payload.repo != job.repo or payload.manifest.repo != job.repo:
        raise PlannerError(
            f"Snapshot repo {payload.repo!r} (manifest: {payload.manifest.repo!r}) mismatches job repo {job.repo!r}.",
            error_code="SNAPSHOT_REPO_MISMATCH",
        )
    if (
        not COMMIT_SHA_PATTERN.match(payload.commit_sha)
        or payload.commit_sha != job.resolved_commit_sha
        or payload.manifest.commit_sha != job.resolved_commit_sha
    ):
        raise PlannerError(
            f"Snapshot commit SHA {payload.commit_sha!r} (manifest: {payload.manifest.commit_sha!r}) "
            f"mismatches job commit {job.resolved_commit_sha!r}.",
            error_code="COMMIT_SHA_MISMATCH",
        )
    if (
        payload.snapshot_id != snapshot.snapshot_id
        or payload.snapshot_sha256 != snapshot.snapshot_sha256
        or payload.manifest.snapshot_sha256 != snapshot.snapshot_sha256
        or not SHA256_HEX_PATTERN.match(payload.snapshot_sha256)
    ):
        raise PlannerError(
            "SnapshotOutput identity or digest diverges from RepositorySnapshot payload/manifest.",
            error_code="SNAPSHOT_IDENTITY_MISMATCH",
        )
    if payload.stripped_count != len(payload.stripped_entries):
        raise PlannerError(
            "Snapshot stripped_count diverges from stripped_entries length.",
            error_code="SNAPSHOT_INTEGRITY_FAILED",
        )
    if not verify_snapshot_manifest(
        payload.manifest,
        payload.files,
        expected_repo=job.repo,
        expected_commit_sha=job.resolved_commit_sha,
        expected_stripped_entries=payload.stripped_entries,
    ):
        raise PlannerError(
            "RepositorySnapshot manifest verification failed during planning.",
            error_code="SNAPSHOT_INTEGRITY_FAILED",
        )
    return dict(payload.files)


class PipelinePlanner:
    """Deterministic Stage D6.4 Analysis Planner implementing AnalysisPlannerProtocol."""

    PLANNER_VERSION: ClassVar[str] = PLANNER_VERSION
    WORKER_TOOLCHAIN_PROFILE: ClassVar[str] = PATH_A_WORKER_PROFILE

    def __init__(
        self,
        *,
        catalog: ToolCatalog | None = None,
        tool_manager: ToolManager | None = None,
        limits: SandboxLimits | None = None,
        capabilities: WorkerProfileCapabilities = PATH_A_CAPABILITIES,
        extra_mypy_config_paths: tuple[str, ...] = (),
        required_tool_timeouts: Mapping[str, int] | None = None,
    ) -> None:
        self.catalog = catalog or ToolCatalog()
        self.tool_manager = tool_manager or ToolManager(catalog=self.catalog)
        self.limits = limits or SandboxLimits()
        self.capabilities = capabilities
        self.extra_mypy_config_paths = tuple(extra_mypy_config_paths)
        self.required_tool_timeouts = dict(required_tool_timeouts or {})
        self._assert_valid_planner_budgets()

    def _assert_valid_planner_budgets(self, *, requested_job_timeout: int | None = None) -> None:
        """Fail-closed validation of Worker capabilities and SandboxLimits ceilings."""
        job_timeout_to_check = (
            requested_job_timeout
            if requested_job_timeout is not None
            else min(self.limits.job_timeout_seconds, CONTROL_PLANE_MAX_JOB_TIMEOUT_SECONDS)
        )
        limit_errors = validate_sandbox_limits(
            self.limits,
            requested_job_timeout=job_timeout_to_check,
        )
        if limit_errors:
            raise PlannerError(
                "Invalid SandboxLimits: " + "; ".join(limit_errors),
                error_code="INVALID_SANDBOX_LIMITS",
            )
        if self.capabilities.max_ram_mb <= 0 or self.capabilities.max_ram_mb > WORKER_MAX_RAM_MB:
            raise PlannerError(
                f"Worker capabilities max_ram_mb={self.capabilities.max_ram_mb} out of bounds "
                f"(1..{WORKER_MAX_RAM_MB}).",
                error_code="INVALID_WORKER_CAPABILITIES",
            )
        if (
            self.capabilities.max_processes <= 0
            or self.capabilities.max_processes > WORKER_MAX_PROCESSES
        ):
            raise PlannerError(
                f"Worker capabilities max_processes={self.capabilities.max_processes} out of bounds "
                f"(1..{WORKER_MAX_PROCESSES}).",
                error_code="INVALID_WORKER_CAPABILITIES",
            )
        if (
            self.capabilities.max_tool_timeout_seconds <= 0
            or self.capabilities.max_tool_timeout_seconds > WORKER_MAX_TOOL_TIMEOUT_SECONDS
        ):
            raise PlannerError(
                "Worker capabilities max_tool_timeout_seconds="
                f"{self.capabilities.max_tool_timeout_seconds} out of bounds "
                f"(1..{WORKER_MAX_TOOL_TIMEOUT_SECONDS}).",
                error_code="INVALID_WORKER_CAPABILITIES",
            )

    def _worker_which(self, executable: str) -> str | None:
        """Offline binary lookup bounded strictly to declared Worker capabilities (zero host PATH access)."""
        return self.capabilities.binary_paths.get(executable)

    @staticmethod
    def _coerce_discovery(discovery: Any) -> ProjectDiscoveryResult:
        """Validate and normalize Stage A ProjectDiscoveryResult without touching external services."""
        if isinstance(discovery, ProjectDiscoveryResult):
            return discovery
        if isinstance(discovery, Mapping):
            return ProjectDiscoveryResult.from_dict(dict(discovery))
        raise PlannerError(
            "PipelinePlanner requires a Stage A ProjectDiscoveryResult.",
            error_code="INVALID_DISCOVERY_INPUT",
        )

    @staticmethod
    def _normalize_command(tool_def: ToolDefinition) -> tuple[str, ...] | None:
        """Extract an approved, metacharacter-free command tuple strictly from ToolCatalog/HARDENED_MYPY."""
        raw_cmd = (
            HARDENED_MYPY_COMMAND
            if tool_def.tool_id == "python.mypy"
            else tuple(tool_def.planned_command_template)
        )
        if not raw_cmd:
            return None
        for part in raw_cmd:
            if not isinstance(part, str) or not part or _SHELL_METACHARS_RE.search(part):
                return None
        return raw_cmd

    def _validate_tool_resources(
        self,
        tool_def: ToolDefinition,
        *,
        effective_ram_ceiling_mb: int,
        effective_tool_timeout: int,
        effective_job_timeout: int,
    ) -> tuple[int, int, int] | UnavailableToolEntry:
        """Enforce fail-closed RAM & timeout budgets on a candidate ToolDefinition."""
        req = tool_def.resource_requirements
        ram_mb = req.estimated_ram_mb
        if (
            not req.is_known_budget()
            or not isinstance(ram_mb, int)
            or isinstance(ram_mb, bool)
            or ram_mb <= 0
        ):
            return UnavailableToolEntry(
                tool_id=tool_def.tool_id,
                execution_status=ExecutionStatus.UNAVAILABLE,
                analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                exit_code=None,
                reason_code="RESOURCE_BUDGET_UNKNOWN",
                explanation=(
                    f"Tool '{tool_def.tool_id}' lacks a verified positive RAM budget "
                    f"(metadata_status={req.metadata_status!r}, estimated_ram_mb={ram_mb!r})."
                ),
            )

        if req.estimated_disk_mb is not None and (
            not isinstance(req.estimated_disk_mb, int)
            or isinstance(req.estimated_disk_mb, bool)
            or req.estimated_disk_mb < 0
        ):
            return UnavailableToolEntry(
                tool_id=tool_def.tool_id,
                execution_status=ExecutionStatus.UNAVAILABLE,
                analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                exit_code=None,
                reason_code="RESOURCE_BUDGET_UNKNOWN",
                explanation=f"Tool '{tool_def.tool_id}' has invalid disk estimate {req.estimated_disk_mb!r}.",
            )

        step_ram_mb = max(ram_mb, MIN_STEP_RAM_MB)
        if ram_mb > effective_ram_ceiling_mb or step_ram_mb > effective_ram_ceiling_mb:
            return UnavailableToolEntry(
                tool_id=tool_def.tool_id,
                execution_status=ExecutionStatus.UNAVAILABLE,
                analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                exit_code=None,
                reason_code="RESOURCE_BUDGET_EXCEEDED",
                explanation=(
                    f"Tool '{tool_def.tool_id}' requires {ram_mb} MB RAM, exceeding Worker "
                    f"budget ceiling {effective_ram_ceiling_mb} MB."
                ),
            )

        ulimit_v_kb = step_ram_mb * 1024
        if ulimit_v_kb <= 0 or ulimit_v_kb > WORKER_MAX_ULIMIT_V_KB:
            return UnavailableToolEntry(
                tool_id=tool_def.tool_id,
                execution_status=ExecutionStatus.UNAVAILABLE,
                analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                exit_code=None,
                reason_code="RESOURCE_BUDGET_EXCEEDED",
                explanation=(
                    f"Computed virtual memory limit {ulimit_v_kb} KiB exceeds Worker cap "
                    f"{WORKER_MAX_ULIMIT_V_KB} KiB."
                ),
            )

        required_timeout = self.required_tool_timeouts.get(tool_def.tool_id)
        if required_timeout is not None:
            if (
                not isinstance(required_timeout, int)
                or isinstance(required_timeout, bool)
                or required_timeout <= 0
            ):
                return UnavailableToolEntry(
                    tool_id=tool_def.tool_id,
                    execution_status=ExecutionStatus.UNAVAILABLE,
                    analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                    exit_code=None,
                    reason_code="RESOURCE_BUDGET_UNKNOWN",
                    explanation=(
                        f"Tool '{tool_def.tool_id}' has invalid runtime budget requirement {required_timeout!r}."
                    ),
                )
            if required_timeout > effective_tool_timeout or required_timeout > effective_job_timeout:
                return UnavailableToolEntry(
                    tool_id=tool_def.tool_id,
                    execution_status=ExecutionStatus.UNAVAILABLE,
                    analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                    exit_code=None,
                    reason_code="RESOURCE_BUDGET_EXCEEDED",
                    explanation=(
                        f"Tool '{tool_def.tool_id}' runtime requirement ({required_timeout}s) "
                        f"exceeds tool/job timeout budget ({effective_tool_timeout}s / {effective_job_timeout}s)."
                    ),
                )

        if effective_tool_timeout <= 0 or effective_tool_timeout > effective_job_timeout:
            return UnavailableToolEntry(
                tool_id=tool_def.tool_id,
                execution_status=ExecutionStatus.UNAVAILABLE,
                analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                exit_code=None,
                reason_code="RESOURCE_BUDGET_EXCEEDED",
                explanation=(
                    f"Tool timeout budget ({effective_tool_timeout}s) invalid against job timeout "
                    f"({effective_job_timeout}s)."
                ),
            )

        return step_ram_mb, ulimit_v_kb, effective_tool_timeout

    async def plan(
        self,
        job: AnalysisJob,
        discovery: Any,
        snapshot: SnapshotOutput,
    ) -> AnalysisPlan:
        """Deterministically convert Job + Discovery + Snapshot + Limits into an AnalysisPlan."""
        if not isinstance(job, AnalysisJob):
            raise PlannerError("PipelinePlanner.plan requires a validated AnalysisJob.", error_code="INVALID_JOB")
        self._assert_valid_planner_budgets(
            requested_job_timeout=job.task_config.max_job_timeout_seconds
        )

        parsed_discovery = self._coerce_discovery(discovery)
        if parsed_discovery.repo != job.repo:
            raise PlannerError(
                f"Discovery repo {parsed_discovery.repo!r} mismatches job repo {job.repo!r}.",
                error_code="DISCOVERY_REPO_MISMATCH",
            )
        discovery_commit_sha = parsed_discovery.commit_sha
        if discovery_commit_sha is None or discovery_commit_sha == "":
            raise PlannerError(
                "Discovery commit SHA is required and cannot be empty.",
                error_code="DISCOVERY_MISSING_COMMIT_SHA",
            )
        if not COMMIT_SHA_PATTERN.match(discovery_commit_sha):
            raise PlannerError(
                f"Discovery commit SHA has invalid format: {discovery_commit_sha!r}.",
                error_code="DISCOVERY_INVALID_COMMIT_SHA",
            )
        if discovery_commit_sha != job.resolved_commit_sha:
            raise PlannerError(
                f"Discovery commit SHA {discovery_commit_sha!r} mismatches job "
                f"commit SHA {job.resolved_commit_sha!r}.",
                error_code="DISCOVERY_COMMIT_MISMATCH",
            )

        snapshot_files = _extract_verified_snapshot_files(snapshot, job=job)

        effective_job_timeout = min(
            self.limits.job_timeout_seconds,
            job.task_config.max_job_timeout_seconds,
            CONTROL_PLANE_MAX_JOB_TIMEOUT_SECONDS,
        )
        effective_tool_timeout = min(
            self.limits.per_tool_timeout_seconds,
            effective_job_timeout,
            self.capabilities.max_tool_timeout_seconds,
            WORKER_MAX_TOOL_TIMEOUT_SECONDS,
        )
        effective_ram_ceiling_mb = min(
            self.limits.max_ram_mb,
            self.capabilities.max_ram_mb,
            WORKER_MAX_RAM_MB,
        )

        # Stage B relevance planning executed completely offline against virtual Linux Worker profile
        all_catalog_tools = list(self.catalog.list_all())
        stage_b_plan = self.tool_manager.plan_tools(
            parsed_discovery,
            analysis_task=job.task_profile.value,
            max_tools=max(len(all_catalog_tools) + 16, 64),
            max_memory_mb=100_000,
            target_os=self.capabilities.os_name,
            workspace_path=None,
            which_fn=self._worker_which,
        )

        detected_profile = (
            sanitize_untrusted_text(stage_b_plan.detected_profile or "generic", max_len=40).lower()
            or "generic"
        )

        # Gather unique relevant candidates (both budgeted and UNKNOWN-resource candidates from Stage B)
        # Preserve deterministic deduplication by first appearance after sorting Stage B lists consistently.
        candidate_entries: dict[str, PlannedToolEntry] = {}
        for entry in [*stage_b_plan.selected_tools, *stage_b_plan.optional_recommendations]:
            if entry.tool_id not in candidate_entries:
                candidate_entries[entry.tool_id] = entry

        # Lookup authoritative ToolDefinition records (deterministic first-seen order)
        catalog_by_id: dict[str, ToolDefinition] = {}
        for catalog_tool in all_catalog_tools:
            if catalog_tool.tool_id not in catalog_by_id:
                catalog_by_id[catalog_tool.tool_id] = catalog_tool

        static_steps_with_order: list[tuple[int, str, PlannedToolStep]] = []
        test_steps_with_order: list[tuple[int, str, PlannedToolStep]] = []
        skipped_tools: list[SkippedToolEntry] = []
        unavailable_tools: list[UnavailableToolEntry] = []

        for tool_id in sorted(candidate_entries.keys()):
            tool_def = catalog_by_id.get(tool_id)
            if tool_def is None:
                unavailable_tools.append(
                    UnavailableToolEntry(
                        tool_id=tool_id,
                        execution_status=ExecutionStatus.UNAVAILABLE,
                        analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                        exit_code=None,
                        reason_code="DEFERRED_UNPROVISIONED_TOOLCHAIN",
                        explanation=f"Tool '{tool_id}' is not present in the approved ToolCatalog.",
                    )
                )
                continue

            # Rule 5: Strict opt-in consent rule for repository test execution (never inferred)
            if tool_def.category == "test_runner" and job.task_config.allow_tests is not True:
                skipped_tools.append(
                    SkippedToolEntry(
                        tool_id=tool_def.tool_id,
                        reason_code="TEST_EXECUTION_DISABLED",
                        analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                        counts_as_tool_failure=False,
                        explanation=(
                            "Repository test execution skipped: task_config.allow_tests=false "
                            "(never inferred from task_profile or project files)."
                        ),
                    )
                )
                continue

            # Rule 3: Explicit offline capabilities check for Worker profile
            if tool_def.tool_id not in self.capabilities.supported_tool_ids:
                unavailable_tools.append(
                    UnavailableToolEntry(
                        tool_id=tool_def.tool_id,
                        execution_status=ExecutionStatus.UNAVAILABLE,
                        analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                        exit_code=None,
                        reason_code="DEFERRED_UNPROVISIONED_TOOLCHAIN",
                        explanation=(
                            f"No offline Worker bundle available in profile '{self.capabilities.profile_id}' "
                            f"for '{tool_def.tool_id}'."
                        ),
                    )
                )
                continue

            # Rule 6: Static, zero-execution verification of Mypy configuration against plugin loading
            config_policy: str | None = None
            if tool_def.tool_id == "python.mypy":
                inspection = inspect_mypy_configurations(
                    snapshot_files,
                    extra_paths=self.extra_mypy_config_paths,
                )
                if not inspection.safe:
                    unavailable_tools.append(
                        UnavailableToolEntry(
                            tool_id="python.mypy",
                            execution_status=ExecutionStatus.UNAVAILABLE,
                            analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                            exit_code=None,
                            reason_code="INCONCLUSIVE_UNSAFE_CONFIGURATION",
                            explanation=inspection.reason,
                        )
                    )
                    continue
                config_policy = "REPOMIND_CONTROLLED_NO_PLUGINS"

            # Rule 8: Fail-closed resource budget check (RAM & timeout ceilings)
            budget_result = self._validate_tool_resources(
                tool_def,
                effective_ram_ceiling_mb=effective_ram_ceiling_mb,
                effective_tool_timeout=effective_tool_timeout,
                effective_job_timeout=effective_job_timeout,
            )
            if isinstance(budget_result, UnavailableToolEntry):
                unavailable_tools.append(budget_result)
                continue
            step_ram_mb, ulimit_v_kb, step_timeout_seconds = budget_result

            # Verified catalog command check (no interpolation, no shell metacharacters)
            approved_cmd = self._normalize_command(tool_def)
            if approved_cmd is None:
                unavailable_tools.append(
                    UnavailableToolEntry(
                        tool_id=tool_def.tool_id,
                        execution_status=ExecutionStatus.UNAVAILABLE,
                        analysis_outcome=AnalysisOutcome.NOT_APPLICABLE,
                        exit_code=None,
                        reason_code="UNVERIFIED_TOOL_COMMAND",
                        explanation=(
                            f"Tool '{tool_def.tool_id}' has an empty or unsafe command template in ToolCatalog."
                        ),
                    )
                )
                continue

            result_file = self.capabilities.result_files.get(tool_def.tool_id)
            if tool_def.category == "test_runner":
                step = PlannedToolStep(
                    tool_id=tool_def.tool_id,
                    category=tool_def.category,
                    command=approved_cmd,
                    config_policy=config_policy,
                    requires_static_evidence_frozen=True,
                    requires_allow_tests_true=True,
                    output_format=tool_def.expected_output_format,
                    result_file=result_file,
                    timeout_seconds=step_timeout_seconds,
                    max_ram_mb=step_ram_mb,
                    ulimit_v_kb=ulimit_v_kb,
                )
                test_steps_with_order.append((tool_def.default_priority, tool_def.tool_id, step))
            else:
                step = PlannedToolStep(
                    tool_id=tool_def.tool_id,
                    category=tool_def.category,
                    command=approved_cmd,
                    config_policy=config_policy,
                    requires_static_evidence_frozen=False,
                    requires_allow_tests_true=False,
                    output_format=tool_def.expected_output_format,
                    result_file=result_file,
                    timeout_seconds=step_timeout_seconds,
                    max_ram_mb=step_ram_mb,
                    ulimit_v_kb=ulimit_v_kb,
                )
                static_steps_with_order.append((tool_def.default_priority, tool_def.tool_id, step))

        # Deterministic ordering of all output collections
        static_steps_with_order.sort(key=lambda item: (item[0], item[1]))
        test_steps_with_order.sort(key=lambda item: (item[0], item[1]))
        static_phase_steps = [item[2] for item in static_steps_with_order]
        test_phase_steps = [item[2] for item in test_steps_with_order]
        skipped_tools.sort(key=lambda item: item.tool_id)
        unavailable_tools.sort(key=lambda item: item.tool_id)

        # Fail-closed invariant check before building plan_id
        if not job.task_config.allow_tests and test_phase_steps:
            raise PlannerError(
                "Invariant violation: test_phase_steps must be empty when allow_tests=false.",
                error_code="ALLOW_TESTS_INVARIANT_FAILED",
            )

        plan_id = self._compute_plan_id(
            job=job,
            discovery=parsed_discovery,
            snapshot=snapshot,
            detected_profile=detected_profile,
            static_phase_steps=static_phase_steps,
            test_phase_steps=test_phase_steps,
            skipped_tools=skipped_tools,
            unavailable_tools=unavailable_tools,
        )

        return AnalysisPlan(
            plan_id=plan_id,
            job_id=job.job_id,
            repo=job.repo,
            commit_sha=job.resolved_commit_sha,
            task_profile=job.task_profile,
            allow_tests=job.task_config.allow_tests,
            detected_profile=detected_profile,
            worker_toolchain_profile=self.capabilities.profile_id,
            static_phase_steps=static_phase_steps,
            test_phase_steps=test_phase_steps,
            skipped_tools=skipped_tools,
            unavailable_tools=unavailable_tools,
            created_at="",
        )

    def _compute_plan_id(
        self,
        *,
        job: AnalysisJob,
        discovery: ProjectDiscoveryResult,
        snapshot: SnapshotOutput,
        detected_profile: str,
        static_phase_steps: list[PlannedToolStep],
        test_phase_steps: list[PlannedToolStep],
        skipped_tools: list[SkippedToolEntry],
        unavailable_tools: list[UnavailableToolEntry],
    ) -> str:
        """Compute deterministic SHA-256 plan_id over canonical inputs and planned steps."""
        payload = {
            "planner_version": self.PLANNER_VERSION,
            "job_id": job.job_id,
            "repo": job.repo,
            "commit_sha": job.resolved_commit_sha,
            "task_profile": job.task_profile.value,
            "task_config": job.task_config.canonical_dict(),
            "worker_toolchain_profile": self.capabilities.profile_id,
            "worker_capabilities": {
                "max_processes": self.capabilities.max_processes,
                "max_ram_mb": self.capabilities.max_ram_mb,
                "max_tool_timeout_seconds": self.capabilities.max_tool_timeout_seconds,
                "os_name": self.capabilities.os_name,
                "profile_id": self.capabilities.profile_id,
                "python_version": self.capabilities.python_version,
                "result_files": dict(sorted(self.capabilities.result_files.items())),
                "supported_tool_ids": sorted(self.capabilities.supported_tool_ids),
            },
            "sandbox_limits": asdict(self.limits),
            "snapshot_sha256": snapshot.snapshot_sha256,
            "detected_profile": detected_profile,
            "discovery": _canonical_discovery_signature(discovery),
            "static_phase_steps": [s.model_dump(mode="json") for s in static_phase_steps],
            "test_phase_steps": [s.model_dump(mode="json") for s in test_phase_steps],
            "skipped_tools": [s.model_dump(mode="json") for s in skipped_tools],
            "unavailable_tools": [u.model_dump(mode="json") for u in unavailable_tools],
        }
        digest = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()
        return f"plan_{digest[:24]}"


def serialize_plan_canonical(plan: AnalysisPlan) -> bytes:
    """Serialize an AnalysisPlan as byte-identical canonical UTF-8 JSON."""
    return _canonical_json_bytes(plan.model_dump(mode="json"))
