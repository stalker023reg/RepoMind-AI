"""Stage D6.3 Repository Snapshot & Stage A Discovery Integration package."""

from repomind.snapshots.discovery_adapter import SnapshotDiscoveryProvider
from repomind.snapshots.github_provider import GitHubSnapshotProvider
from repomind.snapshots.manifest import (
    EMPTY_TREE_SHA256,
    build_snapshot_manifest,
    classify_snapshot_path,
    compute_canonical_snapshot_hash,
    verify_snapshot_manifest,
)
from repomind.snapshots.models import (
    ArchiveFetchResult,
    CommitVerificationError,
    D63StageResult,
    DiscoveryExecutionError,
    RepositorySnapshot,
    SnapshotArchiveError,
    SnapshotError,
    SnapshotFileEntry,
    SnapshotManifest,
    SnapshotPersistenceError,
)
from repomind.snapshots.provider import SnapshotProviderProtocol
from repomind.snapshots.sanitizer import SanitizedSnapshotBundle, SnapshotSanitizer
from repomind.snapshots.service import RepositorySnapshotService, run_snapshot_and_discovery

__all__ = [
    "ArchiveFetchResult",
    "CommitVerificationError",
    "D63StageResult",
    "DiscoveryExecutionError",
    "EMPTY_TREE_SHA256",
    "GitHubSnapshotProvider",
    "RepositorySnapshot",
    "RepositorySnapshotService",
    "SanitizedSnapshotBundle",
    "SnapshotArchiveError",
    "SnapshotDiscoveryProvider",
    "SnapshotError",
    "SnapshotFileEntry",
    "SnapshotManifest",
    "SnapshotPersistenceError",
    "SnapshotProviderProtocol",
    "SnapshotSanitizer",
    "build_snapshot_manifest",
    "classify_snapshot_path",
    "compute_canonical_snapshot_hash",
    "run_snapshot_and_discovery",
    "verify_snapshot_manifest",
]
