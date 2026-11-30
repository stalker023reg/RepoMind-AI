"""Tests for D5.3.1 Remediation: writable paths, PATH export, shared deadline, and all failure modes."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from repomind.memory.store import MemoryStore
from repomind.sandbox.client import MockSpritesClient, SpritesClientError
from repomind.sandbox.executor import SandboxToolExecutor
from repomind.sandbox.lifecycle import SandboxLifecycleManager
from repomind.sandbox.models import (
    WORKER_TOOLS_BIN,
    WORKER_TOOLS_VENV,
    WORKER_WHEELS_DIR,
    SandboxJobRequest,
    SandboxLimits,
    SanitizedArchive,
)
from repomind.sandbox.watchdog import OrphanSweeper
from repomind.sandbox.wheels import WheelBundleManager, WheelVerificationError
from repomind.tools.catalog import ToolCatalog
from repomind.tools.models import (
    InstallationSpec,
    PlannedToolEntry,
    ResourceRequirements,
    ToolAvailability,
    ToolPlan,
)


def _dummy_bundle(tmp_path: Path):
    wheel_bytes = b"wheel-bytes"
    sha = hashlib.sha256(wheel_bytes).hexdigest()
    lock = tmp_path / "req.lock"
    lock.write_text(f"ruff==0.17.6 --hash=sha256:{sha}\n", encoding="utf-8")
    wdir = tmp_path / "wheels"
    wdir.mkdir(exist_ok=True)
    (wdir / "ruff-0.17.6-py3-none-any.whl").write_bytes(wheel_bytes)
    return WheelBundleManager().verify_local_wheels(wheel_dir=wdir, lock_path=lock), wdir, lock


def _req(job_id: str = "d5310001", **limit_kwargs) -> SandboxJobRequest:
    return SandboxJobRequest(
        job_id=job_id,
        repo="owner/repo",
        commit_sha="a" * 40,
        tool_plan=ToolPlan(repo="owner/repo", branch="main", detected_profile="python", analysis_task="full_audit"),
        limits=SandboxLimits(**limit_kwargs),
    )


def _archive() -> SanitizedArchive:
    return SanitizedArchive(
        repo="owner/repo",
        commit_sha="a" * 40,
        files={"app.py": b"print(1)\n"},
        compressed_bytes=20,
        extracted_bytes=9,
    )


@pytest.mark.asyncio
async def test_writable_sprite_paths_and_executor_path_export(tmp_path: Path) -> None:
    assert WORKER_WHEELS_DIR == "/home/sprite/.repomind-wheels"
    assert WORKER_TOOLS_VENV == "/home/sprite/.repomind-tools"
    assert WORKER_TOOLS_BIN == "/home/sprite/.repomind-tools/bin"

    install_cmd = WheelBundleManager.build_offline_install_command()
    assert "/opt/" not in install_cmd[2]
    assert "/home/sprite/.repomind-tools" in install_cmd[2]
    assert "/home/sprite/.repomind-wheels" in install_cmd[2]

    verify_cmd = WheelBundleManager.build_offline_verify_command()
    assert "/home/sprite/.repomind-tools/bin/ruff --version" in verify_cmd[2]

    bundle, _, _ = _dummy_bundle(tmp_path)
    client = MockSpritesClient()
    await client.create_sprite("repomind-worker-path001")
    await WheelBundleManager().upload_verified_wheels(
        client=client, sprite_name="repomind-worker-path001", bundle=bundle, policy_verified=True
    )
    assert "/home/sprite/.repomind-wheels/requirements-worker.lock" in client.sprites["repomind-worker-path001"].files
    assert "/home/sprite/.repomind-wheels/ruff-0.17.6-py3-none-any.whl" in client.sprites["repomind-worker-path001"].files

    dummy_avail = ToolAvailability("x", "NOT_AVAILABLE", False, False, None, True, "linux")
    dummy_inst = InstallationSpec("pip", "x", None, "https://example.com")
    plan = ToolPlan(
        repo="owner/repo",
        branch="main",
        detected_profile="python",
        analysis_task="full_audit",
        selected_tools=[
            PlannedToolEntry("python.ruff", "Ruff", "linter", 20, 40, [], dummy_avail, True, "PLAN", "BUDGETED", False, dummy_inst, ["ruff"], "json", ResourceRequirements(128, 35, False, "ESTIMATED")),
        ],
    )
    req = SandboxJobRequest(job_id="path001", repo="owner/repo", commit_sha="a" * 40, tool_plan=plan)
    await SandboxToolExecutor(client=client, catalog=ToolCatalog()).execute_plan(
        sprite_name="repomind-worker-path001", request=req
    )
    cmd_log = [c for c in client.call_log if c.startswith("run_command:")][-1]
    assert "export PATH=/home/sprite/.repomind-tools/bin:$PATH" in cmd_log


@pytest.mark.asyncio
async def test_failure_modes_upload_hash_install_verify_timeout_destroy_ambiguous_orphan(tmp_path: Path) -> None:
    bundle, wdir, lock = _dummy_bundle(tmp_path)

    async def _noop_exec(sprite_name: str, r: SandboxJobRequest):
        return []

    # 1. Hash mismatch aborts before any sprite creation
    (wdir / "ruff-0.17.6-py3-none-any.whl").write_bytes(b"corrupted")
    with pytest.raises(WheelVerificationError, match="SHA-256 mismatch"):
        WheelBundleManager().verify_local_wheels(wheel_dir=wdir, lock_path=lock)

    # 2. Upload failure -> TRANSFER_ABORTED + worker destroyed
    c_up = MockSpritesClient()
    c_up.fail_on_write = SpritesClientError("fs write 503")
    mgr_up = SandboxLifecycleManager(client=c_up, store=MemoryStore(db_path=str(tmp_path / "up.sqlite")))
    res_up = await mgr_up.run_job(request=_req("upfail01"), archive=_archive(), executor_fn=_noop_exec, wheel_bundle=bundle)
    assert res_up.overall_status == "TRANSFER_ABORTED"
    assert res_up.worker_destroyed is True
    assert "repomind-worker-upfail01" not in c_up.sprites

    # 3. Offline install failure -> FAILED + worker destroyed
    c_inst = MockSpritesClient()
    c_inst.command_outputs["pip install"] = (1, "", "hash mismatch in pip")
    mgr_inst = SandboxLifecycleManager(client=c_inst, store=MemoryStore(db_path=str(tmp_path / "inst.sqlite")))
    res_inst = await mgr_inst.run_job(request=_req("instfail"), archive=_archive(), executor_fn=_noop_exec, wheel_bundle=bundle)
    assert res_inst.overall_status == "FAILED"
    assert res_inst.worker_destroyed is True
    assert "repomind-worker-instfail" not in c_inst.sprites

    # 4. Tool verification failure -> FAILED + executor_fn never called + worker destroyed
    c_ver = MockSpritesClient()
    c_ver.command_outputs["ruff --version"] = (127, "", "ruff: not found")
    exec_called = False

    async def _marked_exec(sprite_name: str, r: SandboxJobRequest):
        nonlocal exec_called
        exec_called = True
        return []

    mgr_ver = SandboxLifecycleManager(client=c_ver, store=MemoryStore(db_path=str(tmp_path / "ver.sqlite")))
    res_ver = await mgr_ver.run_job(request=_req("verfail1"), archive=_archive(), executor_fn=_marked_exec, wheel_bundle=bundle)
    assert res_ver.overall_status == "FAILED"
    assert exec_called is False
    assert res_ver.worker_destroyed is True

    # 5. Shared overall job timeout during install -> TIMED_OUT + bounded cleanup destroys worker
    c_to = MockSpritesClient()
    c_to.command_delay_seconds = 1.5
    mgr_to = SandboxLifecycleManager(client=c_to, store=MemoryStore(db_path=str(tmp_path / "to.sqlite")))
    res_to = await mgr_to.run_job(
        request=_req("tofail01", job_timeout_seconds=1, install_timeout_seconds=1, cleanup_timeout_seconds=5),
        archive=_archive(),
        executor_fn=_noop_exec,
        wheel_bundle=bundle,
    )
    assert res_to.overall_status == "TIMED_OUT"
    assert res_to.worker_destroyed is True
    assert "repomind-worker-tofail01" not in c_to.sprites

    # 6. Destroy failure -> worker_destroyed=False, error recorded, lock released
    c_del = MockSpritesClient()
    c_del.fail_on_destroy = SpritesClientError("delete 500")
    store_del = MemoryStore(db_path=str(tmp_path / "del.sqlite"))
    mgr_del = SandboxLifecycleManager(client=c_del, store=store_del)
    res_del = await mgr_del.run_job(request=_req("delfail1"), archive=_archive(), executor_fn=_noop_exec)
    assert res_del.worker_destroyed is False
    assert any("cleanup error" in e.lower() for e in res_del.errors)
    assert store_del.acquire_worker_lock("next-proc", ttl_seconds=60.0) is True
    store_del.release_worker_lock("next-proc")

    # 7. Ambiguous create_sprite -> NO second sprite created, best-effort destroy attempted
    c_amb = MockSpritesClient()
    c_amb.fail_on_create = TimeoutError("ambiguous create timeout")
    mgr_amb = SandboxLifecycleManager(client=c_amb, store=MemoryStore(db_path=str(tmp_path / "amb.sqlite")))
    res_amb = await mgr_amb.run_job(request=_req("ambig001"), archive=_archive(), executor_fn=_noop_exec)
    assert res_amb.overall_status == "TIMED_OUT"
    assert [c for c in c_amb.call_log if c.startswith("create_sprite:")] == ["create_sprite:repomind-worker-ambig001"]
    assert "destroy_sprite:repomind-worker-ambig001" in c_amb.call_log

    # 8. OrphanSweeper recovery never touches cs2-intelligence-agent
    c_orp = MockSpritesClient()
    now = datetime.now(UTC)
    c_orp.seed_sprite("cs2-intelligence-agent", (now - timedelta(hours=2)).isoformat())
    c_orp.seed_sprite("repomind-worker-orphan01", (now - timedelta(minutes=20)).isoformat())
    swept = await OrphanSweeper(c_orp, SandboxLimits(orphan_ttl_seconds=600)).sweep_orphans(now=now)
    assert swept == ["repomind-worker-orphan01"]
    assert "cs2-intelligence-agent" in c_orp.sprites
