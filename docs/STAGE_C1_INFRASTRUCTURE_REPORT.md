# Stage C1 — Infrastructure & Credential Scope Report

**Final Verdict:** **NO-GO** *(Provisioning halted cleanly at Section 2 Credential & Scope Inspection Gate)*  
**Target Sandbox App (Not Created):** `repomind-sandbox-workers`  
**Control Plane Sprite Inspected:** `cs2-intelligence-agent` (`sprite-ee1ad8e2-c71f-4e0a-a3fd-3a96951fdb57`, org `stalker`)  
**Costs Incurred:** `$0.00` (zero Fly Apps, Volumes, or Fly Machines created)

---

## 1. Executive Summary

Before executing any Fly.io infrastructure provisioning (`fly apps create`, `network_policies`, or test Machine deployment), a mandatory read-only inspection of available credentials, CLIs, and Sprites Gateway connectors was performed.

**Provisioning was intentionally stopped** because:
1. **No Fly Machines (`api.machines.dev`) token or Fly Machines Sprites Connector is currently available** (local `flyctl` is logged out, and Sprites Gateway only exposes `github` and `gemini` connectors).
2. **Both existing Sprites Connectors (`github` and `gemini`) currently enforce `"access_policy": {"allow_all": true}`**, and the GitHub connector carries broad `read:org,repo` OAuth scopes.

In accordance with Section 2 (*"If the available connector grants broader permissions than necessary, STOP and report the issue before provisioning"* and *"Do not assume that an organization-scoped token is application-scoped"*), no Fly App or Machine was created.

---

## 2. Observed Permissions & Environment Inventory

### A. Local Windows Control Host
- **`sprite.exe`:** Authenticated to `https://api.sprites.dev` organization `stalker` (`via fly.io login: stalker023rus@gmail.com`). Holds organization-level Sprite management (`create`, `exec`, `destroy`, `api` on `api.sprites.dev`), **not** `api.machines.dev` app/network management.
- **`flyctl.exe v0.4.71` (`C:\Users\stalk\.fly\bin\flyctl.exe`):** Installed, **not authenticated**:
  - `flyctl auth whoami` -> `Error: no access token available. Please login with 'flyctl auth login'`
  - `flyctl orgs list` -> `Error: no access token available. Please login with 'flyctl auth login'`
  - `flyctl apps list` -> `Error: no access token available. Please login with 'flyctl auth login'`

### B. Inside Control-Plane Sprite (`cs2-intelligence-agent`)
- **CLI availability:** Neither `fly` nor `flyctl` is installed (`which: no fly`, `which: no flyctl`).
- **Sprites auth:** `/home/sprite/.sprites` does not exist; `/.sprite/bin/sprite org list` reports `No organizations found in config... No authentication found.`
- **Environment variables:** Zero raw tokens (`env | sort` contains only standard path/runtime variables and `SPRITE_STORAGE_DRIVER=sbd`).
- **Sprite network policy:** `cat /.sprite/policy/network.json` returned `No such file or directory` (no restrictive domain egress policy currently mounted on `cs2-intelligence-agent`).
- **URL access config:** `url-auth: sprite`, `private-access: admins`, `https://cs2-intelligence-agent-bpdmb.sprites.app`.

### C. Active Sprites Gateway Connectors (`GET https://api.sprites.dev/v1/gateway/list`)

| Provider | Connection ID | Account / Scope | Access Policy (`access_policy`) | Security Finding |
| :--- | :--- | :--- | :--- | :--- |
| `gemini` | `Q3NHNoKPcn0vTWT1bTy1zA` | `Google Gemini` (`api_key`, `scopes: null`) | **`{"allow_all": true}`** | Accessible to **every** Sprite created in org `stalker` |
| `github` | `PG2t1PXTaoAdIEnbSBHaAQ` | `stalker023reg` (`oauth`, **`scopes: "read:org,repo"`**) | **`{"allow_all": true}`** | Grants write-capable `repo` OAuth scope to **every** Sprite in org `stalker` |
| Fly Machines | _None active_ | _Not listed under `connections` or `available`_ | N/A | Only generic BYOK `custom_api` provider exists in `available` |

---

## 3. Fly App & Network Configuration Status

| Resource | Planned Name / Target | Actual State | Reason |
| :--- | :--- | :--- | :--- |
| Fly Sandbox App | `repomind-sandbox-workers` | **NOT CREATED** | `flyctl` unauthenticated; no Fly Machines connector |
| Custom Private Network | Isolated Custom `6PN` (`--network`) | **NOT CREATED** | Blocked pending app creation with scoped permissions |
| Network Policies | Deny-All Egress (`api.machines.dev/.../network_policies`) | **NOT CONFIGURED** | Blocked pending sandbox app creation |
| Test Worker Machine | Minimal trusted diagnostic image | **NOT DEPLOYED** | Stopped before provisioning per Section 2 |

---

## 4. Exact Prerequisites to Unblock Stage C1 (Operator Action Required)

Do **not** paste credentials into chat, source code, or git-tracked config files. Before re-running Stage C1:

1. **Restrict Existing Sprites Connectors (`allow_all` -> Allowlist `cs2-intelligence-agent` only):**
   - Via Sprites dashboard:
     - `https://sprites.dev/account/stalker/connectors/PG2t1PXTaoAdIEnbSBHaAQ` (GitHub)
     - `https://sprites.dev/account/stalker/connectors/Q3NHNoKPcn0vTWT1bTy1zA` (Gemini)
   - Change `access_policy` from `allow_all: true` to explicitly allow **only** `cs2-intelligence-agent` (never newly created worker Sprites), and consider a read-only GitHub token/app installation for read-only analysis.
2. **Authenticate `flyctl` Locally & Create App-Scoped Token (Least Privilege):**
   - Run `flyctl auth login` locally in your terminal (interactive browser OAuth — do not share token in chat).
   - Create `repomind-sandbox-workers` on an isolated Custom `6PN` network (`flyctl apps create repomind-sandbox-workers --network sandbox-isolated-net` — requires initial user/org app-create action, after which operations drop to an app-scoped deploy token!).
   - Generate a short-lived app-scoped token (`flyctl tokens create deploy -a repomind-sandbox-workers -x 24h`) or bind a **`custom_api` Sprites Gateway connector** restricted strictly to `https://api.machines.dev/v1/apps/repomind-sandbox-workers/*` and allowed **only** for `cs2-intelligence-agent` (note: also verify whether `custom_api` allows restricting base URL path down to `/v1/apps/repomind-sandbox-workers` vs whole `api.machines.dev`).

---

## 5. Unresolved Security Limitations

1. **Broad Gateway `allow_all: true` Default:** Leaving `allow_all: true` on `PG2t1PXTaoAdIEnbSBHaAQ` and `Q3NHNoKPcn0vTWT1bTy1zA` breaks tenant isolation if any additional Sprite is spawned under org `stalker`.
2. **GitHub OAuth Scope (`repo`):** The active GitHub connector holds `read:org,repo` (write-capable) rather than strictly read-only repository permissions.
3. **App Creation vs App-Scoped Token Chicken-and-Egg:** An app-scoped token (`fly tokens create deploy -a repomind-sandbox-workers`) can manage Machines and Network Policies *within* an already-created app, but creating the app and Custom Private Network itself requires one-time operator provisioning first.
