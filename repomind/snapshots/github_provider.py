"""GitHub SnapshotProviderProtocol implementation via read-only Sprites Gateway."""

from __future__ import annotations

from repomind.connectors.gateway import SpritesGatewayError
from repomind.connectors.github import GitHubConnectorClient
from repomind.core.logging import get_logger
from repomind.sandbox.models import COMMIT_SHA_PATTERN, SandboxLimits
from repomind.snapshots.models import (
    ArchiveFetchResult,
    CommitVerificationError,
    SnapshotArchiveError,
    redact_sensitive_text,
)

logger = get_logger("github_snapshot_provider")


class GitHubSnapshotProvider:
    """Downloads commit-verified tarballs strictly pinned to AnalysisJob.resolved_commit_sha."""

    def __init__(
        self,
        *,
        github: GitHubConnectorClient | None = None,
        limits: SandboxLimits | None = None,
    ) -> None:
        self.github = github or GitHubConnectorClient()
        self.limits = limits or SandboxLimits()

    async def fetch_archive(self, repo: str, commit_sha: str) -> ArchiveFetchResult:
        """
        Verify immutable commit_sha and fetch the compressed tarball within limits.

        Never substitutes HEAD or a mutable branch name.
        """
        if not COMMIT_SHA_PATTERN.match(commit_sha):
            raise CommitVerificationError(
                f"Snapshot requires immutable 40-hex commit_sha, got: {commit_sha!r}",
                error_code="INVALID_COMMIT_SHA",
            )

        try:
            tarball = await self.github.download_tarball(
                repo=repo,
                commit_sha=commit_sha,
                max_bytes=self.limits.max_compressed_bytes,
                verify_commit=True,
            )
        except ValueError as exc:
            raise CommitVerificationError(
                str(exc),
                error_code="COMMIT_SHA_MISMATCH" if "mismatch" in str(exc).lower() else "COMMIT_SHA_VERIFICATION_FAILED",
            ) from exc
        except SpritesGatewayError as exc:
            if exc.status_code == 409:
                raise SnapshotArchiveError(
                    f"Repository {repo} is empty (HTTP 409)",
                    error_code="EMPTY_REPOSITORY",
                ) from exc
            if exc.status_code == 413:
                raise SnapshotArchiveError(
                    str(exc),
                    error_code="REPO_EXCEEDS_ARCHIVE_LIMIT",
                ) from exc
            if exc.status_code in (404, 422):
                raise CommitVerificationError(
                    f"Commit {commit_sha} could not be confirmed for {repo}: HTTP {exc.status_code}",
                    error_code="COMMIT_SHA_VERIFICATION_FAILED",
                ) from exc
            raise CommitVerificationError(
                f"GitHub gateway error confirming/fetching {repo}@{commit_sha}: {exc}",
                error_code="GITHUB_GATEWAY_ERROR",
            ) from exc

        if tarball.verified_commit_sha != commit_sha or tarball.commit_sha != commit_sha:
            raise CommitVerificationError(
                f"Archive commit SHA mismatch: expected {commit_sha!r}, got {tarball.verified_commit_sha!r}",
                error_code="COMMIT_SHA_MISMATCH",
            )

        description = ""
        html_url = f"https://github.com/{repo}"
        default_branch = ""
        try:
            meta = await self.github.get_repo_metadata(repo)
            description = meta.description
            html_url = meta.html_url or html_url
            default_branch = meta.default_branch
        except Exception as metadata_error:
            # Metadata enrichment is non-authoritative; commit SHA pinning was already verified.
            logger.warning(
                "github_snapshot_metadata_unavailable",
                repo=repo,
                error=redact_sensitive_text(str(metadata_error))[:200],
            )

        return ArchiveFetchResult(
            repo=repo,
            requested_commit_sha=commit_sha,
            verified_commit_sha=tarball.verified_commit_sha,
            raw_tarball_bytes=tarball.raw_bytes,
            strip_top_dir=True,
            default_branch=default_branch,
            description=description,
            html_url=html_url,
        )
