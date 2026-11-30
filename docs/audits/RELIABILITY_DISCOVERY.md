# RepoMind reliability discovery

**Date:** 2026-11-30  
**Scope:** local RepoMind source and synthetic tests only. No Sprite, target repository, Gemini, GitHub, or other live API was contacted.

## Architecture found

There is no top-level `ARCHITECTURE.md`. The implementation is described across `README.md`, `docs/TOOL_MANAGER_AND_SAFETY.md`, the Stage C/D sandbox documents, and the D6 pipeline documents. Historical operational reports were treated as context, not as evidence that the current code had already been fixed.

The active components are:

| Responsibility | Implementation |
|---|---|
| Job intake, state, idempotency | `repomind/jobs/`, `repomind/memory/store.py` |
| Snapshot and provenance | `repomind/snapshots/` |
| Planning and safety gates | `repomind/pipeline/planner.py`, `safety_gate.py`, `models.py` |
| Worker provision, transfer, execution, cleanup | `repomind/pipeline/runtime.py`, `orchestrator.py`, `static_executor.py`, `test_executor.py`; `repomind/sandbox/` |
| Raw output parsing | `repomind/pipeline/output_parser.py` |
| Durable evidence and integrity checks | `repomind/evidence/collector.py`, `repomind/pipeline/artifact_reconciler.py`, SQLite store |
| Gemini | `repomind/connectors/gemini.py`, `repomind/reports/synthesizer.py` |
| Reports | `repomind/reports/renderer.py` |

## Execution path

1. CLI submits an idempotent job and resolves its target commit.
2. The pipeline builds and verifies a sanitized source snapshot, discovers metadata, plans allowed tools, and runs pre-creation safety checks.
3. The provisioner creates one Worker, applies deny-all egress, and verifies policy readback before transfer.
4. The transfer installs the verified offline Worker wheel bundle and uploads the sanitized snapshot.
5. Static tools run sequentially with bounded commands and resource/time limits. Original structured result files and separately bounded stdout/stderr are persisted as artifacts. Parsing and normalization produce provenance-linked findings and evidence. Static records are frozen in SQLite before Worker cleanup.
6. Tests run only when the job has explicit consent and the static freeze allows them. JUnit and bounded process streams are persisted before cleanup.
7. The orchestrator destroys the Worker and confirms its absence before Evidence aggregation. The collector validates stored artifact paths, sizes, hashes, source commit, and finding/evidence references.
8. Gemini receives bounded, evidence-grounded groups when findings exist. The renderer writes matching JSON and Markdown and stores the report in SQLite.

## Baseline defects confirmed before implementation

- Bandit stdout containing a progress prefix failed whole-buffer `json.loads`; replacement decoding could obscure invalid UTF-8. Bandit schema gaps could collapse to an empty finding list.
- Abnormal tool exits could bypass collection of partial result files; stdout/stderr and parser status were not consistently durable.
- Finding/evidence IDs used random fragments, so replay could create duplicate rows instead of updating an artifact-derived identity.
- Evidence artifact hashes were checked, but a size/hash mismatch was not consistently reflected as a failed execution with the affected findings excluded from synthesis.
- Gemini input was capped/truncated without guaranteeing coverage of all findings. Empty synthesis could be accepted for a nonempty finding set; recommendation output lacked the desired structured, cited contract.
- Reports did not consistently expose synthesis status, artifact-integrity failures, and analysis limitations as a dedicated section.

These are code-level baseline findings. Historical numbers from the prior audit are treated as a scenario to reproduce, not as proof about a current external run.

## Risks and design constraints

- A noisy-output parser must preserve exact raw bytes, reject ambiguous documents, and apply tool-specific schema validation after extraction.
- Stable identifiers must include commit, tool/rule, normalized location, and content/provenance so distinct findings do not collapse.
- Artifact integrity failure must prevent the affected evidence from being represented as verified. Structural path and symlink violations remain fail-closed.
- More artifacts consume bounded disk space. Existing resource/output limits and Worker cleanup behavior must remain intact.
- Gemini retries must be bounded by a total deadline and may not weaken citation validation or claim unsupported evidence.
- SQLite schema changes must be additive and preserve legacy database readability.
- There is no transaction spanning remote execution, transfer, local artifact publication, and SQLite. A process crash before local artifact publication cannot be guaranteed to replay the Worker result; the separate watchdog/orphan cleanup remains necessary.

## Result of the implementation phase

The remediation and verification are recorded in [RELIABILITY_IMPLEMENTATION_REPORT.md](RELIABILITY_IMPLEMENTATION_REPORT.md), [EVIDENCE_PIPELINE.md](EVIDENCE_PIPELINE.md), [GEMINI_SYNTHESIS.md](GEMINI_SYNTHESIS.md), and [REGRESSION_TEST_REPORT.md](REGRESSION_TEST_REPORT.md). The synthetic Bandit regression reconstructs all 199 findings and checks their raw artifact provenance. No live analysis was run, so behavior against the historical remote job or an arbitrary target repository remains unverified.
