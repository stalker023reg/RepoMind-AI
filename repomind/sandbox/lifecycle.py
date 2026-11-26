"""Fail-closed 7-step lifecycle manager for Ephemeral Worker Sprites (Stage D Phase D3)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from repomind.memory.store import MemoryStore
from repomind.sandbox.client import SpritesClientProtocol
from repomind.sandbox.models import (
    DENY_ALL_EGRESS_RULES,
    SandboxJobRequest,
    SandboxResult,
    SanitizedArchive,
    ToolExecutionResult,
    WorkerState,
)
from repomind.sandbox.transfer import SpriteTransferManager
from repomind.sandbox.watchdog import OrphanSweeper, SandboxWatchdog

ExecutorFn = Callable[[str, SandboxJobRequest], Awaitable[list[ToolExecutionResult]]]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class PolicyVerificationError(RuntimeError):
    """Raised when deny-all network policy cannot be verified before code transfer."""


class SandboxLifecycleManager:
    """Orchestrates create -> deny-all -> verify -> transfer -> execute -> collect -> destroy."""

    _process_lock: asyncio.Lock | None = None

    def __init__(
        self,
        *,
        client: SpritesClientProtocol,
        store: MemoryStore,
        transfer: SpriteTransferManager | None = None,
        watchdog: SandboxWatchdog | None = None,
        sweeper: OrphanSweeper | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.transfer = transfer or SpriteTransferManager(client)
        self.watchdog = watchdog or SandboxWatchdog(client)
        self.sweeper = sweeper or OrphanSweeper(client)
        if SandboxLifecycleManager._process_lock is None:
            SandboxLifecycleManager._process_lock = asyncio.Lock()

    async def recover_after_restart(self) -> tuple[list[dict], list[str]]:
        """Recover stuck RUNNING jobs in SQLite and sweep inactive repomind-worker-* orphans."""
        stuck = self.store.recover_stuck_sandbox_jobs(_utc_now())
        destroyed = await self.sweeper.sweep_orphans(active_sprite_names=set(), force_all_inactive=True)
        return stuck, destroyed

    async def _verify_deny_all_policy(self, sprite_name: str) -> None:
        rules = await self.client.get_network_policy(sprite_name)
        expected = [dict(r) for r in DENY_ALL_EGRESS_RULES]
        if rules != expected:
            raise PolicyVerificationError(
                f"Deny-all network policy mismatch on {sprite_name}: expected {expected}, got {rules}"
            )

    async def run_job(
        self,
        *,
        request: SandboxJobRequest,
        archive: SanitizedArchive,
        executor_fn: ExecutorFn,
    ) -> SandboxResult:
        """Execute a sandboxed job with strict fail-closed cleanup and cross-process concurrency=1."""
        request.validate()
        sprite_name = request.sprite_name()
        started_at = _utc_now()
        errors: list[str] = []
        tool_results: list[ToolExecutionResult] = []
        policy_verified = False
        worker_created = False
        worker_destroyed = False
        overall_status = "FAILED"

        assert SandboxLifecycleManager._process_lock is not None
        if SandboxLifecycleManager._process_lock.locked():
            return SandboxResult(
                job_id=request.job_id,
                sprite_name=sprite_name,
                repo=request.repo,
                commit_sha=request.commit_sha,
                overall_status="LOCK_CONTENTION",
                worker_destroyed=True,
                policy_verified=False,
                errors=["Another sandbox worker is currently active in this process (max_concurrent_workers=1)."],
                started_at=started_at,
                finished_at=_utc_now(),
            )

        async with SandboxLifecycleManager._process_lock:
            lock_acquired = self.store.acquire_worker_lock(
                owner_id=request.job_id,
                ttl_seconds=float(request.limits.lock_ttl_seconds),
            )
            if not lock_acquired:
                return SandboxResult(
                    job_id=request.job_id,
                    sprite_name=sprite_name,
                    repo=request.repo,
                    commit_sha=request.commit_sha,
                    overall_status="LOCK_CONTENTION",
                    worker_destroyed=True,
                    policy_verified=False,
                    errors=["Cross-process worker lock is held by another RepoMind process (max_concurrent_workers=1)."],
                    started_at=started_at,
                    finished_at=_utc_now(),
                )

            self.store.save_sandbox_job(
                job_id=request.job_id,
                sprite_name=sprite_name,
                repo=request.repo,
                commit_sha=request.commit_sha,
                state=WorkerState.PENDING.value,
                created_at=started_at,
            )

            try:
                # Step 1: CREATE (empty sprite, zero repo bytes)
                await self.client.create_sprite(sprite_name)
                worker_created = True
                self.store.update_sandbox_job(
                    request.job_id, state=WorkerState.CREATED.value, updated_at=_utc_now()
                )

                # Step 2: APPLY DENY-ALL POLICY
                try:
                    await self.client.set_network_policy(
                        sprite_name, [dict(r) for r in DENY_ALL_EGRESS_RULES]
                    )
                    self.store.update_sandbox_job(
                        request.job_id, state=WorkerState.POLICY_APPLIED.value, updated_at=_utc_now()
                    )
                    # Step 3: VERIFY POLICY (fail-closed BEFORE any code transfer)
                    await self._verify_deny_all_policy(sprite_name)
                    policy_verified = True
                    self.store.update_sandbox_job(
                        request.job_id,
                        state=WorkerState.POLICY_VERIFIED.value,
                        policy_verified=True,
                        updated_at=_utc_now(),
                    )
                except Exception as exc:
                    overall_status = "POLICY_ABORTED"
                    errors.append(f"Policy enforcement/verification failed: {exc}")
                    raise

                # Step 4: TRANSFER sanitized archive (never reached if policy_verified is False)
                try:
                    await self.transfer.upload_archive(
                        sprite_name=sprite_name,
                        archive=archive,
                        policy_verified=policy_verified,
                    )
                    self.store.update_sandbox_job(
                        request.job_id, state=WorkerState.TRANSFERRED.value, updated_at=_utc_now()
                    )
                except Exception as exc:
                    overall_status = "TRANSFER_ABORTED"
                    errors.append(f"Archive transfer failed: {exc}")
                    raise

                # Step 5 & 6: EXECUTE & COLLECT under hard Watchdog timeout
                self.store.update_sandbox_job(
                    request.job_id, state=WorkerState.EXECUTING.value, updated_at=_utc_now()
                )

                async def _destroy_on_timeout() -> None:
                    nonlocal worker_destroyed
                    await self.client.destroy_sprite(sprite_name)
                    worker_destroyed = True

                exec_result, timed_out = await self.watchdog.run_with_timeout(
                    executor_fn(sprite_name, request),
                    sprite_name=sprite_name,
                    timeout_seconds=request.limits.job_timeout_seconds,
                    on_timeout=_destroy_on_timeout,
                )
                if timed_out:
                    overall_status = "TIMED_OUT"
                    errors.append(
                        f"Job exceeded hard timeout of {request.limits.job_timeout_seconds}s; Worker destroyed."
                    )
                else:
                    tool_results = exec_result or []
                    self.store.update_sandbox_job(
                        request.job_id, state=WorkerState.COLLECTED.value, updated_at=_utc_now()
                    )
                    has_failures = any(r.status in ("FAILED", "TIMED_OUT", "PARSE_ERROR") for r in tool_results)
                    overall_status = "PARTIAL" if has_failures and tool_results else "COMPLETED"

            except Exception as exc:
                if overall_status == "FAILED":
                    errors.append(f"Sandbox execution error: {exc}")
            finally:
                # Step 7: DESTROY unconditionally (idempotent even after timeout destruction)
                if worker_created and not worker_destroyed:
                    try:
                        self.store.update_sandbox_job(
                            request.job_id, state=WorkerState.DESTROYING.value, updated_at=_utc_now()
                        )
                        await self.client.destroy_sprite(sprite_name)
                        worker_destroyed = True
                    except Exception as destroy_exc:
                        errors.append(f"Worker cleanup error: {destroy_exc}")
                        worker_destroyed = False
                elif not worker_created:
                    worker_destroyed = True

                final_state = WorkerState.DESTROYED.value if worker_destroyed else WorkerState.FAILED.value
                finished_at = _utc_now()
                result = SandboxResult(
                    job_id=request.job_id,
                    sprite_name=sprite_name,
                    repo=request.repo,
                    commit_sha=request.commit_sha,
                    overall_status=overall_status,
                    worker_destroyed=worker_destroyed,
                    policy_verified=policy_verified,
                    tool_results=tool_results,
                    errors=errors,
                    started_at=started_at,
                    finished_at=finished_at,
                )
                import json

                self.store.update_sandbox_job(
                    request.job_id,
                    state=final_state,
                    overall_status=overall_status,
                    policy_verified=policy_verified,
                    worker_destroyed=worker_destroyed,
                    updated_at=finished_at,
                    finished_at=finished_at,
                    result_json=json.dumps(result.to_dict(), ensure_ascii=False),
                )
                self.store.release_worker_lock(request.job_id)

        return result
