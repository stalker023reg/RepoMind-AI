"""Stage D6.6: ControlledTestExecutor with fail-closed authorization, command isolation, and JUnit XML parsing."""

from __future__ import annotations

import hashlib
import re
import shlex
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

from defusedxml import ElementTree as SafeET

from repomind.analysis.identity import finding_fingerprint, finding_instance_id
from repomind.core.logging import get_logger
from repomind.jobs.models import (
    AnalysisJob,
    AnalysisOutcome,
    ExecutionStatus,
    FindingEpistemicStatus,
    JobStatus,
    ToolFailureEpistemicStatus,
    _validate_iso_timestamp,
)
from repomind.pipeline.interfaces import (
    CancellationToken,
    SnapshotOutput,
    StaticFreezeResult,
    TestPhaseOutput,
)
from repomind.pipeline.models import (
    AnalysisPlan,
    EvidenceItem,
    Finding,
    PlannedToolStep,
    TestExecution,
    ToolExecution,
    ToolFailure,
)
from repomind.pipeline.static_executor import (
    SHELL_METACHARS,
    _atomic_write_artifact,
    _normalize_repo_path,
    _persist_execution_streams,
    _truncate_text,
    _validate_remote_result_path,
    retry_cleanup_pending,
    safe_rollback_artifacts,
)
from repomind.sandbox.client import SpritesClientProtocol
from repomind.sandbox.models import WORKER_TOOLS_BIN, SandboxLimits
from repomind.sandbox.transfer import SpriteTransferManager
from repomind.snapshots.manifest import (
    _validate_canonical_rel_posix_path,
    verify_snapshot_manifest,
)
from repomind.snapshots.models import (
    RepositorySnapshot,
    SnapshotFileEntry,
    SnapshotManifest,
)

logger = get_logger("test_executor")

if TYPE_CHECKING:
    from repomind.memory.store import MemoryStore
    from repomind.sandbox.recovery import RemoteExecutionJournal
    from repomind.tools.catalog import ToolCatalog

ALLOWED_TEST_TOOL_IDS: frozenset[str] = frozenset({"python.pytest"})
MAX_TEST_ARTIFACT_BYTES: int = 2 * 1024 * 1024  # 2 MB


class TestPreconditionError(ValueError):
    """Raised when mandatory test execution authorization or freeze preconditions fail."""

    def __init__(self, message: str, *, error_code: str = "TEST_PRECONDITION_FAILED") -> None:
        super().__init__(message)
        self.error_code = error_code


class ControlledTestExecutor:
    """
    Stage D6.6 Controlled Test Executor implementing TestExecutorProtocol.

    Enforces:
    1. Strict consent check (job.task_config.allow_tests is True).
    2. Durable static evidence freeze verification on Control Plane & SQLite.
    3. Isolated Worker execution with deny-all network policy and resource limits.
    4. Allowlisted pytest command with controlled flags (-p no:cacheprovider, -c /dev/null).
    5. Validated test target paths against repository snapshot manifest.
    6. Bounded stdout/stderr and <=2 MB JUnit XML artifact collection.
    7. Conservative XML parsing without fabricated test counts.
    8. Transactional persistence of TestExecution and ToolExecution records.
    9. Unconditional Worker cleanup guarantee.
    """

    def __init__(
        self,
        *,
        client: SpritesClientProtocol,
        store: MemoryStore,
        catalog: ToolCatalog | None = None,
        limits: SandboxLimits | None = None,
        transfer: SpriteTransferManager | None = None,
        artifacts_dir: Path | str | None = None,
        store_fault_hook: Callable[[Any], None] | None = None,
        sidecar_fault_hook: Callable[[Path], None] | None = None,
        cleanup_fault_hook: Callable[[Path], None] | None = None,
        write_fault_hook: Callable[[str, Path], None] | None = None,
        remote_journal: RemoteExecutionJournal | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.remote_journal = remote_journal
        if catalog is None:
            from repomind.tools.catalog import ToolCatalog

            catalog = ToolCatalog()
        self.catalog = catalog
        self.limits = limits or SandboxLimits()
        self.transfer = transfer or SpriteTransferManager(client, self.limits)

        if artifacts_dir is not None:
            self.artifacts_dir = Path(artifacts_dir)
        else:
            from repomind.core.config import settings

            self.artifacts_dir = Path(settings.database_path).parent / "artifacts"
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

        self.store_fault_hook = store_fault_hook
        self.sidecar_fault_hook = sidecar_fault_hook
        self.cleanup_fault_hook = cleanup_fault_hook
        self.write_fault_hook = write_fault_hook
        self.pending_cleanup_files: list[Path] = []
        self.cleanup_warnings: list[str] = []

    def _validate_preconditions(
        self,
        job: AnalysisJob,
        plan: AnalysisPlan,
        freeze_result: StaticFreezeResult,
        cancellation_token: CancellationToken | None,
    ) -> tuple[bool, str, str]:
        """
        Validate all mandatory preconditions before any Worker command executes.
        Returns (passed, error_code, error_message).
        """
        # 1. Strict opt-in authorization check (never inferred)
        if job.task_config.allow_tests is not True:
            return (
                False,
                "TEST_CONSENT_DENIED",
                "Test execution denied: task_config.allow_tests is False (never inferred)",
            )

        # 2. Cancellation check
        if cancellation_token is not None and cancellation_token.is_cancelled:
            return (
                False,
                "JOB_CANCELLED",
                "Test execution aborted: job cancellation requested by caller",
            )
        if job.status == JobStatus.CANCELLED:
            return (
                False,
                "JOB_CANCELLED",
                "Test execution aborted: job is in CANCELLED status",
            )

        # 3. Static evidence freeze object verification
        if freeze_result is None or freeze_result.freeze_succeeded is not True:
            reason = freeze_result.failure_reason if freeze_result else "Missing freeze_result"
            return (
                False,
                "STATIC_FREEZE_UNVERIFIED",
                f"Test execution blocked: static freeze did not succeed ({reason})",
            )
        if freeze_result.job_id != job.job_id:
            return (
                False,
                "STATIC_FREEZE_JOB_MISMATCH",
                f"Freeze result job_id {freeze_result.job_id!r} != job.job_id {job.job_id!r}",
            )
        if not freeze_result.frozen_at or not freeze_result.frozen_at.strip():
            return (
                False,
                "STATIC_FREEZE_MISSING_TIMESTAMP",
                "Freeze result missing required frozen_at timestamp",
            )
        try:
            _validate_iso_timestamp(freeze_result.frozen_at, "frozen_at")
        except ValueError as exc:
            return (
                False,
                "STATIC_FREEZE_INVALID_TIMESTAMP",
                f"Freeze result timestamp is invalid: {exc}",
            )

        expected_static_steps = len(plan.static_phase_steps)
        if freeze_result.static_steps_total != expected_static_steps:
            return (
                False,
                "STATIC_FREEZE_STEP_COUNT_MISMATCH",
                f"Freeze static_steps_total ({freeze_result.static_steps_total}) != "
                f"planned static steps ({expected_static_steps})",
            )
        if freeze_result.static_steps_recorded != expected_static_steps:
            return (
                False,
                "STATIC_FREEZE_INCOMPLETE_RECORDS",
                f"Freeze recorded {freeze_result.static_steps_recorded} steps; expected {expected_static_steps}",
            )

        # 4. Control Plane confirmation that freeze transaction was committed in SQLite
        db_job = self.store.get_analysis_job(job.job_id)
        if db_job is None:
            return (
                False,
                "JOB_NOT_FOUND_IN_STORE",
                f"AnalysisJob {job.job_id!r} not found in database store",
            )
        if not db_job.static_evidence_frozen:
            return (
                False,
                "FREEZE_TRANSACTION_UNCOMMITTED",
                "Database store indicates static_evidence_frozen is False; freeze not committed",
            )

        persisted_static = self.store.list_tool_executions(job.job_id, phase="static")
        if len(persisted_static) != expected_static_steps:
            return (
                False,
                "STATIC_EVIDENCE_INCOMPLETE",
                f"Database contains {len(persisted_static)} static executions; expected {expected_static_steps}",
            )

        # 5. Worker policy verification
        if not job.policy_config_verified or not db_job.policy_config_verified:
            return (
                False,
                "POLICY_CONFIG_UNVERIFIED",
                "Worker deny-all network policy configuration not verified",
            )

        # 6. Worker ownership & lifecycle
        if not job.worker_name or job.worker_name.startswith("cs2-intelligence-agent"):
            return (
                False,
                "WORKER_IDENTITY_INVALID",
                f"Invalid or unauthorized worker_name: {job.worker_name!r}",
            )
        if job.worker_destroyed or db_job.worker_destroyed:
            return (
                False,
                "WORKER_ALREADY_DESTROYED",
                "Worker has already been destroyed; cannot execute tests",
            )

        # 7. Plan test phase steps exist
        if not plan.test_phase_steps:
            return (
                True,
                "NO_TEST_STEPS",
                "Plan contains zero test_phase_steps",
            )

        return True, "", ""

    def _validate_conftest_policy(
        self,
        snapshot: SnapshotOutput | None,
        manifest: SnapshotManifest,
    ) -> tuple[bool, str, str]:
        """
        Validate repository conftest.py policy:
        1. conftest.py is repository-controlled executable Python code;
        2. It executes only inside isolated Worker VM after explicit consent and static freeze;
        3. Prohibited configuration (e.g. external pytest_plugins declarations) is detected
           statically before execution and rejected fail-closed without running pytest.
        """
        conftest_entries = [e for e in manifest.entries if e.path == "conftest.py" or e.path.endswith("/conftest.py")]
        if not conftest_entries:
            return True, "", ""

        # If file contents are available, inspect conftest.py statically
        files: dict[str, bytes] | None = None
        if snapshot is not None and getattr(snapshot, "payload", None) is not None:
            files = getattr(snapshot.payload, "files", None)
            if not isinstance(files, dict) and isinstance(snapshot.payload, dict):
                files = snapshot.payload.get("files")

        if files:
            for ce in conftest_entries:
                content = files.get(ce.path)
                if content is not None:
                    # Check for prohibited pytest_plugins directives
                    if re.search(rb"\bpytest_plugins\s*=", content):
                        return (
                            False,
                            "UNSUPPORTED_CONFTEST_CONFIGURATION",
                            f"Prohibited conftest.py configuration in '{ce.path}': "
                            "external plugin loading via pytest_plugins is disallowed in controlled execution",
                        )
        return True, "", ""

    def _extract_manifest_files(self, job: AnalysisJob, snapshot: SnapshotOutput | None) -> set[str]:
        """
        Extract and strictly validate snapshot manifest files.
        Enforces fail-closed validation:
        1. Absent snapshot, missing manifest, empty manifest, malformed manifest,
           or database read error prevents test execution.
        2. Database read exceptions are never silently swallowed.
        3. Identity against current job is verified:
           - job_id
           - repository
           - resolved_commit_sha
           - snapshot_sha256 identity and manifest integrity using D6.3 mechanisms.
        4. Canonical relative paths are validated without mutating or weakening invalid paths.
        5. Conftest policy is validated to reject prohibited plugin autoloading.
        """
        payload = getattr(snapshot, "payload", None) if snapshot is not None else None

        snap_meta: dict[str, Any] | None = None
        try:
            snap_meta = self.store.get_snapshot_for_job(job.job_id)
        except Exception as exc:
            raise TestPreconditionError(
                f"Database read error fetching snapshot for job {job.job_id!r}: {exc}",
                error_code="SNAPSHOT_DATABASE_ERROR",
            ) from exc

        if payload is None and snap_meta is None:
            raise TestPreconditionError(
                f"Snapshot absent for job {job.job_id!r}: no snapshot payload or persisted database record",
                error_code="SNAPSHOT_ABSENT",
            )

        # Extract manifest and metadata
        manifest_raw: Any = None
        snap_job_id: str | None = None
        snap_repo: str | None = None
        snap_commit: str | None = None
        snap_sha256: str | None = None
        snap_files: dict[str, bytes] | None = None

        if payload is not None:
            if isinstance(payload, RepositorySnapshot):
                manifest_raw = payload.manifest
                snap_job_id = getattr(payload, "job_id", None)
                snap_repo = payload.repo
                snap_commit = payload.commit_sha
                snap_sha256 = payload.snapshot_sha256
                snap_files = payload.files
            elif isinstance(payload, dict):
                manifest_raw = payload.get("manifest")
                snap_job_id = payload.get("job_id")
                snap_repo = payload.get("repo")
                snap_commit = payload.get("commit_sha")
                snap_sha256 = payload.get("snapshot_sha256")
                snap_files = payload.get("files")
            else:
                manifest_raw = getattr(payload, "manifest", None)
                snap_job_id = getattr(payload, "job_id", None)
                snap_repo = getattr(payload, "repo", None)
                snap_commit = getattr(payload, "commit_sha", None)
                snap_sha256 = getattr(payload, "snapshot_sha256", None)
                snap_files = getattr(payload, "files", None)

        if manifest_raw is None and snap_meta is not None:
            manifest_raw = snap_meta.get("manifest")
            snap_job_id = snap_meta.get("job_id")
            snap_repo = snap_meta.get("repo")
            snap_commit = snap_meta.get("commit_sha")
            snap_sha256 = snap_meta.get("snapshot_sha256")

        if manifest_raw is None:
            raise TestPreconditionError(
                f"Snapshot manifest is missing for job {job.job_id!r}",
                error_code="SNAPSHOT_MANIFEST_MISSING",
            )

        # Parse / validate manifest model
        if isinstance(manifest_raw, SnapshotManifest):
            manifest_obj = manifest_raw
        elif isinstance(manifest_raw, dict):
            try:
                raw_copy = dict(manifest_raw)
                if "entries" in raw_copy and isinstance(raw_copy["entries"], (list, tuple)):
                    raw_copy["entries"] = tuple(
                        SnapshotFileEntry.model_validate(e) if isinstance(e, dict) else e
                        for e in raw_copy["entries"]
                    )
                if "stripped_entries" in raw_copy and isinstance(raw_copy["stripped_entries"], (list, tuple)):
                    raw_copy["stripped_entries"] = tuple(raw_copy["stripped_entries"])
                manifest_obj = SnapshotManifest.model_validate(raw_copy)
            except Exception as exc:
                raise TestPreconditionError(
                    f"Snapshot manifest is malformed: {exc}",
                    error_code="SNAPSHOT_MANIFEST_MALFORMED",
                ) from exc
        else:
            raise TestPreconditionError(
                "Snapshot manifest is malformed: unexpected type",
                error_code="SNAPSHOT_MANIFEST_MALFORMED",
            )

        # Empty manifest check
        if manifest_obj.file_count <= 0 or not manifest_obj.entries:
            raise TestPreconditionError(
                f"Snapshot manifest is empty for job {job.job_id!r} (file_count={manifest_obj.file_count})",
                error_code="SNAPSHOT_MANIFEST_EMPTY",
            )

        # Identity validation against current job
        if snap_job_id is not None and snap_job_id != job.job_id:
            raise TestPreconditionError(
                f"Snapshot job_id mismatch: snapshot has {snap_job_id!r}, job is {job.job_id!r}",
                error_code="SNAPSHOT_IDENTITY_MISMATCH",
            )
        if snap_meta is not None and snap_meta.get("job_id") != job.job_id:
            raise TestPreconditionError(
                f"Snapshot db job_id mismatch: db has {snap_meta.get('job_id')!r}, job is {job.job_id!r}",
                error_code="SNAPSHOT_IDENTITY_MISMATCH",
            )

        if manifest_obj.repo != job.repo:
            raise TestPreconditionError(
                f"Snapshot repo mismatch: manifest has {manifest_obj.repo!r}, job has {job.repo!r}",
                error_code="SNAPSHOT_REPO_MISMATCH",
            )
        if snap_repo is not None and snap_repo != job.repo:
            raise TestPreconditionError(
                f"Snapshot metadata repo mismatch: {snap_repo!r} != {job.repo!r}",
                error_code="SNAPSHOT_REPO_MISMATCH",
            )

        if manifest_obj.commit_sha != job.resolved_commit_sha:
            raise TestPreconditionError(
                f"Snapshot commit_sha mismatch: manifest has {manifest_obj.commit_sha!r}, job has {job.resolved_commit_sha!r}",
                error_code="SNAPSHOT_COMMIT_MISMATCH",
            )
        if snap_commit is not None and snap_commit != job.resolved_commit_sha:
            raise TestPreconditionError(
                f"Snapshot metadata commit_sha mismatch: {snap_commit!r} != {job.resolved_commit_sha!r}",
                error_code="SNAPSHOT_COMMIT_MISMATCH",
            )

        if snapshot is not None and snapshot.snapshot_sha256 and manifest_obj.snapshot_sha256 != snapshot.snapshot_sha256:
            raise TestPreconditionError(
                f"Snapshot SHA mismatch: manifest has {manifest_obj.snapshot_sha256!r}, snapshot has {snapshot.snapshot_sha256!r}",
                error_code="SNAPSHOT_SHA_MISMATCH",
            )
        if snap_sha256 is not None and snap_sha256 != manifest_obj.snapshot_sha256:
            raise TestPreconditionError(
                f"Snapshot metadata SHA mismatch: {snap_sha256!r} != {manifest_obj.snapshot_sha256!r}",
                error_code="SNAPSHOT_SHA_MISMATCH",
            )

        # Manifest integrity validation
        if len(manifest_obj.entries) != manifest_obj.file_count:
            raise TestPreconditionError(
                f"Manifest file_count ({manifest_obj.file_count}) does not match entry count ({len(manifest_obj.entries)})",
                error_code="SNAPSHOT_MANIFEST_INVALID",
            )
        actual_bytes = sum(e.size_bytes for e in manifest_obj.entries)
        if manifest_obj.total_bytes != actual_bytes:
            raise TestPreconditionError(
                f"Manifest total_bytes ({manifest_obj.total_bytes}) does not match sum of entries ({actual_bytes})",
                error_code="SNAPSHOT_MANIFEST_INVALID",
            )

        # Canonical relative POSIX path validation (no leading /, no .., no \\, no drive letters)
        seen_paths: set[str] = set()
        entry_paths: list[str] = []
        for e in manifest_obj.entries:
            try:
                canon_path = _validate_canonical_rel_posix_path(e.path)
            except ValueError as p_err:
                raise TestPreconditionError(
                    f"Manifest contains invalid or non-canonical path {e.path!r}: {p_err}",
                    error_code="SNAPSHOT_MANIFEST_INVALID",
                ) from p_err
            if canon_path in seen_paths:
                raise TestPreconditionError(
                    f"Manifest contains duplicate path: {canon_path!r}",
                    error_code="SNAPSHOT_MANIFEST_INVALID",
                )
            seen_paths.add(canon_path)
            entry_paths.append(canon_path)

        if entry_paths != sorted(entry_paths, key=lambda p: p.encode("utf-8")):
            raise TestPreconditionError(
                "Manifest entries are not in canonical ascending UTF-8 sort order",
                error_code="SNAPSHOT_MANIFEST_INVALID",
            )

        if snap_files and isinstance(snap_files, dict):
            if not verify_snapshot_manifest(
                manifest_obj,
                snap_files,
                expected_repo=job.repo,
                expected_commit_sha=job.resolved_commit_sha,
            ):
                raise TestPreconditionError(
                    "Snapshot manifest failed full D6.3 verification against snapshot files",
                    error_code="SNAPSHOT_MANIFEST_INVALID",
                )

        # Conftest policy check
        conftest_ok, c_err_code, c_err_msg = self._validate_conftest_policy(snapshot, manifest_obj)
        if not conftest_ok:
            raise TestPreconditionError(c_err_msg, error_code=c_err_code)

        return seen_paths

    def _validate_test_step(
        self,
        step: PlannedToolStep,
        valid_files: set[str],
    ) -> tuple[bool, str, str]:
        """
        Validate test step command and parameters against strict security constraints.
        Returns (valid, error_code, error_message).
        """
        # Strict allowlist check
        if step.tool_id not in ALLOWED_TEST_TOOL_IDS:
            return (
                False,
                "TOOL_NOT_ALLOWLISTED",
                f"Tool '{step.tool_id}' is not in the controlled test allowlist ({sorted(ALLOWED_TEST_TOOL_IDS)})",
            )

        if step.category != "test_runner":
            return (
                False,
                "CATEGORY_MISMATCH",
                f"Expected category 'test_runner' for '{step.tool_id}', got '{step.category}'",
            )

        if not step.requires_allow_tests_true:
            return (
                False,
                "CONSENT_GATE_MISSING",
                f"Step '{step.tool_id}' must have requires_allow_tests_true=True",
            )

        if not step.requires_static_evidence_frozen:
            return (
                False,
                "FREEZE_GATE_MISSING",
                f"Step '{step.tool_id}' must have requires_static_evidence_frozen=True",
            )

        if step.output_format != "junit_xml":
            return (
                False,
                "OUTPUT_FORMAT_MISMATCH",
                f"Step '{step.tool_id}' requires output_format='junit_xml', got '{step.output_format}'",
            )

        # Inspect command arguments for shell metacharacters or dangerous options
        for part in step.command:
            if not isinstance(part, str) or not part:
                return (
                    False,
                    "INVALID_COMMAND_ARG",
                    "Empty or non-string argument in planned command",
                )
            if any(ch in part for ch in SHELL_METACHARS):
                return (
                    False,
                    "SHELL_INJECTION_REJECTED",
                    f"Shell metacharacter detected in command argument: {part!r}",
                )

        # Validate test target paths if specified in step command
        # Pytest command typically: ("pytest", "-q") or ("pytest", "-q", "tests/...")
        for arg in step.command[2:]:
            if arg.startswith("-"):
                # Disallow arbitrary CLI flags that might re-enable plugins or alter sandbox
                disallowed_prefixes = ("--override-ini", "--import-mode", "-c", "-p", "--confcutdir")
                if any(arg.startswith(dp) for dp in disallowed_prefixes):
                    return (
                        False,
                        "DISALLOWED_PYTEST_OPTION",
                        f"Disallowed pytest flag in step command: {arg!r}",
                    )
                continue

            # Non-flag arguments are test targets
            if ".." in arg or "\x00" in arg or "\\" in arg:
                return (
                    False,
                    "PATH_TRAVERSAL_REJECTED",
                    f"Test target path contains traversal or backslashes: {arg!r}",
                )

            # Check if arg is absolute or points outside /workspace
            if arg.startswith("/"):
                if not arg.startswith("/workspace/"):
                    return (
                        False,
                        "PATH_TRAVERSAL_REJECTED",
                        f"Test target path points outside /workspace: {arg!r}",
                    )
                cleaned = arg[len("/workspace/"):]
            elif arg.startswith("./"):
                cleaned = arg[2:]
            else:
                cleaned = arg

            if not cleaned or cleaned.startswith("/") or ".." in cleaned or "\\" in cleaned:
                return (
                    False,
                    "PATH_TRAVERSAL_REJECTED",
                    f"Invalid target path: {arg!r}",
                )

            # Fail-closed path validation against manifest
            if not valid_files:
                return (
                    False,
                    "MANIFEST_EMPTY_OR_UNAVAILABLE",
                    "Snapshot manifest is empty or unavailable; cannot validate test target",
                )

            target_exists = False
            for vf in valid_files:
                if vf == cleaned or vf.startswith(f"{cleaned}/"):
                    target_exists = True
                    break
            if not target_exists:
                return (
                    False,
                    "PATH_OUTSIDE_MANIFEST",
                    f"Test target path '{cleaned}' does not match any file in repository snapshot manifest",
                )

        return True, "", ""

    def _build_controlled_pytest_command(
        self,
        step: PlannedToolStep,
        result_file: str,
        valid_files: set[str],
    ) -> list[str]:
        """
        Construct the rigorously controlled guest command line.
        Equivalent to:
        timeout --kill-after=5s 60 /home/sprite/.repomind-tools/bin/pytest -p no:cacheprovider -q <target>
        """
        # Collect target args from step.command
        target_args: list[str] = []
        for arg in step.command[2:]:
            if not arg.startswith("-"):
                if arg.startswith("/workspace/"):
                    cleaned = arg[len("/workspace/"):]
                elif arg.startswith("./"):
                    cleaned = arg[2:]
                else:
                    cleaned = arg
                if cleaned:
                    target_args.append(shlex.quote(cleaned))

        # If no explicit target provided, safely probe if "tests" or "test" directory exists
        if not target_args and valid_files:
            has_tests_dir = any(vf.startswith("tests/") for vf in valid_files)
            has_test_dir = any(vf.startswith("test/") for vf in valid_files)
            if has_tests_dir:
                target_args.append("tests")
            elif has_test_dir:
                target_args.append("test")

        targets_str = " ".join(target_args)

        path_export = f"export PATH={shlex.quote(WORKER_TOOLS_BIN)}:$PATH"
        autoload_export = "export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1"
        quoted_result = shlex.quote(result_file)

        # Strict options:
        # -p no:cacheprovider: disable .pytest_cache
        # -o addopts=: prevent repository configs from injecting addopts
        # -c /dev/null: prevent loading repo pytest.ini/setup.cfg/tox.ini (Note: does NOT prevent loading conftest.py)
        # --junitxml=: generate structured XML report
        shell_script = (
            f"mkdir -p /workspace/results && cd /workspace && "
            f"{path_export} && {autoload_export} && "
            f"ulimit -v {step.ulimit_v_kb} && "
            f"(ulimit -u 64 && echo 'REPOMIND_ULIMIT_U:APPLIED' >&2 || echo 'REPOMIND_ULIMIT_U:UNSUPPORTED' >&2) && "
            f"timeout --kill-after=5s {step.timeout_seconds} "
            f"{WORKER_TOOLS_BIN}/pytest -p no:cacheprovider -q -o addopts= -c /dev/null "
            f"--junitxml={quoted_result}"
        )
        if targets_str:
            shell_script += f" {targets_str}"

        return ["sh", "-c", shell_script]

    def _parse_junit_xml(
        self,
        xml_bytes: bytes,
        job_id: str,
        execution_id: str,
        tool_version: str,
        valid_paths: set[str],
        *,
        repository_id: str = "",
        source_commit_sha: str = "",
        source_artifact_sha256: str = "",
    ) -> tuple[int, int, int, int, int, list[Finding], list[EvidenceItem]]:
        """
        Conservatively parse JUnit XML to extract test counts and failed test findings.
        Returns (tests_total, tests_passed, tests_failed, tests_skipped, tests_errors, findings, evidence).
        """
        root = SafeET.fromstring(xml_bytes)
        now = datetime.now(UTC).isoformat()

        total = 0
        failures = 0
        errors = 0
        skipped = 0

        # Handle either <testsuites> wrapper or single <testsuite> root
        suites: list[ET.Element] = []
        if root.tag == "testsuites":
            suites = list(root.findall("testsuite"))
        elif root.tag == "testsuite":
            suites = [root]

        findings: list[Finding] = []
        evidence_items: list[EvidenceItem] = []

        for suite in suites:
            total += int(suite.attrib.get("tests", 0))
            failures += int(suite.attrib.get("failures", 0))
            errors += int(suite.attrib.get("errors", 0))
            skipped += int(suite.attrib.get("skipped", 0))

            for tc in suite.findall("testcase"):
                name = tc.attrib.get("name", "unknown_test")
                classname = tc.attrib.get("classname", "")
                raw_file = tc.attrib.get("file", "")

                norm_file = _normalize_repo_path(raw_file)
                if not norm_file and classname:
                    # Attempt deriving path from module classname
                    candidate = classname.replace(".", "/") + ".py"
                    if candidate in valid_paths:
                        norm_file = candidate

                # Check for failure or error child
                fail_elem = tc.find("failure")
                err_elem = tc.find("error")
                issue_elem = fail_elem if fail_elem is not None else err_elem

                if issue_elem is not None:
                    issue_msg = issue_elem.attrib.get("message", "") or (issue_elem.text or "")
                    issue_msg = issue_msg.strip()
                    ev_id = f"ev_test_{uuid.uuid4().hex[:12]}"
                    f_id = f"find_test_{uuid.uuid4().hex[:12]}"
                    file_path = norm_file or "tests"
                    title = f"Test Failed: {name}"
                    description = issue_msg[:1000] or f"Test '{name}' in '{classname}' failed"
                    identity_input = {
                        "job_id": job_id,
                        "tool_id": "python.pytest",
                        "rule_id": "test_failure",
                        "category": "test_failure",
                        "file_path": file_path,
                        "title": title,
                        "description": description,
                        "line_start": None,
                        "line_end": None,
                    }
                    fingerprint = finding_fingerprint(
                        identity_input, repository_id=repository_id
                    )
                    instance_id = finding_instance_id(
                        identity_input,
                        fingerprint=fingerprint,
                        execution_id=execution_id,
                        source_artifact_sha256=source_artifact_sha256,
                    )

                    ev = EvidenceItem(
                        evidence_id=ev_id,
                        job_id=job_id,
                        execution_id=execution_id,
                        tool_id="python.pytest",
                        file_path=file_path,
                        line_start=None,
                        line_end=None,
                        raw_ref=f"pytest:{classname}:{name}",
                        normalized_excerpt=issue_msg[:300],
                        source_commit_sha=source_commit_sha,
                        source_artifact_sha256=source_artifact_sha256,
                        created_at=now,
                    )
                    fnd = Finding(
                        finding_id=f_id,
                        job_id=job_id,
                        evidence_id=ev_id,
                        category="test_failure",
                        severity="HIGH",
                        confidence="HIGH",
                        epistemic_status=FindingEpistemicStatus.CONFIRMED_FINDING,
                        title=title,
                        description=description,
                        file_path=file_path,
                        line_start=None,
                        line_end=None,
                        tool_id="python.pytest",
                        tool_version=tool_version,
                        rule_id="test_failure",
                        finding_fingerprint=fingerprint,
                        finding_instance_id=instance_id,
                        source_commit_sha=source_commit_sha,
                        source_artifact_sha256=source_artifact_sha256,
                        created_at=now,
                    )
                    evidence_items.append(ev)
                    findings.append(fnd)

        passed = max(0, total - failures - errors - skipped)
        return total, passed, failures, skipped, errors, findings, evidence_items

    async def execute_tests(
        self,
        job: AnalysisJob,
        plan: AnalysisPlan,
        freeze_result: StaticFreezeResult,
        *,
        snapshot: SnapshotOutput | None = None,
        cancellation_token: CancellationToken | None = None,
    ) -> TestPhaseOutput:
        """
        Execute allowlisted test steps strictly after consent and static freeze verification.
        """
        started_at_phase = datetime.now(UTC).isoformat()

        # 1. Validate mandatory preconditions
        precond_ok, err_code, err_msg = self._validate_preconditions(
            job, plan, freeze_result, cancellation_token
        )
        if not precond_ok:
            # If consent was denied or no steps planned, return cleanly without failure record
            if err_code in ("TEST_CONSENT_DENIED", "NO_TEST_STEPS"):
                return TestPhaseOutput(executions=[], test_executions=[])

            # Precondition failure: record structured failure
            exec_id = f"exec_test_{uuid.uuid4().hex[:12]}"
            fail_id = f"fail_{uuid.uuid4().hex[:12]}"
            finished_at = datetime.now(UTC).isoformat()
            exe_status = (
                ExecutionStatus.CANCELLED
                if err_code == "JOB_CANCELLED"
                else ExecutionStatus.UNAVAILABLE
            )
            exe = ToolExecution(
                execution_id=exec_id,
                job_id=job.job_id,
                tool_id="python.pytest",
                phase="test",
                execution_status=exe_status,
                analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                exit_code=None,
                duration_ms=0,
                started_at=started_at_phase,
                finished_at=finished_at,
            )
            fl = ToolFailure(
                failure_id=fail_id,
                job_id=job.job_id,
                execution_id=exec_id,
                tool_id="python.pytest",
                phase="test",
                execution_status=exe_status,
                analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                exit_code=None,
                epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                failure_reason=f"{err_code}: {err_msg}",
                counts_as_clean=False,
                created_at=finished_at,
            )
            te = TestExecution(
                test_execution_id=f"te_{uuid.uuid4().hex[:12]}",
                job_id=job.job_id,
                execution_id=exec_id,
                tool_id="python.pytest",
                worker_name=job.worker_name,
                resolved_commit_sha=job.resolved_commit_sha,
                execution_status=exe_status,
                analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                test_summary=f"{err_code}: {err_msg}",
                started_at=started_at_phase,
                finished_at=finished_at,
            )
            try:
                self.store.save_test_execution_batch(
                    job_id=job.job_id,
                    executions=[exe],
                    test_executions=[te],
                    failures=[fl],
                    _after_insert_hook=self.store_fault_hook,
                )
            except Exception as persistence_error:
                logger.warning(
                    "test_precondition_failure_persistence_failed",
                    job_id=job.job_id,
                    error_type=type(persistence_error).__name__,
                )

            return TestPhaseOutput(
                executions=[exe],
                test_executions=[te],
                has_inconclusive_or_failed_runner=True,
                payload={"error_code": err_code, "error_summary": err_msg},
            )

        if not plan.test_phase_steps:
            return TestPhaseOutput(executions=[], test_executions=[])

        try:
            valid_manifest_files = self._extract_manifest_files(job, snapshot)
        except TestPreconditionError as exc:
            finished_at = datetime.now(UTC).isoformat()
            exec_id = f"exec_test_{uuid.uuid4().hex[:12]}"
            te_id = f"te_{uuid.uuid4().hex[:12]}"
            fail_id = f"fail_{uuid.uuid4().hex[:12]}"
            exe = ToolExecution(
                execution_id=exec_id,
                job_id=job.job_id,
                tool_id="python.pytest",
                phase="test",
                execution_status=ExecutionStatus.UNAVAILABLE,
                analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                exit_code=None,
                duration_ms=0,
                started_at=started_at_phase,
                finished_at=finished_at,
            )
            fl = ToolFailure(
                failure_id=fail_id,
                job_id=job.job_id,
                execution_id=exec_id,
                tool_id="python.pytest",
                phase="test",
                execution_status=ExecutionStatus.UNAVAILABLE,
                analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                exit_code=None,
                epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,
                failure_reason=f"{exc.error_code}: {exc}",
                counts_as_clean=False,
                created_at=finished_at,
            )
            te = TestExecution(
                test_execution_id=te_id,
                job_id=job.job_id,
                execution_id=exec_id,
                tool_id="python.pytest",
                worker_name=job.worker_name,
                resolved_commit_sha=job.resolved_commit_sha,
                execution_status=ExecutionStatus.UNAVAILABLE,
                analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                test_summary=f"{exc.error_code}: {exc}",
                started_at=started_at_phase,
                finished_at=finished_at,
            )
            try:
                self.store.save_test_execution_batch(
                    job_id=job.job_id,
                    executions=[exe],
                    test_executions=[te],
                    failures=[fl],
                    _after_insert_hook=self.store_fault_hook,
                )
            except Exception as persistence_error:
                logger.warning(
                    "test_snapshot_failure_persistence_failed",
                    job_id=job.job_id,
                    error_type=type(persistence_error).__name__,
                )

            return TestPhaseOutput(
                executions=[exe],
                test_executions=[te],
                has_inconclusive_or_failed_runner=True,
                payload={"error_code": exc.error_code, "error_summary": str(exc)},
            )

        executions: list[ToolExecution] = []
        test_executions: list[TestExecution] = []
        all_failures: list[ToolFailure] = []
        all_findings: list[Finding] = []
        all_evidence: list[EvidenceItem] = []
        created_artifact_files: list[Path] = []
        artifact_manifest: dict[str, str] = {}
        execution_metadata_by_id: dict[str, dict[str, Any]] = {}

        job_art_dir = self.artifacts_dir / job.job_id / "test"
        job_art_dir.mkdir(parents=True, exist_ok=True)

        for step in plan.test_phase_steps:
            if cancellation_token is not None and cancellation_token.is_cancelled:
                finished_at = datetime.now(UTC).isoformat()
                exec_id = f"exec_test_{uuid.uuid4().hex[:12]}"
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    phase="test",
                    execution_status=ExecutionStatus.CANCELLED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=None,
                    started_at=started_at_phase,
                    finished_at=finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    phase="test",
                    execution_status=ExecutionStatus.CANCELLED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=None,
                    epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                    failure_reason="Job cancelled during test phase",
                    counts_as_clean=False,
                    created_at=finished_at,
                )
                te = TestExecution(
                    test_execution_id=f"te_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.CANCELLED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    test_summary="Job cancelled during test phase",
                    started_at=started_at_phase,
                    finished_at=finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                break

            # Validate the test step
            step_valid, step_err_code, step_err_msg = self._validate_test_step(
                step, valid_manifest_files
            )
            if not step_valid:
                finished_at = datetime.now(UTC).isoformat()
                exec_id = f"exec_test_{uuid.uuid4().hex[:12]}"
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    phase="test",
                    execution_status=ExecutionStatus.UNAVAILABLE,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=None,
                    started_at=started_at_phase,
                    finished_at=finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    phase="test",
                    execution_status=ExecutionStatus.UNAVAILABLE,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=None,
                    epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,
                    failure_reason=f"{step_err_code}: {step_err_msg}",
                    counts_as_clean=False,
                    created_at=finished_at,
                )
                te = TestExecution(
                    test_execution_id=f"te_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.UNAVAILABLE,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    test_summary=f"{step_err_code}: {step_err_msg}",
                    started_at=started_at_phase,
                    finished_at=finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                continue

            result_file = step.result_file or "/workspace/results/pytest_junit.xml"
            try:
                _validate_remote_result_path(result_file)
            except ValueError as p_err:
                finished_at = datetime.now(UTC).isoformat()
                exec_id = f"exec_test_{uuid.uuid4().hex[:12]}"
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    phase="test",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=-1,
                    started_at=started_at_phase,
                    finished_at=finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    phase="test",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=-1,
                    epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,
                    failure_reason=f"ARTIFACT_PATH_TRAVERSAL: {p_err}",
                    counts_as_clean=False,
                    created_at=finished_at,
                )
                te = TestExecution(
                    test_execution_id=f"te_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=-1,
                    test_summary=f"ARTIFACT_PATH_TRAVERSAL: {p_err}",
                    started_at=started_at_phase,
                    finished_at=finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                continue

            # Query tool version
            tool_version = ""
            try:
                _c, v_out, _e = await self.client.run_command(
                    job.worker_name,
                    [f"{WORKER_TOOLS_BIN}/pytest", "--version"],
                    timeout_seconds=5,
                )
                if _c == 0 and v_out:
                    tool_version = v_out.strip()
            except Exception as version_error:
                logger.debug(
                    "pytest_version_unavailable",
                    error_type=type(version_error).__name__,
                )

            # Build controlled command
            wrapped_cmd = self._build_controlled_pytest_command(
                step, result_file, valid_manifest_files
            )

            resource_limits_applied = {
                "ulimit_v_kb": str(step.ulimit_v_kb),
                "ulimit_v_status": "APPLIED",
                "ulimit_u": "64",
                "ulimit_u_status": "BEST_EFFORT",
                "per_test_timeout_seconds": str(step.timeout_seconds),
                "timeout_status": "APPLIED",
                "kill_after_seconds": "5",
                "kill_after_status": "APPLIED",
                "max_stdout_bytes": str(self.limits.max_stdout_bytes),
                "max_stderr_bytes": str(self.limits.max_stderr_bytes),
                "max_artifact_bytes": str(MAX_TEST_ARTIFACT_BYTES),
            }

            step_started_at = datetime.now(UTC).isoformat()
            t0 = time.monotonic()
            exec_id = f"exec_test_{uuid.uuid4().hex[:12]}"
            te_id = f"te_{uuid.uuid4().hex[:12]}"

            if self.remote_journal is not None:
                self.remote_journal.begin(
                    execution_id=exec_id,
                    job=job,
                    tool_name="pytest",
                    tool_version=tool_version,
                    command=wrapped_cmd,
                    metadata={
                        "phase": "test",
                        "expected_artifacts": [
                            {
                                "artifact_name": "pytest_junit.xml",
                                "remote_artifact_path": result_file,
                                "artifact_type": "junit_result",
                                "required": True,
                            }
                        ],
                        "local_execution_id_only": True,
                        "remote_query_supported": False,
                    },
                )
            try:
                exit_code, raw_stdout, raw_stderr = await self.client.run_command(
                    job.worker_name,
                    wrapped_cmd,
                    step.timeout_seconds,
                    max_stdout_bytes=self.limits.max_stdout_bytes + 1,
                    max_stderr_bytes=self.limits.max_stderr_bytes + 1,
                )
                duration_ms = int((time.monotonic() - t0) * 1000)
            except Exception as exc:
                if self.remote_journal is not None:
                    self.remote_journal.uncertain(exec_id, type(exc).__name__)
                duration_ms = int((time.monotonic() - t0) * 1000)
                step_finished_at = datetime.now(UTC).isoformat()
                resource_limits_applied["ulimit_u_status"] = "FAILED"
                resource_limits_applied["timeout_status"] = "FAILED"
                execution_metadata_by_id[exec_id] = {
                    "tool_name": "pytest",
                    "tool_version": tool_version,
                    "source_commit_sha": job.resolved_commit_sha,
                    "phase": "test",
                    "command_metadata": {"argv": list(wrapped_cmd)},
                    "termination_reason": "REMOTE_EXECUTION_ERROR",
                    "execution_error_type": type(exc).__name__,
                    "artifact_verification_status": "NOT_AVAILABLE",
                }
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=-1,
                    duration_ms=duration_ms,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=-1,
                    epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,
                    failure_reason=f"Worker command execution exception: {exc}",
                    counts_as_clean=False,
                    created_at=step_finished_at,
                )
                te = TestExecution(
                    test_execution_id=te_id,
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=-1,
                    duration_ms=duration_ms,
                    resource_limits_applied=resource_limits_applied,
                    test_summary=f"Worker execution crash: {exc}",
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                continue

            if self.remote_journal is not None:
                self.remote_journal.completed(exec_id, exit_code)
                self.remote_journal.collecting(exec_id)

            # Check ulimit_u application result from stderr
            ulimit_u_status = "BEST_EFFORT"
            if "REPOMIND_ULIMIT_U:APPLIED" in raw_stderr:
                ulimit_u_status = "APPLIED"
            elif "REPOMIND_ULIMIT_U:UNSUPPORTED" in raw_stderr or (
                "REPOMIND_ULIMIT_U:FAILED" in raw_stderr
                or "cannot modify limit" in raw_stderr.lower()
                or "operation not permitted" in raw_stderr.lower()
            ):
                ulimit_u_status = "UNSUPPORTED"

            # Clean our internal marker from raw_stderr
            cleaned_stderr = raw_stderr
            for marker in (
                "REPOMIND_ULIMIT_U:APPLIED\n",
                "REPOMIND_ULIMIT_U:APPLIED",
                "REPOMIND_ULIMIT_U:UNSUPPORTED\n",
                "REPOMIND_ULIMIT_U:UNSUPPORTED",
                "REPOMIND_ULIMIT_U:FAILED\n",
                "REPOMIND_ULIMIT_U:FAILED",
            ):
                cleaned_stderr = cleaned_stderr.replace(marker, "")

            resource_limits_applied = {
                "ulimit_v_kb": str(step.ulimit_v_kb),
                "ulimit_v_status": "APPLIED",
                "ulimit_u": "64",
                "ulimit_u_status": ulimit_u_status,
                "per_test_timeout_seconds": str(step.timeout_seconds),
                "timeout_status": "APPLIED",
                "kill_after_seconds": "5",
                "kill_after_status": "APPLIED",
                "max_stdout_bytes": str(self.limits.max_stdout_bytes),
                "max_stderr_bytes": str(self.limits.max_stderr_bytes),
                "max_artifact_bytes": str(MAX_TEST_ARTIFACT_BYTES),
            }

            stdout, trunc_out = _truncate_text(raw_stdout, self.limits.max_stdout_bytes)
            stderr, trunc_err = _truncate_text(cleaned_stderr, self.limits.max_stderr_bytes)
            step_finished_at = datetime.now(UTC).isoformat()

            try:
                stream_artifacts = _persist_execution_streams(
                    artifacts_root=self.artifacts_dir.resolve(),
                    job_art_dir=job_art_dir,
                    execution_id=exec_id,
                    stdout=stdout,
                    stderr=stderr,
                    created_tracker=created_artifact_files,
                    pending_cleanup=self.pending_cleanup_files,
                    cleanup_warnings=self.cleanup_warnings,
                    write_fault_hook=self.write_fault_hook,
                )
                execution_metadata_by_id[exec_id] = {
                    "tool_name": "pytest",
                    "tool_version": tool_version,
                    "source_commit_sha": job.resolved_commit_sha,
                    "phase": "test",
                    "command_metadata": {
                        "argv": list(wrapped_cmd),
                        "timeout_seconds": step.timeout_seconds,
                        "resource_limits": resource_limits_applied,
                    },
                    "exit_code": exit_code,
                    "duration_ms": duration_ms,
                    "timeout_status": exit_code == 124,
                    "termination_reason": (
                        "TIMEOUT" if exit_code == 124 else "NORMAL_EXIT" if exit_code in (0, 1, 2, 5)
                        else f"ABNORMAL_EXIT_{exit_code}"
                    ),
                    "stdout_truncated": trunc_out,
                    "stderr_truncated": trunc_err,
                    "stdout_bytes_captured": len(stdout.encode("utf-8")),
                    "stderr_bytes_captured": len(stderr.encode("utf-8")),
                    "stdout_bytes_received": len(raw_stdout.encode("utf-8", errors="replace")),
                    "stderr_bytes_received": len(raw_stderr.encode("utf-8", errors="replace")),
                    "parser_status": "NOT_RUN",
                    "artifact_verification_status": "SHA256_VERIFIED",
                    "artifacts": stream_artifacts,
                }
            except Exception as stream_error:
                raise RuntimeError(
                    f"TEST_OUTPUT_STREAM_PERSISTENCE_FAILED: {type(stream_error).__name__}"
                ) from stream_error

            # Check cancellation right after command execution
            if cancellation_token is not None and cancellation_token.is_cancelled:
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.CANCELLED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.CANCELLED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                    failure_reason="Job cancelled during test execution",
                    counts_as_clean=False,
                    created_at=step_finished_at,
                )
                te = TestExecution(
                    test_execution_id=te_id,
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.CANCELLED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    resource_limits_applied=resource_limits_applied,
                    test_summary="Job cancelled during test execution",
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                break

            # Handle timeout
            if exit_code == 124:
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.TIMED_OUT,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=124,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.TIMED_OUT,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=124,
                    epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                    failure_reason=f"Test runner timed out (exit code 124) after {step.timeout_seconds}s",
                    counts_as_clean=False,
                    created_at=step_finished_at,
                )
                te = TestExecution(
                    test_execution_id=te_id,
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.TIMED_OUT,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=124,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    resource_limits_applied=resource_limits_applied,
                    test_summary=f"Timeout after {step.timeout_seconds}s",
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                continue

            # Handle abnormal crash exit codes (not 0, 1, 2, 5)
            # Pytest standard exit codes: 0 (all passed), 1 (tests failed), 2 (interrupted),
            # 3 (internal error), 4 (usage error), 5 (no tests collected).
            if exit_code not in (0, 1, 2, 5):
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,
                    failure_reason=f"Test runner crashed with exit code {exit_code}: {stderr[:200] if stderr else 'abnormal termination'}",
                    counts_as_clean=False,
                    created_at=step_finished_at,
                )
                te = TestExecution(
                    test_execution_id=te_id,
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    resource_limits_applied=resource_limits_applied,
                    test_summary=f"Crash exit code {exit_code}",
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                continue

            # Pytest exit code 5: No tests collected
            if exit_code == 5:
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.NO_TESTS_COLLECTED,
                    exit_code=5,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                te = TestExecution(
                    test_execution_id=te_id,
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.NO_TESTS_COLLECTED,
                    exit_code=5,
                    tests_total=0,
                    tests_passed=0,
                    tests_failed=0,
                    tests_skipped=0,
                    tests_errors=0,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    resource_limits_applied=resource_limits_applied,
                    test_summary="No tests collected by pytest (exit code 5)",
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                continue

            # Collect JUnit XML artifact from Worker
            xml_bytes = b""
            xml_truncated = False
            collection_err: str | None = None
            try:
                xml_bytes, xml_truncated = await self.transfer.collect_bounded_file(
                    sprite_name=job.worker_name,
                    remote_path=result_file,
                    max_bytes=MAX_TEST_ARTIFACT_BYTES,
                )
            except Exception as exc:
                collection_err = str(exc)

            if collection_err is not None or not xml_bytes:
                fail_msg = f"ARTIFACT_COLLECTION_FAILED: Could not collect '{result_file}': {collection_err or 'file empty or not found'}"
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                    failure_reason=fail_msg,
                    counts_as_clean=False,
                    created_at=step_finished_at,
                )
                te = TestExecution(
                    test_execution_id=te_id,
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    resource_limits_applied=resource_limits_applied,
                    test_summary=fail_msg,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                continue

            # Reject oversized XML artifact
            if xml_truncated:
                oversized_msg = (
                    f"OVERSIZED_JUNIT_XML: Result artifact '{result_file}' exceeded "
                    f"maximum limit of {MAX_TEST_ARTIFACT_BYTES} bytes"
                )
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                    failure_reason=oversized_msg,
                    counts_as_clean=False,
                    created_at=step_finished_at,
                )
                te = TestExecution(
                    test_execution_id=te_id,
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    resource_limits_applied=resource_limits_applied,
                    test_summary=oversized_msg,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                continue

            # Parse JUnit XML
            try:
                (
                    total,
                    passed,
                    failed,
                    skipped,
                    err_count,
                    step_findings,
                    step_evidence,
                ) = self._parse_junit_xml(
                    xml_bytes,
                    job.job_id,
                    exec_id,
                    tool_version,
                    valid_manifest_files,
                    repository_id=job.repo,
                    source_commit_sha=job.resolved_commit_sha,
                    source_artifact_sha256=hashlib.sha256(xml_bytes).hexdigest(),
                )
            except Exception as p_err:
                malformed_msg = f"MALFORMED_JUNIT_XML: Failed to parse XML from '{result_file}': {p_err}"
                exe = ToolExecution(
                    execution_id=exec_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="test",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                    failure_reason=malformed_msg,
                    counts_as_clean=False,
                    created_at=step_finished_at,
                )
                te = TestExecution(
                    test_execution_id=te_id,
                    job_id=job.job_id,
                    execution_id=exec_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    worker_name=job.worker_name,
                    resolved_commit_sha=job.resolved_commit_sha,
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    resource_limits_applied=resource_limits_applied,
                    test_summary=malformed_msg,
                    started_at=step_started_at,
                    finished_at=step_finished_at,
                )
                executions.append(exe)
                test_executions.append(te)
                all_failures.append(fl)
                continue

            # Write raw artifact atomically to Control Plane artifacts directory
            art_local_name = f"pytest_junit_{uuid.uuid4().hex[:8]}.xml"
            art_local_path = job_art_dir / art_local_name
            if self.remote_journal is not None:
                journal_row = self.store.get_remote_execution(exec_id)
                if journal_row is None:
                    raise RuntimeError("Remote execution journal row disappeared")
                await self.remote_journal.publish_manifest(
                    execution=journal_row,
                    artifacts=[
                        {
                            "artifact_name": art_local_name,
                            "remote_artifact_path": result_file,
                            "artifact_type": "junit_result",
                            "data": xml_bytes,
                            "local_path": str(art_local_path),
                        }
                    ],
                )
            _atomic_write_artifact(
                art_local_path,
                xml_bytes,
                created_artifact_files,
                pending_cleanup=self.pending_cleanup_files,
                write_fault_hook=self.write_fault_hook,
            )

            art_sha = hashlib.sha256(xml_bytes).hexdigest()
            sha_sidecar_path = job_art_dir / f"{art_local_name}.sha256"
            _atomic_write_artifact(
                sha_sidecar_path,
                f"{art_sha}  {art_local_name}\n".encode(),
                created_artifact_files,
                pending_cleanup=self.pending_cleanup_files,
                write_fault_hook=self.write_fault_hook,
            )
            artifact_manifest[art_local_name] = art_sha
            execution_metadata_by_id[exec_id]["parser_status"] = "SUCCESS"
            execution_metadata_by_id[exec_id]["artifacts"].extend(
                [
                    {
                        "kind": "test_result",
                        "path": str(art_local_path),
                        "size_bytes": len(xml_bytes),
                        "sha256": art_sha,
                    },
                    {
                        "kind": "test_result_sha256",
                        "path": str(sha_sidecar_path),
                        "size_bytes": sha_sidecar_path.stat().st_size,
                        "sha256": hashlib.sha256(sha_sidecar_path.read_bytes()).hexdigest(),
                    },
                ]
            )

            if self.sidecar_fault_hook is not None:
                self.sidecar_fault_hook(sha_sidecar_path)

            # Determine outcome
            if total == 0:
                step_outcome = AnalysisOutcome.NO_TESTS_COLLECTED
                test_outcome = AnalysisOutcome.NO_TESTS_COLLECTED
            elif failed > 0 or err_count > 0:
                step_outcome = AnalysisOutcome.FAIL
                test_outcome = AnalysisOutcome.FAIL
            else:
                step_outcome = AnalysisOutcome.PASS
                test_outcome = AnalysisOutcome.PASS

            summary_str = f"pytest: {total} total, {passed} passed, {failed} failed, {err_count} errors, {skipped} skipped"

            exe = ToolExecution(
                execution_id=exec_id,
                job_id=job.job_id,
                tool_id=step.tool_id,
                tool_version=tool_version,
                phase="test",
                execution_status=ExecutionStatus.COMPLETED,
                analysis_outcome=step_outcome,
                exit_code=exit_code,
                duration_ms=duration_ms,
                stdout_truncated=trunc_out,
                stderr_truncated=trunc_err,
                artifact_path=str(art_local_path),
                artifact_sha256=art_sha,
                started_at=step_started_at,
                finished_at=step_finished_at,
            )
            executions.append(exe)

            te = TestExecution(
                test_execution_id=te_id,
                job_id=job.job_id,
                execution_id=exec_id,
                tool_id=step.tool_id,
                tool_version=tool_version,
                worker_name=job.worker_name,
                resolved_commit_sha=job.resolved_commit_sha,
                execution_status=ExecutionStatus.COMPLETED,
                analysis_outcome=test_outcome,
                exit_code=exit_code,
                tests_total=total,
                tests_passed=passed,
                tests_failed=failed,
                tests_skipped=skipped,
                tests_errors=err_count,
                duration_ms=duration_ms,
                stdout_truncated=trunc_out,
                stderr_truncated=trunc_err,
                artifact_path=str(art_local_path),
                artifact_sha256=art_sha,
                resource_limits_applied=resource_limits_applied,
                test_summary=summary_str,
                started_at=step_started_at,
                finished_at=step_finished_at,
            )
            test_executions.append(te)

            if step_outcome == AnalysisOutcome.FAIL:
                all_findings.extend(step_findings)
                all_evidence.extend(step_evidence)

        # Durably persist test-phase execution batch into SQLite
        try:
            executions = [
                execution.model_copy(
                    update={
                        "execution_metadata": execution_metadata_by_id.get(
                            execution.execution_id, {}
                        )
                    }
                )
                for execution in executions
            ]
            self.store.save_test_execution_batch(
                job_id=job.job_id,
                executions=executions,
                test_executions=test_executions,
                evidence_items=all_evidence,
                findings=all_findings,
                failures=all_failures,
                _after_insert_hook=self.store_fault_hook,
            )
        except Exception as exc:
            # Atomic rollback: preserve already published artifacts for reconciler per D6.5.7/D6.5.9
            safe_rollback_artifacts(
                created_artifact_files,
                job_art_dir,
                preserve_published=True,
                cleanup_fault_hook=self.cleanup_fault_hook,
            )
            raise RuntimeError(f"SQLITE_COMMIT_ERROR: Failed to commit test execution records: {exc}") from exc

        if self.remote_journal is not None:
            for execution in executions:
                if self.store.get_remote_execution(execution.execution_id) is None:
                    continue
                manifest = self.store.get_remote_artifact_manifest(
                    execution.execution_id
                )
                if manifest is None and execution.exit_code != 5:
                    continue
                try:
                    self.remote_journal.mark_published_and_verified(
                        execution.execution_id,
                        no_artifacts_expected=execution.exit_code == 5,
                    )
                except Exception:
                    # Leave the journal incomplete so cleanup preserves the Worker for recovery.
                    continue

        # Retry cleanup of any pending temporary files after successful commit
        if self.pending_cleanup_files:
            retry_cleanup_pending(self.pending_cleanup_files)

        has_inconclusive_or_failed = any(
            te.analysis_outcome in (AnalysisOutcome.FAIL, AnalysisOutcome.INCONCLUSIVE)
            or te.execution_status != ExecutionStatus.COMPLETED
            for te in test_executions
        ) or bool(all_failures)

        return TestPhaseOutput(
            executions=executions,
            test_executions=test_executions,
            has_inconclusive_or_failed_runner=has_inconclusive_or_failed,
            payload={
                "artifact_sha256_manifest": artifact_manifest,
                "findings_count": len(all_findings),
                "failures_count": len(all_failures),
            },
        )
