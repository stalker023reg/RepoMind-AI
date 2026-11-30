"""Stage 8 normalization, provenance validation, deduplication and artifact checks."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Any

from repomind.evidence.models import EvidenceBundle
from repomind.jobs.models import AnalysisJob
from repomind.pipeline.interfaces import (
    EvidenceCollectionOutput,
    SnapshotOutput,
    StaticPhaseOutput,
    TestPhaseOutput,
)
from repomind.pipeline.models import AnalysisPlan, Finding
from repomind.snapshots.manifest import verify_snapshot_manifest
from repomind.snapshots.models import RepositorySnapshot


class EvidenceValidationError(ValueError):
    """Raised when persisted evidence cannot be proven to belong to this job snapshot."""


def _safe_repo_path(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not value
        or "\\" in value
        or "\x00" in value
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or path.as_posix() != value
    ):
        raise EvidenceValidationError(f"Unsafe evidence repository path: {value!r}")
    return value


class EvidenceCollector:
    """Build a bounded and provenance-checked Stage 8 bundle from frozen store records."""

    def __init__(
        self,
        *,
        store: Any,
        artifact_root: str | Path | None = None,
        artifact_roots: list[str | Path] | None = None,
        max_artifact_bytes: int = 2_000_000,
    ) -> None:
        self.store = store
        if artifact_roots is not None:
            roots = artifact_roots
        elif artifact_root is not None:
            roots = [artifact_root]
        else:
            db_parent = Path(store.db_path).resolve().parent
            roots = [
                db_parent / "repomind_artifacts",
                db_parent / "artifacts",
                Path("data/artifacts"),
            ]
        self.artifact_roots = tuple(Path(root).resolve() for root in roots)
        self.max_artifact_bytes = max_artifact_bytes

    def _resolve_artifact_path(self, path_value: str) -> Path:
        declared = Path(path_value)
        if declared.is_symlink():
            raise EvidenceValidationError("Tool artifact must not be a symlink")
        candidate = declared.resolve()
        matching_roots = [
            root for root in self.artifact_roots if candidate.is_relative_to(root)
        ]
        if not matching_roots:
            raise EvidenceValidationError("Tool artifact path escapes artifact root")
        root = max(matching_roots, key=lambda item: len(item.parts))
        current = declared.absolute()
        while current != current.parent:
            if current.is_symlink():
                raise EvidenceValidationError("Tool artifact path traverses a symlink")
            if current.resolve() == root:
                break
            current = current.parent
        return candidate

    def _verify_artifact(self, descriptor: dict[str, Any], tool_id: str) -> bytes | None:
        path_value = descriptor.get("path")
        expected_size = descriptor.get("size_bytes")
        expected_sha = descriptor.get("sha256")
        if (
            not isinstance(path_value, str)
            or not path_value
            or not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size < 0
            or not isinstance(expected_sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_sha)
        ):
            raise EvidenceValidationError("Artifact descriptor is malformed")
        candidate = self._resolve_artifact_path(path_value)
        if not candidate.is_file():
            return None
        if candidate.stat().st_size > self.max_artifact_bytes:
            raise EvidenceValidationError(f"Artifact exceeds byte limit for {tool_id}")
        with candidate.open("rb") as artifact_file:
            data = artifact_file.read(self.max_artifact_bytes + 1)
        if len(data) > self.max_artifact_bytes:
            raise EvidenceValidationError(f"Artifact exceeds byte limit for {tool_id}")
        if len(data) != expected_size:
            raise EvidenceValidationError(f"Artifact size mismatch for {tool_id}")
        if hashlib.sha256(data).hexdigest() != expected_sha:
            raise EvidenceValidationError(f"Artifact SHA-256 mismatch for {tool_id}")
        return data

    async def collect_and_normalize(
        self,
        job: AnalysisJob,
        static_output: StaticPhaseOutput,
        test_output: TestPhaseOutput | None,
        snapshot: SnapshotOutput | None = None,
        plan: AnalysisPlan | None = None,
    ) -> EvidenceCollectionOutput:
        if snapshot is None or not isinstance(snapshot.payload, RepositorySnapshot):
            raise EvidenceValidationError(
                "Verified snapshot contents are required to normalize evidence"
            )
        snap = snapshot.payload
        if (snap.job_id, snap.repo, snap.commit_sha, snap.snapshot_sha256) != (
            job.job_id,
            job.repo,
            job.resolved_commit_sha,
            snapshot.snapshot_sha256,
        ):
            raise EvidenceValidationError(
                "Snapshot provenance does not match analysis job"
            )
        if not verify_snapshot_manifest(
            snap.manifest,
            snap.files,
            expected_repo=job.repo,
            expected_commit_sha=job.resolved_commit_sha,
            expected_stripped_entries=snap.stripped_entries,
        ):
            raise EvidenceValidationError(
                "Snapshot manifest failed full content verification"
            )
        if (
            static_output.freeze_result.job_id != job.job_id
            or not static_output.freeze_result.freeze_succeeded
        ):
            raise EvidenceValidationError(
                "Static evidence freeze is missing or belongs to another job"
            )
        persisted_snapshot = self.store.get_snapshot_for_job(job.job_id)
        if (
            persisted_snapshot is None
            or persisted_snapshot.get("snapshot_id") != snap.snapshot_id
            or persisted_snapshot.get("snapshot_sha256") != snap.snapshot_sha256
            or persisted_snapshot.get("repo") != job.repo
            or persisted_snapshot.get("commit_sha") != job.resolved_commit_sha
        ):
            raise EvidenceValidationError(
                "Persisted snapshot binding does not match verified snapshot"
            )

        executions = self.store.list_tool_executions(job.job_id)
        execution_map = {e.execution_id: e for e in executions}
        test_executions = self.store.list_test_executions(job.job_id)
        evidence = self.store.list_pipeline_evidence_items(job.job_id)
        findings = self.store.list_findings(job.job_id)
        failures = self.store.list_tool_failures(job.job_id)
        warnings: list[str] = []
        artifact_integrity_failures: list[dict[str, str]] = []
        invalid_artifact_execution_ids: set[str] = set()

        def record_artifact_failure(
            execution: Any, descriptor: dict[str, Any], reason: str
        ) -> None:
            invalid_artifact_execution_ids.add(execution.execution_id)
            artifact_integrity_failures.append(
                {
                    "tool_id": execution.tool_id,
                    "kind": str(descriptor.get("kind", "primary"))[:80],
                    "failure": reason[:240],
                }
            )
            warnings.append(
                f"Artifact integrity failure for {execution.tool_id}: {reason[:160]}"
            )

        # Require the durable store to contain every record returned by this run.
        static_execution_ids = {e.execution_id for e in static_output.executions}
        test_execution_ids: set[str] = set()
        expected_ids = set(static_execution_ids)
        if test_output:
            test_execution_ids = {e.execution_id for e in test_output.executions}
            if expected_ids.intersection(test_execution_ids):
                raise EvidenceValidationError(
                    "Static and test phase execution IDs must be distinct"
                )
            expected_ids.update(test_execution_ids)
            expected_test_ids = {
                item.test_execution_id for item in test_output.test_executions
            }
            stored_test_ids = {item.test_execution_id for item in test_executions}
            if expected_test_ids != stored_test_ids:
                raise EvidenceValidationError(
                    "Durable test execution records do not match test phase output"
                )
        elif test_executions:
            raise EvidenceValidationError(
                "Test execution records exist although this job did not run the test phase"
            )
        missing = expected_ids - execution_map.keys()
        if missing:
            raise EvidenceValidationError(
                f"Execution records missing from durable store: {sorted(missing)}"
            )
        if set(execution_map) - expected_ids:
            raise EvidenceValidationError(
                "Durable execution records do not match the completed pipeline phases"
            )
        if len(executions) != len(execution_map):
            raise EvidenceValidationError("Duplicate durable execution IDs are invalid")

        for execution in executions:
            if execution.job_id != job.job_id:
                raise EvidenceValidationError("Execution has cross-job provenance")
            expected_phase = (
                "static"
                if execution.execution_id in static_execution_ids
                else "test"
                if execution.execution_id in test_execution_ids
                else None
            )
            if execution.phase != expected_phase:
                raise EvidenceValidationError(
                    "Execution phase does not match its pipeline phase output"
                )
            if execution.artifact_path:
                if "\x00" in execution.artifact_path:
                    raise EvidenceValidationError("Tool artifact path is unsafe")
                declared_artifact = Path(execution.artifact_path)
                self._resolve_artifact_path(execution.artifact_path)
                if not declared_artifact.is_file():
                    record_artifact_failure(
                        execution,
                        {"kind": "primary"},
                        "Committed artifact is missing",
                    )
                else:
                    descriptor = {
                        "path": execution.artifact_path,
                        "size_bytes": declared_artifact.stat().st_size,
                        "sha256": execution.artifact_sha256,
                    }
                    try:
                        self._verify_artifact(descriptor, execution.tool_id)
                    except EvidenceValidationError as exc:
                        if "SHA-256 mismatch" not in str(exc) and "size mismatch" not in str(exc):
                            raise
                        record_artifact_failure(execution, {"kind": "primary"}, str(exc))
            artifact_descriptors = execution.execution_metadata.get("artifacts", [])
            if not isinstance(artifact_descriptors, list):
                raise EvidenceValidationError("Execution artifact manifest is malformed")
            for descriptor in artifact_descriptors:
                if not isinstance(descriptor, dict):
                    raise EvidenceValidationError("Execution artifact descriptor is malformed")
                try:
                    verified = self._verify_artifact(descriptor, execution.tool_id)
                except EvidenceValidationError as exc:
                    if "SHA-256 mismatch" not in str(exc) and "size mismatch" not in str(exc):
                        raise
                    record_artifact_failure(execution, descriptor, str(exc))
                    continue
                if verified is None:
                    record_artifact_failure(
                        execution,
                        descriptor,
                        "Committed artifact is missing",
                    )

        if test_executions and not job.task_config.allow_tests:
            raise EvidenceValidationError(
                "Persisted test execution is forbidden without explicit job consent"
            )
        for test_execution in test_executions:
            parent = execution_map.get(test_execution.execution_id)
            if (
                test_execution.job_id != job.job_id
                or test_execution.resolved_commit_sha != job.resolved_commit_sha
                or parent is None
                or parent.phase != "test"
                or parent.tool_id != test_execution.tool_id
            ):
                raise EvidenceValidationError(
                    "Test execution provenance does not match the authorized job execution"
                )

        all_evidence_by_id = {e.evidence_id: e for e in evidence}
        if len(all_evidence_by_id) != len(evidence):
            raise EvidenceValidationError("Duplicate evidence IDs are invalid")
        evidence_by_id = {
            e.evidence_id: e
            for e in evidence
            if e.execution_id not in invalid_artifact_execution_ids
        }
        all_evidence_ids = set(all_evidence_by_id)
        valid_findings: list[Finding] = []
        seen: set[tuple[str, str, str, int | None, int | None, str, str]] = set()
        valid_evidence_items = [
            item
            for item in evidence
            if item.execution_id not in invalid_artifact_execution_ids
        ]
        for item in evidence:
            path = _safe_repo_path(item.file_path)
            if item.job_id != job.job_id or item.execution_id not in execution_map:
                raise EvidenceValidationError("Evidence item provenance is invalid")
            execution = execution_map[item.execution_id]
            if execution.tool_id != item.tool_id or path not in snap.files:
                raise EvidenceValidationError(
                    "Evidence item does not match execution or verified snapshot"
                )
            if (
                item.line_end is not None
                and item.line_start is not None
                and item.line_end < item.line_start
            ):
                raise EvidenceValidationError("Evidence line range is reversed")
            if item.source_commit_sha and item.source_commit_sha != job.resolved_commit_sha:
                raise EvidenceValidationError("Evidence source commit does not match snapshot")
            if (
                item.source_artifact_sha256
                and execution.artifact_sha256
                and item.source_artifact_sha256 != execution.artifact_sha256
            ):
                raise EvidenceValidationError(
                    "Evidence source artifact hash is inconsistent"
                )

        for finding in findings:
            key = (
                finding.tool_id,
                finding.file_path,
                finding.rule_id,
                finding.line_start,
                finding.line_end,
                finding.title,
                finding.description,
            )
            if key in seen:
                continue
            seen.add(key)
            evidence_item = evidence_by_id.get(finding.evidence_id)
            if (
                evidence_item is None
                and finding.evidence_id in all_evidence_ids
            ):
                # The source execution artifact did not pass byte/size verification.
                continue
            if (
                finding.job_id != job.job_id
                or evidence_item is None
                or finding.file_path != evidence_item.file_path
                or finding.tool_id != evidence_item.tool_id
                or finding.evidence_id not in evidence_by_id
            ):
                raise EvidenceValidationError(
                    "Finding is not grounded in a validated evidence item"
                )
            if (
                finding.source_commit_sha
                and finding.source_commit_sha != job.resolved_commit_sha
            ):
                raise EvidenceValidationError("Finding source commit does not match snapshot")
            if (
                finding.source_artifact_sha256
                and finding.source_artifact_sha256 != evidence_item.source_artifact_sha256
            ):
                raise EvidenceValidationError("Finding source artifact does not match its evidence")
            valid_findings.append(finding)

        for failure in failures:
            if (
                failure.job_id != job.job_id
                or failure.execution_id not in execution_map
                or failure.phase != execution_map[failure.execution_id].phase
            ):
                raise EvidenceValidationError("Tool failure provenance is invalid")

        skipped: list[dict[str, str]] = []
        # Planned disabled tools are intentionally represented as skips, never failures.
        if plan and not job.task_config.allow_tests:
            skipped = [
                {
                    "tool_id": item.tool_id,
                    "reason_code": item.reason_code,
                    "explanation": item.explanation,
                }
                for item in plan.skipped_tools
            ]

        bundle = EvidenceBundle(
            job_id=job.job_id,
            repo=job.repo,
            commit_sha=job.resolved_commit_sha,
            snapshot_sha256=snap.snapshot_sha256,
            executions=executions,
            test_executions=test_executions,
            evidence_items=valid_evidence_items,
            findings=valid_findings,
            tool_failures=failures,
            skipped_tools=skipped,
            warnings=warnings,
        )
        discovery = self.store.get_discovery_for_job(job.job_id)
        payload = bundle.model_dump(mode="json")
        payload["artifact_integrity_failures"] = artifact_integrity_failures
        for finding in payload["findings"]:
            file_path = finding.get("file_path")
            line_start = finding.get("line_start")
            line_end = finding.get("line_end") or line_start
            source = snap.files.get(file_path) if isinstance(file_path, str) else None
            snippet = ""
            if source is not None and isinstance(line_start, int) and line_start > 0:
                lines = source.decode("utf-8", errors="replace").splitlines()
                if line_start <= len(lines):
                    end = line_end if isinstance(line_end, int) else line_start
                    snippet = "\n".join(lines[line_start - 1 : min(end, line_start + 4)])[:1200]
            finding["source_snippet"] = snippet
            finding["source_commit_sha"] = job.resolved_commit_sha
        payload["discovery"] = discovery or {}
        tool_statuses: list[dict[str, str]] = []
        for execution in executions:
            status = "AVAILABLE"
            reason = "Execution completed and was parsed without integrity failures."
            if execution.exit_code == 127:
                status = "NOT_INSTALLED"
                reason = "The tool executable was not found in the isolated Worker."
            elif (
                execution.execution_status.value != "COMPLETED"
                or execution.analysis_outcome.value == "INCONCLUSIVE"
            ):
                status = "EXECUTION_FAILED"
                parser_status = execution.execution_metadata.get("parser_status")
                reason = (
                    f"Result parser status: {parser_status}."
                    if parser_status not in (None, "SUCCESS", "NOT_RUN", "NOT_APPLICABLE")
                    else str(
                        execution.execution_metadata.get(
                            "termination_reason",
                            "Execution or result validation was incomplete.",
                        )
                    )
                )
            if execution.execution_id in invalid_artifact_execution_ids:
                status = "EXECUTION_FAILED"
                reason = "Artifact failed post-commit size/SHA-256 verification."
            elif execution.execution_metadata.get("artifact_verification_status") not in (
                None,
                "SHA256_VERIFIED",
            ):
                status = "EXECUTION_FAILED"
                reason = "Artifact persistence or integrity verification did not succeed."
            tool_statuses.append(
                {
                    "tool_id": execution.tool_id,
                    "status": status,
                    "reason": str(reason)[:300],
                }
            )
        if plan is not None:
            for unavailable_tool in plan.unavailable_tools:
                if unavailable_tool.reason_code == "INCONCLUSIVE_UNSAFE_CONFIGURATION":
                    status = "CONFIGURATION_ERROR"
                elif unavailable_tool.reason_code == "DEFERRED_UNPROVISIONED_TOOLCHAIN":
                    status = "NOT_INSTALLED"
                elif unavailable_tool.reason_code.startswith("RESOURCE_BUDGET_"):
                    status = "CONFIGURATION_ERROR"
                else:
                    status = "UNSUPPORTED"
                tool_statuses.append(
                    {
                        "tool_id": unavailable_tool.tool_id,
                        "status": status,
                        "reason": unavailable_tool.reason_code,
                    }
                )
            for skipped_tool in plan.skipped_tools:
                tool_statuses.append(
                    {
                        "tool_id": skipped_tool.tool_id,
                        "status": "SKIPPED",
                        "reason": skipped_tool.reason_code,
                    }
                )
        payload["tool_statuses"] = tool_statuses
        if plan is not None:
            payload["skipped_tools"] = [
                item.model_dump(mode="json") for item in plan.skipped_tools
            ]
            payload["unavailable_tools"] = [
                item.model_dump(mode="json") for item in plan.unavailable_tools
            ]
            if plan.unavailable_tools:
                warnings.extend(
                    f"Tool unavailable: {item.tool_id} ({item.reason_code})"
                    for item in plan.unavailable_tools
                )
        return EvidenceCollectionOutput(
            has_warnings=bool(warnings or failures), warnings=warnings, payload=payload
        )
