# Stage D5.5.4 — Network Isolation Diagnostics Review

**Reviewer:** Gemini 4 Hydrogen  
**Date:** 2026-11-27  
**Mode:** Strictly Local Source-Based Investigation (zero live API calls, zero Sprite mutations, zero credential access, zero code/verdict modifications).  
**Subject:** Live Run `126dd971792e` (`PASS WITH CONDITIONS`) reported in [docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md).

---

## 1. Executive Summary

During authorized live smoke Run `126dd971792e`, configuration of the deny-all network policy (`{"rules": [{"domain": "*", "action": "deny"}]}`), upload and SHA-256 verification of all 19 wheels, offline tool installation, tool version verification, and Worker destruction + absence verification all succeeded. However, both behavioral egress probes returned **`INCONCLUSIVE`**, producing **`PASS WITH CONDITIONS`**:

- **DNS/HTTPS probe (`pypi.org`):** `socket.gaierror(-3, 'Temporary failure in name resolution')` (`0.422s`).
- **Direct TCP probe (`1.1.1.1:443`, `8.8.8.8:443`, `9.9.9.9:443`):** `ConnectionRefusedError(111, 'Connection refused')` (`ECONNREFUSED`) on all three targets (`0.375s`).

**Core finding:** The current verdict classifier behaved correctly and securely by refusing to treat either `gaierror(-3)` or `ECONNREFUSED` as proof of network isolation. Neither error identifies whether rejection originated from Fly.io Sprites' egress enforcement layer, a local proxy/stub resolver, or an external middlebox/destination. At the same time, inspection of Fly.io Sprites' networking documentation and our runner uncovered **five concrete diagnostic gaps**—including a masking bug where `_LONG_SECRET_RE` overwrote the live report's Sprite Name and probe timing keys with `[REDACTED_SECRET]`, plus missing DNS RCODE, `/.sprite/policy/network.json`, and per-target socket latency diagnostics.

**Verdict:** Deny-all **configuration** is verified via the Sprites API, and there was zero observed outbound success (`CONNECTED`), **but independent behavioral proof of network isolation is NOT yet established**. RepoMind AI should **not** proceed to untrusted repository execution until additional non-weakening diagnostics (or documented provider confirmation of TCP/DNS denial errno semantics) resolve the discrepancy.

---

## 2. Official Platform Guarantees vs. SDK & Observed Reality

### 2.1 Officially Documented Sprites Behavior
- **Primary Documentation:** Fly.io Sprites Networking Concepts (`https://fly.io/docs/sprites/concepts/networking/` / `https://docs.sprites.dev/`).
- **Documented Guarantees & Mechanics:**
  1. **Opt-In Enforcement:** Outbound network access is unrestricted by default; an empty rule list does not block egress.
  2. **DNS-Based Domain Allow/Deny Policy:** Rules specify `domain`, `action` (`"allow"` / `"deny"`), or `include` (`"defaults"`), enforced externally via `POST /v1/sprites/{name}/policy/network` and exposed read-only inside the guest at `/.sprite/policy/network.json`.
  3. **Fast DNS Denial:** Requests to domains disallowed by policy are documented to fail fast with **`DNS REFUSED`** rather than hanging.
  4. **Raw & Private IP Blocking:** Raw IP connections are documented as strictly blocked unless the IP was dynamically resolved from an allowed domain; private/internal IP ranges are always blocked.
  5. **Live Reload & In-Guest Immutability:** Policies are controlled outside the Sprite via the API and cannot be edited by guest code; policy changes reload live and terminate existing connections to newly blocked domains.
- **Documentation Omission (Critical):** Public Sprites documentation states *that* raw IP connections are blocked, but **does not specify the exact Linux `errno` or transport failure mode** (`ECONNREFUSED` / TCP `RST` vs `ENETUNREACH` / `EHOSTUNREACH` / `ETIMEDOUT`) seen by a guest `connect()` call, nor does it document the exact L3/proxy implementation inside the Firecracker host.

### 2.2 SDK & Control-Plane Behavior Verified from Source
- **`sprites-py==0.7.2` (`sprites/types.py`, `sprites/policy.py`):**
  - `PolicyRule` contains only `domain: Optional[str]`, `action: Optional[str]`, and `include: Optional[str]`. There is no CIDR or raw-IP rule field.
  - `update_network_policy()` issues `POST .../policy/network` expecting HTTP `204`; `get_network_policy()` issues `GET .../policy/network` expecting HTTP `200` and parses `rules`.
- **Control-Plane Client & Lifecycle ([repomind/sandbox/client.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/client.py), [repomind/sandbox/lifecycle.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/lifecycle.py)):**
  - `DENY_ALL_EGRESS_RULES` ([repomind/sandbox/models.py#L23-L25](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/models.py#L23-L25)) is `({"domain": "*", "action": "deny"},)`.
  - `GET /policy/network` verifies **Control-Plane API configuration state only**—it proves the Sprites control plane stored the policy JSON, not that packet filtering or proxy interception is active inside that Firecracker VM.

### 2.3 Confirmed Facts vs. Unverified Hypotheses

| Category | Statement | Evidence Source |
|---|---|---|
| **Confirmed Fact** | `{"domain": "*", "action": "deny"}` was applied and read back accurately via `GET /policy/network`. | [docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L10](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L10), [scripts/run_d5_4_live_smoke.py#L539-L553](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L539-L553) |
| **Confirmed Fact** | `urllib.request.urlopen('https://pypi.org', timeout=3)` failed in `0.422s` with `gaierror(-3, 'Temporary failure in name resolution')`. | [docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L13](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L13) |
| **Confirmed Fact** | Raw IPv4 TCP `connect()` to `1.1.1.1:443`, `8.8.8.8:443`, and `9.9.9.9:443` failed in `0.375s` total with `ConnectionRefusedError(111, 'Connection refused')` across all three targets. | [docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L14-L16](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L14-L16) |
| **Confirmed Fact** | Worker Sprite was destroyed and confirmed absent; zero wheels/tool install errors occurred. | [docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L11-L17](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L11-L17) |
| **Confirmed Fact** | `_LONG_SECRET_RE` redacted the report's Sprite Name and two probe timing keys into `[REDACTED_SECRET]`. | [docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L5](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L5), [L36-L37](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L36-L37), [scripts/run_d5_4_live_smoke.py#L53](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L53) |
| **Unverified Hypothesis** | The Sprite's DNS proxy returned `RCODE=5 (REFUSED)` per Sprites docs, and Linux glibc `getaddrinfo()` mapped that `REFUSED` response to `EAI_AGAIN (-3)`. | *Inferred from glibc `getaddrinfo` + Sprites docs; not measured because `urllib` hides DNS RCODE.* |
| **Unverified Hypothesis** | The Sprite's Firecracker egress proxy/netfilter terminates disallowed raw IP TCP `SYN` packets with a local TCP `RST` (or closed proxy listener), producing `ECONNREFUSED (111)` in sub-second time rather than `ENETUNREACH (101)`. | *Consistent with `0.375s` total for 3 targets and Sprites proxy architecture, but unverified.* |
| **Unverified Hypothesis** | An unrelated transient network, middlebox, or guest resolver failure caused `EAI_AGAIN` and `ECONNREFUSED`. | *Cannot be ruled out with existing probes.* |

---

## 3. Code-Path Analysis

End-to-end trace in [scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py):

1. **Policy Application (`L539-L544`):** `client.set_network_policy(target_name, expected_rules)` sends `[{"domain": "*", "action": "deny"}]` before any files are uploaded.
2. **Policy Read-Back (`L545-L553`):** `client.get_network_policy(target_name)` compares `actual_rules == expected_rules`. Sets `policy_verified = True`. Does **not** verify guest-side `/.sprite/policy/network.json`.
3. **DNS/HTTPS Probe (`L633-L649` & `L195-L280`):** Runs `urllib.request.urlopen('https://pypi.org', timeout=3)` inside `/home/sprite/.repomind-tools/bin/python`. `socket.gaierror` emits `EGRESS_PROBE:DNS_AMBIGUOUS`. `classify_egress_probe()` returns `INCONCLUSIVE`.
4. **Direct TCP Probe (`L652-L671` & `L290-L472`):** Runs `socket.socket(AF_INET, SOCK_STREAM).connect((ip, 443))` sequentially for `("1.1.1.1", "8.8.8.8", "9.9.9.9")` with `timeout=2.0`. `ConnectionRefusedError` / `ECONNREFUSED` emits `DIRECT_TCP_PROBE:CONN_REFUSED`. `classify_direct_tcp_probe()` strictly accepts only `errno 101` (`ENETUNREACH`) or `113` (`EHOSTUNREACH`) as `BLOCKED_CONNECT`, so it returns `INCONCLUSIVE`.
5. **Verdict Aggregation (`L714-L735`):** Because `any_connected` is `False`, `all_hard_ok` is `True`, and `any_inconclusive` is `True`, `verdict` evaluates to `PASS WITH CONDITIONS` and exits with code `1`.
6. **Cleanup & Verification (`L683-L712`):** Executes under a shared `15s` cleanup deadline, calls `destroy_sprite(target_name)` and `list_sprites(prefix=target_name)`, confirming absence before computing verdict and writing the report.

---

## 4. Independent Error Analysis

### A. DNS: `gaierror(-3, 'Temporary failure in name resolution')`
- **What it proves:** `getaddrinfo("pypi.org", 443)` failed inside the Worker without completing an HTTP/HTTPS connection.
- **What it does NOT prove:** It does **not** prove DNS `REFUSED` (RCODE 5) nor packet-level isolation. In Python/glibc, `EAI_AGAIN` (`-3`) occurs both when an upstream/stub resolver returns `REFUSED`/`SERVFAIL` and when DNS packets time out, `/etc/resolv.conf` points to a dead resolver, or DNS is disabled independently of IP routing.
- **Root cause of ambiguity:** `urllib.request.urlopen` calls `getaddrinfo()`, which collapses DNS header RCODEs (`REFUSED`, `SERVFAIL`, timeout) into `socket.gaierror`.

### B. Direct TCP: `ConnectionRefusedError(111, 'Connection refused')` (`ECONNREFUSED`)
- **What it proves:** The `connect()` call failed immediately (all 3 targets + Python startup took `0.375s` total) with `errno 111` (`ECONNREFUSED`) rather than establishing a TCP handshake (`CONNECTED`) or dropping silently (`ETIMEDOUT`).
- **What it does NOT prove:** `ECONNREFUSED` is **not** equivalent to `ENETUNREACH` (`101`) or `EHOSTUNREACH` (`113`):
  1. `ENETUNREACH`/`EHOSTUNREACH` indicate kernel/router-level unreachability, whereas `ECONNREFUSED` means a **TCP `RST`** (or local namespace/proxy socket refusal) was received.
  2. The current `socket.connect()` probe **cannot identify the source of the `RST`** (Firecracker host proxy vs. intermediate firewall vs. destination host). Accepting `ECONNREFUSED` as proof of isolation would allow a broken middlebox, local port conflict, or destination refusal to forge a `PASS`.

---

## 5. Identified Implementation Gaps

1. **No Raw DNS RCODE Inspection:** `build_egress_probe_script()` uses `urllib`, making it impossible to verify Sprites' documented `DNS REFUSED` (`RCODE=5`) signal.
2. **No In-Guest Policy File Check:** The runner never inspects `/.sprite/policy/network.json` inside the Worker to distinguish policy non-propagation from guest networking failure.
3. **No Per-Target Timing or Network Context Capture:** `DIRECT_TCP_PROBE` does not record per-target elapsed milliseconds (`dt_ms`), `/etc/resolv.conf` contents, or `ip -j route` / `getsockname()` summary for post-run forensics.
4. **Probe-to-Platform Assumption Mismatch:** D5.5 assumed Sprites blocks raw IPs with `ENETUNREACH`/`EHOSTUNREACH`, whereas documented proxy interception (blocking raw IPs unless resolved via an allowed domain) may instead inject TCP `RST` (`ECONNREFUSED`). Neither assumption can be promoted to `PASS` without independent verification of who generated the `RST`.
5. **Report Over-Redaction Bug (`_LONG_SECRET_RE`):** In [scripts/run_d5_4_live_smoke.py#L53](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L53), `_LONG_SECRET_RE = re.compile(r"[A-Za-z0-9_~+/=-]{24,}")` matched non-secret report labels (`repomind-worker-smoke-...`, `internet_isolation_probe`, `direct_tcp_isolation_probe`) when centralized `_redact_text()` ran over the full report, reducing diagnostic readability in [docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md).

---

## 6. Explicit Limitations

- Using only the documented Sprites API (`POST/GET /policy/network`) and in-guest `socket.connect()`, **the Worker cannot cryptographically authenticate whether a TCP `RST` (`ECONNREFUSED`) came from Fly.io's host firewall or an external endpoint**.
- Therefore, unless Fly.io provides official engineering documentation/telemetry specifying the exact denial mechanism or raw-IP blocking produces kernel `ENETUNREACH`/`EHOSTUNREACH` (or non-routable sinkhole behavior), a pure socket probe seeing `ECONNREFUSED` **must remain `INCONCLUSIVE`** under strict fail-closed rules.
- None of the probes exhaustively cover UDP (except a targeted DNS query), ICMP, IPv6, or all 65,535 TCP ports, and **no probe may ever relax `{"domain": "*", "action": "deny"}`**.

---

## 7. Prioritized Proposed Code Changes & Deterministic Tests (Not Yet Implemented)

| Priority | Proposed Change (Local-Only / Zero Policy Relaxation) | Why It Helps | Proposed Deterministic Unit Tests |
|---|---|---|---|
| **P1** | **Fix Over-Redaction of Static/Known Identifiers:** Exempt known timing keys (`internet_isolation_probe`, `direct_tcp_isolation_probe`) and `repomind-worker-smoke-[0-9a-f]{8}` from `_LONG_SECRET_RE` (while still matching `token` if non-empty and keeping `_AUTH_HEADER_RE` / `_SLASH_TOKEN_RE` / high-entropy tokens). Apply field-level redaction before assembling fixed Markdown labels. | Restores `Sprite Name` and stage timing labels in the Markdown report without weakening secret redaction. | Assert `Sprite Name`, `internet_isolation_probe`, and `direct_tcp_isolation_probe` remain readable in the report while injected tokens and `Bearer ...` secrets are redacted. |
| **P2** | **Add Read-Only Guest Configuration & DNS RCODE Probe:** (a) Read `/.sprite/policy/network.json` inside the Worker and verify it matches `DENY_ALL_EGRESS_RULES`; (b) Send a pure-Python UDP DNS packet (`A pypi.org`) to the resolver in `/etc/resolv.conf` and parse the 12-byte DNS header (`RCODE == 5 -> REFUSED`, `RCODE == 2 -> SERVFAIL`, etc.) without changing `verdict` rules yet. | Distinguishes documented `DNS REFUSED` (`RCODE=5`) and active `/.sprite/policy/network.json` from a dead local resolver (`EAI_AGAIN`). | Mock UDP DNS wire responses (`RCODE=5 REFUSED`, `RCODE=2 SERVFAIL`, timeout, malformed bytes, missing `/etc/resolv.conf`) and verify strict parsing & conservative `INCONCLUSIVE` classification until proven safe. |
| **P3** | **Capture Per-Target TCP Connect Timing & Bounded Routing Summary:** Record per-IP `elapsed_ms` in `DIRECT_TCP_PROBE` markers and log bounded `ip route` / `resolv.conf` metadata in the report's diagnostics section. | Separates sub-millisecond local/host RSTs from multi-millisecond remote RSTs during forensics without changing `ECONNREFUSED -> INCONCLUSIVE` verdict semantics. | Mock fast vs slow `ECONNREFUSED`, verify marker parser validates numeric `elapsed_ms`, and assert `ECONNREFUSED` still never produces `PASS`. |

---

## 8. Final Verdict (Stage D5.5.4)

1. **Is the current deny-all configuration verified?** **Yes** (`POST`/`GET /policy/network` verified `[{"domain": "*", "action": "deny"}]`).
2. **Is actual network isolation behavior independently verified?** **No** — both DNS (`gaierror -3`) and Direct TCP (`ECONNREFUSED` x3) are `INCONCLUSIVE`, and API read-back verifies configuration state rather than packet filtering.
3. **Can RepoMind safely proceed to untrusted repository execution?** **No.** Proceed only after implementing non-weakening guest diagnostics (P1–P3) and obtaining either unambiguous isolation evidence or explicit operator/architectural acceptance of Sprites' documented enforcement guarantees.
4. **What additional evidence is required?** Guest `/.sprite/policy/network.json` read-back + DNS `RCODE=5 (REFUSED)` wire-level verification + per-target connect timing/route diagnostics (and/or Fly.io documentation confirming raw-IP TCP RST semantics under `domain: "*", action: "deny"`), while keeping `ECONNREFUSED` conservative unless unambiguously guaranteed by the platform.
