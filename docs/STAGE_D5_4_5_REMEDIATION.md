# Stage D5.4.5 — Strict Egress Probe Marker Validation

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Local changes and tests in `scripts/run_d5_4_live_smoke.py` and `tests/test_d5_4_smoke_script.py` (Zero Sprites created, zero Network Policies changed, zero tokens requested, zero live tests run).

---

## 1. Issue Fixed

`classify_egress_probe()` previously used substring matching (`"EGRESS_PROBE:CONNECT_BLOCKED" in stdout`), which could misclassify an error message containing that substring, malformed/invalid errno values, duplicate/contradictory markers, or an exit code `0` marker as confirmed network isolation (`PASS`).

## 2. Strict Validation Rules Implemented

1. **Per-Line Anchored Marker Parsing:** Splits `stdout.splitlines()` and matches only lines starting with `^EGRESS_PROBE:([A-Z0-9_]+)(?:\s+(.*))?$`. Embedded substrings are ignored/inconclusive.
2. **Exact Single Marker Requirement:** Multiple or contradictory markers (e.g. duplicate `CONNECT_BLOCKED` or `CONNECT_BLOCKED` + `DNS_AMBIGUOUS`) return `INCONCLUSIVE`.
3. **Linux `errno` Validation:** `CONNECT_BLOCKED` is accepted **only** when `exit_code != 0` and the parsed `errno` is in `LINUX_BLOCKED_ERRNOS = {101, 113}` (`ENETUNREACH=101`, `EHOSTUNREACH=113` on Linux `x86_64`).
4. **HTTP & TLS Preserved:** `CONNECTED`/`CONNECTED_HTTP` markers still produce `CONNECTED` (`BLOCKED`), and `TLS_ERROR` still produces `INCONCLUSIVE`.

## 3. Changed Files

- [scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)
- [tests/test_d5_4_smoke_script.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_4_smoke_script.py)
- [docs/STAGE_D5_4_5_REMEDIATION.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_5_REMEDIATION.md)
