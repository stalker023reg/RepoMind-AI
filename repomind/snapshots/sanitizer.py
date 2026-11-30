"""Snapshot archive sanitization layer reusing Stage D ArchiveSanitizer without modifying Stage D."""

from __future__ import annotations

from dataclasses import dataclass
import io
from pathlib import PurePosixPath
import re
import tarfile
from typing import Literal

from repomind.sandbox.models import COMMIT_SHA_PATTERN, SandboxLimits, SanitizedArchive
from repomind.sandbox.transfer import ArchiveSanitizationError, ArchiveSanitizer
from repomind.snapshots.manifest import build_snapshot_manifest
from repomind.snapshots.models import (
    CommitVerificationError,
    SnapshotArchiveError,
    SnapshotManifest,
)

_DIR_SHA_SUFFIX_RE = re.compile(r"^[A-Za-z0-9_.-]+-([0-9a-f]{7,40})$")


@dataclass(frozen=True)
class SanitizedSnapshotBundle:
    """Output of SnapshotSanitizer combining Stage D archive, POSIX modes, and manifest."""

    archive: SanitizedArchive
    file_modes: dict[str, Literal["100644", "100755"]]
    manifest: SnapshotManifest


def _classify_sanitizer_error(exc: ArchiveSanitizationError) -> SnapshotArchiveError:
    msg = str(exc)
    lower = msg.lower()
    if "exceeds limit" in lower and "compressed size" in lower:
        code = "REPO_EXCEEDS_ARCHIVE_LIMIT"
    elif "extracted size" in lower:
        code = "REPO_EXCEEDS_ARCHIVE_LIMIT"
    elif "compression ratio" in lower:
        code = "ARCHIVE_COMPRESSION_RATIO_EXCEEDED"
    elif "file count" in lower or "header count" in lower:
        code = "ARCHIVE_TOO_MANY_FILES"
    elif "traversal" in lower or "absolute path" in lower or "windows path" in lower:
        code = "ARCHIVE_PATH_TRAVERSAL"
    elif "symbolic/hard" in lower:
        code = "ARCHIVE_LINK_FORBIDDEN"
    elif "special/device" in lower:
        code = "ARCHIVE_DEVICE_FORBIDDEN"
    else:
        code = "ARCHIVE_SANITIZATION_FAILED"
    return SnapshotArchiveError(msg, error_code=code)


def _normalize_header_path(raw_name: str) -> PurePosixPath | None:
    cleaned = raw_name[2:] if raw_name.startswith("./") else raw_name
    if not cleaned:
        return None
    path = PurePosixPath(cleaned)
    if path == PurePosixPath("."):
        return None
    return path


class SnapshotSanitizer:
    """
    Applies D6.3 pre-checks (empty, duplicate paths, archive SHA header consistency,
    POSIX mode extraction) and delegates core sanitization strictly to Stage D ArchiveSanitizer.
    """

    def __init__(self, limits: SandboxLimits | None = None) -> None:
        self.limits = limits or SandboxLimits()
        self._stage_d_sanitizer = ArchiveSanitizer(limits=self.limits)

    def sanitize_tarball(
        self,
        *,
        repo: str,
        commit_sha: str,
        raw_tarball_bytes: bytes,
        strip_top_dir: bool = True,
    ) -> SanitizedSnapshotBundle:
        """Validate, sanitize, extract file modes, and build canonical manifest in memory."""
        if not COMMIT_SHA_PATTERN.match(commit_sha):
            raise CommitVerificationError(
                f"commit_sha must be 40-hex SHA, got: {commit_sha!r}",
                error_code="INVALID_COMMIT_SHA",
            )
        if not raw_tarball_bytes:
            raise SnapshotArchiveError(
                "Repository tarball payload is empty",
                error_code="EMPTY_SANITIZED_ARCHIVE",
            )
        if len(raw_tarball_bytes) > self.limits.max_compressed_bytes:
            raise SnapshotArchiveError(
                f"Archive compressed size {len(raw_tarball_bytes)} exceeds limit {self.limits.max_compressed_bytes}",
                error_code="REPO_EXCEEDS_ARCHIVE_LIMIT",
            )

        # Stage 1 pre-scan: check archive commit headers, duplicate paths, and extract modes.
        raw_regular_modes: dict[PurePosixPath, Literal["100644", "100755"]] = {}
        try:
            with tarfile.open(fileobj=io.BytesIO(raw_tarball_bytes), mode="r:*") as tf:
                pax_headers = getattr(tf, "pax_headers", None) or {}
                pax_comment = str(pax_headers.get("comment") or "").strip().lower()
                if COMMIT_SHA_PATTERN.match(pax_comment) and pax_comment != commit_sha:
                    raise CommitVerificationError(
                        f"Tarball PAX header commit {pax_comment!r} != expected {commit_sha!r}",
                        error_code="COMMIT_SHA_MISMATCH",
                    )

                max_headers = self.limits.max_files * 2 + 64
                seen_headers = 0
                for member in tf:
                    seen_headers += 1
                    if seen_headers > max_headers:
                        raise SnapshotArchiveError(
                            f"Archive tar header count exceeds limit {max_headers}",
                            error_code="ARCHIVE_TOO_MANY_FILES",
                        )
                    member_pax = getattr(member, "pax_headers", None) or {}
                    member_comment = str(member_pax.get("comment") or "").strip().lower()
                    if COMMIT_SHA_PATTERN.match(member_comment) and member_comment != commit_sha:
                        raise CommitVerificationError(
                            f"Tar member PAX commit {member_comment!r} != expected {commit_sha!r}",
                            error_code="COMMIT_SHA_MISMATCH",
                        )

                    if (
                        member.isdir()
                        or member.issym()
                        or member.islnk()
                        or member.isdev()
                        or member.ischr()
                        or member.isblk()
                        or member.isfifo()
                        or not member.isreg()
                    ):
                        continue

                    if "\\" in member.name or member.name.startswith("/") or "\x00" in member.name:
                        # Let Stage D ArchiveSanitizer produce its canonical error cleanly.
                        continue

                    norm_path = _normalize_header_path(member.name)
                    if norm_path is None:
                        continue
                    if norm_path in raw_regular_modes:
                        raise SnapshotArchiveError(
                            f"Duplicate member path forbidden in archive: {norm_path.as_posix()!r}",
                            error_code="DUPLICATE_ARCHIVE_PATH",
                        )
                    mode_str: Literal["100644", "100755"] = (
                        "100755" if (member.mode & 0o111) != 0 else "100644"
                    )
                    raw_regular_modes[norm_path] = mode_str
        except (CommitVerificationError, SnapshotArchiveError):
            raise
        except Exception as exc:
            raise SnapshotArchiveError(
                f"Malformed or unreadable archive: {exc}",
                error_code="INVALID_TAR_ARCHIVE",
            ) from exc

        common_root: str | None = None
        if strip_top_dir and raw_regular_modes:
            first_parts = {p.parts[0] for p in raw_regular_modes if len(p.parts) > 1}
            has_root_file = any(len(p.parts) == 1 for p in raw_regular_modes)
            if len(first_parts) == 1 and not has_root_file:
                candidate = next(iter(first_parts))
                if candidate != ".git":
                    common_root = candidate
                    match = _DIR_SHA_SUFFIX_RE.match(candidate)
                    if match:
                        embedded_sha = match.group(1)
                        if not commit_sha.startswith(embedded_sha):
                            raise CommitVerificationError(
                                f"Archive root directory SHA {embedded_sha!r} != commit {commit_sha!r}",
                                error_code="COMMIT_SHA_MISMATCH",
                            )

        try:
            clean_archive = self._stage_d_sanitizer.sanitize_tarball(
                repo=repo,
                commit_sha=commit_sha,
                raw_tarball_bytes=raw_tarball_bytes,
                strip_top_dir=strip_top_dir,
            )
        except ArchiveSanitizationError as exc:
            raise _classify_sanitizer_error(exc) from exc

        if clean_archive.file_count == 0:
            raise SnapshotArchiveError(
                "Sanitized repository archive contains zero retained files",
                error_code="EMPTY_SANITIZED_ARCHIVE",
            )

        retained_modes: dict[str, Literal["100644", "100755"]] = {}
        for raw_path, mode_str in raw_regular_modes.items():
            rel = (
                PurePosixPath(*raw_path.parts[1:])
                if common_root and raw_path.parts[0] == common_root
                else raw_path
            )
            rel_str = rel.as_posix()
            if rel_str in retained_modes:
                raise SnapshotArchiveError(
                    f"Duplicate normalized relative path forbidden in archive: {rel_str!r}",
                    error_code="DUPLICATE_ARCHIVE_PATH",
                )
            if rel_str in clean_archive.files:
                retained_modes[rel_str] = mode_str

        # Fill default 100644 defensively if any retained file lacked header entry (cannot happen normally).
        for rel_str in clean_archive.files:
            retained_modes.setdefault(rel_str, "100644")

        manifest = build_snapshot_manifest(
            repo=repo,
            commit_sha=commit_sha,
            files=clean_archive.files,
            file_modes=retained_modes,
            stripped_entries=clean_archive.stripped_entries,
        )
        return SanitizedSnapshotBundle(
            archive=clean_archive,
            file_modes=retained_modes,
            manifest=manifest,
        )
