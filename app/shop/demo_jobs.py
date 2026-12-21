"""Background demo jobs for the reviewer panel: staged load test and fault check.

Jobs run as asyncio tasks inside the app process and keep their state in memory
(lost on restart, per instance; good enough for a demo, not a job queue). Each kind
allows one running job at a time. Every job works on fresh customers, so cust_1 is
never touched, and all waiting is async, so the server stays responsive.
"""

import asyncio
import logging
from datetime import datetime, timezone

from fastapi import FastAPI
from sqlalchemy import text

from app.ids import new_id
from app.shop.loadtest import run_loadtest

log = logging.getLogger("demo_jobs")

LOADTEST_PRESETS = {"quick": [1, 5, 10, 25, 50], "extended": [1, 10, 25, 50, 100, 200]}
FAULT_TOPUP_CENTS = 1_00


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobBusy(Exception):
    def __init__(self, job_id: str):
        self.job_id = job_id


class JobRegistry:
    def __init__(self, keep: int = 20):
        self.jobs: dict[str, dict] = {}
        self.running: dict[str, str] = {}  # kind -> job_id
        self.keep = keep
        self._tasks: set[asyncio.Task] = set()

    def start(self, kind: str, initial: dict, coro_factory) -> dict:
        if kind in self.running:
            raise JobBusy(self.running[kind])
        job_id = new_id(kind)
        job = {"job_id": job_id, "kind": kind, "status": "running", "started_at": _now(), "finished_at": None,
               "error": None, **initial}
        self.jobs[job_id] = job
        self.running[kind] = job_id

        async def runner():
            try:
                await coro_factory(job)
                job["status"] = "done"
            except Exception as exc:
                log.exception("demo job %s failed", job_id)
                job["status"] = "failed"
                job["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                job["finished_at"] = _now()
                self.running.pop(kind, None)
                self._trim()

        task = asyncio.create_task(runner())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    def get(self, job_id: str) -> dict | None:
        return self.jobs.get(job_id)

    def _trim(self) -> None:
        done = [j for j in self.jobs.values() if j["status"] != "running"]
        for j in done[: max(0, len(done) - self.keep)]:
            self.jobs.pop(j["job_id"], None)

    async def wait_all(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def cancel_all(self) -> None:
        for t in list(self._tasks):
            t.cancel()


# ---------- staged load test ----------

LOADTEST_FIELDS = ("concurrency", "requests", "p50_ms", "p95_ms", "max_ms", "ok", "rejected_insufficient_funds",
                   "unexpected_errors", "balance_ok", "customer_id")


def start_loadtest(app: FastAPI, preset: str) -> dict:
    levels = LOADTEST_PRESETS[preset]

    async def work(job):
        def started(lvl):
            job["current_level"] = lvl

        def finished(res):
            job["results"].append({k: res[k] for k in LOADTEST_FIELDS})
            job["levels_done"] = len(job["results"])
            job["current_level"] = None

        await run_loadtest(app, levels, on_level_done=finished, on_level_start=started)

    return app.state.demo_jobs.start(
        "loadtest",
        {"preset": preset, "levels": levels, "levels_done": 0, "current_level": None, "results": []},
        work,
    )


# ---------- fault check ----------

def faulted_count(count: int, ratio: int) -> int:
    return (count * ratio + 50) // 100  # round half up, exact in integers


def start_fault_check(app: FastAPI, fault: str, ratio: int, count: int, delay_seconds: int = 10) -> dict:
    async def work(job):
        await _fault_check(app, job, fault, ratio, count, delay_seconds)

    return app.state.demo_jobs.start(
        "fault_check",
        {"fault": fault, "ratio": ratio, "count": count, "phase": "Подготовка", "customer_id": None,
         "confirmed": 0, "faulted": 0, "via_webhook": 0, "recovered_by_reconciliation": 0,
         "late_webhooks_after_reconciliation": 0, "balance_changed_by_late": 0, "duplicates": 0,
         "balance_ok": None, "reconciliation_run_id": None},
        work,
    )


async def _fault_check(app: FastAPI, job: dict, fault: str, ratio: int, count: int, delay_seconds: int) -> None:
    shop, operator = app.state.shop, app.state.operator
    cid = new_id("cust_fault")
    job["customer_id"] = cid
    await shop.ensure_customer(cid)
    n_faulted = faulted_count(count, ratio)
    # Spread faults over the batch instead of putting them all at the end.
    faulted_idx = {i * count // n_faulted for i in range(n_faulted)} if n_faulted else set()

    job["phase"] = f"Создаю {count} пополнений по $1 и подтверждаю их у оператора"
    faulted_payments: list[str] = []
    for i in range(count):
        topup, _ = await shop.create_topup(cid, FAULT_TOPUP_CENTS)
        payment = await operator.create_payment(topup["id"], FAULT_TOPUP_CENTS)
        await shop.attach_operator_payment(topup["id"], payment["id"])
        if i in faulted_idx:
            mode = fault
            faulted_payments.append(payment["id"])
        else:
            mode = "deliver"
        await operator.complete_payment(payment["id"], "succeeded", mode, delay_seconds if mode == "delay" else None)
        job["confirmed"] = i + 1
        job["faulted"] = len(faulted_payments)
        job["via_webhook"] = await _count_credited(app, cid, "webhook")

    job["phase"] = "Запускаю сверку с оператором"
    run = await app.state.reconciler.run("manual")
    job["reconciliation_run_id"] = run["run_id"]
    job["recovered_by_reconciliation"] = await _count_credited(app, cid, "reconciliation")
    job["via_webhook"] = await _count_credited(app, cid, "webhook")
    balance_before_late = (await shop.get_customer(cid))["balance_cents"]

    if fault == "drop":
        job["phase"] = "Присылаю поздние вебхуки по потерянным уведомлениям"
        for pid in faulted_payments:
            res = await operator.redeliver(pid)
            if res["status"] == "delivered":
                job["late_webhooks_after_reconciliation"] += 1
    elif faulted_payments:
        job["phase"] = f"Жду задержанные вебхуки (до {delay_seconds} с)"
        deadline = asyncio.get_running_loop().time() + delay_seconds + 30
        while True:
            delivered = await _delivered_late(app, faulted_payments)
            job["late_webhooks_after_reconciliation"] = delivered
            if delivered >= len(faulted_payments) or asyncio.get_running_loop().time() > deadline:
                break
            await asyncio.sleep(0.5)

    job["phase"] = "Проверяю баланс и журнал"
    balance = (await shop.get_customer(cid))["balance_cents"]
    job["balance_changed_by_late"] = balance - balance_before_late
    async with app.state.engine.connect() as conn:
        n, distinct = (
            await conn.execute(
                text("SELECT count(*), count(DISTINCT ref_id) FROM ledger_entries WHERE customer_id = :c AND kind = 'topup'"),
                {"c": cid},
            )
        ).one()
    job["duplicates"] = n - distinct
    job["via_webhook"] = await _count_credited(app, cid, "webhook")
    job["recovered_by_reconciliation"] = await _count_credited(app, cid, "reconciliation")
    job["balance_cents"] = balance
    job["balance_ok"] = balance == count * FAULT_TOPUP_CENTS and job["duplicates"] == 0 and n == count
    job["phase"] = "Готово"


async def _count_credited(app: FastAPI, cid: str, via: str) -> int:
    async with app.state.engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT count(*) FROM topups WHERE customer_id = :c AND credited AND credited_via = :v"),
                {"c": cid, "v": via},
            )
        ).scalar_one()


async def _delivered_late(app: FastAPI, payment_ids: list[str]) -> int:
    async with app.state.engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT count(*) FROM op_webhook_deliveries WHERE payment_id = ANY(:p) "
                     "AND mode = 'delay' AND status IN ('delivered', 'failed')"),
                {"p": payment_ids},
            )
        ).scalar_one()
