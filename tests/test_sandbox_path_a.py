"""Local unit tests for D5.3 Path A (SHA-256 wheel verification, offline install, max_sprites=1, cleanup)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from repomind.memory.store import MemoryStore
from repomind.sandbox.client import MockSpritesClient
from repomind.sandbox.lifecycle import SandboxLifecycleManager
from repomind.sandbox.models import SandboxJobRequest, SanitizedArchive, ToolExecutionResult
from repomind.sandbox.transfer import TransferSecurityError
from repomind.sandbox.wheels import (
    WheelBundleManager,
    WheelVerificationError,
    parse_lockfile,
)
from repomind.tools.models import ToolPlan


def test_real_lockfile_has_19_valid_sha256_entries() -> None:
    lock_path = Path("scripts/requirements-worker.lock")
    entries = parse_lockfile(lock_path)
    assert len(entries) == 19
    names = {e.normalized_name for e in entries}
    assert {"ruff", "bandit", "mypy", "pytest"}.issubset(names)
    for e in entries:
        assert len(e.sha256) == 64


def test_wheel_bundle_verification_passes_and_rejects_tampered_missing_extra_or_oversized(tmp_path: Path) -> None:
    wheel_a = b"wheel-alpha-bytes"
    wheel_b = b"wheel-beta-bytes"
    sha_a = hashlib.sha256(wheel_a).hexdigest()
    sha_b = hashlib.sha256(wheel_b).hexdigest()

    lock = tmp_path / "req.lock"
    lock.write_text(
        f"alpha==1.0.0 --hash=sha256:{sha_a}\nbeta==2.1.0 --hash=sha256:{sha_b}\n",
        encoding="utf-8",
    )
    wdir = tmp_path / "wheels"
    wdir.mkdir()
    (wdir / "alpha-1.0.0-py3-none-any.whl").write_bytes(wheel_a)
    (wdir / "beta-2.1.0-py3-none-any.whl").write_bytes(wheel_b)

    mgr = WheelBundleManager()
    bundle = mgr.verify_local_wheels(wheel_dir=wdir, lock_path=lock)
    assert len(bundle.wheels) == 2
    assert bundle.total_bytes == len(wheel_a) + len(wheel_b)

    # Size limit overflow
    with pytest.raises(WheelVerificationError, match="exceeds limit"):
        WheelBundleManager(max_total_bytes=10).verify_local_wheels(wheel_dir=wdir, lock_path=lock)

    # Tampered wheel fails SHA-256 check
    (wdir / "beta-2.1.0-py3-none-any.whl").write_bytes(b"TAMPERED")
    with pytest.raises(WheelVerificationError, match="SHA-256 mismatch"):
        mgr.verify_local_wheels(wheel_dir=wdir, lock_path=lock)
    (wdir / "beta-2.1.0-py3-none-any.whl").write_bytes(wheel_b)

    # Extra untrusted wheel rejected
    (wdir / "evil-0.0.1-py3-none-any.whl").write_bytes(b"evil")
    with pytest.raises(WheelVerificationError, match="Untrusted/unexpected"):
        mgr.verify_local_wheels(wheel_dir=wdir, lock_path=lock)
    (wdir / "evil-0.0.1-py3-none-any.whl").unlink()

    # Missing required wheel rejected
    (wdir / "beta-2.1.0-py3-none-any.whl").unlink()
    with pytest.raises(WheelVerificationError, match="Missing required"):
        mgr.verify_local_wheels(wheel_dir=wdir, lock_path=lock)


def test_offline_install_and_verify_commands() -> None:
    install_cmd = WheelBundleManager.build_offline_install_command()
    assert install_cmd[:2] == ["sh", "-c"]
    assert "--require-hashes" in install_cmd[2]
    assert "--no-index" in install_cmd[2]
    assert "--find-links /home/sprite/.repomind-wheels" in install_cmd[2]

    verify_cmd = WheelBundleManager.build_offline_verify_command()
    for tool in ("ruff --version", "bandit --version", "mypy --version", "pytest --version"):
        assert tool in verify_cmd[2]


@pytest.mark.asyncio
async def test_wheel_upload_blocked_before_deny_all_and_path_a_e2e_mocked(tmp_path: Path) -> None:
    wheel_bytes = b"fake-ruff-wheel"
    sha = hashlib.sha256(wheel_bytes).hexdigest()
    lock = tmp_path / "req.lock"
    lock.write_text(f"ruff==0.17.6 --hash=sha256:{sha}\n", encoding="utf-8")
    wdir = tmp_path / "wheels"
    wdir.mkdir()
    (wdir / "ruff-0.17.6-py3-none-manylinux_2_17_x86_64.whl").write_bytes(wheel_bytes)

    bundle = WheelBundleManager().verify_local_wheels(wheel_dir=wdir, lock_path=lock)

    client = MockSpritesClient()
    await client.create_sprite("repomind-worker-unverif1")
    with pytest.raises(TransferSecurityError, match="deny-all"):
        await WheelBundleManager().upload_verified_wheels(
            client=client,
            sprite_name="repomind-worker-unverif1",
            bundle=bundle,
            policy_verified=False,
        )
    await client.destroy_sprite("repomind-worker-unverif1")

    # Max sprites = 1 pre-flight check aborts when an existing worker exists
    client.seed_sprite("repomind-worker-other01", "2026-11-26T23:00:00Z")
    store = MemoryStore(db_path=str(tmp_path / "patha.sqlite"))
    mgr = SandboxLifecycleManager(client=client, store=store)
    req = SandboxJobRequest(
        job_id="patha001",
        repo="owner/repo",
        commit_sha="a" * 40,
        tool_plan=ToolPlan(repo="owner/repo", branch="main", detected_profile="python", analysis_task="full_audit"),
    )
    archive = SanitizedArchive(repo="owner/repo", commit_sha="a" * 40, files={"a.py": b"x=1\n"}, compressed_bytes=10, extracted_bytes=4)

    async def _exec(sprite_name: str, r: SandboxJobRequest):
        return [ToolExecutionResult("python.ruff", ["ruff"], 0, "PASSED", 5, "[]", "")]

    res_blocked = await mgr.run_job(request=req, archive=archive, executor_fn=_exec, wheel_bundle=bundle, check_existing_workers=True)
    assert res_blocked.overall_status == "MAX_SPRITES_EXCEEDED"
    assert "repomind-worker-patha001" not in client.sprites

    # Remove existing worker -> full Path A E2E succeeds and destroys worker
    await client.destroy_sprite("repomind-worker-other01")
    req_ok = SandboxJobRequest(
        job_id="patha002",
        repo="owner/repo",
        commit_sha="a" * 40,
        tool_plan=ToolPlan(repo="owner/repo", branch="main", detected_profile="python", analysis_task="full_audit"),
    )
    res_ok = await mgr.run_job(request=req_ok, archive=archive, executor_fn=_exec, wheel_bundle=bundle, check_existing_workers=True)
    assert res_ok.overall_status == "COMPLETED"
    assert res_ok.policy_verified is True
    assert res_ok.worker_destroyed is True
    assert "repomind-worker-patha002" not in client.sprites
    assert any("--require-hashes --no-index --find-links /home/sprite/.repomind-wheels" in c for c in client.call_log)
    assert any("ruff --version" in c for c in client.call_log)
