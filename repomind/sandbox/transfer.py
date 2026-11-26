"""Archive sanitization and credential-free Sprite file transfer (Stage D)."""

from __future__ import annotations

import io
import re
import tarfile
from pathlib import PurePosixPath

from repomind.sandbox.client import SpritesClientProtocol
from repomind.sandbox.models import COMMIT_SHA_PATTERN, SandboxLimits, SanitizedArchive

SECRET_EXACT_BASENAMES = frozenset({
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials",
})
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class ArchiveSanitizationError(ValueError):
    """Raised when an untrusted repository archive violates security invariants."""


class TransferSecurityError(RuntimeError):
    """Raised when transfer is attempted without verified deny-all network policy."""


def _is_secret_or_dangerous_path(rel_path: PurePosixPath) -> bool:
    """Return True if path contains secrets, .git internals, or credential files."""
    parts = rel_path.parts
    if not parts:
        return True
    if ".git" in parts:
        return True
    if ".aws" in parts and "credentials" in parts:
        return True
    basename = rel_path.name.lower()
    if basename == ".env" or basename.startswith(".env."):
        return True
    if basename in SECRET_EXACT_BASENAMES:
        return True
    if basename.startswith("id_rsa") or basename.startswith("id_ed25519"):
        return True
    if basename.endswith(SECRET_SUFFIXES):
        return True
    return False


def _validate_member_path(raw_name: str) -> PurePosixPath:
    """Validate and normalize a tar member path against traversal and OS tricks."""
    if not raw_name or "\x00" in raw_name:
        raise ArchiveSanitizationError(f"Invalid archive member name: {raw_name!r}")
    if "\\" in raw_name or WINDOWS_DRIVE_RE.match(raw_name):
        raise ArchiveSanitizationError(f"Windows path or backslash forbidden in archive: {raw_name!r}")
    if raw_name.startswith("/"):
        raise ArchiveSanitizationError(f"Absolute path forbidden in archive: {raw_name!r}")
    if ".." in PurePosixPath(raw_name).parts:
        raise ArchiveSanitizationError(f"Path traversal ('..') forbidden in archive: {raw_name!r}")
    cleaned = raw_name[2:] if raw_name.startswith("./") else raw_name
    if not cleaned:
        return PurePosixPath(".")
    path = PurePosixPath(cleaned)
    if ".." in path.parts:
        raise ArchiveSanitizationError(f"Path traversal ('..') forbidden in archive: {raw_name!r}")
    return path


class ArchiveSanitizer:
    """Streaming in-memory validator and sanitizer for untrusted repository tarballs."""

    def __init__(self, limits: SandboxLimits | None = None) -> None:
        self.limits = limits or SandboxLimits()

    def sanitize_tarball(
        self,
        *,
        repo: str,
        commit_sha: str,
        raw_tarball_bytes: bytes,
        strip_top_dir: bool = True,
    ) -> SanitizedArchive:
        """Stream-validate, filter, and unpack a tarball strictly in memory."""
        if not COMMIT_SHA_PATTERN.match(commit_sha):
            raise ArchiveSanitizationError(f"commit_sha must be 40-hex SHA, got: {commit_sha!r}")

        compressed_size = len(raw_tarball_bytes)
        if compressed_size > self.limits.max_compressed_bytes:
            raise ArchiveSanitizationError(
                f"Archive compressed size {compressed_size} exceeds limit {self.limits.max_compressed_bytes}"
            )

        raw_entries: list[tuple[PurePosixPath, bytes]] = []
        total_extracted = 0
        header_count = 0
        max_headers = self.limits.max_files * 2 + 64

        try:
            with tarfile.open(fileobj=io.BytesIO(raw_tarball_bytes), mode="r:*") as tf:
                for member in tf:
                    header_count += 1
                    if header_count > max_headers:
                        raise ArchiveSanitizationError(
                            f"Archive tar header count exceeds limit {max_headers}"
                        )

                    if member.issym() or member.islnk():
                        raise ArchiveSanitizationError(
                            f"Symbolic/hard links forbidden in sandbox archive: {member.name!r}"
                        )
                    if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                        raise ArchiveSanitizationError(
                            f"Special/device files forbidden in sandbox archive: {member.name!r}"
                        )

                    norm_path = _validate_member_path(member.name)
                    if member.isdir() or norm_path == PurePosixPath("."):
                        continue
                    if not member.isreg():
                        raise ArchiveSanitizationError(
                            f"Unsupported non-regular tar entry: {member.name!r}"
                        )
                    if member.size < 0:
                        raise ArchiveSanitizationError(f"Invalid negative member size: {member.name!r}")

                    total_extracted += member.size
                    if total_extracted > self.limits.max_extracted_bytes:
                        raise ArchiveSanitizationError(
                            f"Extracted size {total_extracted} exceeds limit {self.limits.max_extracted_bytes}"
                        )

                    if compressed_size > 0 and total_extracted > 1024 * 1024:
                        ratio = total_extracted / compressed_size
                        if ratio > self.limits.max_compression_ratio:
                            raise ArchiveSanitizationError(
                                f"Tarbomb compression ratio {ratio:.1f}x exceeds {self.limits.max_compression_ratio}x"
                            )

                    file_obj = tf.extractfile(member)
                    if file_obj is None:
                        continue
                    data = file_obj.read(self.limits.max_extracted_bytes + 1)
                    if len(data) != member.size:
                        raise ArchiveSanitizationError(f"Size mismatch reading tar member: {member.name!r}")
                    raw_entries.append((norm_path, data))
        except ArchiveSanitizationError:
            raise
        except Exception as exc:
            raise ArchiveSanitizationError(f"Malformed or unreadable archive: {exc}") from exc

        # Detect single top-level GitHub wrapper directory, NEVER stripping '.git'
        common_root: str | None = None
        if strip_top_dir and raw_entries:
            first_parts = {p.parts[0] for p, _ in raw_entries if len(p.parts) > 1}
            has_root_file = any(len(p.parts) == 1 for p, _ in raw_entries)
            if len(first_parts) == 1 and not has_root_file:
                candidate = next(iter(first_parts))
                if candidate != ".git":
                    common_root = candidate

        extracted_files: dict[str, bytes] = {}
        stripped: list[str] = []

        for norm_path, data in raw_entries:
            rel_path = (
                PurePosixPath(*norm_path.parts[1:])
                if common_root and norm_path.parts[0] == common_root
                else norm_path
            )
            rel_str = rel_path.as_posix()

            if _is_secret_or_dangerous_path(rel_path):
                stripped.append(rel_str)
                continue

            if len(extracted_files) >= self.limits.max_files:
                raise ArchiveSanitizationError(
                    f"Archive file count exceeds limit {self.limits.max_files}"
                )

            extracted_files[rel_str] = data

        return SanitizedArchive(
            repo=repo,
            commit_sha=commit_sha,
            files=extracted_files,
            compressed_bytes=compressed_size,
            extracted_bytes=total_extracted,
            stripped_entries=tuple(stripped),
        )


class SpriteTransferManager:
    """Uploads sanitized workspace files and reads bounded outputs via Control-Plane API."""

    def __init__(self, client: SpritesClientProtocol, limits: SandboxLimits | None = None) -> None:
        self.client = client
        self.limits = limits or SandboxLimits()

    async def upload_archive(
        self,
        *,
        sprite_name: str,
        archive: SanitizedArchive,
        policy_verified: bool,
    ) -> int:
        """Upload sanitized files to /workspace ONLY after deny-all policy is verified."""
        if not policy_verified:
            raise TransferSecurityError(
                "Fail-closed: refusing to upload repository archive before deny-all policy verification"
            )
        uploaded = 0
        for rel_path, content in archive.files.items():
            remote_path = f"/workspace/{rel_path}"
            await self.client.write_file(sprite_name, remote_path, content)
            uploaded += 1
        return uploaded

    async def collect_bounded_file(
        self,
        *,
        sprite_name: str,
        remote_path: str,
        max_bytes: int | None = None,
    ) -> tuple[bytes, bool]:
        """Read an output artifact from the Worker Sprite capped at max_bytes."""
        cap = max_bytes if max_bytes is not None else self.limits.max_result_json_bytes
        raw = await self.client.read_file(sprite_name, remote_path, cap + 1)
        if len(raw) > cap:
            return raw[:cap], True
        return raw, False
