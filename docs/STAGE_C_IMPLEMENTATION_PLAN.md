# Stage C — Architecture Decision & Implementation Plan

**Overall Recommendation:** **CONDITIONAL GO**  
Dedicated Ephemeral Fly Machines (`api.machines.dev`) on an isolated Custom-6PN Fly App (`repomind-sandbox-workers`) are feasible, cost-effective, and provide genuine Firecracker microVM isolation. However, **four concrete blockers** uncovered during Fly.io documentation verification must be resolved before implementation begins.

---

## 1. Go / Conditional-Go Justification & Unresolved Blockers

| # | Blocker / Unresolved Issue | Impact | Resolution Required Before Coding Stage C |
| :--- | :--- | :--- | :--- |
| **B1** | **Missing Fly Machines Auth Boundary in Control Plane** | Currently `cs2-intelligence-agent` only has Sprites Gateway connectors for GitHub and Gemini (`api.sprites.dev/v1/gateway/...`), and zero `FLY_API_TOKEN` or Fly Machines connector exists. | Operator provisions either (a) an app-scoped Sprites Fly Machines Gateway Connector (`repomind-sandbox-workers` only), OR (b) an external Sandbox Controller sidecar/service holding a token scoped strictly to `repomind-sandbox-workers`. |
| **B2** | **Fly `network_policies` Lack Domain/IP Allowlists & Require Restart** | Native `network_policies` only filter L4 protocol/port (`tcp`/`udp` + `port`), cannot filter `pypi.org` vs arbitrary HTTPS endpoints, and do not apply live without restarting targeted Machines. | Enforce two architectural splits: (1) default **Offline Static Analysis Mode** using prebuilt lean images (`DENY_ALL_EGRESS`); (2) when dependencies are needed, separate **Phase 1 Prep VM** (through an audited HTTP allowlist proxy) from **Phase 2 Offline Execution VM** (`DENY_ALL_EGRESS`). |
| **B3** | **API `/exec` 16 KiB Body Cap, 60s Timeout, & Unverified `config.files` Max Size** | Single `POST /machines/{id}/exec` calls cannot transfer large repo tarballs (>16 KiB) or run >60s commands cleanly (and `408` does not kill child processes). | Build a small non-root worker entrypoint runner inside the base sandbox image that handles bounded per-tool execution, and verify empirically in a staging Fly app the max inline `config.files` size vs one-time authenticated staging tarball transfer. |
| **B4** | **Empirical Verification of Strict Zero-Egress Rule Semantics** | Documentation specifies `network_policies` flips direction to default-deny once a rule exists, but exact acceptance of `"ports": []` vs non-routable egress rule during Machine boot needs staging verification. | Run a single 1-hour smoke test on a dedicated staging Fly app (`repomind-sandbox-staging`) verifying `curl https://example.com` and DNS fail inside Phase 2 while `auto_destroy` and `?force=true` terminate cleanly. |

---

## 2. Staged Implementation Roadmap (After Approval)

### Sub-Stage C1 — Infrastructure Provisioning & Network Policy Verification (No Repo Execution Yet)
1. Operator creates dedicated Fly app on isolated Custom 6PN (`fly apps create repomind-sandbox-workers --network sandbox-isolated-net`) with **zero Fly secrets** and zero Sprites connector bindings.
2. Operator provisions scoped control-plane auth (Blocker B1).
3. Empirically verify in staging: `guest` sizing tiers, max `config.files` tarball size, `auto_destroy: true`, forced `DELETE`, and Phase 2 `DENY_ALL_EGRESS` `network_policies` behavior (confirming outbound HTTP/HTTPS/DNS/6PN to `cs2-intelligence-agent` are all blocked).

### Sub-Stage C2 — Archive Sanitizer & Protocol Module (`repomind/sandbox/`)
Implement offline-testable modules inside `repomind/sandbox/` (with unit tests mocking Fly Machines API):
1. `repomind/sandbox/models.py` — `SandboxResourceLimits`, `SandboxJobRequest`, `ToolExecutionResult`, `SandboxJobResponse`.
2. `repomind/sandbox/archive.py` — streaming GitHub tarball fetcher + strict sanitizer (50 MB compressed / 200 MB extracted / 20x ratio / 20k files / path traversal / symlink stripping / `.git/hooks` stripping).
3. `repomind/sandbox/controller.py` — Fly Machines API client wrapper (`create_machine`, `wait_for_exit`, `force_destroy`, `sandbox_jobs` SQLite tracking + orphan sweeper).

### Sub-Stage C3 — Worker Base Images & Evidence Integration
1. Build lean, non-root sandbox worker images (`repomind-worker-python`, `repomind-worker-ts`, `repomind-worker-solidity`) with preinstalled audited tools + bounded JSON runner script.
2. Wire `SandboxJobResponse` outputs through `EvidenceValidator` / `MemoryStore` so tool findings require pinned-SHA file/line verification before reaching `VERIFIED` state.
3. Add `repomind run --repo OWNER/REPO` gated behind explicit CLI confirmation / `--execute-in-sandbox` flag and `settings.sandbox_available=True` ONLY once C1–C3 checks pass.

---

## 3. Acceptance Criteria Before Stage C Production Use

- [ ] `cs2-intelligence-agent` Sprite holds zero `worker` write privileges and zero worker machines can reach `api.sprites.dev/v1/gateway/...`.
- [ ] Phase 2 Execution VM fails outbound `curl`, raw TCP, DNS exfiltration, and `.internal` 6PN pings in automated security verification tests.
- [ ] Path-traversal, symlink-escape, and tar-bomb unit tests pass 100% in `ArchiveSanitizer`.
- [ ] Simulated job timeout triggers forced `DELETE /machines/{id}?force=true` and leaves `0` orphaned Machines.
- [ ] Existing 44 Stage A/B tests continue passing (`sandbox_available=False` preserved for dry-run `plan` mode).
