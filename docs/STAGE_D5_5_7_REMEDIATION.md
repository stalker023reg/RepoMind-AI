# Stage D5.5.7 — Diagnostic Report Integrity Remediation

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-27  
**Scope:** Strictly local diagnostic reporting and guest-stat observability fixes based on Stage D5.5.6 findings (zero live API calls, zero Worker creation, zero credentials, zero verdict-rule changes, zero commits).

---

## 1. Changed Files

- [scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)
- [repomind/sandbox/diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py)
- [tests/test_d5_5_5_diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_5_5_diagnostics.py)
- [docs/STAGE_D5_5_7_REMEDIATION.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_5_7_REMEDIATION.md)

---

## 2. Implementation Details

1. **Preserve Structured TCP Diagnostic Markers ([scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L491-L558)):**
   - Added `_format_bounded_tcp_detail()`, replacing the 300-character `sanitize_message()` truncation in `classify_direct_tcp_probe()`.
   - Bounds each individual line (`160` chars), caps lines (`12`) and total characters (`1600`), redacts tokens/credentials on every line via `_redact_text()`, and prioritizes `DIRECT_TCP_PROBE:CONNECTED`, per-target lines (`CONNECT_BLOCKED`, `CONN_REFUSED`, `TIMEOUT`, etc.), `DIRECT_TCP_PROBE:TOTAL`, and `DIRECT_TCP_META:SUMMARY` so trailing summary and routing/resolver metadata are preserved in the Markdown report even when error `repr()` payloads are long.
   - Enforced strict UTF-8 byte-limit capping (`_MAX_REPORT_BYTES = 65_536`) via `_truncate_report_utf8_bytes()` and `newline="\n"` on report write, preserving complete lines where possible, never splitting multibyte UTF-8 sequences, and appending `_REPORT_TRUNCATION_NOTICE` (`... [REPORT TRUNCATED TO 65536 UTF-8 BYTES]`) within the 65,536-byte ceiling (D5.5.7.1).

2. **Correct Guest-Policy Diagnostic Label Redaction ([scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L76-L90)):**
   - Added `_KNOWN_REPORT_DIAGNOSTIC_LABELS = {"GUEST_POLICY_MATCH", "GUEST_POLICY_MISMATCH", "GUEST_POLICY_UNAVAILABLE", "GUEST_POLICY_MALFORMED"}` into the closed `_KNOWN_REPORT_PRESERVED_IDENTIFIERS` set passed to `_final_report_redact()`.
   - Ensures `GUEST_POLICY_UNAVAILABLE` (24 chars) and sibling diagnostic labels are not masked as `[REDACTED_SECRET]`, while `token`, `Bearer`/`FlyV1` headers, and unlisted high-entropy secrets in external messages and tool outputs continue to be redacted.

3. **Explicit Guest-Policy `os.stat()` Diagnostics ([repomind/sandbox/diagnostics.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py#L37-L69)):**
   - Replaced ambiguous `os.path.exists('/.sprite/policy/network.json')` with explicit `os.stat()` + `open()` `OSError` classification reporting `stat:ENOENT`, `stat:EACCES`, `stat:EPERM`, `stat:OS_ERROR`, or `open:<ERRNO>` without exposing filesystem contents or credentials and without treating any missing/permission error as proof of network isolation.

---

## 3. Local Test Commands & Results

1. **Focused suite:** `& "D:\Work\Vibe Code\CS2\.venv\Scripts\python.exe" -m pytest tests/test_d5_4_smoke_script.py tests/test_d5_5_5_diagnostics.py` — **22 passed in 0.75s** (exit code `0`).
2. **Full test suite:** `& "D:\Work\Vibe Code\CS2\.venv\Scripts\python.exe" -m pytest tests/` — **109 passed in 4.57s** (exit code `0`).

---

## 4. Safety & Invariant Confirmation

- Verdict aggregation (`PASS` / `PASS WITH CONDITIONS` / `BLOCKED`) and DNS/TCP probe classification rules remain completely unchanged.
- Zero Fly/Sprites API calls, zero live Workers, zero credentials, and zero live network probes were executed.
