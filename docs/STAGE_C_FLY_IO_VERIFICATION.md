# Stage C — Official Fly.io Capabilities Verification

**Status:** Feasibility & Architecture Verification Only (Zero Machines provisioned, zero credentials requested)  
**Target Platform:** Fly.io Machines (`api.machines.dev`) & Custom Private Networks (`6PN`)

---

## 1. Summary Matrix of Verified Capabilities

| Capability | Status | Official Documentation Reference | Verified Behavior & Constraints |
| :--- | :--- | :--- | :--- |
| **Machine Lifecycle (`create`, `start`, `stop`, `delete`, `auto_destroy`)** | **VERIFIED** | `https://fly.io/docs/machines/api/machines-resource/` | `POST /v1/apps/{app_name}/machines`, `DELETE /v1/apps/{app_name}/machines/{machine_id}` (requires `stopped` state unless `?force=true`). `config.auto_destroy: true` destroys Machine when entrypoint exits. |
| **Compute & Disk Sizing (`guest`, `rootfs`)** | **VERIFIED** | `https://fly.io/docs/machines/api/machines-resource/` | `config.guest` sets `cpu_kind` (`shared` \| `performance`), `cpus`, and `memory_mb`. `config.rootfs` overrides root filesystem capacity (in MB) using ephemeral VM storage when no persistent Fly Volume is attached. |
| **Command Execution (`POST /machines/{id}/exec`)** | **VERIFIED WITH LIMITS** | `https://fly.io/docs/machines/api/machines-resource/` | `POST /v1/apps/{app_name}/machines/{machine_id}/exec` runs `command: [...]` or `cmd`, returning `stdout`, `stderr`, `exit_code`, `exit_signal`. **Hard limits:** request body ~16 KiB; `timeout` max `60` seconds; `408 deadline_exceeded` does **not** automatically kill orphaned processes inside the Machine. |
| **Startup File Injection (`config.files`)** | **VERIFIED WITH UNCERTAINTY** | `https://fly.io/docs/machines/api/machines-resource/` | `config.files` accepts `guest_path` + base64 `raw_value` (or `secret_name`). Exact upper payload limit for multi-megabyte archives via `POST /machines` is **UNVERIFIED** experimentally. |
| **Fly Machines Network Policies (`network_policies`)** | **VERIFIED WITH MAJOR CONSTRAINTS** | `https://fly.io/docs/machines/api/network-policies/` | Implemented via host `nftables`. Adding an `egress` or `ingress` rule flips that direction to **default-deny**. Targets `{ "all": true }`, `machines`, or `metadata` selectors. **Constraints:** (1) Filters by `protocol` (`tcp`/`udp`) and `port` ONLY — **does NOT filter by domain name or external CIDR/IP prefix**; (2) **Requires Machine restart/redeploy** after policy changes to take effect; (3) Does not govern Fly Proxy ingress traffic. |
| **Private Network App Isolation (`6PN` Custom Private Networks)** | **VERIFIED** | `https://fly.io/docs/networking/custom-private-networks/` & `https://fly.io/docs/reference/private-networking/` | Apps share the org's WireGuard-backed 6PN mesh (`.internal` DNS) by default, **but** an app created on a Custom Private Network (`fly apps create --network <name>`) cannot reach apps on other 6PN networks unless explicitly bridged via Flycast/`fly-replay`. |
| **Secrets & Environment Variables** | **VERIFIED** | `https://fly.io/docs/reference/app-security/` | `fly secrets` injects decrypted secrets into Machine env vars at boot via Fly's host agent; plain `config.env` carries non-secret vars. Workers created in a dedicated sandbox app without `fly secrets` receive **zero** secrets. |
| **Cloud Metadata Endpoint (`169.254.169.254`)** | **VERIFIED ARCHITECTURAL DIFFERENCE** | `https://fly.io/docs/reference/app-security/` | Fly.io does **not** expose an AWS/GCP-style unauthenticated `169.254.169.254` IAM credential service inside Machines; Machine secrets and API auth are handled externally via Fly host agent/control plane. (Note: `fdaa::3` is internal 6PN DNS when attached to 6PN.) |
| **Pricing & Machine Presets** | **VERIFIED** | `https://fly.io/docs/about/pricing/` | Per-second compute billing with zero idle compute when destroyed (`auto_destroy` / `DELETE`). Baseline US presets listed in Section 3 below; exact per-region pricing varies slightly by region. |

---

## 2. Control Plane Context Observed Inside `cs2-intelligence-agent`

Direct read-only inspection inside the active Fly.io Sprite (`cs2-intelligence-agent`) confirmed:
1. Host OS: `Linux cs2-intelligence-agent 6.12.118-fly x86_64` running unprivileged `uid=1001(sprite)`.
2. Root filesystem: `99G` overlay (`43M` used), `~15.9 GB` RAM (`7.2 GB` available).
3. Local containerization runtimes: **Docker, Podman, Bubblewrap (`bwrap`), and Firejail are NOT installed.** Only `/usr/bin/unshare` and `/usr/bin/nsenter` exist inside the Sprite.
4. Credential boundary: Inside `cs2-intelligence-agent`, tokenless Sprites Gateway routes exist for GitHub (`api.sprites.dev/v1/gateway/github/...`) and Gemini (`api.sprites.dev/v1/gateway/gemini/...`), while **no Fly Machines (`api.machines.dev`) connector or `FLY_API_TOKEN` currently exists** inside the Sprite.

---

## 3. Baseline Fly.io Pricing Reference (Verified vs Estimated)

### Documented Official Baseline Rates (`https://fly.io/docs/about/pricing/`, Ashburn/Secaucus baseline)
- **Compute (`shared-cpu`):**
  - `shared-cpu-1x` / 256 MB RAM: `$2.19/mo` (~`$0.0030/hr`, billed per second)
  - `shared-cpu-1x` / 512 MB RAM: `$3.69/mo`
  - `shared-cpu-1x` / 1 GB RAM: `$6.70/mo` (~`$0.0093/hr`)
  - `shared-cpu-2x` / 512 MB–2 GB: ~`$4.39` to `$13.39/mo`
- **Compute (`performance`):**
  - `performance-1x` / 2 GB RAM: `$33.00/mo` (~`$0.0458/hr`)
  - `performance-2x` / 4 GB RAM: `$66.00/mo` (~`$0.0917/hr`)
- **Additional RAM:** `$6.00 / GB / month` (billed per second while running).
- **Stopped Machine rootfs storage:** ~`$0.15 / GB / month` (eliminated completely when ephemeral Machines are destroyed via `auto_destroy` / `DELETE`).
- **Egress bandwidth & registry pull costs:** Region-dependent and NOT hardcoded here (**UNVERIFIED** without per-region Fly billing sheet).

---

## 4. Documented Limitations & Unresolved Verification Items

1. **No Domain / External IP Filtering in Native Fly `network_policies`:** Rules accept `protocol` (`tcp`/`udp`) and `port` only. Restricting Phase 1 dependency installation to specific registries (`pypi.org`, `registry.npmjs.org`) **cannot** rely on Fly `network_policies` alone — it requires either an allowlisting egress proxy controlled by the Sandbox Controller or skipping arbitrary network installs in favor of offline-capable prebuilt language images + lockfile-verified control-plane caching.
2. **Policy Mutation Requires Restart:** Creating/updating `network_policies` does **not** affect an already-running Machine without restarting it (`https://fly.io/docs/networking/custom-private-networks/` / `network-policies`). Two-phase isolation therefore requires either two separate Machines (prep -> snapshot -> offline runner) or a documented stop -> attach policy -> restart transition.
3. **Max Size of `config.files` & Snapshot Transfer Path:** Because `POST /exec` body limit is ~16 KiB and `config.files` upper size limit for inline base64 tarballs is **UNVERIFIED** in public API tables, staging tests must verify max `config.files` payload vs pulling/pushing bounded snapshots over a private/ephemeral channel.
4. **Control-Plane Fly API Access Missing Today:** Running `api.machines.dev` requires a scoped `FLY_API_TOKEN` (never stored inside untrusted workers and currently absent from the Sprite). A Fly Machines connector or external Sandbox Controller service is required before Stage C execution begins.
5. **Exact Behavior of Zero-Port Egress Rule:** Whether Fly `network_policies` accepts `"ports": []` vs minimal non-routable port rule to enforce total egress deny on Phase 2 VMs must be verified empirically in a staging app before production deployment.
