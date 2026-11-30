# Stage D — Ephemeral Sprite Sandbox Architecture (`repomind/sandbox/`)

**Author:** Gemini 4 Hydrogen (Lead Developer, RepoMind AI)  
**Date:** 2026-11-26  
**Status:** Architecture & Interface Design Specification (Zero Sprites Created, Zero Code Executed)  
**Target Architecture:** Architecture B — Dedicated Ephemeral Fly.io Sprite per Analysis Job (`repomind-worker-{job_id}`)

---

## 1. High-Level Architecture & Control Plane Separation

Control Plane remains inside `cs2-intelligence-agent` (holding GitHub Connector, Gemini Connector, SQLite `data/agent_memory.db`, Discovery Engine, Stage B Tool Manager, and `EvidenceValidator`). Each untrusted analysis job spawns **one** isolated, ephemeral Worker Sprite named `repomind-worker-{job_id}` locked down with `{"rules": [{"domain": "*", "action": "deny"}]}` before any repository bytes are uploaded.

```mermaid
flowchart TB
    subgraph ControlPlane ["Trusted Control Plane (cs2-intelligence-agent)"]
        CLI["repomind CLI / Agent Core"]
        Disc["Stage A: Discovery Engine"]
        ToolMgr["Stage B: Tool Manager & Catalog"]
        DB[("Existing SQLite: data/agent_memory.db<br/>(+ sandbox_jobs table)")]
        GH["GitHub Connector (PG2t1PXTaoAdIEnbSBHaAQ)"]
        EvVal["EvidenceValidator"]

        subgraph SandboxPkg ["New Package: repomind/sandbox/"]
            Lifecycle["lifecycle.py (State Machine)"]
            Watchdog["watchdog.py (Timeout & OrphanSweeper)"]
            Transfer["transfer.py (ArchiveSanitizer & FS Sync)"]
            Executor["executor.py (Sequential Tool Runner)"]
            Client["client.py (sprites-py Adapter)"]
        end

        CLI --> Disc --> ToolMgr --> Lifecycle
        Lifecycle --> Watchdog
        Lifecycle --> Transfer
        Lifecycle --> Executor
        Transfer --> GH
        Transfer --> Client
        Executor --> Client
        Watchdog --> Client
        Lifecycle --> DB
        Executor --> EvVal --> DB
    end

    subgraph UntrustedWorker ["Ephemeral Worker Sprite: repomind-worker-{job_id}"]
        Policy["External Sprites Network Policy<br/>{domain: '*', action: 'deny'}"]
        Workspace["/workspace (Sanitized Source Files Only)"]
        Results["/workspace/results/*.json"]
        Tools["Pre-installed Stage B Analyzers (Offline)"]
        Workspace --> Tools --> Results
    end

    Client -->|"1. create_sprite + 2. deny-all policy + 3. verify"| UntrustedWorker
    Client -->|"4. filesystem() upload (no tokens)"| Workspace
    Client -->|"5. run() allowlisted commands (sequential)"| Tools
    Client -->|"6. filesystem() read results + stdout/stderr"| Results
    Client -->|"7. destroy() (always in finally)"| UntrustedWorker
```

---

## 2. Directory Structure

All new sandbox code lives strictly inside `repomind/sandbox/`, leaving `cs2_agent/`, `repomind/discovery/`, and `repomind/tools/` untouched (except optional `sandbox_jobs` table extension in `repomind/memory/store.py` and `--execute` CLI integration in `repomind/cli.py`):

```text
repomind/
├── sandbox/
│   ├── __init__.py       # Public exports (SandboxLifecycleManager, SandboxJobRequest, SandboxResult)
│   ├── models.py         # Typed dataclasses/enums for Job, Worker, Policy, Archive, Result
│   ├── client.py         # SpritesClientProtocol + async sprites-py adapter + MockSpritesClient helper
│   ├── lifecycle.py      # 7-step fail-closed orchestration, concurrency lock (=1), DB persistence
│   ├── transfer.py       # ArchiveSanitizer + SpriteTransferManager (upload & offline result read)
│   ├── executor.py       # Sequential Stage B ToolPlan executor, ulimit/resource caps, evidence mapping
│   └── watchdog.py       # Hard job timeout enforcement & OrphanSweeper (repomind-worker-*)
├── memory/
│   └── store.py          # Extended with sandbox_jobs table in existing data/agent_memory.db
└── core/
    └── config.py         # Extended with Stage D sandbox settings (timeouts, caps, concurrency=1)

tests/
└── test_sandbox.py       # Mocked Sprites API unit tests (lifecycle, policy fail, timeout, traversal, cleanup)
```

---

## 3. Module Interfaces & Data Contracts

### 3.1 `repomind/sandbox/models.py`

```python
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

class WorkerState(str, Enum):
    PENDING = "PENDING"
    CREATED = "CREATED"
    POLICY_APPLIED = "POLICY_APPLIED"
    POLICY_VERIFIED = "POLICY_VERIFIED"
    TRANSFERRED = "TRANSFERRED"
    EXECUTING = "EXECUTING"
    COLLECTED = "COLLECTED"
    DESTROYING = "DESTROYING"
    DESTROYED = "DESTROYED"
    FAILED = "FAILED"

@dataclass(frozen=True)
class SandboxLimits:
    max_concurrent_workers: int = 1
    job_timeout_seconds: int = 180
    per_tool_timeout_seconds: int = 60
    max_ram_mb: int = 1024
    max_compressed_bytes: int = 10 * 1024 * 1024   # 10 MB
    max_extracted_bytes: int = 50 * 1024 * 1024    # 50 MB
    max_files: int = 5000
    max_compression_ratio: float = 20.0
    max_output_bytes: int = 2 * 1024 * 1024        # 2 MB per result file
    orphan_ttl_seconds: int = 600                  # 10 minutes

@dataclass(frozen=True)
class SandboxJobRequest:
    job_id: str
    repo: str                     # OWNER/REPO
    commit_sha: str               # Mandatory 40-char immutable SHA
    tool_plan: ToolPlan           # From Stage B ToolManager
    limits: SandboxLimits = field(default_factory=SandboxLimits)

@dataclass(frozen=True)
class WorkerHandle:
    job_id: str
    sprite_name: str              # Always f"repomind-worker-{job_id}"
    state: WorkerState
    created_at: str
    policy_verified: bool = False

@dataclass(frozen=True)
class ToolExecutionResult:
    tool_id: str
    command: list[str]
    exit_code: int
    status: str                   # PASSED | FAILED | TIMED_OUT | SKIPPED_RESOURCE_LIMIT | PARSE_ERROR
    duration_ms: int
    stdout: str
    stderr: str
    parsed_payload: dict[str, Any] | list[Any] | None = None
    evidence_items: list[dict[str, Any]] = field(default_factory=list)

@dataclass(frozen=True)
class SandboxResult:
    job_id: str
    sprite_name: str
    repo: str
    commit_sha: str
    overall_status: str           # COMPLETED | PARTIAL | TIMED_OUT | POLICY_ABORTED | TRANSFER_ABORTED | FAILED
    worker_destroyed: bool
    tool_results: list[ToolExecutionResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
```

### 3.2 `repomind/sandbox/client.py`

```python
class SpritesClientProtocol(Protocol):
    """Abstract interface over sprites-py for production and mocked unit testing."""
    async def create_sprite(self, name: str) -> None: ...
    async def destroy_sprite(self, name: str) -> None: ...
    async def list_sprites(self, prefix: str = "repomind-worker-") -> list[dict[str, Any]]: ...
    async def set_network_policy(self, name: str, rules: list[dict[str, str]]) -> None: ...
    async def get_network_policy(self, name: str) -> list[dict[str, str]]: ...
    async def write_file(self, name: str, remote_path: str, data: bytes) -> None: ...
    async def read_file(self, name: str, remote_path: str, max_bytes: int) -> bytes: ...
    async def run_command(self, name: str, command: list[str], timeout_seconds: int) -> tuple[int, str, str]: ...
```
- `SpritesPyAdapter(SpritesClientProtocol)`: wraps `sprites.AsyncSpritesClient(token=...)` using `sprite.filesystem()` and `sprite.run()`, enforcing read byte caps and timeouts.

### 3.3 `repomind/sandbox/lifecycle.py`
- `SandboxLifecycleManager`:
  - Acquires an in-process `asyncio.Lock` enforcing `max_concurrent_workers == 1`.
  - Records every state transition (`CREATED -> POLICY_APPLIED -> POLICY_VERIFIED -> ... -> DESTROYED`) in SQLite `sandbox_jobs`.
  - Strictly executes: `create -> apply deny-all -> verify deny-all -> transfer -> execute -> collect -> finally: destroy()`.
  - If `apply` or `verify` fails, transitions directly to `DESTROYING` without transferring a single byte.

### 3.4 `repomind/sandbox/transfer.py`
- `ArchiveSanitizer`:
  - Pure-Python in-memory tar/gzip validator producing `SanitizedArchive` (list of `(relative_posix_path, bytes)`).
  - Enforces size/count/ratio limits, rejects `..`, absolute paths, symlinks, hardlinks, device nodes, `.env*`, `.git/config`, `.git/hooks/`, and secret files.
- `SpriteTransferManager`:
  - Fetches pinned `commit_sha` tarball via Control-Plane `GitHubService` (using Gateway `PG2t1PXTaoAdIEnbSBHaAQ`).
  - Runs `ArchiveSanitizer.sanitize(raw_bytes)`.
  - Uploads sanitized files into `/workspace` via `client.write_file(...)` (or writes clean sanitized tarball + unpacks locally with `tar --no-same-owner --no-same-permissions`).
  - Collects bounded result files (`/workspace/results/<tool_id>.json`) via `client.read_file(..., max_bytes=limits.max_output_bytes)`.

### 3.5 `repomind/sandbox/executor.py`
- `SandboxToolExecutor`:
  - Accepts Stage B `ToolPlan` (`selected_tools`).
  - Filters out any tool with `requires_network_for_install=True` if unavailable offline, or `UNKNOWN` / over-budget RAM tools (`> limits.max_ram_mb`).
  - Executes tools **sequentially** (never parallel in Stage D MVP).
  - Wraps each allowlisted `PlannedToolEntry.planned_command` in `timeout --kill-after=5s {per_tool_timeout_seconds} ...` and `ulimit -v {max_ram_kb}`.
  - Never executes `README`, `Makefile`, `setup.py`, or `package.json` scripts.
  - Parses JSON/SARIF output and builds evidence items referencing pinned `commit_sha` + file path + line range.

### 3.6 `repomind/sandbox/watchdog.py`
- `SandboxWatchdog`:
  - Wraps the execution phase in `asyncio.wait_for(..., timeout=limits.job_timeout_seconds)`.
  - On `TimeoutError`, immediately invokes `client.destroy_sprite(sprite_name)` and records `TIMED_OUT` in `MemoryStore`.
- `OrphanSweeper`:
  - Queries `client.list_sprites(prefix="repomind-worker-")` and `MemoryStore` active jobs.
  - Any `repomind-worker-*` Sprite older than `limits.orphan_ttl_seconds` (10 min) or not tied to an active job is unconditionally destroyed.

---

## 4. Database Reuse (`data/agent_memory.db`)

No new database is created. `repomind/memory/store.py` adds a single table to existing `data/agent_memory.db`:

```sql
CREATE TABLE IF NOT EXISTS sandbox_jobs (
    job_id TEXT PRIMARY KEY,
    sprite_name TEXT NOT NULL,
    repo TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    state TEXT NOT NULL,
    overall_status TEXT,
    policy_verified INTEGER NOT NULL DEFAULT 0,
    worker_destroyed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    result_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_sandbox_jobs_state ON sandbox_jobs(state);
```
