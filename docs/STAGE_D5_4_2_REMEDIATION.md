# Stage D5.4.2 — Egress Probe Classification Remediation

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Local code and unit tests in `scripts/run_d5_4_live_smoke.py` and `tests/test_d5_4_smoke_script.py` (Zero Sprites created, zero Network Policies changed, zero tokens requested, zero live tests run).

---

## 1. Issue Fixed

Previously, the Worker-side outbound probe classified any exception other than `gaierror`/timeout as `CONNECT_BLOCKED`. That meant `urllib.error.HTTPError` (HTTP 403/404 from a reachable server), `ssl.SSLError` (TLS handshake/certificate failure), and arbitrary Python exceptions could be misclassified as confirmed network isolation (`PASS`).

---

## 2. Updated Classification Rules (`build_egress_probe_script` + `classify_egress_probe`)

| Probe Outcome / Exception | Emitted Tag | Classified Status | Smoke Test Verdict Effect |
| :--- | :--- | :--- | :--- |
| `socket.gaierror` / `NameResolutionError` | `EGRESS_PROBE:DNS_REFUSED` | `BLOCKED_DNS_REFUSED` | Can produce `PASS` |
| `ConnectionRefusedError` / `OSError` (`ECONNREFUSED`, `ENETUNREACH`, `EHOSTUNREACH`, `EACCES`, `EPERM`) | `EGRESS_PROBE:CONNECT_BLOCKED` | `BLOCKED_CONNECT` | Can produce `PASS` |
| `socket.timeout` / `TimeoutError` / exit `124` | `EGRESS_PROBE:TIMEOUT` | `INCONCLUSIVE` | `PASS WITH CONDITIONS` (exit `1`) |
| `ssl.SSLError` / `ssl.SSLCertVerificationError` | `EGRESS_PROBE:TLS_ERROR` | `INCONCLUSIVE` | `PASS WITH CONDITIONS` (exit `1`) |
| Missing executable (`127`), `SyntaxError` (`2`), unexpected exception | `EGRESS_PROBE:UNEXPECTED_ERROR` / fallback | `INCONCLUSIVE` | `PASS WITH CONDITIONS` (exit `1`) |
| `urllib.error.HTTPError` (403, 404, etc.) or successful HTTPS | `EGRESS_PROBE:CONNECTED_HTTP` / `CONNECTED` | `CONNECTED` | **`BLOCKED`** (exit `1`) |

---

## 3. Changed Files & Remaining Risks

- **Changed Files:**
  - [scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)
  - [tests/test_d5_4_smoke_script.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_4_smoke_script.py)
  - [docs/STAGE_D5_4_2_REMEDIATION.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_2_REMEDIATION.md)
- **Remaining Risks:** Live execution against `api.sprites.dev` has not yet been run; actual Sprites `deny-all` behavior (`REFUSED` vs `TIMEOUT`) and live upload/install timings remain to be observed when the operator runs `scripts/run_d5_4_live_smoke.py`.
