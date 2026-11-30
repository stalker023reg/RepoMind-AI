# Stage D — Control-Plane Sprites API Authorization Design

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Status:** Design Specification Only (Zero tokens created, zero `.env` or code modified, zero Sprites or Network Policies altered)  
**Target SDK:** `sprites-py==0.7.2` (`https://api.sprites.dev`)

---

## 1. Confirmed Facts from Official Sprites Documentation

1. **Bearer Authentication:** Every REST request to `https://api.sprites.dev` requires `Authorization: Bearer <token>`.
2. **Token Format & Provisioning:**
   - Interactive CLI (`sprite login`) or non-interactive (`sprite auth setup --token "org-slug/org-id/token-id/token-value"`).
   - Programmatic exchange from a Fly.io macaroon (`Authorization: FlyV1 <macaroon>`) via `createToken(flyMacaroon, orgSlug, inviteCode)`.
   - CLI stores tokens in the OS keyring or `~/.sprites/sprites.json`.
3. **Gateway Connectors (`https://api.sprites.dev/v1/gateway/...`):**
   - Connectors broker **outbound calls from a Sprite to third-party APIs** (e.g., GitHub, Gemini, `api.machines.dev`) using `access_policy` (`{"name_prefix": "cs2-intelligence-agent"}`).
   - Verified in Stage C1 (`GET /v1/gateway/list`): org `stalker` has **only** 3 connectors (`GitHub`, `Gemini`, `Fly.io Machines`), and **none** of them targets `https://api.sprites.dev`.

---

## 2. Capabilities Verified Directly in Installed `sprites-py==0.7.2`

Direct inspection of `D:\Work\Vibe Code\CS2\.venv\Lib\site-packages\sprites\` confirmed:
1. **`AsyncSpritesClient.__init__`:**
   ```python
   (self, token: str, base_url: str = "https://api.sprites.dev", timeout: float = 30.0, control_mode: bool = False)
   ```
   Every HTTP request unconditionally sets `"Authorization": f"Bearer {self.token}"`.
2. **`SpritesClient.create_token`:**
   ```python
   create_token(fly_macaroon: str, org_slug: str, invite_code: Optional[str] = None) -> str
   ```
   Exchanges a Fly.io macaroon for an **organization-scoped** Sprites token. No `name_prefix` or per-Sprite scope parameter exists in `create_token`.
3. **WebSocket Execution (`sprites/async_exec.py`):**
   `sprite.command()` and `sprite.run()` communicate over **WebSockets (`wss://`)**, not plain REST HTTP requests.

---

## 3. Assumptions Requiring Live Verification

1. **Gateway `custom_api` vs WebSockets:** Even if an operator created a `custom_api` connector pointing to `https://api.sprites.dev`, `sprites-py` sends its own `Authorization: Bearer` header and uses WebSockets (`wss://`) for `exec`. Whether a `custom_api` gateway supports WebSocket upgrade and strips client `Authorization` headers is **unverified** and **not recommended** as a drop-in for `sprites-py`.
2. **Token Revocation & Expiry Granularity:** Sprites token TTL/revocation behavior in org `stalker` has not been tested live because zero tokens were created.

---

## 4. Connector Access vs Control-Plane Authorization

| Dimension | Sprites Gateway Connector (`access_policy`) | Control-Plane `SPRITES_API_TOKEN` |
| :--- | :--- | :--- |
| **Direction / Purpose** | Protects **external APIs** (GitHub, Gemini, Fly Machines) called *from inside* a Sprite. | Authorizes the **Control Plane** to create/manage/destroy Sprites on `api.sprites.dev`. |
| **Access Control** | Enforces `"name_prefix": "cs2-intelligence-agent"` so `repomind-worker-*` cannot call connectors. | **Organization-scoped** (`org_slug = stalker`). Can manage Sprites in the org. |
| **Who Holds It** | Stored in Fly/Sprites Gateway Control Plane (zero raw tokens in `cs2-intelligence-agent`). | Held **strictly** in Control Plane memory (`SPRITES_API_TOKEN` env var); **never** placed in Workers. |

### Can `SPRITES_API_TOKEN` Be Server-Side Restricted to `repomind-worker-*` Only?
- **No (Confirmed Limitation):** Neither Sprites docs nor `sprites-py==0.7.2` (`create_token`) provides a server-side `name_prefix` restriction on `SPRITES_API_TOKEN`.
- **Defense-in-Depth Mitigation:**
  1. `SPRITES_API_TOKEN` never enters any Worker Sprite (`repomind-worker-*`).
  2. `SandboxLifecycleManager` and `OrphanSweeper` enforce `^repomind-worker-[a-z0-9][a-z0-9_-]{3,47}$` and explicitly reject `cs2-intelligence-agent*`.

---

## 5. Recommended Authorization Scheme & Least-Privilege Setup

### Recommendation: **`DIRECT API TOKEN`** (Strictly Scoped to Control Plane Memory)

Using a **Direct `SPRITES_API_TOKEN`** injected into the trusted Control Plane environment (Option A: `cs2-intelligence-agent` env/secret, or Option B: local operator workstation running the orchestrator for Hacksgiving demo) is the **only verified, SDK-native method** compatible with `sprites-py==0.7.2` (REST + `wss://` exec).

### Step-by-Step Least-Privilege Setup (For Future Operator Execution)
1. **Generate / Obtain Org Token Outside Repo:** Operator obtains a dedicated Sprites token for org `stalker` (via `flyctl` macaroon exchange or Sprites dashboard/CLI) without committing it to git.
2. **Inject Strictly into Control Plane:**
   - **For Local Demo Orchestrator (Lowest Blast Radius):** Export `SPRITES_API_TOKEN` only in the operator's local PowerShell/shell session when running D5.1/D5.2. Zero tokens stored in `.env` or cloud Sprite disk.
   - **For In-Sprite Control Plane (`cs2-intelligence-agent`):** Set `SPRITES_API_TOKEN` strictly in `cs2-intelligence-agent` process environment (never in `.env` committed to git, never in `/workspace`, never passed to `repomind-worker-*`).
3. **Verify Worker Isolation:** Keep existing `"access_policy": {"name_prefix": "cs2-intelligence-agent"}` on all 3 Gateway connectors so `repomind-worker-*` has zero access to GitHub, Gemini, or Fly Machines connectors.
4. **Enforce Client-Side Guardrails:** Keep `max_concurrent_workers=1`, `ArchiveSanitizer`, `deny-all` network policy verification before upload, and `OrphanSweeper` prefix filtering (`repomind-worker-*`).
