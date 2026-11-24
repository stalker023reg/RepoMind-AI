# TASKS & ROADMAP — CS2 Intelligence Agent

> **Target Milestone:** Fly.io Hacksgiving 2026 (Nov 23–29, 2026)  
> **Status:** Stage 0 Verified. Starting Stage 1 (Agent Core First).

---

## 🚦 Pre-Flight Gate (Contest Compliance)

- [x] **Stage 0: Pre-Flight Verification & Gateway Diagnostics**
  - [x] Provision Fly.io Sprite `cs2-intelligence-agent`.
  - [x] Connect & authorize GitHub Connector (`PG2t1PXTaoAdIEnbSBHaAQ`) $\to$ `HTTP 200 OK`.
  - [x] Connect & authorize Gemini Connector (`Q3NHNoKPcn0vTWT1bTy1zA`) $\to$ `HTTP 200 OK`.
  - [x] Diagnose model errors (`gemini-2.5-flash` deprecated 404, `gemini-3.8-flash` temporary 503).
  - [x] **Pin `gemini-3.5-flash-lite` as verified working model** (`HTTP 200 OK`, response verified).
  - [x] Update [docs/PREFLIGHT_REPORT.md](docs/PREFLIGHT_REPORT.md).

---

## 🚀 Stage 1: Autonomous Agent Core (PRIORITY FOCUS)

*Goal: A working autonomous AI agent running inside Fly.io Sprite that fetches real GameTracking-CS2 commits via GitHub Connector, executes Gemini Function Calling via Gemini Connector, and outputs an evidence-backed intelligence report.*

- [ ] **Task 1.1: Project Package Setup & Settings**
  - [ ] Configure `pyproject.toml` with dependencies (`httpx`, `pydantic`, `pydantic-settings`, `structlog`).
  - [ ] Implement `cs2_agent/core/config.py` with gateway URLs and pinned `gemini-3.5-flash-lite`.
- [ ] **Task 1.2: SpritesGatewayClient**
  - [ ] Implement `cs2_agent/connectors/gateway_client.py`:
    - Zero `Authorization` header in Sprite mode.
    - Tokenless requests to GitHub & Gemini gateways.
    - Error handling, timeouts, and safe logging (no secrets in logs).
- [ ] **Task 1.3: GitHub Connector Service**
  - [ ] Implement `cs2_agent/connectors/github_service.py`:
    - Get latest commits from `SteamTracking/GameTracking-CS2`.
    - Fetch commit details and file diffs.
    - Handle large commit raw unified diff fallback ($\ge 300$ files).
    - Fetch raw `steam.inf` to parse game patch versions.
- [ ] **Task 1.4: Gemini Connector Service & Function Calling**
  - [ ] Implement `cs2_agent/connectors/gemini_service.py`:
    - Structured content generation via `gemini-3.5-flash-lite`.
    - Function calling / Tool use schema support.
    - 8 MB request body safety limit and diff chunking.
- [ ] **Task 1.5: Tool Registry**
  - [ ] Implement `cs2_agent/agent/tools.py`:
    - Tool 1: `fetch_latest_commit()`
    - Tool 2: `fetch_file_diff(commit_sha, filename)`
    - Tool 3: `parse_steam_inf(commit_sha)`
    - Tool 4: `summarize_pak01(commit_sha)`
- [ ] **Task 1.6: Evidence Engine**
  - [ ] Implement `cs2_agent/agent/evidence.py`:
    - Cryptographic hash / commit SHA tracking for every finding.
    - Verification that findings cite exact file names, line numbers, and convar changes.
- [ ] **Task 1.7: SQLite Memory & Investigation Store**
  - [ ] Implement `cs2_agent/memory/store.py`:
    - Track investigated commits, build IDs, and generated reports.
- [ ] **Task 1.8: Autonomous Agent Loop**
  - [ ] Implement `cs2_agent/agent/runner.py`:
    - ReAct / Plan-and-Solve agent loop.
    - Observes new commit $\to$ fetches diff $\to$ analyzes with Gemini $\to$ verifies evidence $\to$ produces report.
- [ ] **Task 1.9: First End-to-End Investigation Scenario**
  - [ ] Run full scenario inside Sprite:
    `cs2-agent investigate --commit 10495120218488f938b2ad7b574b314f87b6e10c`
  - [ ] Produce verified markdown dossier in `docs/evidence/INVESTIGATION_REPORT.md`.

---

## 🛡️ Stage 2: Ecosystem & Compatibility Auditing
- [ ] **Task 2.1: Production Bot Inspection via GitHub Connector**
  - [ ] Fetch `stalker023reg/cs2-instant-alert` files (`cs2.toml`, `depot_filter.py`).
  - [ ] Check compatibility against latest CS2 changes.
- [ ] **Task 2.2: Actionable Patch & Recommendation Generator**
  - [ ] Generate PR patches and configuration updates.

---

## 📡 Stage 3: Steam PICS & Depot Classifier Migration
*(Deferred until after Agent Core is operational)*
- [ ] **Task 3.1: AsyncSteamClient & PICS Monitor**
- [ ] **Task 3.2: Depot Filtering & Classifier**
- [ ] **Task 3.3: Steam News Fetcher**

---

## 🏆 Stage 4: Hacksgiving Submission & Social Deliverables
- [ ] **Task 4.1: Screencast Video Recording (1080p, 2–4 min)**
- [ ] **Task 4.2: Social Media Publication (X/LinkedIn tagging @flydotio)**
- [ ] **Task 4.3: Submission on Fly.io Portal before Nov 29, 23:59 PST**
