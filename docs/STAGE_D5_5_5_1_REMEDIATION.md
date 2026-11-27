# Stage D5.5.5.1 — Strict Diagnostics Remediation

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-27  
**Scope:** Local-only strict parser hardening and deterministic regression tests (zero live API calls, zero infrastructure mutations, zero credential access, zero verdict-rule changes).

---

## 1. Remediations Implemented

1. **HIGH-01 — Strict Guest Policy Normalization ([repomind/sandbox/diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py)):**
   - Updated `_normalize_policy_rules()` to whitelist only `{"domain", "action", "include"}`, reject unknown/extra keys, reject empty rule objects, reject non-string or empty values, and validate `action in {"allow", "deny"}`.
   - Added `_reject_duplicate_json_keys` (`object_pairs_hook`) in `json.loads()` so duplicate JSON object keys raise `_DuplicateJSONKeyError` -> `GUEST_POLICY_MALFORMED`.
   - Enforced `exit_code == 0` before accepting a `JSON` marker as `GUEST_POLICY_MATCH` or `GUEST_POLICY_MISMATCH`.

2. **HIGH-02 — Strict DNS Process Exit Handling ([repomind/sandbox/diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py)):**
   - Updated `classify_dns_rcode_probe()` to require `exit_code == 0` before accepting any marker (`RESPONSE` or `TIMEOUT`), returning `DNS_INCONCLUSIVE` on any non-zero exit status while preserving existing `stderr` and malformed-output checks.

3. **MEDIUM-01 — Strict DNS Packet Completeness ([repomind/sandbox/diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py)):**
   - Updated `parse_dns_response_packet()` to reject responses with the DNS `TC` (truncated) bit set (`(flags >> 9) & 1 != 0`).
   - Enforced `pos == len(pkt)` after parsing all declared questions and resource records so unexplained trailing bytes are rejected as invalid (`DNS_INCONCLUSIVE`).

4. **MEDIUM-02 — Require Complete TCP Diagnostic Summary ([scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)):**
   - Updated `classify_direct_tcp_probe()` and added `_extract_targets_count()` so `BLOCKED_CONNECT` requires:
     - Exactly one `DIRECT_TCP_PROBE:TOTAL` line with valid finite non-negative `ms=<float>` and integer `targets=<int>` equal to `len(expected_ips)`.
     - Exactly one valid per-target `CONNECT_BLOCKED` line for every expected IP, each containing exact fixed port `443`, Linux `errno in {101, 113}`, and a single valid finite non-negative `ms=<float>`.
   - Preserved `CONNECTED` precedence, fixed port `443` enforcement, and conservative `ECONNREFUSED -> INCONCLUSIVE` behavior.

---

## 2. Changed Files

- [repomind/sandbox/diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py)
- [scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)
- [tests/test_d5_4_smoke_script.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_4_smoke_script.py)
- [tests/test_d5_5_5_diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_5_5_diagnostics.py)
- [docs/STAGE_D5_5_5_1_REMEDIATION.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_5_5_1_REMEDIATION.md)

---

## 3. Verdict & Safety Invariants Confirmed

- `GUEST_POLICY_MATCH` alone and `DNS_REFUSED` alone never promote a verdict to `PASS`.
- `ECONNREFUSED` remains `INCONCLUSIVE`.
- Any outbound TCP/HTTPS `CONNECTED` or cleanup failure prevents `PASS`.
- Existing `PASS` / `PASS WITH CONDITIONS` / `BLOCKED` semantics and exit codes are unchanged.
