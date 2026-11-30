# Stage C1 — Connector Reverification Report (Read-Only)

**Final Verdict:** **CONDITIONAL GO**  
*(Read-only Fly.io Machines, GitHub, and Gemini connectors are verified operational and restricted to `cs2-intelligence-agent`; full C1 write provisioning requires pre-creating `repomind-sandbox-workers` and provisioning an app-scoped deploy connector restricted to that sandbox app only.)*

**Sprite Tested:** `cs2-intelligence-agent` (`sprite-ee1ad8e2-c71f-4e0a-a3fd-3a96951fdb57`)  
**Scope:** Strictly read-only (`GET` only; zero `POST`/`PUT`/`PATCH`/`DELETE` requests; zero apps or Machines created; zero credentials exposed)

---

## 1. Sprites Gateway Connector Discovery (`GET https://api.sprites.dev/v1/gateway/list`)

All three active connectors inside organization `stalker` now enforce **`"access_policy": {"name_prefix": "cs2-intelligence-agent"}`** (`allow_all` is disabled across every connector):

| Connector | ID | Provider | Base API URL | Gateway URL | Access Policy | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Fly.io Machines** | `xEP-PD7mAsSvF8QxdSHltA` | `custom_api` (`oauth` header `Bearer`) | `https://api.machines.dev` | `https://api.sprites.dev/v1/gateway/custom_api/xEP-PD7mAsSvF8QxdSHltA` | `{"name_prefix": "cs2-intelligence-agent"}` | Added `2026-11-26T13:50:54Z`; `scopes: null` |
| **Google Gemini** | `Q3NHNoKPcn0vTWT1bTy1zA` | `gemini` (`api_key`) | Gemini Developer API | `https://api.sprites.dev/v1/gateway/gemini/Q3NHNoKPcn0vTWT1bTy1zA` | `{"name_prefix": "cs2-intelligence-agent"}` | Updated `2026-11-26T13:47:36Z` (no longer `allow_all`) |
| **GitHub** | `PG2t1PXTaoAdIEnbSBHaAQ` | `github` (`oauth`, `read:org,repo`) | `api.github.com` | `https://api.sprites.dev/v1/gateway/github/PG2t1PXTaoAdIEnbSBHaAQ` | `{"name_prefix": "cs2-intelligence-agent"}` | Updated `2026-11-26T13:48:47Z` (no longer `allow_all`) |

---

## 2. Read-Only API Verification Results

| Check | Endpoint / Method | HTTP Status | Observed Result |
| :--- | :--- | :--- | :--- |
| **Connector Discovery** | `GET https://api.sprites.dev/v1/gateway/list` | `200` | Returned 3 connections, all gated by `name_prefix: "cs2-intelligence-agent"` |
| **Fly Apps List (org-filtered)** | `GET .../custom_api/xEP-PD7mAsSvF8QxdSHltA/v1/apps?org_slug=stalker` | **`200 OK`** | `total_apps: 2` (`ethos-alarm-bot` and `cs2-instant-alert`, both on `network: "default"`; `repomind-sandbox-workers` does not exist) |
| **Fly Apps List (no `org_slug`)** | `GET .../custom_api/xEP-PD7mAsSvF8QxdSHltA/v1/apps` | `404 Not Found` | Confirmed `org_slug` query parameter is required on `/v1/apps` |
| **Fly App Inspect** | `GET .../custom_api/xEP-PD7mAsSvF8QxdSHltA/v1/apps/cs2-instant-alert` | **`200 OK`** | Confirmed metadata inspection (`id: vo4x1o2knew6ql5y`, `network_cidr: fdaa:53:9a66::/48`, `machine_count: 1`) |
| **GitHub Connector** | `GET .../github/PG2t1PXTaoAdIEnbSBHaAQ/user` | **`200 OK`** | Verified `login: "stalker023reg"` |
| **Gemini Connector** | `GET .../gemini/Q3NHNoKPcn0vTWT1bTy1zA/v1beta/models` | **`200 OK`** | Verified model catalog endpoint accessible |

---

## 3. Read-Only Verification Limits & Security Analysis

1. **What WAS Verified:**
   - `cs2-intelligence-agent` reaches the Fly.io Machines Gateway endpoint (`xEP-PD7mAsSvF8QxdSHltA`) cleanly with zero local `FLY_API_TOKEN` in environment variables or filesystem.
   - The connector successfully performs read-only `GET` operations (`list apps` with `org_slug=stalker` and `get app details`).
   - All three gateway connectors (`Fly.io Machines`, `Gemini`, `GitHub`) enforce `access_policy: {"name_prefix": "cs2-intelligence-agent"}`, mitigating sibling-Sprite connector inheritance across org `stalker`.
   - Note on `name_prefix`: Sprites matching prefix `cs2-intelligence-agent*` satisfy `name_prefix`; ensure no worker Sprite is ever named with the `cs2-intelligence-agent` prefix.
2. **Limits of Read-Only Verification (What CANNOT Be Verified Without Write Probes):**
   - Sprites Gateway reports `"scopes": null` for `custom_api` connectors because it injects the opaque header without parsing Fly.io `FlyV1` macaroon caveats.
   - Because `POST`, `PUT`, `PATCH`, and `DELETE` requests were strictly prohibited (and `flyctl` is logged out locally), we **cannot prove empirically from inside the Sprite** that write operations (`POST /v1/apps`, `POST .../machines`, `DELETE`) are rejected by `api.machines.dev`. The read-only restriction rests on the operator's token generation (`fly tokens create readonly`) rather than a live `401/403` negative probe.
   - Also observed: the org-level read-only token grants read visibility over **all** org `stalker` apps (including `ethos-alarm-bot` and `cs2-instant-alert`), confirming why Stage C1 write provisioning **must not** use an org-wide write token.

---

## 4. Recommendation & Conditions to Proceed to C1 Write Provisioning

**Verdict: `CONDITIONAL GO`**

Read-only connector verification **PASSES** and confirms that the Gateway + access-policy boundary is functioning as designed. To proceed safely into Stage C1 write provisioning (`repomind-sandbox-workers`) without exposing production apps (`cs2-instant-alert`, `ethos-alarm-bot`) to org-wide write privileges:

1. **Pre-create Isolated App & Network Outside Sprite:** Operator creates `repomind-sandbox-workers` on an isolated Custom `6PN` network (`flyctl apps create repomind-sandbox-workers --network sandbox-isolated-net`).
2. **App-Scoped Deploy Connector:** Provision a Fly deploy token scoped **exclusively to `repomind-sandbox-workers`** (`flyctl tokens create deploy -a repomind-sandbox-workers -x 24h`) inside a `custom_api` connector gated strictly to `cs2-intelligence-agent` (never granting org-wide write permissions over `cs2-instant-alert` or `ethos-alarm-bot`).
3. **Never Use `cs2-intelligence-agent*` Name Prefix for Workers:** Maintain strict naming separation (`repomind-worker-*`) so `name_prefix` policies never match worker VMs.
