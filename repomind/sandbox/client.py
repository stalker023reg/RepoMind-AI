"""Sprites API client protocol, production sprites-py adapter, and in-memory mock client."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol


class SpritesClientError(RuntimeError):
    """Raised when Sprites management API operations fail."""


class BoundedStreamBuffer:
    """Writable binary stream that drops bytes beyond max_bytes to prevent Control-Plane OOM."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(0, max_bytes)
        self._buf = bytearray()
        self.truncated = False

    def write(self, data: bytes | str) -> int:
        raw = data.encode("utf-8", errors="replace") if isinstance(data, str) else data
        remaining = self.max_bytes - len(self._buf)
        if remaining > 0:
            self._buf.extend(raw[:remaining])
        if len(raw) > remaining:
            self.truncated = True
        return len(raw)

    def flush(self) -> None:
        return None

    def getvalue(self) -> bytes:
        return bytes(self._buf)


class SpritesClientProtocol(Protocol):
    """Abstract async interface over Fly.io Sprites SDK for production and unit testing."""

    async def create_sprite(self, name: str) -> None: ...
    async def destroy_sprite(self, name: str) -> None: ...
    async def list_sprites(self, prefix: str = "repomind-worker-") -> list[dict[str, Any]]: ...
    async def set_network_policy(self, name: str, rules: list[dict[str, str]]) -> None: ...
    async def get_network_policy(self, name: str) -> list[dict[str, str]]: ...
    async def write_file(self, name: str, remote_path: str, data: bytes) -> None: ...
    async def read_file(self, name: str, remote_path: str, max_bytes: int) -> bytes: ...
    async def run_command(
        self,
        name: str,
        command: list[str],
        timeout_seconds: int,
        max_stdout_bytes: int = 262_144,
        max_stderr_bytes: int = 131_072,
    ) -> tuple[int, str, str]: ...


class SpritesPyAdapter:
    """Control-Plane adapter wrapping official sprites-py==0.7.2 AsyncSpritesClient.

    Security invariants:
    - ``token`` stays strictly in Control-Plane memory (never injected into Worker).
    - ``read_file`` checks remote ``stat().size`` first; files larger than ``max_bytes``
      are never loaded via ``read_bytes()`` and are bounded via ``head -c``.
    - ``run_command`` streams into ``BoundedStreamBuffer`` via ``sprite.command()``.
    """

    def __init__(self, token: str) -> None:
        if not token or not token.strip():
            raise ValueError("SPRITES_API_TOKEN is required in Control Plane for SpritesPyAdapter")
        self._token = token
        self._sdk_client: Any = None

    def _get_client(self) -> Any:
        if self._sdk_client is None:
            try:
                from sprites import AsyncSpritesClient
            except ImportError as exc:
                raise SpritesClientError(
                    "Official 'sprites-py' package is not installed; use MockSpritesClient in tests."
                ) from exc
            self._sdk_client = AsyncSpritesClient(token=self._token)
        return self._sdk_client

    async def create_sprite(self, name: str) -> None:
        client = self._get_client()
        await client.create_sprite(name)

    async def destroy_sprite(self, name: str) -> None:
        client = self._get_client()
        await client.destroy_sprite(name)

    async def list_sprites(self, prefix: str = "repomind-worker-") -> list[dict[str, Any]]:
        client = self._get_client()
        sprites_list = await client.list_all_sprites(prefix=prefix)
        result: list[dict[str, Any]] = []
        for item in sprites_list:
            item_name = getattr(item, "name", None) or (item.get("name") if isinstance(item, dict) else "")
            if item_name and item_name.startswith(prefix):
                created_at = getattr(item, "created_at", None) or (
                    item.get("created_at") if isinstance(item, dict) else ""
                )
                result.append({"name": item_name, "created_at": str(created_at)})
        return result

    async def set_network_policy(self, name: str, rules: list[dict[str, str]]) -> None:
        from sprites import NetworkPolicy, PolicyRule

        client = self._get_client()
        sprite = client.sprite(name)
        policy = NetworkPolicy(rules=[PolicyRule(domain=r["domain"], action=r["action"]) for r in rules])
        await sprite.update_network_policy(policy)

    async def get_network_policy(self, name: str) -> list[dict[str, str]]:
        client = self._get_client()
        sprite = client.sprite(name)
        policy = await sprite.get_network_policy()
        raw_rules = getattr(policy, "rules", []) or []
        return [{"domain": r.domain, "action": r.action} for r in raw_rules]

    async def write_file(self, name: str, remote_path: str, data: bytes) -> None:
        client = self._get_client()
        sprite = client.sprite(name)
        handle = sprite.filesystem("/") / remote_path.lstrip("/")
        await handle.write_bytes(data, mode=420, mkdir_parents=True)

    async def read_file(self, name: str, remote_path: str, max_bytes: int) -> bytes:
        client = self._get_client()
        sprite = client.sprite(name)
        handle = sprite.filesystem("/") / remote_path.lstrip("/")
        stat_info = await handle.stat()
        remote_size = int(getattr(stat_info, "size", 0) or 0)
        if remote_size <= max_bytes:
            return await handle.read_bytes()

        # File exceeds max_bytes: never buffer full file in Control Plane; read bounded slice via head -c
        out_buf = BoundedStreamBuffer(max_bytes)
        err_buf = BoundedStreamBuffer(4096)
        cmd = sprite.command(
            "head",
            "-c",
            str(max_bytes),
            remote_path,
            stdout=out_buf,
            stderr=err_buf,
            timeout=15.0,
        )
        await cmd.run()
        return out_buf.getvalue()

    async def run_command(
        self,
        name: str,
        command: list[str],
        timeout_seconds: int,
        max_stdout_bytes: int = 262_144,
        max_stderr_bytes: int = 131_072,
    ) -> tuple[int, str, str]:
        from sprites.exceptions import ExecError

        client = self._get_client()
        sprite = client.sprite(name)
        out_buf = BoundedStreamBuffer(max_stdout_bytes)
        err_buf = BoundedStreamBuffer(max_stderr_bytes)
        cmd = sprite.command(
            *command,
            stdout=out_buf,
            stderr=err_buf,
            timeout=float(timeout_seconds),
        )
        exit_code = 0
        try:
            res = await asyncio.wait_for(cmd.run(), timeout=float(timeout_seconds) + 2.0)
            if isinstance(res, int):
                exit_code = res
        except ExecError as exc:
            code_attr = getattr(exc, "exit_code", None)
            raw_code = code_attr() if callable(code_attr) else code_attr
            if not isinstance(raw_code, int) or raw_code == 0:
                raise
            exit_code = raw_code
            raw_stdout = exc.__dict__.get("stdout", b"")
            raw_stderr = exc.__dict__.get("stderr", b"")
            if not out_buf.getvalue() and isinstance(raw_stdout, bytes):
                out_buf.write(raw_stdout)
            if not err_buf.getvalue() and isinstance(raw_stderr, bytes):
                err_buf.write(raw_stderr)

        return (
            exit_code,
            out_buf.getvalue().decode("utf-8", errors="replace"),
            err_buf.getvalue().decode("utf-8", errors="replace"),
        )


@dataclass
class MockSpriteRecord:
    """In-memory representation of a mocked Sprite for unit testing."""

    name: str
    created_at: str
    network_policy: list[dict[str, str]] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)


class MockSpritesClient:
    """Deterministic in-memory mock implementing SpritesClientProtocol (zero network calls)."""

    def __init__(self) -> None:
        self.sprites: dict[str, MockSpriteRecord] = {}
        self.call_log: list[str] = []
        self.command_outputs: dict[str, tuple[int, str, str]] = {}
        self.command_files: dict[str, dict[str, bytes]] = {}

        # Fault-injection hooks for Stage D security & resilience tests
        self.fail_on_create: Exception | None = None
        self.fail_on_set_policy: Exception | None = None
        self.fail_on_get_policy: Exception | None = None
        self.corrupt_verified_policy: list[dict[str, str]] | None = None
        self.fail_on_write: Exception | None = None
        self.fail_on_read: Exception | None = None
        self.fail_on_command: Exception | None = None
        self.fail_on_destroy: Exception | None = None
        self.command_delay_seconds: float = 0.0

    def seed_sprite(self, name: str, created_at: str) -> None:
        """Seed an existing Sprite (e.g. cs2-intelligence-agent or stale orphan worker)."""
        self.sprites[name] = MockSpriteRecord(name=name, created_at=created_at)

    async def create_sprite(self, name: str) -> None:
        self.call_log.append(f"create_sprite:{name}")
        if self.fail_on_create:
            raise self.fail_on_create
        if name in self.sprites:
            raise SpritesClientError(f"Sprite already exists: {name}")
        self.sprites[name] = MockSpriteRecord(
            name=name,
            created_at=datetime.now(UTC).isoformat(),
        )

    async def destroy_sprite(self, name: str) -> None:
        self.call_log.append(f"destroy_sprite:{name}")
        if self.fail_on_destroy:
            raise self.fail_on_destroy
        self.sprites.pop(name, None)

    async def list_sprites(self, prefix: str = "repomind-worker-") -> list[dict[str, Any]]:
        self.call_log.append(f"list_sprites:{prefix}")
        return [
            {"name": rec.name, "created_at": rec.created_at}
            for rec in self.sprites.values()
            if rec.name.startswith(prefix)
        ]

    async def set_network_policy(self, name: str, rules: list[dict[str, str]]) -> None:
        self.call_log.append(f"set_network_policy:{name}")
        if self.fail_on_set_policy:
            raise self.fail_on_set_policy
        if name not in self.sprites:
            raise SpritesClientError(f"Sprite not found: {name}")
        self.sprites[name].network_policy = [dict(r) for r in rules]

    async def get_network_policy(self, name: str) -> list[dict[str, str]]:
        self.call_log.append(f"get_network_policy:{name}")
        if self.fail_on_get_policy:
            raise self.fail_on_get_policy
        if self.corrupt_verified_policy is not None:
            return [dict(r) for r in self.corrupt_verified_policy]
        if name not in self.sprites:
            raise SpritesClientError(f"Sprite not found: {name}")
        return [dict(r) for r in self.sprites[name].network_policy]

    async def write_file(self, name: str, remote_path: str, data: bytes) -> None:
        self.call_log.append(f"write_file:{name}:{remote_path}")
        if self.fail_on_write:
            raise self.fail_on_write
        if name not in self.sprites:
            raise SpritesClientError(f"Sprite not found: {name}")
        self.sprites[name].files[remote_path] = data

    async def read_file(self, name: str, remote_path: str, max_bytes: int) -> bytes:
        self.call_log.append(f"read_file:{name}:{remote_path}")
        if self.fail_on_read:
            raise self.fail_on_read
        if name not in self.sprites or remote_path not in self.sprites[name].files:
            raise SpritesClientError(f"File not found: {remote_path}")
        return self.sprites[name].files[remote_path][:max_bytes]

    async def run_command(
        self,
        name: str,
        command: list[str],
        timeout_seconds: int,
        max_stdout_bytes: int = 262_144,
        max_stderr_bytes: int = 131_072,
    ) -> tuple[int, str, str]:
        cmd_str = " ".join(command)
        self.call_log.append(f"run_command:{name}:{cmd_str}")
        if self.command_delay_seconds > 0:
            await asyncio.sleep(self.command_delay_seconds)
        if self.fail_on_command:
            raise self.fail_on_command
        if name not in self.sprites:
            raise SpritesClientError(f"Sprite not found: {name}")

        for key, files_map in self.command_files.items():
            if key in cmd_str:
                for path, content in files_map.items():
                    self.sprites[name].files[path] = content

        for key, (code, out, err) in self.command_outputs.items():
            if key in cmd_str:
                out_b = out.encode("utf-8", errors="replace")[:max_stdout_bytes].decode("utf-8", errors="ignore")
                err_b = err.encode("utf-8", errors="replace")[:max_stderr_bytes].decode("utf-8", errors="ignore")
                return code, out_b, err_b
        return 0, "", ""
