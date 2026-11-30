# Stage C1 — Network Isolation Verification Report

**Status:** **NOT EXECUTED** *(Blocked prior to provisioning by Section 2 Credential & Scope Gate)*  
**Target App:** `repomind-sandbox-workers` (not yet created)

---

## 1. Pre-Provisioning Diagnostic Observations (Executed)

| Target | Command / Check | Observed Output | Security Implication |
| :--- | :--- | :--- | :--- |
| `cs2-intelligence-agent` | `cat /.sprite/policy/network.json` | `No such file or directory` | Control-plane Sprite currently has no DNS/domain egress restriction file mounted. |
| `cs2-intelligence-agent` | `curl -s https://api.sprites.dev/v1/gateway/list` | Both `gemini` and `github` connectors show `"access_policy": {"allow_all": true}` | Any sibling Sprite in org `stalker` would inherit connector access unless `allow_all` is revoked. |

---

## 2. Planned Network Isolation Verification Matrix (Pending C1 Unblock)

Zero Fly Machines were launched and zero connectivity probes were executed against worker VMs. The following required checks remain **PENDING / NOT EXECUTED**:

| # | Required Verification | Planned Test Inside Ephemeral Diagnostic Worker | Current Status |
| :--- | :--- | :--- | :--- |
| 1 | **6PN Isolation from Main Sprite** | Attempt DNS lookup & TCP probe to `cs2-intelligence-agent.internal` / org `6PN` IPv6 addresses from worker on Custom Private Network | **NOT EXECUTED (Blocked)** |
| 2 | **Sprites Connector Blocking** | Attempt `GET https://api.sprites.dev/v1/gateway/github/PG2t1PXTaoAdIEnbSBHaAQ/user` and `.../gateway/list` from worker | **NOT EXECUTED (Blocked)** |
| 3 | **Fly Internal Services Blocking** | Verify worker cannot reach `_api.internal:4280` or unauthorized `.internal` endpoints | **NOT EXECUTED (Blocked)** |
| 4 | **Deny-All Egress (TCP / UDP / DNS)** | Apply Fly `network_policies` deny-all egress rule; probe outbound HTTPS (`tcp/443`), raw TCP, raw UDP, and external DNS (`1.1.1.1:53` / `A` lookups) and confirm all fail; verify Machine still boots cleanly | **NOT EXECUTED (Blocked)** |
| 5 | **Policy Behavior After Machine Restart** | Update/attach `network_policies`, verify live Machine vs restarted Machine rule enforcement (`nftables` propagation only after restart per Fly docs) | **NOT EXECUTED (Blocked)** |
| 6 | **Public Inbound Disabled** | Verify `services` / Fly Proxy public IPs are unassigned (`flyctl ips list -a repomind-sandbox-workers` returns empty) so worker cannot be reached from the internet | **NOT EXECUTED (Blocked)** |

---

## 3. Documented Policy Caveats Carried Forward

- **A TCP `443` rule is NOT a domain allowlist:** Native Fly Machines `network_policies` evaluate L4 `protocol` + `port` only (`https://fly.io/docs/machines/api/network-policies/`). Any future Phase 1 dependency installation must NOT claim domain restriction unless mediated by an independently verified allowlisting HTTP proxy.
- **No silent weakening:** Once provisioning is unblocked, if strict default-deny egress interferes with Machine startup or healthchecks, exact failure behavior will be reported rather than relaxing egress rules.
