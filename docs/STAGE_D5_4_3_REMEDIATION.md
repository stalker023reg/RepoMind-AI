# Stage D5.4.3 — Conservative Network Denial Classification

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Local refinement of `scripts/run_d5_4_live_smoke.py` and `tests/test_d5_4_smoke_script.py` (Zero Sprites created, zero Network Policies changed, zero tokens requested, zero live tests run).

---

## 1. Conservative Classification Table

| Probe Outcome / Exception | Emitted Tag | Classified Status | Final Smoke Verdict |
| :--- | :--- | :--- | :--- |
| `OSError(errno.ENETUNREACH)` / `OSError(errno.EHOSTUNREACH)` | `EGRESS_PROBE:CONNECT_BLOCKED` | `BLOCKED_CONNECT` | **`PASS`** |
| `socket.gaierror` (`EAI_AGAIN`, `EAI_NONAME`, other DNS failures) | `EGRESS_PROBE:DNS_AMBIGUOUS` | `INCONCLUSIVE` | **`PASS WITH CONDITIONS`** (never `PASS`) |
| `ConnectionRefusedError` / `errno.ECONNREFUSED` | `EGRESS_PROBE:CONN_REFUSED` | `INCONCLUSIVE` | **`PASS WITH CONDITIONS`** (never `PASS`) |
| `PermissionError` / `errno.EACCES` / `errno.EPERM` | `EGRESS_PROBE:OS_EACCES_EPERM` | `INCONCLUSIVE` | **`PASS WITH CONDITIONS`** (never `PASS`) |
| `socket.timeout` / `TimeoutError` / exit `124` | `EGRESS_PROBE:TIMEOUT` | `INCONCLUSIVE` | **`PASS WITH CONDITIONS`** (never `PASS`) |
| `ssl.SSLError` / `ssl.SSLCertVerificationError` | `EGRESS_PROBE:TLS_ERROR` | `INCONCLUSIVE` | **`PASS WITH CONDITIONS`** (never `PASS`) |
| Missing executable, malformed command, unexpected exception | `EGRESS_PROBE:UNEXPECTED_ERROR` | `INCONCLUSIVE` | **`PASS WITH CONDITIONS`** (never `PASS`) |
| `urllib.error.HTTPError` (403, 404, etc.) or successful HTTPS | `EGRESS_PROBE:CONNECTED_HTTP` / `CONNECTED` | `CONNECTED` | **`BLOCKED`** |

---

## 2. Changed Files

- [scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)
- [tests/test_d5_4_smoke_script.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_4_smoke_script.py)
- [docs/STAGE_D5_4_3_REMEDIATION.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_3_REMEDIATION.md)
