# Stage C1 — Machine Lifecycle, Failure & Cleanup Verification Report

**Status:** **NOT EXECUTED** *(Blocked prior to provisioning by Section 2 Credential & Scope Gate)*  
**Target Platform:** Fly Machines API (`https://api.machines.dev/v1`)

---

## 1. Summary

Because no authenticated `FLY_API_TOKEN` or app-scoped Fly Machines connector is present on the host or inside `cs2-intelligence-agent`, zero Fly Machines were created, started, stopped, or destroyed during this pass.

No cleanup behavior is claimed or assumed.

---

## 2. Test Checklist (Pending Unblock of C1 Infrastructure)

| # | Test Scenario | Expected API Verification (`api.machines.dev/v1`) | Current Status |
| :--- | :--- | :--- | :--- |
| 1 | **Successful Machine Creation & Deletion** | `POST /apps/repomind-sandbox-workers/machines` returns ID -> waits for `started` -> runs harmless diagnostic (`id`, `uname -a`) -> `DELETE /machines/{id}?force=true` -> `GET /machines/{id}` returns `404` or `destroyed` | **NOT EXECUTED (Blocked)** |
| 2 | **Machine Startup Failure** | Create Machine with intentionally invalid entrypoint/image -> verify error state retrieval and full deletion via `DELETE` (`GET /machines` empty) | **NOT EXECUTED (Blocked)** |
| 3 | **Execution Timeout & Process Kill** | Launch diagnostic sleep exceeding test timeout (`sleep 90` under `timeout=5`) -> verify controller detects deadline, does NOT leave orphaned running VM, and destroys Machine via `DELETE ?force=true` | **NOT EXECUTED (Blocked)** |
| 4 | **Controller Interruption** | Simulate controller abort mid-run -> verify orphan detection via `GET /apps/repomind-sandbox-workers/machines` and subsequent cleanup | **NOT EXECUTED (Blocked)** |
| 5 | **Forced Deletion & Idempotent Cleanup** | Call `DELETE /machines/{id}?force=true` on a running VM, then repeat `DELETE` -> verify safe handling of already-destroyed `404`/`410` responses | **NOT EXECUTED (Blocked)** |
| 6 | **Orphaned Machine Detection** | Confirm `GET /apps/repomind-sandbox-workers/machines` shows zero leftover Machines at end of test suite | **NOT EXECUTED (Blocked)** |

---

## 3. Acceptance Gate

All 6 API-confirmed lifecycle and cleanup tests above must execute cleanly and report `0` remaining Machines in `repomind-sandbox-workers` before Stage C1 can move from **NO-GO** to **GO**.
