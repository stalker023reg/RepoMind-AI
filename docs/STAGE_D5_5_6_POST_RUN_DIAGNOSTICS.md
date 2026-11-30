# Stage D5.5.6 — Post-Run Egress Diagnostics Analysis

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-27  
**Scope:** Strictly local post-run technical investigation of authorized Run `72d35956e2ce` ([docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md)). Zero live API calls, zero Worker creation, zero credential access, zero production code or verdict-rule changes, zero commits.

---

## 1. Verified Facts vs. Hypotheses

### 1.1 Verified Facts (Observed Directly in Code & Live Run `72d35956e2ce`)
1. **Control-Plane Config Applied & Read Back:** `POST /policy/network` and `GET /policy/network` verified `[{"domain": "*", "action": "deny"}]` (`Deny-All Policy Config Verified: True`, `0.406s`).
2. **Guest Policy File Probe Reported Missing:** Running `os.path.exists('/.sprite/policy/network.json')` inside the Worker returned `False`, emitting `GUEST_POLICY_PROBE:UNAVAILABLE missing` (`0.406s`).
3. **DNS Resolver Returned Valid RFC 1035 `RCODE=5 (REFUSED)`:** The zero-dependency UDP DNS query to the resolver in `/etc/resolv.conf` received a valid packet from **`10.0.0.2:53`** with **`rcode=5` (`DNS_REFUSED`), `qd=1`, `an=0`** matching TxID, `QR=1`, `Opcode=0`, `TC=0`, `pypi.org A IN`, and zero trailing bytes (`0.406s`).
4. **DNS/HTTPS `urllib` Probe Collapsed DNS `REFUSED` to `gaierror(-3)`:** `urllib.request.urlopen('https://pypi.org', timeout=3)` raised `socket.gaierror(-3, 'Temporary failure in name resolution')` (`0.5s`) -> classified as `INCONCLUSIVE`.
5. **Direct IPv4 TCP/443 Probes All Raised `ECONNREFUSED (111)` in Sub-Millisecond Time:**
   - `1.1.1.1:443` -> `ConnectionRefusedError(111, 'Connection refused')` in **`0.17 ms`**
   - `8.8.8.8:443` -> `ConnectionRefusedError(111, 'Connection refused')` in **`0.04 ms`**
   - `9.9.9.9:443` -> `ConnectionRefusedError(111, 'Connection refused')` in **`0.03 ms`**
   - Classified as `INCONCLUSIVE` (`Direct TCP Isolation Probe: INCONCLUSIVE`).
6. **Worker Lifecycle & Cleanup Succeeded:** All 19 wheels matched SHA-256, offline install (`ruff 0.17.6`, `bandit 1.9.4`, `mypy 2.4.1`, `pytest 9.2.0`) succeeded, and the Worker Sprite (`repomind-worker-smoke-8bc7d30b`) was destroyed and verified absent (`0.953s`). Total runtime: `35.391s`.
7. **Report Truncation & Masking Side Effects Observed in Run `72d35956e2ce`:**
   - `classify_direct_tcp_probe()` truncates `combined` to `300` characters via `sanitize_message()` (`scripts/run_d5_4_live_smoke.py#L488`, `#L103`), cutting off `DIRECT_TCP_PROBE:TOTAL` and `DIRECT_TCP_META:SUMMARY` (`resolv=... route=...`) from the Markdown report (`docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L18`).
   - `_final_report_redact()` masked the 24-character status tag `GUEST_POLICY_UNAVAILABLE` as `[REDACTED_SECRET]` on `docs/STAGE_D5_4_LIVE_SMOKE_REPORT.md#L11`.

### 1.2 Unverified Hypotheses
1. **Guest Policy File Unavailability (`/.sprite/policy/network.json`):** Because `build_guest_policy_probe_script()` uses `os.path.exists()` (which swallows all `OSError`s), it is **unknown** from Run `72d35956e2ce` whether the file does not exist / is not mounted into ephemeral API Sprites (`ENOENT`), exists at a different internal host-only path, or is unreadable due to directory permissions (`EACCES`/`EPERM`) for `uid=1001(sprite)`.
2. **Origin of Sub-Millisecond `ECONNREFUSED (111)`:** `0.03 ms`–`0.17 ms` connection refusal across `1.1.1.1`, `8.8.8.8`, and `9.9.9.9` is physically too fast for remote internet RTT and is consistent with an in-VM/host-side Firecracker egress proxy or tap netfilter rule terminating disallowed raw IP TCP `SYN`s with `RST`. **However**, local socket probe output alone cannot rule out a non-policy local TCP refusal or closed intermediate proxy, so egress isolation is **not** claimed as proven.

---

## 2. Exact Code-Path & Probe Inspection

| Component | Exact Code Reference | Observed Behavior & Limitation |
|---|---|---|
| **Guest policy probe** | [repomind/sandbox/diagnostics.py#L37-L151](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py#L37-L151), [scripts/run_d5_4_live_smoke.py#L785-L801](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L785-L801) | Calls `os.path.exists('/.sprite/policy/network.json')`. Returns `"UNAVAILABLE missing"` for both `ENOENT` and `EACCES`/`EPERM`; does not report `os.stat()` errno. |
| **DNS RCODE probe** | [repomind/sandbox/diagnostics.py#L260-L453](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py#L260-L453), [scripts/run_d5_4_live_smoke.py#L803-L817](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L803-L817) | Parses `/etc/resolv.conf`, queries `10.0.0.2:53` for `pypi.org A IN`, strictly validates response packet & header, and confirmed `DNS_REFUSED` (`rcode=5`). |
| **DNS/HTTPS probe** | [scripts/run_d5_4_live_smoke.py#L228-L315](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L228-L315), [#L819-L836](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L819-L836) | Calls `urllib.request.urlopen('https://pypi.org', timeout=3)`. Glibc `getaddrinfo()` maps DNS `RCODE=5` to `gaierror(-3)` (`DNS_AMBIGUOUS` -> `INCONCLUSIVE`). |
| **Direct TCP probe** | [scripts/run_d5_4_live_smoke.py#L320-L605](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L320-L605), [#L838-L857](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L838-L857) | Runs raw `socket.connect((ip, 443))` on `1.1.1.1`, `8.8.8.8`, `9.9.9.9` (`ms=0.17`, `0.04`, `0.03`). Can distinctly classify `ENETUNREACH` (`101`), `EHOSTUNREACH` (`113`), `ECONNREFUSED` (`111`), `TIMEOUT`, and `CONNECTED`, **but** `combined = sanitize_message(..., 300)` clips `TOTAL` and `DIRECT_TCP_META:SUMMARY` in the report string. |
| **SDK command & capture** | [repomind/sandbox/client.py#L153-L193](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/client.py#L153-L193) | `SpritesPyAdapter.run_command()` uses `BoundedStreamBuffer` (256 KiB stdout / 128 KiB stderr) and narrowly extracts non-zero `ExecError` exit codes & stdout/stderr, cleanly delivering `ECONNREFUSED` markers (`exit=1`). |

---

## 3. Investigation Findings

### 3.1 Status of `/.sprite/policy/network.json`
- **Documented behavior:** Official Fly.io Sprites networking docs (`https://fly.io/docs/sprites/concepts/networking/`) state that active network policies are exposed read-only inside the Sprite at `/.sprite/policy/network.json` and denied domains return `DNS REFUSED`.
- **Conclusion from Run `72d35956e2ce`:** While `DNS_REFUSED` (`10.0.0.2:53`, `rcode=5`) **was** observed live—strongly indicating active policy enforcement at the DNS layer—`/.sprite/policy/network.json` returned `missing`. Based solely on `os.path.exists()` (`False`), it is **unknown** whether the file is unmounted in ephemeral API-provisioned Sprites, placed at a different runtime path, or blocked by `EACCES`/`EPERM` permissions on `/.sprite` for `uid=1001(sprite)`.

### 3.2 Origin of `ECONNREFUSED (111)` Results
- **Platform network layer vs. intermediate proxy/firewall:** Sub-millisecond latencies (`0.03 ms`–`0.17 ms`) across three distinct external anycast IPs match immediate rejection inside the local VM/Firecracker host boundary (e.g., an egress proxy or host netfilter injecting TCP `RST` when a raw IP was not resolved through an allowed domain rule).
- **Remote destination refusal:** Physically inconsistent with `0.03 ms`–`0.17 ms` round-trip latency to `1.1.1.1:443`, `8.8.8.8:443`, and `9.9.9.9:443` (which are normally reachable public HTTPS endpoints).
- **Evidence needed to distinguish definitively:**
  1. Unclipped `DIRECT_TCP_META:SUMMARY` (`resolv=` + `ip route` default device) preserved in the final report.
  2. Exact `os.stat()` errno (`ENOENT` vs `EACCES`) on `/.sprite`, `/.sprite/policy`, and `/.sprite/policy/network.json`.
  3. Authoritative Fly.io Sprites platform confirmation (or documented error semantics) specifying whether blocked raw IP TCP `SYN` attempts produce TCP `RST` (`ECONNREFUSED 111`) at the egress proxy vs `ENETUNREACH`/`EHOSTUNREACH`.

### 3.3 Direct TCP Probe Discrimination Capability
The direct TCP probe (`scripts/run_d5_4_live_smoke.py#L320-L605`) **already cleanly distinguishes** all five outcomes:
1. `ENETUNREACH` (`101`) -> `CONNECT_BLOCKED 101` -> `BLOCKED_CONNECT`
2. `EHOSTUNREACH` (`113`) -> `CONNECT_BLOCKED 113` -> `BLOCKED_CONNECT`
3. `ECONNREFUSED` (`111`) -> `CONN_REFUSED 111` -> `INCONCLUSIVE`
4. Timeout (`socket.timeout` / `TimeoutError` / exit `124`) -> `TIMEOUT` -> `INCONCLUSIVE`
5. Successful connection (`connect()` returns) -> `CONNECTED` -> `CONNECTED` (forces `BLOCKED`)

### 3.4 Safest Additional Diagnostics (No Payloads, No Credentials, No Policy Changes)
1. **Unclip `DIRECT_TCP_META:SUMMARY` and `TOTAL` in the report:** Stop slicing `tcp_egress_detail` at 300 chars before displaying the already-redacted summary/meta line (or return a structured summary), and whitelist `GUEST_POLICY_MATCH/MISMATCH/UNAVAILABLE/MALFORMED` in `_KNOWN_REPORT_STAGE_KEYS`.
2. **Report exact `os.stat()` errno on `/.sprite` -> `/.sprite/policy` -> `/.sprite/policy/network.json`:** Distinguishes `ENOENT` vs `EACCES`/`EPERM` without changing permissions or writing anything.
3. **Check `/proc/net/tcp` / local loopback listener metadata or `ip route` / `resolv.conf` summary safely (already built in `DIRECT_TCP_META:SUMMARY`, currently clipped at 300 chars).**

---

## 4. Limitations & Recommendation

- **Current Limitations:**
  - Egress isolation at the L3/TCP layer **cannot be claimed as independently proven** from `ECONNREFUSED (111)` alone, because local socket tests cannot verify who generated the TCP `RST`.
  - The current report formatting cuts off `DIRECT_TCP_META:SUMMARY` at 300 characters and masks `GUEST_POLICY_UNAVAILABLE` (24 chars) as `[REDACTED_SECRET]`.
- **Is another live run justified right now?** **No.** Running the current script again without fixing the 300-character detail clipping, `os.stat()` errno reporting on `/.sprite/policy/network.json`, and clarifying Fly.io Sprites' raw-IP TCP denial behavior would reproduce identical inconclusive output without adding new diagnostic information.
- **Recommended Next Step:** Keep `PASS WITH CONDITIONS` / `INCONCLUSIVE` verdict rules unchanged, obtain separate approval for a tiny diagnostic-formatting patch (preserving `META`/`TOTAL` lines in the report, reporting `os.stat()` errno on `/.sprite/policy/network.json`, and preserving `GUEST_POLICY_*` labels), and confirm Fly.io Sprites' egress proxy raw-IP `RST` behavior from official documentation/support before scheduling another live test.
