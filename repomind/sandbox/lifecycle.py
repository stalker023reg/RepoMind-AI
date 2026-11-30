"""Fail-closed 7-step lifecycle manager for Ephemeral Worker Sprites (Stage D Phase D3)."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from repomind.sandbox.client import SpritesClientProtocol
from repomind.sandbox.models import (
    DENY_ALL_EGRESS_RULES,
    WORKER_NAME_PREFIX,
    SandboxJobRequest,
    SandboxResult,
    SanitizedArchive,
    ToolExecutionResult,
    WorkerState,
)
from repomind.sandbox.transfer import SpriteTransferManager
from repomind.sandbox.watchdog import OrphanSweeper, SandboxWatchdog
from repomind.sandbox.wheels import WheelBundle, WheelBundleManager

if TYPE_CHECKING:
    from repomind.memory.store import MemoryStore

ExecutorFn = Callable[[str, SandboxJobRequest], Awaitable[list[ToolExecutionResult]]]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class PolicyVerificationError(RuntimeError):
    """Raised when deny-all network policy cannot be verified before code transfer."""


class SandboxLifecycleManager:
    """Orchestrates create -> deny-all -> verify -> transfer -> execute -> collect -> destroy."""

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
        self._process_lock = asyncio.Lock()

    async def recover_after_restart(self) -> tuple[list[dict], list[str]]:
        """Recover stuck RUNNING jobs in SQLite and sweep inactive repomind-worker-* orphans."""
        stuck = self.store.recover_stuck_sandbox_jobs(_utc_now())
        owner_id = f"startup-sweep-{uuid.uuid4().hex}"
        if not self.store.acquire_worker_lock(owner_id, ttl_seconds=180.0):
            return stuck, []
        try:
            destroyed = await self.sweeper.sweep_orphans(
                active_sprite_names=set(),
                protected_sprite_names=self.store.list_recoverable_worker_ids(),
                force_all_inactive=True,
            )
        finally:
            self.store.release_worker_lock(owner_id)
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
        wheel_bundle: WheelBundle | None = None,
        check_existing_workers: bool = False,
    ) -> SandboxResult:
        """Execute a sandboxed job with strict fail-closed cleanup and cross-process concurrency=1."""
        request.validate()
        sprite_name = request.sprite_name()
        started_at = _utc_now()
        errors: list[str] = []
        tool_results: list[ToolExecutionResult] = []
        policy_verified = False
        create_attempted = False
        worker_destroyed = False
        overall_status = "FAILED"

        if self._process_lock.locked():
            return SandboxResult(
                job_id=request.job_id,
                sprite_name=sprite_name,
                repo=request.repo,
                commit_sha=request.commit_sha,
                overall_status="LOCK_CONTENTION",
                worker_destroyed=True,
                policy_verified=False,
                errors=[
                    "Another sandbox worker is currently active in this manager (max_concurrent_workers=1)."
                ],
                started_at=started_at,
                finished_at=_utc_now(),
            )

        async with self._process_lock:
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
                    errors=[
                        "Cross-process worker lock is held by another RepoMind process (max_concurrent_workers=1)."
                    ],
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

            job_deadline = time.monotonic() + float(request.limits.job_timeout_seconds)

            def _stage_timeout(stage_cap: int) -> float:
                remaining = job_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Shared overall job deadline ({request.limits.job_timeout_seconds}s) exceeded"
                    )
                return min(float(stage_cap), remaining)

            try:
                if check_existing_workers:
                    existing = await asyncio.wait_for(
                        self.client.list_sprites(prefix=WORKER_NAME_PREFIX),
                        timeout=_stage_timeout(request.limits.policy_timeout_seconds),
                    )
                    if existing:
                        overall_status = "MAX_SPRITES_EXCEEDED"
                        errors.append(
                            f"Existing worker sprite(s) found ({[e.get('name') for e in existing]}); "
                            "respecting max_sprites=1."
                        )
                        raise RuntimeError(errors[-1])

                # Step 1: CREATE (empty sprite, zero repo bytes)
                create_attempted = True
                await asyncio.wait_for(
                    self.client.create_sprite(sprite_name),
                    timeout=_stage_timeout(request.limits.create_timeout_seconds),
                )
                self.store.update_sandbox_job(
                    request.job_id,
                    state=WorkerState.CREATED.value,
                    updated_at=_utc_now(),
                )

                # Step 2: APPLY DENY-ALL POLICY
                try:
                    await asyncio.wait_for(
                        self.client.set_network_policy(
                            sprite_name, [dict(r) for r in DENY_ALL_EGRESS_RULES]
                        ),
                        timeout=_stage_timeout(request.limits.policy_timeout_seconds),
                    )
                    self.store.update_sandbox_job(
                        request.job_id,
                        state=WorkerState.POLICY_APPLIED.value,
                        updated_at=_utc_now(),
                    )
                    # Step 3: VERIFY POLICY (fail-closed BEFORE any code transfer)
                    await asyncio.wait_for(
                        self._verify_deny_all_policy(sprite_name),
                        timeout=_stage_timeout(request.limits.policy_timeout_seconds),
                    )
                    policy_verified = True
                    self.store.update_sandbox_job(
                        request.job_id,
                        state=WorkerState.POLICY_VERIFIED.value,
                        policy_verified=True,
                        updated_at=_utc_now(),
                    )
                except TimeoutError:
                    overall_status = "TIMED_OUT"
                    raise
                except Exception as exc:
                    overall_status = "POLICY_ABORTED"
                    errors.append(f"Policy enforcement/verification failed: {exc}")
                    raise

                # Step 4: TRANSFER verified wheels (if Path A) + sanitized archive
                try:
                    wheel_mgr = WheelBundleManager()
                    if wheel_bundle is not None:
                        await asyncio.wait_for(
                            wheel_mgr.upload_verified_wheels(
                                client=self.client,
                                sprite_name=sprite_name,
                                bundle=wheel_bundle,
                                policy_verified=policy_verified,
                            ),
                            timeout=_stage_timeout(
                                request.limits.transfer_timeout_seconds
                            ),
                        )
                    await asyncio.wait_for(
                        self.transfer.upload_archive(
                            sprite_name=sprite_name,
                            archive=archive,
                            policy_verified=policy_verified,
                        ),
                        timeout=_stage_timeout(request.limits.transfer_timeout_seconds),
                    )
                    self.store.update_sandbox_job(
                        request.job_id,
                        state=WorkerState.TRANSFERRED.value,
                        updated_at=_utc_now(),
                    )
                except TimeoutError:
                    overall_status = "TIMED_OUT"
                    raise
                except Exception as exc:
                    overall_status = "TRANSFER_ABORTED"
                    errors.append(f"Archive transfer failed: {exc}")
                    raise

                # Step 4b (Path A): Offline wheel install & tool version verification
                if wheel_bundle is not None:
                    install_timeout = _stage_timeout(
                        request.limits.install_timeout_seconds
                    )
                    install_code, _, install_err = await asyncio.wait_for(
                        self.client.run_command(
                            sprite_name,
                            WheelBundleManager.build_offline_install_command(),
                            int(max(1, install_timeout)),
                        ),
                        timeout=install_timeout,
                    )
                    if install_code != 0:
                        raise RuntimeError(
                            f"Offline wheel installation failed (exit={install_code}): {install_err[:200]}"
                        )

                    verify_timeout = _stage_timeout(
                        request.limits.verify_tools_timeout_seconds
                    )
                    ver_code, _, ver_err = await asyncio.wait_for(
                        self.client.run_command(
                            sprite_name,
                            WheelBundleManager.build_offline_verify_command(),
                            int(max(1, verify_timeout)),
                        ),
                        timeout=verify_timeout,
                    )
                    if ver_code != 0:
                        raise RuntimeError(
                            f"Offline tool verification failed (exit={ver_code}): {ver_err[:200]}"
                        )

                # Step 5 & 6: EXECUTE & COLLECT under remaining shared deadline
                self.store.update_sandbox_job(
                    request.job_id,
                    state=WorkerState.EXECUTING.value,
                    updated_at=_utc_now(),
                )

                async def _destroy_on_timeout() -> None:
                    nonlocal worker_destroyed
                    if sprite_name in self.store.list_recoverable_worker_ids():
                        return
                    await asyncio.wait_for(
                        self.client.destroy_sprite(sprite_name),
                        timeout=float(request.limits.cleanup_timeout_seconds),
                    )
                    worker_destroyed = True

                remaining_exec_budget = job_deadline - time.monotonic()
                if remaining_exec_budget <= 0:
                    raise TimeoutError(
                        f"Shared overall job deadline ({request.limits.job_timeout_seconds}s) exceeded before execution"
                    )

                exec_result, timed_out = await self.watchdog.run_with_timeout(
                    executor_fn(sprite_name, request),
                    sprite_name=sprite_name,
                    timeout_seconds=remaining_exec_budget,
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
                        request.job_id,
                        state=WorkerState.COLLECTED.value,
                        updated_at=_utc_now(),
                    )
                    has_failures = any(
                        r.status in ("FAILED", "TIMED_OUT", "PARSE_ERROR")
                        for r in tool_results
                    )
                    overall_status = (
                        "PARTIAL" if has_failures and tool_results else "COMPLETED"
                    )

            except TimeoutError as exc:
                overall_status = "TIMED_OUT"
                errors.append(
                    f"Job exceeded shared deadline ({request.limits.job_timeout_seconds}s): {exc}"
                )
            except Exception as exc:  # noqa: BLE001 - convert adapter failures into job diagnostics
                if overall_status == "FAILED":
                    errors.append(f"Sandbox execution error: {exc}")
            finally:
                # Step 7: Bounded DESTROY unconditionally (even when overall job deadline expired)
                if create_attempted and not worker_destroyed:
                    if sprite_name in self.store.list_recoverable_worker_ids():
                        errors.append(
                            "Worker retained because its remote execution is unresolved."
                        )
                        worker_destroyed = False
                    else:
                        try:
                            self.store.update_sandbox_job(
                                request.job_id,
                                state=WorkerState.DESTROYING.value,
                                updated_at=_utc_now(),
                            )
                            await asyncio.wait_for(
                                self.client.destroy_sprite(sprite_name),
                                timeout=float(request.limits.cleanup_timeout_seconds),
                            )
                            worker_destroyed = True
                        except Exception as destroy_exc:  # noqa: BLE001 - cleanup must fail closed
                            errors.append(f"Worker cleanup error: {destroy_exc}")
                            worker_destroyed = False
                elif not create_attempted:
                    worker_destroyed = True

                final_state = (
                    WorkerState.DESTROYED.value
                    if worker_destroyed
                    else WorkerState.FAILED.value
                )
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
