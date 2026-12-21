"""Operations test ("Тест операций"): a scripted batch of purchases and/or top-ups on an
isolated customer (`cust_op_...`) with injected faults, observed through a live event log.

Everything goes through the real HTTP API, exactly as a client would:

* purchase = `POST /api/orders/{id}/pay` with an Idempotency-Key (the op id).
  Faults are injected on the server with `X-Fault-Inject`:
  - `transient_before_debit`: 503 before anything happens; the runner retries.
  - `lost_response_after_debit`: the debit commits, the response is replaced by 504;
    the runner retries with the same key and gets the stored result, no second debit.
* top-up = `POST /api/topups` (Idempotency-Key = op id), then the customer pays at the
  mock operator (`/complete`) with a webhook mode:
  - `webhook_lost` (drop): only the scheduled reconciliation can fix it; the runner
    does not trigger reconciliation itself.
  - `webhook_delay`: the webhook arrives after `delay_seconds`.
  - `webhook_duplicate`: delivered twice; must be credited once.

Events are emitted when the runner observes a real transition (an HTTP response, or the
watcher seeing `credited = true` in the database). State lives in memory, per process;
one run at a time.
"""

import asyncio
import logging
import random
import time
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI
from sqlalchemy import text

from app.ids import new_id
from app.seed import fund_customer

log = logging.getLogger("optest")

PURCHASE_CENTS = 1_00
TOPUP_CENTS = 5_00
MAX_TOTAL = 5000
MAX_CONCURRENCY = 500
MAX_INITIAL_BALANCE = 10_000_00
MAX_ATTEMPTS = 4
EVENTS_PAGE_MAX = 2000

PURCHASE_FAULTS = ("transient_before_debit", "lost_response_after_debit")
TOPUP_FAULTS = ("webhook_lost", "webhook_delay", "webhook_duplicate")
WEBHOOK_MODE = {None: "deliver", "webhook_lost": "drop", "webhook_delay": "delay", "webhook_duplicate": "duplicate"}
FINAL_STATES = ("done", "not_recovered", "rejected")
STATES = ("sent", "processing", "done", "fault", "recovering", "not_recovered", "rejected")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def split_counts(n: int, pcts: list[tuple[str, int]]) -> dict[str, int]:
    """Exact, deterministic split of n ops by percentages: cumulative round-half-up, so
    the parts always add up and never exceed n (500 at 20%+20% -> 100/100/300)."""
    out, cum, prev = {}, 0, 0
    for name, p in pcts:
        cum += p
        c = (n * cum + 50) // 100
        out[name] = c - prev
        prev = c
    out["none"] = n - prev
    return out


def build_plan(req: dict, reconcile_interval: int) -> tuple[dict | None, list[str]]:
    reasons: list[str] = []
    mode = req.get("mode")
    if mode not in ("purchases", "topups", "mixed"):
        reasons.append("mode должен быть purchases, topups или mixed")
        return None, reasons
    purchases = req.get("purchases", 0) if mode in ("purchases", "mixed") else 0
    topups = req.get("topups", 0) if mode in ("topups", "mixed") else 0
    pf = req.get("faults", {}).get("purchase", {})
    tf = req.get("faults", {}).get("topup", {})
    delay_seconds = tf.get("delay_seconds", 10)
    concurrency = req.get("concurrency", 10)

    for name, v in (("purchases", purchases), ("topups", topups)):
        if v < 0:
            reasons.append(f"{name} не может быть отрицательным")
    total = purchases + topups
    if total < 1:
        reasons.append("нужна хотя бы одна операция выбранного типа")
    if total > MAX_TOTAL:
        reasons.append(f"всего операций {total}, максимум {MAX_TOTAL}")
    if concurrency < 1 or concurrency > MAX_CONCURRENCY:
        reasons.append(f"concurrency {concurrency}: допустимо от 1 до {MAX_CONCURRENCY}")
    elif total >= 1 and concurrency > total:
        reasons.append(f"concurrency {concurrency} больше числа операций {total}")
    for group, names, faults in (("purchase", PURCHASE_FAULTS, pf), ("topup", TOPUP_FAULTS, tf)):
        for f in names:
            p = faults.get(f, 0)
            if not 0 <= p <= 100:
                reasons.append(f"{group}.{f} = {p}%: допустимо от 0 до 100")
        s = sum(faults.get(f, 0) for f in names)
        if s > 100:
            reasons.append(f"сумма процентов сбоев для {group} = {s}%, больше 100")
    if not 0 <= delay_seconds <= 60:
        reasons.append("delay_seconds: допустимо от 0 до 60")
    initial = req.get("initial_balance_cents")
    if initial is None:
        initial = purchases * PURCHASE_CENTS
    if not 0 <= initial <= MAX_INITIAL_BALANCE:
        reasons.append(f"initial_balance_cents: допустимо от 0 до {MAX_INITIAL_BALANCE}")
    if reasons:
        return None, reasons

    purchase_counts = split_counts(purchases, [(f, pf.get(f, 0)) for f in PURCHASE_FAULTS])
    topup_counts = split_counts(topups, [(f, tf.get(f, 0)) for f in TOPUP_FAULTS])
    recovery_timeout = req.get("recovery_timeout_seconds")
    if recovery_timeout is None:
        # Generous on purpose: under heavy load a scheduled run itself takes a while.
        recovery_timeout = delay_seconds + (3 * reconcile_interval + 60 if reconcile_interval else 15)
    warnings = []
    if topup_counts["webhook_lost"] and not reconcile_interval:
        warnings.append("плановая сверка выключена: потерянные вебхуки не восстановятся")
    if mode == "mixed" and initial < purchases * PURCHASE_CENTS:
        warnings.append("начального баланса не хватает на все покупки: часть может получить штатный отказ")
    return {
        "mode": mode,
        "purchases": purchases,
        "topups": topups,
        "total": total,
        "concurrency": concurrency,
        "purchase_amount_cents": PURCHASE_CENTS,
        "topup_amount_cents": TOPUP_CENTS,
        "initial_balance_cents": initial,
        "faults": {"purchase": purchase_counts, "topup": topup_counts},
        "delay_seconds": delay_seconds,
        "reconcile_interval_seconds": reconcile_interval,
        "recovery_timeout_seconds": recovery_timeout,
        "expected_rejections": max(0, purchases - initial // PURCHASE_CENTS) if mode == "purchases" else None,
        "seed": req.get("seed", 1),
        "warnings": warnings,
    }, []


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[max(0, -(-len(s) * p // 100) - 1)], 1)


class RunBusy(Exception):
    def __init__(self, run_id: str):
        self.run_id = run_id


class OpTestRun:
    def __init__(self, app: FastAPI, plan: dict):
        self.app = app
        self.plan = plan
        self.run_id = new_id("optest")
        self.status = "running"  # running | stopping | done | stopped | failed
        self.phase = "Подготовка покупателя"
        self.started_at = _now()
        self.finished_at: str | None = None
        self.error: str | None = None
        self.customer_id = new_id("cust_op")
        self.events: list[dict] = []
        self.seq = 0
        self.ops: dict[str, dict] = {}
        self.stop_requested = False
        self.launch_done = False
        self.waiting: dict[str, float] = {}  # top-up op_id -> deadline (loop time)
        self.final: dict | None = None
        self._t0: dict[str, float] = {}
        # Two durations, both from the moment the first operation is sent:
        # submit = every operation sent and its API calls answered (slots all free);
        # complete = the last operation reached a final state (incl. webhooks, reconciliation).
        self.t_send_start: float | None = None
        self.t_submitted: float | None = None
        self.t_last_response: float | None = None
        self.last_response_at: str | None = None
        self.t_last_final: float | None = None
        self.sending_started_at: str | None = None
        self.all_submitted_at: str | None = None
        self.last_completed_at: str | None = None

    # ---------- bookkeeping ----------

    def emit(self, op: dict, state: str, result: str | None = None) -> None:
        op["state"] = state
        if result is not None:
            op["result"] = result
        if state in FINAL_STATES:
            op["finished_at"] = _now()
            now = time.perf_counter()
            op["latency_ms"] = round((now - self._t0[op["op_id"]]) * 1000, 1)
            self.t_last_final, self.last_completed_at = now, op["finished_at"]
        self.seq += 1
        self.events.append({
            "seq": self.seq, "ts": _now(), "op_id": op["op_id"], "kind": op["kind"],
            "amount_cents": op["amount_cents"], "fault": op["fault"], "state": state,
            "result": op.get("result"), "credited_via": op.get("credited_via"),
        })

    def counters(self) -> dict:
        c = {s: 0 for s in STATES}
        for op in self.ops.values():
            c[op["state"]] += 1
        c["planned"] = self.plan["total"]
        c["sent_total"] = len(self.ops)
        c["not_sent"] = self.plan["total"] - len(self.ops)
        return c

    def summary(self) -> dict:
        ops = list(self.ops.values())
        done = [o for o in ops if o["state"] == "done"]
        lat = [o["latency_ms"] for o in ops if o.get("latency_ms") is not None]
        by_kind = {
            k: {"p50_ms": _pct([o["latency_ms"] for o in ops if o["kind"] == k and o.get("latency_ms") is not None], 50),
                "p95_ms": _pct([o["latency_ms"] for o in ops if o["kind"] == k and o.get("latency_ms") is not None], 95)}
            for k in ("purchase", "topup")
        }
        s = {
            "done_immediately": sum(1 for o in done if not o["had_fault"]),
            "recovered": sum(1 for o in done if o["had_fault"]),
            "not_recovered": sum(1 for o in ops if o["state"] == "not_recovered"),
            "recovered_late": sum(1 for o in done if o.get("recovered_late")),
            "rejected_expected": sum(1 for o in ops if o["state"] == "rejected"),
            "credited_by_webhook": sum(1 for o in done if o["kind"] == "topup" and o.get("credited_via") == "webhook"),
            "credited_by_reconciliation": sum(
                1 for o in done if o["kind"] == "topup" and o.get("credited_via") == "reconciliation"),
            "p50_ms": _pct(lat, 50),
            "p95_ms": _pct(lat, 95),
            "latency_by_kind": by_kind,
            "sending_started_at": self.sending_started_at,
            "all_submitted_at": self.all_submitted_at,
            "last_completed_at": self.last_completed_at if self.finished_at else None,
            "submit_duration_ms": self._ms(self.t_submitted),
            "complete_duration_ms": self._ms(self.t_last_final) if self.finished_at else None,
            # Filled from the database when the run finishes; null while running.
            "double_charges": None, "double_credits": None, "balance_ok": None, "ledger_ok": None,
            "balance_cents": None, "expected_balance_cents": None,
        }
        if self.final:
            s.update(self.final)
        return s

    def _ms(self, t: float | None) -> float | None:
        if t is None or self.t_send_start is None:
            return None
        return round((t - self.t_send_start) * 1000, 1)

    def view(self) -> dict:
        return {"run_id": self.run_id, "status": self.status, "phase": self.phase, "customer_id": self.customer_id,
                "started_at": self.started_at, "finished_at": self.finished_at, "error": self.error,
                "plan": self.plan, "counters": self.counters(), "summary": self.summary()}

    # ---------- execution ----------

    async def execute(self, http: httpx.AsyncClient, base_url: str) -> None:
        self.http, self.base = http, base_url
        try:
            await self._setup()
            self.phase = "Операции отправляются"
            watcher = asyncio.create_task(self._watch())
            sem = asyncio.Semaphore(self.plan["concurrency"])
            tasks = []
            self.t_send_start, self.sending_started_at = time.perf_counter(), _now()
            for spec in self.sequence:
                await sem.acquire()
                if self.stop_requested:
                    sem.release()
                    break
                op = self._new_op(spec)
                tasks.append(asyncio.create_task(self._run_op(op, sem)))
            self.phase = "Досчитываю отправленные операции"
            await asyncio.gather(*tasks)
            # "All submitted" = the last API response, not the moment gather() returned:
            # every op's final state is recorded after its own last response, so this can
            # never come later than "last completed".
            self.t_submitted, self.all_submitted_at = self.t_last_response, self.last_response_at
            self.launch_done = True
            if self.waiting:
                self.phase = "Все заявки отправлены, жду вебхуки и сверку"
            await watcher
            self.phase = "Проверяю баланс и журнал"
            await self._recheck_not_recovered()
            self.final = await self._verify()
            self.status = "stopped" if self.stop_requested and len(self.ops) < self.plan["total"] else "done"
            self.phase = "Остановлено" if self.status == "stopped" else "Готово"
        except Exception as exc:
            log.exception("operations test %s failed", self.run_id)
            self.status, self.error, self.phase = "failed", f"{type(exc).__name__}: {exc}", "Ошибка"
        finally:
            self.launch_done = True
            self.finished_at = _now()

    async def _setup(self) -> None:
        app, plan = self.app, self.plan
        shop = app.state.shop
        await shop.ensure_customer(self.customer_id)
        if plan["purchases"]:
            async with app.state.engine.begin() as conn:
                self.order_ids = (
                    await conn.execute(
                        text(
                            "INSERT INTO orders (id, customer_id, title, amount_cents, status) "
                            "SELECT :c || '_o' || g, :c, 'Тест операций #' || g, :p, 'unpaid' "
                            "FROM generate_series(1, :n) g ORDER BY g RETURNING id"
                        ),
                        {"c": self.customer_id, "p": PURCHASE_CENTS, "n": plan["purchases"]},
                    )
                ).scalars().all()
        if plan["initial_balance_cents"]:
            self.phase = "Пополняю начальный баланс"
            await fund_customer(app, self.customer_id, plan["initial_balance_cents"])
        self.initial_balance = (await shop.get_customer(self.customer_id))["balance_cents"]

        rnd = random.Random(plan["seed"])
        pf, tf = plan["faults"]["purchase"], plan["faults"]["topup"]
        p_labels = [f for f in PURCHASE_FAULTS for _ in range(pf[f])] + [None] * pf["none"]
        t_labels = [f for f in TOPUP_FAULTS for _ in range(tf[f])] + [None] * tf["none"]
        rnd.shuffle(p_labels)
        rnd.shuffle(t_labels)
        seq = [("purchase", i, f) for i, f in enumerate(p_labels)] + [("topup", i, f) for i, f in enumerate(t_labels)]
        if plan["mode"] == "mixed":
            rnd.shuffle(seq)
        self.sequence = seq

    def _new_op(self, spec) -> dict:
        kind, idx, fault = spec
        op_id = f"op_{len(self.ops) + 1:05d}"
        op = {"op_id": op_id, "kind": kind, "index": idx, "fault": fault, "had_fault": False,
              "amount_cents": PURCHASE_CENTS if kind == "purchase" else TOPUP_CENTS,
              "state": "sent", "result": None, "credited_via": None, "attempts": 0,
              "order_id": self.order_ids[idx] if kind == "purchase" else None,
              "topup_id": None, "operator_payment_id": None,
              "sent_at": _now(), "finished_at": None, "latency_ms": None}
        self.ops[op_id] = op
        self._t0[op_id] = time.perf_counter()
        return op

    async def _run_op(self, op: dict, sem: asyncio.Semaphore) -> None:
        try:
            if op["kind"] == "purchase":
                await self._purchase(op)
            else:
                await self._topup(op)
        except Exception as exc:  # never leave an op hanging in a non-final state
            log.exception("op %s crashed", op["op_id"])
            self.emit(op, "not_recovered", f"ошибка раннера: {type(exc).__name__}")
        finally:
            sem.release()

    async def _post(self, url: str, json: dict, headers: dict) -> tuple[int, dict]:
        try:
            r = await self.http.post(f"{self.base}{url}", json=json, headers=headers, timeout=60)
            try:
                body = r.json()
            except ValueError:
                body = {}
            return r.status_code, body
        except httpx.HTTPError as exc:
            return 0, {"error": type(exc).__name__}
        finally:
            self.t_last_response, self.last_response_at = time.perf_counter(), _now()

    async def _purchase(self, op: dict) -> None:
        self.emit(op, "sent", "запрос оплаты отправлен")
        headers = {"Idempotency-Key": f"{self.run_id}:{op['op_id']}"}
        if op["fault"]:
            headers["X-Fault-Inject"] = op["fault"]
        last = ""
        while op["attempts"] < MAX_ATTEMPTS:
            op["attempts"] += 1
            code, body = await self._post(f"/api/orders/{op['order_id']}/pay", {"customer_id": self.customer_id},
                                          headers)
            if code == 200:
                if body.get("replayed"):
                    self.emit(op, "done", "повтор с тем же ключом вернул сохранённый результат, второго списания нет")
                elif op["attempts"] > 1:
                    self.emit(op, "done", f"оплачено с попытки {op['attempts']}")
                else:
                    self.emit(op, "done", "оплачено")
                return
            if code == 409 and body.get("error") == "insufficient_funds":
                self.emit(op, "rejected", "штатный отказ: недостаточно средств")
                return
            last = f"{code or 'сеть'} {body.get('error', '')}".strip()
            if code == 0 or code >= 500:
                op["had_fault"] = True
                headers.pop("X-Fault-Inject", None)
                what = {"transient_failure": "временная ошибка до списания",
                        "response_lost": "списание прошло, ответ потерян"}.get(body.get("error"), "ошибка сервера")
                self.emit(op, "fault", f"{last}: {what}")
                self.emit(op, "recovering", f"повтор №{op['attempts']} с тем же Idempotency-Key")
                await asyncio.sleep(0.02 * op["attempts"])
                continue
            self.emit(op, "not_recovered", f"неожиданный ответ {last}")
            return
        self.emit(op, "not_recovered", f"попытки исчерпаны, последний ответ {last}")

    async def _topup(self, op: dict) -> None:
        self.emit(op, "sent", "заявка на пополнение отправлена")
        headers = {"Idempotency-Key": f"{self.run_id}:{op['op_id']}"}
        body: dict = {}
        for attempt in range(1, MAX_ATTEMPTS + 1):
            op["attempts"] = attempt
            code, body = await self._post("/api/topups", {"customer_id": self.customer_id,
                                                          "amount_cents": op["amount_cents"]}, headers)
            if code == 200:
                break
            if code and code < 500:
                self.emit(op, "not_recovered", f"заявка отклонена: {code} {body.get('error', '')}")
                return
            await asyncio.sleep(0.05 * attempt)
        else:
            self.emit(op, "not_recovered", "не удалось создать заявку")
            return
        op["topup_id"], op["operator_payment_id"] = body["id"], body["operator_payment_id"]
        self.emit(op, "processing", "заявка создана, покупатель платит у оператора")

        mode = WEBHOOK_MODE[op["fault"]]
        # background=True: the operator answers right away and sends the webhook on its own,
        # so the concurrency slot is freed as soon as the API calls are answered.
        code, res = await self._post(
            f"/mock/operator/payments/{op['operator_payment_id']}/complete",
            {"outcome": "succeeded", "webhook": mode, "delay_seconds": self.plan["delay_seconds"],
             "background": True}, {})
        if code != 200:
            self.emit(op, "not_recovered", f"оператор не подтвердил платёж: {code} {res.get('error', '')}")
            return
        topup = await self.app.state.shop.get_topup(op["topup_id"])
        if topup["credited"]:
            self._credited(op, topup["credited_via"])
            return
        if op["fault"] == "webhook_lost":
            op["had_fault"] = True
            self.emit(op, "fault", "вебхук потерян")
            self.emit(op, "recovering", "ждём плановую сверку")
        elif op["fault"] == "webhook_delay":
            op["had_fault"] = True
            self.emit(op, "fault", f"вебхук задержан на {self.plan['delay_seconds']} с")
            self.emit(op, "recovering", "ждём задержанный вебхук или плановую сверку")
        else:  # deliver/duplicate: the webhook is on its way; stay in "processing"
            self.emit(op, "processing", "оператор подтвердил оплату, ждём вебхук")
        self.waiting[op["op_id"]] = asyncio.get_running_loop().time() + self.plan["recovery_timeout_seconds"]
        # The slot is released by the caller right after this returns.

    def _credited(self, op: dict, via: str) -> None:
        """Final transition once the database shows the top-up credited."""
        op["credited_via"] = via
        how = "сверкой" if via == "reconciliation" else "вебхуком"
        if op["state"] == "recovering":
            self.emit(op, "done", f"восстановлено: зачислено {how}")
        elif op["fault"] == "webhook_duplicate":
            op["had_fault"] = True
            self.emit(op, "fault", "вебхук доставлен дважды")
            self.emit(op, "done", "зачислено один раз, дубль проигнорирован")
        elif via == "reconciliation":  # the webhook was meant to arrive but reconciliation got there first
            self.emit(op, "done", "зачислено сверкой раньше вебхука")
        else:
            self.emit(op, "done", "зачислено по вебхуку")

    async def _watch(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            if self.waiting:
                by_topup = {self.ops[o]["topup_id"]: o for o in self.waiting}
                async with self.app.state.engine.connect() as conn:
                    rows = (
                        await conn.execute(
                            text("SELECT id, credited_via FROM topups WHERE id = ANY(:ids) AND credited"),
                            {"ids": list(by_topup)},
                        )
                    ).all()
                for r in rows:
                    op = self.ops[by_topup[r.id]]
                    self.waiting.pop(op["op_id"], None)
                    self._credited(op, r.credited_via)
                now = loop.time()
                for op_id, deadline in list(self.waiting.items()):
                    if now > deadline:
                        self.waiting.pop(op_id)
                        op = self.ops[op_id]
                        if op["state"] == "processing":
                            op["had_fault"] = True
                            self.emit(op, "fault", "вебхук не дошёл (сбой не планировался)")
                        self.emit(op, "not_recovered",
                                  f"не восстановлено за {self.plan['recovery_timeout_seconds']} с")
            elif self.launch_done:
                return
            await asyncio.sleep(0.25)

    async def _recheck_not_recovered(self) -> None:
        """A top-up given up on by the watcher may still have been credited later (a slow
        reconciliation under load). Report that truthfully instead of leaving it failed."""
        late = {o["topup_id"]: o for o in self.ops.values()
                if o["kind"] == "topup" and o["state"] == "not_recovered" and o["topup_id"]}
        if not late:
            return
        async with self.app.state.engine.connect() as conn:
            rows = (
                await conn.execute(text("SELECT id, credited_via FROM topups WHERE id = ANY(:ids) AND credited"),
                                   {"ids": list(late)})
            ).all()
        for r in rows:
            op = late[r.id]
            op["credited_via"] = r.credited_via
            op["recovered_late"] = True
            self.emit(op, "done", "восстановлено позже срока ожидания")

    async def _verify(self) -> dict:
        cid = self.customer_id
        async with self.app.state.engine.connect() as conn:
            balance = (await conn.execute(text("SELECT balance_cents FROM customers WHERE id = :c"), {"c": cid})).scalar_one()
            led = (
                await conn.execute(
                    text(
                        "SELECT kind, count(*) AS n, count(DISTINCT ref_id) AS d, COALESCE(sum(amount_cents), 0) AS s "
                        "FROM ledger_entries WHERE customer_id = :c GROUP BY kind"
                    ),
                    {"c": cid},
                )
            ).all()
            paid_orders, paid_sum = (
                await conn.execute(
                    text("SELECT count(*), COALESCE(sum(amount_cents), 0) FROM orders WHERE customer_id = :c AND status = 'paid'"),
                    {"c": cid},
                )
            ).one()
            credited, credited_sum = (
                await conn.execute(
                    text("SELECT count(*), COALESCE(sum(amount_cents), 0) FROM topups WHERE customer_id = :c AND credited"),
                    {"c": cid},
                )
            ).one()
            via = dict(
                (
                    await conn.execute(
                        text("SELECT credited_via, count(*) FROM topups WHERE customer_id = :c AND credited "
                             "AND idempotency_key LIKE :k GROUP BY credited_via"),
                        {"c": cid, "k": f"{self.run_id}:%"},
                    )
                ).all()
            )
        by_kind = {r.kind: r for r in led}
        pay = by_kind.get("order_payment")
        top = by_kind.get("topup")
        double_charges = (pay.n - pay.d) if pay else 0
        double_credits = (top.n - top.d) if top else 0
        ledger_sum = (pay.s if pay else 0) + (top.s if top else 0)
        done_purchases = sum(1 for o in self.ops.values() if o["kind"] == "purchase" and o["state"] == "done")
        # Starting balance came from one funding top-up, so credited top-ups include it.
        expected = credited_sum - paid_sum
        ledger_ok = (
            double_charges == 0 and double_credits == 0
            and (pay.n if pay else 0) == paid_orders == done_purchases
            and (top.n if top else 0) == credited
            and ledger_sum == balance
        )
        return {
            "double_charges": double_charges,
            "double_credits": double_credits,
            "balance_cents": balance,
            "expected_balance_cents": expected,
            "balance_ok": balance == expected and balance >= 0,
            "ledger_ok": ledger_ok,
            # Final truth from the database (a late webhook may land after the watcher saw a credit).
            "credited_by_webhook": via.get("webhook", 0),
            "credited_by_reconciliation": via.get("reconciliation", 0),
        }


class OpTestManager:
    def __init__(self, app: FastAPI, keep: int = 5):
        self.app = app
        self.runs: dict[str, OpTestRun] = {}
        self.active: str | None = None
        self.keep = keep
        self._tasks: set[asyncio.Task] = set()

    def plan(self, req: dict) -> tuple[dict | None, list[str]]:
        return build_plan(req, self.app.state.reconciler.interval_seconds)

    def start(self, req: dict) -> OpTestRun:
        if self.active and self.runs[self.active].finished_at is None:
            raise RunBusy(self.active)
        plan, reasons = self.plan(req)
        if reasons:
            raise ValueError(reasons)
        run = OpTestRun(self.app, plan)
        self.runs[run.run_id] = run
        self.active = run.run_id
        for old in list(self.runs)[: max(0, len(self.runs) - self.keep)]:
            if self.runs[old].finished_at is not None:
                del self.runs[old]

        async def go():
            if self.app.state.http_injected:  # tests: in-process transport
                await run.execute(self.app.state.http, self.app.state.settings.shop_base_url.rstrip("/"))
                return
            async with httpx.AsyncClient(
                limits=httpx.Limits(max_connections=None, max_keepalive_connections=MAX_CONCURRENCY)
            ) as http:
                await run.execute(http, self.app.state.settings.shop_base_url.rstrip("/"))

        task = asyncio.create_task(go())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return run

    def get(self, run_id: str) -> OpTestRun | None:
        return self.runs.get(run_id)

    def cancel_all(self) -> None:
        for t in list(self._tasks):
            t.cancel()
