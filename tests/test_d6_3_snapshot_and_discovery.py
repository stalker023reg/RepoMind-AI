"""Comprehensive Stage D6.3 offline tests: Snapshot, Sanitization, Persistence, Discovery, Pipeline & CLI."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from repomind.cli import main as cli_main
from repomind.connectors.gateway import (
    SpritesGatewayClient,
    SpritesGatewayError,
    validate_redirect_target_url,
)
from repomind.connectors.gemini import GeminiConnectorClient
from repomind.connectors.github import GitHubConnectorClient
from repomind.core.config import settings
from repomind.discovery.models import ProjectDiscoveryResult
from repomind.jobs import JobIntakeService, JobStatus
from repomind.memory.store import AnalysisJobNotFoundError, MemoryStore
from repomind.pipeline import (
    AnalysisPipelineOrchestrator,
    AnalysisPlan,
    AnalysisReport,
    CancellationToken,
    EvidenceCollectionOutput,
    PlannedToolStep,
    PreExecutionSafetyGate,
    SkippedToolEntry,
    SnapshotOutput,
    StaticFreezeResult,
    StaticPhaseOutput,
    TestPhaseOutput,
    WorkerProvisionOutput,
)
from repomind.sandbox.models import SandboxLimits
from repomind.snapshots import (
    ArchiveFetchResult,
    CommitVerificationError,
    D63StageResult,
    DiscoveryExecutionError,
    GitHubSnapshotProvider,
    RepositorySnapshotService,
    SnapshotArchiveError,
    SnapshotDiscoveryProvider,
    SnapshotPersistenceError,
    SnapshotSanitizer,
    build_snapshot_manifest,
    run_snapshot_and_discovery,
    verify_snapshot_manifest,
)

SHA_A = "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a"
SHA_B = "1111111111111111111111111111111111111111"
D614_REFERENCE_HASH = "9e25fa85ac578dcb3531f65a065702c2555301c25fcb2e42f055938d9bba35e6"
TS = "2026-11-27T21:45:00+00:00"


def _make_tarball(
    entries: list[tuple[str, bytes | None, int, int]],
    *,
    pax_comment: str | None = None,
) -> bytes:
    """Build deterministic in-memory tar.gz from (name, data, tar_type_or_0, mode)."""
    buf = io.BytesIO()
    pax_headers = {"comment": pax_comment} if pax_comment is not None else None
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers=pax_headers) as tf:
        for name, data, kind, mode in entries:
            info = tarfile.TarInfo(name=name)
            info.mode = mode
            if kind == tarfile.SYMTYPE:
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            elif kind == tarfile.LNKTYPE:
                info.type = tarfile.LNKTYPE
                info.linkname = "repo/src/app.py"
                tf.addfile(info)
            elif kind == tarfile.CHRTYPE:
                info.type = tarfile.CHRTYPE
                tf.addfile(info)
            else:
                assert data is not None
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _make_reference_tarball(
    *,
    top_dir: str = "example-org-sample-python-cli-8d4c7f3",
    include_secrets: bool = True,
) -> bytes:
    entries: list[tuple[str, bytes | None, int, int]] = [
        (f"{top_dir}/README.md", b"# Example Repo\n", 0, 0o644),
        (f"{top_dir}/bin/run.sh", b"#!/bin/sh\necho ok\n", 0, 0o755),
        (f"{top_dir}/src/app.py", b"def main() -> int:\n    return 0\n", 0, 0o644),
    ]
    if include_secrets:
        entries.extend([
            (f"{top_dir}/.env", b"API_KEY=ghp_1234567890abcdef\n", 0, 0o644),
            (f"{top_dir}/.env.production", b"SECRET=prod\n", 0, 0o644),
            (f"{top_dir}/.git/HEAD", b"ref: refs/heads/main\n", 0, 0o644),
            (f"{top_dir}/.git/config", b"[core]\nrepositoryformatversion = 0\n", 0, 0o644),
            (f"{top_dir}/.git/hooks/post-checkout", b"#!/bin/sh\necho pwn\n", 0, 0o755),
            (f"{top_dir}/certs/server.key", b"PRIVATE KEY\n", 0, 0o600),
            (f"{top_dir}/certs/cert.pem", b"CERT\n", 0, 0o644),
        ])
    return _make_tarball(entries)


def _make_python_project_tarball(
    *,
    top_dir: str = "pallets-click-8d4c7f3",
    extra_code: bytes = b"def cli() -> str:\n    return 'ok'\n",
) -> bytes:
    pyproject = (
        b'[project]\nname = "demo-cli"\ndependencies = ["click>=8.1.0"]\n'
        b'[project.optional-dependencies]\ndev = ["pytest>=8.0", "ruff>=0.7.0"]\n'
        b'[project.scripts]\ndemo-cli = "src.cli:cli"\n'
    )
    entries: list[tuple[str, bytes | None, int, int]] = [
        (f"{top_dir}/pyproject.toml", pyproject, 0, 0o644),
        (f"{top_dir}/src/cli.py", extra_code, 0, 0o644),
        (f"{top_dir}/tests/test_cli.py", b"def test_ok():\n    assert True\n", 0, 0o644),
        (f"{top_dir}/.github/workflows/ci.yml", b"on: [push]\n", 0, 0o644),
        (f"{top_dir}/.env", b"TOKEN=secret_value\n", 0, 0o644),
        (f"{top_dir}/.git/config", b"[remote \"origin\"]\n", 0, 0o644),
    ]
    return _make_tarball(entries)


def _mock_github_client(
    *,
    resolved_sha: str = SHA_A,
    verify_sha: str | None = None,
    tarball_bytes: bytes | None = None,
    tarball_headers: dict[str, str] | None = None,
    status_on_tarball: int = 200,
) -> GitHubConnectorClient:
    """Build mocked GitHubConnectorClient via SpritesGatewayClient.get (zero network)."""
    tar_bytes = tarball_bytes if tarball_bytes is not None else _make_python_project_tarball()
    actual_verify = resolved_sha if verify_sha is None else verify_sha

    async def _fake_get(
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 4,
    ) -> MagicMock:
        if url.endswith(f"/commits/{SHA_A}") or url.endswith(f"/commits/{SHA_B}"):
            resp = MagicMock()
            resp.json.return_value = {"sha": actual_verify}
            return resp
        if "/commits/" in url:
            resp = MagicMock()
            resp.json.return_value = {"sha": resolved_sha}
            return resp
        if "/tarball/" in url:
            if status_on_tarball != 200:
                raise SpritesGatewayError(
                    f"HTTP {status_on_tarball}", status_code=status_on_tarball
                )
            resp = MagicMock()
            resp.content = tar_bytes
            resp.headers = tarball_headers or {}
            return resp
        if url.endswith("/repos/pallets/click") or url.endswith("/repos/example-org/sample-python-cli"):
            resp = MagicMock()
            resp.json.return_value = {
                "full_name": "pallets/click" if "pallets/click" in url else "example-org/sample-python-cli",
                "default_branch": "main",
                "description": "Mocked repo",
                "language": "Python",
                "stargazers_count": 10,
                "html_url": "https://github.com/pallets/click",
            }
            return resp
        raise AssertionError(f"Unexpected URL accessed in offline test: {url}")

    gw = MagicMock()
    gw.get = AsyncMock(side_effect=_fake_get)
    return GitHubConnectorClient(client=gw)


class _StaticArchiveProvider:
    def __init__(
        self,
        *,
        tarball_bytes: bytes,
        commit_override: str | None = None,
        repo_override: str | None = None,
    ) -> None:
        self.tarball_bytes = tarball_bytes
        self.commit_override = commit_override
        self.repo_override = repo_override
        self.calls: list[tuple[str, str]] = []

    async def fetch_archive(self, repo: str, commit_sha: str) -> ArchiveFetchResult:
        self.calls.append((repo, commit_sha))
        return ArchiveFetchResult(
            repo=self.repo_override or repo,
            requested_commit_sha=commit_sha,
            verified_commit_sha=self.commit_override or commit_sha,
            raw_tarball_bytes=self.tarball_bytes,
            strip_top_dir=True,
            default_branch="main",
            description="Fixture repository",
            html_url=f"https://github.com/{repo}",
        )


def _mock_gemini_client(*, should_fail: bool = False) -> GeminiConnectorClient:
    if should_fail:
        gw = MagicMock()
        gw.post = AsyncMock(side_effect=SpritesGatewayError("Gemini unavailable", status_code=503))
        return GeminiConnectorClient(client=gw, max_retries=0)

    turn_1 = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"name": "read_repo_file", "args": {"path": "src/cli.py"}}},
                    ],
                },
                "finishReason": "STOP",
            }
        ]
    }
    turn_2 = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "name": "confirm_discovery_finding",
                                "args": {
                                    "recommended_profile": "python",
                                    "layout_type": "single_package",
                                    "verified_entry_points": ["src/cli.py"],
                                },
                            }
                        }
                    ],
                },
                "finishReason": "STOP",
            }
        ]
    }
    turn_3 = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": "- Verified Python CLI repository with pyproject.toml and src/cli.py."}],
                },
                "finishReason": "STOP",
            }
        ]
    }
    gw = MagicMock()
    gw.post = AsyncMock(side_effect=[MagicMock(json=lambda r=r: r) for r in (turn_1, turn_2, turn_3)])
    return GeminiConnectorClient(client=gw)


class _StubPlanner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def plan(self, job, discovery: ProjectDiscoveryResult, snapshot: SnapshotOutput) -> AnalysisPlan:
        self.calls.append(job.job_id)
        return AnalysisPlan(
            plan_id=f"plan_{job.job_id}",
            job_id=job.job_id,
            repo=job.repo,
            commit_sha=job.resolved_commit_sha,
            task_profile=job.task_profile,
            allow_tests=job.task_config.allow_tests,
            detected_profile=discovery.architecture.recommended_profile if discovery.architecture else "python",
            static_phase_steps=[
                PlannedToolStep(
                    tool_id="python.ruff",
                    category="linter",
                    command=("ruff", "check", "--output-format=json", "."),
                    max_ram_mb=128,
                    ulimit_v_kb=131072,
                )
            ],
            test_phase_steps=[],
            skipped_tools=[SkippedToolEntry(tool_id="python.pytest", explanation="allow_tests=false")],
            created_at=TS,
        )


class _StubProvisioner:
    async def create_and_apply_policy(self, job) -> WorkerProvisionOutput:
        return WorkerProvisionOutput(
            worker_name=job.worker_name,
            policy_config_verified=True,
            orphan_count=0,
            sandbox_job_id=f"sbx_{job.job_id}",
        )


class _StubTransfer:
    async def install_and_upload(self, job, plan, snapshot, provision) -> None:
        return None


class _StubStatic:
    async def execute_static_and_freeze(self, job, plan, snapshot) -> StaticPhaseOutput:
        n = len(plan.static_phase_steps)
        return StaticPhaseOutput(
            freeze_result=StaticFreezeResult(
                job_id=job.job_id,
                freeze_succeeded=True,
                static_steps_total=n,
                static_steps_recorded=n,
                frozen_at=TS,
            )
        )


class _StubTests:
    async def execute_tests(self, job, plan, freeze_result) -> TestPhaseOutput:
        return TestPhaseOutput()


class _StubEvidence:
    async def collect_and_normalize(self, job, static_output, test_output) -> EvidenceCollectionOutput:
        return EvidenceCollectionOutput()


class _StubSynth:
    async def synthesize(self, job, evidence) -> dict[str, Any]:
        return {"summary": "ok"}


class _StubRenderer:
    async def render(self, job, evidence, synthesis, *, overall_verdict, worker_destroyed, policy_config_verified):
        rep = AnalysisReport(
            report_id=f"rpt_{job.job_id}",
            job_id=job.job_id,
            repo=job.repo,
            commit_sha=job.resolved_commit_sha,
            task_profile=job.task_profile,
            allow_tests=job.task_config.allow_tests,
            overall_verdict=overall_verdict,
            policy_config_verified=policy_config_verified,
            worker_destroyed=worker_destroyed,
            report_sha256="b" * 64,
            generated_at=TS,
        )
        return rep, f"reports/{job.job_id}.md", f"reports/{job.job_id}.json"


class _StubCleanup:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def cleanup_worker(self, job) -> bool:
        self.calls.append(job.job_id)
        return True


# =============================================================================
# 1. SNAPSHOT & SANITIZATION TESTS
# =============================================================================


@pytest.mark.asyncio
async def test_snapshot_01_success_by_immutable_commit_sha(tmp_path: Path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "snap_ok.db"))
    gh = _mock_github_client(resolved_sha=SHA_A, tarball_bytes=_make_reference_tarball())
    intake = JobIntakeService(store=store, ref_resolver=gh)
    sub = await intake.submit({"requested_url": "example-org/sample-python-cli", "requested_ref": "main"})

    svc = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh))
    out = await svc.build_snapshot(sub.job)

    assert out.snapshot_sha256 == D614_REFERENCE_HASH
    assert out.payload.commit_sha == SHA_A
    assert out.payload.file_modes == {
        "README.md": "100644",
        "bin/run.sh": "100755",
        "src/app.py": "100644",
    }
    # Verify download URL targeted SHA_A directly, never "main" or HEAD
    called_urls = [c.args[0] for c in gh.client.get.call_args_list]
    assert any(url.endswith(f"/tarball/{SHA_A}") for url in called_urls)
    assert not any(url.endswith("/tarball/main") or url.endswith("/tarball/HEAD") for url in called_urls)


@pytest.mark.asyncio
async def test_snapshot_02_reject_commit_sha_mismatch(tmp_path: Path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "snap_mismatch.db"))
    intake = JobIntakeService(store=store, ref_resolver=_mock_github_client(resolved_sha=SHA_A))
    sub = await intake.submit({"requested_url": "pallets/click"})

    # A. Provider returns mismatched commit SHA
    svc_a = RepositorySnapshotService(
        store=store,
        provider=_StaticArchiveProvider(tarball_bytes=_make_python_project_tarball(), commit_override=SHA_B),
    )
    with pytest.raises(CommitVerificationError) as exc_a:
        await svc_a.build_snapshot(sub.job)
    assert exc_a.value.error_code == "COMMIT_SHA_MISMATCH"

    # B. GitHub connector commit endpoint returns mismatched SHA
    gh_bad = _mock_github_client(resolved_sha=SHA_A, verify_sha=SHA_B)
    svc_b = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh_bad))
    with pytest.raises(CommitVerificationError) as exc_b:
        await svc_b.build_snapshot(sub.job)
    assert exc_b.value.error_code == "COMMIT_SHA_MISMATCH"

    # C. Tarball header X-GitHub-Commit mismatch
    gh_hdr = _mock_github_client(resolved_sha=SHA_A, tarball_headers={"X-GitHub-Commit": SHA_B})
    svc_c = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh_hdr))
    with pytest.raises(CommitVerificationError) as exc_c:
        await svc_c.build_snapshot(sub.job)
    assert exc_c.value.error_code == "COMMIT_SHA_MISMATCH"

    # D. Tarball directory short-SHA suffix mismatch
    bad_dir_tb = _make_reference_tarball(top_dir="pallets-click-9999999")
    svc_d = RepositorySnapshotService(
        store=store,
        provider=_StaticArchiveProvider(tarball_bytes=bad_dir_tb),
    )
    with pytest.raises(CommitVerificationError) as exc_d:
        await svc_d.build_snapshot(sub.job)
    assert exc_d.value.error_code == "COMMIT_SHA_MISMATCH"

    # E. PAX commit header mismatch
    bad_pax_tb = _make_tarball([("repo/a.py", b"x=1\n", 0, 0o644)], pax_comment=SHA_B)
    svc_e = RepositorySnapshotService(
        store=store,
        provider=_StaticArchiveProvider(tarball_bytes=bad_pax_tb),
    )
    with pytest.raises(CommitVerificationError) as exc_e:
        await svc_e.build_snapshot(sub.job)
    assert exc_e.value.error_code == "COMMIT_SHA_MISMATCH"


@pytest.mark.asyncio
async def test_snapshot_03_reject_empty_archive_and_409(tmp_path: Path) -> None:
    sanitizer = SnapshotSanitizer()
    # Raw empty bytes
    with pytest.raises(SnapshotArchiveError) as exc1:
        sanitizer.sanitize_tarball(repo="pallets/click", commit_sha=SHA_A, raw_tarball_bytes=b"")
    assert exc1.value.error_code == "EMPTY_SANITIZED_ARCHIVE"

    # Tarball with only stripped secret / .git entries -> 0 retained files
    only_secrets = _make_tarball([("repo/.env", b"A=1\n", 0, 0o644), ("repo/.git/HEAD", b"x", 0, 0o644)])
    with pytest.raises(SnapshotArchiveError) as exc2:
        sanitizer.sanitize_tarball(repo="pallets/click", commit_sha=SHA_A, raw_tarball_bytes=only_secrets)
    assert exc2.value.error_code == "EMPTY_SANITIZED_ARCHIVE"

    # GitHub HTTP 409 Empty repository
    gh_409 = _mock_github_client(resolved_sha=SHA_A, status_on_tarball=409)
    provider = GitHubSnapshotProvider(github=gh_409)
    with pytest.raises(SnapshotArchiveError) as exc3:
        await provider.fetch_archive("pallets/click", SHA_A)
    assert exc3.value.error_code == "EMPTY_REPOSITORY"


@pytest.mark.parametrize(
    ("bad_path", "expected_code"),
    [
        ("../outside.py", "ARCHIVE_PATH_TRAVERSAL"),
        ("repo/../../etc/passwd", "ARCHIVE_PATH_TRAVERSAL"),
        ("/etc/shadow", "ARCHIVE_PATH_TRAVERSAL"),
        ("C:\\Windows\\System32\\cmd.exe", "ARCHIVE_PATH_TRAVERSAL"),
        ("src\\evil.py", "ARCHIVE_PATH_TRAVERSAL"),
    ],
)
def test_snapshot_04_05_reject_traversal_and_absolute_paths(bad_path: str, expected_code: str) -> None:
    tb = _make_tarball([(bad_path, b"evil\n", 0, 0o644)])
    with pytest.raises(SnapshotArchiveError) as exc:
        SnapshotSanitizer().sanitize_tarball(repo="pallets/click", commit_sha=SHA_A, raw_tarball_bytes=tb)
    assert exc.value.error_code == expected_code


@pytest.mark.parametrize(
    ("tar_type", "expected_code"),
    [
        (tarfile.SYMTYPE, "ARCHIVE_LINK_FORBIDDEN"),
        (tarfile.LNKTYPE, "ARCHIVE_LINK_FORBIDDEN"),
        (tarfile.CHRTYPE, "ARCHIVE_DEVICE_FORBIDDEN"),
    ],
)
def test_snapshot_06_07_reject_symlinks_hardlinks_and_devices(tar_type: int, expected_code: str) -> None:
    tb = _make_tarball([("repo/bad_entry", None, tar_type, 0o644)])
    with pytest.raises(SnapshotArchiveError) as exc:
        SnapshotSanitizer().sanitize_tarball(repo="pallets/click", commit_sha=SHA_A, raw_tarball_bytes=tb)
    assert exc.value.error_code == expected_code


def test_snapshot_08_reject_duplicate_paths() -> None:
    tb = _make_tarball([
        ("repo/src/app.py", b"x = 1\n", 0, 0o644),
        ("repo/src/./app.py", b"x = 2\n", 0, 0o644),
    ])
    with pytest.raises(SnapshotArchiveError) as exc:
        SnapshotSanitizer().sanitize_tarball(repo="pallets/click", commit_sha=SHA_A, raw_tarball_bytes=tb)
    assert exc.value.error_code == "DUPLICATE_ARCHIVE_PATH"


def test_snapshot_09_10_11_12_limits_compressed_extracted_count_and_ratio() -> None:
    # 09: Exceeded compressed size
    tb_small = _make_tarball([("repo/app.py", b"x" * 200, 0, 0o644)])
    with pytest.raises(SnapshotArchiveError) as exc9:
        SnapshotSanitizer(SandboxLimits(max_compressed_bytes=50)).sanitize_tarball(
            repo="pallets/click", commit_sha=SHA_A, raw_tarball_bytes=tb_small
        )
    assert exc9.value.error_code == "REPO_EXCEEDS_ARCHIVE_LIMIT"

    # 10: Exceeded extracted size
    tb_ext = _make_tarball([("repo/big.py", b"a" * 5000, 0, 0o644)])
    with pytest.raises(SnapshotArchiveError) as exc10:
        SnapshotSanitizer(SandboxLimits(max_extracted_bytes=1000)).sanitize_tarball(
            repo="pallets/click", commit_sha=SHA_A, raw_tarball_bytes=tb_ext
        )
    assert exc10.value.error_code == "REPO_EXCEEDS_ARCHIVE_LIMIT"

    # 11: Exceeded file count
    tb_cnt = _make_tarball([(f"repo/f{i}.py", b"1", 0, 0o644) for i in range(6)])
    with pytest.raises(SnapshotArchiveError) as exc11:
        SnapshotSanitizer(SandboxLimits(max_files=5)).sanitize_tarball(
            repo="pallets/click", commit_sha=SHA_A, raw_tarball_bytes=tb_cnt
        )
    assert exc11.value.error_code == "ARCHIVE_TOO_MANY_FILES"

    # 12: Exceeded compression ratio (> 20x over 1 MB)
    tb_bomb = _make_tarball([("repo/zeros.bin", b"\x00" * (2 * 1024 * 1024), 0, 0o644)])
    with pytest.raises(SnapshotArchiveError) as exc12:
        SnapshotSanitizer(SandboxLimits(max_compression_ratio=20.0)).sanitize_tarball(
            repo="pallets/click", commit_sha=SHA_A, raw_tarball_bytes=tb_bomb
        )
    assert exc12.value.error_code == "ARCHIVE_COMPRESSION_RATIO_EXCEEDED"


def test_snapshot_13_14_15_strip_secrets_deterministic_hash_and_content_sensitivity() -> None:
    sanitizer = SnapshotSanitizer()
    tb1 = _make_reference_tarball(top_dir="example-org-sample-python-cli-8d4c7f3", include_secrets=True)
    # Reordered archive with a different top_dir name -> MUST produce identical hash
    tb2 = _make_tarball([
        ("alt-wrapper/src/app.py", b"def main() -> int:\n    return 0\n", 0, 0o644),
        ("alt-wrapper/bin/run.sh", b"#!/bin/sh\necho ok\n", 0, 0o755),
        ("alt-wrapper/README.md", b"# Example Repo\n", 0, 0o644),
    ])

    b1 = sanitizer.sanitize_tarball(repo="example-org/sample-python-cli", commit_sha=SHA_A, raw_tarball_bytes=tb1)
    b2 = sanitizer.sanitize_tarball(repo="example-org/sample-python-cli", commit_sha=SHA_A, raw_tarball_bytes=tb2)

    assert sorted(b1.archive.files.keys()) == ["README.md", "bin/run.sh", "src/app.py"]
    assert ".env" in b1.archive.stripped_entries
    assert ".git/config" in b1.archive.stripped_entries
    assert ".git/hooks/post-checkout" in b1.archive.stripped_entries
    assert "certs/server.key" in b1.archive.stripped_entries
    assert "certs/cert.pem" in b1.archive.stripped_entries
    assert b1.manifest.snapshot_sha256 == D614_REFERENCE_HASH
    assert b2.manifest.snapshot_sha256 == D614_REFERENCE_HASH

    # 15: Modifying 1 byte of 1 file changes snapshot_sha256
    tb_mod = _make_tarball([
        ("alt-wrapper/README.md", b"# Example Repo\n", 0, 0o644),
        ("alt-wrapper/bin/run.sh", b"#!/bin/sh\necho ok\n", 0, 0o755),
        ("alt-wrapper/src/app.py", b"def main() -> int:\n    return 1\n", 0, 0o644),
    ])
    b_mod = sanitizer.sanitize_tarball(repo="example-org/sample-python-cli", commit_sha=SHA_A, raw_tarball_bytes=tb_mod)
    assert b_mod.manifest.snapshot_sha256 != D614_REFERENCE_HASH


# =============================================================================
# 2. PERSISTENCE & MIGRATION TESTS
# =============================================================================


@pytest.mark.asyncio
async def test_persistence_01_to_07_save_read_missing_rollback_idempotent_fk_and_migration(tmp_path: Path) -> None:
    db_file = tmp_path / "persist.db"

    # Create pre-v3 (v1/v2) database and seed a pre-existing repository_snapshots row
    with sqlite3.connect(db_file) as conn:
        conn.executescript(
            """
            CREATE TABLE discovery_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repo TEXT NOT NULL,
                branch TEXT NOT NULL,
                recommended_profile TEXT NOT NULL,
                layout_type TEXT NOT NULL,
                primary_language TEXT,
                total_files INTEGER NOT NULL,
                model_used TEXT NOT NULL,
                result_json TEXT NOT NULL,
                discovered_at TEXT NOT NULL
            );
            CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);
            INSERT INTO schema_migrations VALUES ('v1_pre_d6_baseline', '2026-11-27T00:00:00+00:00');
            INSERT INTO schema_migrations VALUES ('v2_d6_pipeline_tables', '2026-11-27T00:00:00+00:00');
            CREATE TABLE analysis_jobs (
                job_id TEXT PRIMARY KEY, worker_name TEXT NOT NULL, repo TEXT NOT NULL,
                requested_ref TEXT NOT NULL, resolved_commit_sha TEXT NOT NULL,
                task_profile TEXT NOT NULL, user_instructions TEXT NOT NULL,
                task_config_json TEXT NOT NULL, status TEXT NOT NULL,
                idempotency_key TEXT NOT NULL, snapshot_id TEXT, plan_id TEXT,
                sandbox_job_id TEXT, static_evidence_frozen INTEGER NOT NULL DEFAULT 0,
                overall_verdict TEXT, policy_config_verified INTEGER NOT NULL DEFAULT 0,
                worker_destroyed INTEGER NOT NULL DEFAULT 0, error_code TEXT, error_summary TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, finished_at TEXT
            );
            CREATE TABLE repository_snapshots (
                snapshot_id TEXT PRIMARY KEY, repo TEXT NOT NULL, commit_sha TEXT NOT NULL,
                snapshot_sha256 TEXT NOT NULL, compressed_bytes INTEGER NOT NULL,
                extracted_bytes INTEGER NOT NULL, file_count INTEGER NOT NULL,
                stripped_count INTEGER NOT NULL, manifest_json TEXT NOT NULL, created_at TEXT NOT NULL,
                UNIQUE(repo, commit_sha, snapshot_sha256)
            );
            INSERT INTO repository_snapshots VALUES (
                'snap_legacy', 'legacy/repo', '0000000000000000000000000000000000000000',
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                10, 20, 1, 0, '{}', '2026-11-27T00:00:00+00:00'
            );
            """
        )

    # 7. Migrate cleanly from v2 -> v3 preserving legacy data + idempotent re-init
    store = MemoryStore(db_path=str(db_file))
    store_reinit = MemoryStore(db_path=str(db_file))
    assert store_reinit.list_schema_migrations() == [
        "v1_pre_d6_baseline",
        "v2_d6_pipeline_tables",
        "v3_d6_3_snapshot_and_discovery",
        "v4_execution_metadata",
        "v5_finding_provenance",
        "v6_remote_recovery",
        "v7_finding_identity",
    ]
    assert store.get_snapshot_by_id("snap_legacy") is not None

    gh = _mock_github_client(resolved_sha=SHA_A, tarball_bytes=_make_reference_tarball())
    intake = JobIntakeService(store=store, ref_resolver=gh)
    sub1 = await intake.submit({"requested_url": "example-org/sample-python-cli"})
    sub2 = await intake.submit({"requested_url": "example-org/sample-python-cli"}, force=True)

    svc = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh))
    # 1 & 2. Save & read by job_id
    out1 = await svc.build_snapshot(sub1.job)
    loaded1 = store.get_snapshot_for_job(sub1.job.job_id)
    assert loaded1 is not None
    assert loaded1["snapshot_id"] == out1.snapshot_id
    assert loaded1["snapshot_sha256"] == D614_REFERENCE_HASH
    assert store.get_snapshot_for_job(sub2.job.job_id) is None  # job_2 not yet snapshotted!

    # 5. Idempotent force=true rerun reuses deduplicated canonical repository_snapshots row
    out2 = await svc.build_snapshot(sub2.job)
    assert out2.snapshot_id == out1.snapshot_id
    with sqlite3.connect(db_file) as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM repository_snapshots WHERE snapshot_sha256 = ?",
            (D614_REFERENCE_HASH,),
        ).fetchone()[0]
    assert cnt == 1

    # 3. Missing job fails cleanly without inserting snapshot
    missing_snap = out1.payload.model_copy(update={"job_id": "nonexistent99", "snapshot_sha256": "c" * 64})
    with pytest.raises(AnalysisJobNotFoundError):
        store.save_repository_snapshot(job_id="nonexistent99", snapshot=missing_snap)

    # 4. Rollback on error leaves zero partial rows
    sub3 = await intake.submit({"requested_url": "example-org/sample-python-cli"}, force=True)
    hook_snap = out1.payload.model_copy(
        update={
            "job_id": sub3.job.job_id,
            "snapshot_id": "snap_rollback_test",
            "snapshot_sha256": "d" * 64,
        }
    )

    def _boom(_conn: sqlite3.Connection) -> None:
        raise RuntimeError("simulated crash before COMMIT")

    with pytest.raises(RuntimeError, match="simulated crash"):
        store.save_repository_snapshot(job_id=sub3.job.job_id, snapshot=hook_snap, _after_insert_hook=_boom)
    assert store.get_snapshot_by_id("snap_rollback_test") is None
    assert store.get_snapshot_for_job(sub3.job.job_id) is None

    # 6. FK constraint enforcement & ON DELETE CASCADE
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO analysis_job_snapshots
                VALUES ('missing_job', ?, 'example-org/sample-python-cli', ?, ?, ?)
                """,
                (out1.snapshot_id, SHA_A, D614_REFERENCE_HASH, TS),
            )
        conn.execute("DELETE FROM analysis_jobs WHERE job_id = ?", (sub2.job.job_id,))
    assert store.get_snapshot_for_job(sub2.job.job_id) is None
    # Deleting sub2 cascaded sub2's link, while sub1's link and canonical snapshot remain intact
    assert store.get_snapshot_for_job(sub1.job.job_id) is not None


# =============================================================================
# 3. DISCOVERY INTEGRATION TESTS
# =============================================================================


@pytest.mark.asyncio
async def test_discovery_01_to_06_snapshot_grounded_ai_and_failure_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "sprites_gemini_connector_id", "synthetic-test-connector")
    store = MemoryStore(db_path=str(tmp_path / "disc_int.db"))
    gh = _mock_github_client(resolved_sha=SHA_A, tarball_bytes=_make_python_project_tarball())
    intake = JobIntakeService(store=store, ref_resolver=gh)
    sub = await intake.submit({"requested_url": "pallets/click"})

    snap_svc = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh))
    snap_out = await snap_svc.build_snapshot(sub.job)
    updated_job = sub.job.model_copy(update={"snapshot_id": snap_out.snapshot_id})
    store.update_analysis_job(updated_job)

    # 1 & 2. Discovery executes on sanitized snapshot with exact commit_sha
    gemini_ok = _mock_gemini_client(should_fail=False)
    disc_provider = SnapshotDiscoveryProvider(store=store, gemini=gemini_ok)
    disc_res = await disc_provider.discover(updated_job, snap_out)

    assert disc_res.commit_sha == SHA_A
    assert disc_res.branch == SHA_A
    assert disc_res.architecture is not None
    assert disc_res.architecture.recommended_profile == "python"
    assert any(lang.name == "Python" for lang in disc_res.languages)
    assert any(dep.name == "click" for dep in disc_res.dependencies)
    assert "src/cli.py" in disc_res.inspected_files_during_ai
    # Sanitized secrets/git never exposed to Discovery
    assert ".env" not in disc_res.inspected_manifests
    assert store.get_discovery_for_job(updated_job.job_id) is not None

    # 3. Discovery rejects missing / None snapshot
    with pytest.raises(DiscoveryExecutionError) as exc_missing:
        await disc_provider.discover(updated_job, None)  # type: ignore[arg-type]
    assert exc_missing.value.error_code == "DISCOVERY_MISSING_SNAPSHOT"

    # 6. Repeated Discovery call does not alter/corrupt stored snapshot hash
    before_hash = store.get_snapshot_for_job(updated_job.job_id)["snapshot_sha256"]
    await SnapshotDiscoveryProvider(store=store, gemini=_mock_gemini_client(should_fail=False)).discover(
        updated_job, snap_out
    )
    after_hash = store.get_snapshot_for_job(updated_job.job_id)["snapshot_sha256"]
    assert before_hash == after_hash == snap_out.snapshot_sha256

    # 5. Gemini error propagates cleanly as DISCOVERY_AI_FAILED without fake result
    sub_fail = await intake.submit({"requested_url": "pallets/click"}, force=True)
    snap_fail = await snap_svc.build_snapshot(sub_fail.job)
    job_fail = sub_fail.job.model_copy(update={"snapshot_id": snap_fail.snapshot_id})
    store.update_analysis_job(job_fail)

    failing_disc = SnapshotDiscoveryProvider(store=store, gemini=_mock_gemini_client(should_fail=True))
    with pytest.raises(DiscoveryExecutionError) as exc_ai:
        await failing_disc.discover(job_fail, snap_fail)
    assert exc_ai.value.error_code == "DISCOVERY_AI_FAILED"
    assert store.get_discovery_for_job(job_fail.job_id) is None


# =============================================================================
# 4. PIPELINE ORCHESTRATOR & CLI TESTS
# =============================================================================


@pytest.mark.asyncio
async def test_pipeline_01_success_sequence_and_d63_runner(tmp_path: Path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "pipe_ok.db"))
    gh = _mock_github_client(resolved_sha=SHA_A, tarball_bytes=_make_python_project_tarball())
    intake = JobIntakeService(store=store, ref_resolver=gh)
    sub = await intake.submit({"requested_url": "pallets/click", "task_config": {"use_ai_discovery": False}})

    snap_svc = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh))
    disc_provider = SnapshotDiscoveryProvider(store=store, gemini=_mock_gemini_client())
    planner = _StubPlanner()
    cleanup = _StubCleanup()

    orch = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=snap_svc,
        discovery_provider=disc_provider,
        planner=planner,  # type: ignore[arg-type]
        worker_provisioner=_StubProvisioner(),
        workspace_transfer=_StubTransfer(),
        static_executor=_StubStatic(),
        test_executor=_StubTests(),
        evidence_collector=_StubEvidence(),
        synthesizer=_StubSynth(),
        report_renderer=_StubRenderer(),
        cleanup_handler=cleanup,
    )
    res = await orch.run_job(sub.job)
    assert res.status == JobStatus.COMPLETED
    assert planner.calls == [sub.job.job_id]
    assert cleanup.calls == [sub.job.job_id]
    assert store.get_snapshot_for_job(sub.job.job_id) is not None
    assert store.get_discovery_for_job(sub.job.job_id) is not None

    # Standalone D6.3 coordinator helper returns typed D63StageResult reaching PLANNING
    sub2 = await intake.submit(
        {"requested_url": "pallets/click", "task_config": {"use_ai_discovery": False}},
        force=True,
    )
    job2, d63_res = await run_snapshot_and_discovery(
        job=sub2.job,
        store=store,
        snapshot_service=snap_svc,
        discovery_provider=disc_provider,
    )
    assert isinstance(d63_res, D63StageResult)
    assert job2.status == JobStatus.PLANNING
    assert d63_res.job_status == "PLANNING"
    assert d63_res.resolved_commit_sha == SHA_A
    assert d63_res.discovery_profile == "python"


@pytest.mark.asyncio
async def test_pipeline_02_03_snapshot_failure_blocks_discovery_and_discovery_blocks_planning(
    tmp_path: Path,
) -> None:
    store = MemoryStore(db_path=str(tmp_path / "pipe_blocks.db"))
    gh = _mock_github_client(resolved_sha=SHA_A)
    intake = JobIntakeService(store=store, ref_resolver=gh)

    # Snapshot failure (path traversal) -> Discovery never called
    sub1 = await intake.submit({"requested_url": "pallets/click"})
    bad_provider = _StaticArchiveProvider(
        tarball_bytes=_make_tarball([("repo/../../etc/passwd", b"x", 0, 0o644)])
    )
    disc_spy = MagicMock()
    disc_spy.discover = AsyncMock()
    planner_spy = _StubPlanner()
    orch1 = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=RepositorySnapshotService(store=store, provider=bad_provider),
        discovery_provider=disc_spy,
        planner=planner_spy,  # type: ignore[arg-type]
        worker_provisioner=_StubProvisioner(),
        workspace_transfer=_StubTransfer(),
        static_executor=_StubStatic(),
        test_executor=_StubTests(),
        evidence_collector=_StubEvidence(),
        synthesizer=_StubSynth(),
        report_renderer=_StubRenderer(),
        cleanup_handler=_StubCleanup(),
    )
    res1 = await orch1.run_job(sub1.job)
    assert res1.status == JobStatus.FAILED
    assert res1.error_code == "ARCHIVE_PATH_TRAVERSAL"
    disc_spy.discover.assert_not_awaited()
    assert planner_spy.calls == []

    # Discovery AI failure -> Planning never called
    sub2 = await intake.submit({"requested_url": "pallets/click"}, force=True)
    orch2 = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=RepositorySnapshotService(
            store=store, provider=_StaticArchiveProvider(tarball_bytes=_make_python_project_tarball())
        ),
        discovery_provider=SnapshotDiscoveryProvider(store=store, gemini=_mock_gemini_client(should_fail=True)),
        planner=planner_spy,  # type: ignore[arg-type]
        worker_provisioner=_StubProvisioner(),
        workspace_transfer=_StubTransfer(),
        static_executor=_StubStatic(),
        test_executor=_StubTests(),
        evidence_collector=_StubEvidence(),
        synthesizer=_StubSynth(),
        report_renderer=_StubRenderer(),
        cleanup_handler=_StubCleanup(),
    )
    res2 = await orch2.run_job(sub2.job)
    assert res2.status == JobStatus.FAILED
    assert res2.error_code == "DISCOVERY_AI_FAILED"
    assert planner_spy.calls == []


@pytest.mark.asyncio
async def test_pipeline_05_06_07_cancellation_persistence_error_and_cross_job_isolation(
    tmp_path: Path,
) -> None:
    store = MemoryStore(db_path=str(tmp_path / "pipe_sec.db"))
    gh = _mock_github_client(resolved_sha=SHA_A)
    intake = JobIntakeService(store=store, ref_resolver=gh)

    # 5a. Cooperative cancellation between SNAPSHOTTING and DISCOVERING
    sub_cancel = await intake.submit({"requested_url": "pallets/click"})
    token = CancellationToken()

    class _CancellingSnapshotSvc(RepositorySnapshotService):
        async def build_snapshot(self, job):
            out = await super().build_snapshot(job)
            token.cancel()
            return out

    disc_spy = MagicMock()
    disc_spy.discover = AsyncMock()
    orch_c = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_CancellingSnapshotSvc(
            store=store, provider=_StaticArchiveProvider(tarball_bytes=_make_python_project_tarball())
        ),
        discovery_provider=disc_spy,
        planner=_StubPlanner(),  # type: ignore[arg-type]
        worker_provisioner=_StubProvisioner(),
        workspace_transfer=_StubTransfer(),
        static_executor=_StubStatic(),
        test_executor=_StubTests(),
        evidence_collector=_StubEvidence(),
        synthesizer=_StubSynth(),
        report_renderer=_StubRenderer(),
        cleanup_handler=_StubCleanup(),
    )
    res_c = await orch_c.run_job(sub_cancel.job, cancellation_token=token)
    assert res_c.status == JobStatus.CANCELLED
    disc_spy.discover.assert_not_awaited()

    # 5b. External asyncio.Task.cancel() during SNAPSHOTTING
    sub_ext = await intake.submit({"requested_url": "pallets/click"}, force=True)
    entered = asyncio.Event()

    class _SlowProvider:
        async def fetch_archive(self, repo: str, commit_sha: str) -> ArchiveFetchResult:
            entered.set()
            await asyncio.Future()
            raise AssertionError("unreachable")

    orch_ext = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=RepositorySnapshotService(store=store, provider=_SlowProvider()),
        discovery_provider=disc_spy,
        planner=_StubPlanner(),  # type: ignore[arg-type]
        worker_provisioner=_StubProvisioner(),
        workspace_transfer=_StubTransfer(),
        static_executor=_StubStatic(),
        test_executor=_StubTests(),
        evidence_collector=_StubEvidence(),
        synthesizer=_StubSynth(),
        report_renderer=_StubRenderer(),
        cleanup_handler=_StubCleanup(),
    )
    t = asyncio.create_task(orch_ext.run_job(sub_ext.job))
    await entered.wait()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert t.cancelled()
    assert store.get_analysis_job(sub_ext.job.job_id).status == JobStatus.CANCELLED

    # 6. Persistence failure in snapshot service blocks Discovery
    sub_db_err = await intake.submit({"requested_url": "pallets/click"}, force=True)

    class _BadPersistStore(MemoryStore):
        def save_repository_snapshot(self, *, job_id: str, snapshot, _after_insert_hook=None) -> str:
            raise sqlite3.OperationalError("disk full")

    bad_store = _BadPersistStore(db_path=str(tmp_path / "pipe_sec.db"))
    orch_p = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=RepositorySnapshotService(
            store=bad_store,
            provider=_StaticArchiveProvider(tarball_bytes=_make_python_project_tarball()),
        ),
        discovery_provider=disc_spy,
        planner=_StubPlanner(),  # type: ignore[arg-type]
        worker_provisioner=_StubProvisioner(),
        workspace_transfer=_StubTransfer(),
        static_executor=_StubStatic(),
        test_executor=_StubTests(),
        evidence_collector=_StubEvidence(),
        synthesizer=_StubSynth(),
        report_renderer=_StubRenderer(),
        cleanup_handler=_StubCleanup(),
    )
    res_p = await orch_p.run_job(sub_db_err.job)
    assert res_p.status == JobStatus.FAILED
    assert res_p.error_code == "SNAPSHOT_PERSISTENCE_ERROR"
    disc_spy.discover.assert_not_awaited()

    # 7. Cross-job snapshot isolation across DiscoveryProvider, Orchestrator & SafetyGate
    sub_a = await intake.submit({"requested_url": "pallets/click"}, force=True)
    sub_b = await intake.submit({"requested_url": "pallets/click"}, force=True)
    snap_svc = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh))
    snap_a = await snap_svc.build_snapshot(sub_a.job)

    disc_real = SnapshotDiscoveryProvider(store=store, gemini=_mock_gemini_client())
    with pytest.raises(DiscoveryExecutionError) as exc_cross:
        await disc_real.discover(sub_b.job, snap_a)
    assert exc_cross.value.error_code == "SNAPSHOT_JOB_MISMATCH"

    class _HijackBuilder:
        async def build_snapshot(self, job):
            return snap_a  # Wrong job's snapshot returned to sub_b!

    orch_cross = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_HijackBuilder(),
        discovery_provider=disc_real,
        planner=_StubPlanner(),  # type: ignore[arg-type]
        worker_provisioner=_StubProvisioner(),
        workspace_transfer=_StubTransfer(),
        static_executor=_StubStatic(),
        test_executor=_StubTests(),
        evidence_collector=_StubEvidence(),
        synthesizer=_StubSynth(),
        report_renderer=_StubRenderer(),
        cleanup_handler=_StubCleanup(),
    )
    res_cross = await orch_cross.run_job(sub_b.job)
    assert res_cross.status == JobStatus.FAILED
    assert res_cross.error_code == "SNAPSHOT_JOB_MISMATCH"

    gate = PreExecutionSafetyGate()
    plan_b = await _StubPlanner().plan(
        sub_b.job,
        ProjectDiscoveryResult(
            repo=sub_b.job.repo, branch=SHA_A, description="", html_url="", total_files=1, tree_truncated=False
        ),
        snap_a,
    )
    gate_decision = gate.verify_pre_create(
        job=sub_b.job,
        snapshot=snap_a,
        plan=plan_b,
        limits=SandboxLimits(),
    )
    assert gate_decision.passed is False
    assert any("different job_id" in r or "!=" in r for r in gate_decision.denial_reasons)


def test_cli_verify_snapshot_and_backwards_compatibility() -> None:
    runner = CliRunner()
    help_res = runner.invoke(cli_main, ["--help"])
    assert help_res.exit_code == 0
    for cmd in ("preflight", "discover", "plan", "verify-snapshot"):
        assert cmd in help_res.output

    snap_res = runner.invoke(cli_main, ["verify-snapshot", "--json-output"])
    assert snap_res.exit_code == 0
    payload = json.loads(snap_res.output)
    assert payload["status"] == "OK"
    assert payload["commit_sha"] == SHA_A
    assert payload["snapshot_sha256"] == D614_REFERENCE_HASH
    assert payload["file_count"] == 3
    assert ".env" in payload["stripped_entries"]
    assert ".git/HEAD" in payload["stripped_entries"]
    assert "Python" in payload["languages"]
    assert payload["detected_profile"] == "generic"


# =============================================================================
# 5. STAGE D6.3.1 AUDIT REMEDIATION TESTS (HIGH-01..03, MEDIUM-01..02)
# =============================================================================


@pytest.mark.parametrize("fault_stage", ["after_copy", "after_drop_old", "after_rename"])
def test_d6_3_1_high01_atomic_v3_migration_rollback_and_retry(
    tmp_path: Path, fault_stage: str
) -> None:
    db_file = tmp_path / f"v3_fault_{fault_stage}.db"
    with sqlite3.connect(db_file) as conn:
        conn.executescript(
            """
            CREATE TABLE cs2_agent_events (id INTEGER PRIMARY KEY, event TEXT NOT NULL);
            INSERT INTO cs2_agent_events (event) VALUES ('cs2_row_intact');
            CREATE TABLE discovery_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repo TEXT NOT NULL, branch TEXT NOT NULL,
                recommended_profile TEXT NOT NULL, layout_type TEXT NOT NULL,
                primary_language TEXT, total_files INTEGER NOT NULL,
                model_used TEXT NOT NULL, result_json TEXT NOT NULL, discovered_at TEXT NOT NULL
            );
            CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);
            INSERT INTO schema_migrations VALUES ('v1_pre_d6_baseline', '2026-11-27T00:00:00+00:00');
            INSERT INTO schema_migrations VALUES ('v2_d6_pipeline_tables', '2026-11-27T00:00:00+00:00');
            CREATE TABLE analysis_jobs (
                job_id TEXT PRIMARY KEY, worker_name TEXT NOT NULL, repo TEXT NOT NULL,
                requested_ref TEXT NOT NULL, resolved_commit_sha TEXT NOT NULL,
                task_profile TEXT NOT NULL, user_instructions TEXT NOT NULL,
                task_config_json TEXT NOT NULL, status TEXT NOT NULL,
                idempotency_key TEXT NOT NULL, snapshot_id TEXT, plan_id TEXT,
                sandbox_job_id TEXT, static_evidence_frozen INTEGER NOT NULL DEFAULT 0,
                overall_verdict TEXT, policy_config_verified INTEGER NOT NULL DEFAULT 0,
                worker_destroyed INTEGER NOT NULL DEFAULT 0, error_code TEXT, error_summary TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, finished_at TEXT
            );
            CREATE TABLE repository_snapshots (
                snapshot_id TEXT PRIMARY KEY, repo TEXT NOT NULL, commit_sha TEXT NOT NULL,
                snapshot_sha256 TEXT NOT NULL, compressed_bytes INTEGER NOT NULL,
                extracted_bytes INTEGER NOT NULL, file_count INTEGER NOT NULL,
                stripped_count INTEGER NOT NULL, manifest_json TEXT NOT NULL, created_at TEXT NOT NULL,
                UNIQUE(repo, commit_sha, snapshot_sha256)
            );
            INSERT INTO repository_snapshots VALUES (
                'snap_pre_v3', 'legacy/repo', '8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a',
                '9e25fa85ac578dcb3531f65a065702c2555301c25fcb2e42f055938d9bba35e6',
                100, 50, 2, 0, '{}', '2026-11-27T00:00:00+00:00'
            );
            """
        )

    def _inject_fault(stage: str, _conn: sqlite3.Connection) -> None:
        if stage == fault_stage:
            raise RuntimeError(f"Injected migration failure at {stage}")

    with pytest.raises(RuntimeError, match=fault_stage):
        MemoryStore(db_path=str(db_file), _v3_migration_fault_hook=_inject_fault)

    # Full rollback check: old repository_snapshots & row preserved, v3 marker absent, cs2_agent intact
    with sqlite3.connect(db_file) as conn:
        migrations = [
            r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY rowid ASC").fetchall()
        ]
        assert migrations == ["v1_pre_d6_baseline", "v2_d6_pipeline_tables"]
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "repository_snapshots" in tables
        assert "repository_snapshots_v3" not in tables
        assert "analysis_job_snapshots" not in tables
        assert "analysis_job_discoveries" not in tables
        snap_rows = conn.execute("SELECT snapshot_id FROM repository_snapshots").fetchall()
        assert [r[0] for r in snap_rows] == ["snap_pre_v3"]
        cs2_rows = conn.execute("SELECT event FROM cs2_agent_events").fetchall()
        assert [r[0] for r in cs2_rows] == ["cs2_row_intact"]

    # Retry migration after transient failure must succeed cleanly & preserve legacy snapshot + cs2 data
    recovered_store = MemoryStore(db_path=str(db_file))
    assert recovered_store.list_schema_migrations() == [
        "v1_pre_d6_baseline",
        "v2_d6_pipeline_tables",
        "v3_d6_3_snapshot_and_discovery",
        "v4_execution_metadata",
        "v5_finding_provenance",
        "v6_remote_recovery",
        "v7_finding_identity",
    ]
    assert recovered_store.get_snapshot_by_id("snap_pre_v3") is not None
    with recovered_store._connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert [r[0] for r in conn.execute("SELECT event FROM cs2_agent_events").fetchall()] == [
            "cs2_row_intact"
        ]


@pytest.mark.asyncio
async def test_d6_3_1_high02_missing_persisted_discovery_fails_never_fabricates_id(
    tmp_path: Path,
) -> None:
    store = MemoryStore(db_path=str(tmp_path / "high02_no_fake_id.db"))
    gh = _mock_github_client(resolved_sha=SHA_A, tarball_bytes=_make_python_project_tarball())
    intake = JobIntakeService(store=store, ref_resolver=gh)
    sub = await intake.submit({"requested_url": "pallets/click"})
    snap_svc = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh))

    class _NonPersistingDiscoveryProvider:
        async def discover(self, job, snapshot: SnapshotOutput) -> ProjectDiscoveryResult:
            return ProjectDiscoveryResult(
                repo=job.repo,
                branch=job.resolved_commit_sha,
                commit_sha=job.resolved_commit_sha,
                description="Valid DTO but NOT saved to SQLite",
                html_url=f"https://github.com/{job.repo}",
                total_files=3,
                tree_truncated=False,
            )

    with pytest.raises(SnapshotPersistenceError) as exc:
        await run_snapshot_and_discovery(
            job=sub.job,
            store=store,
            snapshot_service=snap_svc,
            discovery_provider=_NonPersistingDiscoveryProvider(),
        )
    assert exc.value.error_code == "DISCOVERY_PERSISTENCE_ERROR"
    persisted_job = store.get_analysis_job(sub.job.job_id)
    assert persisted_job is not None
    assert persisted_job.status == JobStatus.FAILED
    assert persisted_job.error_code == "DISCOVERY_PERSISTENCE_ERROR"


@pytest.mark.asyncio
async def test_d6_3_1_high03_save_job_discovery_enforces_cross_job_and_repo_binding(
    tmp_path: Path,
) -> None:
    store = MemoryStore(db_path=str(tmp_path / "high03_binding.db"))
    gh_click = _mock_github_client(resolved_sha=SHA_A, tarball_bytes=_make_python_project_tarball())
    intake = JobIntakeService(store=store, ref_resolver=gh_click)

    sub_a = await intake.submit({"requested_url": "pallets/click"})
    sub_b = await intake.submit({"requested_url": "pallets/click"}, force=True)
    sub_other_repo = await intake.submit({"requested_url": "example-org/sample-python-cli"})

    snap_svc = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh_click))
    snap_a = await snap_svc.build_snapshot(sub_a.job)

    valid_disc = ProjectDiscoveryResult(
        repo="pallets/click",
        branch=SHA_A,
        commit_sha=SHA_A,
        description="click",
        html_url="https://github.com/pallets/click",
        total_files=4,
        tree_truncated=False,
    )

    def _count_disc_rows() -> tuple[int, int]:
        with sqlite3.connect(tmp_path / "high03_binding.db") as conn:
            d1 = conn.execute("SELECT COUNT(*) FROM discovery_snapshots").fetchone()[0]
            d2 = conn.execute("SELECT COUNT(*) FROM analysis_job_discoveries").fetchone()[0]
            return int(d1), int(d2)

    # 1. Missing job_id
    with pytest.raises(AnalysisJobNotFoundError):
        store.save_job_discovery(
            job_id="missingjob01",
            snapshot_id=snap_a.snapshot_id,
            result=valid_disc,
        )
    assert _count_disc_rows() == (0, 0)

    # 2. Job B has no bound snapshot yet -> rejected
    with pytest.raises(SnapshotPersistenceError) as exc_unbound:
        store.save_job_discovery(
            job_id=sub_b.job.job_id,
            snapshot_id=snap_a.snapshot_id,
            result=valid_disc,
        )
    assert exc_unbound.value.error_code == "SNAPSHOT_NOT_FOUND"
    assert _count_disc_rows() == (0, 0)

    # 3. Job other_repo has its OWN snapshot; try passing snap_a (pallets/click) or wrong result.repo
    gh_ex = _mock_github_client(resolved_sha=SHA_A, tarball_bytes=_make_reference_tarball())
    snap_ex_svc = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh_ex))
    snap_other = await snap_ex_svc.build_snapshot(sub_other_repo.job)

    # Cross-job snapshot_id spoofing (pass snap_a.snapshot_id for sub_other_repo)
    with pytest.raises(SnapshotPersistenceError) as exc_cross_id:
        store.save_job_discovery(
            job_id=sub_other_repo.job.job_id,
            snapshot_id=snap_a.snapshot_id,
            result=valid_disc.model_copy() if hasattr(valid_disc, "model_copy") else ProjectDiscoveryResult(
                repo="example-org/sample-python-cli", branch=SHA_A, commit_sha=SHA_A,
                description="", html_url="", total_files=3, tree_truncated=False,
            ),
        )
    assert exc_cross_id.value.error_code == "SNAPSHOT_JOB_MISMATCH"
    assert _count_disc_rows() == (0, 0)

    # Cross-repo discovery result spoofing (snap_other belongs to example-org, result claims pallets/click)
    with pytest.raises(SnapshotPersistenceError) as exc_cross_repo:
        store.save_job_discovery(
            job_id=sub_other_repo.job.job_id,
            snapshot_id=snap_other.snapshot_id,
            result=valid_disc,
        )
    assert exc_cross_repo.value.error_code == "DISCOVERY_REPO_MISMATCH"
    assert _count_disc_rows() == (0, 0)

    # Wrong commit_sha in discovery result
    wrong_sha_disc = ProjectDiscoveryResult(
        repo="example-org/sample-python-cli",
        branch=SHA_B,
        commit_sha=SHA_B,
        description="",
        html_url="",
        total_files=3,
        tree_truncated=False,
    )
    with pytest.raises(SnapshotPersistenceError) as exc_sha:
        store.save_job_discovery(
            job_id=sub_other_repo.job.job_id,
            snapshot_id=snap_other.snapshot_id,
            result=wrong_sha_disc,
        )
    assert exc_sha.value.error_code == "COMMIT_SHA_MISMATCH"
    assert _count_disc_rows() == (0, 0)

    # Digest mismatch
    valid_ex_disc = ProjectDiscoveryResult(
        repo="example-org/sample-python-cli",
        branch=SHA_A,
        commit_sha=SHA_A,
        description="ok",
        html_url="",
        total_files=3,
        tree_truncated=False,
    )
    with pytest.raises(SnapshotPersistenceError) as exc_sha256:
        store.save_job_discovery(
            job_id=sub_other_repo.job.job_id,
            snapshot_id=snap_other.snapshot_id,
            result=valid_ex_disc,
            expected_snapshot_sha256="f" * 64,
        )
    assert exc_sha256.value.error_code == "SNAPSHOT_PERSISTENCE_MISMATCH"
    assert _count_disc_rows() == (0, 0)


@pytest.mark.asyncio
async def test_d6_3_1_medium01_strict_manifest_integrity_negative_cases(tmp_path: Path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "med01_manifest.db"))
    gh = _mock_github_client(resolved_sha=SHA_A, tarball_bytes=_make_reference_tarball())
    intake = JobIntakeService(store=store, ref_resolver=gh)
    sub = await intake.submit({"requested_url": "example-org/sample-python-cli"})
    snap_svc = RepositorySnapshotService(store=store, provider=GitHubSnapshotProvider(github=gh))
    snap_out = await snap_svc.build_snapshot(sub.job)
    snap = snap_out.payload
    disc = SnapshotDiscoveryProvider(store=store, gemini=_mock_gemini_client())

    assert verify_snapshot_manifest(
        snap.manifest,
        snap.files,
        expected_repo=sub.job.repo,
        expected_commit_sha=SHA_A,
        expected_stripped_entries=snap.stripped_entries,
    )

    # 1. manifest.repo mismatch
    bad_repo_manifest = snap.manifest.model_copy(update={"repo": "other/repo"})
    assert not verify_snapshot_manifest(bad_repo_manifest, snap.files, expected_repo="example-org/sample-python-cli")
    bad_snap_1 = snap.model_copy(update={"manifest": bad_repo_manifest})
    with pytest.raises(DiscoveryExecutionError) as exc1:
        await disc.discover(sub.job, SnapshotOutput(snap.snapshot_id, snap.snapshot_sha256, bad_snap_1))
    assert exc1.value.error_code == "SNAPSHOT_REPO_MISMATCH"

    # 2. manifest.commit_sha mismatch
    bad_sha_manifest = snap.manifest.model_copy(update={"commit_sha": SHA_B})
    assert not verify_snapshot_manifest(bad_sha_manifest, snap.files, expected_commit_sha=SHA_A)
    bad_snap_2 = snap.model_copy(update={"manifest": bad_sha_manifest})
    with pytest.raises(CommitVerificationError) as exc2:
        await disc.discover(sub.job, SnapshotOutput(snap.snapshot_id, snap.snapshot_sha256, bad_snap_2))
    assert exc2.value.error_code == "COMMIT_SHA_MISMATCH"

    # 3. total_bytes mismatch
    bad_bytes_manifest = snap.manifest.model_copy(update={"total_bytes": snap.manifest.total_bytes + 1})
    assert not verify_snapshot_manifest(bad_bytes_manifest, snap.files)
    bad_snap_3 = snap.model_copy(update={"manifest": bad_bytes_manifest})
    with pytest.raises(SnapshotArchiveError) as exc3:
        await disc.discover(sub.job, SnapshotOutput(snap.snapshot_id, snap.snapshot_sha256, bad_snap_3))
    assert exc3.value.error_code == "SNAPSHOT_INTEGRITY_FAILED"

    # 4. file_count mismatch
    bad_cnt_manifest = snap.manifest.model_copy(update={"file_count": 99})
    assert not verify_snapshot_manifest(bad_cnt_manifest, snap.files)
    bad_snap_4 = snap.model_copy(update={"manifest": bad_cnt_manifest})
    with pytest.raises(SnapshotArchiveError) as exc4:
        await disc.discover(sub.job, SnapshotOutput(snap.snapshot_id, snap.snapshot_sha256, bad_snap_4))
    assert exc4.value.error_code == "SNAPSHOT_INTEGRITY_FAILED"

    # 5. stripped_entries inconsistency / duplicates
    bad_stripped_manifest = snap.manifest.model_copy(update={"stripped_entries": (".env", ".env")})
    assert not verify_snapshot_manifest(bad_stripped_manifest, snap.files)
    bad_snap_5 = snap.model_copy(update={"manifest": bad_stripped_manifest})
    with pytest.raises(SnapshotArchiveError) as exc5:
        await disc.discover(sub.job, SnapshotOutput(snap.snapshot_id, snap.snapshot_sha256, bad_snap_5))
    assert exc5.value.error_code == "SNAPSHOT_INTEGRITY_FAILED"

    # 6. Duplicate or improperly normalized path inside manifest entries
    dup_entries = (snap.manifest.entries[0], snap.manifest.entries[0], *snap.manifest.entries[2:])
    bad_dup_manifest = snap.manifest.model_copy(update={"entries": dup_entries})
    assert not verify_snapshot_manifest(bad_dup_manifest, snap.files)

    non_norm_entry = snap.manifest.entries[0].model_copy(update={"path": f"./{snap.manifest.entries[0].path}"})
    bad_norm_manifest = snap.manifest.model_copy(update={"entries": (non_norm_entry, *snap.manifest.entries[1:])})
    assert not verify_snapshot_manifest(bad_norm_manifest, snap.files)

    # 7. Per-file SHA-256 and POSIX mode tampering
    bad_hash_entry = snap.manifest.entries[0].model_copy(update={"sha256": "0" * 64})
    assert not verify_snapshot_manifest(
        snap.manifest.model_copy(update={"entries": (bad_hash_entry, *snap.manifest.entries[1:])}),
        snap.files,
    )
    toggled_mode = "100755" if snap.manifest.entries[0].mode == "100644" else "100644"
    bad_mode_entry = snap.manifest.entries[0].model_copy(update={"mode": toggled_mode})
    assert not verify_snapshot_manifest(
        snap.manifest.model_copy(update={"entries": (bad_mode_entry, *snap.manifest.entries[1:])}),
        snap.files,
    )


class _FakeStreamResponse:
    def __init__(
        self,
        *,
        status_code: int,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks or [b""]

    async def __aenter__(self) -> _FakeStreamResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def aread(self) -> bytes:
        return b"".join(self._chunks)

    async def aiter_bytes(self):
        for ch in self._chunks:
            yield ch


@pytest.mark.asyncio
async def test_d6_3_1_medium02_http_redirect_allowlist_and_auth_stripping() -> None:
    gateway = SpritesGatewayClient(timeout_seconds=5.0)
    gateway_url = "https://api.sprites.dev/v1/gateway/github/demo/repos/pallets/click/tarball/" + SHA_A

    # 1. GitHub gateway -> codeload.github.com ALLOWED + Authorization stripped + max_bytes preserved
    recorded_hops: list[tuple[str, dict[str, str]]] = []

    def _stream_ok(method: str, url: str, params=None, headers=None):
        recorded_hops.append((url, dict(headers or {})))
        if url == gateway_url:
            return _FakeStreamResponse(
                status_code=302,
                headers={"Location": "https://codeload.github.com/pallets/click/legacy.tar.gz/" + SHA_A},
            )
        return _FakeStreamResponse(
            status_code=200,
            headers={"Content-Type": "application/gzip"},
            chunks=[b"tar-", b"payload"],
        )

    mock_http_ok = MagicMock()
    mock_http_ok.stream = MagicMock(side_effect=_stream_ok)
    with patch("httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value = mock_http_ok
        data, _ = await gateway.get_bytes(
            gateway_url,
            headers={"Authorization": "Bearer super-secret-token", "X-Custom": "safe"},
            max_bytes=1024,
        )
    assert data == b"tar-payload"
    assert [u for u, _ in recorded_hops] == [
        gateway_url,
        "https://codeload.github.com/pallets/click/legacy.tar.gz/" + SHA_A,
    ]
    # 6. Authorization MUST NEVER be sent on initial request or redirect hop
    for _, hdrs in recorded_hops:
        assert all(k.lower() != "authorization" for k in hdrs)
        assert hdrs.get("X-Custom") == "safe"

    # 2, 3, 4. Arbitrary external domains, non-HTTPS, localhost, private IP, link-local / metadata IP FORBIDDEN
    forbidden_targets = [
        "https://evil.example.com/payload.tar.gz",
        "http://codeload.github.com/downgrade.tar.gz",
        "https://localhost/internal",
        "https://meta.localhost/secret",
        "https://127.0.0.1/admin",
        "https://10.0.0.5/internal",
        "https://192.168.1.10/router",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/loopback",
    ]
    for bad_target in forbidden_targets:
        hop_seen: list[str] = []

        def _stream_bad(method: str, url: str, params=None, headers=None, target=bad_target):
            hop_seen.append(url)
            return _FakeStreamResponse(status_code=302, headers={"Location": target})

        mock_http_bad = MagicMock()
        mock_http_bad.stream = MagicMock(side_effect=_stream_bad)
        with patch("httpx.AsyncClient") as mock_cls:
            mock_cls.return_value.__aenter__.return_value = mock_http_bad
            with pytest.raises(SpritesGatewayError) as exc:
                await gateway.get_bytes(gateway_url, max_bytes=1024)
            assert exc.value.status_code == 403
        # Ensure we aborted BEFORE contacting the forbidden redirect URL
        assert hop_seen == [gateway_url]

    # 5a. Intermediate disallowed hop inside redirect chain (codeload -> 127.0.0.1) BLOCKED
    chain_hops: list[str] = []

    def _stream_chain_bad(method: str, url: str, params=None, headers=None):
        chain_hops.append(url)
        if len(chain_hops) == 1:
            return _FakeStreamResponse(status_code=302, headers={"Location": "https://codeload.github.com/step1"})
        return _FakeStreamResponse(status_code=302, headers={"Location": "https://127.0.0.1/ssrf"})

    mock_http_chain = MagicMock()
    mock_http_chain.stream = MagicMock(side_effect=_stream_chain_bad)
    with patch("httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value = mock_http_chain
        with pytest.raises(SpritesGatewayError) as exc_chain:
            await gateway.get_bytes(gateway_url, max_bytes=1024)
        assert exc_chain.value.status_code == 403
    assert chain_hops == [gateway_url, "https://codeload.github.com/step1"]

    # 5b. Redirect chain exceeding max_redirects limit FORBIDDEN
    def _stream_loop(method: str, url: str, params=None, headers=None):
        return _FakeStreamResponse(
            status_code=302,
            headers={"Location": "https://codeload.github.com/loop"},
        )

    mock_http_loop = MagicMock()
    mock_http_loop.stream = MagicMock(side_effect=_stream_loop)
    with patch("httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value = mock_http_loop
        with pytest.raises(SpritesGatewayError) as exc_loop:
            await gateway.get_bytes(gateway_url, max_bytes=1024, max_redirects=3)
        assert exc_loop.value.status_code == 310

    # Streaming max_bytes cap enforced across redirect target too
    def _stream_too_big(method: str, url: str, params=None, headers=None):
        if url == gateway_url:
            return _FakeStreamResponse(status_code=302, headers={"Location": "https://codeload.github.com/big.tgz"})
        return _FakeStreamResponse(status_code=200, chunks=[b"x" * 20, b"y" * 20])

    mock_http_big = MagicMock()
    mock_http_big.stream = MagicMock(side_effect=_stream_too_big)
    with patch("httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value = mock_http_big
        with pytest.raises(SpritesGatewayError) as exc_big:
            await gateway.get_bytes(gateway_url, max_bytes=25)
        assert exc_big.value.status_code == 413


# =============================================================================
# 6. STAGE D6.3.2 FINAL SECURITY HARDENING TESTS (MEDIUM-01, MEDIUM-02)
# =============================================================================


@pytest.mark.parametrize(
    "bad_stripped_entry",
    [
        "../../outside/.env",
        "./.env",
        "a/../.env",
        "C:/secrets/.env",
        "a//.env",
    ],
)
def test_d6_3_2_medium01_rejects_noncanonical_and_traversal_stripped_entries(
    bad_stripped_entry: str,
) -> None:
    files = {"src/app.py": b"x = 1\n"}
    modes = {"src/app.py": "100644"}
    bad_manifest = build_snapshot_manifest(
        repo="pallets/click",
        commit_sha=SHA_A,
        files=files,
        file_modes=modes,
        stripped_entries=(bad_stripped_entry,),
    )
    assert verify_snapshot_manifest(bad_manifest, files) is False


def test_d6_3_2_medium01_accepts_valid_canonical_stripped_entries() -> None:
    files = {"src/app.py": b"x = 1\n"}
    modes = {"src/app.py": "100644"}
    valid_stripped = (".env", ".git/config", "config/.env")
    manifest = build_snapshot_manifest(
        repo="pallets/click",
        commit_sha=SHA_A,
        files=files,
        file_modes=modes,
        stripped_entries=valid_stripped,
    )
    assert verify_snapshot_manifest(
        manifest,
        files,
        expected_repo="pallets/click",
        expected_commit_sha=SHA_A,
        expected_stripped_entries=valid_stripped,
    ) is True
    assert verify_snapshot_manifest(
        manifest,
        files,
        expected_stripped_entries=(".env", ".git/config"),
    ) is False


@pytest.mark.asyncio
async def test_d6_3_2_medium02_strict_https_port_443_and_trusted_initial_host() -> None:
    gateway = SpritesGatewayClient(timeout_seconds=5.0)
    trusted_url = "https://api.sprites.dev/v1/gateway/github/demo/repos/pallets/click/tarball/" + SHA_A
    trusted_url_443 = (
        "https://api.sprites.dev:443/v1/gateway/github/demo/repos/pallets/click/tarball/" + SHA_A
    )

    # 1. HTTPS codeload port 443 ALLOWED; 2. HTTPS codeload without explicit port ALLOWED;
    # 7. gateway -> codeload chain works; 8. Authorization stripped across all hops
    for initial, redirect_target in [
        (trusted_url, "https://codeload.github.com:443/pallets/click/tar.gz/" + SHA_A),
        (trusted_url_443, "https://codeload.github.com/pallets/click/tar.gz/" + SHA_A),
    ]:
        hops: list[tuple[str, dict[str, str]]] = []

        def _stream_ok(method: str, url: str, params=None, headers=None, init=initial, redir=redirect_target):
            hops.append((url, dict(headers or {})))
            if url == init:
                return _FakeStreamResponse(status_code=302, headers={"Location": redir})
            return _FakeStreamResponse(status_code=200, chunks=[b"ok-bytes"])

        mock_http = MagicMock()
        mock_http.stream = MagicMock(side_effect=_stream_ok)
        with patch("httpx.AsyncClient") as mock_cls:
            mock_cls.return_value.__aenter__.return_value = mock_http
            body, _ = await gateway.get_bytes(
                initial,
                headers={"Authorization": "Bearer secret-jwt"},
                max_bytes=1024,
            )
        assert body == b"ok-bytes"
        assert [u for u, _ in hops] == [initial, redirect_target]
        for _, hdrs in hops:
            assert all(k.lower() != "authorization" for k in hdrs)

    # 3. codeload port 8443 FORBIDDEN
    def _stream_8443(method: str, url: str, params=None, headers=None):
        return _FakeStreamResponse(
            status_code=302,
            headers={"Location": "https://codeload.github.com:8443/pallets/click/tar.gz/" + SHA_A},
        )

    mock_http_8443 = MagicMock()
    mock_http_8443.stream = MagicMock(side_effect=_stream_8443)
    with patch("httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value = mock_http_8443
        with pytest.raises(SpritesGatewayError) as exc_8443:
            await gateway.get_bytes(trusted_url, max_bytes=1024)
        assert exc_8443.value.status_code == 403

    # 4 & 5. Non-443 gateway port (8080) and untrusted initial URL FORBIDDEN before HTTP call
    bad_initial_urls = [
        "https://api.sprites.dev:8080/v1/gateway/github/demo/tarball/" + SHA_A,
        "http://api.sprites.dev/v1/gateway/github/demo/tarball/" + SHA_A,
        "https://evil.example/v1/gateway/github/demo/tarball/" + SHA_A,
        "https://evil.example.com:443/tarball/" + SHA_A,
    ]
    for bad_init in bad_initial_urls:
        with patch("httpx.AsyncClient") as mock_cls:
            with pytest.raises(SpritesGatewayError) as exc_init:
                await gateway.get_bytes(bad_init, max_bytes=1024)
            assert exc_init.value.status_code == 403
            mock_cls.assert_not_called()

    # 6. Caller cannot expand allowlist with arbitrary external domain
    with pytest.raises(SpritesGatewayError) as exc_expand_helper:
        validate_redirect_target_url(
            "https://evil.example.com/payload.tar.gz",
            base_url=trusted_url,
            allowed_hosts=frozenset({"evil.example.com"}),
        )
    assert exc_expand_helper.value.status_code == 403

    with patch("httpx.AsyncClient") as mock_cls:
        with pytest.raises(SpritesGatewayError) as exc_expand_client:
            await gateway.get_bytes(
                trusted_url,
                allowed_redirect_hosts=frozenset({"evil.example.com"}),
                max_bytes=1024,
            )
        assert exc_expand_client.value.status_code == 403
        mock_cls.assert_not_called()


# =============================================================================
# 7. STAGE D6.3.3 LOW SECURITY FIX: EMPTY / SPOOFED USERINFO REJECTION
# =============================================================================


@pytest.mark.asyncio
async def test_d6_3_3_rejects_empty_and_nonempty_userinfo_before_http_connection() -> None:
    gateway = SpritesGatewayClient(timeout_seconds=5.0)

    bad_userinfo_urls = [
        "https://@api.sprites.dev/path",
        "https://api.sprites.dev:@api.sprites.dev/path",
        "https://:@api.sprites.dev/path",
        "https://user:pass@api.sprites.dev/path",
        "https://user@api.sprites.dev:443/path",
    ]
    for bad_url in bad_userinfo_urls:
        with patch("httpx.AsyncClient") as mock_cls:
            with pytest.raises(SpritesGatewayError) as exc:
                await gateway.get_bytes(bad_url, max_bytes=1024)
            assert exc.value.status_code == 403
            mock_cls.assert_not_called()

    # Also verify empty/spoofed userinfo in redirect Location is rejected before contacting redirect target
    trusted_url = "https://api.sprites.dev/v1/gateway/github/demo/repos/pallets/click/tarball/" + SHA_A
    for bad_redirect in (
        "https://@codeload.github.com/pallets/click",
        "https://codeload.github.com:@codeload.github.com/pallets/click",
        "https://user:pass@codeload.github.com/pallets/click",
    ):
        hops: list[str] = []

        def _stream_bad_redir(method: str, url: str, params=None, headers=None, redir=bad_redirect):
            hops.append(url)
            return _FakeStreamResponse(status_code=302, headers={"Location": redir})

        mock_http = MagicMock()
        mock_http.stream = MagicMock(side_effect=_stream_bad_redir)
        with patch("httpx.AsyncClient") as mock_cls:
            mock_cls.return_value.__aenter__.return_value = mock_http
            with pytest.raises(SpritesGatewayError) as exc_redir:
                await gateway.get_bytes(trusted_url, max_bytes=1024)
            assert exc_redir.value.status_code == 403
        assert hops == [trusted_url]

    # Valid gateway URLs without userinfo (default port & explicit :443) remain allowed
    for allowed_url in ("https://api.sprites.dev/path", "https://api.sprites.dev:443/path"):
        def _stream_allowed(method: str, url: str, params=None, headers=None):
            return _FakeStreamResponse(status_code=200, chunks=[b"clean-tarball"])

        mock_http_ok = MagicMock()
        mock_http_ok.stream = MagicMock(side_effect=_stream_allowed)
        with patch("httpx.AsyncClient") as mock_cls:
            mock_cls.return_value.__aenter__.return_value = mock_http_ok
            body, _ = await gateway.get_bytes(allowed_url, max_bytes=1024)
        assert body == b"clean-tarball"
