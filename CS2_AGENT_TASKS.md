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

## 🚀 Stage 1: Autonomous Agent Core (COMPLETED & VERIFIED)

*Goal: A working autonomous AI agent running inside Fly.io Sprite that fetches real GameTracking-CS2 commits via GitHub Connector, executes Gemini Function Calling via Gemini Connector, and outputs an evidence-backed intelligence report.*

- [x] **Task 1.1: Project Package Setup & Settings**
  - [x] Configure `pyproject.toml` with dependencies (`httpx`, `pydantic`, `pydantic-settings`, `structlog`, `click`).
  - [x] Implement `cs2_agent/core/config.py` with gateway URLs and pinned `gemini-3.5-flash-lite`.
- [x] **Task 1.2: SpritesGatewayClient**
  - [x] Implement `cs2_agent/connectors/gateway_client.py`:
    - Zero `Authorization` header in Sprite mode.
    - Tokenless requests to GitHub & Gemini gateways.
    - Error handling, timeouts, retry on 500/502/503/504/429, safe logging.
- [x] **Task 1.3: GitHub Connector Service**
  - [x] Implement `cs2_agent/connectors/github_service.py`:
    - Get latest commits from `SteamTracking/GameTracking-CS2`.
    - Fetch commit details and file diffs.
    - Handle large commit raw unified diff fallback ($\ge 300$ files).
    - Parse raw `steam.inf` to extract game patch versions.
- [x] **Task 1.4: Gemini Connector Service & Function Calling**
  - [x] Implement `cs2_agent/connectors/gemini_service.py`:
    - Multi-turn Function Calling with dynamic model tool selection.
    - Role `user` functionResponse formatting and `thoughtSignature` preservation.
    - Autonomous exit or synthesis turn when max turns reached.
- [x] **Task 1.5: Tool Registry**
  - [x] Implement `cs2_agent/agent/tools.py`:
    - `extract_convar_diffs()`, `extract_schema_diffs()`, `summarize_pak01()`.
- [x] **Task 1.6: Evidence Engine & Rigor Separation**
  - [x] Implement `cs2_agent/agent/evidence.py`:
    - Strict epistemic separation: `CONFIRMED_FACT`, `TECHNICAL_INFERENCE`, `HYPOTHESIZED_IMPACT`, `UNCONFIRMED_SPECULATION`.
    - `EvidenceValidator` to detect and filter hallucinated files and fabricated diff snippets.
- [x] **Task 1.7: SQLite Memory & Investigation Store**
  - [x] Implement `cs2_agent/memory/store.py`: SQLite persistence for dossiers, evidence items, and compatibility audits.
- [x] **Task 1.8: Autonomous Agent Runner & CLI**
  - [x] Implement `cs2_agent/agent/runner.py` and `cs2_agent/cli.py` (`preflight`, `investigate`, `check-compatibility`).
- [x] **Task 1.9: First End-to-End Live Investigation in Sprite**
  - [x] Ran full scenario inside Fly.io Sprite:
    `cs2-agent investigate --commit 10495120218488f938b2ad7b574b314f87b6e10c`
  - [x] Produced verified dossier [docs/evidence/INVESTIGATION_10495120.md](docs/evidence/INVESTIGATION_10495120.md) and audit log [docs/evidence/FUNCTION_CALLING_LOG_10495120.json](docs/evidence/FUNCTION_CALLING_LOG_10495120.json).

---

## 🛡️ Stage 2: Ecosystem & Compatibility Auditing (COMPLETED & VERIFIED)

- [x] **Task 2.1: Production Bot Inspection & Compatibility Checker**
  - [x] Implement `cs2_agent/compatibility/checker.py` (`BotCompatibilityChecker`).
  - [x] Analyzed depot tracking logic: eliminated false positive warnings for `tracked_depots` (reclassified as INFO cleanup, proving runtime PICS tracks all client depots).
  - [x] Identified real production defect: `determine_criticality()` hardcoded to `False`, breaking user Quiet Hours (DND) bypass and channel escalation.
  - [x] Executed live in Sprite: `cs2-agent check-compatibility --commit 10495120218488f938b2ad7b574b314f87b6e10c` $\to$ [docs/evidence/COMPATIBILITY_10495120.md](docs/evidence/COMPATIBILITY_10495120.md).
- [x] **Task 2.2: Full 7-Stage Static Audit of CS2 Instant Alert**
  - [x] Extended `GitHubService` (`get_repo_tree`, `get_file_lines`) and built `cs2_agent/audit/` (`AutonomousBotAuditor`, `AuditEvidenceValidator`, SQLite persistence).
  - [x] Executed full 7-stage audit live inside Fly.io Sprite via GitHub & Gemini Connectors (`BOT_AUDIT_20261124_193646`).
  - [x] Produced verified reports: [reports/BOT_AUDIT_REPORT_2026-11-24.md](reports/BOT_AUDIT_REPORT_2026-11-24.md) and [reports/BOT_AUDIT_FINDINGS_2026-11-24.json](reports/BOT_AUDIT_FINDINGS_2026-11-24.json).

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
