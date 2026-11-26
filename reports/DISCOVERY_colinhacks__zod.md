# 🧭 RepoMind AI — Project Discovery Report: `colinhacks/zod`

- **Repository:** [colinhacks/zod](https://github.com/colinhacks/zod) (`main`)
- **Description:** TypeScript-first schema validation with static type inference
- **Total Files in Git Tree:** 746
- **Recommended Profile:** `typescript`
- **AI Model (Function Calling):** `gemini-3.5-flash-lite`
- **Discovered At (UTC):** `2026-11-26T07:41:10.051919+00:00`

## 1. 💻 Detected Languages
- **TypeScript:** 517 files (97.9%) `[.cts, .mts, .ts, .tsx]`
- **JavaScript:** 9 files (1.7%) `[.cjs, .js, .mjs]`
- **Shell:** 2 files (0.4%) `[.sh]`

## 2. 🧩 Frameworks, Libraries & Test Tools
- **Next.js** (`web_framework`, CONFIRMED) — _Dependency 'next' in packages/docs/package.json_
- **React** (`ui_framework`, CONFIRMED) — _Dependency 'react' in packages/docs/package.json_
- **Zod** (`data_validation`, CONFIRMED) — _Dependency 'zod' in package.json_
- **TypeScript Compiler (tsc)** (`compiler`, CONFIRMED) — _Dependency 'typescript' in package.json_
- **Prettier** (`formatter`, CONFIRMED) — _Dependency 'prettier' in package.json_

### 🧪 Test Frameworks
- **Vitest** (CONFIRMED) — _Dependency 'vitest' in package.json_

## 3. 📦 Dependencies Summary
- **node** (106 deps): `@arethetypeswrong/cli`, `@biomejs/biome`, `@seriousme/openapi-schema-validator`, `@types/benchmark`, `@types/semver`, `@web-std/file`, `arktype`, `benchmark`, `chalk`, `console-table-printer`, `esbuild`, `execa`, `globby`, `husky`, `jsr`, `lint-staged`, `madge`, `mitata`, `prettier`, `recheck` (+86 more)

## 4. 🚀 Entry Points & CI/CD
- `./index.cjs` (`library_root`) — package.json main (packages/zod/package.json)
- `./dist/index.cjs` (`library_root`) — package.json main (packages/resolution/package.json)
- `./lib/index.js` (`library_root`) — package.json main (packages/tsc/package.json)
- `packages/bench/index.ts` (`app_entry`) — Canonical entry filename 'index.ts'
- `packages/mini/src/index.ts` (`library_root`) — Canonical entry filename 'index.ts'
- `packages/resolution/src/index.ts` (`library_root`) — Canonical entry filename 'index.ts'
- `packages/tsc/bench/index.ts` (`app_entry`) — Canonical entry filename 'index.ts'
- `packages/zod/src/index.ts` (`library_root`) — Canonical entry filename 'index.ts'
- `.github/workflows/claude-code-review.yml` (`workflow`) — CI automation workflow
- `.github/workflows/claude.yml` (`workflow`) — CI automation workflow
- `.github/workflows/iso-4217.yml` (`workflow`) — CI automation workflow
- `.github/workflows/lockstep.yml` (`workflow`) — CI automation workflow
- `.github/workflows/pullfrog.yml` (`workflow`) — CI automation workflow
- `.github/workflows/release.yml` (`workflow`) — CI automation workflow
- `.github/workflows/stale.yml` (`workflow`) — CI automation workflow

- **CI/Deploy (GitHub Actions):** `.github/workflows/claude-code-review.yml` — 1 job(s)
- **CI/Deploy (GitHub Actions):** `.github/workflows/claude.yml` — 1 job(s)
- **CI/Deploy (GitHub Actions):** `.github/workflows/iso-4217.yml` — 1 job(s)
- **CI/Deploy (GitHub Actions):** `.github/workflows/lockstep.yml` — Workflow
- **CI/Deploy (GitHub Actions):** `.github/workflows/pullfrog.yml` — Workflow
- **CI/Deploy (GitHub Actions):** `.github/workflows/release.yml` — Workflow
- **CI/Deploy (GitHub Actions):** `.github/workflows/stale.yml` — Workflow
- **CI/Deploy (GitHub Actions):** `.github/workflows/test.yml` — Workflow

## 5. 🏗️ Preliminary Architecture
- **Layout Type:** `monorepo`
- **Tests Present:** `True` | **CI Present:** `True` | **Docker Present:** `False`
- **Top-Level Modules:** `packages` (669 files), `(root)` (26 files), `logo` (16 files), `scripts` (11 files), `.github` (9 files), `.claude` (3 files), `.husky` (3 files), `.configs` (2 files), `.vscode` (2 files), `wiki` (2 files), `.codex` (1 files), `.devcontainer` (1 files)

### 🤖 Autonomous AI Synthesis
### Project Discovery Engineering Summary

- **Architecture Layout**: TypeScript-based monorepo managed via npm workspaces (`workspaces: ["packages/*"]`), containing core library packages (`packages/zod`, `packages/mini`, `packages/resolution`), tooling packages (`packages/bench`, `packages/tsc`, `packages/docs`, `packages/treeshake`, `packages/integration`).
- **Primary Core Library Entry Point**: `packages/zod/src/index.ts` (re-exporting from classic v4 external modules and aliasing the default export for tree-shaking compatibility).
- **Core Capabilities**: TypeScript-first schema validation and static type inference (`colinhacks/zod`).
- **Testing & Tooling Frameworks**: Utilizes **Vitest** for testing, with extensive benchmark suites (`packages/bench`), Biome for linting/formatting, and TypeScript compiler integrations (`tsc`).
- **CI/CD & Workflows**: GitHub Actions workflows configured in `.github/workflows/` (including test suites, lockstep, release, and Claude code review integrations).

## 6. 🔍 Inspection Trace
- **Manifests Fetched (20):** `package.json`, `packages/bench/package.json`, `packages/docs/package.json`, `packages/integration/package.json`, `packages/mini/package.json`, `packages/resolution/package.json`, `packages/treeshake/package.json`, `packages/tsc/package.json`, `packages/zod/package.json`, `packages/bench/tsconfig.json`, `packages/docs/tsconfig.json`, `packages/integration/tsconfig.json`, `packages/mini/tsconfig.json`, `packages/resolution/tsconfig.json`, `packages/tsc/tsconfig.json`, `packages/zod/tsconfig.json`, `tsconfig.json`, `.github/workflows/claude-code-review.yml`, `.github/workflows/claude.yml`, `.github/workflows/iso-4217.yml`
- **Files Read by AI (2):** `package.json`, `packages/zod/src/index.ts`
- **Function Calls Executed:** 5