# Backend notes (ответы на [уточнить] в README)

**Первый старт.** Схема применяется сама (`app/schema.sql`). Создаётся `cust_1` с балансом 0 и 4 заказа: `ord_headphones` $80, `ord_keyboard` $80, `ord_book` $25, `ord_coffee` $5. `$100` появляются после «Запустить проверку» / `POST /api/demo/reset`: reset очищает данные и проводит настоящий топап $100 через мок с вебхуком, поэтому в журнале видно, откуда деньги.

**Тесты.** `docker compose run --rm app pytest -q`; локально
`TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/payrecon_test pytest -q`.

**Сверка.** По расписанию каждые `RECONCILE_INTERVAL_SECONDS` (по умолчанию 60, 0 выключает) и вручную `POST /api/reconcile`. Окна по времени нет:
1. читает ленту изменений оператора `GET /mock/operator/payments?after_version=` по монотонному `version` от сохранённого курсора, страницами по 100; курсор не проходит изменения моложе 10 с (защита от поздно закоммиченных версий), они перечитываются в следующий раз;
2. второй проход запрашивает у оператора по id каждый локальный `pending`-топап.
Запуски сериализованы `pg_advisory_lock`, так что несколько инстансов и ручной клик не пересекаются. В каждом запуске: `recovered`, `marked_failed`, `anomalies` (расхождение суммы, неизвестный топап, нарушение инвариантов).

**Идемпотентность зачисления.** Условный `UPDATE topups SET credited=true ... WHERE id=:id AND credited=false` в одной транзакции с изменением баланса и записью журнала. Второй конкурент ждёт блокировку строки, перепроверяет WHERE и ничего не меняет. Страховка: `UNIQUE (kind, ref_id)` в `ledger_entries`. Ключ — id топапа (`merchant_ref` у оператора); сумма и `operator_payment_id` сверяются, расхождение не зачисляется.

**Оплата.** В одной транзакции: `UPDATE orders SET status='paid' WHERE id=:o AND status='unpaid'`, затем `UPDATE customers SET balance_cents = balance_cents - :a WHERE id=:c AND balance_cents >= :a`. Если вторая строка не обновилась — откат и 409 `insufficient_funds`. Страховка `CHECK (balance_cents >= 0)`. Не `SELECT ... FOR UPDATE`.

**Лимит на сервере.** 1 цент … $10 000, иначе 400 `invalid_amount`.

**Тесты (32).**
- Главная проверка: `tests/test_topups_and_reconciliation.py::test_lost_webhook_is_recovered_and_late_webhook_does_not_double_credit`, плюс `test_duplicate_and_racing_deliveries_credit_once` (дубль вебхука + 10 redeliver + 2 сверки параллельно).
- Гонка: `tests/test_concurrent_payments.py::test_two_concurrent_80_dollar_payments_on_100_balance`; повтор 20 раз `test_race_is_stable_over_many_rounds`; стресс `test_many_parallel_payments_never_overdraw` (20×$10 на $100 → ровно 10 успешных); `test_same_order_paid_twice_concurrently`.
- Остальные: вебхук без сверки, задержанный вебхук после сверки, вебхук потерян пока магазин недоступен, отказ не зачисляется, поддельная подпись → 401, расхождение суммы → не зачислено, пагинация сверки на 25 операциях.
- Тесты ловят реальные баги: если заменить списание на «прочитать баланс, потом записать», падают 22 теста гонки; если убрать `credited = false`, падают 6 тестов сверки.

**Диагностика.** `GET /api/health/invariants` (баланс == сумма журнала, каждое зачисление/оплата ровно одна запись; 500 при нарушении), `GET /api/webhooks/events` (входящие вебхуки и результат обработки), `GET /api/reconciliations`, `GET /mock/operator/webhooks?payment_id=` (журнал доставок мока). Страница оплаты мока `/mock/operator/checkout/{id}` с выбором режима вебхука: deliver / delay / drop / duplicate.

**Ограничения.** Отложенный вебхук мока хранится в памяти и теряется при рестарте (нарочно: это сценарий для сверки). Мок не делает ретраев. Возвраты и чарджбэки вне объёма. Если оператор позже сообщит, что зачисленный платёж failed, это не списывается автоматически. Схема без миграций (идемпотентный SQL при старте).

## Раунд 2

**Защита от дублей при создании пополнения.** `POST /api/topups` принимает заголовок `Idempotency-Key` (одна попытка оплаты = один ключ) и необязательное поле `order_id`. Повтор с тем же ключом, в том числе 10 параллельных, возвращает ту же заявку (`replayed: true`) и тот же платёж у оператора, вторая не создаётся: уникальный индекс `(customer_id, idempotency_key)`. Тот же ключ с другой суммой или заказом → 422 `idempotency_key_reused`. Если заявка уже завершена, повтор возвращает её с `checkout_url: null`. `order_id` сохраняется и отдаётся в `GET /api/topups`. Если оператор недоступен при создании, заявка остаётся `pending` (повтор с тем же ключом её дорегистрирует); через 15 минут без платежа у оператора сверка помечает её `failed` с `failure_reason = operator_unavailable`.

**Демо без сброса cust_1.**
- `POST /api/demo/race-setup` → `{customer_id, order_ids:[2 шт.], balance_cents: 10000}`. Каждый вызов создаёт нового покупателя `cust_race_...` с $100 (настоящее пополнение с вебхуком) и двумя заказами по $80.
- `POST /api/demo/loadtest {levels:[1,10,25,50,100,200]}` → `[{concurrency, customer_id, p50_ms, p95_ms, max_ms, ok, rejected, errors, expected_ok, balance_cents, balance_ok}]`. На каждый уровень свой покупатель `cust_lt_...`, N заказов по $1 и баланс ровно на половину; все оплаты уходят одновременно настоящими HTTP-запросами. `balance_ok` = принято ровно сколько по карману, ошибок нет, баланс не ушёл в минус. Лимит: до 10 уровней, каждый до 500.
- `POST /api/demo/reset` по-прежнему стирает всё.

Замер на одном uvicorn-воркере с локальным Postgres 16 (4 ядра): 200 параллельных оплат → p50 1.3 с, p95 1.6 с, 100 принято, 100 отклонено, 0 ошибок. Время растёт линейно, потому что все оплаты одного покупателя идут через одну строку баланса и сериализуются по ней. Это осознанная цена корректности. Разные покупатели друг друга не ждут.

**Новые тесты (всего 43).**
- `tests/test_idempotency_and_scenarios.py`: `test_same_idempotency_key_returns_same_topup`, `test_concurrent_double_click_creates_one_topup`, `test_key_reused_for_different_amount_is_rejected`, `test_different_keys_create_different_topups`, `test_replay_after_credit_does_not_reopen_payment`, `test_three_topups_only_the_confirmed_one_is_credited` (сценарий а), `test_three_lost_webhooks_recovered_by_one_reconciliation` (сценарий б: $100 → одна сверка → $160, три записи журнала, повторная сверка и поздние вебхуки сумму не меняют), `test_race_setup_does_not_touch_cust_1`.
- `tests/test_load.py`: `test_200_parallel_payments_no_overdraft` (200 оплат по $1 на $120 → ровно 120/80), `test_100_webhook_deliveries_mixed_with_reconciliations_and_payments` (50 пополнений × 2 доставки вебхука + 5 сверок + 40 оплат вперемешку → каждое пополнение зачислено ровно раз, баланс не уходил в минус), `test_loadtest_endpoint`.

**Найденный баг.** `test_200_parallel_payments_no_overdraft` при первом запуске упал через 30 с: `QueuePool limit of size 20 overflow 20 reached, connection timed out`. Причина: при отказе по нехватке средств `pay_order` брал из пула второе соединение, чтобы прочитать текущий баланс, не отпустив первое. Когда все 40 соединений заняты запросами, ждущими второе, пул встаёт намертво. Воспроизведение: вернуть в ветку `insufficient_funds` вызов `self.get_customer(...)` и запустить этот тест, он падает с той же ошибкой за 31 с. Исправление: вся оплата, включая ошибочные ветки, идёт на одном соединении. Плюс `idle_in_transaction_session_timeout = 30s`, чтобы оборванный посреди транзакции запрос не держал блокировку строки вечно. Деньги при этом баге не терялись (лишних списаний не было), но сервис переставал отвечать под нагрузкой.

**Запуск тестов из чистого клона.** В `pytest.ini` добавлен `pythonpath = .`, поэтому голый `pytest` из корня находит пакет `app`.

## Раунд 3: готовые сценарии демо

Все сценарии работают на новых покупателях (`cust_demo_...`, `cust_lt_...`, `cust_fault_...`), `cust_1` не трогают. Ожидания асинхронные, сервер во время задач отвечает (GET баланса во время замера на 200 и проверки сбоев занял 37 мс).

- `GET /api/reconcile/schedule` → `{interval_seconds, last_run_at, last_trigger, next_run_at|null}`. `next_run_at` равен null, когда планировщик выключен (`interval_seconds = 0`) или сверка идёт прямо сейчас. Интервал по умолчанию теперь 15 с, в compose тоже.
- `POST /api/demo/lost-webhook` → `{customer_id, topup_id, operator_payment_id}`: заявка на $10 подтверждена у оператора, вебхук потерян (`drop`).
- `POST /api/demo/loadtest/jobs {preset: "quick"|"extended"}` → `{job_id}`. quick = [1,5,10,25,50], extended = [1,10,25,50,100,200]. Если замер уже идёт, ответ 409 `{error:"job_running", job_id}`.
  `GET /api/demo/loadtest/jobs/{id}` → `{job_id, kind, status: running|done|failed, started_at, finished_at, preset, levels, levels_done, current_level, results:[{concurrency, requests, p50_ms, p95_ms, max_ms, ok, rejected_insufficient_funds, unexpected_errors, balance_ok, customer_id}], error}`. В `results` попадают только завершённые этапы. `unexpected_errors` считает всё, кроме 200 и 409 `insufficient_funds`.
- `POST /api/demo/fault-check {fault: "drop"|"delay", ratio: 0|25|50|100, count: 1..100 (по умолчанию 20), delay_seconds: 0..60 (по умолчанию 10)}` → `{job_id}`. Одновременно идёт одна проверка, повторный запуск даёт 409, как у замера.
  `GET /api/demo/fault-check/{id}` → `{job_id, kind, status, started_at, finished_at, phase, fault, ratio, count, customer_id, confirmed, faulted, via_webhook, recovered_by_reconciliation, late_webhooks_after_reconciliation, balance_changed_by_late, duplicates, balance_ok, balance_cents, reconciliation_run_id, error}`.
  Ход проверки: `count` пополнений по $1, из них ровно `round(count·ratio/100)` (половина округляется вверх) с потерянным или задержанным уведомлением, сбойные равномерно распределены по пачке. Дальше одна ручная сверка. При `drop` после неё приходят поздние вебхуки по потерянным, при `delay` ждём, пока задержанные доставятся сами. В конце проверяются баланс и журнал. `phase` описывает этап по-русски, в конце «Готово».
  Замер на uvicorn: delay 25% из 20 → 20/5/15/5, 5 поздних, `balance_changed_by_late = 0`, `duplicates = 0`, `balance_ok = true`.
- Задачи хранятся в памяти процесса: при рестарте пропадают, и у каждого инстанса свои. Для демо этого достаточно, очередью задач это не является.

Тесты (`tests/test_demo_jobs.py`, всего 50): `test_reconcile_schedule`, `test_lost_webhook_scenario`, `test_loadtest_job_quick_and_single_flight`, `test_fault_check_drop_25_percent` (ровно 5 сбоев из 20 → 15/5, 5 поздних, баланс не меняется), `test_fault_check_delay_50_percent`, `test_fault_check_edge_ratios` (0% и 100%), `test_faulted_count_rounding`.
