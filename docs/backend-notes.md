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

## Раунд 4: строгая проверка и «Тест операций»

**Проверка `POST /api/topups`.** `amount_cents` должен быть строго целым числом от 1 до 1 000 000. `true`/`false`, строки, дроби, `1e3`, `null`, массивы дают 422 `{error:"validation_error", detail:[...]}` (тот же формат теперь у всех ошибок валидации). `order_id`, если передан, должен существовать и принадлежать покупателю, иначе 422 `{error:"order_not_found"}`. Некорректный запрос не создаёт заявку ни у магазина, ни у оператора и не меняет баланс (`tests/test_validation_and_pay_idempotency.py`).

**Idempotency-Key на `POST /api/orders/{id}/pay`.** Ключ занимается в той же транзакции, что и списание (таблица `payment_requests`), поэтому сохраняется только вместе с успешной оплатой. Повтор с тем же ключом, в том числе 10 параллельных, возвращает сохранённый ответ с `replayed: true` без второго списания. Тот же ключ на другой заказ даёт 422 `idempotency_key_reused`. После отказа ключ не расходуется: повтор проверяется заново. В ответе оплаты теперь всегда есть `replayed`.

**Имитация сбоев на сервере** (заголовок `X-Fault-Inject` на `/pay`, работает только для покупателей `cust_op_...` и при `ALLOW_FAULT_INJECTION=true`, для остальных 400):
- `transient_before_debit` возвращает 503 `transient_failure` до любых изменений;
- `lost_response_after_debit` проводит оплату, коммитит её и вместо ответа отдаёт 504 `response_lost`.

**Тест операций** (`app/shop/optest.py`). Отдельный покупатель `cust_op_...`, все операции идут через настоящий HTTP API. Состояние хранится в памяти процесса, одновременно идёт один запуск.
- `POST /api/optest/plan` (тело как у запуска) возвращает план с точными количествами или 400 `{error:"invalid_plan", reasons:[...]}`.
- `POST /api/optest/runs` возвращает `{run_id, plan}`. Если уже идёт другой запуск, 409 `{error:"run_active", run_id}`. Тело: `{mode: purchases|topups|mixed, purchases, topups, concurrency, faults:{purchase:{transient_before_debit, lost_response_after_debit}, topup:{webhook_lost, webhook_delay, delay_seconds, webhook_duplicate}}, initial_balance_cents?, recovery_timeout_seconds?, seed?}`. Проценты считаются по каждому типу отдельно, у одной операции не больше одного сбоя. Количества точные: накопительное округление половины вверх, поэтому 500 покупок при 20%+20% дают 100/100/300. Какая именно операция получит сбой, решает детерминированное перемешивание по `seed`.
  План: `{mode, purchases, topups, total, concurrency, purchase_amount_cents: 100, topup_amount_cents: 500, initial_balance_cents, faults:{purchase:{…, none}, topup:{…, none}}, delay_seconds, reconcile_interval_seconds, recovery_timeout_seconds, expected_rejections, seed, warnings}`.
  Причины отказа: сумма процентов в типе больше 100, всего операций больше 5000, concurrency больше 500 или больше числа операций, ноль операций выбранного типа, неизвестный mode. По умолчанию `initial_balance_cents` равен сумме всех покупок (по $1), допустимо от 0 до $10 000. Если денег меньше, лишние покупки получают штатный отказ.
- `POST /api/optest/runs/{id}/stop` возвращает `{run_id, status:"stopping"}`. Новые операции больше не отправляются, уже отправленные досчитываются до конечного состояния.
- `GET /api/optest/runs/{id}` возвращает обзор: `{run_id, status: running|stopping|done|stopped|failed, phase, customer_id, started_at, finished_at, error, plan, counters, summary}`.
- `GET /api/optest/runs/{id}/events?after=seq&limit=500` (не больше 2000) возвращает `{events:[{seq, ts, op_id, kind, amount_cents, fault, state, result, credited_via}], next_after, has_more, status, phase, counters, summary}`.
- `GET /api/optest/runs/{id}/ops?state=&kind=&fault=&limit=100&offset=0` (не больше 1000; `fault=none` значит «без сбоя») возвращает `{total, items:[{op_id, kind, index, fault, had_fault, amount_cents, state, result, credited_via, attempts, order_id, topup_id, operator_payment_id, sent_at, finished_at, latency_ms, recovered_late?}]}`.
- `counters`: `{sent, processing, done, fault, recovering, not_recovered, rejected, planned, sent_total, not_sent}`. Здесь `sent`…`rejected` означают текущее состояние операций.
- `summary`: `{done_immediately, recovered, not_recovered, recovered_late, rejected_expected, credited_by_webhook, credited_by_reconciliation, p50_ms, p95_ms, latency_by_kind:{purchase:{p50_ms,p95_ms}, topup:{…}}, double_charges, double_credits, balance_ok, ledger_ok, balance_cents, expected_balance_cents}`. Последние шесть полей считаются по базе в конце запуска, пока он идёт, там null.

Переходы состояний (каждое событие означает реально увиденный ответ сервера или зачисление в базе):
- покупка без сбоя: sent → done, либо rejected (`insufficient_funds`);
- покупка со сбоем: sent → fault (503 или 504) → recovering (повтор с тем же ключом) → done. При потерянном ответе итог «повтор вернул сохранённый результат, второго списания нет»;
- пополнение: sent → processing (заявка создана, покупатель платит у оператора) → done. При потере или задержке вебхука: → fault → recovering → done, когда наблюдатель видит `credited` в базе. Потерянный вебхук исправляет только плановая сверка, раннер её сам не запускает. При дубле: → fault («доставлен дважды») → done («зачислено один раз»). Если срок `recovery_timeout_seconds` вышел, будет not_recovered. Если зачисление всё же случилось позже, в конце запуска будет done с пометкой `recovered_late`.

**Найдено при прогоне 5000 операций** (mixed 4000+1000, concurrency 500, по 10% каждого сбоя, uvicorn + Postgres 16):
1. Плановая сверка падала с `connection is closed`. Advisory lock держался на соединении внутри открытой транзакции. Пока сверка под нагрузкой шла дольше 30 с, Postgres убивал эту сессию по `idle_in_transaction_session_timeout` (его добавили в раунде 2), и блокировка тихо пропадала посреди запуска. Воспроизведение: `tests/test_reconcile_long_run.py` (таймаут 300 мс и медленный оператор) падал с той же ошибкой. Исправление: блокировка берётся на отдельном соединении в режиме AUTOCOMMIT. Таймаут для обычных запросов сохранён и теперь настраивается (`DB_IDLE_IN_TRANSACTION_TIMEOUT_MS`).
2. Из-за медленной сверки 8 пополнений с потерянным вебхуком были помечены «не восстановлено за 50 с», хотя зачислились позже. Исправления: второй проход сверки опрашивает оператора параллельно (до 10 запросов), срок ожидания по умолчанию теперь `delay + 3·интервал + 60` с, а в конце запуска не восстановленные пополнения перепроверяются (`recovered_late`).
После исправлений тот же прогон занимает 86 с: 3901 операция прошла сразу, 1099 восстановлены, 0 не восстановлено, 0 двойных списаний и зачислений, `balance_ok` и `ledger_ok` равны true, 10 плановых сверок без ошибок (самая долгая шла 55 с). Состояние запуска отдаётся за 5–35 мс.

**Тесты (всего 81).** `tests/test_validation_and_pay_idempotency.py` (недопустимые суммы и тела, `order_id` чужой или несуществующий, ключ оплаты повторно и параллельно, отказ не расходует ключ, имитация сбоев только для `cust_op_`, потерянный ответ и повтор с тем же ключом), `tests/test_optest.py` (точные количества плана, причины отказа, покупки 20%+20% → 36/24/0 без двойных списаний, штатные отказы при нехватке денег, пополнения с потерей, задержкой и дублем при плановой сверке раз в 1 с, потерянный вебхук без планировщика → not_recovered, остановка), `tests/test_reconcile_long_run.py`. Проверка тестами: если отключить Idempotency-Key на оплате, падают 5 тестов.

## Раунд 5: слот отправки и два времени

**Слот отправки освобождается сразу после ответа API**, а не после вебхука или сверки. Раньше для пополнения без сбоя слот ждал и вебхук: мок отвечал на `/complete` только после того, как сам доставил уведомление. Теперь раннер вызывает `/complete` с `background: true`: мок сразу отвечает, а `deliver` или `duplicate` шлёт в фоне, как настоящий оператор. Слот покупки держится до ответа на оплату, а при сбое ещё на время повтора с тем же ключом. Ожидание вебхука, задержки или плановой сверки идёт вне слота: операция остаётся в `processing` или `recovering`, а за зачислением следит наблюдатель по базе. Без `background` (по умолчанию) `/complete` ведёт себя как раньше, поэтому ручное демо не изменилось.

**Новые поля `summary`:**
- `sending_started_at`: когда отправлена первая операция;
- `all_submitted_at` и `submit_duration_ms`: все операции отправлены и на их API-запросы пришли ответы;
- `last_completed_at` и `complete_duration_ms`: последняя операция дошла до конечного состояния, включая вебхуки и сверку.
Обе длительности считаются от начала отправки. `all_submitted_at` равно моменту последнего ответа API. Финальное состояние каждой операции записывается уже после её последнего ответа, поэтому `submit_duration_ms <= complete_duration_ms` выполняется всегда. Раньше «все отправлены» отмечалось после `gather()`, и для покупок без сбоя иногда выходило на доли миллисекунды позже последнего завершения: `test_durations_reported_for_purchases` падал в 2 из 10 запусков, после исправления 0 из 20. `submit_duration_ms` заполняется, когда отправка закончилась, `complete_duration_ms` в конце запуска, до этого там null.

Пример на uvicorn: mixed 300+100, concurrency 50, сбои покупок 20%+20%, пополнений по 10% с задержкой 5 с. Отправка заняла 3,5 с, завершение последней операции 12,9 с (её ждали плановая сверка и задержанные вебхуки). Не восстановлено 0, двойных списаний 0, `balance_ok` и `ledger_ok` равны true.

**Тесты (всего 84):** `test_slot_does_not_wait_for_a_slow_normal_webhook` (магазин обрабатывает каждый вебхук 1 с, concurrency 1, 3 пополнения: отправка меньше 1 с, завершение не раньше 1 с; со старым поведением отправка занимала 3,1 с, и тест падал), `test_slot_is_freed_after_api_response_not_after_webhook` (задержка вебхука 2 с, concurrency 1, 4 пополнения: отправка меньше 2 с), `test_durations_reported_for_purchases`.

## Раунд 6: смешанный режим как цепочки покупателей на разных кошельках

`mode: "mixed"` теперь запускает несколько одинаковых цепочек одновременно, у каждой свой кошелёк `cust_op_<id>_NNNN`. `cust_1` и одиночные режимы `purchases` и `topups` не изменились.

Цепочка одного покупателя: на балансе $100 → оплатил первый заказ за $80, осталось $20 → попробовал оплатить второй за $80, получил штатный отказ `insufficient_funds` → пополнил на $60 → дождался зачисления → оплатил тот же второй заказ. В конце оба заказа оплачены, баланс 0, а в журнале кошелька, без начальных $100, ровно `−8000, +6000, −8000`.

- **Те же настройки, без новых полей.** Число цепочек = `min(topups, purchases // 3)`: на цепочку приходится 3 покупки (оплата A, отказ на B, оплата B) и 1 пополнение. 300+100 даёт 100 покупателей. Если числа не кратны, план предупреждает, сколько реально будет использовано. Меньше 3+1 даёт 400. `initial_balance_cents` в этом режиме не используется, у каждого покупателя $100.
- **Порядок и параллельность.** Внутри цепочки шаги идут строго по порядку. Слот concurrency занимается только на время API-запросов шага. Пока покупатель ждёт зачисления (`waiting_credit`), другие покупают. Подготовку кошельков (заказы и $100 через настоящее пополнение) делают до 20 цепочек одновременно, вне слотов.
- **Сбои на своих шагах.** Проценты считаются как раньше, по типам. `lost_response_after_debit` ставится только на шаги со списанием (`pay_first`, `pay_second`), поэтому таких сбоев не может быть больше 2/3 покупок, иначе 400. `transient_before_debit` может попасть на любой шаг покупки, включая ожидаемый отказ: 503, повтор, штатный 409. Сбои пополнения ставятся на шаг `topup`. При потерянном вебхуке покупатель ждёт плановую сверку и только после зачисления оплачивает второй заказ. Повторный вебхук и повтор оплаты с тем же ключом баланс второй раз не меняют.
- **События и операции** содержат `customer_id`, `chain_id` и `step` (`pay_first | pay_second_rejected | topup | pay_second`). У `/ops` есть фильтры `customer_id` и `chain_id`.
- `GET /api/optest/runs/{id}/chains?status=&ok=&limit=100&offset=0` → `{total, items:[{chain_id, customer_id, status: queued|setup|running|waiting_credit|done|stopped|failed, step, reason, op_ids, order_ids, ledger_cents, balance_cents, ok}]}`. `ledger_cents`, `balance_cents` и `ok` заполняются в конце запуска.
- В `counters` добавлены `chains:{queued, setup, running, waiting_credit, done, stopped, failed, planned}` и `wallets_active`.
- В `summary` добавлены `chains_planned`, `wallets_used` (у скольких кошельков реально ушла хоть одна операция), `chains_completed`, `chains_stopped`, `chains_failed`, `chains_ok` (цепочка завершена, журнал ровно −80, +60, −80, баланс 0), `chains_mismatch` и `chains_mismatch_ids`. `balance_ok`, `ledger_ok` и двойные списания и зачисления считаются по всем кошелькам запуска.
- В цепочках последняя операция, второе списание, отправляется только после зачисления. Поэтому `submit_duration_ms` обычно равно `complete_duration_ms`, так и должно быть.

Прогоны на uvicorn со сбоями (покупки 20%+20%, пополнения по 10%, задержка 5 с):
- 100 покупателей, concurrency 50, за 16 с: 100/100 цепочек сошлись, 100 штатных отказов, 10 зачислений сверкой, 0 двойных;
- 1200 покупателей (4800 операций), concurrency 300, за 73 с: 1200/1200 цепочек сошлись, 0 не восстановлено, 0 двойных, `balance_ok` и `ledger_ok` равны true.

Тесты (`tests/test_optest_chains.py`, всего 89):
- `test_plan_for_chains`;
- `test_chains_on_separate_wallets`: 10 разных кошельков, у всех журнал −80/+60/−80 и баланс 0, шаги строго по порядку;
- `test_chains_with_faults_and_scheduled_reconciliation`: потерянный ответ только на шагах со списанием; при потерянном вебхуке второй заказ оплачивается только после зачисления сверкой;
- `test_others_keep_buying_while_one_waits_for_reconciliation`: двое закончили цепочку, пока третий ждал сверку;
- `test_stop_chains`.
Если убрать ожидание зачисления, падают 3 из них.

## Раунд 7: кошельки готовятся заранее

Раньше кошелёк готовился внутри цепочки, не больше 20 одновременно, поэтому при 1200 покупателях и concurrency 300 одновременно было активно только около 70 кошельков. Теперь в смешанном режиме все кошельки готовятся до первой операции, а потом все цепочки стартуют разом и упираются только в concurrency.

- **Подготовка.** Покупатели и по два заказа создаются одной пачкой SQL (`unnest`). Затем каждый кошелёк получает $100 через настоящее пополнение (оператор и подписанный вебхук), до 50 одновременно (было 20). Фаза в статусе: «Готовлю кошельки: X из N». Отправка операций и `sending_started_at` начинаются только после подготовки, поэтому `submit_duration_ms` и `complete_duration_ms` её не включают.
- **Новый статус цепочки `ready`**: кошелёк готов, цепочка ждёт старта. Порядок статусов: `queued → setup → ready → running → waiting_credit → done`.
- **Если пополнение одного кошелька упало**, эта цепочка получает `failed` с причиной «кошелёк не подготовлен: …», остальные идут дальше, запуск заканчивается как обычно.
- **Стоп во время подготовки**: оставшиеся кошельки не пополняются, ни одна операция не уходит, все цепочки получают `stopped`.
- В `counters` добавлено `wallets_prepared`, `wallets_active` теперь считается точно (вход и выход из цепочки). В `summary` добавлены `wallets_prepared`, `prepare_started_at`, `prepare_duration_ms` и `max_wallets_active` (пик покупателей внутри цепочки одновременно).

Прогон на uvicorn с плановой сверкой каждые 15 с: 1200 покупателей (4800 операций), concurrency 300, сбои покупок 5%+5%, пополнений по 5% с задержкой 10 с. Подготовка 1200 кошельков заняла 9,8 с, пик активных кошельков 1200, завершение 92 с, 1200/1200 цепочек сошлись, 0 не восстановлено, `balance_ok` и `ledger_ok` равны true.

**Отзывчивость под этой нагрузкой.** Генератор нагрузки работает в том же процессе и с тем же пулом БД (20 + 20 соединений), что и магазин. Во время прогона задержка event loop не превышала 0,23 с, а `/healthz` и статус запуска (он в памяти) отвечали не дольше 0,19 с. Но запросы, которым нужна БД, встают в очередь за 300 параллельными операциями теста: `GET /api/customers/cust_1` обычно отвечал за 0,15 с (p95 1,3 с), а в два пика, в момент старта всех цепочек и в середине, ждал 6,6 с и 9,3 с. Это известное ограничение демо: в реальной системе нагрузка приходит снаружи, а пул и экземпляры сервиса подбираются под неё.

Тесты (всего 92): `test_wallets_are_prepared_before_sending_and_all_start_together` (60 покупателей, concurrency 60: все кошельки готовы до первой отправки, пик активных не меньше 50), `test_stop_during_wallet_preparation`, `test_one_wallet_failing_to_fund_does_not_sink_the_run`. В `test_stop_finishes_sent_ops_and_sends_no_more` и `test_stop_chains` стоп теперь нажимается после первых 20 отправленных операций, а не во время подготовки.

## Раунд 8: p50 и p95 отдельно без сбоев и со сбоями

Что входит в задержку операции: от момента, когда операция получила слот «Одновременно», до её финального состояния (`done`, `rejected` или `not_recovered`). Сюда входят повторы с тем же ключом, ожидание вебхука и ожидание плановой сверки. Подготовка кошельков не входит. Общие `p50_ms` и `p95_ms` смешивают обычные операции и операции со сбоями, поэтому в `summary` добавлены две группы:

- `latency_no_fault`: операции, у которых сбой не случился (`had_fault = false`), включая штатные отказы `insufficient_funds`;
- `latency_with_fault`: операции, у которых сбой случился (`had_fault = true`). Это назначенные сбои, которые сработали, и незапланированные (например, вебхук без плана не дошёл).

Формат обеих групп: `{count, p50_ms, p95_ms, purchase: {count, p50_ms, p95_ms}, topup: {count, p50_ms, p95_ms}}`. Если в группе нет операций, проценты равны `null`. Повторная доставка вебхука тоже считается сбоем, хотя на время почти не влияет.

Пример на uvicorn с плановой сверкой каждые 15 с: mixed 300+100 (100 покупателей), concurrency 50, сбои покупок 20%+20%, пополнений по 10% с задержкой 5 с. Общие p50 482 мс и p95 2645 мс. Без сбоев 250 операций, p50 413 мс и p95 1395 мс (покупки 248 и 907 мс, пополнения 1049 и 1913 мс). Со сбоями 150 операций, p50 599 мс и p95 7822 мс (покупки 482 и 1374 мс, пополнения 6236 и 9410 мс: их ждали задержанный вебхук и сверка).

Тест (всего 93): `test_latency_split_with_and_without_faults`. Вебхук, задержанный на 2 с, попадает только в группу со сбоями (её p50 не меньше 2 с, p95 без сбоев меньше 2 с), а покупки 25%+25% делятся на 10 и 10.
