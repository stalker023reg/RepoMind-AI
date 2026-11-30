"""Typed models, errors, and secret redaction for Stage D6.3 Repository Snapshots."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from repomind.jobs.models import SHA256_HEX_PATTERN, _validate_iso_timestamp
from repomind.sandbox.models import COMMIT_SHA_PATTERN

POSIX_FILE_MODE_REGULAR = "100644"
POSIX_FILE_MODE_EXEC = "100755"
FileCategory = Literal["source", "test", "config", "manifest", "ci", "docs", "other"]

_SECRET_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"gh[pousr]_[A-Za-z0-9_]{12,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{16,}"), "[REDACTED_GITHUB_PAT]"),
    (re.compile(r"AIza[0-9A-Za-z\-_]{20,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(token|api[_-]?key|secret|password)\s*[:=]\s*[^\s,;\"']+"), r"\1=[REDACTED]"),
)


def redact_sensitive_text(text: str) -> str:
    """Mask accidental secret or credential patterns in diagnostic messages."""
    redacted = text
    for pattern, replacement in _SECRET_REDACTION_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


class SnapshotError(RuntimeError):
    """Structured fail-closed snapshot/discovery error with machine-readable error_code."""

    def __init__(self, message: str, *, error_code: str = "SNAPSHOT_ERROR") -> None:
        safe_msg = redact_sensitive_text(message)
        super().__init__(safe_msg)
        self.error_code = error_code


class CommitVerificationError(SnapshotError):
    """Raised when an immutable commit SHA is invalid, unconfirmed, or mismatched."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "COMMIT_SHA_VERIFICATION_FAILED",
    ) -> None:
        super().__init__(message, error_code=error_code)


class SnapshotArchiveError(SnapshotError):
    """Raised when tarball sanitization, limits, or integrity invariants fail."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "ARCHIVE_SANITIZATION_FAILED",
    ) -> None:
        super().__init__(message, error_code=error_code)


class SnapshotPersistenceError(SnapshotError):
    """Raised when SQLite snapshot/discovery persistence fails or detects mismatch."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "SNAPSHOT_PERSISTENCE_ERROR",
    ) -> None:
        super().__init__(message, error_code=error_code)


class DiscoveryExecutionError(SnapshotError):
    """Raised when snapshot-grounded Stage A Discovery fails (without fake results)."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "DISCOVERY_EXECUTION_FAILED",
    ) -> None:
        super().__init__(message, error_code=error_code)


@dataclass(frozen=True)
class ArchiveFetchResult:
    """Raw repository archive payload returned by a SnapshotProviderProtocol."""

    repo: str
    requested_commit_sha: str
    verified_commit_sha: str
    raw_tarball_bytes: bytes
    strip_top_dir: bool = True
    default_branch: str = ""
    description: str = ""
    html_url: str = ""


class SnapshotFileEntry(BaseModel):
    """Deterministic per-file metadata inside SnapshotManifest."""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    size_bytes: int = Field(ge=0)
    sha256: str
    mode: Literal["100644", "100755"]
    category: FileCategory = "other"

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str) -> str:
        if not SHA256_HEX_PATTERN.match(value):
            raise ValueError(f"sha256 must be 64-char lowercase hex, got: {value!r}")
        return value


class SnapshotManifest(BaseModel):
    """Deterministic manifest committed for a sanitized repository snapshot."""

    model_config = ConfigDict(extra="forbid", strict=True)

    repo: str
    commit_sha: str
    snapshot_sha256: str
    file_count: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    stripped_entries: tuple[str, ...] = ()
    entries: tuple[SnapshotFileEntry, ...] = ()

    @field_validator("commit_sha")
    @classmethod
    def _validate_commit_sha(cls, value: str) -> str:
        if not COMMIT_SHA_PATTERN.match(value):
            raise ValueError(f"commit_sha must be 40-char lowercase hex: {value!r}")
        return value

    @field_validator("snapshot_sha256")
    @classmethod
    def _validate_snapshot_sha256(cls, value: str) -> str:
        if not SHA256_HEX_PATTERN.match(value):
            raise ValueError(f"snapshot_sha256 must be 64-char lowercase hex: {value!r}")
        return value

    def to_canonical_json(self) -> str:
        """Serialize manifest deterministically to UTF-8 JSON for SQLite persistence."""
        payload = self.model_dump(mode="json")
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class RepositorySnapshot(BaseModel):
    """Sanitized, immutable, commit-pinned repository snapshot bound to an AnalysisJob."""

    model_config = ConfigDict(extra="forbid", strict=True)

    snapshot_id: str
    job_id: str
    repo: str
    commit_sha: str
    snapshot_sha256: str
    compressed_bytes: int = Field(ge=0)
    extracted_bytes: int = Field(ge=0)
    file_count: int = Field(ge=1)
    stripped_count: int = Field(ge=0)
    stripped_entries: tuple[str, ...] = ()
    file_modes: dict[str, Literal["100644", "100755"]] = Field(default_factory=dict)
    sanitization_passed: bool
    manifest: SnapshotManifest
    created_at: str
    description: str = ""
    html_url: str = ""
    files: dict[str, bytes] = Field(default_factory=dict, repr=False)

    @field_validator("commit_sha")
    @classmethod
    def _validate_commit_sha(cls, value: str) -> str:
        if not COMMIT_SHA_PATTERN.match(value):
            raise ValueError(f"commit_sha must be 40-char lowercase hex: {value!r}")
        return value

    @field_validator("snapshot_sha256")
    @classmethod
    def _validate_snapshot_sha256(cls, value: str) -> str:
        if not SHA256_HEX_PATTERN.match(value):
            raise ValueError(f"snapshot_sha256 must be 64-char lowercase hex: {value!r}")
        return value

    @field_validator("created_at")
    @classmethod
    def _validate_created_at(cls, value: str) -> str:
        return _validate_iso_timestamp(value, "created_at")


class D63StageResult(BaseModel):
    """Structured result for Stage D6.3 (Job -> Sanitized Snapshot -> Stage A Discovery)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: str
    repo: str
    resolved_commit_sha: str
    snapshot_id: str
    snapshot_sha256: str
    file_count: int = Field(ge=1)
    compressed_bytes: int = Field(ge=0)
    extracted_bytes: int = Field(ge=0)
    stripped_count: int = Field(ge=0)
    sanitization_passed: bool
    discovery_snapshot_id: int = Field(ge=1)
    discovery_profile: str
    discovery_languages_count: int = Field(ge=0)
    discovery_frameworks_count: int = Field(ge=0)
    discovery_dependencies_count: int = Field(ge=0)
    job_status: str
    completed_at: str

    @field_validator("completed_at")
    @classmethod
    def _validate_completed_at(cls, value: str) -> str:
        return _validate_iso_timestamp(value, "completed_at")
