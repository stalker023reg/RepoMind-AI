# 🛡️ Stage 2 — Full Static Audit of CS2 Instant Alert

> **Target Repository:** [`stalker023reg/cs2-instant-alert`](https://github.com/stalker023reg/cs2-instant-alert) (`main` @ `667279c5991d3ff486ae2c532128e2ba972a9870`)  
> **Audit Date:** 2026-11-24  
> **Execution Method:** Read-only autonomous 7-stage audit inside **Fly.io Sprite** (`cs2-intelligence-agent`) via **Sprites GitHub Connector** + **Gemini Function Calling** (`AuditEvidenceValidator` & `SQLite MemoryStore`), cross-verified line-by-line against `origin/main`  
> **Live Sprite Audit ID:** `BOT_AUDIT_20261124_193646` (Raw trace: [RAW_AGENT_AUDIT_TRACE.json](file:///d:/Work/Vibe%20Code/CS2%20Agent/reports/RAW_AGENT_AUDIT_TRACE.json), Curated JSON: [BOT_AUDIT_FINDINGS_2026-11-24.json](file:///d:/Work/Vibe%20Code/CS2%20Agent/reports/BOT_AUDIT_FINDINGS_2026-11-24.json))  
> **Production Safety:** Strictly read-only. Zero files modified, zero PRs/commits created, zero notifications sent.

---

## 1. Executive Summary

`CS2 Instant Alert` — зрелый асинхронный сервис мониторинга обновлений Counter-Strike 2 (Python 3.11+, FastAPI, `steam[client]` в изолированном gevent-потоке, PostgreSQL + SQLAlchemy, `python-telegram-bot`, Google Gemini + GameTracking-CS2). Архитектура хорошо структурирована (DI-контейнер `dependency-injector`, event-driven шина, изоляция gevent-hub от asyncio, защита токена Telegram в логах, дедупликация доставки через уникальный constraint БД).

Однако статический аудит ветки `main` на GitHub (`667279c5991d3ff486ae2c532128e2ba972a9870`) выявил **ряд серьёзных архитектурных и логических дефектов** (`CONFIRMED_FACT`):

| Серьёзность | Кол-во | Ключевые проблемы |
|---|---:|---|
| **CRITICAL** | 0 | — |
| **HIGH** | 6 | Заглушка `determine_criticality()` $\to$ `False`; отсутствие PICS fallback на `origin/main`; обрыв diff при >=300 файлах на `origin/main`; неточный поиск коммита (`per_page=5`); обрыв HTML-тегов при >2500 символах на `origin/main`; нереализованная многоканальность (есть только Telegram) |
| **MEDIUM** | 12 | Отключённый `RetryEngine`; безвозвратная потеря уведомлений в Quiet Hours + краш на невалидной TZ; риск build ping-pong; `CredentialEncryptor` не используется в runtime; отсутствие пост-генерационной валидации Gemini + потеря `language='en'` в fallback; недостаточный backoff 1.0s в `GeminiAnalysisService`; пропуск empty-patch/переименованных файлов; обрезка diff без флага `is_truncated`; дрейф временного окна `SteamNewsFetcher`; отсутствие `RetryAfter` при редактировании сообщений; сломанный legacy `/test` модуль; критические пробелы в тестах и отсутствие CI |
| **LOW** | 6 | `Update.size_bytes = 0`; `HealthService` проверяет `.connected` вместо `logged_on`; отсутствующий guard в `TranslationService`; `sent_at = detected_at` + Markdown-звёздочки в HTML-сообщении админам; жёсткий `os._exit(1)` в Watchdog и неиспользуемый Redis; хардкод channel ID и слабые дефолтные секреты |
| **INFO** | 2 | `tracked_depots` в `cs2.toml` является мёртвым конфигом (не влияет на мониторинг); DB UniqueConstraint корректно блокирует дубли по `update_id` |

> [!IMPORTANT]
> **Важное наблюдение по состоянию репозитория:** В ходе сверки выявлено, что ветка `main` на GitHub (`667279c5991d3ff486ae2c532128e2ba972a9870`) отстаёт на **10 локальных коммитов** от локальной копии разработчика (`cd9f1d7`). Эти 10 незапушенных коммитов уже устраняют часть проблем (`SteamCMDFallbackMonitor`, raw diff fallback для $\ge 300$ файлов, `close_unclosed_html_tags`, `_cb` + RSS fallback в `SteamNewsFetcher`), но они отсутствуют в публичном `origin/main`. Все утверждения ниже привязаны строго к состоянию GitHub `origin/main` с явными пометками там, где проблема уже исправлена локально.

---

## 2. Архитектура проекта

```
┌────────────────────────────────────────────────────────────────────────────┐
│                     FastAPI Lifespan (app/api/app.py)                      │
│  DI Container (app/core/container.py) • PostgreSQL (asyncpg) • Health API  │
└──────┬──────────────────────┬───────────────────────┬──────────────────────┘
       │                      │                       │
┌──────▼──────────┐   ┌───────▼──────────┐   ┌────────▼─────────────────────┐
│ Monitoring      │   │ EventBus         │   │ Telegram Bot & Watchdog      │
│ Orchestrator    │   │ (asyncio.Queue)  │   │ • Bot Handlers (admin/menu)  │
│ (scheduler/)    │   └───────┬──────────┘   │ • SilentWatchdogService      │
└──────┬──────────┘           │              │ • RetryEngine (DISABLED!)    │
       │                      │              └──────────────────────────────┘
       ▼                      ▼
┌───────────────────┐  ┌─────────────────────────────────────────────────────┐
│ AsyncSteamClient  │  │ Подписчики на UpdateDetectedEvent                   │
│ (gevent thread)   │  │                                                     │
│ • PICSMonitor     │  │ 1) NotificationManager -> NotificationDispatcher    │
│ • WebAPIMonitor*  │  │    └─ Channels: ONLY TelegramChannel (no Pushover/  │
│ • StoreMonitor*   │  │       Discord/ntfy/SMTP/Webhook in channels/)       │
│                   │  │                                                     │
│ *не используются  │  │ 2) PatchNotesService (Stage 2 + Stage 3)            │
│  как fallback в   │  │    ├─ SteamNewsFetcher (ISteamNews API)             │
│  origin/main      │  │    ├─ GitHubDatamineFetcher (GameTracking-CS2)      │
└───────────────────┘  │    ├─ TranslationService (DeepL)                    │
                       │    ├─ GeminiAnalysisService (Google GenAI)          │
                       │    ├─ TelegramChannel.edit_update_alert()           │
                       │    └─ XPublisherService (Tweepy v2, bypasses        │
                       │       NotificationDispatcher)                       │
                       └─────────────────────────────────────────────────────┘
```

### Ключевые подсистемы (проверено по коду `origin/main`):
* **Steam Client & PICS (`app/steam/`):** `AsyncSteamClient` изолирует gevent-библиотеку `steam` в отдельном OS-потоке (`SteamClientThread`) с очередью `queue.Queue` и преобразованием `BaseException` (`gevent.Timeout`) в `SteamConnectionError`. `PICSMonitor` запрашивает `get_product_info(apps=[730])`, парсит ветки (`branches`) и все числовые депоты (`depots`). `WebAPIMonitor` и `StoreMonitor` реализованы, но в `MonitoringOrchestrator` их данные фактически не используются.
* **Конфигурация игр (`config/games/cs2.toml`, `scripts/seed_games.py`):** Сидер записывает запись `Counter-Strike 2` (`steam_app_id=730`) в таблицу `games`. Поле `tracked_depots = [731, 2347771]` в `cs2.toml` нигде не читается в runtime.
* **БД и Redis (`app/database/`, `app/models/`, `app/repositories/`):** PostgreSQL + SQLAlchemy 2.0 (asyncpg) хранит `games`, `steam_app_state`, `updates`, `build_history`, `users`, `subscriptions`, `notification_channels`, `notification_history`, `alert_acknowledgements`. **Redis** проверяется в `HealthService._check_redis()`, но **не используется** ни шиной событий (`EventBus` — только `asyncio.Queue` в памяти), ни кешированием.
* **Логирование (`app/core/logging.py`):** `structlog` с разделением по файлам (`system.log`, `steam.log`, `notifications.log`, `telegram.log`, `errors.log`) и `SensitiveDataFilter`, который маскирует токен Telegram Bot API в URL.

---

## 3. Карта прохождения обновления (фактическая цепочка вызовов)

```
1. [Steam PICS] MonitoringOrchestrator._monitoring_loop() (app/scheduler/tasks.py:L115)
   └─> MultiSourceMonitor.check_app(730, sources=[PICS]) (L134)
       └─> PICSMonitor.get_app_data(730) -> AppUpdateData (все числовые депоты + branches)
2. [Обнаружение] UpdateService.process_steam_data() (app/services/update_service.py:L43)
   ├─> Сравнение: public_build_id != previous_build_id (L64-L67)
   ├─> Сохраняет SteamAppState (last_build_id, last_change_number — без last_manifests!) (L84-L90)
   └─> При новом патче -> _handle_new_update() (L127):
       ├─> prev_manifests берётся из UpdateRepository.get_latest_for_game() (L137)
       ├─> data.compute_depot_diff(prev_manifests) по всем депотам (L141)
       ├─> determine_criticality(depot_changes) -> ВСЕГДА (False, "Обновление")! (L146)
       ├─> Создаёт запись Update (size_bytes=None) (L148-L159)
       └─> EventBus.publish(UpdateDetectedEvent(..., is_critical=False)) (L184-L194)
3. [Stage 1 — Мгновенное уведомление] EventBus._process_events() -> NotificationManager.handle_update_detected()
   ├─> Фильтр тихих часов: if user.quiet_hours_enabled and not event.is_critical -> ПРОПУСК НАВСЕГДА (L67-L70)
   └─> NotificationDispatcher.dispatch_to_user() (app/notifications/dispatcher.py:L38):
       ├─> Берёт активные каналы пользователя -> работает ТОЛЬКО "telegram"
       ├─> Создаёт NotificationHistory (UniqueConstraint защита от дублей) (L99-L115)
       ├─> TelegramChannel.send_update_alert() (с RetryAfter x3) -> сохраняет provider_message_id
       └─> При отказе канала: if not event.is_critical: break (эскалация заблокирована!) (L81-L82)
4. [Stage 2 и Stage 3 — Обогащение] EventBus -> PatchNotesService._poll_loop() (app/services/patch_notes_service.py:L131)
   ├─> Раз в 30-45с (до 45 мин) опрашивает:
   │   ├─> SteamNewsFetcher.fetch_latest_patchnotes() -> при успехе Stage 2 (DeepL -> edit_update_alert)
   │   └─> GitHubDatamineFetcher.fetch_matching_commit() -> GameTracking-CS2
   ├─> Ожидает до 25 мин официальный патчноут Valve, затем запускает _process_and_edit_final():
   │   ├─> GeminiAnalysisService.analyze_update(raw_patch_notes, git_diff, manifest_changes)
   │   ├─> _sanitize_telegram_html() (без проверки фактов против diff!)
   │   ├─> PatchNotesService._edit_messages() -> последовательно edit_message_text (без RetryAfter)
   │   └─> Если x_enabled: XPublisherService.publish_thread() (отдельно от Dispatcher)
```

---

## 4. Найденные дефекты (`CONFIRMED_FACT`)

### `[AUDIT-UPD-001]` Заглушка `determine_criticality()` навсегда отключает обход тихих часов и резервную эскалацию
* **Серьёзность:** `HIGH` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** [app/utils/depot_filter.py:L95-L97](file:///d:/Work/Vibe%20Code/CS2/app/utils/depot_filter.py#L95-L97)
* **Цепочка вызовов:** `UpdateService._handle_new_update` (`L146`) $\to$ `determine_criticality` $\to$ `UpdateDetectedEvent(is_critical=False)` $\to$ `NotificationManager.handle_update_detected` (`L67`) и `NotificationDispatcher.dispatch_to_user` (`L81`).
* **Фрагмент кода:**
  ```python
  def determine_criticality(depot_changes: dict[str, Any] | list[Any] | None) -> tuple[bool, str]:
      """Return standard update status."""
      return False, "Обновление"
  ```
* **Проверка 3 ключевых вопросов архитектуры:**
  1. **Может ли критическое событие обойти режим тихих часов?** Код условия `if user.quiet_hours_enabled and not event.is_critical:` (`manager.py:L67`) написан корректно, **но фактически не может сработать никогда**, так как `event.is_critical` всегда `False`.
  2. **Может ли критическое событие запустить резервный канал после неудачи основного?** Код условия `if not event.is_critical: break` (`dispatcher.py:L81`) написан корректно, **но фактически не запускает эскалацию никогда**.
  3. **Лишает ли постоянное `False` систему этих возможностей?** **Да, подтверждено кодом.**
* **Влияние на пользователя:** Ночные патчи CS2 (даже обязательные клиентские обновления, требующие рестарта игры) пропускаются у всех пользователей с DND.
* **Рекомендация:** Реализовать вычисление критичности при изменении клиентских бинарных депотов (`733`, `734`) или основного контента (`731`, `2347770`).

---

### `[AUDIT-MON-001]` Отсутствие fallback-источника при сбое PICS и игнорирование `WEB_API` в Race Mode (на GitHub `main`)
* **Серьёзность:** `HIGH` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** `app/scheduler/tasks.py:L130-L162` (ветка `origin/main` @ `667279c`)
* **Фрагмент кода:**
  ```python
  sources = [SteamSource.PICS]
  if app_state.race_mode_active:
      sources.append(SteamSource.WEB_API)
  results = await self.monitor.check_app(game.steam_app_id, sources=sources)
  if SteamSource.PICS in results:
      ...
  else:
      await logger.awarning("monitoring_check_failed", game_id=str(game.id), source=SteamSource.PICS)
  ```
* **Техническое объяснение:** На GitHub `main` при недоступности PICS (или ошибке `_missing_token`) цикл логирует предупреждение и не использует альтернативный источник (`SteamCMD` / `Store`). Кроме того, при `race_mode_active == True` делается лишний HTTP-запрос к `WEB_API`, но `results[SteamSource.WEB_API]` нигде не обрабатывается. *(Примечание: в локальном незапушенном коммите `954512c` добавлен `SteamCMDFallbackMonitor`.)*
* **Рекомендация:** Синхронизировать локальный `SteamCMDFallbackMonitor` в `main` и убрать неиспользуемый вызов `WEB_API` из `_monitoring_loop`.

---

### `[AUDIT-DM-001]` Обрезка ответа GitHub REST API при $\ge 300$ файлах в коммите (на GitHub `main`)
* **Серьёзность:** `HIGH` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** `app/services/github_datamine_fetcher.py:L152-L165` (`origin/main` @ `667279c`)
* **Техническое объяснение:** GitHub API `/commits/{sha}` в JSON возвращает максимум 300 файлов. В крупных обновлениях CS2 (где меняются сотни C++ схем в `DumpSource2/schemas/`) алфавитно поздние файлы (`game/csgo/pak01_dir.txt`, `game/csgo/steam.inf`) полностью выпадают из ответа. На `origin/main` отсутствует fallback на `Accept: application/vnd.github.v3.diff`. *(Примечание: исправлено локально в коммитах `16e6333` и `cd9f1d7`.)*
* **Рекомендация:** Опубликовать локальные фиксы в `main`, а также учитывать жёсткий лимит самого GitHub `.diff` endpoint (~20 000 строк / 1 MB) при мега-патчах.

---

### `[AUDIT-DM-002]` Ненадёжный поиск коммита (`per_page=5` без пагинации и захват первого коммита в окне)
* **Серьёзность:** `HIGH` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** [app/services/github_datamine_fetcher.py:L96-L138](file:///d:/Work/Vibe%20Code/CS2/app/services/github_datamine_fetcher.py#L96-L138)
* **Техническое объяснение:** Запрашиваются только 5 последних коммитов без пагинации (`per_page=5`). Так как GitHub возвращает их от новых к старым, цикл выбирает **самый новый** коммит, чей `commit_date >= detected_at - 10 мин`, не проверяя соответствие `ClientVersion`/`BuildID` или то, не является ли коммит откатом/правом на 9 минут раньше обнаружения. При `recover_pending_updates` за 90 минут или серии быстрых коммитов нужный коммит выходит за пределы 5 записей и теряется.
* **Рекомендация:** Увеличить `per_page=20` / передавать параметр `since=`, выбирать ближайший коммит после `detected_at` (с приоритетом изменения `steam.inf`).

---

### `[AUDIT-AI-001]` Поломка Telegram HTML при обрезке длинных отчётов >2500 символов (на GitHub `main`)
* **Серьёзность:** `HIGH` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** `app/services/gemini_analysis_service.py:L479-L489` (`origin/main` @ `667279c`)
* **Техническое объяснение:** На GitHub `main` при длине `summary_html > 2500` строка режется по `\n` без закрытия открытых тегов `<b>`, `<i>`, `<code>`. Передача незакрытых тегов в `edit_message_text(..., parse_mode=HTML)` вызывает `TelegramError: BadRequest (Can't parse entities)` — финальное сообщение Stage 3 не обновляется. *(Примечание: исправлено локально в коммите `52d9daa` через `close_unclosed_html_tags`.)*

---

### `[AUDIT-NOTIF-001]` Многоканальная доставка не реализована в коде (работает только Telegram; X в обход Dispatcher)
* **Серьёзность:** `HIGH` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** [app/core/container.py:L105-L114](file:///d:/Work/Vibe%20Code/CS2/app/core/container.py#L105-L114), [app/notifications/dispatcher.py:L62-L66](file:///d:/Work/Vibe%20Code/CS2/app/notifications/dispatcher.py#L62-L66)
* **Техническое объяснение:** Несмотря на настройки в `AppSettings` (`pushover_*`, `discord_webhook_url`, `ntfy_*`, `smtp_*`) и зависимость `aiosmtplib` в `pyproject.toml`, в каталоге `app/notifications/channels/` существует **только `telegram.py`**. В `Container.notification_channels` зарегистрирован лишь `"telegram"`. Любой другой канал в БД приводит к ошибке `unsupported_channel_type` в `NotificationDispatcher`.
* **Рекомендация:** Либо реализовать конкретные классы каналов `AbstractNotificationChannel`, либо удалить неиспользуемые настройки/зависимости до их реализации.

---

### `[AUDIT-DM-003]` Безмолвный пропуск удалённых/крупных файлов и искажение переименований
* **Серьёзность:** `MEDIUM` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** `app/services/github_datamine_fetcher.py:L318-L356` (`origin/main`)
* **Техническое объяснение:** Условие `if not patch:` отбрасывает удалённые файлы (`status='removed'`) без inline-diff и файлы, превысившие порог патча GitHub (~300 KB). Переименованные файлы (`status='renamed'`) игнорируют `previous_filename`.

---

### `[AUDIT-DM-005]` Сдвигающееся окно времени `SteamNewsFetcher`
* **Серьёзность:** `MEDIUM` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** `app/services/steam_news_fetcher.py:L70-L83` (`origin/main`)
* **Техническое объяснение:** `window_end = datetime.now(UTC) + timedelta(minutes=25)` вычисляется от текущего момента на каждом тике 45–90-минутного поллинга, расширяя верхнюю границу поиска до ~115 минут после `detected_at`. Отдельный более поздний пост в Steam News может привязаться к старому тихому патчу.

---

### `[AUDIT-AI-002]` Отсутствие пост-валидации галлюцинаций Gemini и потеря `language='en'` в fallback
* **Серьёзность:** `MEDIUM` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** `app/services/gemini_analysis_service.py:L158-L193` (`origin/main`)
* **Техническое объяснение:** 1) При пустом ответе (`L162`) или исключении (`L191`) вызывается `self._fallback_analysis(raw_patch_notes, depot_diff_html, git_diff)` **без передачи `language=language`** — англоязычные пользователи получают русский текст fallback. 2) Отсутствует программная проверка того, что упомянутые моделью числа, конвары и имена файлов реально присутствуют в `git_diff` / `raw_patch_notes`.

---

### `[AUDIT-NOTIF-002]` Полностью отключённый `RetryEngine` и отсутствие очереди повторной доставки сбойных уведомлений
* **Серьёзность:** `MEDIUM` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** [app/notifications/retry_engine.py:L71-L74](file:///d:/Work/Vibe%20Code/CS2/app/notifications/retry_engine.py#L71-L74)
* **Фрагмент кода:**
  ```python
  async def _process_retries(self) -> None:
      """Find pending retries and dispatch them."""
      # Retries disabled per user request
      return
  ```
* **Техническое объяснение:** Фоновая задача просыпается каждые 30 секунд и немедленно выходит. Более того, запрос `get_unacknowledged_critical()` ищет только `status='delivered'`, а уведомления со статусом `status='failed'` после исчерпания 3 попыток `TelegramChannel` **никогда не переотправляются** ни при жизни процесса, ни после перезапуска.

---

### `[AUDIT-NOTIF-003]` Потеря уведомлений в Quiet Hours и краш рассылки при невалидной таймзоне
* **Серьёзность:** `MEDIUM` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** [app/notifications/manager.py:L67-L70](file:///d:/Work/Vibe%20Code/CS2/app/notifications/manager.py#L67-L70), [app/utils/datetime.py:L71](file:///d:/Work/Vibe%20Code/CS2/app/utils/datetime.py#L71)
* **Техническое объяснение:** 1) Пропущенные в DND уведомления не откладываются в очередь, а отбрасываются (`continue`). 2) `zoneinfo.ZoneInfo(tz_name)` не обёрнут в `try/except`: одно невалидное значение `user.timezone` выбросит `ZoneInfoNotFoundError` и прервёт цикл постановки задач для всех остальных подписчиков.

---

### `[AUDIT-NOTIF-004]` Последовательное редактирование сообщений в Stage 2/3 без обработки `RetryAfter`
* **Серьёзность:** `MEDIUM` | **Уверенность:** `CONFIRMED_FACT`
* **Файл и строки:** [app/notifications/channels/telegram.py:L138-L147](file:///d:/Work/Vibe%20Code/CS2/app/notifications/channels/telegram.py#L138-L147), [app/services/patch_notes_service.py:L622-L647](file:///d:/Work/Vibe%20Code/CS2/app/services/patch_notes_service.py#L622-L647)
* **Техническое объяснение:** `edit_update_alert` не перехватывает `RetryAfter` (в отличие от `send_update_alert`). При массовой рассылке (>30 чатов подряд) редактирование Stage 2/3 может получить HTTP 429, тихо залогировать ошибку и при этом отметить в БД `last_edit_reason="DATAMINE_ANALYZED"`.

---

### `[AUDIT-MON-003]`, `[AUDIT-MON-005]`, `[AUDIT-AI-004]`, `[AUDIT-NOTIF-005]` (Минорные подтверждённые дефекты `LOW`)
* **`AUDIT-MON-003`** (`app/services/update_service.py:L136,152`): `size_bytes` жёстко задан как `0` $\to$ в БД всегда `None`, событие `patch_size_detected` является мёртвым кодом.
* **`AUDIT-MON-005`** (`app/services/health_service.py:L94-L97`): проверяется `client.connected` (TCP), а не `logged_on` / `_connected.is_set()`, что может скрывать зависший login handshake.
* **`AUDIT-AI-004`** (`app/services/translation_service.py:L47-L48`): вызов `text.strip()` без проверки `if not text:`.
* **`AUDIT-NOTIF-005`** (`app/notifications/dispatcher.py:L129` и `app/api/app.py:L165-L179`): в БД пишется `sent_at=event.detected_at` вместо фактического времени отправки (`datetime.now(UTC)`), искажая метрики задержки доставки; стартовый отчёт админам форматируется Markdown-звёздочками (`*CS2 Instant Alert started*`), но отправляется через `AdminNotifierService` с `ParseMode.HTML`.

---

### `[AUDIT-MON-004]` и `[AUDIT-NOTIF-006]` (Подтверждённые факты `INFO` — ложные гипотезы опровергнуты)
* **`AUDIT-MON-004` (`config/games/cs2.toml:L24-L28`):** `tracked_depots = [731, 2347771]` — неиспользуемый конфиг. `PICSMonitor` парсит и диффит **все** клиентские депоты через `CS2_DEPOT_NAMES` (`730, 731, 733, 734, 2347770, 2347771`), пропусков обновлений по этой причине нет.
* **`AUDIT-NOTIF-006` (`app/models/notification_history.py:L65`):** Дедупликация уведомлений при повторном `EventBus` событии для того же `update_id` работает надёжно благодаря `UniqueConstraint("user_id", "update_id", "channel_type")`.

---

## 5. Потенциальные проблемы (`TECHNICAL_INFERENCE` / `HYPOTHESIZED_IMPACT`)

1. **`[AUDIT-MON-002]` Риск build ping-pong и пустого `last_manifests` (`MEDIUM` | `CONFIRMED_FACT` механизм / `HYPOTHESIZED_IMPACT` проявление):**
   * `UpdateService.process_steam_data()` (`L64-L67`) использует строгое неравенство `public_build_id != previous_build_id` без проверки в `BuildHistory` или сравнения `int(new) > int(old)`.
   * При переключении CM-сервера Steam с устаревшим кешем (или при использовании `SteamCMDFallbackMonitor` из новых локальных коммитов) временный возврат предыдущего `build_id` вызовет ложный алерт «назад», а затем повторный алерт «вперёд».
   * Кроме того, `SteamAppState.last_manifests` (`app/models/steam_app_state.py:L36`) никогда не обновляется. Если предыдущее обновление было зафиксировано через branch-only источник (без депотов, `manifest_changes={}`), при следующем PICS-обновлении `compute_depot_diff` выдаст ложный diff по всем депотам сразу.
2. **`[AUDIT-DM-004]` Риск ложноотрицательных выводов Gemini при обрезке бюджета diff (`MEDIUM` | `CONFIRMED_FACT` обрезка / `HYPOTHESIZED_IMPACT` галлюцинация):**
   * При исчерпании `max_diff_chars` `GitHubDatamineFetcher` прерывает цикл (`break` на `L361, L368`), но не передаёт флаг `is_truncated` в `GitHubDatamineResult`. Gemini анализирует неполный diff как полный и может ошибочно заявить об отсутствии изменений в отрезанных секциях.
3. **`[AUDIT-AI-003]` Недостаточный backoff `1.0s` в `GeminiAnalysisService` (`MEDIUM` | `CONFIRMED_FACT`):**
   * Всего 2 попытки на модель с фиксированной паузой `1.0s` при 429/503 легко исчерпывают квоту (что подтверждено вживую во время самого Stage 2 аудита на бесплатном уровне Gemini API).

---

## 6. Проблемы надёжности

* **Потеря уведомлений при сбое:** Из-за отключённого `RetryEngine` (`AUDIT-NOTIF-002`) и отсутствия резервных каналов (`AUDIT-NOTIF-001`) единичный сбой Telegram API после 3 быстрых попыток навсегда оставляет пользователя без алерта. Перезапуск контейнера не восстанавливает `status="failed"` рассылки.
* **Потеря редактирований при росте аудитории:** Последовательный цикл `_edit_messages` без обработки `RetryAfter` (`AUDIT-NOTIF-004`).
* **`[AUDIT-REL-001]` Жёсткий выход `os._exit(1)` и ложная зависимость от Redis (`LOW` | `CONFIRMED_FACT`):**
  * `SilentWatchdogService` (`app/services/watchdog.py:L102`) завершает процесс через `os._exit(1)` без graceful shutdown БД и Steam.
  * Redis проверяется в `/api/ready` (`app/services/health_service.py:L57-L58`), но нигде не используется приложением — падение Redis делает сервис `503 not_ready` при полностью рабочей бизнес-логике.
* **Стойкие стороны надёжности:** Хорошо продумана изоляция `gevent` в отдельном потоке с перехватом `BaseException` (`app/steam/client.py:L314-L333`), supervisor-перезапуск упавшей задачи мониторинга (`app/scheduler/tasks.py:L85-L114`) и `recover_pending_updates()` на старте (90-минутное окно).

---

## 7. Проблемы безопасности

* **`[AUDIT-SEC-001]` Неиспользуемый `CredentialEncryptor` (`MEDIUM` | `CONFIRMED_FACT`):** `Container.encryptor` (`app/core/container.py:L61-L64`) инстанцируется, но **не вызывается ни в одном репозитории или канале**. Если `ENCRYPTION_KEY` не задан, он молча работает в режиме открытого текста без предупреждения в логах (`app/core/security.py:L58-L80`).
* **`[AUDIT-SEC-002]` Сломанный `/test` модуль и риск глобальной рассылки (`MEDIUM` | `CONFIRMED_FACT`):**
  * `app/bot/commands/test.py` (`L26-L42`) передаёт `game_id=730` (int вместо UUID) и несуществующее поле `is_critical=True` в модель `Update` — вызов вызовет `TypeError`.
  * Активный обработчик `handle_test` (`app/bot/handlers/test_notify.py:L34-L99`) отправляет глобальное тестовое уведомление **всем** активным пользователям, проверяя внутри лишь наличие пользователя в БД; защита держится только на внешнем роутере `router.py:L43` и `admin.py:L36`.
* **`[AUDIT-SEC-003]` Слабые дефолтные секреты и хардкод (`LOW` | `CONFIRMED_FACT`):** Дефолтные `"change-me"` для `app_secret_key` и `database_password` в `app/core/config.py:L37,44` (без валидации в `production`); хардкод канала `-1003957503737` и `cs2_alarm` в `app/services/user_onboarding.py:L57`; авто-назначение `is_admin=True` через `telegram_admin_ids`.
* **Положительные аспекты безопасности:** `SensitiveDataFilter` надёжно скрывает Telegram Bot Token в URL логов; CORS в `production` закрыт (`allow_origins=[]`); Swagger/ReDoc в `production` отключены (`docs_url=None`); SQL-запросы выполняются через параметризованный SQLAlchemy ORM; входящие webhook-эндпоинты отсутствуют (бот работает через long polling).

---

## 8. Недостатки тестирования

В репозитории присутствуют `tests/conftest.py`, `tests/test_refactored_pipeline.py`, `scripts/integration_test.py` и 9 модулей в `tests/unit/` (`test_core.py`, `test_gemini.py`, `test_github_datamine_fetcher.py`, `test_patch_notes_stages.py`, `test_regressions.py`, `test_resilience.py`, `test_scheduler_supervisor.py`, `test_steam.py`, `test_x_publisher.py`). Числовой процент покрытия статическим аудитом не измерялся (требует запуска `pytest --cov` в окружении с PostgreSQL/зависимостями).

### Выявленные критические пробелы (`[AUDIT-TEST-001]`):
1. **Отсутствие CI-пайплайна:** В репозитории нет `.github/workflows/` — тесты, `ruff` и `mypy` не запускаются автоматически на PR/push (есть только локальный `.pre-commit-config.yaml`).
2. **Тавтологический тест Quiet Hours:** В `tests/unit/test_core.py:L140-L148` тест `test_quiet_hours_same_day` проверяет `assert is_quiet_hours(...) or not is_quiet_hours(...)` — логическая тавтология, которая никогда не падает.
3. **Список наиболее важных недостающих тестов:**
   * Тесты на расчёт критичности `determine_criticality()` и сквозную проверку `is_critical == True` через `UpdateService` $\to$ `NotificationManager` $\to$ `NotificationDispatcher`.
   * Тест на обход тихих часов (`quiet_hours_enabled=True`) при `is_critical=True` и корректную обработку невалидных `timezone`.
   * Тест на резервную эскалацию каналов в `NotificationDispatcher` при `ChannelDeliveryError` и на дедупликацию при `IntegrityError`.
   * Тест на защиту от build ping-pong в `UpdateService.process_steam_data()` и корректное сохранение `last_manifests`.
   * Тесты на ошибки GitHub API (403 rate limit, 500, усечённый raw diff, удалённые/переименованные файлы) для `origin/main`.
   * Тест на `TelegramChannel.edit_update_alert()` с `RetryAfter` (после его добавления) и на восстановление `RetryEngine` для `status='failed'`.

---

## 9. Рекомендации по приоритетам

| Приоритет | Действие | Закрывает |
|---|---|---|
| **P0 (Срочно)** | Синхронизировать 10 локальных коммитов в GitHub `origin/main` (дает `SteamCMDFallbackMonitor`, фикс 300-файлового diff, `close_unclosed_html_tags`, `_cb`+RSS для Steam News). | `AUDIT-MON-001`, `AUDIT-DM-001`, `AUDIT-AI-001` |
| **P0 (Срочно)** | Реализовать реальную эвристику `determine_criticality()` в `app/utils/depot_filter.py` (проверка депотов `733`, `734`, `731`, `2347770`), оживив DND-bypass. | `AUDIT-UPD-001` |
| **P1 (Высокий)** | Решить судьбу многоканальности: реализовать Pushover/Discord/ntfy/Webhook (с обязательным шифрованием `CredentialEncryptor`) либо удалить мёртвые заглушки. | `AUDIT-NOTIF-001`, `AUDIT-SEC-001` |
| **P1 (Высокий)** | Добавить обработку `RetryAfter` и pacing в `TelegramChannel.edit_update_alert` / `PatchNotesService._edit_messages`; исправить `language=language` в `_fallback_analysis`; заякорить `window_end` в `SteamNewsFetcher` к `detected_at`; добавить монотоничную проверку `build_id` (анти ping-pong). | `AUDIT-NOTIF-004`, `AUDIT-AI-002`, `AUDIT-DM-005`, `AUDIT-MON-002` |
| **P2 (Средний)** | Внедрить пост-генерационную валидацию фактов Gemini против `filtered_diff` (по аналогии с `EvidenceValidator` в `cs2-intelligence-agent`); передавать флаг `is_truncated` в промпт; заменить `ZoneInfo` без `try/except`; удалить сломанный `app/bot/commands/test.py` и усилить проверку `is_admin` внутри `handle_test`. | `AUDIT-DM-004`, `AUDIT-NOTIF-003`, `AUDIT-SEC-002` |
| **P3 (Инфра/Тесты)** | Настроить GitHub Actions CI (`pytest` + `ruff` + `mypy`), заменить тавтологию в `test_quiet_hours_same_day`, добавить тесты на DND/эскалацию/ping-pong, убрать `Redis` из обязательного `/api/ready` или задействовать его, заменить `os._exit(1)` на graceful shutdown. | `AUDIT-TEST-001`, `AUDIT-REL-001`, `AUDIT-SEC-003` |

---

## 10. Ограничения проведённого аудита и карта покрытия файлов

1. **Тип аудита:** Исключительно статический read-only анализ исходного кода. Внешние сервисы (живой Steam CM, PostgreSQL БД в production, Telegram API, live Gemini API production-бота) не вызывались и не модифицировались. Динамическое нагрузочное тестирование и фактический расчёт `% coverage` через `pytest --cov` не выполнялись.
2. **Расхождение веток:** Аудит проведён строго по GitHub `origin/main` (`667279c5991d3ff486ae2c532128e2ba972a9870`), при этом зафиксированы различия с 10 локальными незапушенными коммитами (`cd9f1d7`).
3. **Покрытие файлов (`72` из `140` файлов изучено детально):**
   * **Проверены в Fly.io Sprite (53 файла через GitHub Connector) + дополнительная ручная сверка (19 файлов):** весь `app/steam/*`, `app/services/*`, `app/notifications/*`, `app/events/*`, `app/scheduler/*`, `app/core/*`, `app/api/*`, `app/bot/*`, `app/utils/depot_filter.py`, `app/utils/datetime.py`, `app/database/session.py`, ключевые модели (`user.py`, `update.py`, `steam_app_state.py`, `notification_history.py`, `notification_channel.py`) и репозитории (`update_repository.py`, `steam_state_repository.py`, `notification_repository.py`), `config/games/cs2.toml`, `fly.toml`, `pyproject.toml`, `.pre-commit-config.yaml` и все основные unit-тесты (`tests/unit/*`, `tests/test_refactored_pipeline.py`).
   * **Остались непроверенными (68 файлов):** детали Alembic-миграций (`app/database/migrations/versions/*`), вспомогательные репозитории (`base.py`, `build_history_repository.py`, `game_repository.py`, `subscription_repository.py`, `user_repository.py`), оставшиеся модели (`alert_acknowledgement.py`, `base.py`, `build_history.py`, `game.py`, `subscription.py`, `system_settings.py`), Pydantic-схемы (`app/schemas/*`), UI-шаблоны клавиатур/сообщений (`app/bot/ui/*`), Docker-конфигурации (`Dockerfile`, `docker/*`), `uv.lock`, `.env.example`, `README.md`/`ARCHITECTURE.md`/`docs/README.md`, `app/utils/formatting.py` и `scripts/integration_test.py`.
