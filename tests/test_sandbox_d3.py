"""Unit tests for Stage D Phase D3 (lifecycle fail-closed, watchdog timeout, orphan sweeper)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from repomind.memory.store import MemoryStore
from repomind.sandbox.client import MockSpritesClient, SpritesClientError
from repomind.sandbox.lifecycle import SandboxLifecycleManager
from repomind.sandbox.models import (
    SandboxJobRequest,
    SandboxLimits,
    SanitizedArchive,
    ToolExecutionResult,
    WorkerState,
)
from repomind.sandbox.watchdog import OrphanSweeper
from repomind.tools.models import ToolPlan


def _make_request(job_id: str = "job00001", timeout: int = 5) -> SandboxJobRequest:
    return SandboxJobRequest(
        job_id=job_id,
        repo="owner/repo",
        commit_sha="a" * 40,
        tool_plan=ToolPlan(repo="owner/repo", branch="main", detected_profile="python", analysis_task="full_audit"),
        limits=SandboxLimits(job_timeout_seconds=timeout, orphan_ttl_seconds=600),
    )


def _make_archive() -> SanitizedArchive:
    return SanitizedArchive(
        repo="owner/repo",
        commit_sha="a" * 40,
        files={"app.py": b"print('hello')\n"},
        compressed_bytes=50,
        extracted_bytes=15,
    )


@pytest.mark.asyncio
async def test_lifecycle_happy_path_strict_order_and_cleanup(tmp_path) -> None:
    client = MockSpritesClient()
    store = MemoryStore(db_path=str(tmp_path / "db.sqlite"))
    mgr = SandboxLifecycleManager(client=client, store=store)

    async def _exec(sprite_name: str, req: SandboxJobRequest) -> list[ToolExecutionResult]:
        return [ToolExecutionResult(tool_id="python.ruff", command=["ruff"], exit_code=0, status="PASSED", duration_ms=10, stdout="[]", stderr="")]

    res = await mgr.run_job(request=_make_request(), archive=_make_archive(), executor_fn=_exec)
    assert res.overall_status == "COMPLETED"
    assert res.policy_verified is True
    assert res.worker_destroyed is True
    assert "repomind-worker-job00001" not in client.sprites
    assert client.call_log[0] == "create_sprite:repomind-worker-job00001"
    assert client.call_log[1] == "set_network_policy:repomind-worker-job00001"
    assert client.call_log[2] == "get_network_policy:repomind-worker-job00001"
    assert client.call_log[3].startswith("write_file:repomind-worker-job00001:")
    assert client.call_log[-1] == "destroy_sprite:repomind-worker-job00001"


@pytest.mark.asyncio
async def test_lifecycle_aborts_before_transfer_on_policy_set_or_verify_failure(tmp_path) -> None:
    # 1) set_network_policy fails
    client = MockSpritesClient()
    client.fail_on_set_policy = SpritesClientError("policy API down")
    store = MemoryStore(db_path=str(tmp_path / "db1.sqlite"))
    mgr = SandboxLifecycleManager(client=client, store=store)

    called_exec = False

    async def _exec(sprite_name: str, req: SandboxJobRequest) -> list[ToolExecutionResult]:
        nonlocal called_exec
        called_exec = True
        return []

    res = await mgr.run_job(request=_make_request(), archive=_make_archive(), executor_fn=_exec)
    assert res.overall_status == "POLICY_ABORTED"
    assert res.policy_verified is False
    assert res.worker_destroyed is True
    assert called_exec is False
    assert not any(c.startswith("write_file:") for c in client.call_log)
    assert "repomind-worker-job00001" not in client.sprites

    # 2) get_network_policy returns open policy (mismatch)
    client2 = MockSpritesClient()
    client2.corrupt_verified_policy = [{"domain": "*", "action": "allow"}]
    store2 = MemoryStore(db_path=str(tmp_path / "db2.sqlite"))
    mgr2 = SandboxLifecycleManager(client=client2, store=store2)

    res2 = await mgr2.run_job(request=_make_request(), archive=_make_archive(), executor_fn=_exec)
    assert res2.overall_status == "POLICY_ABORTED"
    assert res2.policy_verified is False
    assert res2.worker_destroyed is True
    assert not any(c.startswith("write_file:") for c in client2.call_log)


@pytest.mark.asyncio
async def test_lifecycle_timeout_and_connection_drop_always_destroy_worker(tmp_path) -> None:
    # 1) Hard timeout triggers destroy
    client = MockSpritesClient()
    store = MemoryStore(db_path=str(tmp_path / "db_to.sqlite"))
    mgr = SandboxLifecycleManager(client=client, store=store)

    async def _hang(sprite_name: str, req: SandboxJobRequest) -> list[ToolExecutionResult]:
        await asyncio.sleep(2.0)
        return []

    res = await mgr.run_job(request=_make_request(timeout=0.05), archive=_make_archive(), executor_fn=_hang)
    assert res.overall_status == "TIMED_OUT"
    assert res.worker_destroyed is True
    assert "repomind-worker-job00001" not in client.sprites

    # 2) Connection drop during execution still destroys worker
    client2 = MockSpritesClient()
    store2 = MemoryStore(db_path=str(tmp_path / "db_err.sqlite"))
    mgr2 = SandboxLifecycleManager(client=client2, store=store2)

    async def _drop(sprite_name: str, req: SandboxJobRequest) -> list[ToolExecutionResult]:
        raise ConnectionError("Control Plane socket lost")

    res2 = await mgr2.run_job(request=_make_request(), archive=_make_archive(), executor_fn=_drop)
    assert res2.overall_status == "FAILED"
    assert res2.worker_destroyed is True
    assert "repomind-worker-job00001" not in client2.sprites


@pytest.mark.asyncio
async def test_concurrency_lock_blocks_parallel_jobs_across_processes(tmp_path) -> None:
    db_path = str(tmp_path / "shared.sqlite")
    client = MockSpritesClient()
    store1 = MemoryStore(db_path=db_path)
    store2 = MemoryStore(db_path=db_path)
    mgr1 = SandboxLifecycleManager(client=client, store=store1)
    mgr2 = SandboxLifecycleManager(client=client, store=store2)

    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_exec(sprite_name: str, req: SandboxJobRequest) -> list[ToolExecutionResult]:
        started.set()
        await release.wait()
        return []

    task1 = asyncio.create_task(mgr1.run_job(request=_make_request("job00001"), archive=_make_archive(), executor_fn=_slow_exec))
    await started.wait()

    # Second concurrent job must be rejected with LOCK_CONTENTION
    res2 = await mgr2.run_job(request=_make_request("job00002"), archive=_make_archive(), executor_fn=_slow_exec)
    assert res2.overall_status == "LOCK_CONTENTION"
    assert "repomind-worker-job00002" not in client.sprites

    release.set()
    res1 = await task1
    assert res1.overall_status == "COMPLETED"


@pytest.mark.asyncio
async def test_orphan_sweeper_and_restart_recovery_never_touch_other_sprites(tmp_path) -> None:
    client = MockSpritesClient()
    now = datetime.now(UTC)
    client.seed_sprite("cs2-intelligence-agent", (now - timedelta(hours=5)).isoformat())
    client.seed_sprite("other-unrelated-sprite", (now - timedelta(hours=5)).isoformat())
    client.seed_sprite("repomind-worker-stale01", (now - timedelta(minutes=20)).isoformat())
    client.seed_sprite("repomind-worker-fresh01", (now - timedelta(seconds=10)).isoformat())

    sweeper = OrphanSweeper(client, SandboxLimits(orphan_ttl_seconds=600))
    destroyed = await sweeper.sweep_orphans(active_sprite_names=set(), now=now)
    assert destroyed == ["repomind-worker-stale01"]
    assert "cs2-intelligence-agent" in client.sprites
    assert "other-unrelated-sprite" in client.sprites
    assert "repomind-worker-fresh01" in client.sprites

    # Restart recovery marks stuck DB jobs and cleans up all inactive workers
    store = MemoryStore(db_path=str(tmp_path / "rec.sqlite"))
    store.save_sandbox_job(
        job_id="stale01",
        sprite_name="repomind-worker-stale01",
        repo="owner/repo",
        commit_sha="a" * 40,
        state=WorkerState.EXECUTING.value,
        created_at=(now - timedelta(minutes=20)).isoformat(),
    )
    mgr = SandboxLifecycleManager(client=client, store=store, sweeper=sweeper)
    stuck, swept = await mgr.recover_after_restart()
    assert len(stuck) == 1
    assert "repomind-worker-fresh01" in swept
    assert "cs2-intelligence-agent" in client.sprites
