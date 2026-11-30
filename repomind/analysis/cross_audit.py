"""Coverage-aware comparison of two explicitly selected RepoMind audits."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from repomind.analysis.identity import finding_fingerprint, normalize_finding_path


class FindingChange(StrEnum):
    NEW = "NEW"
    PERSISTING = "PERSISTING"
    RESOLVED = "RESOLVED"
    REAPPEARED = "REAPPEARED"
    CHANGED = "CHANGED"
    NEEDS_REVIEW = "NEEDS_REVIEW"


@dataclass(frozen=True)
class ScannerCoverage:
    """Evidence that one scanner ran successfully on a set of repository paths."""

    tool_id: str
    tool_version: str
    status: str
    parser_status: str
    artifact_verification_status: str
    scanned_paths: frozenset[str] = field(default_factory=frozenset)
    coverage_complete: bool = False
    command_fingerprint: str = ""

    @property
    def usable(self) -> bool:
        return (
            self.status == "COMPLETED"
            and self.parser_status in {"SUCCESS", "TEXT_DIAGNOSTICS"}
            and self.artifact_verification_status == "SHA256_VERIFIED"
            and self.coverage_complete
        )


@dataclass(frozen=True)
class AuditSnapshot:
    job_id: str
    repository_id: str
    commit_sha: str
    status: str
    findings: tuple[Mapping[str, Any], ...]
    scanner_coverage: tuple[ScannerCoverage, ...]
    report_integrity_verified: bool = True
    snapshot_integrity_verified: bool = True


@dataclass(frozen=True)
class FindingChangeRecord:
    category: FindingChange
    finding_fingerprint: str
    baseline_finding: Mapping[str, Any] | None
    current_finding: Mapping[str, Any] | None
    changed_fields: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category.value,
            "finding_fingerprint": self.finding_fingerprint,
            "baseline_finding": dict(self.baseline_finding)
            if self.baseline_finding
            else None,
            "current_finding": dict(self.current_finding)
            if self.current_finding
            else None,
            "changed_fields": list(self.changed_fields),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CrossAuditReport:
    baseline_job_id: str
    baseline_commit_sha: str
    current_job_id: str
    current_commit_sha: str
    repository_id: str
    changes: tuple[FindingChangeRecord, ...]
    coverage: Mapping[str, Any]
    scanner_compatibility: tuple[Mapping[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        counts = {category.value: 0 for category in FindingChange}
        for change in self.changes:
            counts[change.category.value] += 1
        return {
            "schema_version": 1,
            "baseline_job_id": self.baseline_job_id,
            "baseline_commit_sha": self.baseline_commit_sha,
            "current_job_id": self.current_job_id,
            "current_commit_sha": self.current_commit_sha,
            "repository_id": self.repository_id,
            "summary": counts,
            "changes": [change.to_dict() for change in self.changes],
            "coverage_comparison": dict(self.coverage),
            "scanner_compatibility": [
                dict(item) for item in self.scanner_compatibility
            ],
        }


_SUCCESSFUL_JOB_STATES = {"COMPLETED", "COMPLETED_WITH_WARNINGS"}
_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")


def _normalized_fingerprint(finding: Mapping[str, Any], repository_id: str) -> str:
    value = finding.get("finding_fingerprint")
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
        return value
    return finding_fingerprint(finding, repository_id=repository_id)


def _related_key(finding: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(finding.get("tool_id", "")).casefold(),
        str(finding.get("rule_id", "")).casefold(),
        "",
    )


def _changed_fields(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> tuple[str, ...]:
    fields = (
        "severity",
        "confidence",
        "file_path",
        "line_start",
        "line_end",
        "title",
        "description",
        "evidence_id",
        "source_artifact_sha256",
    )
    return tuple(field for field in fields if left.get(field) != right.get(field))


def _coverage_for(
    audit: AuditSnapshot, finding: Mapping[str, Any]
) -> ScannerCoverage | None:
    path = normalize_finding_path(finding.get("file_path"))
    tool_id = str(finding.get("tool_id", ""))
    return next(
        (
            item
            for item in audit.scanner_coverage
            if item.tool_id == tool_id and item.usable and path in item.scanned_paths
        ),
        None,
    )


def _compatible_coverage(
    baseline: AuditSnapshot, current: AuditSnapshot, finding: Mapping[str, Any]
) -> tuple[bool, str]:
    old = next(
        (x for x in baseline.scanner_coverage if x.tool_id == finding.get("tool_id")),
        None,
    )
    new = _coverage_for(current, finding)
    if old is None or new is None:
        return (
            False,
            "scanner unavailable, failed, or relevant path not verified as scanned",
        )
    old_path = normalize_finding_path(finding.get("file_path"))
    if not old.usable or old_path not in old.scanned_paths:
        return False, "baseline scanner evidence is incomplete"
    if old.tool_version != new.tool_version:
        return False, "scanner versions differ"
    if (
        old.command_fingerprint
        and new.command_fingerprint
        and old.command_fingerprint != new.command_fingerprint
    ):
        return False, "scanner command/configuration differs"
    return (
        True,
        "same scanner version/configuration passed with verified evidence and path coverage",
    )


def compare_audits(
    baseline: AuditSnapshot,
    current: AuditSnapshot,
    *,
    history: Iterable[AuditSnapshot] = (),
) -> CrossAuditReport:
    """Compare two explicit same-repository audits without inferring unsupported resolution."""
    if not baseline.job_id or not current.job_id or baseline.job_id == current.job_id:
        raise ValueError("Baseline and current audit must be distinct explicit jobs")
    if (
        baseline.repository_id.strip().casefold()
        != current.repository_id.strip().casefold()
    ):
        raise ValueError("Cross-audit comparison requires the same repository")
    if not _SHA_RE.fullmatch(baseline.commit_sha) or not _SHA_RE.fullmatch(
        current.commit_sha
    ):
        raise ValueError("Both audits must have valid immutable commit SHA values")

    baseline_ok = (
        baseline.status in _SUCCESSFUL_JOB_STATES
        and baseline.report_integrity_verified
        and baseline.snapshot_integrity_verified
    )
    current_ok = (
        current.status in _SUCCESSFUL_JOB_STATES
        and current.report_integrity_verified
        and current.snapshot_integrity_verified
    )
    old_by_fp: dict[str, list[Mapping[str, Any]]] = {}
    new_by_fp: dict[str, list[Mapping[str, Any]]] = {}
    for item in baseline.findings:
        fp = _normalized_fingerprint(item, baseline.repository_id)
        old_by_fp.setdefault(fp, []).append(item)
    for item in current.findings:
        fp = _normalized_fingerprint(item, current.repository_id)
        new_by_fp.setdefault(fp, []).append(item)

    records: list[FindingChangeRecord] = []
    used_old: set[int] = set()
    used_new: set[int] = set()
    ambiguous = {
        fp
        for fp in set(old_by_fp) | set(new_by_fp)
        if fp and (len(old_by_fp.get(fp, [])) > 1 or len(new_by_fp.get(fp, [])) > 1)
    }
    for fp in sorted(ambiguous):
        for finding in old_by_fp.get(fp, []):
            used_old.add(id(finding))
            records.append(
                FindingChangeRecord(
                    FindingChange.NEEDS_REVIEW,
                    fp,
                    finding,
                    None,
                    reason="duplicate baseline fingerprints",
                )
            )
        for finding in new_by_fp.get(fp, []):
            used_new.add(id(finding))
            records.append(
                FindingChangeRecord(
                    FindingChange.NEEDS_REVIEW,
                    fp,
                    None,
                    finding,
                    reason="duplicate current fingerprints",
                )
            )

    for fp in sorted((set(old_by_fp) & set(new_by_fp)) - ambiguous - {""}):
        old, new = old_by_fp[fp][0], new_by_fp[fp][0]
        used_old.add(id(old))
        used_new.add(id(new))
        fields = _changed_fields(old, new)
        category = (
            FindingChange.NEEDS_REVIEW
            if not baseline_ok or not current_ok
            else FindingChange.CHANGED
            if fields
            else FindingChange.PERSISTING
        )
        records.append(
            FindingChangeRecord(
                category,
                fp,
                old,
                new,
                fields,
                "baseline/current audit integrity or status is incomplete"
                if category == FindingChange.NEEDS_REVIEW
                else "finding details changed"
                if fields
                else "matching stable fingerprint in both audits",
            )
        )

    old_unmatched = [
        item
        for items in old_by_fp.values()
        for item in items
        if id(item) not in used_old
    ]
    new_unmatched = [
        item
        for items in new_by_fp.values()
        for item in items
        if id(item) not in used_new
    ]
    # Pair a unique same-tool/rule/path observation as CHANGED when description/content changed.
    old_related: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    new_related: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for item in old_unmatched:
        old_related.setdefault(_related_key(item), []).append(item)
    for item in new_unmatched:
        new_related.setdefault(_related_key(item), []).append(item)
    for key in set(old_related) & set(new_related):
        if not key[0] or not key[1]:
            continue
        if len(old_related[key]) == 1 and len(new_related[key]) == 1:
            old, new = old_related[key][0], new_related[key][0]
            used_old.add(id(old))
            used_new.add(id(new))
            new_fp = _normalized_fingerprint(new, current.repository_id)
            old_fp = _normalized_fingerprint(old, baseline.repository_id)
            fp = new_fp or old_fp
            category = (
                FindingChange.CHANGED
                if baseline_ok and current_ok and new_fp and old_fp
                else FindingChange.NEEDS_REVIEW
            )
            records.append(
                FindingChangeRecord(
                    category,
                    fp,
                    old,
                    new,
                    _changed_fields(old, new),
                    "same detector/rule, updated finding identity or location"
                    if category == FindingChange.CHANGED
                    else "audit validity or issue identity is insufficient",
                )
            )
        else:
            for old in old_related[key]:
                used_old.add(id(old))
                records.append(
                    FindingChangeRecord(
                        FindingChange.NEEDS_REVIEW,
                        _normalized_fingerprint(old, baseline.repository_id),
                        old,
                        None,
                        reason="multiple same-rule candidates make changed issue matching ambiguous",
                    )
                )
            for new in new_related[key]:
                used_new.add(id(new))
                records.append(
                    FindingChangeRecord(
                        FindingChange.NEEDS_REVIEW,
                        _normalized_fingerprint(new, current.repository_id),
                        None,
                        new,
                        reason="multiple same-rule candidates make changed issue matching ambiguous",
                    )
                )

    history_list = tuple(history)
    for item in new_unmatched:
        if id(item) in used_new:
            continue
        fp = _normalized_fingerprint(item, current.repository_id)
        if (
            not fp
            or not baseline_ok
            or not current_ok
            or _coverage_for(current, item) is None
        ):
            category, reason = (
                FindingChange.NEEDS_REVIEW,
                "current audit identity, report, snapshot, scanner, or artifact evidence is incomplete",
            )
        else:
            baseline_coverage_ok, baseline_coverage_reason = _compatible_coverage(
                baseline, current, item
            )
            if not baseline_coverage_ok:
                records.append(
                    FindingChangeRecord(
                        FindingChange.NEEDS_REVIEW,
                        fp,
                        None,
                        item,
                        reason=f"baseline cannot establish novelty: {baseline_coverage_reason}",
                    )
                )
                continue
            last_seen_job: str | None = None
            covered_absence_job: str | None = None
            for audit in (*history_list, baseline):
                if (
                    audit.repository_id.casefold() != current.repository_id.casefold()
                    or audit.status not in _SUCCESSFUL_JOB_STATES
                    or not audit.report_integrity_verified
                    or not audit.snapshot_integrity_verified
                ):
                    continue
                present = any(
                    _normalized_fingerprint(old, audit.repository_id) == fp
                    for old in audit.findings
                )
                if present:
                    last_seen_job = audit.job_id
                    covered_absence_job = None
                elif last_seen_job:
                    probe = dict(item)
                    probe["tool_id"] = item.get("tool_id", "")
                    if _coverage_for(audit, probe) is not None:
                        covered_absence_job = audit.job_id
            was_seen = last_seen_job is not None and covered_absence_job is not None
            was_baseline = fp in old_by_fp
            category = (
                FindingChange.REAPPEARED
                if was_seen and not was_baseline
                else FindingChange.NEW
            )
            reason = (
                f"previously found in {last_seen_job}, then absent with verified coverage in {covered_absence_job}"
                if category == FindingChange.REAPPEARED
                else "not present in explicit baseline"
            )
        records.append(FindingChangeRecord(category, fp, None, item, reason=reason))

    compatibility: list[dict[str, Any]] = []
    for tool_id in sorted(
        {item.tool_id for item in baseline.scanner_coverage}
        | {item.tool_id for item in current.scanner_coverage}
    ):
        old = next((x for x in baseline.scanner_coverage if x.tool_id == tool_id), None)
        new = next((x for x in current.scanner_coverage if x.tool_id == tool_id), None)
        compatible = bool(
            old
            and new
            and old.usable
            and new.usable
            and old.tool_version == new.tool_version
            and (
                not old.command_fingerprint
                or not new.command_fingerprint
                or old.command_fingerprint == new.command_fingerprint
            )
        )
        compatibility.append(
            {
                "tool_id": tool_id,
                "baseline_version": old.tool_version if old else None,
                "current_version": new.tool_version if new else None,
                "baseline_status": old.status if old else "MISSING",
                "current_status": new.status if new else "MISSING",
                "compatible": compatible,
            }
        )

    for item in old_unmatched:
        if id(item) in used_old:
            continue
        fp = _normalized_fingerprint(item, baseline.repository_id)
        compatible, reason = (
            _compatible_coverage(baseline, current, item)
            if fp and baseline_ok and current_ok
            else (
                False,
                "baseline/current audit integrity, status, or finding identity is not valid",
            )
        )
        records.append(
            FindingChangeRecord(
                FindingChange.RESOLVED if compatible else FindingChange.NEEDS_REVIEW,
                fp,
                item,
                None,
                reason="current complete compatible coverage confirms absence"
                if compatible
                else reason,
            )
        )

    records.sort(
        key=lambda item: (
            item.category.value,
            item.finding_fingerprint,
            str(
                (item.current_finding or item.baseline_finding or {}).get(
                    "finding_id", ""
                )
            ),
        )
    )
    return CrossAuditReport(
        baseline_job_id=baseline.job_id,
        baseline_commit_sha=baseline.commit_sha,
        current_job_id=current.job_id,
        current_commit_sha=current.commit_sha,
        repository_id=current.repository_id,
        changes=tuple(records),
        coverage={
            "baseline_integrity_verified": baseline_ok,
            "current_integrity_verified": current_ok,
            "baseline_scanners": len(baseline.scanner_coverage),
            "current_scanners": len(current.scanner_coverage),
            "resolved_requires": [
                "same repository",
                "valid reports and snapshots",
                "same scanner version/configuration",
                "verified successful scan",
                "relevant current snapshot path",
            ],
        },
        scanner_compatibility=tuple(compatibility),
    )


def choose_most_recent_compatible_baseline(
    candidates: Iterable[AuditSnapshot], current: AuditSnapshot
) -> AuditSnapshot:
    """Choose the first newest-first candidate with matching verified scanner coverage."""
    if (
        current.status not in _SUCCESSFUL_JOB_STATES
        or not current.report_integrity_verified
        or not current.snapshot_integrity_verified
    ):
        raise ValueError("Current audit is not successful and integrity-verified")
    current_signature = _coverage_signature(current)
    if not current_signature:
        raise ValueError("Current audit has no complete compatible scanner coverage")
    for candidate in candidates:
        if (
            candidate.job_id == current.job_id
            or candidate.repository_id.casefold() != current.repository_id.casefold()
            or candidate.status not in _SUCCESSFUL_JOB_STATES
            or not candidate.report_integrity_verified
            or not candidate.snapshot_integrity_verified
        ):
            continue
        if _coverage_signature(candidate) == current_signature:
            return candidate
    raise ValueError("No successful compatible baseline audit was found")


def _coverage_signature(audit: AuditSnapshot) -> tuple[tuple[str, str, str], ...]:
    coverage = [item for item in audit.scanner_coverage if item.usable]
    if len(coverage) != len(audit.scanner_coverage):
        return ()
    return tuple(
        sorted(
            (item.tool_id, item.tool_version, item.command_fingerprint)
            for item in coverage
        )
    )


def render_cross_audit(report: CrossAuditReport) -> tuple[str, str]:
    """Return equivalent JSON and Markdown; Markdown embeds the canonical JSON payload."""
    payload = report.to_dict()
    json_body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    markdown = (
        f"# Cross-audit comparison — {report.repository_id}\n\n"
        f"Baseline: `{report.baseline_job_id}` at `{report.baseline_commit_sha}`  \n"
        f"Current: `{report.current_job_id}` at `{report.current_commit_sha}`\n\n"
        "The canonical JSON below is the complete comparison payload and matches the adjacent JSON artifact.\n\n"
        "```json\n" + json_body.rstrip() + "\n```\n"
    )
    return markdown, json_body


def write_cross_audit(
    report: CrossAuditReport, output_dir: str | Path
) -> tuple[Path, Path]:
    """Persist a pair of explicit-job comparison artifacts with traversal-safe names."""
    if not re.fullmatch(
        r"[A-Za-z0-9_-]{1,128}", report.baseline_job_id
    ) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", report.current_job_id):
        raise ValueError("Audit job IDs are not safe report path components")
    root = Path(output_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    stem = f"CROSS_AUDIT_{report.baseline_job_id}_{report.current_job_id}"
    md_path, json_path = root / f"{stem}.md", root / f"{stem}.json"
    markdown, json_body = render_cross_audit(report)
    md_tmp, json_tmp = (
        md_path.with_suffix(".md.tmp"),
        json_path.with_suffix(".json.tmp"),
    )
    md_tmp.write_text(markdown, encoding="utf-8")
    json_tmp.write_text(json_body, encoding="utf-8")
    md_tmp.replace(md_path)
    json_tmp.replace(json_path)
    return md_path, json_path


def load_audit_snapshot(
    store: Any,
    job_id: str,
    *,
    report_root: str | Path = "reports",
) -> AuditSnapshot:
    """Load comparison inputs from RepoMind's validated SQLite/report records."""
    from repomind.reports.renderer import verify_report_artifacts

    job = store.get_analysis_job(job_id)
    if job is None:
        raise ValueError(f"Audit job {job_id!r} does not exist")
    report_ok = False
    report_record = store.get_analysis_report(job_id)
    if report_record is not None:
        try:
            verify_report_artifacts(report_record, report_root=report_root)
            report_ok = True
        except ValueError:
            report_ok = False

    snapshot = store.get_snapshot_for_job(job_id)
    manifest = snapshot.get("manifest") if snapshot else None
    manifest_entries = manifest.get("entries", []) if isinstance(manifest, dict) else []
    paths = frozenset(
        str(entry.get("path"))
        for entry in manifest_entries
        if isinstance(entry, dict) and isinstance(entry.get("path"), str)
    )
    snapshot_ok = bool(
        snapshot
        and snapshot.get("sanitization_passed") is True
        and isinstance(manifest, dict)
        and manifest.get("repo") == job.repo
        and manifest.get("commit_sha") == job.resolved_commit_sha
        and manifest.get("snapshot_sha256") == snapshot.get("snapshot_sha256")
        and manifest_entries
        and _verify_manifest_metadata(manifest)
    )

    coverages: list[ScannerCoverage] = []
    allowed_tools = {"python.ruff", "python.bandit", "python.mypy"}
    for execution in store.list_tool_executions(job_id, phase="static"):
        if execution.tool_id not in allowed_tools:
            continue
        metadata = execution.execution_metadata
        command_metadata = metadata.get("command_metadata", {})
        argv = (
            command_metadata.get("argv") if isinstance(command_metadata, dict) else None
        )
        expected_command: tuple[str, ...] = ()
        try:
            from repomind.tools.catalog import ToolCatalog

            definition = ToolCatalog().get(execution.tool_id)
            if definition is not None:
                expected_command = tuple(definition.planned_command_template)
            if execution.tool_id == "python.mypy":
                from repomind.pipeline.static_executor import HARDENED_MYPY_COMMAND

                expected_command = tuple(HARDENED_MYPY_COMMAND)
        except (ImportError, AttributeError, TypeError):
            expected_command = ()
        command_complete = isinstance(argv, list) and tuple(argv) == expected_command
        command_signature = (
            hashlib.sha256(
                json.dumps(
                    {
                        "tool_id": execution.tool_id,
                        "tool_version": execution.tool_version,
                        "argv": argv,
                        "output_format": command_metadata.get("output_format"),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            if command_complete
            else ""
        )
        parser_status = str(metadata.get("parser_status", "NOT_RUN"))
        artifact_status = str(
            metadata.get("artifact_verification_status", "NOT_AVAILABLE")
        )
        complete = (
            execution.execution_status.value == "COMPLETED"
            and parser_status in {"SUCCESS", "TEXT_DIAGNOSTICS"}
            and artifact_status == "SHA256_VERIFIED"
            and bool(paths)
            and command_complete
        )
        coverages.append(
            ScannerCoverage(
                tool_id=execution.tool_id,
                tool_version=execution.tool_version,
                status=execution.execution_status.value,
                parser_status=parser_status,
                artifact_verification_status=artifact_status,
                scanned_paths=paths if complete and snapshot_ok else frozenset(),
                coverage_complete=complete and snapshot_ok,
                command_fingerprint=command_signature,
            )
        )
    return AuditSnapshot(
        job_id=job_id,
        repository_id=job.repo,
        commit_sha=job.resolved_commit_sha,
        status=job.status.value,
        findings=tuple(
            item.model_dump(mode="json") for item in store.list_findings(job_id)
        ),
        scanner_coverage=tuple(coverages),
        report_integrity_verified=report_ok,
        snapshot_integrity_verified=snapshot_ok,
    )


def _verify_manifest_metadata(manifest: Mapping[str, Any]) -> bool:
    """Recompute the stored canonical snapshot digest from its per-file SHA records."""
    entries = manifest.get("entries")
    if not isinstance(entries, list) or not entries:
        return False
    try:
        records: list[bytes] = []
        total = 0
        prior: bytes | None = None
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                return False
            path = entry.get("path")
            mode = entry.get("mode")
            digest = entry.get("sha256")
            size = entry.get("size_bytes")
            if (
                not isinstance(path, str)
                or not path
                or path.startswith("/")
                or "\\" in path
                or any(part in {"", ".", ".."} for part in path.split("/"))
                or path in seen
                or mode not in {"100644", "100755"}
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or isinstance(size, bool)
                or not isinstance(size, int)
                or size < 0
            ):
                return False
            encoded_path = path.encode("utf-8")
            if prior is not None and encoded_path <= prior:
                return False
            prior = encoded_path
            seen.add(path)
            total += size
            records.append(f"{path}\x00{mode}\x00{digest}\n".encode())
        return (
            len(entries) == manifest.get("file_count")
            and total == manifest.get("total_bytes")
            and hashlib.sha256(b"".join(records)).hexdigest()
            == manifest.get("snapshot_sha256")
        )
    except (TypeError, UnicodeError):
        return False
