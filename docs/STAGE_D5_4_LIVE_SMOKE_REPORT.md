# Stage D5.4 — Authorized Live Path A Smoke Test Report

**Run ID:** `72d35956e2ce`  
**Started At (UTC):** `2026-11-27T14:25:19.567423+00:00`  
**Sprite Name:** `repomind-worker-smoke-8bc7d30b`  
**Total Elapsed Time:** `35.391s` / `180s` deadline  
**Final Verdict:** **`PASS WITH CONDITIONS`**

## 1. Verification Summary
- **Deny-All Policy Config Verified (Control-Plane API Read-Back):** `True`
- **Guest Policy Config Visibility (`/.sprite/policy/network.json`):** `[REDACTED_SECRET]` (Guest policy unavailable: missing)
- **Wheels Uploaded & Verified:** `19` (`remote_hashes_ok=True`)
- **Offline Installation (`/home/sprite/.repomind-tools`):** `True`
- **DNS RCODE Diagnostic (UDP, never sole proof of isolation):** `DNS_REFUSED` (DNS_REFUSED from 10.0.0.2:53 (rcode=5 qd=1 an=0))
- **Internet Isolation Probe (DNS/HTTPS):** `INCONCLUSIVE` (Ambiguous DNS failure (inconclusive, never PASS): EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror(-3, 'Temporary failure in name resolution'))
- **Direct TCP Isolation Probe (IPv4/443):** `INCONCLUSIVE` (Direct TCP probe CONN_REFUSED (inconclusive, never PASS): DIRECT_TCP_PROBE:CONN_REFUSED 1.1.1.1 443 111 ms=0.17 ConnectionRefusedError(111, 'Connection refused')
DIRECT_TCP_PROBE:CONN_REFUSED 8.8.8.8 443 111 ms=0.04 ConnectionRefusedError(111, 'Connection refused')
DIRECT_TCP_PROBE:CONN_REFUSED 9.9.9.9 443 111 ms=0.03 ConnectionRefusedError(111, 'Connectio)
- **Worker Destroyed & Verified Absent:** `True`

## 2. Verified Tool Versions
```text
ruff 0.17.6
bandit 1.9.4
  python version = 3.13.17 (main, Nov  9 2026, 15:40:49) [GCC 15.2.0]
mypy 2.4.1 (compiled: yes)
pytest 9.2.0
```

## 3. Per-Stage Timings (seconds)
- `preflight_list`: `0.922s`
- `create_sprite`: `0.281s`
- `apply_and_verify_policy`: `0.406s`
- `upload_wheels`: `15.719s`
- `verify_remote_hashes`: `0.485s`
- `offline_install`: `13.593s`
- `verify_tools`: `1.266s`
- `guest_policy_check`: `0.406s`
- `dns_rcode_probe`: `0.406s`
- `internet_isolation_probe`: `0.5s`
- `direct_tcp_isolation_probe`: `0.454s`
- `cleanup_and_verify`: `0.953s`
