# Stage 0 & Stage 1: Pre-Flight Verification & Live Gateway Diagnostic Report

> **Project:** CS2 Intelligence Agent  
> **Contest:** Fly.io Hacksgiving 2026  
> **Date:** November 24, 2026  
> **Status:** 🟢 100% VERIFIED ON LIVE INFRASTRUCTURE (FLY.IO SPRITE + CONNECTORS)

---

## 1. Executive Summary & Diagnostics

This report documents the exact findings of the Pre-Flight Gate and Stage 1 Autonomous Agent Core executed inside Fly.io Sprite `cs2-intelligence-agent` against live endpoints (`api.sprites.dev`).

### Root Cause Analysis of Previous Diagnostic Issues:
* **Model Availability:** `gemini-2.5-flash` returned `HTTP 404` as it was sunset by Google for new projects. `gemini-3.8-flash` experiences transient 503 load spikes.
* **Working Baseline:** `gemini-3.5-flash-lite` has been pinned as the primary working model with verified sub-second latency and consistent `HTTP 200 OK` responses. Fallback to `gemini-3.6-flash` is configured.
* **Transient Gateway Codes:** `SpritesGatewayClient` was updated to handle `500, 502, 503, 504, 429` with exponential backoff and jitter, ensuring resilient execution over edge networks.

---

## 2. Categorized Verification Status

### 🟢 VERIFIED (Ready for Production Agent)

1. **Fly.io Sprite Environment:**
   * **Sprite ID:** `sprite-ee1ad8e2-c71f-4e0a-a3fd-3a96951fdb57`
   * **Org:** `stalker` (`personal`)
   * **URL:** `https://cs2-intelligence-agent-bpdmb.sprites.app`
   * Hardware-isolated Linux MicroVM sandbox verified.

2. **GitHub Sprites Connector:**
   * **Connection ID:** `PG2t1PXTaoAdIEnbSBHaAQ`
   * **Endpoint:** `https://api.sprites.dev/v1/gateway/github/PG2t1PXTaoAdIEnbSBHaAQ`
   * **User Check:** `/user` $\to$ **`HTTP 200 OK`** (`login: stalker023reg`).
   * **Target Repo Check:** `/repos/SteamTracking/GameTracking-CS2/commits?per_page=1` $\to$ **`HTTP 200 OK`**.
   * **Commit Inspection:** Fetched commit `10495120218488f938b2ad7b574b314f87b6e10c` (`HTTP 200 OK`).

3. **Google Gemini Sprites Connector & Multi-Turn Function Calling:**
   * **Connection ID:** `Q3NHNoKPcn0vTWT1bTy1zA`
   * **Endpoint:** `https://api.sprites.dev/v1/gateway/gemini/Q3NHNoKPcn0vTWT1bTy1zA`
   * **Live Autonomous Loop:** Executed 6 dynamic turns via `gemini-3.5-flash-lite`:
     1. `get_commit_overview` $\to$ files loaded
     2. `inspect_schema_changes` $\to$ `CNmClipDocument` schema loaded
     3. `inspect_convar_changes` $\to$ 0 convars modified
     4. `inspect_pak01_assets` $\to$ animations, maps, panorama styles categorized
     5. `inspect_file_diff` $\to$ `mainmenu_stream.css`
     6. Autonomous report synthesis with epistemic discipline.

4. **Zero-Token Footprint:**
   * `env | grep -E "TOKEN|KEY|SECRET"` inside Sprite verified clean.
   * Neither `GITHUB_TOKEN` nor `GEMINI_API_KEY` is present in the Sprite sandbox. All auth is delegated to the Sprites Gateway.

5. **Test Suite inside Sprite:**
   * **Result:** `20 passed in 1.32s` on Python 3.13 inside Fly.io Sprite.

---

### 🔴 FAILED (Do Not Use)

1. **`models/gemini-2.5-flash` & `models/gemini-2.5-pro`:**
   * **HTTP Status:** `HTTP 404 Not Found`
   * **Upstream Error:**
     ```json
     {"error": {"code": 404, "message": "This model models/gemini-2.5-flash is no longer available to new users. Please update your code to use models/gemini-3.8-flash..."}}
     ```
   * **Resolution:** Marked as deprecated. Removed from agent model configurations.

---

### 🟡 NEEDS INVESTIGATION / TEMPORARY SPIKE

1. **`models/gemini-3.8-flash` & `models/gemini-flash-latest`:**
   * **HTTP Status:** `HTTP 503 Service Unavailable`
   * **Upstream Error:**
     ```json
     {"error": {"code": 503, "message": "This model is currently experiencing high demand. Spikes in demand are usually temporary. Please try again later."}}
     ```
   * **Resolution:** The Google AI Studio free-tier endpoint for `gemini-3.8-flash` is experiencing temporary capacity load spikes.
   * **Architectural Decision:** **`gemini-3.5-flash-lite` is pinned as the primary working model** for the agent. An automatic exponential-backoff fallback to `gemini-3.8-flash` is configured for when capacity frees up.

---

## 3. Pinned Baseline Configuration for Stage 1

```python
# Pinned verified configuration in cs2_agent/config.py
GATEWAY_GITHUB_URL = "https://api.sprites.dev/v1/gateway/github/PG2t1PXTaoAdIEnbSBHaAQ"
GATEWAY_GEMINI_URL = "https://api.sprites.dev/v1/gateway/gemini/Q3NHNoKPcn0vTWT1bTy1zA"

# Primary verified model (HTTP 200 confirmed)
PRIMARY_GEMINI_MODEL = "gemini-3.5-flash-lite"
FALLBACK_GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash"]
```
