# Stage C2 — Final Egress, Network Policies & Resource Audit

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Strictly READ-ONLY investigation (Zero Machines created, zero deployments, zero tokens created, zero Network Policies or Fly Apps modified, `cs2-instant-alert` untouched)  
**Target Sandbox App:** `repomind-sandbox-workers` (`z4k69drykvy51p5m`, network `sandbox-isolated-net`, CIDR `fdaa:121:81f3::/48`)

---

## Executive Summary & Correction of Prior Error

In the previous Stage C2 draft, an egress Network Policy allowing `TCP port 1` was proposed as a workaround to trigger Fly.io's default-deny behavior. **That proposal was critically flawed:** permitting `TCP port 1` leaves outbound connections to destination port `1` open, allowing an attacker to receive exfiltrated data or establish a reverse shell on port `1`. It is **not** `DENY_ALL_EGRESS`.

This report audits Fly.io's actual Network Policies API, OpenAPI specification, protocol scope, zero-egress feasibility, offline result retrieval, and 1 GB RAM sufficiency.

---

## 1. Fly Network Policies & OpenAPI Schema Findings

### 1.1 Live Read-Only Endpoint Check vs `openapi.json`
1. **Live API Endpoint Check (Read-Only):**
   - `GET https://api.sprites.dev/v1/gateway/custom_api/xEP-PD7mAsSvF8QxdSHltA/v1/apps/repomind-sandbox-workers/network_policies`
   - **Result:** `HTTP/2 200`, body `[]`. Confirmed the `/network_policies` resource is active on `api.machines.dev`.
2. **Official OpenAPI Specification Check (`https://docs.machines.dev/openapi.json`):**
   - Inspected directly on 2026-11-26:
     - Paths matching `network` or `policy`: `[]` (none).
     - Component schemas matching `network` or `policy`: `['IPAssignmentNetwork', 'fly.UnhealthyPolicy']` (none for `NetworkPolicy`).
   - **Finding:** Although the `/network_policies` endpoint is live and documented in Fly's Markdown guides, **its formal OpenAPI schema is omitted from `docs.machines.dev/openapi.json`**.

### 1.2 Documented Schema, `ports: []`, and `rules: []` Behavior
According to Fly.io's official Network Policies documentation (`https://fly.io/docs/machines/api/network-policies/`) and Fly Community engineering discussions:
- **Supported `action`:** Documentation examples only show `"action": "allow"`. There is no documented `"action": "deny"`.
- **Empty `rules: []`:** Confirmed by Fly Community discussions to mean **"no restriction"** (default-allow), **not** deny-all.
- **Default-Deny Trigger:** *"Once you create a rule for a direction (ingress or egress), the default for that direction becomes 'deny all.' Only explicitly allowed traffic will be permitted."*
- **Empty `ports: []` inside an `"allow"` egress rule:**
  - **CRITICAL UNCERTAINTY:** Because `NetworkPolicy` is missing from `openapi.json` and no `POST` requests are permitted in Stage C2, we **cannot confirm** without a live API call whether `POST /v1/apps/repomind-sandbox-workers/network_policies` with:
    ```json
    {
      "name": "zero-egress-test",
      "selector": { "all": true },
      "rules": [
        {
          "action": "allow",
          "direction": "egress",
          "ports": []
        }
      ]
    }
    ```
    is **accepted** (creating a true zero-port allowlist = deny-all) or **rejected with HTTP 400** (e.g., `ports must not be empty`).
- **Dummy Port Policy Rejected:** Using `"port": 1` or any non-empty dummy port is **explicitly rejected** because it leaves an open exfiltration channel.

---

## 2. Protocol & Routing Scope (DNS, IPv4, IPv6, UDP, TCP, Fly Proxy)

| Traffic / Layer | Behavior Under Fly Network Policies (Documented vs Unverified) |
| :--- | :--- |
| **TCP & UDP** | **Documented:** Explicitly governed by `ports` rules (`"protocol": "tcp"` or `"udp"`). Unlisted TCP/UDP ports are dropped once an egress rule is active. |
| **DNS (`fdaa::3`, port 53 UDP/TCP)** | **Documented / Community Caveat:** DNS runs over UDP/53 and TCP/53. If port 53 is omitted from `allow` rules, outbound DNS queries should be dropped. **However**, Fly Community discussions highlight caveats around internal DNS (`fdaa::3`) and host-level filtering; **actual blocking of `fdaa::3` has NOT been experimentally verified**. |
| **IPv4 vs IPv6 & ICMP** | **Unverified:** Fly Network Policies are enforced via host `nftables` on the Machine interface, with no separate CIDR/IP-family selector in the API. Community reports note limitations on granular ICMP filtering. Whether IPv6 6PN (`fdaa::`), IPv4 NAT egress, and ICMPv4/ICMPv6 are all equally dropped is **unverified without live packet tests**. |
| **Fly Proxy** | **Documented Exception:** Official Fly documentation explicitly states: *"Network policies apply only to direct traffic to and from Machines and **do not** affect traffic routed through the Fly Proxy."* While Fly Proxy primarily handles inbound edge routing and `.flycast` private load balancing, any traffic routed via Fly Proxy bypasses Machine-level policies. |

---

## 3. Zero-Egress Feasibility & Alternative Architectures

### 3.1 Honest Assessment of Native Fly Machines Network Policies
**Can we claim that Fly Machines Network Policies currently guarantee true zero-egress for RepoMind AI?**
**NO.** At this stage:
1. The `network_policies` schema is absent from `openapi.json`.
2. We have not verified via `POST` whether `"ports": []` is accepted by `api.machines.dev`.
3. Even if `"ports": []` is accepted, we have not empirically verified via live packet probes (`curl`, `nc`, `dig`, `ping`) that TCP, UDP, DNS (`fdaa::3`), IPv4, IPv6, and ICMP are 100% dropped.

### 3.2 Alternative Architectures (Unverified Proposals)
If `POST /network_policies` rejects `"ports": []` or leaks DNS/ICMP/6PN packets, RepoMind AI must **not** rely on Fly Network Policies alone:

1. **Alternative A — In-Guest Network Interface Teardown / `nftables` Lockdown before Unprivileged `exec` (Unverified):**
   - At VM boot, a minimal privileged PID 1 wrapper (`CAP_NET_ADMIN`) executes `ip link set eth0 down` (or applies `nftables` `OUTPUT DROP` across all families `inet`) *before* dropping privileges (`setpriv` / `su-exec` to UID `65534:65534`) to run untrusted repository tools.
   - *Advantage:* Completely independent of Fly Network Policies API limitations; drops IPv4, IPv6, TCP, UDP, DNS, and ICMP at the guest kernel level.
   - *Risk / Unverified Aspect:* Must verify experimentally that Fly's host-guest agent (`/exec`, `/ps`) operates over `vsock` rather than `eth0`, and requires strict privilege dropping so untrusted code cannot re-enable `eth0`.
2. **Alternative B — Fly.io Sprites with Native L7 Network Policy (Unverified for Worker Isolation):**
   - As verified in `superfly/sprites-py`, **Fly.io Sprites** expose a dedicated `NetworkPolicy` API (`PolicyRule(domain=..., action=...)`).
   - *Risk / Unverified Aspect:* Would require strict Sprite naming isolation (`repomind-worker-*`, never `cs2-intelligence-agent*`) so workers cannot inherit Sprites Gateway connectors (`access_policy.name_prefix`).
3. **Alternative C — Test `"ports": []` First Before Choosing Alternative A/B:**
   - When authorized, a single non-destructive `POST /v1/apps/repomind-sandbox-workers/network_policies` test with `"ports": []` will immediately answer whether Fly Machines natively supports zero-port egress denial.

---

## 4. Safe Result Retrieval Without Outbound Network Access

When a Worker Machine has **zero outbound network access**, it cannot send HTTP webhooks, upload to S3, or push to GitHub. Furthermore, if the Machine transitions to `stopped` state (e.g., via `PID 1` exit), **`POST /machines/{id}/exec` cannot be called on a `stopped` Machine**.

### Safe Retrieval Pattern (No Outbound Network, No Public Ingress):
1. **Transport Channel:** Fly's host-to-guest `/exec` channel (`POST /v1/apps/{app}/machines/{id}/exec`), which communicates over the hypervisor-guest control channel rather than public internet egress.
2. **Lifecycle Pattern:**
   - Worker boots with `auto_destroy: false` and a bounded PID 1 sleep/supervisor (`tini -- sleep 180`), while the **Control-Plane outer watchdog** guarantees `DELETE /v1/apps/repomind-sandbox-workers/machines/{id}?force=true` on completion or timeout (<= 180s).
   - Control Plane runs each approved tool via `POST /machines/{id}/exec`, redirecting structured output to `/workspace/out_<tool>.json`.
   - If the command finishes within `/exec`'s 60s limit, `/exec` returns `stdout`/`stderr` directly.
   - If `/exec` returns `HTTP 408`, Control Plane polls `GET /machines/{id}/ps` until the tool PID disappears, then retrieves bounded output slices (e.g., `head -c 65536 /workspace/out_<tool>.json`) via `/exec`.
   - In a strict `finally:` block, Control Plane calls `DELETE /v1/apps/repomind-sandbox-workers/machines/{id}?force=true` (and an orphan sweeper cleans up any Machine older than 10 minutes).
3. **Output Trust Boundary:** All retrieved bytes are treated as **untrusted** and validated by `EvidenceValidator` against the pinned commit snapshot before entering `agent_memory.db`.

---

## 5. Memory Sufficiency Audit: Is 1 GB RAM Enough?

Based on the exact `ResourceRequirements` defined in [catalog.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/tools/catalog.py):

| Profile | Tool (`tool_id`) | Estimated RAM (`catalog.py`) | Status | Feasibility in 1 GB (1024 MB) VM |
| :--- | :--- | :---: | :--- | :--- |
| **General** | `general.git` | `64 MB` | `ESTIMATED` | **YES** (sequential) |
| **Python** | `python.ruff` | `128 MB` | `ESTIMATED` | **YES** (sequential) |
| **Python** | `python.bandit` | `192 MB` | `ESTIMATED` | **YES** (sequential) |
| **Python** | `python.pytest` | `256 MB` | `ESTIMATED` | **YES** for small repos (sequential) |
| **Python** | `python.mypy` | `384 MB` | `ESTIMATED` | **TIGHT** (~500 MB total with OS; sequential only) |
| **TS/JS** | `ts.prettier` | `256 MB` | `ESTIMATED` | **YES** (sequential) |
| **TS/JS** | `ts.eslint` | `384 MB` | `ESTIMATED` | **TIGHT** (sequential only) |
| **TS/JS** | `ts.tsc`, `ts.vitest`, `ts.jest` | `512 MB` | `ESTIMATED` | **HIGH OOM RISK** on medium/large repos (no swap in Fly VM) |
| **Solidity** | `solidity.solc` | `256 MB` | `ESTIMATED` | **YES** (sequential) |
| **Solidity** | `solidity.forge`, `solidity.slither` | `512 MB` | `ESTIMATED` | **HIGH OOM RISK** on complex Foundry builds |
| **General** | `general.semgrep` | `512 MB` | `ESTIMATED` | **HIGH OOM RISK** (OCaml AST engine spikes > 1 GB on multi-lang repos) |
| **General** | `general.trivy` | `None` | `UNKNOWN` | **NO** (excluded from guaranteed budget; vuln DB > 1 GB) |

### RAM Verdict:
- **1 GB RAM (`1024 MB`) is sufficient ONLY for sequential execution** of lightweight Python tools (`ruff`, `bandit`, `pytest`, `mypy`) on small repositories (after ~100–128 MB Linux OS + agent overhead, ~900 MB remains).
- **1 GB RAM is NOT reliably sufficient** for parallel execution, `general.semgrep`, `general.trivy`, medium/large TypeScript projects (`tsc`/`vitest`/`jest`), or heavy Solidity builds (`forge`/`slither`), because Fly Machines do not enable swap by default and OOM kills (exit 137) will occur. Those workloads require **2 GB RAM (`2048 MB`)** or explicit memory caps.

---

## 6. Honest Conclusion

**Can we get true `zero-egress` on Fly.io for RepoMind AI right now, or do we need to change the architecture?**

1. **Honest Technical Reality:** Using Fly Machines `network_policies` alone, **true `zero-egress` is NOT yet proven** on Fly.io:
   - `network_policies` is absent from `docs.machines.dev/openapi.json`.
   - Empty `rules: []` does not block egress, and using a dummy port like `TCP port 1` is an insecure bypass that leaves port 1 open.
   - Whether `api.machines.dev` accepts `"ports": []` (zero allowed ports) and whether host `nftables` drops 100% of IPv4, IPv6, UDP, TCP, ICMP, and `fdaa::3` DNS traffic **remains unverified** until tested on a live Machine.
2. **Architectural Impact:**
   - If a controlled API validation in Stage C3 confirms that `"ports": []` is accepted **and** live probes confirm zero packet leakage (including DNS and IPv6), native Fly Network Policies can be used.
   - If `"ports": []` is rejected with HTTP 400 or any DNS/ICMP/IPv6 traffic leaks, we **must change the architecture** to either **Alternative A** (in-guest `eth0` teardown / `nftables` `OUTPUT DROP` prior to dropping privileges) or **Alternative B** (Fly.io Sprites with native `NetworkPolicy`), **before** running any untrusted repository code.

*Stage C3 is NOT approved by this document.*
