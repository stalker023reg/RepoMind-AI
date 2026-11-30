# Stage C — Isolated Sandbox Architecture Specification

**Status:** Architecture & Feasibility Proposal (Not Implemented)  
**Primary Pattern:** Dedicated Ephemeral Fly Machines on a Separate Custom-6PN Sandbox App

---

## 1. High-Level Isolation Architecture

Untrusted repository preparation and Stage B tool execution are moved **completely off** the control-plane Sprite (`cs2-intelligence-agent`) into single-use **Firecracker microVMs (Fly Machines)** running inside a dedicated Fly application (`repomind-sandbox-workers`) on its own **Custom Private Network** (`sandbox-isolated-net`).

```mermaid
flowchart TB
    User["User / CLI (repomind run)"] --> Agent["RepoMind Agent Core (Sprite: cs2-intelligence-agent)"]
    Agent -->|"Discovery (Read-Only)"| GitHubGW["Sprites GitHub Connector"]
    Agent -->|"LLM Synthesis"| GeminiGW["Sprites Gemini Connector"]
    Agent -->|"Memory + Evidence"| DB[("SQLite: agent_memory.db")]
    Agent -->|"SandboxJobRequest"| Controller["Sandbox Controller (Control Plane)"]

    subgraph ControlPlane ["Trusted Control Plane (Holds Credentials & Connectors)"]
        GitHubGW
        GeminiGW
        Controller
        Sanitizer["Archive Sanitizer & Pin Verifier"]
        Evidence["Evidence Engine / Validator"]
        Controller <--> Sanitizer
        Controller --> Evidence
    end

    subgraph IsolatedSandboxApp ["Separate Fly App: repomind-sandbox-workers (Custom 6PN + No Fly Secrets)"]
        PrepVM["Optional Phase 1 VM: Prep / Cache Only (Port 443 Proxy Egress)"]
        ExecVM["Phase 2 Ephemeral Fly Machine (Deny-All Egress, auto_destroy=true)"]
        PrepVM -->|"Sanitized Dependency Bundle"| ExecVM
    end

    Controller -->|"POST /machines (Sanitized Repo Snapshot, NO Secrets)"| ExecVM
    Controller -->|"Machines API: Monitor Timeout + Force DELETE"| ExecVM
    ExecVM -->|"Untrusted JSON/SARIF Tool Output + Bounded Logs"| Evidence
```

### Strict Security Invariants
1. **Separate Fly App + Custom Private Network:** `repomind-sandbox-workers` uses `fly apps create --network sandbox-isolated-net`, ensuring zero `6PN` / `.internal` visibility to `cs2-intelligence-agent` or any production Fly app.
2. **Zero Credentials Inside Worker:** The worker Fly app has **no `fly secrets`**, **no Sprites Gateway URLs**, **no `FLY_API_TOKEN`**, and **no GitHub/Gemini keys** injected into `config.env` or `config.files`.
3. **Zero Main Sprite Filesystem Access:** Workers never mount `agent_memory.db`, local workspace files, or Sprite storage.
4. **Hard Compute & Lifetime Caps:** Every Machine specifies `guest` (`cpu_kind`, `cpus`, `memory_mb`), `rootfs` cap, `auto_destroy: true`, and an outer Control-Plane watchdog issuing `DELETE /v1/apps/{app}/machines/{id}?force=true` on timeout.
5. **Read-Only Repository Guarantee:** Workers receive a pinned, stripped snapshot (`HEAD` SHA tarball with no `.git` remote push tokens or write hooks); workers cannot push commits, PRs, or comments.

---

## 2. Execution Sequence Diagram

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Agent as RepoMind Agent (Sprite)
    participant GH as GitHub Connector (Control Plane)
    participant Ctrl as Sandbox Controller (Control Plane)
    participant FlyAPI as Fly Machines API (api.machines.dev)
    participant Worker as Ephemeral Fly Machine (No Secrets / Offline)
    participant Ev as Evidence Engine

    User->>Agent: Run verified analysis (Stage B ToolPlan)
    Agent->>GH: Fetch pinned commit tarball (SHA pinned)
    GH-->>Ctrl: Raw repo tarball bytes
    Ctrl->>Ctrl: Validate size, path traversal, symlinks, file count, archive ratio
    Ctrl->>FlyAPI: POST /machines (sandbox app, guest caps, auto_destroy=true, Deny-All Egress)
    FlyAPI-->>Worker: Boot Firecracker microVM (~300ms) with sanitized workspace
    Worker->>Worker: Execute approved ToolPlan commands offline (non-root user)
    Worker-->>Ctrl: Bounded JSON/SARIF tool output + truncated stdout/stderr
    Ctrl->>FlyAPI: Ensure termination (DELETE /machines/{id}?force=true)
    FlyAPI-->>Ctrl: Machine & ephemeral rootfs destroyed
    Ctrl->>Ev: Parse untrusted worker output & validate against pinned SHA/files
    Ev-->>Agent: Persist verified evidence / findings only
```

---

## 3. Secure Source-Code Transfer Design

### Comparison: Control-Plane Transfer (Option A) vs Worker GitHub Download (Option B)

| Criterion | Option A: Control Plane Downloads & Transfers Archive | Option B: Worker Downloads Directly from GitHub |
| :--- | :--- | :--- |
| **Worker Credentials** | **Zero** GitHub credentials or Connector endpoints in worker | Requires either GitHub token/connector in worker OR limits to unauthenticated public repos |
| **Private Repo Support** | Cleanly supported via Control-Plane GitHub Connector | Unsafe without exposing tokens to untrusted code |
| **Revision Pinning** | Control plane pins exact commit SHA before download | Worker could tamper with git checkout / refs if compromised |
| **Offline Execution Compatibility** | Worker can start **100% offline** immediately (`deny-all egress`) | Worker MUST have outbound GitHub network access (`github.com` / `codeload.github.com`) |
| **Git Hook / Submodule Safety** | Control plane strips `.git/hooks`, `.git/config`, ignores submodules & LFS pointers before VM sees bytes | `git clone` inside untrusted image runs smudge/clean filters, submodules, LFS risks inside worker |
| **Decision** | **SELECTED (Option A)** | Rejected for untrusted execution |

### Sanitization & Archive Constraints (Untrusted Input Enforcement)
All archives downloaded via GitHub Connector (`/repos/{owner}/{repo}/tarball/{commit_sha}`) MUST pass Control-Plane verification before transfer into the worker:
1. **Revision Pinning:** Reject branch names at execution time; resolve and pin immutable 40-char `commit_sha`.
2. **Compressed Size Limit:** Hard cap `max_archive_bytes = 50 MB` during streaming download (abort immediately if exceeded).
3. **Archive Bomb Protection:** Stream-inspect tar members tracking cumulative `total_extracted_bytes <= 200 MB` and compression ratio guard (`extracted / compressed <= 20x` for large streams).
4. **File Count Cap:** `max_files <= 20,000` entries.
5. **Path Traversal Protection:** Reject any entry starting with `/`, containing `..` path segments, Windows drive prefixes, or null bytes; normalize with `PurePosixPath`.
6. **Symbolic Link / Special File Handling:** Drop/reject device nodes, FIFOs, hardlinks (`LNKTYPE`), and symlinks (`SYMTYPE`) whose target escapes workspace root (recommended strictest default: **strip all symlinks** outside verified allowlist or reject escaping targets).
7. **Dangerous Metadata Stripping:** Strip `.git/` hooks/config entirely; do **not** recurse `.gitmodules` submodules; treat Git LFS pointer files as inert text placeholders (`>= 0` fetched LFS binaries).
8. **Transport Into Worker:** Until `config.files` payload caps on `api.machines.dev` are empirically benchmarked, keep inline `config.files` only for small sanitized bundles (`<= 1 MB` compressed) or use a one-time single-use pull/push endpoint authenticated with a per-job ephemeral HMAC token scoped to that single read-only archive before switching/booting offline Phase 2.

---

## 4. Network Isolation & Two-Phase Reality Check

### Fly.io Constraint Discovered During Verification
Official Fly.io documentation (`https://fly.io/docs/machines/api/network-policies/`) establishes two critical constraints:
1. **No Domain or External CIDR Allowlists:** Fly `network_policies` only filter by `direction` (`ingress`/`egress`) and L4 `protocol` (`tcp`/`udp`) + `port`. Opening TCP `443` allows connections to *any* external HTTPS endpoint, not solely `pypi.org` or `registry.npmjs.org`.
2. **No Hot Policy Switching Without Restart:** Modifying `network_policies` takes effect **only after restarting or redeploying** the targeted Machines.

### Safe Two-Phase Architecture Under Real Fly.io Constraints
Instead of claiming hot in-place policy switching on a running VM, Stage C uses **strict separation between Preparation and Execution**:

1. **Recommended Default — Prebuilt Language Images + Completely Offline Execution Machine (Single Offline Phase):**
   - Maintain audited, read-only base Docker images containing preinstalled **trusted static analyzers** (`pytest`, `ruff`, `mypy`, `bandit`, `tsc`, `eslint`, `prettier`, `vitest`, `foundry`, `slither`, `semgrep`).
   - Run static analysis (`ruff`, `mypy`, `bandit`, `eslint`, `tsc --noEmit`, `slither`, `semgrep`) and unit tests that don't require external downloads inside a single ephemeral Machine booted with **deny-all egress Network Policy**.
2. **When Untrusted Project Dependencies Are Required (Two Separate Disposable Machines / Restart Gate):**
   - **Machine 1 (Preparation VM — Controlled Registry Egress):** Runs behind a dedicated **egress HTTP allowlist proxy** (`CONNECT` allowed ONLY to audited package registry hostnames such as `pypi.org`, `files.pythonhosted.org`, `registry.npmjs.org`, `crates.io`, `proxy.golang.org`; blocks RFC1918/link-local/`fdaa::`/Fly internal targets) and installs locked dependencies (`pip install --only-binary` / `npm ci --ignore-scripts` where feasible) into a sanitized dependency bundle, then terminates.
   - **Machine 2 (Execution VM — Deny-All Egress):** Boots fresh from a clean base image + prepared workspace/dependency artifact on `repomind-sandbox-workers` under a **Deny-All Egress Network Policy** (`0` outbound TCP/UDP, isolated Custom 6PN), executes `ToolPlan` commands, streams results, and self-destructs (`auto_destroy: true` + `DELETE ?force=true`).
   - *Note:* Separate Machines (Machine 1 -> Machine 2) eliminate any risk that an install-time script leaves persistent background listeners or poisoned runtime hooks active alongside live egress!

---

## 5. Typed Execution Protocol (Design Only)

All outputs crossing back from the worker Machine are treated as **untrusted bytes** and MUST be schema-validated and cross-checked by RepoMind's Evidence Engine (`EvidenceValidator` / `AuditValidator`) before entering `agent_memory.db` or user reports.

```python
# Conceptual Stage C Protocol Contract (Design Specification Only — Not Implemented)

@dataclass(frozen=True)
class SandboxResourceLimits:
    cpu_kind: str = "shared"           # "shared" | "performance"
    cpus: int = 1
    memory_mb: int = 1024              # Capped by Stage B guaranteed_budget_ram_mb
    rootfs_mb: int = 4096              # Ephemeral rootfs cap
    job_timeout_seconds: int = 180     # Hard outer Control-Plane watchdog cap
    per_tool_timeout_seconds: int = 60 # Aligned with Fly /exec timeout boundaries
    max_stdout_bytes: int = 262_144    # 256 KiB per tool log cap
    max_output_bytes: int = 2_097_152  # 2 MiB max structured JSON/SARIF payload

@dataclass(frozen=True)
class SandboxJobRequest:
    job_id: str
    repo: str                          # Validated OWNER/REPO
    commit_sha: str                    # Mandatory pinned 40-hex SHA
    analysis_task: str                 # full_audit | security_audit | test_only | static_analysis
    selected_tools: list[PlannedToolEntry]  # Strictly verified Stage B budgeted tools
    resource_limits: SandboxResourceLimits
    network_mode: str = "DENY_ALL_EGRESS"   # DENY_ALL_EGRESS | TWO_PHASE_PROXY_PREP
    execution_timeout_seconds: int = 180

@dataclass(frozen=True)
class ToolExecutionResult:
    tool_id: str
    exit_code: int
    status: str                        # PASSED | FAILED | TIMED_OUT | PARSE_ERROR | SKIPPED
    duration_ms: int
    raw_format: str                    # json | sarif | junit_xml | text
    parsed_payload: dict[str, Any] | None
    stdout_excerpt: str                # Truncated + sanitized against control chars/ANSI
    stderr_excerpt: str
    truncated: bool

@dataclass(frozen=True)
class SandboxJobResponse:
    job_id: str
    machine_id: str
    execution_status: str              # COMPLETED | PARTIAL | TIMED_OUT | SANDBOX_ERROR
    tool_results: list[ToolExecutionResult]
    structured_findings: list[dict[str, Any]]  # Unverified until Evidence Engine passes
    log_references: dict[str, str]     # Bounded log artifact keys (never unbounded streams)
    resource_usage: dict[str, Any]     # Wall time, configured VM tier, exit signals
    started_at: str
    finished_at: str
    cleanup_status: str                # DESTROYED_AUTO | DESTROYED_FORCED | CLEANUP_FAILED
```

### Evidence Engine Integration Boundary
- Worker `structured_findings` carry `verification_status="UNVERIFIED_WORKER_OUTPUT"` upon arrival.
- Control-Plane `EvidenceValidator` verifies that every referenced file path exists inside the pinned snapshot manifest and every line/snippet matches read-only snapshot contents before promoting any claim to `VERIFIED` inside SQLite.

---

## 6. Cost & Operational Model

### Verified vs Estimated Components
- **Verified Official Baseline Rates** (`https://fly.io/docs/about/pricing/`):
  - `shared-cpu-1x` (512 MB): `$3.69/mo` (~`$0.0051/hr`); `shared-cpu-1x` (1 GB): `$6.70/mo` (~`$0.0093/hr`); `performance-1x` (2 GB): `$33.00/mo` (~`$0.0458/hr`); extra RAM `$6.00/GB/mo`; per-second compute billing; stopped rootfs `~$0.15/GB/mo` (zero when destroyed immediately).
- **Estimates (Must Be Measured in Staging):**
  - Startup overhead: Firecracker VM boot (~300 ms documented) + OCI container unpack/pull (**ESTIMATED** 2–12 seconds depending on pre-warmed image caching on regional workers).
  - Recommended Machine Tiers:
    - Light Python / Static Lint (`full_audit` <= 1 GB): `shared-cpu-1x` or `shared-cpu-2x`, `1024 MB` RAM, `4096 MB` rootfs.
    - TypeScript `tsc`/`vitest` or Solidity `forge`/`slither` (`<= 2 GB`): `shared-cpu-2x` or `performance-1x`, `2048 MB` RAM, `6144 MB` rootfs.
  - Per-job runtime estimate: 30s–180s -> typical active compute cost is fractions of a cent per job at published per-second rates (actual total depends on region & image pull transfer, not inventoried here).

### Operational Controls
1. **Strict Max Job Duration:** Hard default `180s` (max configurable `300s`), enforced by Control-Plane timeout + forced `DELETE`.
2. **Concurrency Limits:** Max `2` concurrent sandbox Machines globally in Stage C MVP (`max_concurrent_sandboxes=2`) to cap burst billing and prevent Fly org quota exhaustion.
3. **Prebuilt Lean Images:** Split language toolchains (`repomind-worker-python`, `repomind-worker-ts`, `repomind-worker-solidity`) rather than one bloated multi-GB monolith image to minimize pull latency and rootfs size.
4. **Cleanup & Orphan Sweeper:** Every `create_machine` tracks `machine_id` + `created_at` in SQLite before running; on controller restart or periodic sweep, any Machine older than `max_job_duration + 60s` is unconditionally `DELETE ?force=true` terminated.
