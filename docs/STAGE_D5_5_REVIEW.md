# Stage D5.5 — Direct TCP Egress Verification Review

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Local implementation and mocked unit tests only (zero live Sprites, zero API calls, zero token requests, zero policy modifications).

---

## 1. What Changed

- **[scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py):**
  - Added bounded IPv4 literal constants `DIRECT_TCP_TEST_IPS = ("1.1.1.1", "8.8.8.8", "9.9.9.9")`, `DIRECT_TCP_TEST_PORT = 443`, and `DIRECT_TCP_TIMEOUT_SECONDS = 2.0`.
  - Added `_validate_ipv4_targets()` and `build_direct_tcp_probe_script()` to validate non-empty, duplicate-free canonical IPv4 targets, port range `1..65535`, and finite timeout in `(0, 15.0]` without silent coercion, and test raw `socket.socket(AF_INET, SOCK_STREAM).connect((ip, 443))` without DNS or application data.
  - Added `classify_direct_tcp_probe()` with strict per-line marker parsing (`DIRECT_TCP_PROBE:...`), rejecting any unexpected non-marker stdout line or non-empty stderr (except `CONNECTED`, which is always fatal), validating canonical IPv4 literal, expected IP set, fixed `expected_port == DIRECT_TCP_TEST_PORT == 443` (rejecting any other `expected_port` with `ValueError`), and Linux `errno` `{101, 113}`.
  - Integrated the direct TCP probe as step 10 in `run_d5_4_smoke()` while keeping the existing DNS/HTTPS probe (`build_egress_probe_script()` / `classify_egress_probe()`) intact.
  - Updated verdict aggregation so that **any** `CONNECTED` result from either probe always forces `BLOCKED` (exit `1`), while `PASS` (exit `0`) requires verified cleanup, zero errors, and `BLOCKED_CONNECT` proof without weakening conservative `INCONCLUSIVE` handling.
- **[tests/test_d5_4_smoke_script.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_4_smoke_script.py):**
  - Added `test_d5_5_direct_tcp_probe_classification_cases`, `test_d5_5_smoke_integration_tcp_verdict_and_cleanup`, `test_d5_5_1_strict_direct_tcp_validation_and_config`, and `test_d5_5_2_enforce_fixed_tcp_port_443` covering all required classification, strict output, fixed-port, and configuration validation cases.

---

## 2. How Direct TCP Verification Works

1. The Control Plane generates a short inline Python probe via `build_direct_tcp_probe_script()`, validating with `ipaddress.ip_address()` that every target is an IPv4 literal (no hostnames).
2. Inside the Worker Sprite (under the unchanged `DENY_ALL_EGRESS_RULES`: `{"domain": "*", "action": "deny"}`), the probe opens an `AF_INET` `SOCK_STREAM` socket with a `2.0s` timeout and calls `connect((ip, 443))` for each of `1.1.1.1`, `8.8.8.8`, and `9.9.9.9`, closing each socket immediately in `finally`.
3. No DNS resolution (`getaddrinfo`), HTTP requests, TLS handshakes, or application payloads are sent.
4. Each target emits exactly one `DIRECT_TCP_PROBE:<TAG> <ip> <port> ...` line, and the script exits `1` if any target failed.

---

## 3. Error Classification

| Observed Condition | Classification | Impact on Verdict |
|---|---|---|
| `connect()` succeeds on **any** target IP | `CONNECTED` | Always `BLOCKED` (exit `1`), even if other targets fail |
| All expected IPs emit `CONNECT_BLOCKED` with Linux `errno` `101` (`ENETUNREACH`) or `113` (`EHOSTUNREACH`) and `exit_code != 0` | `BLOCKED_CONNECT` | Eligible for `PASS` (exit `0`) if all other checks & cleanup pass |
| `socket.timeout` / `TimeoutError` | `INCONCLUSIVE` | Prevents `PASS` (`PASS WITH CONDITIONS`, exit `1`) |
| `ConnectionRefusedError` / `ECONNREFUSED` | `INCONCLUSIVE` | Prevents `PASS` |
| `PermissionError` / `EACCES` / `EPERM` | `INCONCLUSIVE` | Prevents `PASS` |
| `ssl.SSLError`, `socket.gaierror`, `UNEXPECTED_ERROR` | `INCONCLUSIVE` | Prevents `PASS` |
| Conflicting target results (e.g. `CONNECT_BLOCKED` + `TIMEOUT`) | `INCONCLUSIVE` | Prevents `PASS` |
| Missing IP, duplicate IP, embedded/malformed line, invalid `errno`, `exit_code == 0`, missing executable (`127`) | `INCONCLUSIVE` | Prevents `PASS` |

---

## 4. Sprites Network Policy Limitations

Inspection of `sprites-py==0.7.2` (`sprites/policy.py` and `sprites/types.py`) shows:
- `PolicyRule` only exposes `domain`, `action` (`"allow"` | `"deny"`), and `include` — there is no explicit IP/CIDR rule primitive in the SDK.
- An empty rule list defaults to **unrestricted** outbound access; explicit `{"domain": "*", "action": "deny"}` is mandatory.
- While Sprites documentation states that `"domain": "*", "action": "deny"` also blocks raw IP-literal connections at the infrastructure level, **a domain-based rule must never be assumed to block IP-level egress without empirical verification** inside the live Sprite.

---

## 5. Remaining Security Uncertainties

1. **IPv6 & Non-443 Ports / UDP:** This probe checks IPv4 TCP port `443` on three public anycast IPs (`1.1.1.1`, `8.8.8.8`, `9.9.9.9`). It does not exhaustively test IPv6, arbitrary TCP ports, UDP, or ICMP egress.
2. **Live Verification Pending:** D5.5 has been verified locally with mocked `socket` and `MockSpritesClient`; live infrastructure confirmation requires an explicitly authorized smoke run.
3. **Host/Local Resolver Behavior:** If the Worker's DNS probe continues to return `DNS_AMBIGUOUS -3`, only an unambiguous `ENETUNREACH` / `EHOSTUNREACH` from the direct TCP probe can establish socket-level isolation.
