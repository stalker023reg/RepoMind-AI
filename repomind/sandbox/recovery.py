"""Local execution journal and best-effort recovery using the supported Sprite file API."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from repomind.sandbox.client import SpritesClientProtocol

if TYPE_CHECKING:
    from repomind.memory.store import MemoryStore

EXECUTION_ID_RE = re.compile(r"exec_[A-Za-z0-9_-]{8,80}\Z")
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
MAX_REMOTE_MANIFEST_BYTES = 128 * 1024
MAX_REMOTE_ARTIFACT_COUNT = 32
MAX_REMOTE_ARTIFACT_BYTES = 10 * 1024 * 1024
MAX_RECOVERY_AGE = timedelta(hours=24)
MAX_RECOVERY_ATTEMPTS = 5


def _is_remote_file_missing(exc: Exception) -> bool:
    """Recognize the adapter's explicit not-found errors without masking auth/network errors."""
    name = type(exc).__name__.casefold()
    message = str(exc).casefold()
    return name in {"filenotfounderror", "filenotfounderror_", "notfounderror"} or (
        "spritesclienterror" in name and "file not found" in message
    )


class RemoteExecutionStatus(StrEnum):
    CREATED = "CREATED"
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    RUNNING = "RUNNING"
    REMOTE_COMPLETED = "REMOTE_COMPLETED"
    COLLECTING = "COLLECTING"
    ARTIFACTS_PUBLISHED = "ARTIFACTS_PUBLISHED"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    CLEANUP_PENDING = "CLEANUP_PENDING"
    CLEANED = "CLEANED"


ALLOWED_REMOTE_EXECUTION_TRANSITIONS: dict[
    RemoteExecutionStatus, frozenset[RemoteExecutionStatus]
] = {
    RemoteExecutionStatus.CREATED: frozenset(
        {
            RemoteExecutionStatus.SUBMITTING,
            RemoteExecutionStatus.FAILED,
            RemoteExecutionStatus.CANCELLED,
        }
    ),
    RemoteExecutionStatus.SUBMITTING: frozenset(
        {
            RemoteExecutionStatus.SUBMITTED,
            RemoteExecutionStatus.REMOTE_COMPLETED,
            RemoteExecutionStatus.FAILED,
            RemoteExecutionStatus.UNKNOWN,
            RemoteExecutionStatus.CANCELLED,
            RemoteExecutionStatus.EXPIRED,
        }
    ),
    RemoteExecutionStatus.SUBMITTED: frozenset(
        {
            RemoteExecutionStatus.RUNNING,
            RemoteExecutionStatus.REMOTE_COMPLETED,
            RemoteExecutionStatus.FAILED,
            RemoteExecutionStatus.UNKNOWN,
            RemoteExecutionStatus.CANCELLED,
            RemoteExecutionStatus.EXPIRED,
        }
    ),
    RemoteExecutionStatus.RUNNING: frozenset(
        {
            RemoteExecutionStatus.REMOTE_COMPLETED,
            RemoteExecutionStatus.FAILED,
            RemoteExecutionStatus.UNKNOWN,
            RemoteExecutionStatus.CANCELLED,
            RemoteExecutionStatus.EXPIRED,
        }
    ),
    RemoteExecutionStatus.REMOTE_COMPLETED: frozenset(
        {
            RemoteExecutionStatus.COLLECTING,
            RemoteExecutionStatus.FAILED,
            RemoteExecutionStatus.UNKNOWN,
            RemoteExecutionStatus.EXPIRED,
        }
    ),
    RemoteExecutionStatus.COLLECTING: frozenset(
        {
            RemoteExecutionStatus.ARTIFACTS_PUBLISHED,
            RemoteExecutionStatus.FAILED,
            RemoteExecutionStatus.UNKNOWN,
            RemoteExecutionStatus.EXPIRED,
        }
    ),
    RemoteExecutionStatus.ARTIFACTS_PUBLISHED: frozenset(
        {
            RemoteExecutionStatus.VERIFIED,
            RemoteExecutionStatus.FAILED,
            RemoteExecutionStatus.UNKNOWN,
        }
    ),
    RemoteExecutionStatus.VERIFIED: frozenset(
        {RemoteExecutionStatus.CLEANUP_PENDING, RemoteExecutionStatus.CLEANED}
    ),
    RemoteExecutionStatus.FAILED: frozenset(
        {RemoteExecutionStatus.CLEANUP_PENDING, RemoteExecutionStatus.CLEANED}
    ),
    RemoteExecutionStatus.UNKNOWN: frozenset(
        {
            RemoteExecutionStatus.REMOTE_COMPLETED,
            RemoteExecutionStatus.COLLECTING,
            RemoteExecutionStatus.EXPIRED,
        }
    ),
    RemoteExecutionStatus.EXPIRED: frozenset(),
    RemoteExecutionStatus.CANCELLED: frozenset(
        {RemoteExecutionStatus.CLEANUP_PENDING, RemoteExecutionStatus.CLEANED}
    ),
    RemoteExecutionStatus.CLEANUP_PENDING: frozenset(
        {RemoteExecutionStatus.CLEANED, RemoteExecutionStatus.UNKNOWN}
    ),
    RemoteExecutionStatus.CLEANED: frozenset(),
}

INCOMPLETE_REMOTE_EXECUTION_STATES = frozenset(
    {
        RemoteExecutionStatus.CREATED.value,
        RemoteExecutionStatus.SUBMITTING.value,
        RemoteExecutionStatus.SUBMITTED.value,
        RemoteExecutionStatus.RUNNING.value,
        RemoteExecutionStatus.REMOTE_COMPLETED.value,
        RemoteExecutionStatus.COLLECTING.value,
        RemoteExecutionStatus.ARTIFACTS_PUBLISHED.value,
        RemoteExecutionStatus.UNKNOWN.value,
        RemoteExecutionStatus.CLEANUP_PENDING.value,
    }
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def command_fingerprint(command: list[str] | tuple[str, ...]) -> str:
    """Hash argv without storing or logging the command text as an idempotency claim."""
    if not command or any(
        not isinstance(part, str) or "\x00" in part for part in command
    ):
        raise ValueError("Command fingerprint requires non-empty safe argv strings")
    encoded = json.dumps(
        list(command), ensure_ascii=False, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def remote_manifest_path(execution_id: str) -> str:
    if not EXECUTION_ID_RE.fullmatch(execution_id):
        raise ValueError("Invalid execution ID for remote manifest path")
    return f"/workspace/.repomind/manifests/{execution_id}.json"


def _safe_local_artifact_target(
    artifact_root: Path,
    local_value: str,
    job_id: str,
    execution_id: str,
    artifact_name: str,
) -> Path:
    """Resolve a lexical path under the artifact root while rejecting existing symlinks."""
    candidate = (
        Path(local_value)
        if local_value
        else artifact_root / job_id / f"{execution_id}_{artifact_name}"
    )
    if not candidate.is_absolute():
        candidate = artifact_root / candidate
    candidate = Path(os.path.abspath(candidate))
    if artifact_root not in candidate.parents:
        raise ValueError("Recovered local artifact path escapes artifact root")
    cursor = candidate
    while cursor != artifact_root:
        if cursor.is_symlink():
            raise ValueError("Recovered local artifact path contains a symlink")
        cursor = cursor.parent
    if artifact_root.is_symlink():
        raise ValueError("Artifact root is a symlink")
    return candidate


def _validate_remote_artifact_path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise ValueError("Manifest artifact path is invalid")
    path = PurePosixPath(value)
    if (
        not path.is_absolute()
        or str(path) != value
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ValueError("Manifest artifact path must be canonical and absolute")
    try:
        relative = path.relative_to("/workspace/results")
    except ValueError:
        raise ValueError("Manifest artifact path must be under /workspace/results")
    if not str(relative) or str(relative) == ".":
        raise ValueError("Manifest cannot reference the results directory")
    return str(path)


def validate_remote_manifest(
    raw: bytes,
    *,
    execution: dict[str, Any],
) -> dict[str, Any]:
    """Validate remote JSON as untrusted data before reading any referenced artifacts."""
    if not isinstance(raw, bytes):
        raise TypeError("Remote artifact manifest must be bytes")
    if not raw or len(raw) > MAX_REMOTE_MANIFEST_BYTES:
        raise ValueError("Remote artifact manifest is empty or oversized")

    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(
                    "Remote artifact manifest contains duplicate object keys"
                )
            result[key] = value
        return result

    try:
        payload = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=reject_duplicate_keys,
        )
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("Remote artifact manifest is not valid UTF-8 JSON") from exc
    required_keys = {
        "schema_version",
        "manifest_id",
        "created_at",
        "execution_id",
        "job_id",
        "worker_id",
        "repository_id",
        "commit_sha",
        "tool_name",
        "artifacts",
    }
    if (
        not isinstance(payload, dict)
        or set(payload) != required_keys
        or type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 1
    ):
        raise ValueError("Unsupported remote artifact manifest schema")
    identity_fields = {
        "execution_id": execution["execution_id"],
        "job_id": execution["job_id"],
        "worker_id": execution["worker_id"],
        "repository_id": execution["repository_id"],
        "commit_sha": execution["commit_sha"],
        "tool_name": execution["tool_name"],
    }
    for key, expected in identity_fields.items():
        if payload.get(key) != expected:
            raise ValueError(f"Remote artifact manifest {key} mismatch")
    if (
        not isinstance(payload.get("manifest_id"), str)
        or not re.fullmatch(r"rm_[0-9a-f]{24}", payload["manifest_id"])
        or payload["manifest_id"]
        != (
            f"rm_{hashlib.sha256(str(execution['execution_id']).encode()).hexdigest()[:24]}"
        )
    ):
        raise ValueError("Remote artifact manifest ID is invalid")
    try:
        created_at = datetime.fromisoformat(str(payload.get("created_at", "")))
    except ValueError as exc:
        raise ValueError("Remote artifact manifest timestamp is invalid") from exc
    if created_at.tzinfo is None:
        raise ValueError("Remote artifact manifest timestamp must include a timezone")
    entries = payload.get("artifacts")
    if (
        not isinstance(entries, list)
        or not 1 <= len(entries) <= MAX_REMOTE_ARTIFACT_COUNT
    ):
        raise ValueError("Remote artifact manifest entry count is invalid")
    total_bytes = 0
    names: set[str] = set()
    paths: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise TypeError("Remote artifact manifest entry must be an object")
        if set(entry) != {
            "artifact_name",
            "remote_artifact_path",
            "artifact_size",
            "artifact_sha256",
            "artifact_type",
        }:
            raise ValueError("Remote artifact manifest entry has unexpected fields")
        name = entry.get("artifact_name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name)
            or name in names
        ):
            raise ValueError("Remote artifact name is invalid or duplicated")
        path = _validate_remote_artifact_path(entry.get("remote_artifact_path"))
        digest = entry.get("artifact_sha256")
        size = entry.get("artifact_size")
        kind = entry.get("artifact_type")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise ValueError("Remote artifact SHA256 is invalid")
        if (
            isinstance(size, bool)
            or not isinstance(size, int)
            or not 0 <= size <= MAX_REMOTE_ARTIFACT_BYTES
        ):
            raise ValueError("Remote artifact size is invalid")
        if not isinstance(kind, str) or kind not in {
            "structured_result",
            "junit_result",
            "stdout",
            "stderr",
        }:
            raise ValueError("Remote artifact type is invalid")
        if path in paths:
            raise ValueError("Remote artifact path is duplicated")
        names.add(name)
        paths.add(path)
        total_bytes += size
        if total_bytes > MAX_REMOTE_ARTIFACT_BYTES:
            raise ValueError("Remote artifact manifest exceeds total byte limit")
        normalized.append(
            {
                "artifact_name": name,
                "remote_artifact_path": path,
                "artifact_size": size,
                "artifact_sha256": digest,
                "artifact_type": kind,
            }
        )
    return {
        **identity_fields,
        "schema_version": 1,
        "manifest_id": payload.get("manifest_id"),
        "created_at": payload.get("created_at"),
        "artifacts": normalized,
    }


class RemoteExecutionJournal:
    """Small typed façade over the additive SQLite journal tables."""

    def __init__(self, store: MemoryStore, client: SpritesClientProtocol) -> None:
        self.store = store
        self.client = client

    def begin(
        self,
        *,
        execution_id: str,
        job: Any,
        tool_name: str,
        tool_version: str,
        command: list[str],
        metadata: dict[str, Any] | None = None,
    ) -> None:
        created_at = _now()
        self.store.create_remote_execution(
            execution_id=execution_id,
            job_id=job.job_id,
            worker_id=job.worker_name,
            repository_id=job.repo,
            commit_sha=job.resolved_commit_sha,
            tool_name=tool_name,
            tool_version=tool_version,
            command_fingerprint=command_fingerprint(command),
            created_at=created_at,
            metadata=metadata or {},
        )
        self.store.transition_remote_execution(
            execution_id,
            RemoteExecutionStatus.SUBMITTING.value,
            occurred_at=_now(),
            details={"dispatch": "sprites-py sync websocket command"},
        )

    def completed(self, execution_id: str, exit_code: int) -> None:
        self.store.transition_remote_execution(
            execution_id,
            RemoteExecutionStatus.REMOTE_COMPLETED.value,
            occurred_at=_now(),
            remote_exit_code=exit_code,
            details={"completion_source": "run_command returned"},
        )

    def uncertain(self, execution_id: str, error_type: str) -> None:
        self.store.transition_remote_execution(
            execution_id,
            RemoteExecutionStatus.UNKNOWN.value,
            occurred_at=_now(),
            last_error=f"REMOTE_RESULT_AMBIGUOUS:{error_type[:80]}",
            details={"reason": "run_command did not return a durable result"},
        )

    def collecting(self, execution_id: str) -> None:
        self.store.transition_remote_execution(
            execution_id,
            RemoteExecutionStatus.COLLECTING.value,
            occurred_at=_now(),
        )

    async def publish_manifest(
        self,
        *,
        execution: dict[str, Any],
        artifacts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Persist expected hashes locally, then copy a bounded manifest onto the live Worker."""
        execution_id = str(execution["execution_id"])
        if not artifacts:
            raise ValueError("Artifact manifest must contain at least one artifact")
        normalized_entries: list[dict[str, Any]] = []
        total_bytes = 0
        seen_names: set[str] = set()
        seen_paths: set[str] = set()
        for artifact in artifacts:
            data = artifact["data"]
            remote_path = _validate_remote_artifact_path(
                artifact["remote_artifact_path"]
            )
            name = artifact.get("artifact_name")
            kind = artifact.get("artifact_type")
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name)
                or not isinstance(kind, str)
                or kind
                not in {
                    "structured_result",
                    "junit_result",
                    "stdout",
                    "stderr",
                }
            ):
                raise ValueError("Artifact manifest entry identity is invalid")
            if name in seen_names or remote_path in seen_paths:
                raise ValueError("Artifact manifest names and paths must be unique")
            if not isinstance(data, bytes):
                raise TypeError("Artifact manifest bytes must be bytes")
            total_bytes += len(data)
            if (
                len(normalized_entries) >= MAX_REMOTE_ARTIFACT_COUNT
                or total_bytes > MAX_REMOTE_ARTIFACT_BYTES
            ):
                raise ValueError("Artifact manifest exceeds local recovery limits")
            seen_names.add(name)
            seen_paths.add(remote_path)
            normalized_entries.append(
                {
                    "entry_id": f"ra_{hashlib.sha256((execution_id + name).encode()).hexdigest()[:24]}",
                    "artifact_name": name,
                    "remote_artifact_path": remote_path,
                    "artifact_size": len(data),
                    "artifact_sha256": hashlib.sha256(data).hexdigest(),
                    "artifact_type": kind,
                    "created_at": _now(),
                    "local_path": str(artifact.get("local_path") or ""),
                }
            )
        manifest_id = f"rm_{hashlib.sha256(execution_id.encode()).hexdigest()[:24]}"
        payload = {
            "schema_version": 1,
            "manifest_id": manifest_id,
            "execution_id": execution_id,
            "job_id": execution["job_id"],
            "worker_id": execution["worker_id"],
            "repository_id": execution["repository_id"],
            "commit_sha": execution["commit_sha"],
            "tool_name": execution["tool_name"],
            "created_at": _now(),
            "artifacts": [
                {
                    key: entry[key]
                    for key in (
                        "artifact_name",
                        "remote_artifact_path",
                        "artifact_size",
                        "artifact_sha256",
                        "artifact_type",
                    )
                }
                for entry in normalized_entries
            ],
        }
        manifest_json = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        manifest_bytes = manifest_json.encode("utf-8")
        if len(manifest_bytes) > MAX_REMOTE_MANIFEST_BYTES:
            raise ValueError("Remote artifact manifest exceeds byte limit")
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_path = remote_manifest_path(execution_id)
        self.store.record_remote_artifact_manifest(
            manifest_id=manifest_id,
            execution_id=execution_id,
            job_id=execution["job_id"],
            worker_id=execution["worker_id"],
            repository_id=execution["repository_id"],
            commit_sha=execution["commit_sha"],
            tool_name=execution["tool_name"],
            remote_manifest_path=manifest_path,
            manifest_sha256=manifest_hash,
            manifest_json=manifest_json,
            created_at=payload["created_at"],
            entries=normalized_entries,
        )
        try:
            await self.client.write_file(
                execution["worker_id"], manifest_path, manifest_bytes
            )
            self.store.update_remote_artifact_state(
                execution_id, remote_status="PRESENT"
            )
        except Exception as exc:  # noqa: BLE001 - persist failed remote manifest publication state
            self.store.update_remote_artifact_state(
                execution_id,
                remote_status="WRITE_FAILED",
                last_error=f"MANIFEST_WRITE_FAILED:{type(exc).__name__}",
            )
        return payload

    def mark_published_and_verified(
        self, execution_id: str, *, no_artifacts_expected: bool = False
    ) -> None:
        manifest = self.store.get_remote_artifact_manifest(execution_id)
        if manifest is not None:
            for entry in manifest["entries"]:
                local_value = str(entry.get("local_path") or "")
                if not local_value:
                    raise ValueError("Artifact entry has no local publication path")
                path = Path(local_value)
                if path.is_symlink() or not path.is_file():
                    raise ValueError("Published artifact path is missing or a symlink")
                data = path.read_bytes()
                if (
                    len(data) != int(entry["artifact_size"])
                    or hashlib.sha256(data).hexdigest() != entry["artifact_sha256"]
                ):
                    raise ValueError("Published artifact failed manifest verification")
            self.store.update_remote_artifact_state(
                execution_id,
                local_publication_status="PUBLISHED",
                verification_status="VERIFIED",
                acknowledged_at=_now(),
            )
        else:
            row_for_metadata = self.store.get_remote_execution(execution_id)
            if row_for_metadata is None:
                return
            expected = row_for_metadata.get("metadata", {}).get(
                "expected_artifacts", []
            )
            if expected and not no_artifacts_expected:
                raise ValueError("Expected remote artifacts have no durable manifest")
        row = self.store.get_remote_execution(execution_id)
        if row is None:
            return
        status = RemoteExecutionStatus(row["status"])
        if status == RemoteExecutionStatus.REMOTE_COMPLETED:
            row = self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.COLLECTING.value,
                occurred_at=_now(),
            )
            status = RemoteExecutionStatus(row["status"])
        if status == RemoteExecutionStatus.COLLECTING:
            row = self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.ARTIFACTS_PUBLISHED.value,
                occurred_at=_now(),
            )
            status = RemoteExecutionStatus(row["status"])
        if status == RemoteExecutionStatus.ARTIFACTS_PUBLISHED:
            self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.VERIFIED.value,
                occurred_at=_now(),
            )


class RemoteExecutionRecoveryManager:
    """Best-effort recovery; never resubmits an ambiguous command or deletes its Worker."""

    def __init__(
        self,
        *,
        client: SpritesClientProtocol,
        store: MemoryStore,
        artifact_root: str | Path,
        max_concurrent: int = 4,
        max_attempts: int = MAX_RECOVERY_ATTEMPTS,
        max_age: timedelta = MAX_RECOVERY_AGE,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        random_value: Callable[[], float] = random.random,
    ) -> None:
        if max_concurrent < 1 or max_attempts < 1:
            raise ValueError("Recovery concurrency and attempt bounds must be positive")
        self.client = client
        self.store = store
        self.artifact_root = Path(artifact_root).resolve()
        self.max_concurrent = max_concurrent
        self.max_attempts = max_attempts
        self.max_age = max_age
        self.sleep = sleep
        self.random_value = random_value
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._owner_id = uuid.uuid4().hex

    async def reconcile_incomplete(
        self, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Reconcile journal rows with the supported Worker listing and filesystem APIs."""
        current_time = now or datetime.now(UTC)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=UTC)
        rows = self.store.list_remote_executions(
            statuses=set(INCOMPLETE_REMOTE_EXECUTION_STATES)
        )
        if not rows:
            return {
                "examined": 0,
                "verified": 0,
                "unknown": 0,
                "expired": 0,
                "errors": [],
            }
        sprites = await self.client.list_sprites(prefix="repomind-worker-")
        present = {
            str(item.get("name"))
            for item in sprites
            if isinstance(item, dict)
            and str(item.get("name", "")).startswith("repomind-worker-")
        }
        results = await asyncio.gather(
            *(self._reconcile_one(row, present, current_time) for row in rows),
            return_exceptions=True,
        )
        summary: dict[str, Any] = {
            "examined": len(rows),
            "verified": 0,
            "unknown": 0,
            "expired": 0,
            "errors": [],
            "executions": [],
            "limitations": [
                "sprites-py 0.7.2 synchronous WebSocket commands expose no durable remote execution ID or query operation."
            ],
        }
        for row, result in zip(rows, results, strict=True):
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                summary["errors"].append(
                    {
                        "execution_id": row["execution_id"],
                        "error_type": type(result).__name__,
                    }
                )
                latest = self.store.get_remote_execution(row["execution_id"]) or row
                manifest = self.store.get_remote_artifact_manifest(row["execution_id"])
                entries = (manifest or {}).get("entries", [])
                summary["executions"].append(
                    {
                        "local_execution_id": row["execution_id"],
                        "remote_execution_id": None,
                        "recovery_attempts": latest["recovery_attempts"],
                        "remote_state": "MANIFEST_PRESENT"
                        if manifest
                        else "NOT_QUERYABLE",
                        "local_state": latest["status"],
                        "recovered_artifacts": [],
                        "missing_artifacts": [
                            entry["artifact_name"] for entry in entries
                        ],
                        "integrity_status": "NOT_VERIFIED",
                        "cleanup_status": "RETAINED",
                        "error_type": type(result).__name__,
                    }
                )
                continue
            latest = self.store.get_remote_execution(row["execution_id"]) or row
            manifest = self.store.get_remote_artifact_manifest(row["execution_id"])
            entries = (manifest or {}).get("entries", [])
            verified = result["status"] == "VERIFIED"
            summary["executions"].append(
                {
                    "local_execution_id": row["execution_id"],
                    "remote_execution_id": None,
                    "recovery_attempts": latest["recovery_attempts"],
                    "remote_state": "MANIFEST_PRESENT"
                    if manifest and verified
                    else "NOT_QUERYABLE",
                    "local_state": latest["status"],
                    "recovered_artifacts": [entry["artifact_name"] for entry in entries]
                    if verified
                    else [],
                    "missing_artifacts": []
                    if verified
                    else [entry["artifact_name"] for entry in entries],
                    "integrity_status": "SHA256_VERIFIED"
                    if verified and manifest
                    else "NOT_VERIFIED",
                    "cleanup_status": "CLEANUP_PENDING" if verified else "RETAINED",
                    "recovery_status": result["status"],
                }
            )
            if result.get("error_type"):
                summary["errors"].append(
                    {
                        "execution_id": row["execution_id"],
                        "error_type": result["error_type"],
                    }
                )
            summary[result["status"].lower()] = (
                summary.get(result["status"].lower(), 0) + 1
            )
        return summary

    async def _reconcile_one(
        self,
        row: dict[str, Any],
        present_workers: set[str],
        now: datetime,
    ) -> dict[str, str]:
        async with self._semaphore:
            acquired = self.store.acquire_remote_recovery_lock(
                row["execution_id"],
                owner_id=self._owner_id,
                now_ts=time.time(),
                ttl_seconds=180.0,
            )
            if not acquired:
                return {"execution_id": row["execution_id"], "status": "UNKNOWN"}
            try:
                return await self._reconcile_locked(row, present_workers, now)
            finally:
                self.store.release_remote_recovery_lock(
                    row["execution_id"], owner_id=self._owner_id
                )

    async def _reconcile_locked(
        self,
        row: dict[str, Any],
        present_workers: set[str],
        now: datetime,
    ) -> dict[str, str]:
        execution_id = row["execution_id"]
        status = RemoteExecutionStatus(row["status"])
        if status == RemoteExecutionStatus.CREATED:
            self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.FAILED.value,
                occurred_at=now.isoformat(),
                last_error="ABANDONED_BEFORE_REMOTE_SUBMISSION",
                reconciled=True,
            )
            return {"execution_id": execution_id, "status": "FAILED"}
        if status == RemoteExecutionStatus.CLEANUP_PENDING:
            return await self._retry_confirmed_cleanup(row, present_workers, now)
        created = datetime.fromisoformat(row["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if (
            row["recovery_attempts"] >= self.max_attempts
            or now - created > self.max_age
        ):
            if (
                status != RemoteExecutionStatus.EXPIRED
                and RemoteExecutionStatus.EXPIRED
                in ALLOWED_REMOTE_EXECUTION_TRANSITIONS[status]
            ):
                self.store.transition_remote_execution(
                    execution_id,
                    RemoteExecutionStatus.EXPIRED.value,
                    occurred_at=now.isoformat(),
                    last_error="RECOVERY_WINDOW_EXPIRED; worker retained if present",
                    reconciled=True,
                )
            return {"execution_id": execution_id, "status": "EXPIRED"}
        if row["worker_id"] not in present_workers:
            if (
                RemoteExecutionStatus.EXPIRED
                in ALLOWED_REMOTE_EXECUTION_TRANSITIONS[status]
            ):
                self.store.transition_remote_execution(
                    execution_id,
                    RemoteExecutionStatus.EXPIRED.value,
                    occurred_at=now.isoformat(),
                    last_error="WORKER_NOT_FOUND; remote artifact recovery unavailable",
                    reconciled=True,
                )
            return {"execution_id": execution_id, "status": "EXPIRED"}

        await self._backoff(row["recovery_attempts"])
        try:
            manifest = await self._load_manifest(row)
        except (OSError, TypeError, ValueError) as exc:
            self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.UNKNOWN.value,
                occurred_at=now.isoformat(),
                last_error=f"MANIFEST_UNAVAILABLE:{type(exc).__name__}",
                reconciled=True,
                details={"worker_retained": True},
            )
            return {"execution_id": execution_id, "status": "UNKNOWN"}
        if manifest is None:
            # A synchronous WebSocket command cannot be queried by ID. Never launch a duplicate.
            self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.UNKNOWN.value,
                occurred_at=now.isoformat(),
                last_error="REMOTE_COMMAND_STATE_UNQUERYABLE; worker retained",
                reconciled=True,
                details={"resubmitted": False, "worker_retained": True},
            )
            return {"execution_id": execution_id, "status": "UNKNOWN"}
        try:
            await self._recover_manifest(row, manifest)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - record bounded recovery error and retain Worker
            latest = self.store.get_remote_execution(execution_id)
            if latest is not None:
                state = RemoteExecutionStatus(latest["status"])
                if (
                    state == RemoteExecutionStatus.UNKNOWN
                    or RemoteExecutionStatus.UNKNOWN
                    in ALLOWED_REMOTE_EXECUTION_TRANSITIONS[state]
                ):
                    self.store.transition_remote_execution(
                        execution_id,
                        RemoteExecutionStatus.UNKNOWN.value,
                        occurred_at=now.isoformat(),
                        last_error=f"RECOVERY_FAILED:{type(exc).__name__}",
                        reconciled=True,
                        details={"worker_retained": True},
                    )
            return {
                "execution_id": execution_id,
                "status": "UNKNOWN",
                "error_type": type(exc).__name__,
            }
        return {"execution_id": execution_id, "status": "VERIFIED"}

    async def _retry_confirmed_cleanup(
        self, row: dict[str, Any], present_workers: set[str], now: datetime
    ) -> dict[str, str]:
        """Retry only cleanup already durably authorized after a safe terminal state."""
        execution_id = row["execution_id"]
        worker_id = row["worker_id"]
        try:
            if worker_id in present_workers:
                await self.client.destroy_sprite(worker_id)
            still_present = await self.client.list_sprites(prefix=worker_id)
            absent = not any(
                isinstance(item, dict) and item.get("name") == worker_id
                for item in still_present
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - cleanup is retried only from durable safe state
            self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.UNKNOWN.value,
                occurred_at=now.isoformat(),
                last_error=f"CLEANUP_RETRY_FAILED:{type(exc).__name__}",
                reconciled=True,
                details={"cleanup_unconfirmed": True},
            )
            return {
                "execution_id": execution_id,
                "status": "UNKNOWN",
                "error_type": type(exc).__name__,
            }
        target = (
            RemoteExecutionStatus.CLEANED.value
            if absent
            else RemoteExecutionStatus.UNKNOWN.value
        )
        self.store.transition_remote_execution(
            execution_id,
            target,
            occurred_at=now.isoformat(),
            last_error=None if absent else "CLEANUP_RETRY_UNCONFIRMED; worker retained",
            reconciled=True,
        )
        return {"execution_id": execution_id, "status": target}

    async def _backoff(self, attempt: int) -> None:
        if attempt <= 0:
            return
        base = min(2.0, 0.1 * (2 ** min(attempt, 4)))
        jitter = 0.75 + 0.5 * self.random_value()
        await self.sleep(base * jitter)

    async def _load_manifest(self, row: dict[str, Any]) -> dict[str, Any] | None:
        manifest_path = remote_manifest_path(row["execution_id"])
        try:
            raw = await self.client.read_file(
                row["worker_id"], manifest_path, MAX_REMOTE_MANIFEST_BYTES
            )
        except Exception as exc:
            if _is_remote_file_missing(exc):
                local = self.store.get_remote_artifact_manifest(row["execution_id"])
                if local is None:
                    return await self._recover_manifest_from_expected_paths(row)
                raw = str(local["manifest_json"]).encode("utf-8")
            else:
                raise
        if len(raw) > MAX_REMOTE_MANIFEST_BYTES:
            raise ValueError("Remote manifest read exceeded byte cap")
        manifest = validate_remote_manifest(raw, execution=row)
        local = self.store.get_remote_artifact_manifest(row["execution_id"])
        if local is not None:
            expected = str(local["manifest_sha256"])
            actual = hashlib.sha256(raw).hexdigest()
            if actual != expected:
                raise ValueError(
                    "Remote manifest hash does not match durable local journal"
                )
        return manifest

    async def _recover_manifest_from_expected_paths(
        self, row: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Rebuild a manifest only after the local journal durably records command completion."""
        if row["status"] not in {
            RemoteExecutionStatus.REMOTE_COMPLETED.value,
            RemoteExecutionStatus.COLLECTING.value,
        }:
            return None
        metadata = row.get("metadata", {})
        expected = (
            metadata.get("expected_artifacts", []) if isinstance(metadata, dict) else []
        )
        if not isinstance(expected, list) or not expected:
            return None
        if len(expected) > MAX_REMOTE_ARTIFACT_COUNT:
            raise ValueError("Journal expected artifact count exceeds recovery bound")
        artifacts: list[dict[str, Any]] = []
        total_bytes = 0
        for item in expected:
            if not isinstance(item, dict):
                raise TypeError("Journal expected artifact entry is malformed")
            remote_path = _validate_remote_artifact_path(
                item.get("remote_artifact_path")
            )
            name = item.get("artifact_name")
            kind = item.get("artifact_type")
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name)
                or kind not in {"structured_result", "junit_result", "stdout", "stderr"}
            ):
                raise ValueError("Journal expected artifact identity is invalid")
            data = await self.client.read_file(
                row["worker_id"], remote_path, MAX_REMOTE_ARTIFACT_BYTES + 1
            )
            total_bytes += len(data)
            if (
                len(data) > MAX_REMOTE_ARTIFACT_BYTES
                or total_bytes > MAX_REMOTE_ARTIFACT_BYTES
            ):
                raise ValueError("Recovered artifacts exceed configured byte bounds")
            artifacts.append(
                {
                    "artifact_name": name,
                    "remote_artifact_path": remote_path,
                    "artifact_type": kind,
                    "data": data,
                }
            )
        payload = await RemoteExecutionJournal(
            self.store, self.client
        ).publish_manifest(
            execution=row,
            artifacts=artifacts,
        )
        return validate_remote_manifest(
            json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8"),
            execution=row,
        )

    async def _recover_manifest(
        self, row: dict[str, Any], manifest: dict[str, Any]
    ) -> None:
        execution_id = row["execution_id"]
        if self.store.get_remote_artifact_manifest(execution_id) is None:
            raise ValueError(
                "Validated remote manifest has no durable local journal record"
            )
        current = self.store.get_remote_execution(execution_id)
        if current is None:
            return
        state = RemoteExecutionStatus(current["status"])
        if state in {
            RemoteExecutionStatus.SUBMITTING,
            RemoteExecutionStatus.SUBMITTED,
            RemoteExecutionStatus.RUNNING,
            RemoteExecutionStatus.UNKNOWN,
        }:
            current = self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.REMOTE_COMPLETED.value,
                occurred_at=_now(),
                reconciled=True,
                details={"completion_evidence": "validated remote artifact manifest"},
            )
            state = RemoteExecutionStatus(current["status"])
        if state == RemoteExecutionStatus.REMOTE_COMPLETED:
            current = self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.COLLECTING.value,
                occurred_at=_now(),
                reconciled=True,
            )
            state = RemoteExecutionStatus(current["status"])
        if state == RemoteExecutionStatus.COLLECTING:
            await self._publish_entries(row, manifest)
            current = self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.ARTIFACTS_PUBLISHED.value,
                occurred_at=_now(),
                reconciled=True,
            )
            state = RemoteExecutionStatus(current["status"])
        elif state == RemoteExecutionStatus.ARTIFACTS_PUBLISHED:
            await self._publish_entries(row, manifest)
        if state == RemoteExecutionStatus.ARTIFACTS_PUBLISHED:
            self.store.update_remote_artifact_state(
                execution_id,
                remote_status="PRESENT",
                local_publication_status="PUBLISHED",
                verification_status="VERIFIED",
                acknowledged_at=_now(),
            )
            self.store.transition_remote_execution(
                execution_id,
                RemoteExecutionStatus.VERIFIED.value,
                occurred_at=_now(),
                reconciled=True,
            )

    async def _publish_entries(
        self, row: dict[str, Any], manifest: dict[str, Any]
    ) -> None:
        local_manifest = self.store.get_remote_artifact_manifest(row["execution_id"])
        local_entries = {
            entry["artifact_name"]: entry
            for entry in (local_manifest or {}).get("entries", [])
        }
        total_bytes = 0
        for entry in manifest["artifacts"]:
            local_entry = local_entries.get(entry["artifact_name"], {})
            local_value = str(local_entry.get("local_path") or "")
            target = _safe_local_artifact_target(
                self.artifact_root,
                local_value,
                row["job_id"],
                row["execution_id"],
                entry["artifact_name"],
            )
            data: bytes | None = None
            if target.is_file():
                existing = target.read_bytes()
                if (
                    len(existing) == entry["artifact_size"]
                    and hashlib.sha256(existing).hexdigest() == entry["artifact_sha256"]
                ):
                    data = existing
            if data is None:
                data = await self.client.read_file(
                    row["worker_id"],
                    entry["remote_artifact_path"],
                    min(MAX_REMOTE_ARTIFACT_BYTES, entry["artifact_size"] + 1),
                )
            total_bytes += len(data)
            if (
                total_bytes > MAX_REMOTE_ARTIFACT_BYTES
                or len(data) != entry["artifact_size"]
                or hashlib.sha256(data).hexdigest() != entry["artifact_sha256"]
            ):
                raise ValueError(
                    "Recovered remote artifact failed size/SHA256 validation"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if target.read_bytes() != data:
                    raise ValueError(
                        "Existing local artifact conflicts with recovered bytes"
                    )
            else:
                from repomind.pipeline.static_executor import _atomic_write_artifact

                _atomic_write_artifact(target, data, [])
        local_manifest = self.store.get_remote_artifact_manifest(row["execution_id"])
        if local_manifest is None:
            raise ValueError(
                "Durable local manifest disappeared during artifact recovery"
            )
