# Stage C3 — Architectural Evaluation: Ephemeral Fly Sprite vs Fly Machines

**Author:** Gemini 4 Hydrogen (Lead Developer, RepoMind AI)  
**Date:** 2026-11-26  
**Scope:** Strictly READ-ONLY architectural investigation (Zero Sprites or Machines created, zero Network Policies changed, zero tokens or connectors added, `cs2-instant-alert` untouched)  
**Primary Official References:**
- `https://fly.io/blog/running-untrusted-code/`
- `https://fly.io/sprites/claude-code/`
- `https://fly.io/sprites/checkpoint-restore/`
- `https://github.com/superfly/sprites-py`

---

## Executive Summary

Previous Stage C2 audits uncovered a critical blocker in **Architecture A (Fly Machines + Custom 6PN)**: Fly Machines `network_policies` are omitted from `docs.machines.dev/openapi.json`, do not support `"action": "deny"`, treat `"rules": []` as unrestricted, and have not been proven to support true zero-egress (including DNS `fdaa::3` and IPv6) without a dummy open port.

This document evaluates **Architecture B**: executing untrusted repository analysis inside a **dedicated, ephemeral Fly.io Sprite** locked down with Fly's native L7 **Sprites Network Policy** (`{"rules": [{"domain": "*", "action": "deny"}]}`).

**Key Finding:** Sprites natively solve the two hardest security problems encountered with Fly Machines:
1. **True Infrastructure-Enforced `deny-all` Egress:** `POST /v1/sprites/{id}/policy/network` enforces `{"rules": [{"domain": "*", "action": "deny"}]}` outside the microVM (`DNS` returns `REFUSED`, raw IP connections are dropped).
2. **Native Filesystem & Exec Control Plane:** `sprites-py` (`sprite.filesystem()` + `sprite.run()`) avoids the 16 KiB `/exec` body limit and `config.files` ambiguity, while allowing clean result retrieval with zero outbound network access.

---

## 1. Detailed Evaluation of the 10 Required Criteria

### 1.1 Programmatic Creation & Destruction via API / SDK
- **Status:** **SUPPORTED (Documented)**
- **Mechanism:**
  - REST API: `https://api.sprites.dev/v1/sprites` (create, exec, fs, policy, delete).
  - Official Python SDK (`superfly/sprites-py`): `SpritesClient` / `AsyncSpritesClient`:
    - Create: `await client.create_sprite("repomind-worker-<job_id>")`
    - Destroy: `await client.destroy_sprite("repomind-worker-<job_id>")` or `await sprite.destroy()`
  - Official CLI: `sprite create` / `sprite destroy` (verified `sprite.exe` is already installed and authenticated locally for `cs2-intelligence-agent`).

### 1.2 Applying `deny-all` Network Policy Before Source Upload or Execution
- **Status:** **SUPPORTED (Documented in `running-untrusted-code`)**
- **Mechanism:**
  ```json
  {
    "rules": [
      {
        "domain": "*",
        "action": "deny"
      }
    ]
  }
  ```
  Applied via `POST https://api.sprites.dev/v1/sprites/{sprite-id}/policy/network` (or `sprite.update_network_policy(...)`).
- **Security Guarantee:**
  - Official Fly.io documentation confirms the policy is enforced **at the infrastructure level outside the microVM**. Even code running as `root` inside the Sprite cannot modify or bypass it (it can only read `/.sprite/policy/network.json`).
  - DNS queries return `REFUSED` and outbound IP connections are blocked.
  - **Mandatory Ordering:** Because a newly created Sprite has unrestricted outbound access *until* a policy is set, the Control Plane **must** enforce:
    1. `create_sprite(worker_name)`
    2. `update_network_policy({"rules": [{"domain": "*", "action": "deny"}]})` (wait for HTTP 200)
    3. Upload sanitized source files
    4. Execute analysis commands

### 1.3 Running Worker Without GitHub, Gemini, or Fly API Credentials
- **Status:** **SUPPORTED**
- **Mechanism:** A freshly created Worker Sprite contains zero `.env` secrets, zero `GITHUB_TOKEN`, zero `GEMINI_API_KEY`, and zero `FLY_API_TOKEN` / `SPRITES_API_TOKEN`. All GitHub fetching and Gemini synthesis remain strictly on the Control Plane (`cs2-intelligence-agent`).

### 1.4 Transferring Repository Archives via Management API
- **Status:** **SUPPORTED (Documented in `sprites-py`)**
- **Mechanism:**
  - `sprites-py` provides a dedicated `sprite.filesystem("/workspace")` API (`write_bytes`, `write_text`, `read_text`, `iterdir`) backed by the `/v1/sprites/{name}/fs/...` endpoints.
  - Unlike Fly Machines (where `/exec` body is capped at ~16 KiB and `config.files` is restricted to small config snippets), Sprites Filesystem API is explicitly built for uploading workspace files and artifacts.
  - Control Plane still executes `ArchiveSanitizer` in memory (path traversal, symlink stripping, `.git/hooks` removal, decompression limits) before writing files into `/workspace`.

### 1.5 Retrieving Results Safely Under `deny-all` Egress
- **Status:** **SUPPORTED**
- **Mechanism:**
  - Outbound network from *inside* the Sprite is blocked (`REFUSED`), but the **Management API control plane** (`Control Plane -> api.sprites.dev -> Sprite`) remains functional:
    1. `sprite.run(...)` captures `stdout`, `stderr`, and `exit_code` directly over the management channel.
    2. Structured tool outputs (e.g., `/workspace/results/ruff.json`, `/workspace/results/bandit.json`) are read back via `await (sprite.filesystem("/workspace/results") / "ruff.json").read_text()`.
  - All returned bytes pass through RepoMind's `EvidenceValidator` as untrusted input before persisting to `agent_memory.db`.

### 1.6 Limiting CPU, RAM, and Execution Time
- **Status:** **PARTIAL / DIFFERENT MODEL THAN FLY MACHINES**
- **CPU & RAM:**
  - Unlike Fly Machines (`config.guest: {cpu_kind, cpus, memory_mb}`), `create_sprite` in `sprites-py` does **not** expose a hard small-VM hardware preset (like `256 MB` or `1024 MB`). Sprites run on a high-capacity microVM pool (e.g., up to 8 vCPUs / ~16 GB RAM observed on `cs2-intelligence-agent`) with **actual usage metering** (`cpu.stat` and actual RAM GB-hours).
  - **Implication:** Positively, this **eliminates the 1 GB OOM killer risk** for `semgrep`, `tsc`, `vitest`, `forge`, and `slither`! Negatively, runaway memory/CPU inside a rogue script must be bounded via in-guest process limits (`ulimit -v`, `timeout`) and an outer Control-Plane watchdog.
- **Execution Time:**
  - Enforced by an outer Control-Plane async timer (`asyncio.wait_for(..., timeout=180)`) triggering `sprite.destroy()`.

### 1.7 Automatic Destruction on Success, Error, Timeout, or Control-Plane Disconnect
- **Status:** **SUPPORTED WITH ONE ARCHITECTURAL DIFFERENCE**
- **Success / Error / Timeout:** Handled deterministically via `try ... finally: await sprite.destroy()` and the outer `asyncio.wait_for` timeout.
- **Loss of Control-Plane Connection:**
  - Sprites do **not** have a hypervisor `auto_destroy` flag like Fly Machines.
  - **Important Built-in Safety Net:** After ~30 seconds of inactivity, a Sprite automatically transitions to `warm` and then `cold` sleep, **dropping CPU and RAM compute billing to `$0.00`**. Only Cold Storage (`~$0.02 / GB-month`) accrues until a Control-Plane orphan sweeper (`list_sprites` matching `repomind-worker-*` older than 10 minutes) calls `destroy()`.
  - Therefore, a Control-Plane crash cannot cause runaway CPU compute charges.

### 1.8 Isolating Worker Sprite from `cs2-intelligence-agent` Gateway Connectors
- **Status:** **ALREADY ENFORCED IN ORG `stalker`**
- **Verified Evidence (from [STAGE_C1_CONNECTOR_REVERIFICATION.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_C1_CONNECTOR_REVERIFICATION.md)):**
  - All three active Sprites Gateway connectors in org `stalker` (GitHub `PG2t1PXTaoAdIEnbSBHaAQ`, Gemini `Q3NHNoKPcn0vTWT1bTy1zA`, Fly Machines `xEP-PD7mAsSvF8QxdSHltA`) enforce:
    `"access_policy": {"name_prefix": "cs2-intelligence-agent"}` (`allow_all` is disabled).
  - As long as every Worker Sprite is named `repomind-worker-<job_id>` (never starting with `cs2-intelligence-agent`), it **cannot access any Sprites Gateway connector**.

### 1.9 Real Cost of One Ephemeral Sprite for Hacksgiving Demo
Using official Fly.io Sprites metered pricing:
- **CPU (active):** `$0.0385 / CPU-hour` (actual `cpu.stat` time)
- **RAM (active):** `$0.021875 / GB-hour` (actual memory used)
- **Hot Storage (awake):** `$0.000683 / GB-hour` (`~$0.50 / GB-month`)
- **Cold Storage (asleep):** `$0.000027 / GB-hour` (`~$0.02 / GB-month`) -> `$0` after `destroy()`

**Estimated Cost per 60-Second Audit Run** (1 active vCPU avg, 1 GB RAM avg, 1 GB storage, destroyed immediately after):
- CPU: `$0.0385 × (1/60) ≈ $0.00064`
- RAM: `$0.021875 × (1/60) ≈ $0.00036`
- Storage: `$0.000683 × (1/60) ≈ $0.00001`
- **Total per run:** **~$0.001 (~0.1 cent)**. Even 100 demo runs cost ~$0.10.

### 1.10 Limitations of Sprites Compared to Fly Machines
1. **No Custom OCI/Dockerfile Image at Creation:** Unlike Fly Machines (`config.image`), Sprites start from the standard Sprites Linux environment rather than an arbitrary custom Docker image. Pre-installed tools exist for Python/Node, while specialized tools (e.g. `slither`, `forge`, `ruff`, `bandit`) must either be present in a prepared golden **Checkpoint** (`checkpoint-restore`) or installed into a base environment *before* applying `deny-all` (note: creating a reusable golden checkpoint with pre-installed Stage B tools is explicitly supported by `fly.io/sprites/checkpoint-restore/`).
2. **No Hard Small-VM Hardware Cap (`cpus`/`memory_mb`) in `create_sprite`:** Relies on `ulimit`/watchdog rather than a 256 MB/1 GB Firecracker VM boundary.
3. **No Native `auto_destroy`:** Requires `finally: destroy()` + orphan sweeper (mitigated by automatic 30s sleep-to-zero compute).
4. **Management Auth Token Required:** Running the orchestrator *from inside* `cs2-intelligence-agent` requires a Sprites API token / connector to call `POST /v1/sprites` (whereas running the demo orchestrator from the local operator CLI/Python SDK can use the already-authenticated local `sprite` session, or a scoped token/connector if approved by the operator).

---

## 2. Side-by-Side Architecture Comparison

| Criterion | Architecture A: Fly Machines + Custom 6PN | Architecture B: Ephemeral Fly Sprite + `deny-all` Policy |
| :--- | :--- | :--- |
| **True `zero-egress` Guarantee** | **UNPROVEN / BLOCKED:** `network_policies` missing from `openapi.json`; `rules: []` is open; `"ports": []` unverified; DNS/ICMP caveats. | **DOCUMENTED & NATIVE:** `{"rules": [{"domain": "*", "action": "deny"}]}` blocks all DNS (`REFUSED`) and IP egress outside VM. |
| **Repo Archive Transfer** | **CONSTRAINED:** `/exec` capped at 16 KiB; `config.files` intended only for small configs (no guaranteed 1 MB limit). | **NATIVE:** `sprites-py` `filesystem()` API (`write_bytes`/`write_text`) designed for workspace files. |
| **Result Retrieval Offline** | **AWKWARD:** `auto_destroy: true` wipes disk before read; `/exec` fails on `stopped` VM. | **CLEAN:** `sprite.run()` stdout + `filesystem().read_text()` over management API prior to `destroy()`. |
| **Connector / Secret Isolation** | No Sprite connectors on Fly Machines; requires app-scoped deploy token (`BLK-01`). | Enforced via existing `access_policy: {"name_prefix": "cs2-intelligence-agent"}` on all 3 connectors (`repomind-worker-*` blocked). |
| **RAM Headroom (`semgrep`, `tsc`, `slither`)** | 1 GB VM risks OOM (exit 137, no swap); needs 2 GB tier. | Dynamic memory pool avoids 1 GB OOM spikes; billed only on actual GB-hours used. |
| **Orphan Cost on Controller Crash** | Machine keeps running & billing CPU/RAM until sweeper deletes it. | Auto-sleeps after ~30s -> **$0 compute billing** (only `$0.02/GB-mo` cold storage until sweeper deletes). |
| **Custom Tooling Image** | **STRONG:** Native `config.image` (arbitrary Dockerfile). | **MODERATE:** Uses standard Sprite base + Checkpoint/Restore or pre-installed tools. |
| **Implementation Speed for Hacksgiving** | **SLOW:** Blocked on `BLK-01`, `BLK-02`, custom base image build/push, and proving `"ports": []`. | **FAST:** Official `sprites-py` SDK, single API surface, proven network policy model. |

---

## 3. Recommendation for Hacksgiving 2026

### Selected Architecture: **Architecture B — Ephemeral Fly Sprite + `deny-all` Network Policy**

For **Hacksgiving 2026**, **Architecture B** is decisively superior on **security**, **implementation speed**, and **cost**:
1. **Security:** It eliminates the unproven L4 `network_policies` / `ports: []` / `fdaa::3` DNS ambiguity of Fly Machines by using Fly's documented, infrastructure-enforced `{"domain": "*", "action": "deny"}` policy, while leveraging the already-verified `name_prefix: "cs2-intelligence-agent"` access policy on all existing Sprites Gateway connectors.
2. **Speed:** `sprites-py` provides `create_sprite`, `update_network_policy`, `filesystem()`, `run()`, and `destroy()` out of the box—requiring zero Docker registry pushes, zero Fly Volumes, and zero workarounds for the 16 KiB `/exec` limit.
3. **Cost:** At ~$0.001 per 60-second audit run and automatic 30-second sleep-to-zero compute protection, both active demo runs and failure modes remain virtually free.

*Note:* Consistent with READ-ONLY constraints, no Sprites, Machines, tokens, connectors, or Network Policies were created or modified during this evaluation.
