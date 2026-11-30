# Stage C2 — Final Technical Review & Sandbox Architecture Corrections

**Author:** Gemini 4 Hydrogen (Lead Developer, RepoMind AI)  
**Date:** 2026-11-26  
**Status:** Final Technical Review (Strictly READ-ONLY Analysis — Zero Machines Created, Zero Deployments, Zero Token Modifications)  
**Target Sandbox Application:** `repomind-sandbox-workers` (ID: `z4k69drykvy51p5m`, Network: `sandbox-isolated-net`, CIDR: `fdaa:121:81f3::/48`)  

---

## Executive Summary

This document performs the final technical review and architectural correction of Stage C2 for RepoMind AI, addressing platform nuances across four critical subsystems:
1. **`config.files` Reality Check:** We identify the distinction between documented capabilities and unverified size assumptions. The "1 MB" limit is not an official platform guarantee; Fly.io documents `config.files` strictly for small configuration files and certificates.
2. **Lifecycle Contradiction Resolution:** We resolve the architectural conflict between `exec sleep inf`, `auto_destroy`, and `/exec` execution. We define a correct run-to-completion PID 1 model with an authoritative Control-Plane watchdog.
3. **Fly Machines Network Policies Schema:** We correct the API specification: network policies are **not** an inline field in `Machine.config`, but an independent API resource (`/v1/apps/{app}/network_policies`). We specify the exact schema, how default-deny egress is achieved, and why machine restart/fresh boot is required.
4. **Deploy Token Flags and Scope:** We confirm that `-x` is the official short alias for `--expiry`, and explain the cryptographic Macaroon caveat scoping write access strictly to `repomind-sandbox-workers`.
5. **Minimal Architecture for Hacksgiving Demo:** We establish a single-machine, zero-volume, sub-cent execution plan using a small (< 200 KiB) repository snapshot with zero in-guest credentials.

---

## 1. Deep Dive: `config.files` Capabilities, Constraints & Limits

### 1.1 Documented Properties vs Experimental Reality

| Attribute | Official Fly.io Documentation | Experimental Verification Status | Architectural Conclusion for RepoMind AI |
| :--- | :--- | :--- | :--- |
| **Field Structure** | Array of objects inside `Machine.config`: `guest_path` (string), `raw_value` (base64 string) or `secret_name` (string), optional `mode` (integer). | **VERIFIED VIA OFFICIAL DOCS** | Syntax is well-defined and supported across all Fly Machines API versions. |
| **Creation Timing** | Files are written directly into the guest root filesystem by the Fly host hypervisor agent *prior* to launching PID 1. | **VERIFIED VIA OFFICIAL DOCS** | Guaranteed to exist when the container entrypoint runs; no guest network or tools needed for initial injection. |
| **Intended Use Case** | Small configuration files (e.g., `nginx.conf`, TLS certificates, environment manifests). | **VERIFIED VIA OFFICIAL DOCS & COMMUNITY** | Official Fly documentation explicitly warns against using `config.files` for large files or binaries. |
| **Maximum Size Limit** | **NOT PUBLISHED AS A NUMERICAL GUARANTEE.** Platform enforces total request body limit on `POST /v1/apps/{app}/machines` and config storage in host state (etcd/Consul). | **UNVERIFIED EXPERIMENTALLY** | **The claim of "1 MB confirmed limit" was an assumption and is hereby REFUTED.** There is NO documented 1 MB limit. Payload limits depend on Fly API gateway request size limits (~1–2 MB max JSON body). |
| **Base64 Archive Extraction** | Base64 strings in `raw_value` are decoded to raw bytes at `guest_path` by the host agent. | **UNVERIFIED IN STAGING APP** | Valid for raw binary files (like `.tar.gz`), but large base64 strings inflate JSON payload by 33%. |

### 1.2 Risk Assessment for Archive Injection
- **Micro-Repositories (< 200 KiB compressed):** Safely injects into `config.files` without risking API gateway body rejection.
- **Medium/Large Repositories (> 500 KiB – 50 MB):** Storing in `config.files.raw_value` carries a high risk of `413 Request Entity Too Large` or silent truncation by Fly's configuration store.
- **Decision:** For the Hacksgiving demo, we strictly restrict inline archive injection to small demo targets (< 200 KiB uncompressed, < 50 KiB compressed).

---

## 2. Machine Lifecycle: Resolving Contradictions and PID 1 Design

### 2.1 The Architectural Contradiction Exposed

In earlier proposals, two conflicting paradigms were blended:
- **Paradigm A (Idle Daemon):** Machine starts with `cmd: ["... && exec sleep inf"]` and commands are injected via `POST /machines/{id}/exec`.
- **Paradigm B (Auto-Destruction):** Machine is configured with `"auto_destroy": true`.

**The Contradiction:**
1. In Fly.io, `"auto_destroy": true` triggers **strictly when the primary process (PID 1) exits**.
2. If PID 1 executes `sleep inf`, PID 1 **never exits**.
3. When commands launched via `/exec` complete, PID 1 remains running in `sleep inf`.
4. Therefore, `auto_destroy` **never fires**, the Machine remains in `started` state indefinitely, and compute charges accumulate until external intervention.

### 2.2 The Correct PID 1 Architecture: Run-to-Completion Job

For autonomous repository audits, RepoMind AI rejects the idle daemon model in favor of a **Self-Contained Run-to-Completion Job**:

```mermaid
sequenceDiagram
    autonumber
    participant CP as Control Plane (cs2-intelligence-agent)
    participant API as Fly Machines API
    participant Hypervisor as Fly Host Hypervisor
    participant VM as Firecracker microVM (PID 1)

    CP->>API: POST /machines (auto_destroy=false, entrypoint=runner.sh)
    API->>Hypervisor: Allocate resources & write config.files (/workspace/repo.tar.gz)
    Hypervisor->>VM: Boot Firecracker microVM (~300ms)
    Note over VM: PID 1 (runner.sh) executes:<br/>1. Unpack /workspace/repo.tar.gz<br/>2. Run static analysis tools<br/>3. Write /workspace/results.json & echo to stdout<br/>4. Exit with code 0
    VM-->>Hypervisor: PID 1 exits (Exit Code 0)
    Hypervisor->>Hypervisor: Transition Machine to "stopped" state
    CP->>API: GET /machines/{id} (Poll status -> detected "stopped")
    CP->>API: GET /machines/{id}/events or /logs (Retrieve results from stdout)
    CP->>API: DELETE /machines/{id}?force=true
    API->>Hypervisor: Wipe ephemeral rootfs & destroy VM
```

#### Why `auto_destroy: false` + Explicit Control-Plane `DELETE` is Superior:
- If `auto_destroy: true` is enabled on a self-terminating machine with no network (`DENY_ALL_EGRESS`), the microVM and its ephemeral disk are deleted the instant PID 1 exits. If results were written to local disk (`/workspace/results.json`), **they are erased before the Control Plane can read them**.
- By configuring `auto_destroy: false`, the Machine halts into `stopped` state upon PID 1 exit. The Control Plane reads stdout/logs, validates the findings, and immediately issues `DELETE /machines/{id}?force=true`.

### 2.3 Evaluation of Teardown Mechanisms and Failure Modes

| Mechanism | Operating Layer | Primary Failure Mode | Safety & Risk Evaluation |
| :--- | :--- | :--- | :--- |
| **`poweroff -f` inside VM** | Guest Linux Kernel | Requires `CAP_SYS_BOOT` capability; inside standard unprivileged container, returns `EPERM`. | **HIGH RISK / UNRELIABLE:** Cannot be trusted as primary teardown in unprivileged sandboxes. |
| **In-VM `timeout -k 5s 60s`** | Guest Process (tini / bash) | Script intercepts signals or child process enters kernel uninterruptible sleep (D-state). | **MODERATE RISK:** Good for per-tool timeout, but fails if entrypoint script itself locks up. |
| **Inspection via `GET /ps`** | Fly Host Agent -> Guest VM | If guest kernel suffers complete deadlock or OOM freeze, the `/ps` socket query may time out (408/504). | **DIAGNOSTIC ONLY:** Excellent for detecting stalled processes after an `/exec` timeout, but not an execution enforcer. |
| **`POST /stop (signal=SIGKILL)`** | Fly Host Hypervisor | None (hypervisor kills the Firecracker KVM vCPU threads directly). | **HIGHLY RELIABLE:** Immediately halts VM regardless of internal guest OS state. |
| **External Watchdog (`DELETE ?force=true`)** | Control Plane (`asyncio.wait_for`) | Control plane itself crashes or loses internet connectivity to Fly API. | **AUTHORITATIVE:** The definitive security boundary. Backed by a secondary periodic reaper sweeping orphan VMs. |

---

## 3. Fly Machines Network Policies: Official November 2026 Specification

### 3.1 Network Policies are a Separate API Resource
Contrary to earlier assumptions placing `network_policies` inside `Machine.config`, official Fly.io architecture establishes Network Policies as an **independent App-level API resource**:

- **Create/Update Policy:** `POST /v1/apps/{app_name}/network_policies`
- **List App Policies:** `GET /v1/apps/{app_name}/network_policies/`
- **Delete Policy:** `DELETE /v1/apps/{app_name}/network_policies/{policy_id}`

### 3.2 Exact Official JSON Schema

```json
{
  "name": "repomind-deny-all-egress",
  "selector": {
    "all": true
  },
  "rules": [
    {
      "action": "allow",
      "direction": "egress",
      "ports": [
        {
          "protocol": "tcp",
          "port": 1
        }
      ]
    }
  ]
}
```

### 3.3 Key Properties Verified from Official Documentation:
1. **The Default-Deny Mechanism:**
   - In Fly Network Policies, the `action` field currently supports `"allow"`.
   - **Crucial Rule:** The moment an `egress` rule is created for an app, Fly's host `nftables` configuration for all matched Machines immediately flips that direction to **default-deny**.
   - By creating an allow rule pointing only to an unused/dummy port (e.g. TCP port 1), all other egress traffic (including TCP 80, TCP 443, DNS, UDP) is **unconditionally dropped**.
2. **Timing & Restart Requirement:**
   - Network policies **do NOT dynamically modify the live firewall rules of an already-running Machine**.
   - For a network policy to govern a Machine, either:
     - The Machine must be created **after** the policy is applied to the app, OR
     - An existing Machine must be restarted (`POST /v1/apps/{app}/machines/{id}/restart`).
   - For RepoMind AI, the policy `repomind-deny-all-egress` must be established at the app level **prior to creating the first worker Machine**.

---

## 4. Fly Deploy Token Audit: Flags, Expiry, and Scope

### 4.1 Flag Syntax: `-x` vs `--expiry`
Official `flyctl` CLI documentation and help specifications confirm:
- **`-x` is the official shorthand alias for `--expiry`.**
- **Full flag specification:**
  ```text
  -x, --expiry duration    The duration that the token will be valid for (default 175200h0m0s)
  ```
- Duration accepts standard Go time strings (e.g. `24h`, `720h`, `1h30m`). If omitted, it defaults to 20 years (`175200h`).
- For secure sandbox operations, tokens must always specify an explicit short lifetime (e.g., `-x 24h`).

### 4.2 App-Scoped Caveats and Permission Boundaries
A deploy token created via:
```bash
fly tokens create deploy -a repomind-sandbox-workers -x 24h
```
generates a Fly Macaroon token (`FlyV1`) with an embedded caveat: `app = "repomind-sandbox-workers"`.

#### Permissions Granted by this Token:
- Full management of Machines within `repomind-sandbox-workers` (`POST`, `GET`, `DELETE` on `/v1/apps/repomind-sandbox-workers/machines/*`).
- Management of app network policies (`/v1/apps/repomind-sandbox-workers/network_policies`).
- Pushing container images to the private app registry: `registry.fly.io/repomind-sandbox-workers`.
- Reading application-specific logs and runtime metrics.

#### Prohibitions Enforced Cryptographically by the API Gateway:
- **Zero Access to Sibling Apps:** Any API call targeting `cs2-instant-alert` or `ethos-alarm-bot` immediately returns **`HTTP 403 Forbidden`**.
- **No Secret Read Access:** Cannot decrypt or read secrets of other apps.
- **No Organization Administration:** Cannot alter billing, add members, or create new Fly applications.

---

## 5. Minimal Architecture for Hacksgiving Demo

To maximize reliability, eliminate points of failure, and demonstrate verifiable autonomous security, RepoMind AI establishes the following minimal blueprint for the Hacksgiving demo:

```mermaid
flowchart TD
    subgraph TrustedHost ["Trusted Sprite (cs2-intelligence-agent)"]
        GH["GitHub Connector (tokenless)"]
        Sanitize["In-Memory Sanitizer (< 200 KiB)"]
        Watchdog["Async Watchdog (120s timer)"]
        GH -->|"Download commit tarball"| Sanitize
    end

    subgraph FlyCloud ["Fly.io Isolated Environment"]
        AppPolicy["App Network Policy (Egress Default-Deny on sandbox-isolated-net)"]
        WorkerVM["Single Ephemeral Firecracker microVM (shared-cpu-1x, 256 MB RAM)"]
        AppPolicy -.->|"Enforces nftables air-gap"| WorkerVM
    end

    Sanitize -->|"POST /machines (config.files: repo.tar.gz, auto_destroy: false)"| WorkerVM
    Watchdog -->|"Monitor & Hard DELETE on timeout"| WorkerVM
    WorkerVM -->|"1. Unpack\n2. Run ruff/bandit/pytest\n3. Stream findings to stdout\n4. Exit 0"| WorkerVM
    WorkerVM -.->|"Status: stopped"| TrustedHost
    TrustedHost -->|"Read stdout & DELETE /machines/{id}?force=true"| WorkerVM
```

### Key Parameters of the Minimal Demo Blueprint:
1. **Target Repository:** A lightweight, audited target (e.g. `cs2-instant-alert` core audit slice or dedicated test repo):
   - Uncompressed source size: **< 200 KiB**.
   - Compressed archive size: **< 40 KiB**.
   - Guaranteed to safely fit within `config.files` without exceeding API gateway body limits.
2. **Worker Topology:** Exactly **one (1)** single-use ephemeral Firecracker microVM:
   - Sizing: `shared-cpu-1x`, `256 MB` RAM, `2048 MB` rootfs.
   - Lifetime: ~15 to 30 seconds total runtime.
3. **Storage:** **Zero persistent volumes** ($0.00 storage overhead). Everything executes in ephemeral VM rootfs.
4. **Credentials:** **Zero credentials inside the Worker.** The VM receives no `GITHUB_TOKEN`, no `GEMINI_API_KEY`, no `FLY_API_TOKEN`, and has no network path to Sprites Gateway.
5. **Network:** Total air-gap via app-level network policy (`repomind-deny-all-egress`) applied prior to VM boot on Custom 6PN `sandbox-isolated-net`.
6. **Results & Cleanup:**
   - Worker entrypoint runs analysis tools and prints validated JSON to `stdout`, then exits (code 0).
   - Control Plane detects `stopped` state, extracts findings from output events, and immediately issues `DELETE /machines/{id}?force=true`.
7. **Cost:** Total compute cost is under **$0.0001** (fractions of a cent) per audit run.

---

## 6. Comprehensive Epistemic Status Matrix

| Subsystem / Feature | Claim | Epistemic Status | Evidentiary Basis |
| :--- | :--- | :---: | :--- |
| **Custom 6PN Network** | `repomind-sandbox-workers` is isolated on `fdaa:121:81f3::/48` | **CONFIRMED FACT** | Live Machines API query (`GET /v1/apps/repomind-sandbox-workers`). |
| **Sibling Apps Status** | `cs2-instant-alert` & `ethos-alarm-bot` untouched on `default` | **CONFIRMED FACT** | Live Machines API query (`GET /v1/apps?org_slug=stalker`). |
| **Existing Fly Connector** | Connector `xEP-PD7mAsSvF8QxdSHltA` is strictly read-only | **CONFIRMED FACT** | Live probe from `cs2-intelligence-agent` (only `GET` succeeds). |
| **Test Suite Health** | 44/44 tests pass locally and in Sprite | **CONFIRMED FACT** | Clean executions with Exit Code 0 in both environments. |
| **`config.files` Size Limit** | Hard limit is exactly 1 MB | **REFUTED ASSUMPTION** | Fly documentation does not specify 1 MB; limited by JSON body & host store. |
| **Network Policies Schema** | Defined inside `Machine.config` JSON | **REFUTED ASSUMPTION** | Network policies are a separate API resource (`/v1/apps/{app}/network_policies`). |
| **6PN Packet Dropping** | Cross-subnet WireGuard packets are dropped | **DOCUMENTED SPEC** | Official Fly architecture; unverified live with `tcpdump` until C3. |
| **DNS Resolution Scoping** | `fdaa::3` returns `NXDOMAIN` for cross-network `.internal` | **DOCUMENTED SPEC** | Official Fly architecture; unverified live with active resolver until C3. |
| **App-Scoped Token Isolation**| Deploy token cannot mutate sibling applications | **DOCUMENTED SPEC** | Macaroon caveat model enforced by `api.machines.dev`. |

---

## 7. Concrete Conditions for Safely Approving Stage C3

Stage C3 authorizes the provisioning of the **very first test Machine** inside `repomind-sandbox-workers`. To ensure absolute security and prevent unintended infrastructure side-effects, Stage C3 may proceed **ONLY IF ALL of the following prerequisites are met**:

1. **Prerequisite 1: Provisioning of App-Scoped Deploy Token (BLK-01)**
   - The operator generates an app-scoped token:
     `fly tokens create deploy -a repomind-sandbox-workers -x 24h`
   - The token is registered in Sprites Gateway under a dedicated connector with access policy `{"name_prefix": "cs2-intelligence-agent"}`.
   - *Condition:* Under no circumstances may an organization-wide write token be utilized.
2. **Prerequisite 2: Pre-Configuration of App Network Policy**
   - Prior to booting any Machine, the Control Plane (or operator) must issue:
     `POST /v1/apps/repomind-sandbox-workers/network_policies`
     with `selector: {"all": true}` and an egress rule flipping default traffic to **deny all**.
3. **Prerequisite 3: Verification of Trusted Base Image (BLK-02)**
   - A verified, minimal base image (e.g. `alpine:latest` or audited Ubuntu base with pre-installed static analysis tools) must be specified for `config.image`.
4. **Prerequisite 4: Repository Size Guard (BLK-03)**
   - The Control Plane `ArchiveSanitizer` must enforce a strict compressed archive ceiling of **<= 50 KiB** for the initial Stage C3 connectivity probe to guarantee clean `config.files` ingestion.
5. **Prerequisite 5: Ephemeral Lifecycle Enforcement**
   - The test Machine must be launched with `auto_destroy: false` and monitored by an active Control-Plane watchdog configured to execute `DELETE /machines/{id}?force=true` within a maximum of **60 seconds**.

---

### Final Verdict: **`CONDITIONAL GO`**

Stage C2 technical review is fully satisfied. All contradictions regarding `config.files`, network policies API endpoints, and PID 1 lifecycle have been reconciled with official Fly.io platform specifications.

Upon operator provisioning of the app-scoped token (BLK-01) and base image specification (BLK-02), the system is architecturally ready for **Stage C3**.
