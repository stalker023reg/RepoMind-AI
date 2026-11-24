# Stage 0: Pre-Flight Verification & Gateway Diagnostic Report

> **Project:** CS2 Intelligence Agent  
> **Contest:** Fly.io Hacksgiving 2026  
> **Date:** November 24, 2026  
> **Status:** 🟢 STAGE 0 VERIFIED WITH ACTIVE WORKAROUNDS

---

## 1. Executive Summary & Diagnostics

This report documents the exact findings of the Pre-Flight Gate executed inside Fly.io Sprite `cs2-intelligence-agent` against live endpoints (`api.sprites.dev`).

### Root Cause Analysis of Previous Exit Code 1:
* In the previous run, the Python verification script executed an unhandled `urllib.request.urlopen` against `gemini-2.5-flash`.
* The upstream Google AI Studio API returned `HTTP 404 Not Found` because Google sunsetted `gemini-2.5-flash` for new API projects.
* The unhandled exception crashed the Python interpreter with exit code 1.
* In our updated diagnostic script, all exceptions are handled, and requests were systematically routed across models.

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
   * **Security:** Authenticated via Sprites Gateway without any `Authorization` header inside the Sprite.

3. **Google Gemini Sprites Connector:**
   * **Connection ID:** `Q3NHNoKPcn0vTWT1bTy1zA`
   * **Endpoint:** `https://api.sprites.dev/v1/gateway/gemini/Q3NHNoKPcn0vTWT1bTy1zA`
   * **Models Discovery:** `/v1beta/models` $\to$ **`HTTP 200 OK`** (50 models returned).
   * **GenerateContent (Verified Model):**
     * **Model:** `gemini-3.5-flash-lite`
     * **Endpoint:** `/v1beta/models/gemini-3.5-flash-lite:generateContent`
     * **Status:** **`HTTP 200 OK`**
     * **Model Output:** `"GATEWAY_VERIFIED"`
     * **Latency:** ~650ms.

4. **Zero-Token Footprint:**
   * `env | grep -E "TOKEN|KEY|SECRET"` inside Sprite verified clean.
   * Neither `GITHUB_TOKEN` nor `GEMINI_API_KEY` is present in the Sprite sandbox.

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
