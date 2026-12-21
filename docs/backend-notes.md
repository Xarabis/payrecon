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
