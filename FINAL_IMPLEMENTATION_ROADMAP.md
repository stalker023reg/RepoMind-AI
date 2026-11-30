# RepoMind AI — roadmap

## Завершено

- Read-only audit до source changes.
- Production composition, CLI analyze, mock happy-path request-to-report E2E.
- 19 locked Linux CPython 3.13 wheels; pinned Docker build и offline install.
- Evidence/Gemini/input redaction hardening, defusedxml.
- 449 full tests, 316 D6 regression; quality gate; mypy 59 modules.
- Актуализированы README, acceptance, audit, release, security, deployment, demo и changelog.

## Осталось

1. **Fault matrix:** отдельно покрыть ambiguous worker create, Gemini fallback exhaustion, partial retry, report rendering/persistence failure и повреждение SQLite row; проверять status, diagnostics/redaction и cleanup. Подмена JSON/Markdown при report retrieval уже покрыта E2E.
2. **Live contract:** после отдельного разрешения проверить GitHub SHA/snapshot, Gemini Gateway и Sprite lifecycle без исполнения repository tests.
3. **Egress:** провести отдельный network probe; policy_config_verified не означает изоляцию.
4. **Quality:** 78 RepoMind Ruff, 222 workspace findings. Триаж BLE001/security, затем style; без массового autofix и без правок соседних проектов.
5. **Semantic grounding:** citations валидны структурно, entailment не доказана; ограничить claims или добавить проверяемую оценку.

Cloud mutations, платный API и execution требуют отдельного согласования.
