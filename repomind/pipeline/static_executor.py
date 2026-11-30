"""Stage D6.5: StaticPhaseExecutor with 5-step durable freeze barrier."""

from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import json
import os
import re
import shlex
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from repomind.analysis.identity import finding_fingerprint, finding_instance_id
from repomind.jobs.models import AnalysisJob
from repomind.pipeline.interfaces import (
    CancellationToken,
    SnapshotOutput,
    StaticPhaseOutput,
)
from repomind.pipeline.models import (
    AnalysisOutcome,
    AnalysisPlan,
    EvidenceItem,
    ExecutionStatus,
    Finding,
    FindingEpistemicStatus,
    PlannedToolStep,
    StaticFreezeResult,
    ToolExecution,
    ToolFailure,
    ToolFailureEpistemicStatus,
)
from repomind.pipeline.output_parser import JSONParseStatus, extract_json_document
from repomind.pipeline.safety_gate import HARDENED_MYPY_COMMAND
from repomind.sandbox.client import SpritesClientProtocol
from repomind.sandbox.models import WORKER_TOOLS_BIN, SandboxLimits
from repomind.sandbox.transfer import SpriteTransferManager

if TYPE_CHECKING:
    from repomind.memory.store import MemoryStore
    from repomind.sandbox.recovery import RemoteExecutionJournal
    from repomind.tools.catalog import ToolCatalog

HARDENED_MYPY_CONFIG_PATH = "/tmp/.repomind-mypy.ini"
HARDENED_MYPY_INI = """[mypy]
plugins =
no_incremental = True
ignore_missing_imports = True
"""

MYPY_DIAGNOSTIC_PATTERN = re.compile(
    r"^([^:\n]+):(\d+)(?::(\d+))?: (error|warning|note): (.*?)(?: \[([^\]]+)\])?$"
)

ALLOWED_STATIC_TOOL_IDS: frozenset[str] = frozenset({
    "python.ruff",
    "python.bandit",
    "python.mypy",
})

EXPECTED_STATIC_TOOL_CATEGORIES: dict[str, str] = {
    "python.ruff": "linter",
    "python.bandit": "security_scanner",
    "python.mypy": "type_checker",
}

EXPECTED_STATIC_TOOL_OUTPUT_FORMATS: dict[str, str] = {
    "python.ruff": "json",
    "python.bandit": "json",
    "python.mypy": "text",
}

SHELL_METACHARS: frozenset[str] = frozenset({";", "&", "|", "`", "$", "(", ")", "<", ">", "\n", "\r"})


def _normalize_repo_path(raw_path: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    if cleaned.startswith("/workspace/"):
        cleaned = cleaned[len("/workspace/"):]
    elif cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return PurePosixPath(cleaned).as_posix() if cleaned else ""


def _cross_audit_identity(
    *,
    repo: str,
    job_id: str,
    execution_id: str,
    tool_id: str,
    rule_id: str,
    category: str,
    file_path: str,
    title: str,
    description: str,
    artifact_sha256: str,
    line_start: int | None,
    line_end: int | None,
) -> tuple[str, str]:
    candidate = {
        "job_id": job_id,
        "tool_id": tool_id,
        "rule_id": rule_id,
        "category": category,
        "file_path": file_path,
        "title": title,
        "description": description,
        "line_start": line_start,
        "line_end": line_end,
    }
    fingerprint = finding_fingerprint(candidate, repository_id=repo)
    instance_id = finding_instance_id(
        candidate,
        fingerprint=fingerprint,
        execution_id=execution_id,
        source_artifact_sha256=artifact_sha256,
    )
    return fingerprint, instance_id


def _truncate_text(value: str, max_bytes: int) -> tuple[str, bool]:
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return value, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _validate_remote_result_path(remote_path: str) -> str:
    """Validate remote artifact path is canonical, absolute, and contained in /workspace/results."""
    if not remote_path or "\x00" in remote_path or "\\" in remote_path:
        raise ValueError(f"Invalid remote result path: {remote_path!r}")
    posix = PurePosixPath(remote_path)
    if not posix.is_absolute():
        raise ValueError(f"Remote path must be absolute: {remote_path!r}")
    if any(part in (".", "..") for part in posix.parts):
        raise ValueError(f"Traversal forbidden in remote path: {remote_path!r}")
    try:
        rel = posix.relative_to("/workspace/results")
    except ValueError:
        raise ValueError(f"Remote path {remote_path!r} must be under /workspace/results")
    if not str(rel) or str(rel) == ".":
        raise ValueError("Remote path cannot be results directory itself")
    return str(posix)


def _stable_evidence_ids(
    *,
    prefix: str,
    tool_id: str,
    repo: str,
    commit_sha: str,
    job_id: str,
    source_artifact_sha256: str,
    rule_id: str,
    file_path: str,
    line_start: int | None,
    line_end: int | None,
    title: str,
    description: str,
) -> str:
    """Create deterministic per-job identities without merging distinct findings."""
    identity = json.dumps(
        [
            repo,
            commit_sha,
            job_id,
            tool_id,
            source_artifact_sha256,
            rule_id,
            file_path,
            line_start,
            line_end,
            title,
            description,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()[:24]
    return f"{prefix}_{tool_id.replace('.', '_')}_{digest}"


def _parse_ruff_findings(
    payload: Any,
    job_id: str,
    execution_id: str,
    tool_version: str,
    valid_paths: set[str] | None,
    *,
    repo: str = "",
    commit_sha: str = "",
    source_artifact_sha256: str = "",
) -> tuple[list[Finding], list[EvidenceItem]]:
    findings: list[Finding] = []
    evidence_items: list[EvidenceItem] = []
    now = datetime.now(UTC).isoformat()

    if not isinstance(payload, list):
        raise ValueError(f"Ruff JSON payload must be a list, got {type(payload).__name__}")

    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("Ruff JSON schema entries must be objects")
        raw_filename = item.get("filename")
        if not isinstance(raw_filename, str) or not raw_filename:
            raise ValueError("Ruff JSON schema requires a non-empty filename")
        fname = raw_filename
        norm_path = _normalize_repo_path(fname)
        if not norm_path:
            raise ValueError("Ruff JSON schema contains an invalid filename")
        if valid_paths is not None and norm_path not in valid_paths:
            # Ungrounded path dropped per path provenance contract
            continue

        code = str(item.get("code") or "RUFF-UNK")
        message = str(item.get("message") or "")
        loc = item.get("location") or {}
        line_start = loc.get("row") if isinstance(loc, dict) else None
        end_loc = item.get("end_location") or {}
        line_end = end_loc.get("row") if isinstance(end_loc, dict) else line_start

        if line_start is not None:
            try:
                line_start = int(line_start)
                if line_start < 1:
                    line_start = None
            except (ValueError, TypeError):
                line_start = None

        if line_end is not None:
            try:
                line_end = int(line_end)
                if line_end < 1:
                    line_end = None
            except (ValueError, TypeError):
                line_end = None

        title = f"Ruff {code}: {message[:80]}"
        ev_id = _stable_evidence_ids(
            prefix="ev",
            tool_id="python.ruff",
            repo=repo,
            commit_sha=commit_sha,
            job_id=job_id,
            source_artifact_sha256=source_artifact_sha256,
            rule_id=code,
            file_path=norm_path,
            line_start=line_start,
            line_end=line_end,
            title=title,
            description=message,
        )
        f_id = _stable_evidence_ids(
            prefix="find",
            tool_id="python.ruff",
            repo=repo,
            commit_sha=commit_sha,
            job_id=job_id,
            source_artifact_sha256=source_artifact_sha256,
            rule_id=code,
            file_path=norm_path,
            line_start=line_start,
            line_end=line_end,
            title=title,
            description=message,
        )
        fingerprint, instance_id = _cross_audit_identity(
            repo=repo,
            job_id=job_id,
            execution_id=execution_id,
            tool_id="python.ruff",
            rule_id=code,
            category="lint",
            file_path=norm_path,
            title=title,
            description=message,
            artifact_sha256=source_artifact_sha256,
            line_start=line_start,
            line_end=line_end,
        )

        ev = EvidenceItem(
            evidence_id=ev_id,
            job_id=job_id,
            execution_id=execution_id,
            tool_id="python.ruff",
            file_path=norm_path,
            line_start=line_start,
            line_end=line_end,
            raw_ref=f"ruff:{code}:{norm_path}:{line_start or 0}",
            normalized_excerpt=message[:300],
            source_commit_sha=commit_sha,
            source_artifact_sha256=source_artifact_sha256,
            created_at=now,
        )
        finding = Finding(
            finding_id=f_id,
            job_id=job_id,
            evidence_id=ev_id,
            category="lint",
            severity="LOW",
            confidence="HIGH",
            epistemic_status=FindingEpistemicStatus.CONFIRMED_FINDING,
            title=title,
            description=message,
            file_path=norm_path,
            line_start=line_start,
            line_end=line_end,
            tool_id="python.ruff",
            tool_version=tool_version,
            rule_id=code,
            finding_fingerprint=fingerprint,
            finding_instance_id=instance_id,
            source_severity=str(item.get("severity") or ""),
            source_commit_sha=commit_sha,
            source_artifact_sha256=source_artifact_sha256,
            created_at=now,
        )
        evidence_items.append(ev)
        findings.append(finding)

    return findings, evidence_items


def _parse_bandit_findings(
    payload: Any,
    job_id: str,
    execution_id: str,
    tool_version: str,
    valid_paths: set[str] | None,
    *,
    repo: str = "",
    commit_sha: str = "",
    source_artifact_sha256: str = "",
) -> tuple[list[Finding], list[EvidenceItem]]:
    findings: list[Finding] = []
    evidence_items: list[EvidenceItem] = []
    now = datetime.now(UTC).isoformat()

    if not isinstance(payload, dict):
        raise ValueError(f"Bandit JSON payload must be an object, got {type(payload).__name__}")

    results = payload.get("results")
    if not isinstance(results, list):
        raise ValueError("Bandit JSON schema requires a results array")
    if "errors" in payload and not isinstance(payload["errors"], list):
        raise ValueError("Bandit JSON schema requires errors to be an array")

    for item in results:
        if not isinstance(item, dict):
            raise ValueError("Bandit results entries must be objects")
        raw_filename = item.get("filename")
        if not isinstance(raw_filename, str) or not raw_filename:
            raise ValueError("Bandit result requires a non-empty filename")
        fname = raw_filename
        norm_path = _normalize_repo_path(fname)
        if not norm_path:
            raise ValueError("Bandit result contains an invalid filename")
        if valid_paths is not None and norm_path not in valid_paths:
            # Ungrounded path dropped per path provenance contract
            continue

        test_id = str(item.get("test_id") or "BANDIT-UNK")
        test_name = str(item.get("test_name") or "")
        issue_text = str(item.get("issue_text") or "")
        source_severity = str(item.get("issue_severity") or "")
        raw_sev = source_severity.upper() or "MEDIUM"
        raw_conf = str(item.get("issue_confidence") or "MEDIUM").upper()

        severity = raw_sev if raw_sev in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO") else "MEDIUM"
        confidence = raw_conf if raw_conf in ("HIGH", "MEDIUM", "LOW") else "MEDIUM"

        line_start = item.get("line_number")
        if line_start is not None:
            try:
                line_start = int(line_start)
                if line_start < 1:
                    line_start = None
            except (ValueError, TypeError):
                line_start = None

        title = f"Bandit {test_id}: {test_name or issue_text[:80]}"
        ev_id = _stable_evidence_ids(
            prefix="ev",
            tool_id="python.bandit",
            repo=repo,
            commit_sha=commit_sha,
            job_id=job_id,
            source_artifact_sha256=source_artifact_sha256,
            rule_id=test_id,
            file_path=norm_path,
            line_start=line_start,
            line_end=line_start,
            title=title,
            description=issue_text,
        )
        f_id = _stable_evidence_ids(
            prefix="find",
            tool_id="python.bandit",
            repo=repo,
            commit_sha=commit_sha,
            job_id=job_id,
            source_artifact_sha256=source_artifact_sha256,
            rule_id=test_id,
            file_path=norm_path,
            line_start=line_start,
            line_end=line_start,
            title=title,
            description=issue_text,
        )
        fingerprint, instance_id = _cross_audit_identity(
            repo=repo,
            job_id=job_id,
            execution_id=execution_id,
            tool_id="python.bandit",
            rule_id=test_id,
            category="security",
            file_path=norm_path,
            title=title,
            description=issue_text,
            artifact_sha256=source_artifact_sha256,
            line_start=line_start,
            line_end=line_start,
        )

        ev = EvidenceItem(
            evidence_id=ev_id,
            job_id=job_id,
            execution_id=execution_id,
            tool_id="python.bandit",
            file_path=norm_path,
            line_start=line_start,
            line_end=line_start,
            raw_ref=f"bandit:{test_id}:{norm_path}:{line_start or 0}",
            normalized_excerpt=issue_text[:300],
            source_commit_sha=commit_sha,
            source_artifact_sha256=source_artifact_sha256,
            created_at=now,
        )
        finding = Finding(
            finding_id=f_id,
            job_id=job_id,
            evidence_id=ev_id,
            category="security",
            severity=severity,  # type: ignore[arg-type]
            confidence=confidence,  # type: ignore[arg-type]
            epistemic_status=(
                FindingEpistemicStatus.CONFIRMED_FINDING
                if confidence == "HIGH"
                else FindingEpistemicStatus.POTENTIAL_FINDING
            ),
            title=title,
            description=issue_text,
            file_path=norm_path,
            line_start=line_start,
            line_end=line_start,
            tool_id="python.bandit",
            tool_version=tool_version,
            rule_id=test_id,
            finding_fingerprint=fingerprint,
            finding_instance_id=instance_id,
            source_severity=source_severity,
            source_commit_sha=commit_sha,
            source_artifact_sha256=source_artifact_sha256,
            created_at=now,
        )
        evidence_items.append(ev)
        findings.append(finding)

    return findings, evidence_items


def _parse_mypy_findings(
    stdout_text: str,
    job_id: str,
    execution_id: str,
    tool_version: str,
    valid_paths: set[str] | None,
    *,
    repo: str = "",
    commit_sha: str = "",
    source_artifact_sha256: str = "",
) -> tuple[list[Finding], list[EvidenceItem]]:
    findings: list[Finding] = []
    evidence_items: list[EvidenceItem] = []
    now = datetime.now(UTC).isoformat()

    for line in stdout_text.splitlines():
        line = line.strip()
        if not line or line.startswith("Success:") or line.startswith("Found "):
            continue
        m = MYPY_DIAGNOSTIC_PATTERN.match(line)
        if not m:
            continue
        raw_file, raw_line, _col, msg_type, text, code = m.groups()
        norm_path = _normalize_repo_path(raw_file)
        if not norm_path:
            continue
        if valid_paths is not None and norm_path not in valid_paths:
            # Ungrounded path dropped per path provenance contract
            continue

        try:
            parsed_line = int(raw_line)
            line_num = parsed_line if parsed_line >= 1 else None
        except (ValueError, TypeError):
            line_num = None

        rule_id = code or "type-check"
        msg_type_lower = msg_type.lower()
        if msg_type_lower == "error":
            severity = "MEDIUM"
        elif msg_type_lower == "warning":
            severity = "LOW"
        else:
            severity = "INFO"

        title = f"Mypy: {rule_id}"
        ev_id = _stable_evidence_ids(
            prefix="ev",
            tool_id="python.mypy",
            repo=repo,
            commit_sha=commit_sha,
            job_id=job_id,
            source_artifact_sha256=source_artifact_sha256,
            rule_id=rule_id,
            file_path=norm_path,
            line_start=line_num,
            line_end=line_num,
            title=title,
            description=text,
        )
        f_id = _stable_evidence_ids(
            prefix="find",
            tool_id="python.mypy",
            repo=repo,
            commit_sha=commit_sha,
            job_id=job_id,
            source_artifact_sha256=source_artifact_sha256,
            rule_id=rule_id,
            file_path=norm_path,
            line_start=line_num,
            line_end=line_num,
            title=title,
            description=text,
        )
        fingerprint, instance_id = _cross_audit_identity(
            repo=repo,
            job_id=job_id,
            execution_id=execution_id,
            tool_id="python.mypy",
            rule_id=rule_id,
            category="type_check",
            file_path=norm_path,
            title=title,
            description=text,
            artifact_sha256=source_artifact_sha256,
            line_start=line_num,
            line_end=line_num,
        )

        ev = EvidenceItem(
            evidence_id=ev_id,
            job_id=job_id,
            execution_id=execution_id,
            tool_id="python.mypy",
            file_path=norm_path,
            line_start=line_num,
            line_end=line_num,
            raw_ref=f"mypy:{rule_id}:{norm_path}:{line_num or 0}",
            normalized_excerpt=text[:300],
            source_commit_sha=commit_sha,
            source_artifact_sha256=source_artifact_sha256,
            created_at=now,
        )
        finding = Finding(
            finding_id=f_id,
            job_id=job_id,
            evidence_id=ev_id,
            category="type_check",
            severity=severity,  # type: ignore[arg-type]
            confidence="HIGH",
            epistemic_status=FindingEpistemicStatus.CONFIRMED_FINDING,
            title=title,
            description=text,
            file_path=norm_path,
            line_start=line_num,
            line_end=line_num,
            tool_id="python.mypy",
            tool_version=tool_version,
            rule_id=rule_id,
            finding_fingerprint=fingerprint,
            finding_instance_id=instance_id,
            source_severity=msg_type.upper(),
            source_commit_sha=commit_sha,
            source_artifact_sha256=source_artifact_sha256,
            created_at=now,
        )
        evidence_items.append(ev)
        findings.append(finding)

    return findings, evidence_items


def _posix_no_replace_publish(
    src: Path,
    dst: Path,
    *,
    pending_cleanup: list[Path] | None = None,
    cleanup_warnings: list[str] | None = None,
) -> None:
    """POSIX implementation of atomic publication with strict no-replace semantics."""
    # 1. First check destination existence
    if dst.exists():
        raise FileExistsError(f"Artifact destination already exists: {dst}")

    # 2. Try Linux renameat2 syscall with RENAME_NOREPLACE (flag 1) if available
    try:
        libc = None
        for lib_name in (None, "libc.so.6", "libc.dylib"):
            try:
                libc = ctypes.CDLL(lib_name, use_errno=True)
                if hasattr(libc, "renameat2"):
                    break
            except (OSError, TypeError):
                continue

        if libc is not None and hasattr(libc, "renameat2"):
            libc.renameat2.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            libc.renameat2.restype = ctypes.c_int

            at_fdcwd = -100
            rename_noreplace = 1
            src_bytes = os.fsencode(src)
            dst_bytes = os.fsencode(dst)

            ctypes.set_errno(0)
            ret = libc.renameat2(at_fdcwd, src_bytes, at_fdcwd, dst_bytes, rename_noreplace)
            if ret == 0:
                return

            err = ctypes.get_errno()
            if err == errno.EEXIST:
                raise FileExistsError(f"Artifact destination already exists: {dst}")

            unsupported_errnos = {
                errno.ENOSYS,
                errno.EINVAL,
                errno.EOPNOTSUPP,
            }
            if hasattr(errno, "ENOTSUP"):
                unsupported_errnos.add(errno.ENOTSUP)

            if err not in unsupported_errnos:
                # HIGH-08: Do not silently swallow unexpected renameat2 errors
                raise OSError(err, os.strerror(err), str(dst))

    except (AttributeError, TypeError):
        pass

    # 3. Fallback: Try os.link (POSIX hardlink) which atomically fails with FileExistsError if dst exists
    try:
        os.link(src, dst)
    except FileExistsError as fe:
        raise FileExistsError(f"Artifact destination already exists: {dst}") from fe
    except OSError as err:
        link_unsupported = {
            errno.ENOSYS,
            errno.EOPNOTSUPP,
            errno.EPERM,
            errno.EXDEV,
        }
        if hasattr(errno, "ENOTSUP"):
            link_unsupported.add(errno.ENOTSUP)

        if err.errno in link_unsupported:
            raise OSError(
                f"ATOMIC_PUBLISH_UNSUPPORTED: Safe atomic no-replace publication is unsupported "
                f"on this platform/filesystem for destination '{dst}' (hardlink failed with {err})"
            ) from err
        raise

    # HIGH-09: os.link(src, dst) succeeded! dst is atomically and durably published.
    # Attempt cleanup of temporary src. Failure of unlinking src must NOT report failed publication.
    try:
        os.unlink(src)
    except FileNotFoundError:
        # Already deleted or unlinked concurrently; clean state.
        pass
    except OSError as unlink_err:
        # HIGH-09: Cleanup failure of src is treated as a cleanup warning, NOT publication failure.
        warn_msg = (
            f"PUBLISH_CLEANUP_WARNING: Artifact '{dst.name}' was successfully published via hardlink, "
            f"but unlinking temporary source '{src.name}' failed: {unlink_err}"
        )
        if cleanup_warnings is not None:
            cleanup_warnings.append(warn_msg)
        if pending_cleanup is not None:
            pending_cleanup.append(src)


def _atomic_no_replace_publish(
    src: Path,
    dst: Path,
    *,
    pending_cleanup: list[Path] | None = None,
    cleanup_warnings: list[str] | None = None,
) -> None:
    """
    MEDIUM-06 / HIGH-08 / HIGH-09: Atomically publish src to dst with strict NO-REPLACE semantics.
    Fails with FileExistsError if dst already exists, avoiding TOCTOU overwrite races.
    Fails closed if safe atomic publication is unsupported on the platform/filesystem.
    If hardlink publication succeeds, unlinking src failure is treated as a cleanup warning,
    preserving dst as successfully published.
    Never calls os.replace().
    """
    if sys.platform == "win32":
        # Windows os.rename fails with FileExistsError if dst exists; never replaces.
        try:
            os.rename(src, dst)
        except (FileExistsError, OSError) as exc:
            if getattr(exc, "winerror", None) == 183 or isinstance(exc, FileExistsError):
                raise FileExistsError(f"Artifact destination already exists: {dst}") from exc
            raise
        return

    _posix_no_replace_publish(
        src,
        dst,
        pending_cleanup=pending_cleanup,
        cleanup_warnings=cleanup_warnings,
    )


def retry_cleanup_file(path: Path | str) -> bool:
    """
    HIGH-09 / MEDIUM-08: Safely and idempotently retry cleaning up a temporary artifact file.
    Only deletes temporary files matching the .tmp_ pattern; never touches published artifacts.
    Returns True if the file no longer exists (either successfully unlinked or was already gone),
    or False if unlinking failed.
    """
    p = Path(path)
    if not p.name.startswith(".tmp_"):
        raise ValueError(f"Refusing to delete non-temporary file: {p}")
    try:
        if p.exists() or p.is_symlink():
            p.unlink()
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def retry_cleanup_pending(paths: list[Path]) -> list[str]:
    """
    HIGH-09: Idempotently retry cleanup of all pending temporary files.
    Returns a list of error strings for any files that could still not be unlinked.
    """
    errors: list[str] = []
    for p in list(paths):
        if not p.name.startswith(".tmp_"):
            errors.append(f"Skipping non-temporary file: {p}")
            continue
        try:
            if p.exists() or p.is_symlink():
                p.unlink()
            if p in paths:
                paths.remove(p)
        except FileNotFoundError:
            if p in paths:
                paths.remove(p)
        except OSError as err:
            errors.append(f"Could not unlink temporary file {p.name}: {err}")
    return errors


def safe_rollback_artifacts(
    files: list[Path],
    job_art_dir: Path | None = None,
    *,
    preserve_published: bool = True,
    cleanup_fault_hook: Callable[[Path], None] | None = None,
) -> list[str]:
    """
    HIGH-09 Scenario E: Safely rollback artifact files.
    If preserve_published=True, preserves destination artifacts that were already successfully
    published, ensuring reconciliation data is retained and avoiding silently lost artifacts.
    Only unlinks temporary files (.tmp_*) when preserve_published=True.
    """
    cleanup_errors: list[str] = []
    for p in files:
        try:
            if preserve_published and not p.name.startswith(".tmp_"):
                continue
            if cleanup_fault_hook is not None:
                cleanup_fault_hook(p)
            if p.exists() or p.is_symlink():
                p.unlink()
        except Exception as exc:
            cleanup_errors.append(f"Could not unlink {p.name}: {exc}")

    if job_art_dir is not None and job_art_dir.exists():
        try:
            if not any(job_art_dir.iterdir()):
                if cleanup_fault_hook is not None:
                    cleanup_fault_hook(job_art_dir)
                job_art_dir.rmdir()
        except Exception as exc:
            cleanup_errors.append(f"Could not remove directory {job_art_dir.name}: {exc}")

    for p in files:
        try:
            if preserve_published and not p.name.startswith(".tmp_"):
                continue
            if p.exists() and not any(p.name in err for err in cleanup_errors):
                cleanup_errors.append(f"File unexpectedly still exists after rollback: {p.name}")
        except Exception as exc:
            cleanup_errors.append(f"Error checking remaining file {p.name}: {exc}")

    return cleanup_errors


def _atomic_write_artifact(
    target_path: Path,
    data: bytes | str,
    created_tracker: list[Path],
    *,
    pending_cleanup: list[Path] | None = None,
    cleanup_warnings: list[str] | None = None,
    write_fault_hook: Callable[[str, Path], None] | None = None,
) -> None:
    """
    MEDIUM-03 / MEDIUM-06 / HIGH-09: Atomically write data to target_path using an exclusive temp file.
    - Rejects existing destination files to prevent overwriting prior artifacts.
    - Tracks temp_path in created_tracker BEFORE any bytes are written.
    - Safely handles partial writes, flush, fsync, and atomic rename.
    - Uses _atomic_no_replace_publish to prevent TOCTOU overwrite races.
    - If publication succeeds via hardlink but unlinking temp_path fails, registers target_path
      in created_tracker and tracks temp_path in pending_cleanup.
    """
    if target_path.exists():
        raise FileExistsError(f"Artifact destination already exists: {target_path}")

    target_dir = target_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)

    temp_path = target_dir / f".tmp_{uuid.uuid4().hex}_{target_path.name}"
    # Track temp file BEFORE writing any bytes
    created_tracker.append(temp_path)

    try:
        if write_fault_hook is not None:
            write_fault_hook("before_open", temp_path)

        encoded = data.encode("utf-8") if isinstance(data, str) else data

        with open(temp_path, "xb") as f:
            if write_fault_hook is not None:
                write_fault_hook("before_write", temp_path)
            f.write(encoded)
            if write_fault_hook is not None:
                write_fault_hook("after_write", temp_path)
            f.flush()
            if write_fault_hook is not None:
                write_fault_hook("before_fsync", temp_path)
            os.fsync(f.fileno())

        if write_fault_hook is not None:
            write_fault_hook("before_rename", temp_path)

        # MEDIUM-06 / HIGH-08 / HIGH-09: Strict atomic no-replace publication
        try:
            _atomic_no_replace_publish(
                temp_path,
                target_path,
                pending_cleanup=pending_cleanup,
                cleanup_warnings=cleanup_warnings,
            )
        except TypeError:
            _atomic_no_replace_publish(temp_path, target_path)

        # HIGH-09: On successful publish, target_path is registered in created_tracker!
        created_tracker.append(target_path)
        if temp_path in created_tracker:
            created_tracker.remove(temp_path)

        if write_fault_hook is not None:
            write_fault_hook("after_rename", target_path)

        with target_path.open("rb") as published_file:
            published_bytes = published_file.read(len(encoded) + 1)
        if (
            len(published_bytes) != len(encoded)
            or hashlib.sha256(published_bytes).digest() != hashlib.sha256(encoded).digest()
        ):
            raise OSError("Published artifact failed post-write size/SHA-256 verification")

    except Exception:
        # If publication did not succeed, temp_path remains in created_tracker
        # so caller's rollback unlinks it. target_path was NOT added to created_tracker,
        # so target_path (whether pre-existing or concurrent) is never touched by rollback.
        raise


def _persist_execution_streams(
    *,
    artifacts_root: Path,
    job_art_dir: Path,
    execution_id: str,
    stdout: str,
    stderr: str,
    created_tracker: list[Path],
    pending_cleanup: list[Path],
    cleanup_warnings: list[str],
    write_fault_hook: Callable[[str, Path], None] | None,
) -> list[dict[str, Any]]:
    """Atomically retain bounded stdout and stderr as distinct hashed artifacts."""
    if not job_art_dir.resolve().is_relative_to(artifacts_root.resolve()):
        raise ValueError("Execution stream artifact directory escapes artifact root")
    artifacts: list[dict[str, Any]] = []
    for stream_name, stream_text in (("stdout", stdout), ("stderr", stderr)):
        data = stream_text.encode("utf-8", errors="replace")
        path = (job_art_dir / f"{execution_id}_{stream_name}.txt").resolve()
        if not path.is_relative_to(artifacts_root.resolve()):
            raise ValueError("Execution stream artifact path escapes artifact root")
        _atomic_write_artifact(
            path,
            data,
            created_tracker,
            pending_cleanup=pending_cleanup,
            cleanup_warnings=cleanup_warnings,
            write_fault_hook=write_fault_hook,
        )
        artifacts.append(
            {
                "kind": stream_name,
                "path": str(path),
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return artifacts


class StaticPhaseExecutor:
    """Stage D6.5 static analysis executor implementing StaticExecutorProtocol with 5-step freeze barrier."""

    def __init__(
        self,
        *,
        client: SpritesClientProtocol,
        store: MemoryStore,
        catalog: ToolCatalog | None = None,
        limits: SandboxLimits | None = None,
        transfer: SpriteTransferManager | None = None,
        artifacts_dir: Path | str | None = None,
        expected_artifact_shas: dict[str, str] | None = None,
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

        # MEDIUM-01: Artifact persistence is never optional; establish a durable Control Plane folder
        if artifacts_dir is not None:
            self.artifacts_dir = Path(artifacts_dir).resolve()
        else:
            db_dir = Path(store.db_path).resolve().parent if getattr(store, "db_path", None) else Path.cwd()
            self.artifacts_dir = (db_dir / "repomind_artifacts").resolve()
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

        self.expected_artifact_shas = expected_artifact_shas
        self.store_fault_hook = store_fault_hook
        self.sidecar_fault_hook = sidecar_fault_hook
        self.cleanup_fault_hook = cleanup_fault_hook
        self.write_fault_hook = write_fault_hook
        self.pending_cleanup_files: list[Path] = []
        self.cleanup_warnings: list[str] = []

    def _validate_static_step(self, step: PlannedToolStep, plan: AnalysisPlan) -> str | None:
        """
        HIGH-01 / HIGH-04: Validate one static step against the strict allowlist, expected category,
        phase, catalog definition, canonical command, exact output format, and remote result path containment.
        Returns None if valid, or an error description string if invalid.
        """
        # 1. Strict tool ID allowlist
        if step.tool_id not in ALLOWED_STATIC_TOOL_IDS:
            return (
                f"Tool {step.tool_id!r} is not an allowed static analysis tool. "
                f"Strict allowlist: {sorted(ALLOWED_STATIC_TOOL_IDS)}"
            )

        # 2. Strict category check
        expected_cat = EXPECTED_STATIC_TOOL_CATEGORIES.get(step.tool_id)
        if step.category != expected_cat:
            return (
                f"Tool {step.tool_id!r} has invalid category {step.category!r}; "
                f"expected {expected_cat!r}"
            )

        # 3. Reject test runners and allow_tests flags in static phase
        if step.requires_allow_tests_true:
            return f"Static step {step.tool_id!r} must not have requires_allow_tests_true=True"
        if step.category == "test_runner":
            return f"Test runner {step.tool_id!r} is strictly forbidden in static_phase_steps"

        # 4. Catalog registration and category matching
        tool_def = self.catalog.get(step.tool_id)
        if tool_def is None:
            return f"Tool {step.tool_id!r} is not registered in ToolCatalog"
        if tool_def.category != step.category:
            return (
                f"Tool {step.tool_id!r} category {step.category!r} mismatches catalog category "
                f"{tool_def.category!r}"
            )

        # 5. Shell metacharacters check
        for token in step.command:
            if any(m in token for m in SHELL_METACHARS):
                return f"Disallowed shell metacharacter in command token for {step.tool_id!r}: {token!r}"

        # 6. Executable and command matching against canonical template
        expected_exec = tool_def.version_strategy.executable
        if not step.command or step.command[0] != expected_exec:
            return (
                f"Executable {step.command[0] if step.command else None!r} does not match ToolCatalog executable "
                f"{expected_exec!r} for {step.tool_id!r}"
            )

        # 7. HIGH-04: Strict output_format and result_file validation per tool
        expected_format = EXPECTED_STATIC_TOOL_OUTPUT_FORMATS.get(step.tool_id)
        if step.output_format != expected_format:
            return (
                f"Tool {step.tool_id!r} output_format {step.output_format!r} does not match "
                f"expected format {expected_format!r}"
            )

        if step.tool_id == "python.ruff":
            if step.output_format != "json":
                return f"python.ruff requires output_format='json', got {step.output_format!r}"
            if step.result_file is None:
                return f"Tool {step.tool_id!r} requires a valid result_file"
            expected_cmd = tool_def.planned_command_template
            if step.command != expected_cmd:
                return (
                    f"Command {step.command!r} does not match canonical approved command {expected_cmd!r} "
                    f"for {step.tool_id!r}"
                )

        elif step.tool_id == "python.bandit":
            if step.output_format != "json":
                return f"python.bandit requires output_format='json', got {step.output_format!r}"
            if step.result_file is None:
                return f"Tool {step.tool_id!r} requires a valid result_file"
            expected_cmd = tool_def.planned_command_template
            if step.command != expected_cmd:
                return (
                    f"Command {step.command!r} does not match canonical approved command {expected_cmd!r} "
                    f"for {step.tool_id!r}"
                )

        elif step.tool_id == "python.mypy":
            if step.output_format != "text":
                return f"python.mypy requires output_format='text', got {step.output_format!r}"
            if step.result_file is not None:
                return f"python.mypy must not specify a result_file, got {step.result_file!r}"
            allowed_mypy_cmds = (HARDENED_MYPY_COMMAND, tool_def.planned_command_template)
            if step.command not in allowed_mypy_cmds:
                return (
                    f"Command {step.command!r} does not match canonical hardened command {HARDENED_MYPY_COMMAND!r} "
                    f"for {step.tool_id!r}"
                )
            is_marked_unsafe_in_plan = any(
                u.tool_id == "python.mypy" and u.reason_code == "INCONCLUSIVE_UNSAFE_CONFIGURATION"
                for u in plan.unavailable_tools
            )
            if step.config_policy != "REPOMIND_CONTROLLED_NO_PLUGINS" and not is_marked_unsafe_in_plan:
                return (
                    "python.mypy requires config_policy='REPOMIND_CONTROLLED_NO_PLUGINS' "
                    "unless marked unavailable in plan with reason INCONCLUSIVE_UNSAFE_CONFIGURATION"
                )

        # 8. Remote result path containment and traversal check
        if step.result_file is not None:
            try:
                _validate_remote_result_path(step.result_file)
            except ValueError as ve:
                return f"ARTIFACT_PATH_TRAVERSAL: Remote result file violates sandbox boundaries: {ve}"

        return None

    def _rollback_created_artifacts(
        self,
        files: list[Path],
        job_art_dir: Path | None = None,
        *,
        preserve_published: bool = True,
    ) -> list[str]:
        """
        MEDIUM-02 / MEDIUM-04 / HIGH-09: Safely rollback files created during execution.
        If preserve_published=True, preserves destination artifacts that were already successfully
        published, ensuring reconciliation data is retained and avoiding silently lost artifacts.
        Only unlinks temporary files (.tmp_*) when preserve_published=True.
        """
        return safe_rollback_artifacts(
            files,
            job_art_dir,
            preserve_published=preserve_published,
            cleanup_fault_hook=self.cleanup_fault_hook,
        )

    async def execute_static_and_freeze(
        self,
        job: AnalysisJob,
        plan: AnalysisPlan,
        snapshot: SnapshotOutput,
        cancellation_token: CancellationToken | None = None,
    ) -> StaticPhaseOutput:
        """Run planned static analyzers under guest limits and enforce 5-step durable freeze barrier."""
        if cancellation_token and cancellation_token.is_cancelled:
            raise asyncio.CancelledError("Static execution cancelled before start")

        # HIGH-01 / HIGH-04: Validate all static phase steps against strict allowlist BEFORE any Worker command
        for step in plan.static_phase_steps:
            err = self._validate_static_step(step, plan)
            if err:
                return StaticPhaseOutput(
                    freeze_result=StaticFreezeResult(
                        job_id=job.job_id,
                        freeze_succeeded=False,
                        static_steps_total=len(plan.static_phase_steps),
                        static_steps_recorded=0,
                        failure_reason=f"STATIC_STEP_VALIDATION_FAILED: {err}",
                    ),
                    executions=[],
                )

        # Extract verified repository file set for path-provenance gating
        valid_repo_paths: set[str] | None = None
        if snapshot and snapshot.payload:
            payload = snapshot.payload
            if hasattr(payload, "manifest") and hasattr(payload.manifest, "files"):
                valid_repo_paths = {f.path for f in payload.manifest.files}
            elif hasattr(payload, "files") and isinstance(payload.files, dict):
                valid_repo_paths = set(payload.files.keys())

        # Safe Mypy config provisioning: write hardened ini file if mypy is planned
        mypy_scheduled = any(step.tool_id == "python.mypy" for step in plan.static_phase_steps)
        mypy_is_safe = (
            mypy_scheduled
            and not any(
                u.tool_id == "python.mypy" and u.reason_code == "INCONCLUSIVE_UNSAFE_CONFIGURATION"
                for u in plan.unavailable_tools
            )
        )
        if mypy_is_safe:
            mypy_step = next(s for s in plan.static_phase_steps if s.tool_id == "python.mypy")
            if mypy_step.config_policy == "REPOMIND_CONTROLLED_NO_PLUGINS":
                await self.client.write_file(
                    job.worker_name,
                    HARDENED_MYPY_CONFIG_PATH,
                    HARDENED_MYPY_INI.encode("utf-8"),
                )

        executions: list[ToolExecution] = []
        all_evidence: list[EvidenceItem] = []
        all_findings: list[Finding] = []
        all_failures: list[ToolFailure] = []
        execution_metadata_by_id: dict[str, dict[str, Any]] = {}
        artifact_sha256_manifest: dict[str, str] = {}
        sha_mismatch_detected = False
        sha_mismatch_reason = ""
        artifact_collection_failed = False
        artifact_collection_failure_reason = ""

        # MEDIUM-02: Track files created specifically by this execution batch for atomic rollback
        created_artifact_files: list[Path] = []
        job_art_dir = (self.artifacts_dir / job.job_id).resolve()

        # Step 1: Execute all planned static steps sequentially
        for step in plan.static_phase_steps:
            if cancellation_token and cancellation_token.is_cancelled:
                self._rollback_created_artifacts(created_artifact_files, job_art_dir)
                raise asyncio.CancelledError("Static execution cancelled by caller token")

            execution_id = f"exec_{uuid.uuid4().hex[:12]}"
            tool_def = self.catalog.get(step.tool_id)
            tool_version = str(getattr(tool_def, "version", "") or "0.1.0")
            started_at = datetime.now(UTC).isoformat()
            execution_metadata_by_id[execution_id] = {
                "tool_name": str(getattr(tool_def, "name", step.tool_id)),
                "source_commit_sha": job.resolved_commit_sha,
                "phase": "static",
                "command_metadata": {
                    "argv": list(step.command),
                    "output_format": step.output_format,
                    "result_file": step.result_file,
                    "timeout_seconds": step.timeout_seconds,
                    "max_ram_mb": step.max_ram_mb,
                    "ulimit_v_kb": step.ulimit_v_kb,
                    "parallelism_limit": 1 if step.tool_id == "python.ruff" else None,
                },
                "parser_status": "NOT_RUN",
                "artifact_verification_status": "PENDING",
            }

            # Handle UNAVAILABLE tool (e.g. unsafe mypy plugin detected by planner)
            step_is_unsafe_mypy = (
                step.tool_id == "python.mypy"
                and (
                    step.config_policy != "REPOMIND_CONTROLLED_NO_PLUGINS"
                    or any(
                        u.tool_id == "python.mypy"
                        and u.reason_code == "INCONCLUSIVE_UNSAFE_CONFIGURATION"
                        for u in plan.unavailable_tools
                    )
                )
            )
            if step_is_unsafe_mypy:
                finished_at = datetime.now(UTC).isoformat()
                exe = ToolExecution(
                    execution_id=execution_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.UNAVAILABLE,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=None,
                    duration_ms=0,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=execution_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.UNAVAILABLE,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=None,
                    epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                    failure_reason="INCONCLUSIVE_UNSAFE_CONFIGURATION",
                    counts_as_clean=False,
                    created_at=finished_at,
                )
                executions.append(exe)
                all_failures.append(fl)
                execution_metadata_by_id[execution_id]["termination_reason"] = (
                    "UNSAFE_MYPY_CONFIGURATION"
                )
                continue

            # Check if remote result file path is safe before executing
            is_structured = step.output_format == "json"
            if is_structured and step.result_file:
                try:
                    _validate_remote_result_path(step.result_file)
                except ValueError as exc:
                    finished_at = datetime.now(UTC).isoformat()
                    exe = ToolExecution(
                        execution_id=execution_id,
                        job_id=job.job_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.CRASHED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=-1,
                        duration_ms=0,
                        started_at=started_at,
                        finished_at=finished_at,
                    )
                    fl = ToolFailure(
                        failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                        job_id=job.job_id,
                        execution_id=execution_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.CRASHED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=-1,
                        epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,
                        failure_reason=f"ARTIFACT_PATH_TRAVERSAL: {exc}",
                        counts_as_clean=False,
                        created_at=finished_at,
                    )
                    executions.append(exe)
                    all_failures.append(fl)
                    cleanup_errs = self._rollback_created_artifacts(created_artifact_files, job_art_dir)
                    err_msg = f"ARTIFACT_PATH_TRAVERSAL: {exc}"
                    if cleanup_errs:
                        err_msg += f"; Rollback cleanup errors: {'; '.join(cleanup_errs)}"
                    return StaticPhaseOutput(
                        freeze_result=StaticFreezeResult(
                            job_id=job.job_id,
                            freeze_succeeded=False,
                            static_steps_total=len(plan.static_phase_steps),
                            static_steps_recorded=len(executions),
                            failure_reason=err_msg,
                        ),
                        executions=executions,
                    )

            # Build wrapped guest command
            path_export = f"export PATH={shlex.quote(WORKER_TOOLS_BIN)}:$PATH"
            parallelism_export = (
                "export RAYON_NUM_THREADS=1 && "
                if step.tool_id == "python.ruff"
                else ""
            )
            quoted_cmd = " ".join(shlex.quote(arg) for arg in step.command)

            if is_structured and step.result_file:
                shell_script = (
                    f"mkdir -p /workspace/results && cd /workspace && {path_export} && {parallelism_export}"
                    f"ulimit -v {step.ulimit_v_kb} && "
                    f"(ulimit -u 64 2>/dev/null || true) && "
                    f"timeout --kill-after=5s {step.timeout_seconds} {quoted_cmd} > {shlex.quote(step.result_file)}"
                )
            else:
                shell_script = (
                    f"cd /workspace && {path_export} && {parallelism_export}"
                    f"ulimit -v {step.ulimit_v_kb} && "
                    f"(ulimit -u 64 2>/dev/null || true) && "
                    f"timeout --kill-after=5s {step.timeout_seconds} {quoted_cmd}"
                )
            wrapped_cmd = ["sh", "-c", shell_script]

            if self.remote_journal is not None:
                expected_remote_artifacts = (
                    [
                        {
                            "artifact_name": f"{step.tool_id.replace('.', '_')}.json",
                            "remote_artifact_path": step.result_file,
                            "artifact_type": "structured_result",
                            "required": True,
                        }
                    ]
                    if is_structured and step.result_file
                    else []
                )
                self.remote_journal.begin(
                    execution_id=execution_id,
                    job=job,
                    tool_name=str(getattr(tool_def, "name", step.tool_id)),
                    tool_version=tool_version,
                    command=wrapped_cmd,
                    metadata={
                        "phase": "static",
                        "expected_artifacts": expected_remote_artifacts,
                        "local_execution_id_only": True,
                        "remote_query_supported": False,
                    },
                )

            t0 = time.monotonic()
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
                    self.remote_journal.uncertain(execution_id, type(exc).__name__)
                duration_ms = int((time.monotonic() - t0) * 1000)
                finished_at = datetime.now(UTC).isoformat()
                execution_metadata_by_id[execution_id].update(
                    {
                        "termination_reason": "REMOTE_EXECUTION_ERROR",
                        "execution_error_type": type(exc).__name__,
                        "parser_status": "NOT_RUN",
                        "artifact_verification_status": "NOT_AVAILABLE",
                    }
                )
                exe = ToolExecution(
                    execution_id=execution_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=-1,
                    duration_ms=duration_ms,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=execution_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=-1,
                    epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,
                    failure_reason=f"Tool execution failed: {exc}",
                    counts_as_clean=False,
                    created_at=finished_at,
                )
                executions.append(exe)
                all_failures.append(fl)
                continue

            if self.remote_journal is not None:
                self.remote_journal.completed(execution_id, exit_code)
                self.remote_journal.collecting(execution_id)

            stdout, trunc_out = _truncate_text(raw_stdout, self.limits.max_stdout_bytes)
            stderr, trunc_err = _truncate_text(raw_stderr, self.limits.max_stderr_bytes)
            finished_at = datetime.now(UTC).isoformat()
            metadata = execution_metadata_by_id[execution_id]
            metadata.update(
                {
                    "exit_code": exit_code,
                    "duration_ms": duration_ms,
                    "timeout_status": exit_code == 124,
                    "termination_reason": (
                        "TIMEOUT"
                        if exit_code == 124
                        else "NORMAL_EXIT"
                        if exit_code in (0, 1)
                        else f"ABNORMAL_EXIT_{exit_code}"
                    ),
                    "stdout_truncated": trunc_out,
                    "stderr_truncated": trunc_err,
                    "stdout_bytes_captured": len(stdout.encode("utf-8", errors="replace")),
                    "stderr_bytes_captured": len(stderr.encode("utf-8", errors="replace")),
                    "stdout_bytes_received": len(raw_stdout.encode("utf-8", errors="replace")),
                    "stderr_bytes_received": len(raw_stderr.encode("utf-8", errors="replace")),
                }
            )
            try:
                stream_artifacts = _persist_execution_streams(
                    artifacts_root=self.artifacts_dir,
                    job_art_dir=job_art_dir,
                    execution_id=execution_id,
                    stdout=stdout,
                    stderr=stderr,
                    created_tracker=created_artifact_files,
                    pending_cleanup=self.pending_cleanup_files,
                    cleanup_warnings=self.cleanup_warnings,
                    write_fault_hook=self.write_fault_hook,
                )
                metadata["artifacts"] = stream_artifacts
                metadata["artifact_verification_status"] = "SHA256_VERIFIED"
            except Exception as stream_exc:
                artifact_collection_failed = True
                artifact_collection_failure_reason = (
                    f"STREAM_ARTIFACT_PERSISTENCE_FAILED: {type(stream_exc).__name__}"
                )
                metadata["artifacts"] = []
                metadata["artifact_verification_status"] = "PERSISTENCE_FAILED"
                metadata["diagnostics"] = [artifact_collection_failure_reason]

            # Preserve a structured result file even when the process timed out or crashed.
            # Such a partial result is evidence of what the tool emitted, never a clean scan.
            if is_structured and step.result_file and exit_code not in (0, 1):
                try:
                    partial_bytes, partial_truncated = await self.transfer.collect_bounded_file(
                        sprite_name=job.worker_name,
                        remote_path=step.result_file,
                        max_bytes=self.limits.max_result_json_bytes,
                    )
                    if partial_bytes:
                        partial_path = (
                            job_art_dir / f"{execution_id}_{step.tool_id.replace('.', '_')}_partial.json"
                        ).resolve()
                        if not partial_path.is_relative_to(self.artifacts_dir):
                            raise ValueError("Partial result artifact escapes artifact root")
                        if self.remote_journal is not None:
                            journal_row = self.store.get_remote_execution(execution_id)
                            if journal_row is None:
                                raise RuntimeError("Remote execution journal row disappeared")
                            await self.remote_journal.publish_manifest(
                                execution=journal_row,
                                artifacts=[
                                    {
                                        "artifact_name": partial_path.name,
                                        "remote_artifact_path": step.result_file,
                                        "artifact_type": "structured_result",
                                        "data": partial_bytes,
                                        "local_path": str(partial_path),
                                    }
                                ],
                            )
                        _atomic_write_artifact(
                            partial_path,
                            partial_bytes,
                            created_artifact_files,
                            pending_cleanup=self.pending_cleanup_files,
                            cleanup_warnings=self.cleanup_warnings,
                            write_fault_hook=self.write_fault_hook,
                        )
                        metadata.setdefault("artifacts", []).append(
                            {
                                "kind": "partial_tool_result",
                                "path": str(partial_path),
                                "size_bytes": len(partial_bytes),
                                "sha256": hashlib.sha256(partial_bytes).hexdigest(),
                            }
                        )
                        metadata["partial_result_truncated"] = partial_truncated
                        metadata["partial_result_parser_status"] = (
                            JSONParseStatus.INPUT_TOO_LARGE.value
                            if partial_truncated
                            else "NOT_PARSED_ABNORMAL_EXIT"
                        )
                except Exception as partial_exc:  # noqa: BLE001 - retain primary exit status
                    metadata.setdefault("diagnostics", []).append(
                        f"PARTIAL_RESULT_UNAVAILABLE: {type(partial_exc).__name__}"
                    )
                    metadata["partial_result_parser_status"] = "UNAVAILABLE"

            # Handle timeout
            if exit_code == 124:
                exe = ToolExecution(
                    execution_id=execution_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.TIMED_OUT,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=124,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=execution_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.TIMED_OUT,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=124,
                    epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                    failure_reason=f"Command timed out (exit code 124) after {step.timeout_seconds}s",
                    counts_as_clean=False,
                    created_at=finished_at,
                )
                executions.append(exe)
                all_failures.append(fl)
                continue

            # Handle crash / abnormal non-zero exit code
            if exit_code not in (0, 1):
                exe = ToolExecution(
                    execution_id=execution_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=execution_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.CRASHED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,
                    failure_reason=f"Tool crashed with exit code {exit_code}: {stderr[:200] if stderr else 'abnormal termination'}",
                    counts_as_clean=False,
                    created_at=finished_at,
                )
                executions.append(exe)
                all_failures.append(fl)
                continue

            # Handle structured file collection (Ruff, Bandit)
            if is_structured and step.result_file:
                file_truncated = False
                file_bytes = b""
                try:
                    file_bytes, file_truncated = await self.transfer.collect_bounded_file(
                        sprite_name=job.worker_name,
                        remote_path=step.result_file,
                        max_bytes=self.limits.max_result_json_bytes,
                    )
                except Exception as exc:
                    # HIGH-02: Do NOT substitute empty or arbitrary stdout on collection failure.
                    # Record terminal ToolExecution with INCONCLUSIVE and fail closed.
                    collection_failure_reason = (
                        f"ARTIFACT_COLLECTION_FAILED: Failed to collect remote result file "
                        f"'{step.result_file}': {exc}"
                    )
                    exe = ToolExecution(
                        execution_id=execution_id,
                        job_id=job.job_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=exit_code,
                        duration_ms=duration_ms,
                        stdout_truncated=trunc_out,
                        stderr_truncated=trunc_err,
                        artifact_path=None,
                        artifact_sha256=None,
                        started_at=started_at,
                        finished_at=finished_at,
                    )
                    fl = ToolFailure(
                        failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                        job_id=job.job_id,
                        execution_id=execution_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=exit_code,
                        epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,
                        failure_reason=collection_failure_reason,
                        counts_as_clean=False,
                        created_at=finished_at,
                    )
                    executions.append(exe)
                    all_failures.append(fl)
                    artifact_collection_failed = True
                    artifact_collection_failure_reason = collection_failure_reason
                    execution_metadata_by_id[execution_id].update(
                        {
                            "parser_status": "ARTIFACT_COLLECTION_FAILED",
                            "artifact_verification_status": "INCOMPLETE",
                            "diagnostics": [collection_failure_reason],
                        }
                    )
                    continue

                art_sha = hashlib.sha256(file_bytes).hexdigest()
                artifact_sha256_manifest[step.result_file] = art_sha

                if (
                    self.expected_artifact_shas
                    and step.result_file in self.expected_artifact_shas
                ):
                    expected = self.expected_artifact_shas[step.result_file]
                    if art_sha != expected:
                        sha_mismatch_detected = True
                        sha_mismatch_reason = (
                            f"Artifact SHA-256 mismatch for {step.result_file}: "
                            f"expected {expected}, computed {art_sha}"
                        )

                # MEDIUM-01 / MEDIUM-02: Durably store raw structured artifact on Control Plane with metadata sidecar
                safe_tool = step.tool_id.replace(".", "_")
                target_file = (job_art_dir / f"{execution_id}_{safe_tool}.json").resolve()
                meta_file = (job_art_dir / f"{execution_id}_{safe_tool}.meta.json").resolve()

                if not target_file.is_relative_to(self.artifacts_dir):
                    cleanup_errs = self._rollback_created_artifacts(created_artifact_files, job_art_dir)
                    return StaticPhaseOutput(
                        freeze_result=StaticFreezeResult(
                            job_id=job.job_id,
                            freeze_succeeded=False,
                            static_steps_total=len(plan.static_phase_steps),
                            static_steps_recorded=len(executions),
                            failure_reason="Control Plane artifact path traversal detected",
                        ),
                        executions=executions,
                    )

                try:
                    job_art_dir.mkdir(parents=True, exist_ok=True)
                    if self.remote_journal is not None:
                        journal_row = self.store.get_remote_execution(execution_id)
                        if journal_row is None:
                            raise RuntimeError("Remote execution journal row disappeared")
                        await self.remote_journal.publish_manifest(
                            execution=journal_row,
                            artifacts=[
                                {
                                    "artifact_name": target_file.name,
                                    "remote_artifact_path": step.result_file,
                                    "artifact_type": "structured_result",
                                    "data": file_bytes,
                                    "local_path": str(target_file),
                                }
                            ],
                        )
                    _atomic_write_artifact(
                        target_file,
                        file_bytes,
                        created_artifact_files,
                        pending_cleanup=self.pending_cleanup_files,
                        cleanup_warnings=self.cleanup_warnings,
                        write_fault_hook=self.write_fault_hook,
                    )

                    if self.sidecar_fault_hook is not None:
                        self.sidecar_fault_hook(meta_file)

                    meta_payload = {
                        "execution_id": execution_id,
                        "job_id": job.job_id,
                        "tool_id": step.tool_id,
                        "tool_name": metadata["tool_name"],
                        "tool_version": tool_version,
                        "source_commit_sha": job.resolved_commit_sha,
                        "original_filename": PurePosixPath(step.result_file).name,
                        "artifact_path": str(target_file),
                        "artifact_sha256": art_sha,
                        "size_bytes": len(file_bytes),
                        "created_at": datetime.now(UTC).isoformat(),
                        "parser_status": "PENDING",
                        "verification_status": "SHA256_VERIFIED",
                    }
                    _atomic_write_artifact(
                        meta_file,
                        json.dumps(meta_payload, indent=2),
                        created_artifact_files,
                        pending_cleanup=self.pending_cleanup_files,
                        cleanup_warnings=self.cleanup_warnings,
                        write_fault_hook=self.write_fault_hook,
                    )
                    metadata["artifacts"].append(
                        {
                            "kind": "tool_result_metadata",
                            "path": str(meta_file),
                            "size_bytes": meta_file.stat().st_size,
                            "sha256": hashlib.sha256(meta_file.read_bytes()).hexdigest(),
                        }
                    )
                    art_local_path = str(target_file)
                    metadata["artifacts"].append(
                        {
                            "kind": "tool_result",
                            "path": art_local_path,
                            "size_bytes": len(file_bytes),
                            "sha256": art_sha,
                        }
                    )
                except Exception as write_exc:
                    cleanup_errs = self._rollback_created_artifacts(created_artifact_files, job_art_dir)
                    err_msg = f"Failed to persist raw artifact to Control Plane: {write_exc}"
                    if cleanup_errs:
                        err_msg += f"; Rollback cleanup errors: {'; '.join(cleanup_errs)}"
                    return StaticPhaseOutput(
                        freeze_result=StaticFreezeResult(
                            job_id=job.job_id,
                            freeze_succeeded=False,
                            static_steps_total=len(plan.static_phase_steps),
                            static_steps_recorded=len(executions),
                            failure_reason=err_msg,
                        ),
                        executions=executions,
                    )

                if file_truncated:
                    metadata["parser_status"] = JSONParseStatus.INPUT_TOO_LARGE.value
                    metadata["artifact_verification_status"] = "SHA256_VERIFIED"
                    metadata["parser_errors"] = [
                        "Result artifact exceeded the configured byte limit"
                    ]
                    exe = ToolExecution(
                        execution_id=execution_id,
                        job_id=job.job_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=exit_code,
                        duration_ms=duration_ms,
                        stdout_truncated=trunc_out,
                        stderr_truncated=trunc_err,
                        artifact_path=art_local_path,
                        artifact_sha256=art_sha,
                        started_at=started_at,
                        finished_at=finished_at,
                    )
                    fl = ToolFailure(
                        failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                        job_id=job.job_id,
                        execution_id=execution_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=exit_code,
                        epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                        failure_reason="PARSE_ERROR: Result file exceeded maximum size limit and was truncated",
                        counts_as_clean=False,
                        created_at=finished_at,
                    )
                    executions.append(exe)
                    all_failures.append(fl)
                    continue

                expected_json_type = list if step.tool_id == "python.ruff" else dict
                parse_result = extract_json_document(
                    file_bytes,
                    source_artifact=step.result_file,
                    expected_type=expected_json_type,
                    max_bytes=self.limits.max_result_json_bytes,
                )
                metadata["parser_status"] = parse_result.parser_status.value
                metadata["parser_diagnostics"] = list(parse_result.diagnostics)
                metadata["parser_errors"] = list(parse_result.errors)
                metadata["parser_warnings"] = list(parse_result.warnings)
                metadata["document_start"] = parse_result.document_start
                metadata["document_end"] = parse_result.document_end
                if not parse_result.succeeded:
                    exe = ToolExecution(
                        execution_id=execution_id,
                        job_id=job.job_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=exit_code,
                        duration_ms=duration_ms,
                        stdout_truncated=trunc_out,
                        stderr_truncated=trunc_err,
                        artifact_path=art_local_path,
                        artifact_sha256=art_sha,
                        started_at=started_at,
                        finished_at=finished_at,
                    )
                    fl = ToolFailure(
                        failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                        job_id=job.job_id,
                        execution_id=execution_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=exit_code,
                        epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                        failure_reason=(
                            f"PARSE_ERROR: {parse_result.parser_status.value}; "
                            + "; ".join(parse_result.errors)
                        ),
                        counts_as_clean=False,
                        created_at=finished_at,
                    )
                    executions.append(exe)
                    all_failures.append(fl)
                    continue

                parsed_json = parse_result.parsed_payload

                try:
                    if step.tool_id == "python.ruff":
                        step_findings, step_evidence = _parse_ruff_findings(
                            parsed_json,
                            job.job_id,
                            execution_id,
                            tool_version,
                            valid_repo_paths,
                            repo=job.repo,
                            commit_sha=job.resolved_commit_sha,
                            source_artifact_sha256=art_sha,
                        )
                    elif step.tool_id == "python.bandit":
                        step_findings, step_evidence = _parse_bandit_findings(
                            parsed_json,
                            job.job_id,
                            execution_id,
                            tool_version,
                            valid_repo_paths,
                            repo=job.repo,
                            commit_sha=job.resolved_commit_sha,
                            source_artifact_sha256=art_sha,
                        )
                    else:
                        step_findings, step_evidence = [], []
                except Exception as exc:
                    metadata["parser_status"] = JSONParseStatus.SCHEMA_INVALID.value
                    metadata["parser_errors"] = [
                        f"Tool result schema rejected ({type(exc).__name__})"
                    ]
                    exe = ToolExecution(
                        execution_id=execution_id,
                        job_id=job.job_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=exit_code,
                        duration_ms=duration_ms,
                        stdout_truncated=trunc_out,
                        stderr_truncated=trunc_err,
                        artifact_path=art_local_path,
                        artifact_sha256=art_sha,
                        started_at=started_at,
                        finished_at=finished_at,
                    )
                    fl = ToolFailure(
                        failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                        job_id=job.job_id,
                        execution_id=execution_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=exit_code,
                        epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                        failure_reason=f"PARSE_ERROR: Schema error: {exc}",
                        counts_as_clean=False,
                        created_at=finished_at,
                    )
                    executions.append(exe)
                    all_failures.append(fl)
                    continue

                reported_errors = (
                    parsed_json.get("errors", [])
                    if step.tool_id == "python.bandit"
                    and isinstance(parsed_json, dict)
                    else []
                )
                metadata["tool_reported_error_count"] = len(reported_errors)
                if len(step_findings) > 0:
                    outcome = AnalysisOutcome.FINDINGS
                if len(step_findings) == 0 and exit_code == 0 and not metadata.get(
                    "tool_reported_error_count", 0
                ):
                    outcome = AnalysisOutcome.CLEAN
                elif len(step_findings) == 0:
                    outcome = AnalysisOutcome.INCONCLUSIVE

                exe = ToolExecution(
                    execution_id=execution_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=outcome,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    artifact_path=art_local_path,
                    artifact_sha256=art_sha,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                executions.append(exe)

                if outcome == AnalysisOutcome.FINDINGS:
                    all_findings.extend(step_findings)
                    all_evidence.extend(step_evidence)
                if outcome == AnalysisOutcome.INCONCLUSIVE or metadata.get(
                    "tool_reported_error_count", 0
                ):
                    reported_error_count = metadata.get("tool_reported_error_count", 0)
                    fl = ToolFailure(
                        failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                        job_id=job.job_id,
                        execution_id=execution_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=outcome,
                        exit_code=exit_code,
                        epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                        failure_reason=(
                            f"Bandit reported {reported_error_count} scan error(s)"
                            if reported_error_count
                            else f"Tool exited with code {exit_code} with 0 parsed findings"
                        ),
                        counts_as_clean=False,
                        created_at=finished_at,
                    )
                    all_failures.append(fl)
                continue

            # Handle non-structured tool (Mypy)
            mypy_bytes = raw_stdout.encode("utf-8")
            art_sha = hashlib.sha256(mypy_bytes).hexdigest()
            artifact_sha256_manifest[f"{step.tool_id}:stdout"] = art_sha

            # MEDIUM-01 / MEDIUM-02: Durably persist bounded Mypy output on Control Plane with metadata sidecar
            safe_tool = step.tool_id.replace(".", "_")
            target_file = (job_art_dir / f"{execution_id}_{safe_tool}_stdout.txt").resolve()
            meta_file = (job_art_dir / f"{execution_id}_{safe_tool}_stdout.meta.json").resolve()

            if not target_file.is_relative_to(self.artifacts_dir):
                cleanup_errs = self._rollback_created_artifacts(created_artifact_files, job_art_dir)
                return StaticPhaseOutput(
                    freeze_result=StaticFreezeResult(
                        job_id=job.job_id,
                        freeze_succeeded=False,
                        static_steps_total=len(plan.static_phase_steps),
                        static_steps_recorded=len(executions),
                        failure_reason="Control Plane artifact path traversal detected",
                    ),
                    executions=executions,
                )

            try:
                job_art_dir.mkdir(parents=True, exist_ok=True)
                _atomic_write_artifact(
                    target_file,
                    mypy_bytes,
                    created_artifact_files,
                    pending_cleanup=self.pending_cleanup_files,
                    cleanup_warnings=self.cleanup_warnings,
                    write_fault_hook=self.write_fault_hook,
                )

                if self.sidecar_fault_hook is not None:
                    self.sidecar_fault_hook(meta_file)

                meta_payload = {
                    "execution_id": execution_id,
                    "job_id": job.job_id,
                    "tool_id": step.tool_id,
                    "tool_name": metadata["tool_name"],
                    "tool_version": tool_version,
                    "source_commit_sha": job.resolved_commit_sha,
                    "original_filename": f"{safe_tool}_stdout.txt",
                    "artifact_path": str(target_file),
                    "artifact_sha256": art_sha,
                    "size_bytes": len(mypy_bytes),
                    "created_at": datetime.now(UTC).isoformat(),
                    "parser_status": "TEXT_DIAGNOSTICS",
                    "verification_status": "SHA256_VERIFIED",
                }
                _atomic_write_artifact(
                    meta_file,
                    json.dumps(meta_payload, indent=2),
                    created_artifact_files,
                    pending_cleanup=self.pending_cleanup_files,
                    cleanup_warnings=self.cleanup_warnings,
                    write_fault_hook=self.write_fault_hook,
                )
                art_local_path = str(target_file)
                metadata["parser_status"] = "TEXT_DIAGNOSTICS"
                metadata["artifact_verification_status"] = "SHA256_VERIFIED"
                metadata["artifacts"].extend(
                    [
                        {
                            "kind": "tool_result",
                            "path": str(target_file),
                            "size_bytes": len(mypy_bytes),
                            "sha256": art_sha,
                        },
                        {
                            "kind": "tool_result_metadata",
                            "path": str(meta_file),
                            "size_bytes": meta_file.stat().st_size,
                            "sha256": hashlib.sha256(meta_file.read_bytes()).hexdigest(),
                        },
                    ]
                )
            except Exception as write_exc:
                cleanup_errs = self._rollback_created_artifacts(created_artifact_files, job_art_dir)
                err_msg = f"Failed to persist raw Mypy output to Control Plane: {write_exc}"
                if cleanup_errs:
                    err_msg += f"; Rollback cleanup errors: {'; '.join(cleanup_errs)}"
                return StaticPhaseOutput(
                    freeze_result=StaticFreezeResult(
                        job_id=job.job_id,
                        freeze_succeeded=False,
                        static_steps_total=len(plan.static_phase_steps),
                        static_steps_recorded=len(executions),
                        failure_reason=err_msg,
                    ),
                    executions=executions,
                )

            # HIGH-03: Truncation check for Mypy. Result must NOT be CLEAN.
            if trunc_out or trunc_err:
                trunc_parts = []
                if trunc_out:
                    trunc_parts.append("stdout")
                if trunc_err:
                    trunc_parts.append("stderr")
                trunc_desc = " and ".join(trunc_parts)
                trunc_reason = (
                    f"OUTPUT_TRUNCATED: Mypy {trunc_desc} exceeded maximum byte limit and was truncated"
                )
                exe = ToolExecution(
                    execution_id=execution_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    artifact_path=art_local_path,
                    artifact_sha256=art_sha,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                fl = ToolFailure(
                    failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                    job_id=job.job_id,
                    execution_id=execution_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                    exit_code=exit_code,
                    epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                    failure_reason=trunc_reason,
                    counts_as_clean=False,
                    created_at=finished_at,
                )
                executions.append(exe)
                all_failures.append(fl)
                continue

            if exit_code == 0:
                exe = ToolExecution(
                    execution_id=execution_id,
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    tool_version=tool_version,
                    phase="static",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.CLEAN,
                    exit_code=0,
                    duration_ms=duration_ms,
                    stdout_truncated=trunc_out,
                    stderr_truncated=trunc_err,
                    artifact_path=art_local_path,
                    artifact_sha256=art_sha,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                executions.append(exe)
            elif exit_code == 1:
                step_findings, step_evidence = _parse_mypy_findings(
                    raw_stdout,
                    job.job_id,
                    execution_id,
                    tool_version,
                    valid_repo_paths,
                    repo=job.repo,
                    commit_sha=job.resolved_commit_sha,
                    source_artifact_sha256=art_sha,
                )
                if len(step_findings) > 0:
                    exe = ToolExecution(
                        execution_id=execution_id,
                        job_id=job.job_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.FINDINGS,
                        exit_code=1,
                        duration_ms=duration_ms,
                        stdout_truncated=trunc_out,
                        stderr_truncated=trunc_err,
                        artifact_path=art_local_path,
                        artifact_sha256=art_sha,
                        started_at=started_at,
                        finished_at=finished_at,
                    )
                    executions.append(exe)
                    all_findings.extend(step_findings)
                    all_evidence.extend(step_evidence)
                else:
                    exe = ToolExecution(
                        execution_id=execution_id,
                        job_id=job.job_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=1,
                        duration_ms=duration_ms,
                        stdout_truncated=trunc_out,
                        stderr_truncated=trunc_err,
                        artifact_path=art_local_path,
                        artifact_sha256=art_sha,
                        started_at=started_at,
                        finished_at=finished_at,
                    )
                    fl = ToolFailure(
                        failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                        job_id=job.job_id,
                        execution_id=execution_id,
                        tool_id=step.tool_id,
                        tool_version=tool_version,
                        phase="static",
                        execution_status=ExecutionStatus.COMPLETED,
                        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                        exit_code=1,
                        epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
                        failure_reason="Tool exited with code 1 with 0 parsed findings",
                        counts_as_clean=False,
                        created_at=finished_at,
                    )
                    executions.append(exe)
                    all_failures.append(fl)

        # Step 2: Verify all planned static steps have terminal execution records
        if len(executions) != len(plan.static_phase_steps):
            cleanup_errs = self._rollback_created_artifacts(created_artifact_files, job_art_dir)
            err_msg = "Missing terminal execution for one or more static steps"
            if cleanup_errs:
                err_msg += f"; Rollback cleanup errors: {'; '.join(cleanup_errs)}"
            return StaticPhaseOutput(
                freeze_result=StaticFreezeResult(
                    job_id=job.job_id,
                    freeze_succeeded=False,
                    static_steps_total=len(plan.static_phase_steps),
                    static_steps_recorded=len(executions),
                    failure_reason=err_msg,
                ),
                executions=executions,
            )

        # Step 3: Check SHA-256 integrity
        if sha_mismatch_detected:
            cleanup_errs = self._rollback_created_artifacts(created_artifact_files, job_art_dir)
            err_msg = sha_mismatch_reason or "Artifact SHA-256 integrity verification failed"
            if cleanup_errs:
                err_msg += f"; Rollback cleanup errors: {'; '.join(cleanup_errs)}"
            return StaticPhaseOutput(
                freeze_result=StaticFreezeResult(
                    job_id=job.job_id,
                    freeze_succeeded=False,
                    static_steps_total=len(plan.static_phase_steps),
                    static_steps_recorded=len(executions),
                    failure_reason=err_msg,
                ),
                executions=executions,
            )

        # Step 4: Durably persist static evidence set into SQLite
        try:
            finalized_executions: list[ToolExecution] = []
            for execution in executions:
                metadata = execution_metadata_by_id.get(execution.execution_id, {})
                metadata["execution_status"] = execution.execution_status.value
                metadata["analysis_outcome"] = execution.analysis_outcome.value
                metadata["artifact_path"] = execution.artifact_path
                metadata["artifact_sha256"] = execution.artifact_sha256
                metadata["source_commit_sha"] = job.resolved_commit_sha
                metadata["source_snapshot_sha256"] = snapshot.snapshot_sha256

                metadata_path = (
                    job_art_dir / f"{execution.execution_id}_execution_metadata.json"
                ).resolve()
                if not metadata_path.is_relative_to(self.artifacts_dir):
                    raise ValueError("Execution metadata artifact escapes artifact root")
                metadata_bytes = json.dumps(
                    metadata, ensure_ascii=False, sort_keys=True, indent=2
                ).encode("utf-8")
                _atomic_write_artifact(
                    metadata_path,
                    metadata_bytes,
                    created_artifact_files,
                    pending_cleanup=self.pending_cleanup_files,
                    cleanup_warnings=self.cleanup_warnings,
                    write_fault_hook=self.write_fault_hook,
                )
                metadata.setdefault("artifacts", []).append(
                    {
                        "kind": "execution_metadata",
                        "path": str(metadata_path),
                        "size_bytes": len(metadata_bytes),
                        "sha256": hashlib.sha256(metadata_bytes).hexdigest(),
                    }
                )
                finalized_executions.append(
                    execution.model_copy(update={"execution_metadata": metadata})
                )

            executions = finalized_executions
            self.store.save_static_execution_batch(
                job_id=job.job_id,
                executions=executions,
                evidence_items=all_evidence,
                findings=all_findings,
                failures=all_failures,
                _after_insert_hook=self.store_fault_hook,
            )
        except Exception as exc:
            # MEDIUM-02: Safely rollback all raw artifacts created in this batch on SQLite transaction failure
            cleanup_errs = self._rollback_created_artifacts(created_artifact_files, job_art_dir)
            err_msg = f"SQLITE_COMMIT_ERROR: {exc}"
            if cleanup_errs:
                err_msg += f"; Rollback cleanup errors: {'; '.join(cleanup_errs)}"
            return StaticPhaseOutput(
                freeze_result=StaticFreezeResult(
                    job_id=job.job_id,
                    freeze_succeeded=False,
                    static_steps_total=len(plan.static_phase_steps),
                    static_steps_recorded=len(executions),
                    failure_reason=err_msg,
                ),
                executions=executions,
            )

        if self.remote_journal is not None:
            try:
                for execution in executions:
                    journal_row = self.store.get_remote_execution(execution.execution_id)
                    if journal_row is None:
                        continue
                    metadata = execution_metadata_by_id.get(execution.execution_id, {})
                    if metadata.get("artifact_verification_status") != "SHA256_VERIFIED":
                        continue
                    expected = metadata.get("command_metadata", {}).get("result_file")
                    if expected and self.store.get_remote_artifact_manifest(
                        execution.execution_id
                    ) is None:
                        continue
                    self.remote_journal.mark_published_and_verified(
                        execution.execution_id
                    )
            except Exception as journal_error:
                return StaticPhaseOutput(
                    freeze_result=StaticFreezeResult(
                        job_id=job.job_id,
                        freeze_succeeded=False,
                        static_steps_total=len(plan.static_phase_steps),
                        static_steps_recorded=len(executions),
                        failure_reason=(
                            "REMOTE_EXECUTION_JOURNAL_VERIFICATION_FAILED:"
                            f"{type(journal_error).__name__}"
                        ),
                    ),
                    executions=executions,
                )

        # HIGH-02 / HIGH-05: Do not freeze if any required artifact collection failed.
        # Note (HIGH-05): Since SQLite transaction committed successfully above, we MUST NOT
        # delete files referenced by committed records. We preserve the artifacts and keep
        # freeze_succeeded=False so the orchestrator prevents test phase and flags the failure.
        if artifact_collection_failed:
            err_msg = (
                artifact_collection_failure_reason
                or "Artifact collection failed for required structured result"
            )
            return StaticPhaseOutput(
                freeze_result=StaticFreezeResult(
                    job_id=job.job_id,
                    freeze_succeeded=False,
                    static_steps_total=len(plan.static_phase_steps),
                    static_steps_recorded=len(executions),
                    failure_reason=err_msg,
                ),
                executions=executions,
            )

        # HIGH-09 / Scenario D: Retry cleanup of any pending temporary files after successful freeze
        if self.pending_cleanup_files:
            retry_cleanup_pending(self.pending_cleanup_files)

        # Step 5: Successful freeze checkpoint
        frozen_at = datetime.now(UTC).isoformat()
        freeze_result = StaticFreezeResult(
            job_id=job.job_id,
            freeze_succeeded=True,
            static_steps_total=len(plan.static_phase_steps),
            static_steps_recorded=len(executions),
            static_findings_count=len(all_findings),
            static_tool_failures_count=len(all_failures),
            artifact_sha256_manifest=artifact_sha256_manifest,
            frozen_at=frozen_at,
        )
        return StaticPhaseOutput(
            freeze_result=freeze_result,
            executions=executions,
        )
