# RepoMind AI — security audit

Локальная реализация review и regressions проверены; live infrastructure не запускалась.

## Локально подтверждено

- Pinned SHA, полный snapshot manifest/content verification.
- Archive size/count/ratio limits; traversal, absolute paths, symlink/hardlink/device rejection; secret filtering.
- Repository code не выполняется на Control Plane; worker tools allowlisted.
- Deny-all API policy readback до transfer; mismatch блокирует upload.
- Tests disabled by default; consent, freeze, snapshot manifest, controlled conftest, plugin autoload off, bounded output.
- JUnit XML использует defusedxml.
- Evidence привязывает job/snapshot/execution/artifact SHA; duplicate ID и неверная фаза отклоняются.
- Gemini input bounded/redacted и помечен untrusted; строгая schema/citation/timeout проверки.
- Gemini connector ID в RepoMind читается только из `SPRITES_GEMINI_CONNECTOR_ID`; request/response bodies, URL и connector ID не добавляются в логи ошибок.
- Модель конфигурируется через `GEMINI_MODEL` (default `gemini-3.5-flash-lite`); retry bounded и учитывают `Retry-After`.
- Cleanup проверяет absence readback. CLI при retrieval проверяет SHA-256, принадлежность путей каталогу отчётов, согласованность JSON/Markdown; подмена Markdown, валидного JSON и malformed JSON блокируется общей ошибкой.

Policy API readback — не доказательство фактической сетевой изоляции.

## Остатки

| Severity | Риск |
|---|---|
| High | Нет независимого effective egress probe |
| High | Нет live GitHub/Gemini/Sprite end-to-end |
| Medium | Citation IDs не доказывают semantic entailment |
| Medium | Неполная fault matrix: ambiguous create, Gemini fallback failure, partial retry, report rendering/persistence failure и прямое повреждение SQLite row |
| Medium | Ruff S108: hardened /tmp mypy path не проверен на реальном Sprite filesystem |
| Low | Redaction pattern-based, не универсальный DLP |

Full Ruff S scan: 6 сообщений: enum PASS false positive, три SQL placeholder warnings с bound parameters, два /tmp warnings. Ранее S110 silent catches заменены диагностикой.

Реальные ресурсы, credentials, egress policy и платные API не изменялись.
