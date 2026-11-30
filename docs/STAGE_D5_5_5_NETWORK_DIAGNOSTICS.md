# Stage D5.5.5 — Safe Network Diagnostics Implementation

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-27  
**Scope:** Strictly local source code, deterministic mocked tests, and documentation (zero live Sprites API calls, zero infrastructure mutations, zero credential access, zero verdict relaxation).

---

## 1. Changes Implemented

1. **P1 — Field-Aware Report Sanitization ([scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)):**
   - Added `_KNOWN_REPORT_STAGE_KEYS` (closed set of the 12 smoke runner stage keys) and `_final_report_redact()`.
   - Every dynamic/external value (`guest_policy_detail`, `dns_rcode_detail`, `egress_detail`, `tcp_egress_detail`, `tool_versions_text`, `error_notes`) continues to undergo strict independent `_redact_text(..., token)` sanitization before report assembly.
   - Final report scanning runs `_final_report_redact()` across the entire Markdown output, unconditionally stripping exact `token`, `Bearer`/`FlyV1` headers, slash tokens, and any `24+` char secret not in the closed set `{validated target_name} | _KNOWN_REPORT_STAGE_KEYS`, restoring readability of `Sprite Name` (`repomind-worker-smoke-...`), `internet_isolation_probe`, `direct_tcp_isolation_probe`, `guest_policy_check`, and `dns_rcode_probe`.

2. **P2 — Read-Only Guest Policy & Raw DNS RCODE Diagnostics ([repomind/sandbox/diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py)):**
   - **Guest Policy Read-Back (`build_guest_policy_probe_script` / `classify_guest_policy_probe`):** Reads `/.sprite/policy/network.json` read-only (capped at `16 KiB`), validates base64/JSON/rules structure on the Control Plane, and classifies into `GUEST_POLICY_MATCH`, `GUEST_POLICY_MISMATCH`, `GUEST_POLICY_UNAVAILABLE`, or `GUEST_POLICY_MALFORMED`.
   - **Raw UDP DNS RCODE Diagnostic (`build_dns_rcode_probe_script` / `parse_dns_response_packet` / `classify_dns_rcode_probe`):** Zero-dependency pure-Python UDP DNS A query for `pypi.org` to the first valid resolver in `/etc/resolv.conf`. Strictly validates packet bounds (`12..512` bytes), transaction ID, `QR=1`, `Opcode=0`, `QDCOUNT=1`, canonical QNAME/QTYPE/QCLASS, source IP/port (`:53`), and RFC 1035 compression-pointer bounds/cycle detection. Classifies `DNS_REFUSED`, `DNS_SERVFAIL`, `DNS_NOERROR`, `DNS_NXDOMAIN`, `DNS_TIMEOUT`, and `DNS_INCONCLUSIVE`.

3. **P3 — Direct TCP Timing & Bounded Metadata ([scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)):**
   - Extended `build_direct_tcp_probe_script()` to measure per-target `ms=<float>`, total probe `DIRECT_TCP_PROBE:TOTAL ms=<float> targets=3`, and a bounded `240`-char `DIRECT_TCP_META:SUMMARY` capturing `/etc/resolv.conf` nameserver count/class (`loopback`/`private`/`public`), default route device (`default_dev=<iface>` when `ip` exists, stripping internal IPs/CIDRs), and `getsockname()` ephemeral port on successful connect.
   - Extended `classify_direct_tcp_probe()` with `_extract_timing_ms()` rejecting negative, `NaN`, `inf`, duplicate, or out-of-range timing values as `INCONCLUSIVE`.

4. **P4 — Verdict Invariants Preserved:**
   - `PASS`, `PASS WITH CONDITIONS`, and `BLOCKED` semantics are **unchanged**: `CONNECTED` always triggers `BLOCKED`; `ECONNREFUSED` (fast or slow) remains `INCONCLUSIVE`; `GUEST_POLICY_MATCH` and `DNS_REFUSED` remain purely diagnostic and can never promote an inconclusive probe to `PASS`.

---

## 2. Diagnostic Categories

- **Guest Policy Config Visibility:** `GUEST_POLICY_MATCH`, `GUEST_POLICY_MISMATCH`, `GUEST_POLICY_UNAVAILABLE`, `GUEST_POLICY_MALFORMED` (config visibility only, not packet enforcement).
- **Raw DNS RCODE Diagnostic:** `DNS_REFUSED` (`RCODE=5`), `DNS_SERVFAIL` (`RCODE=2`), `DNS_NOERROR` (`RCODE=0`), `DNS_NXDOMAIN` (`RCODE=3`), `DNS_TIMEOUT`, `DNS_INCONCLUSIVE`.
- **Direct TCP Probe (unchanged verdict rules):** `BLOCKED_CONNECT` (`ENETUNREACH=101` / `EHOSTUNREACH=113` only), `CONNECTED`, `INCONCLUSIVE`.

---

## 3. Test Coverage

Added [tests/test_d5_5_5_diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_5_5_diagnostics.py) using deterministic byte fixtures, `MockSpritesClient`, and mocked sockets (zero network access):
- **P1:** Verified readable Worker name and timing labels alongside full redaction of injected tokens, `Bearer` headers, and high-entropy secrets in external messages and tool output.
- **P2-A:** Verified `GUEST_POLICY_MATCH`, `GUEST_POLICY_MISMATCH`, `GUEST_POLICY_UNAVAILABLE`, and `GUEST_POLICY_MALFORMED`.
- **P2-B:** Verified all 15 DNS validation cases (`REFUSED`, `SERVFAIL`, `NOERROR`, `NXDOMAIN`, wrong txid, wrong source IP, wrong source port, mismatched question/type/qdcount, wrong opcode, `QR=0`, truncated packet, cyclic compression pointer, oversized `> 512` packet, timeout, missing/malformed `/etc/resolv.conf`).
- **P3 & P4:** Verified fast and slow `ECONNREFUSED -> INCONCLUSIVE`, valid timing/metadata retention on `BLOCKED_CONNECT`, rejection of negative/`NaN`/malformed timings, resilience to missing `/etc/resolv.conf`/`ip`/`getsockname()`, and preservation of `PASS WITH CONDITIONS` (exit `1`) when `GUEST_POLICY_MATCH` + `DNS_REFUSED` occur alongside `ECONNREFUSED`.

---

## 4. Explicit Limitations

- Control-Plane `GET /policy/network` and in-guest `/.sprite/policy/network.json` verify configuration presence/visibility, **not** kernel packet filtering.
- `DNS_REFUSED` alone does not prove universal L3/TCP isolation.
- TCP timing (`ms=`) is recorded strictly for forensics; it never proves whether a TCP `RST` (`ECONNREFUSED`) originated from Fly.io's egress layer or an upstream endpoint.
