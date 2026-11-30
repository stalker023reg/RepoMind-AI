import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from repomind.memory.store import MemoryStore
from repomind.pipeline.runtime import SpriteWorkerCleanup
from repomind.sandbox.client import MockSpritesClient
from repomind.sandbox.recovery import (
    RemoteExecutionJournal,
    RemoteExecutionRecoveryManager,
    command_fingerprint,
    remote_manifest_path,
    validate_remote_manifest,
)
from repomind.sandbox.watchdog import OrphanSweeper

JOB = "job_20261130_abcdef1234"
WORKER = "repomind-worker-20261130-abcdef1234"
COMMIT = "a" * 40


def make_store(tmp_path):
    return MemoryStore(db_path=str(tmp_path / "repomind.sqlite3"))


def make_execution(
    store, *, state="SUBMITTING", execution_id="exec_aaaaaaaa", metadata=None
):
    store.create_remote_execution(
        execution_id=execution_id,
        job_id=JOB,
        worker_id=WORKER,
        repository_id="owner/repo",
        commit_sha=COMMIT,
        tool_name="python.bandit",
        tool_version="1.8.0",
        command_fingerprint=command_fingerprint(["bandit", "-r", "."]),
        created_at=datetime.now(UTC).isoformat(),
        metadata=metadata or {},
    )
    if state != "CREATED":
        store.transition_remote_execution(
            execution_id, state, occurred_at=datetime.now(UTC).isoformat()
        )
    return store.get_remote_execution(execution_id)


async def make_client():
    client = MockSpritesClient()
    await client.create_sprite(WORKER)
    return client


async def install_manifest(store, client, tmp_path, *, execution_id="exec_aaaaaaaa"):
    row = make_execution(
        store,
        execution_id=execution_id,
        metadata={"expected_artifacts": [{"artifact_name": "scan.json"}]},
    )
    store.transition_remote_execution(
        execution_id,
        "REMOTE_COMPLETED",
        occurred_at=datetime.now(UTC).isoformat(),
        remote_exit_code=0,
    )
    store.transition_remote_execution(
        execution_id, "COLLECTING", occurred_at=datetime.now(UTC).isoformat()
    )
    data = b'{"results": []}\n'
    remote_path = "/workspace/results/scan.json"
    client.sprites[WORKER].files[remote_path] = data
    await RemoteExecutionJournal(store, client).publish_manifest(
        execution=row,
        artifacts=[
            {
                "artifact_name": "scan.json",
                "remote_artifact_path": remote_path,
                "artifact_type": "structured_result",
                "data": data,
                "local_path": str(tmp_path / "artifacts" / JOB / "scan.json"),
            }
        ],
    )
    return row, data


def test_journal_persists_across_reopen_and_rejects_illegal_transition(tmp_path):
    store = make_store(tmp_path)
    row = make_execution(store)
    with pytest.raises(ValueError, match="Illegal remote execution transition"):
        store.transition_remote_execution(
            row["execution_id"], "CLEANED", occurred_at=datetime.now(UTC).isoformat()
        )
    reopened = MemoryStore(db_path=store.db_path)
    assert reopened.get_remote_execution(row["execution_id"])["status"] == "SUBMITTING"
    assert len(reopened.list_remote_executions(worker_id=WORKER)) == 1


@pytest.mark.asyncio
async def test_pre_submission_crash_is_abandoned_and_ambiguous_submission_is_never_retried(
    tmp_path,
):
    store = make_store(tmp_path)
    created = make_execution(store, state="CREATED")
    client = await make_client()
    manager = RemoteExecutionRecoveryManager(
        client=client, store=store, artifact_root=tmp_path / "artifacts"
    )
    await manager.reconcile_incomplete(now=datetime.now(UTC))
    assert store.get_remote_execution(created["execution_id"])["status"] == "FAILED"
    assert not any("run_command:" in line for line in client.call_log)

    ambiguous = make_execution(store, execution_id="exec_bbbbbbbb")
    result = await manager.reconcile_incomplete(now=datetime.now(UTC))
    assert result["unknown"] == 1
    assert store.get_remote_execution(ambiguous["execution_id"])["status"] == "UNKNOWN"
    assert not any("run_command:" in line for line in client.call_log)
    assert WORKER in store.list_recoverable_worker_ids()


@pytest.mark.asyncio
async def test_manifest_artifact_recovery_is_hash_verified_and_restart_safe(tmp_path):
    store = make_store(tmp_path)
    client = await make_client()
    row, expected = await install_manifest(store, client, tmp_path)
    store = MemoryStore(db_path=store.db_path)
    manager = RemoteExecutionRecoveryManager(
        client=client, store=store, artifact_root=tmp_path / "artifacts"
    )
    result = await manager.reconcile_incomplete(now=datetime.now(UTC))
    target = tmp_path / "artifacts" / JOB / "scan.json"
    assert target.read_bytes() == expected
    assert (
        hashlib.sha256(target.read_bytes()).hexdigest()
        == hashlib.sha256(expected).hexdigest()
    )
    assert store.get_remote_execution(row["execution_id"])["status"] == "VERIFIED"
    assert result["executions"][0]["integrity_status"] == "SHA256_VERIFIED"

    # Simulate crash after local publication but before the journal update.
    second = "exec_cccccccc"
    second_row, second_data = await install_manifest(
        store, client, tmp_path, execution_id=second
    )
    second_target = tmp_path / "artifacts" / JOB / "scan.json"
    second_target.parent.mkdir(parents=True, exist_ok=True)
    second_target.write_bytes(second_data)
    # The already verified first target is also byte-identical, so recovery stays idempotent.
    await manager.reconcile_incomplete(now=datetime.now(UTC))
    assert (
        store.get_remote_execution(second_row["execution_id"])["status"] == "VERIFIED"
    )


@pytest.mark.asyncio
async def test_remote_completed_crash_before_manifest_rebuilds_from_journalled_result_paths(
    tmp_path,
):
    store = make_store(tmp_path)
    client = await make_client()
    row = make_execution(
        store,
        metadata={
            "expected_artifacts": [
                {
                    "artifact_name": "bandit.json",
                    "remote_artifact_path": "/workspace/results/bandit.json",
                    "artifact_type": "structured_result",
                    "required": True,
                }
            ]
        },
    )
    store.transition_remote_execution(
        row["execution_id"],
        "REMOTE_COMPLETED",
        occurred_at=datetime.now(UTC).isoformat(),
        remote_exit_code=0,
    )
    client.sprites[WORKER].files["/workspace/results/bandit.json"] = b'{"results":[]}\n'
    manager = RemoteExecutionRecoveryManager(
        client=client, store=store, artifact_root=tmp_path / "artifacts"
    )

    summary = await manager.reconcile_incomplete(now=datetime.now(UTC))

    assert summary["verified"] == 1
    assert store.get_remote_execution(row["execution_id"])["status"] == "VERIFIED"
    assert (
        tmp_path / "artifacts" / JOB / "exec_aaaaaaaa_bandit.json"
    ).read_bytes() == b'{"results":[]}\n'


@pytest.mark.asyncio
async def test_invalid_manifest_or_partial_transfer_never_allows_cleanup(tmp_path):
    store = make_store(tmp_path)
    client = await make_client()
    row, _ = await install_manifest(store, client, tmp_path)
    client.sprites[WORKER].files[remote_manifest_path(row["execution_id"])] = (
        b'{"schema_version":99}'
    )
    manager = RemoteExecutionRecoveryManager(
        client=client, store=store, artifact_root=tmp_path / "artifacts"
    )
    result = await manager.reconcile_incomplete(now=datetime.now(UTC))
    assert result["unknown"] == 1
    assert store.get_remote_execution(row["execution_id"])["status"] == "UNKNOWN"
    cleanup = SpriteWorkerCleanup(client, store)
    assert (
        await cleanup.cleanup_worker(SimpleNamespace(job_id=JOB, worker_name=WORKER))
        is False
    )
    assert WORKER in client.sprites
    assert not any(line.startswith("destroy_sprite:") for line in client.call_log)


@pytest.mark.asyncio
async def test_corrupt_artifact_transfer_stays_incomplete(tmp_path):
    store = make_store(tmp_path)
    client = await make_client()
    row, _ = await install_manifest(store, client, tmp_path)
    client.sprites[WORKER].files["/workspace/results/scan.json"] = b"tampered"
    manager = RemoteExecutionRecoveryManager(
        client=client, store=store, artifact_root=tmp_path / "artifacts"
    )
    result = await manager.reconcile_incomplete(now=datetime.now(UTC))
    assert result["errors"][0]["error_type"] == "ValueError"
    assert store.get_remote_execution(row["execution_id"])["status"] == "UNKNOWN"
    assert WORKER in client.sprites
    manager.max_attempts = 1
    bounded = await manager.reconcile_incomplete(now=datetime.now(UTC))
    assert bounded["expired"] == 1
    assert store.get_remote_execution(row["execution_id"])["status"] == "EXPIRED"
    assert WORKER in store.list_recoverable_worker_ids()


def test_manifest_rejects_path_traversal():
    row = {
        "execution_id": "exec_aaaaaaaa",
        "job_id": JOB,
        "worker_id": WORKER,
        "repository_id": "owner/repo",
        "commit_sha": COMMIT,
        "tool_name": "python.bandit",
    }
    payload = {
        "schema_version": 1,
        "manifest_id": "rm_" + hashlib.sha256(b"exec_aaaaaaaa").hexdigest()[:24],
        "created_at": datetime.now(UTC).isoformat(),
        **row,
        "artifacts": [
            {
                "artifact_name": "bad.json",
                "remote_artifact_path": "/workspace/results/../bad.json",
                "artifact_size": 0,
                "artifact_sha256": hashlib.sha256(b"").hexdigest(),
                "artifact_type": "structured_result",
            }
        ],
    }
    with pytest.raises(ValueError, match="path"):
        validate_remote_manifest(json.dumps(payload).encode(), execution=row)


@pytest.mark.asyncio
async def test_safe_cleanup_is_journaled_before_destroy_and_orphan_sweep_protects_unknown(
    tmp_path,
):
    store = make_store(tmp_path)
    row = make_execution(store, metadata={"expected_artifacts": []})
    store.transition_remote_execution(
        row["execution_id"],
        "REMOTE_COMPLETED",
        occurred_at=datetime.now(UTC).isoformat(),
        remote_exit_code=0,
    )
    store.transition_remote_execution(
        row["execution_id"], "COLLECTING", occurred_at=datetime.now(UTC).isoformat()
    )
    RemoteExecutionJournal(store, MockSpritesClient()).mark_published_and_verified(
        row["execution_id"]
    )
    client = await make_client()
    cleanup = SpriteWorkerCleanup(client, store)
    assert (
        await cleanup.cleanup_worker(SimpleNamespace(job_id=JOB, worker_name=WORKER))
        is True
    )
    assert store.get_remote_execution(row["execution_id"])["status"] == "CLEANED"
    assert WORKER not in client.sprites


@pytest.mark.asyncio
async def test_cleanup_pending_is_retried_after_restart_and_expired_worker_is_sweeper_protected(
    tmp_path,
):
    store = make_store(tmp_path)
    row = make_execution(store, metadata={"expected_artifacts": []})
    store.transition_remote_execution(
        row["execution_id"],
        "REMOTE_COMPLETED",
        occurred_at=datetime.now(UTC).isoformat(),
    )
    store.transition_remote_execution(
        row["execution_id"], "COLLECTING", occurred_at=datetime.now(UTC).isoformat()
    )
    RemoteExecutionJournal(store, MockSpritesClient()).mark_published_and_verified(
        row["execution_id"]
    )
    store.transition_remote_execution(
        row["execution_id"],
        "CLEANUP_PENDING",
        occurred_at=datetime.now(UTC).isoformat(),
    )
    client = await make_client()
    result = await RemoteExecutionRecoveryManager(
        client=client, store=store, artifact_root=tmp_path / "artifacts"
    ).reconcile_incomplete(now=datetime.now(UTC))
    assert result["executions"][0]["local_state"] == "CLEANED"
    assert WORKER not in client.sprites

    expired = make_execution(store, execution_id="exec_dddddddd")
    store.transition_remote_execution(
        expired["execution_id"], "EXPIRED", occurred_at=datetime.now(UTC).isoformat()
    )
    assert WORKER in store.list_recoverable_worker_ids()
    await client.create_sprite(WORKER)
    destroyed = await OrphanSweeper(client).sweep_orphans(
        protected_sprite_names=store.list_recoverable_worker_ids(),
        force_all_inactive=True,
    )
    assert destroyed == []
    assert WORKER in client.sprites
