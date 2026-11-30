"""Deterministic canonical SnapshotManifest builder and verifier (D6.1.4 algorithm)."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
from pathlib import PurePosixPath
import re
from typing import Literal

from repomind.sandbox.models import COMMIT_SHA_PATTERN
from repomind.snapshots.models import (
    POSIX_FILE_MODE_EXEC,
    POSIX_FILE_MODE_REGULAR,
    FileCategory,
    SnapshotFileEntry,
    SnapshotManifest,
)

EMPTY_TREE_SHA256 = hashlib.sha256(b"").hexdigest()

_MANIFEST_FILENAMES = frozenset({
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "tsconfig.json",
    "foundry.toml",
    "cargo.toml",
    "cargo.lock",
    "go.mod",
    "go.sum",
    "setup.py",
    "setup.cfg",
})
_SOURCE_EXTS = frozenset({
    ".py",
    ".pyi",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".sol",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".sh",
})
_CONFIG_EXTS = frozenset({".toml", ".yaml", ".yml", ".json", ".ini", ".cfg", ".conf"})
_DOCS_EXTS = frozenset({".md", ".rst", ".txt", ".adoc"})


def classify_snapshot_path(rel_path: str) -> FileCategory:
    """Assign a coarse non-executing category to a normalized repository file path."""
    lower = rel_path.lower()
    posix = PurePosixPath(lower)
    parts = posix.parts
    name = posix.name
    suffix = posix.suffix

    if ".github" in parts or name in {".gitlab-ci.yml", "dockerfile", "docker-compose.yml"}:
        return "ci"
    if name in _MANIFEST_FILENAMES or (name.startswith("requirements") and name.endswith(".txt")):
        return "manifest"
    if (
        "tests" in parts
        or "test" in parts
        or name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.js", ".spec.ts", ".spec.js", ".t.sol"))
    ):
        return "test"
    if suffix in _DOCS_EXTS or name.startswith(("readme", "license", "changelog")):
        return "docs"
    if suffix in _SOURCE_EXTS:
        return "source"
    if suffix in _CONFIG_EXTS:
        return "config"
    return "other"


def _normalize_mode(raw_mode: str | None) -> Literal["100644", "100755"]:
    if raw_mode is None or raw_mode == POSIX_FILE_MODE_REGULAR:
        return "100644"
    if raw_mode == POSIX_FILE_MODE_EXEC:
        return "100755"
    raise ValueError(f"Unsupported normalized mode: {raw_mode!r}")


_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _validate_canonical_rel_posix_path(rel_path: str) -> str:
    """Validate strictly that rel_path is already a canonical relative POSIX file path."""
    if (
        not rel_path
        or "\x00" in rel_path
        or "\\" in rel_path
        or rel_path.startswith("/")
        or rel_path.endswith("/")
        or "//" in rel_path
        or _WINDOWS_DRIVE_RE.match(rel_path)
    ):
        raise ValueError(f"Invalid relative POSIX path: {rel_path!r}")
    parts = rel_path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Non-canonical or traversal POSIX path component in {rel_path!r}")
    if PurePosixPath(rel_path).as_posix() != rel_path:
        raise ValueError(f"Non-canonical POSIX path: {rel_path!r}")
    return rel_path


def _normalize_rel_path(rel_path: str) -> str:
    if (
        not rel_path
        or rel_path.startswith("/")
        or rel_path.endswith("/")
        or "\\" in rel_path
        or "\x00" in rel_path
        or "//" in rel_path
        or _WINDOWS_DRIVE_RE.match(rel_path)
    ):
        raise ValueError(f"Invalid snapshot path: {rel_path!r}")
    if any(part in {"", ".", ".."} for part in rel_path.split("/")):
        raise ValueError(f"Invalid normalized snapshot path: {rel_path!r}")
    norm = PurePosixPath(rel_path).as_posix()
    if norm in {".", ""} or norm.startswith("./") or ".." in PurePosixPath(norm).parts:
        raise ValueError(f"Invalid normalized snapshot path: {rel_path!r}")
    return norm


def compute_canonical_snapshot_hash(
    files: dict[str, bytes],
    file_modes: Mapping[str, str] | None = None,
) -> tuple[str, tuple[SnapshotFileEntry, ...]]:
    """
    Compute D6.1.4 canonical mode-aware snapshot SHA-256 over ascending UTF-8 paths.

    Each entry serializes strictly as: f"{norm_path}\\x00{norm_mode}\\x00{file_sha256}\\n"
    Returns (snapshot_sha256, tuple_of_sorted_entries).
    """
    modes = file_modes or {}
    normalized: dict[str, tuple[bytes, Literal["100644", "100755"]]] = {}
    for raw_path, content in files.items():
        norm_path = _normalize_rel_path(raw_path)
        if norm_path in normalized:
            raise ValueError(f"Duplicate normalized path in manifest: {norm_path!r}")
        mode = _normalize_mode(modes.get(norm_path, modes.get(raw_path)))
        normalized[norm_path] = (content, mode)

    records: list[bytes] = []
    entries: list[SnapshotFileEntry] = []
    for norm_path, (content, mode) in sorted(
        normalized.items(), key=lambda kv: kv[0].encode("utf-8")
    ):
        file_sha256 = hashlib.sha256(content).hexdigest()
        records.append(f"{norm_path}\x00{mode}\x00{file_sha256}\n".encode("utf-8"))
        entries.append(
            SnapshotFileEntry(
                path=norm_path,
                size_bytes=len(content),
                sha256=file_sha256,
                mode=mode,
                category=classify_snapshot_path(norm_path),
            )
        )

    snapshot_sha256 = hashlib.sha256(b"".join(records)).hexdigest()
    return snapshot_sha256, tuple(entries)


def build_snapshot_manifest(
    *,
    repo: str,
    commit_sha: str,
    files: dict[str, bytes],
    file_modes: Mapping[str, str] | None = None,
    stripped_entries: tuple[str, ...] = (),
) -> SnapshotManifest:
    """Build deterministic SnapshotManifest with canonical UTF-8 sorted entries and SHA-256."""
    snapshot_sha256, entries = compute_canonical_snapshot_hash(files, file_modes)
    total_bytes = sum(e.size_bytes for e in entries)
    sorted_stripped = tuple(sorted(stripped_entries, key=lambda s: s.encode("utf-8")))
    return SnapshotManifest(
        repo=repo,
        commit_sha=commit_sha,
        snapshot_sha256=snapshot_sha256,
        file_count=len(entries),
        total_bytes=total_bytes,
        stripped_entries=sorted_stripped,
        entries=entries,
    )


def verify_snapshot_manifest(
    manifest: SnapshotManifest,
    files: dict[str, bytes],
    *,
    expected_repo: str | None = None,
    expected_commit_sha: str | None = None,
    expected_stripped_entries: tuple[str, ...] | list[str] | None = None,
) -> bool:
    """Verify SnapshotManifest identity, normalized uniqueness, totals, stripped list, and SHA-256."""
    if not manifest.repo:
        return False
    if expected_repo is not None and manifest.repo != expected_repo:
        return False
    if not COMMIT_SHA_PATTERN.match(manifest.commit_sha):
        return False
    if expected_commit_sha is not None and manifest.commit_sha != expected_commit_sha:
        return False

    if manifest.file_count <= 0 or len(files) != manifest.file_count or len(files) != len(manifest.entries):
        return False

    entry_paths: list[str] = []
    seen_entry_paths: set[str] = set()
    mode_map: dict[str, str] = {}
    for entry in manifest.entries:
        try:
            norm = _normalize_rel_path(entry.path)
        except ValueError:
            return False
        if norm != entry.path or norm in seen_entry_paths:
            return False
        seen_entry_paths.add(norm)
        entry_paths.append(norm)
        mode_map[norm] = entry.mode

    sorted_expected_paths = sorted(entry_paths, key=lambda p: p.encode("utf-8"))
    if entry_paths != sorted_expected_paths:
        return False

    seen_file_paths: set[str] = set()
    for raw_path in files:
        try:
            norm_file_path = _normalize_rel_path(raw_path)
        except ValueError:
            return False
        if norm_file_path != raw_path or norm_file_path in seen_file_paths:
            return False
        seen_file_paths.add(norm_file_path)

    if seen_file_paths != seen_entry_paths:
        return False

    actual_total_bytes = sum(len(content) for content in files.values())
    if manifest.total_bytes != actual_total_bytes:
        return False
    if sum(entry.size_bytes for entry in manifest.entries) != actual_total_bytes:
        return False

    # Validate stripped_entries canonical POSIX format, traversal/drive rejection, uniqueness, and sort order.
    seen_stripped: set[str] = set()
    for item in manifest.stripped_entries:
        try:
            canonical_item = _validate_canonical_rel_posix_path(item)
        except ValueError:
            return False
        if canonical_item in seen_stripped:
            return False
        seen_stripped.add(canonical_item)
    if list(manifest.stripped_entries) != sorted(manifest.stripped_entries, key=lambda s: s.encode("utf-8")):
        return False
    if expected_stripped_entries is not None:
        for exp_item in expected_stripped_entries:
            try:
                _validate_canonical_rel_posix_path(exp_item)
            except ValueError:
                return False
        expected_sorted = sorted(expected_stripped_entries, key=lambda s: s.encode("utf-8"))
        if list(manifest.stripped_entries) != expected_sorted:
            return False

    try:
        recomputed_hash, recomputed_entries = compute_canonical_snapshot_hash(files, mode_map)
    except ValueError:
        return False
    if recomputed_hash != manifest.snapshot_sha256:
        return False
    for expected, actual in zip(manifest.entries, recomputed_entries, strict=True):
        if (
            expected.path != actual.path
            or expected.size_bytes != actual.size_bytes
            or expected.sha256 != actual.sha256
            or expected.mode != actual.mode
        ):
            return False
    return True
