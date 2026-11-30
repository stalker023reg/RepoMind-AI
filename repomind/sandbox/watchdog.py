"""Watchdog timeout enforcement and RepoMind-scoped OrphanSweeper (Stage D Phase D3)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TypeVar

from repomind.core.logging import get_logger
from repomind.sandbox.client import SpritesClientError, SpritesClientProtocol
from repomind.sandbox.models import WORKER_NAME_PREFIX, SandboxLimits

logger = get_logger("sandbox_watchdog")

T = TypeVar("T")


def _parse_iso_utc(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


class SandboxWatchdog:
    """Enforces hard job timeouts and triggers forced Worker destruction."""

    def __init__(self, client: SpritesClientProtocol, limits: SandboxLimits | None = None) -> None:
        self.client = client
        self.limits = limits or SandboxLimits()

    async def run_with_timeout(
        self,
        coro: Awaitable[T],
        *,
        sprite_name: str,
        timeout_seconds: float | None = None,
        on_timeout: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[T | None, bool]:
        """Run coroutine under hard timeout; destroy Worker immediately on TimeoutError."""
        cap = timeout_seconds if timeout_seconds is not None else self.limits.job_timeout_seconds
        try:
            result = await asyncio.wait_for(coro, timeout=cap)
            return result, False
        except TimeoutError:
            if on_timeout is not None:
                await on_timeout()
            else:
                await self.client.destroy_sprite(sprite_name)
            return None, True


class OrphanSweeper:
    """Finds and destroys stale RepoMind Worker Sprites without touching any other Sprites."""

    def __init__(self, client: SpritesClientProtocol, limits: SandboxLimits | None = None) -> None:
        self.client = client
        self.limits = limits or SandboxLimits()

    async def sweep_orphans(
        self,
        *,
        active_sprite_names: set[str] | None = None,
        protected_sprite_names: set[str] | None = None,
        now: datetime | None = None,
        force_all_inactive: bool = False,
    ) -> list[str]:
        """Destroy stale repomind-worker-* Sprites; never touches non-RepoMind Sprites."""
        active = active_sprite_names or set()
        protected = protected_sprite_names or set()
        current_time = now or datetime.now(UTC)
        candidates = await self.client.list_sprites(prefix=WORKER_NAME_PREFIX)
        destroyed: list[str] = []

        for item in candidates:
            name = str(item.get("name", ""))
            # Strict ownership guard: only repomind-worker-* and never Control Plane
            if not name.startswith(WORKER_NAME_PREFIX) or name.startswith("cs2-intelligence-agent"):
                continue
            if name in active or name in protected:
                continue

            should_destroy = force_all_inactive
            if not should_destroy:
                created_dt = _parse_iso_utc(str(item.get("created_at", "")))
                if created_dt is None:
                    should_destroy = True
                else:
                    age_seconds = (current_time - created_dt).total_seconds()
                    should_destroy = age_seconds >= self.limits.orphan_ttl_seconds

            if should_destroy:
                try:
                    await self.client.destroy_sprite(name)
                    destroyed.append(name)
                except (SpritesClientError, TimeoutError) as exc:
                    # Best-effort sweep; continue checking remaining orphans
                    logger.warning(
                        "orphan_sprite_destroy_failed",
                        sprite_name=name,
                        error_type=type(exc).__name__,
                    )
                    continue

        return destroyed
