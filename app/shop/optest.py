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
# Mixed mode = customer chains, each on its own wallet:
# $100 -> pay order A $80 (20 left) -> order B $80 is rejected -> top up $60 -> wait for
# the credit -> pay order B. Ends with both orders paid and balance 0.
CHAIN_INITIAL_CENTS = 100_00
CHAIN_ORDER_CENTS = 80_00
CHAIN_TOPUP_CENTS = 60_00
CHAIN_STEPS = ("pay_first", "pay_second_rejected", "topup", "pay_second")
CHAIN_EXPECTED_LEDGER = [-CHAIN_ORDER_CENTS, CHAIN_TOPUP_CENTS, -CHAIN_ORDER_CENTS]
# Wallets are prepared before sending starts; funding goes through the real top-up flow
# (operator + signed webhook), this many at a time.
CHAIN_SETUP_CONCURRENCY = 50
MAX_TOTAL = 5000
MAX_CONCURRENCY = 500
MAX_INITIAL_BALANCE = 10_000_00
MAX_ATTEMPTS = 4
EVENTS_PAGE_MAX = 2000

PURCHASE_FAULTS = ("transient_before_debit", "lost_response_after_debit")
TOPUP_FAULTS = ("webhook_lost", "webhook_delay", "webhook_duplicate")
WEBHOOK_MODE = {None: "deliver", "webhook_lost": "drop", "webhook_delay": "delay", "webhook_duplicate": "duplicate"}
FINAL_STATES = ("done", "not_recovered", "rejected")
CHAIN_STATUSES = ("queued", "setup", "ready", "running", "waiting_credit", "done", "stopped", "failed")
STATES = ("sent", "processing", "done", "fault", "recovering", "not_recovered", "rejected")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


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


PIN_STEP = {"webhook_lost": "topup", "webhook_delay": "topup", "webhook_duplicate": "topup",
            "transient_before_debit": "pay_first", "lost_response_after_debit": "pay_first"}


def _pins(raw: dict, mode: str, chains: int | None) -> tuple[dict[str, list[int]], list[str]]:
    """fault_pins = {fault: [customer numbers, 1-based]}: those customers get the fault for
    sure, on the top-up step for top-up faults and on the first payment for purchase faults."""
    if not raw:
        return {}, []
    if mode != "mixed":
        return {}, ["fault_pins: только для смешанного режима (номера покупателей)"]
    errors, taken, out = [], {}, {}
    for f, nums in raw.items():
        if f not in PIN_STEP:
            errors.append(f"fault_pins: неизвестный сбой {f}")
            continue
        for k in nums:
            if not 1 <= k <= chains:
                errors.append(f"fault_pins.{f}: покупателя {k} нет, допустимо от 1 до {chains}")
            elif (k, PIN_STEP[f]) in taken and taken[(k, PIN_STEP[f])] != f:
                errors.append(f"fault_pins: у покупателя {k} на шаге {PIN_STEP[f]} уже {taken[(k, PIN_STEP[f])]}")
            else:
                taken[(k, PIN_STEP[f])] = f
        out[f] = sorted(set(nums))
    return out, errors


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
    warnings = []
    chains = None
    if mode == "mixed":
        # One chain = 3 purchase operations (pay A, B rejected, pay B) + 1 top-up.
        chains = max(0, min(topups, purchases // 3))
        if chains < 1:
            reasons.append("смешанный режим: на одного покупателя нужно 3 покупки и 1 пополнение (минимум 3 и 1)")
        elif (purchases, topups) != (3 * chains, chains):
            warnings.append(f"смешанный режим: {chains} покупателей, по 3 покупки и 1 пополнению на каждого; "
                            f"используется {3 * chains} покупок и {chains} пополнений из {purchases} и {topups}")
        purchases, topups = 3 * chains, chains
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
    if mode == "mixed":
        initial = CHAIN_INITIAL_CENTS  # per wallet; fixed by the scenario
    elif initial is None:
        initial = purchases * PURCHASE_CENTS
    if not 0 <= initial <= MAX_INITIAL_BALANCE:
        reasons.append(f"initial_balance_cents: допустимо от 0 до {MAX_INITIAL_BALANCE}")
    if reasons:
        return None, reasons

    purchase_counts = split_counts(purchases, [(f, pf.get(f, 0)) for f in PURCHASE_FAULTS])
    topup_counts = split_counts(topups, [(f, tf.get(f, 0)) for f in TOPUP_FAULTS])
    pins, pin_errors = _pins(req.get("fault_pins") or {}, mode, chains)
    if pin_errors:
        return None, pin_errors
    for f, nums in pins.items():
        # Pinned customers count toward the percentage; if it gave fewer, the count grows.
        counts = topup_counts if f in TOPUP_FAULTS else purchase_counts
        if counts[f] < len(nums):
            warnings.append(f"{f}: закреплено {len(nums)}, по проценту выходило {counts[f]}, назначено {len(nums)}")
            counts[f] = len(nums)
    for counts, names, n_ops, group in ((purchase_counts, PURCHASE_FAULTS, purchases, "покупок"),
                                        (topup_counts, TOPUP_FAULTS, topups, "пополнений")):
        counts["none"] = n_ops - sum(counts[f] for f in names)
        if counts["none"] < 0:
            return None, [f"сбоев {group} с закреплёнными больше, чем операций: {n_ops - counts['none']} из {n_ops}"]
    if mode == "mixed" and purchase_counts["lost_response_after_debit"] > 2 * chains:
        # A lost response only exists where money was debited: steps 1 and 4 of each chain.
        return None, [f"lost_response_after_debit: {purchase_counts['lost_response_after_debit']} операций, "
                      f"а списаний в цепочках только {2 * chains} (не больше 66%)"]
    recovery_timeout = req.get("recovery_timeout_seconds")
    if recovery_timeout is None:
        # Generous on purpose: under heavy load a scheduled run itself takes a while.
        recovery_timeout = delay_seconds + (3 * reconcile_interval + 60 if reconcile_interval else 15)
    if topup_counts["webhook_lost"] and not reconcile_interval:
        warnings.append("плановая сверка выключена: потерянные вебхуки не восстановятся")
    if mode == "mixed" and req.get("initial_balance_cents") is not None:
        warnings.append("смешанный режим: initial_balance_cents не используется, у каждого покупателя $100")
    return {
        "mode": mode,
        "purchases": purchases,
        "topups": topups,
        "total": total,
        "concurrency": concurrency,
        "purchase_amount_cents": CHAIN_ORDER_CENTS if mode == "mixed" else PURCHASE_CENTS,
        "topup_amount_cents": CHAIN_TOPUP_CENTS if mode == "mixed" else TOPUP_CENTS,
        "initial_balance_cents": initial,
        "chains": chains,
        "chain": {"initial_balance_cents": CHAIN_INITIAL_CENTS, "order_cents": CHAIN_ORDER_CENTS,
                  "topup_cents": CHAIN_TOPUP_CENTS, "steps": list(CHAIN_STEPS),
                  "expected_ledger_cents": CHAIN_EXPECTED_LEDGER,
                  "description": "у покупателя $100 -> купил первый заказ за $80 -> второй за $80 отклонён "
                                 "(не хватает денег) -> пополнил на $60 -> дождался зачисления -> оплатил второй заказ; "
                                 "в конце оба заказа оплачены, баланс 0"} if mode == "mixed" else None,
        "faults": {"purchase": purchase_counts, "topup": topup_counts},
        "fault_pins": pins,
        "delay_seconds": delay_seconds,
        "reconcile_interval_seconds": reconcile_interval,
        "recovery_timeout_seconds": recovery_timeout,
        "expected_rejections": (max(0, purchases - initial // PURCHASE_CENTS) if mode == "purchases"
                                else chains if mode == "mixed" else None),
        "seed": req.get("seed", 1),
        "warnings": warnings,
    }, []


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[max(0, -(-len(s) * p // 100) - 1)], 1)


def _latency(ops: list[dict]) -> dict:
    """Count, p50 and p95 over finished operations, overall and per kind. The clock runs from
    taking a concurrency slot to the final state, retries and waiting for a credit included."""
    def stats(xs: list[dict]) -> dict:
        lat = [o["latency_ms"] for o in xs if o.get("latency_ms") is not None]
        return {"count": len(lat), "p50_ms": _pct(lat, 50), "p95_ms": _pct(lat, 95)}

    out = stats(ops)
    for k in ("purchase", "topup"):
        out[k] = stats([o for o in ops if o["kind"] == k])
    return out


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
        self.mixed = plan["mode"] == "mixed"
        # Single-wallet modes use one customer; mixed mode gives every chain its own wallet.
        self.customer_id = None if self.mixed else new_id("cust_op")
        self.chains: dict[str, dict] = {}
        self.wallets_active = 0
        self.max_wallets_active = 0
        self.wallets_prepared = 0
        self.prepare_started_at: str | None = None
        self.prepare_duration_ms: float | None = None
        self._final_evt: dict[str, asyncio.Event] = {}
        # Timing of the runner's own HTTP requests: the last response of an op is attached to
        # the next event it causes; the timeline gets a point on every change.
        self._last_resp: dict[str, tuple[str, str]] = {}
        self._by_topup: dict[str, str] = {}  # topup_id -> op_id
        # Replaced on every change; long-polling readers wait on the current one.
        self._changed = asyncio.Event()
        self.inflight = 0
        self.max_inflight = 0
        self.tl: dict[str, list[dict]] = {"inflight": [], "waiting_credit": [], "active_chains": []}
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
        resp = self._last_resp.pop(op["op_id"], (None, None))  # set only if a response caused this
        if result is not None:
            op["result"] = result
        if state in FINAL_STATES:
            op["finished_at"] = _now()
            now = time.perf_counter()
            op["latency_ms"] = round((now - self._t0[op["op_id"]]) * 1000, 1)
            self.t_last_final, self.last_completed_at = now, op["finished_at"]
            evt = self._final_evt.get(op["op_id"])
            if evt:
                evt.set()
        self.seq += 1
        self.events.append({
            "seq": self.seq, "ts": _now(), "op_id": op["op_id"], "kind": op["kind"],
            "customer_id": op["customer_id"], "chain_id": op["chain_id"], "step": op["step"],
            "amount_cents": op["amount_cents"], "fault": op["fault"], "state": state,
            "result": op.get("result"), "credited_via": op.get("credited_via"),
            "request_sent_at": resp[0], "response_at": resp[1],
        })
        self.wake()

    def wake(self) -> None:
        """Release long-polling readers of /events (new event or status change)."""
        self._changed.set()
        self._changed = asyncio.Event()

    def changed(self) -> asyncio.Event:
        return self._changed

    def _on_credit(self, topup_id: str, via: str, credited_at: str) -> None:
        """Called by the shop right after a credit commits (webhook or reconciliation), so a
        waiting top-up becomes done at once; the DB poll in _watch stays as a safety net."""
        op_id = self._by_topup.get(topup_id)
        if op_id is None or self.waiting.pop(op_id, None) is None:
            return
        self._point("waiting_credit", len(self.waiting))
        self._credited(self.ops[op_id], via, credited_at)

    def counters(self) -> dict:
        c = {s: 0 for s in STATES}
        for op in self.ops.values():
            c[op["state"]] += 1
        c["planned"] = self.plan["total"]
        c["sent_total"] = len(self.ops)
        c["not_sent"] = self.plan["total"] - len(self.ops)
        if self.mixed:
            ch = {k: 0 for k in CHAIN_STATUSES}
            for chain in self.chains.values():
                ch[chain["status"]] += 1
            ch["planned"] = self.plan["chains"]
            c["chains"] = ch
            c["wallets_active"] = self.wallets_active
            c["wallets_prepared"] = self.wallets_prepared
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
            # The same percentiles split by whether a failure actually happened to the
            # operation (had_fault): planned faults that fired and unplanned ones alike.
            "latency_no_fault": _latency([o for o in ops if not o["had_fault"]]),
            "latency_with_fault": _latency([o for o in ops if o["had_fault"]]),
            "sending_started_at": self.sending_started_at,
            "all_submitted_at": self.all_submitted_at,
            "last_completed_at": self.last_completed_at if self.finished_at else None,
            "submit_duration_ms": self._ms(self.t_submitted),
            "complete_duration_ms": self._ms(self.t_last_final) if self.finished_at else None,
            # Filled from the database when the run finishes; null while running.
            "double_charges": None, "double_credits": None, "balance_ok": None, "ledger_ok": None,
            "balance_cents": None, "expected_balance_cents": None,
        }
        if self.mixed:
            started = [x for x in self.chains.values() if x["op_ids"]]
            s.update({
                "chains_planned": self.plan["chains"],
                # Wallets that really took part: at least one operation was sent for them.
                "wallets_used": len({x["customer_id"] for x in started}),
                "chains_completed": sum(1 for x in self.chains.values() if x["status"] == "done"),
                "chains_stopped": sum(1 for x in self.chains.values() if x["status"] == "stopped"),
                "chains_failed": sum(1 for x in self.chains.values() if x["status"] == "failed"),
                "wallets_prepared": self.wallets_prepared,
                "prepare_started_at": self.prepare_started_at,
                "prepare_duration_ms": self.prepare_duration_ms,
                # Peak number of customers inside their chain at the same moment.
                "max_wallets_active": self.max_wallets_active,
                # From the database at the end: balance 0 and ledger exactly -80, +60, -80.
                "chains_ok": None, "chains_mismatch": None, "chains_mismatch_ids": None,
            })
        if self.final:
            s.update(self.final)
        return s

    def _ms(self, t: float | None) -> float | None:
        if t is None or self.t_send_start is None:
            return None
        return round((t - self.t_send_start) * 1000, 1)

    def chain_view(self, chain: dict) -> dict:
        return {k: chain[k] for k in ("chain_id", "customer_id", "status", "step", "reason", "op_ids",
                                      "order_ids", "ledger_cents", "balance_cents", "ok")}

    def view(self) -> dict:
        return {"run_id": self.run_id, "status": self.status, "phase": self.phase, "customer_id": self.customer_id,
                "started_at": self.started_at, "finished_at": self.finished_at, "error": self.error,
                "plan": self.plan, "counters": self.counters(), "summary": self.summary()}

    # ---------- execution ----------

    async def execute(self, http: httpx.AsyncClient, base_url: str) -> None:
        self.http, self.base = http, base_url
        shop = self.app.state.shop
        shop.credit_listeners.add(self._on_credit)
        try:
            if self.mixed:
                watcher = await self._run_chains()
            else:
                watcher = await self._run_single_wallet()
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
            self.status = ("stopped" if self.stop_requested and (len(self.ops) < self.plan["total"]
                           or any(c["status"] == "stopped" for c in self.chains.values())) else "done")
            self.phase = "Остановлено" if self.status == "stopped" else "Готово"
        except Exception as exc:
            log.exception("operations test %s failed", self.run_id)
            self.status, self.error, self.phase = "failed", f"{type(exc).__name__}: {exc}", "Ошибка"
        finally:
            shop.credit_listeners.discard(self._on_credit)
            self.launch_done = True
            self.finished_at = _now()
            self.wake()

    async def _run_single_wallet(self) -> asyncio.Task:
        await self._setup()
        self.phase = "Операции отправляются"
        watcher = asyncio.create_task(self._watch())
        sem = asyncio.Semaphore(self.plan["concurrency"])
        tasks = []
        self.t_send_start, self.sending_started_at = time.perf_counter(), _now()
        for kind, idx, fault in self.sequence:
            await sem.acquire()
            if self.stop_requested:
                sem.release()
                break
            op = self._new_op(kind, fault, self.customer_id,
                              PURCHASE_CENTS if kind == "purchase" else TOPUP_CENTS,
                              order_id=self.order_ids[idx] if kind == "purchase" else None, index=idx)
            tasks.append(asyncio.create_task(self._run_op(op, sem)))
        self.phase = "Досчитываю отправленные операции"
        await asyncio.gather(*tasks)
        return watcher

    # ---------- mixed mode: customer chains on separate wallets ----------

    async def _run_chains(self) -> asyncio.Task:
        plan = self.plan
        n = plan["chains"]
        rnd = random.Random(plan["seed"])
        pf, tf = plan["faults"]["purchase"], plan["faults"]["topup"]
        # Purchase faults go to the step where they make sense: a lost response only
        # exists after a debit (steps pay_first / pay_second); a transient error can hit
        # any purchase step, including the expected rejection.
        # Pinned customers (fault_pins, 1-based) get their fault first; the rest of each
        # fault's count is spread at random over the other customers, as without pins.
        pins = plan.get("fault_pins") or {}
        pinned_p = {(k - 1, PIN_STEP[f]): f for f, ks in pins.items() if f in PURCHASE_FAULTS for k in ks}
        pinned_t = {k - 1: f for f, ks in pins.items() if f in TOPUP_FAULTS for k in ks}

        def left(f: str, total: int, pinned: dict) -> int:
            return total - sum(1 for x in pinned.values() if x == f)

        debit = [(i, "pay_first") for i in range(n) if (i, "pay_first") not in pinned_p] + [
            (i, "pay_second") for i in range(n)]
        rnd.shuffle(debit)
        n_lost = left("lost_response_after_debit", pf["lost_response_after_debit"], pinned_p)
        lost = debit[:n_lost]
        rest = debit[n_lost:] + [(i, "pay_second_rejected") for i in range(n)]
        rnd.shuffle(rest)
        transient = rest[: left("transient_before_debit", pf["transient_before_debit"], pinned_p)]
        pfaults = dict(pinned_p)
        pfaults.update({k: "lost_response_after_debit" for k in lost})
        pfaults.update({k: "transient_before_debit" for k in transient})
        t_labels = [f for f in TOPUP_FAULTS for _ in range(left(f, tf[f], pinned_t))] + [None] * tf["none"]
        rnd.shuffle(t_labels)
        topup_fault = dict(pinned_t)
        topup_fault.update(zip([i for i in range(n) if i not in pinned_t], t_labels))

        prefix = new_id("cust_op")
        for i in range(n):
            cid = f"{prefix}_{i + 1:04d}"
            chain_id = f"chain_{i + 1:04d}"
            self.chains[chain_id] = {
                "chain_id": chain_id, "customer_id": cid, "index": i, "status": "queued", "step": None,
                "reason": None, "op_ids": [], "order_ids": [f"{cid}_a", f"{cid}_b"],
                "faults": {step: pfaults.get((i, step)) for step in ("pay_first", "pay_second_rejected", "pay_second")}
                | {"topup": topup_fault[i]},
                "ledger_cents": None, "balance_cents": None, "ok": None,
            }
        self.sem = asyncio.Semaphore(plan["concurrency"])
        await self._prepare_wallets()
        self.phase = "Покупатели проходят цепочку"
        watcher = asyncio.create_task(self._watch())
        self.t_send_start, self.sending_started_at = time.perf_counter(), _now()
        await asyncio.gather(*[self._chain(c) for c in self.chains.values()])
        return watcher

    async def _prepare_wallets(self) -> None:
        """Create every wallet before the first operation is sent, so all customers start
        together and only `concurrency` limits them: customers and orders in one batch,
        then $100 each through the real top-up flow (operator + webhook), in parallel."""
        chains = list(self.chains.values())
        self.phase = f"Готовлю кошельки: 0 из {len(chains)}"
        self.prepare_started_at = _now()
        t0 = time.perf_counter()
        cids = [c["customer_id"] for c in chains]
        async with self.app.state.engine.begin() as conn:
            await conn.execute(text("INSERT INTO customers (id) SELECT unnest(CAST(:ids AS text[]))"), {"ids": cids})
            await conn.execute(
                text(
                    "INSERT INTO orders (id, customer_id, title, amount_cents, status) "
                    "SELECT c || s.suffix, c, s.title, :a, 'unpaid' FROM unnest(CAST(:ids AS text[])) AS c "
                    "CROSS JOIN (VALUES ('_a', 'Первый заказ'), ('_b', 'Второй заказ')) AS s(suffix, title)"
                ),
                {"ids": cids, "a": CHAIN_ORDER_CENTS},
            )
        for c in chains:
            c["status"] = "setup"
        sem = asyncio.Semaphore(CHAIN_SETUP_CONCURRENCY)

        async def fund(ch: dict) -> None:
            async with sem:
                if self.stop_requested:
                    return
                try:
                    await fund_customer(self.app, ch["customer_id"], CHAIN_INITIAL_CENTS)
                except Exception as exc:  # one broken wallet must not sink the other chains
                    log.exception("wallet %s was not prepared", ch["customer_id"])
                    ch["status"], ch["reason"] = "failed", f"кошелёк не подготовлен: {type(exc).__name__}"
                    return
                ch["status"] = "ready"
                self.wallets_prepared += 1
                self.phase = f"Готовлю кошельки: {self.wallets_prepared} из {len(chains)}"

        await asyncio.gather(*[fund(c) for c in chains])
        self.prepare_duration_ms = round((time.perf_counter() - t0) * 1000, 1)

    async def _chain(self, ch: dict) -> None:
        if ch["status"] == "failed":  # funding failed during preparation
            return
        if ch["status"] != "ready" or self.stop_requested:  # stopped during preparation
            ch["status"] = "stopped"
            return
        ch["status"] = "running"
        self.wallets_active += 1
        self._point("active_chains", self.wallets_active)
        self.max_wallets_active = max(self.max_wallets_active, self.wallets_active)
        try:
            a, b = ch["order_ids"]

            op = await self._chain_step(ch, "pay_first", "purchase", CHAIN_ORDER_CENTS, a)
            if op is None or not self._expect(ch, op, "done"):
                return
            op = await self._chain_step(ch, "pay_second_rejected", "purchase", CHAIN_ORDER_CENTS, b)
            if op is None or not self._expect(ch, op, "rejected"):
                return
            op = await self._chain_step(ch, "topup", "topup", CHAIN_TOPUP_CENTS, None)
            if op is None:
                return
            if op["state"] not in FINAL_STATES:
                # Outside the concurrency slot: other customers keep buying meanwhile.
                ch["status"] = "waiting_credit"
                await self._final_evt[op["op_id"]].wait()
                ch["status"] = "running"
            if not self._expect(ch, op, "done"):
                return
            op = await self._chain_step(ch, "pay_second", "purchase", CHAIN_ORDER_CENTS, b)
            if op is None or not self._expect(ch, op, "done"):
                return
            ch["status"], ch["step"] = "done", None
        except Exception as exc:
            log.exception("chain %s crashed", ch["chain_id"])
            ch["status"], ch["reason"] = "failed", f"ошибка раннера: {type(exc).__name__}"
        finally:
            self.wallets_active -= 1
            self._point("active_chains", self.wallets_active)

    def _expect(self, ch: dict, op: dict, state: str) -> bool:
        if op["state"] == state:
            return True
        ch["status"] = "failed"
        ch["reason"] = f"шаг {op['step']}: ожидалось {state}, получено {op['state']} ({op.get('result')})"
        return False

    async def _chain_step(self, ch: dict, step: str, kind: str, amount: int, order_id: str | None) -> dict | None:
        """Run one chain step holding a concurrency slot only for its API calls."""
        if self.stop_requested:
            ch["status"] = "stopped"
            return None
        await self.sem.acquire()
        try:
            if self.stop_requested:
                ch["status"] = "stopped"
                return None
            ch["step"] = step
            op = self._new_op(kind, ch["faults"][step], ch["customer_id"], amount, order_id=order_id,
                              chain_id=ch["chain_id"], step=step)
            ch["op_ids"].append(op["op_id"])
            self._final_evt[op["op_id"]] = asyncio.Event()
            try:
                if kind == "purchase":
                    await self._purchase(op)
                else:
                    await self._topup(op)
            except Exception as exc:
                log.exception("op %s crashed", op["op_id"])
                self.emit(op, "not_recovered", f"ошибка раннера: {type(exc).__name__}")
            return op
        finally:
            self.sem.release()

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
        self.sequence = [("purchase", i, f) for i, f in enumerate(p_labels)] + [
            ("topup", i, f) for i, f in enumerate(t_labels)]

    def _new_op(self, kind: str, fault: str | None, customer_id: str, amount: int, *, order_id: str | None = None,
                index: int | None = None, chain_id: str | None = None, step: str | None = None) -> dict:
        op_id = f"op_{len(self.ops) + 1:05d}"
        op = {"op_id": op_id, "kind": kind, "index": index, "fault": fault, "had_fault": False,
              "customer_id": customer_id, "chain_id": chain_id, "step": step,
              "amount_cents": amount,
              "state": "sent", "result": None, "credited_via": None, "attempts": 0,
              "order_id": order_id,
              "topup_id": None, "operator_payment_id": None,
              "sent_at": _now(), "finished_at": None, "latency_ms": None,
              # Every HTTP request of this op: [{step_request, sent_at, response_at, http_status}].
              "attempts_log": [],
              # When the database recorded the result: orders.paid_at / topups.credited_at.
              "db_recorded_at": None}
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

    async def _post(self, url: str, json: dict, headers: dict, op: dict | None = None,
                    label: str | None = None) -> tuple[int, dict]:
        sent_at, code = _now(), 0
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        self._point("inflight", self.inflight)
        try:
            r = await self.http.post(f"{self.base}{url}", json=json, headers=headers, timeout=60)
            code = r.status_code
            try:
                body = r.json()
            except ValueError:
                body = {}
            return r.status_code, body
        except httpx.HTTPError as exc:
            return 0, {"error": type(exc).__name__}
        finally:
            self.inflight -= 1
            self._point("inflight", self.inflight)
            self.t_last_response, self.last_response_at = time.perf_counter(), _now()
            if op is not None:
                op["attempts_log"].append({"step_request": label, "sent_at": sent_at,
                                           "response_at": self.last_response_at, "http_status": code})
                self._last_resp[op["op_id"]] = (sent_at, self.last_response_at)

    def _point(self, series: str, n: int) -> None:
        if self.t_send_start is not None:
            self.tl[series].append({"t_ms": round((time.perf_counter() - self.t_send_start) * 1000, 1), "n": n})

    def timeline_view(self, max_points: int) -> dict:
        def thin(pts: list[dict]) -> list[dict]:
            # Keep the lowest and highest point of each bucket so peaks survive thinning.
            if len(pts) <= max_points:
                return pts
            size = -(-len(pts) * 2 // max_points)
            out = []
            for i in range(0, len(pts), size):
                b = pts[i: i + size]
                lo, hi = min(b, key=lambda p: p["n"]), max(b, key=lambda p: p["n"])
                out.extend([lo] if lo is hi else sorted((lo, hi), key=lambda p: p["t_ms"]))
            return out

        return {"run_id": self.run_id, "status": self.status, "sending_started_at": self.sending_started_at,
                "concurrency": self.plan["concurrency"], "max_inflight": self.max_inflight,
                "thinned": any(len(v) > max_points for v in self.tl.values()),
                "inflight": thin(self.tl["inflight"]), "waiting_credit": thin(self.tl["waiting_credit"]),
                "active_chains": thin(self.tl["active_chains"]) if self.mixed else None}

    async def _purchase(self, op: dict) -> None:
        self.emit(op, "sent", "запрос оплаты отправлен")
        headers = {"Idempotency-Key": f"{self.run_id}:{op['op_id']}"}
        if op["fault"]:
            headers["X-Fault-Inject"] = op["fault"]
        last = ""
        while op["attempts"] < MAX_ATTEMPTS:
            op["attempts"] += 1
            code, body = await self._post(f"/api/orders/{op['order_id']}/pay", {"customer_id": op["customer_id"]},
                                          headers, op, "pay")
            if code == 200:
                op["db_recorded_at"] = (body.get("order") or {}).get("paid_at")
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
            code, body = await self._post("/api/topups", {"customer_id": op["customer_id"],
                                                          "amount_cents": op["amount_cents"]}, headers,
                                          op, "create_topup")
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
        self._by_topup[op["topup_id"]] = op["op_id"]
        self.emit(op, "processing", "заявка создана, покупатель платит у оператора")

        mode = WEBHOOK_MODE[op["fault"]]
        # background=True: the operator answers right away and sends the webhook on its own,
        # so the concurrency slot is freed as soon as the API calls are answered.
        code, res = await self._post(
            f"/mock/operator/payments/{op['operator_payment_id']}/complete",
            {"outcome": "succeeded", "webhook": mode, "delay_seconds": self.plan["delay_seconds"],
             "background": True}, {}, op, "operator_complete")
        if code != 200:
            self.emit(op, "not_recovered", f"оператор не подтвердил платёж: {code} {res.get('error', '')}")
            return
        topup = await self.app.state.shop.get_topup(op["topup_id"])
        if topup["credited"]:
            self._credited(op, topup["credited_via"], topup["credited_at"])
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
        self._point("waiting_credit", len(self.waiting))
        # The slot is released by the caller right after this returns.

    def _credited(self, op: dict, via: str, credited_at: str | None = None) -> None:
        """Final transition once the database shows the top-up credited."""
        op["credited_via"], op["db_recorded_at"] = via, credited_at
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
                            text("SELECT id, credited_via, credited_at FROM topups WHERE id = ANY(:ids) AND credited"),
                            {"ids": list(by_topup)},
                        )
                    ).all()
                for r in rows:
                    op = self.ops[by_topup[r.id]]
                    self.waiting.pop(op["op_id"], None)
                    self._point("waiting_credit", len(self.waiting))
                    self._credited(op, r.credited_via, r.credited_at.isoformat())
                now = loop.time()
                for op_id, deadline in list(self.waiting.items()):
                    if now > deadline:
                        self.waiting.pop(op_id)
                        self._point("waiting_credit", len(self.waiting))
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
                await conn.execute(text("SELECT id, credited_via, credited_at FROM topups WHERE id = ANY(:ids) AND credited"),
                                   {"ids": list(late)})
            ).all()
        for r in rows:
            op = late[r.id]
            op["credited_via"], op["db_recorded_at"] = r.credited_via, r.credited_at.isoformat()
            op["recovered_late"] = True
            self.emit(op, "done", "восстановлено позже срока ожидания")

    def _wallets(self) -> list[str]:
        if not self.mixed:
            return [self.customer_id]
        return [c["customer_id"] for c in self.chains.values() if c["status"] != "queued"]

    async def _verify(self) -> dict:
        cids = self._wallets()
        async with self.app.state.engine.connect() as conn:
            per = (
                await conn.execute(
                    text(
                        """
                        SELECT c.id, c.balance_cents,
                               (SELECT COALESCE(sum(amount_cents), 0) FROM ledger_entries l WHERE l.customer_id = c.id)
                                   AS ledger_sum,
                               (SELECT COALESCE(sum(amount_cents), 0) FROM topups t WHERE t.customer_id = c.id AND t.credited)
                                   AS credited_sum,
                               (SELECT COALESCE(sum(amount_cents), 0) FROM orders o WHERE o.customer_id = c.id
                                   AND o.status = 'paid') AS paid_sum
                          FROM customers c WHERE c.id = ANY(:c)
                        """
                    ),
                    {"c": cids},
                )
            ).all()
            led = (
                await conn.execute(
                    text(
                        "SELECT kind, count(*) AS n, count(DISTINCT ref_id) AS d "
                        "FROM ledger_entries WHERE customer_id = ANY(:c) GROUP BY kind"
                    ),
                    {"c": cids},
                )
            ).all()
            paid_orders = (
                await conn.execute(
                    text("SELECT count(*) FROM orders WHERE customer_id = ANY(:c) AND status = 'paid'"), {"c": cids}
                )
            ).scalar_one()
            credited = (
                await conn.execute(
                    text("SELECT count(*) FROM topups WHERE customer_id = ANY(:c) AND credited"), {"c": cids}
                )
            ).scalar_one()
            via = dict(
                (
                    await conn.execute(
                        text("SELECT credited_via, count(*) FROM topups WHERE customer_id = ANY(:c) AND credited "
                             "AND idempotency_key LIKE :k GROUP BY credited_via"),
                        {"c": cids, "k": f"{self.run_id}:%"},
                    )
                ).all()
            )
            chain_ledgers = {}
            if self.mixed:
                # Per wallet, the run's own movements (the $100 funding top-up has no
                # idempotency key and is excluded): expected exactly -80, +60, -80.
                chain_ledgers = dict(
                    (
                        await conn.execute(
                            text(
                                """
                                SELECT l.customer_id, array_agg(l.amount_cents ORDER BY l.id)
                                  FROM ledger_entries l
                                  LEFT JOIN topups t ON l.kind = 'topup' AND t.id = l.ref_id
                                 WHERE l.customer_id = ANY(:c)
                                   AND NOT (l.kind = 'topup' AND t.idempotency_key IS NULL)
                                 GROUP BY l.customer_id
                                """
                            ),
                            {"c": cids},
                        )
                    ).all()
                )
        by_kind = {r.kind: r for r in led}
        pay = by_kind.get("order_payment")
        top = by_kind.get("topup")
        double_charges = (pay.n - pay.d) if pay else 0
        double_credits = (top.n - top.d) if top else 0
        balance = sum(r.balance_cents for r in per)
        # Starting balances came from funding top-ups, so credited top-ups include them.
        expected = sum(r.credited_sum - r.paid_sum for r in per)
        balance_ok = all(r.balance_cents == r.credited_sum - r.paid_sum and r.balance_cents >= 0 for r in per)
        done_purchases = sum(1 for o in self.ops.values() if o["kind"] == "purchase" and o["state"] == "done")
        ledger_ok = (
            double_charges == 0 and double_credits == 0
            and (pay.n if pay else 0) == paid_orders == done_purchases
            and (top.n if top else 0) == credited
            and all(r.ledger_sum == r.balance_cents for r in per)
        )
        out = {
            "double_charges": double_charges,
            "double_credits": double_credits,
            "balance_cents": balance,
            "expected_balance_cents": expected,
            "balance_ok": balance_ok,
            "ledger_ok": ledger_ok,
            # Final truth from the database (a late webhook may land after the watcher saw a credit).
            "credited_by_webhook": via.get("webhook", 0),
            "credited_by_reconciliation": via.get("reconciliation", 0),
        }
        if self.mixed:
            balances = {r.id: r.balance_cents for r in per}
            mismatch = []
            for ch in self.chains.values():
                if ch["status"] == "queued":
                    continue
                ch["ledger_cents"] = list(chain_ledgers.get(ch["customer_id"], []))
                ch["balance_cents"] = balances.get(ch["customer_id"])
                if ch["status"] == "done":
                    ch["ok"] = ch["ledger_cents"] == CHAIN_EXPECTED_LEDGER and ch["balance_cents"] == 0
                    if not ch["ok"]:
                        mismatch.append(ch["chain_id"])
            out.update({
                "chains_ok": sum(1 for c in self.chains.values() if c["ok"]),
                "chains_mismatch": len(mismatch),
                "chains_mismatch_ids": mismatch[:50],
            })
        return out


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
