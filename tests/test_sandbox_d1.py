"""Unit tests for Stage D Phase D1 (models, client adapter, config, SQLite migration)."""

from __future__ import annotations

import pytest

from repomind.core.config import RepoMindSettings
from repomind.memory.store import MemoryStore
from repomind.sandbox.client import MockSpritesClient, SpritesPyAdapter
from repomind.sandbox.models import SandboxJobRequest, SandboxLimits, WorkerState
from repomind.tools.models import ToolPlan


def _dummy_plan() -> ToolPlan:
    return ToolPlan(
        repo="owner/repo",
        branch="main",
        detected_profile="python",
        analysis_task="full_audit",
    )


def test_sandbox_job_request_validation_and_naming() -> None:
    req = SandboxJobRequest(
        job_id="job12345",
        repo="owner/repo",
        commit_sha="a" * 40,
        tool_plan=_dummy_plan(),
    )
    assert req.sprite_name() == "repomind-worker-job12345"
    req.validate()

    bad_sha = SandboxJobRequest(
        job_id="job12345",
        repo="owner/repo",
        commit_sha="main",
        tool_plan=_dummy_plan(),
    )
    with pytest.raises(ValueError, match="40-hex SHA"):
        bad_sha.validate()

    bad_concurrency = SandboxJobRequest(
        job_id="job12345",
        repo="owner/repo",
        commit_sha="a" * 40,
        tool_plan=_dummy_plan(),
        limits=SandboxLimits(max_concurrent_workers=2),
    )
    with pytest.raises(ValueError, match="max_concurrent_workers == 1"):
        bad_concurrency.validate()


def test_sprites_py_adapter_requires_control_plane_token() -> None:
    with pytest.raises(ValueError, match="SPRITES_API_TOKEN"):
        SpritesPyAdapter(token="")
    adapter = SpritesPyAdapter(token="test-token-only-in-memory")
    assert adapter is not None


def test_config_defaults_preserve_safety() -> None:
    cfg = RepoMindSettings(_env_file=None)
    assert cfg.sandbox_available is False
    assert cfg.sandbox_max_concurrent_workers == 1
    assert cfg.sandbox_max_stdout_bytes == 256 * 1024
    assert cfg.sandbox_max_stderr_bytes == 128 * 1024
    assert cfg.sandbox_max_result_json_bytes == 2 * 1024 * 1024


def test_sqlite_sandbox_jobs_recovery_and_cross_process_lock(tmp_path) -> None:
    db_path = str(tmp_path / "test_memory.db")
    store_a = MemoryStore(db_path=db_path)
    store_b = MemoryStore(db_path=db_path)

    # Cross-process lock via two independent MemoryStore instances
    assert store_a.acquire_worker_lock("proc-a", ttl_seconds=60.0, now_ts=1000.0) is True
    assert store_b.acquire_worker_lock("proc-b", ttl_seconds=60.0, now_ts=1005.0) is False

    # Expired lock is automatically reclaimed
    assert store_b.acquire_worker_lock("proc-b", ttl_seconds=60.0, now_ts=1061.0) is True
    store_b.release_worker_lock("proc-b")
    assert store_a.acquire_worker_lock("proc-a", ttl_seconds=60.0, now_ts=1062.0) is True
    store_a.release_worker_lock("proc-a")

    # Stuck RUNNING job recovery after Control Plane restart
    store_a.save_sandbox_job(
        job_id="stuck001",
        sprite_name="repomind-worker-stuck001",
        repo="owner/repo",
        commit_sha="b" * 40,
        state=WorkerState.EXECUTING.value,
        created_at="2026-11-26T10:00:00Z",
    )
    incomplete = store_b.list_incomplete_sandbox_jobs()
    assert len(incomplete) == 1
    assert incomplete[0]["job_id"] == "stuck001"

    recovered = store_b.recover_stuck_sandbox_jobs("2026-11-26T10:05:00Z")
    assert len(recovered) == 1
    job = store_b.get_sandbox_job("stuck001")
    assert job is not None
    assert job["state"] == WorkerState.FAILED.value
    assert job["overall_status"] == "RECOVERED_AFTER_RESTART"


@pytest.mark.asyncio
async def test_mock_sprites_client_crud_and_policy() -> None:
    client = MockSpritesClient()
    client.seed_sprite("cs2-intelligence-agent", "2026-11-26T00:00:00Z")
    await client.create_sprite("repomind-worker-abc12345")
    await client.set_network_policy("repomind-worker-abc12345", [{"domain": "*", "action": "deny"}])
    policy = await client.get_network_policy("repomind-worker-abc12345")
    assert policy == [{"domain": "*", "action": "deny"}]
    workers = await client.list_sprites(prefix="repomind-worker-")
    assert [w["name"] for w in workers] == ["repomind-worker-abc12345"]
    await client.destroy_sprite("repomind-worker-abc12345")
    assert "cs2-intelligence-agent" in client.sprites
