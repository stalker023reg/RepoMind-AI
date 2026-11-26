"""Unit tests for Stage D Phase D2 (ArchiveSanitizer & SpriteTransferManager)."""

from __future__ import annotations

import io
import tarfile

import pytest

from repomind.sandbox.client import MockSpritesClient
from repomind.sandbox.models import SandboxLimits
from repomind.sandbox.transfer import (
    ArchiveSanitizationError,
    ArchiveSanitizer,
    SpriteTransferManager,
    TransferSecurityError,
)


def _build_tarball(entries: list[tuple[str, bytes | None, int]]) -> bytes:
    """Build an in-memory tar.gz from (name, content_bytes, tar_type_or_0)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == tarfile.SYMTYPE:
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            elif kind == tarfile.LNKTYPE:
                info.type = tarfile.LNKTYPE
                info.linkname = "repo/app.py"
                tf.addfile(info)
            elif kind == tarfile.CHRTYPE:
                info.type = tarfile.CHRTYPE
                tf.addfile(info)
            else:
                assert data is not None
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_sanitizer_accepts_clean_repo_and_strips_secrets() -> None:
    tb = _build_tarball([
        ("owner-repo-sha/src/main.py", b"print('ok')\n", 0),
        ("owner-repo-sha/.env", b"SECRET=123\n", 0),
        ("owner-repo-sha/.env.production", b"PROD_KEY=abc\n", 0),
        ("owner-repo-sha/.git/config", b"[remote \"origin\"]\n", 0),
        ("owner-repo-sha/.git/hooks/post-checkout", b"#!/bin/sh\necho pwn\n", 0),
        ("owner-repo-sha/certs/private.key", b"PRIVATE KEY", 0),
    ])
    sanitizer = ArchiveSanitizer()
    clean = sanitizer.sanitize_tarball(
        repo="owner/repo",
        commit_sha="a" * 40,
        raw_tarball_bytes=tb,
    )
    assert list(clean.files.keys()) == ["src/main.py"]
    assert ".env" in clean.stripped_entries
    assert ".env.production" in clean.stripped_entries
    assert ".git/config" in clean.stripped_entries
    assert ".git/hooks/post-checkout" in clean.stripped_entries
    assert "certs/private.key" in clean.stripped_entries


@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside.txt",
        "owner-repo/../../etc/passwd",
        "/etc/shadow",
        "C:\\Windows\\System32\\cmd.exe",
        "dir\\sub\\file.py",
    ],
)
def test_sanitizer_rejects_traversal_and_absolute_paths(bad_path: str) -> None:
    tb = _build_tarball([(bad_path, b"evil", 0)])
    sanitizer = ArchiveSanitizer()
    with pytest.raises(ArchiveSanitizationError):
        sanitizer.sanitize_tarball(repo="owner/repo", commit_sha="a" * 40, raw_tarball_bytes=tb)


@pytest.mark.parametrize("bad_type", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE])
def test_sanitizer_rejects_symlinks_hardlinks_and_devices(bad_type: int) -> None:
    tb = _build_tarball([("owner-repo/bad_entry", None, bad_type)])
    sanitizer = ArchiveSanitizer()
    with pytest.raises(ArchiveSanitizationError):
        sanitizer.sanitize_tarball(repo="owner/repo", commit_sha="a" * 40, raw_tarball_bytes=tb)


def test_sanitizer_rejects_tarbomb_and_file_count_limits() -> None:
    # 1) File count limit
    many = [(f"owner-repo/f{i}.txt", b"x", 0) for i in range(6)]
    tb_many = _build_tarball(many)
    with pytest.raises(ArchiveSanitizationError, match="file count"):
        ArchiveSanitizer(SandboxLimits(max_files=5)).sanitize_tarball(
            repo="owner/repo", commit_sha="a" * 40, raw_tarball_bytes=tb_many
        )

    # 2) Tarbomb compression ratio (> 20x over 1 MB)
    tb_bomb = _build_tarball([("owner-repo/zeros.bin", b"\x00" * (2 * 1024 * 1024), 0)])
    with pytest.raises(ArchiveSanitizationError, match="compression ratio|Extracted size"):
        ArchiveSanitizer(SandboxLimits(max_compression_ratio=20.0)).sanitize_tarball(
            repo="owner/repo", commit_sha="a" * 40, raw_tarball_bytes=tb_bomb
        )


@pytest.mark.asyncio
async def test_transfer_manager_blocks_upload_if_policy_unverified_and_caps_reads() -> None:
    client = MockSpritesClient()
    await client.create_sprite("repomind-worker-job12345")
    transfer = SpriteTransferManager(client, SandboxLimits(max_result_json_bytes=10))

    tb = _build_tarball([("owner-repo/app.py", b"x = 1\n", 0)])
    clean = ArchiveSanitizer().sanitize_tarball(
        repo="owner/repo", commit_sha="a" * 40, raw_tarball_bytes=tb
    )

    with pytest.raises(TransferSecurityError, match="deny-all"):
        await transfer.upload_archive(
            sprite_name="repomind-worker-job12345",
            archive=clean,
            policy_verified=False,
        )
    assert client.sprites["repomind-worker-job12345"].files == {}

    count = await transfer.upload_archive(
        sprite_name="repomind-worker-job12345",
        archive=clean,
        policy_verified=True,
    )
    assert count == 1
    assert "/workspace/app.py" in client.sprites["repomind-worker-job12345"].files

    await client.write_file("repomind-worker-job12345", "/workspace/out.json", b"0123456789ABCDEF")
    data, truncated = await transfer.collect_bounded_file(
        sprite_name="repomind-worker-job12345", remote_path="/workspace/out.json"
    )
    assert data == b"0123456789"
    assert truncated is True
