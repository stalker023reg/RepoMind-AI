# CS2 Intelligence Agent 🕵️‍♂️🤖

> **Autonomous AI Game Intelligence & Ecosystem Compatibility Agent for Counter-Strike 2**  
> Built for the **Fly.io Hacksgiving 2026** Hackathon (November 23–29, 2026).  
> Running on **Fly.io Sprites** with real **Sprites Connectors** (GitHub & Gemini).

[![Fly.io Hacksgiving 2026](https://img.shields.io/badge/Fly.io-Hacksgiving_2026-blueviolet?style=for-the-badge&logo=flydotio)](https://fly.io/hacksgiving/)
[![Runtime: Fly.io Sprite](https://img.shields.io/badge/Runtime-Fly.io_Sprite-success?style=for-the-badge)](https://fly.io/docs/sprites/)
[![Sprites Connectors](https://img.shields.io/badge/Sprites_Connectors-GitHub_%26_Gemini-blue?style=for-the-badge)](https://fly.io/docs/sprites/connectors/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg?style=for-the-badge)](LICENSE)

---

## 🎯 About The Project

**CS2 Intelligence Agent** is an autonomous AI agent running inside an isolated **Fly.io Sprite** that continuously monitors Counter-Strike 2 updates, investigates Source 2 internal changes, and audits the health and compatibility of third-party ecosystem bots (specifically the production bot [CS2 Instant Alert](https://github.com/stalker023reg/cs2-instant-alert)).

Unlike standard operational notification bots whose only goal is to ping users with a build ID, **CS2 Intelligence Agent** performs deep game-engineering research:
1. **Source 2 Schema & Protobuf Analysis:** Inspects C++ schema dumps (`DumpSource2/schemas/*.h`) and network Protobufs to discover internal engine changes before they are announced.
2. **Multi-Perspective Impact Forecasting:** Leverages Google Gemini via the **Sprites Gemini Connector** to evaluate gameplay/esports meta shifts, weapon balance, economy impacts (case/skin schema changes), and community server plugin risks (Metamod/CounterStrikeSharp).
3. **Automated Ecosystem Compatibility Auditing:** Pulls the codebase of [CS2 Instant Alert](https://github.com/stalker023reg/cs2-instant-alert) via the **GitHub Sprites Connector**, detects breaking depot/version changes, tests regex and config compatibility, and generates pull-request patches.

---

## 🦃 Hacksgiving 2026 Compliance

This project was built from the ground up to strictly satisfy all mandatory requirements of **Fly.io Hacksgiving 2026**:

| Requirement | Implementation in CS2 Intelligence Agent | Verification |
|---|---|---|
| **1. Contest Timeline** | Developed Nov 23–29, 2026. Zero legacy git history. | `git log` verification |
| **2. Fly.io Sprite Runtime** | Deployed into an isolated Fly.io Sprite sandbox (`sprites create`). NOT a standard Fly Machine. | `sprites list`, `SPRITE_NAME` check |
| **3. Sprites Connectors** | **GitHub Connector** (GameTracking diffs + bot audit) and **Gemini Connector** (AI analysis). Zero raw tokens stored in Sprite. | Requests via `https://api.sprites.dev/v1/gateway/...` |
| **4. Working Demonstration** | Full end-to-end screencast demonstrating live detection, analysis, and compatibility audit. | Video link in README |
| **5. Public Source Code** | Fully public GitHub repository with open MIT license. | [Repository Link](https://github.com/stalker023reg/cs2-intelligence-agent) |
| **6. Social Media Post** | Public video demo post on X / LinkedIn tagging `@flydotio`. | Link to social post |
| **7. Submission Form** | Submitted on official Hacksgiving portal before Nov 29, 23:59 PST. | Confirmation record |

*For complete details, see [`HACKSGIVING_REQUIREMENTS.md`](HACKSGIVING_REQUIREMENTS.md).*

---

## 🏗️ Architecture

```
                               ┌────────────────────────────────────────────────────────┐
                               │                    FLY.IO SPRITE                       │
                               │           (Hardware-Isolated Linux VM)                 │
                               │                                                        │
                               │  ┌──────────────────────────────────────────────────┐  │
                               │  │             CS2 Intelligence Agent               │  │
                               │  │                                                  │  │
                               │  │  ┌──────────────┐  ┌───────────────────────────┐ │  │
                               │  │  │ Steam Client │  │ Deep Datamining Engine    │ │  │
                               │  │  │ (PICS gevent)│  │ (C++ Schemas / Protobufs) │ │  │
                               │  │  └───────┬──────┘  └─────────────┬─────────────┘ │  │
                               │  │          │                       │               │  │
                               │  │  ┌───────▼───────────────────────▼─────────────┐ │  │
                               │  │  │         SpritesGatewayClient                │ │  │
                               │  │  │   (Tokenless calls to api.sprites.dev)      │ │  │
                               │  │  └───────────────────────┬─────────────────────┘ │  │
                               │  └──────────────────────────┼───────────────────────┘  │
                               └─────────────────────────────┼──────────────────────────┘
                                                             │
                         HTTP (No Authorization Header!)     │
                                                             ▼
                                      ┌──────────────────────────────────────────────┐
                                      │         Fly.io Sprites Gateway               │
                                      │      https://api.sprites.dev/v1/gateway      │
                                      │                                              │
                                      │    • Injects encrypted credentials on fly    │
                                      │    • Enforces deny-by-default access control │
                                      └──────────────┬────────────────┬──────────────┘
                                                     │                │
                             Injects GitHub OAuth/Key│                │Injects Gemini Key
                                                     ▼                ▼
                                      ┌──────────────────────┐  ┌────────────────────┐
                                      │      GitHub API      │  │ Google Gemini API  │
                                      │ • GameTracking-CS2   │  │ • 3.8 / 2.5 Flash  │
                                      │ • cs2-instant-alert  │  │ • Multi-vector AI  │
                                      └──────────────────────┘  └────────────────────┘
```

---

## 🔌 Sprites Connectors Integration

### 1. GitHub Sprites Connector
Used for zero-token secure interaction with GitHub:
* **Target 1:** Fetching commit history, raw unified diffs, and `steam.inf` from `SteamTracking/GameTracking-CS2`.
* **Target 2:** Reading `stalker023reg/cs2-instant-alert` repository (`config/games/cs2.toml`, `app/utils/depot_filter.py`) to verify if game changes break the production bot.
* **Sprite Gateway Endpoint:** `https://api.sprites.dev/v1/gateway/github/`

### 2. Gemini Sprites Connector
Used for deep multi-perspective AI reasoning:
* **Target:** High-throughput, structured analysis without prompt-leaking API keys inside the agent environment.
* **Sprite Gateway Endpoint:** `https://api.sprites.dev/v1/gateway/gemini/`

---

## 🚀 Quick Start & Deployment on Fly.io Sprites

### 1. Prerequisites
* [Fly.io Account](https://fly.io) with Sprites access enabled.
* `sprites` CLI installed (`brew install superfly/tap/sprites` or curl install).

### 2. Setup Sprites Connectors
In your Fly.io Organization Dashboard:
1. Enable **GitHub Connector** with read access to public repos.
2. Enable **Gemini Connector** with your Google AI Studio key.
3. Grant access permissions to the `cs2-intelligence-agent` Sprite.

### 3. Launching inside a Sprite
```bash
# 1. Create the Sprite
sprites create cs2-intelligence-agent

# 2. Inside the Sprite: install package
cd /home/sprite/cs2-intelligence-agent
pip install -e .

# 3. Verify tokenless Sprites Connectors connectivity
cs2-agent preflight

# 4. Run autonomous game investigation via dynamic Gemini Function Calling
cs2-agent investigate --commit 10495120218488f938b2ad7b574b314f87b6e10c

# 5. Run ecosystem compatibility audit against cs2-instant-alert
cs2-agent check-compatibility --commit 10495120218488f938b2ad7b574b314f87b6e10c

# 6. Run full test suite (20 tests passed inside Sprite)
python3 -m pytest tests -v
```

---

## 🔬 Evidence Dossiers & Audit Artifacts

- **Autonomous Game Update Dossier:** [docs/evidence/INVESTIGATION_10495120.md](docs/evidence/INVESTIGATION_10495120.md) (with strict epistemic separation).
- **Gemini Function Calling Audit Log:** [docs/evidence/FUNCTION_CALLING_LOG_10495120.json](docs/evidence/FUNCTION_CALLING_LOG_10495120.json) (live 6-turn trace).
- **Bot Compatibility Audit Report:** [docs/evidence/COMPATIBILITY_10495120.md](docs/evidence/COMPATIBILITY_10495120.md) (analysis of `determine_criticality` and `tracked_depots`).

---

## 📋 Task Tracking & Roadmap

Development is tracked through our comprehensive [TASKS.md](TASKS.md).  
Stage 0 (Pre-Flight Verification) is executed first to guarantee full compliance before proceeding to advanced features.

---

## 📜 License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.
