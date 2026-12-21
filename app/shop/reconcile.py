"""Reconciliation with the payment operator.

Two passes, both idempotent (they go through `Shop.apply_operator_status`, the same
code path as webhooks):

1. Feed pass: page through the operator's change feed (`GET /payments?after_version=`)
   from the stored cursor and apply every final status. The cursor only moves past
   changes older than `settle_seconds`, so a change whose version was allocated by a
   transaction that committed late is read again on the next run instead of skipped.
2. Pending sweep: every local top-up still `pending` that has an operator payment id
   is looked up individually. This catches anything the feed pass could miss
   (cursor reset, operator-side bugs) and is cheap because pending top-ups are few.

Runs are serialised with a Postgres advisory lock, so several app instances (or a
manual click during a scheduled run) never reconcile at the same time.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.shop.operator_client import OperatorClient
from app.shop.service import Shop

log = logging.getLogger("reconcile")

LOCK_KEY = 777001


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


class Reconciler:
    def __init__(
        self, shop: Shop, operator: OperatorClient, page_size: int = 100, settle_seconds: int = 10,
        abandon_after_seconds: int = 15 * 60,
    ):
        self.abandon_after_seconds = abandon_after_seconds
        self.sweep_concurrency = 10
        self.interval_seconds = 0  # set by loop(); 0 = scheduler off
        self.next_run_at: datetime | None = None
        self.shop = shop
        self.operator = operator
        self.page_size = page_size
        self.settle_seconds = settle_seconds

    async def run(self, trigger: str = "manual") -> dict:
        engine = self.shop.engine
        # Hold the session-level advisory lock on a dedicated AUTOCOMMIT connection. In a
        # regular connection the lock query would open a transaction that then sits idle
        # for the whole run; Postgres kills such a session after
        # idle_in_transaction_session_timeout, silently dropping the lock mid-run
        # (tests/test_reconcile_long_run.py reproduces that).
        async with engine.connect() as raw_conn:
            lock_conn = await raw_conn.execution_options(isolation_level="AUTOCOMMIT")
            await lock_conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": LOCK_KEY})
            try:
                return await self._run_locked(trigger)
            finally:
                await lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})

    async def _run_locked(self, trigger: str) -> dict:
        engine = self.shop.engine
        async with engine.begin() as conn:
            cursor = (await conn.execute(text("SELECT cursor FROM reconciliation_cursor WHERE id = 1"))).scalar_one()
            run_id = (
                await conn.execute(
                    text("INSERT INTO reconciliation_runs (trigger, from_cursor) VALUES (:t, :c) RETURNING id"),
                    {"t": trigger, "c": cursor},
                )
            ).scalar_one()

        checked = 0
        recovered: list[str] = []
        marked_failed: list[str] = []
        anomalies: list[dict] = []
        seen: set[str] = set()
        new_cursor = cursor
        settle_before = datetime.now(timezone.utc) - timedelta(seconds=self.settle_seconds)

        async def apply(p: dict) -> None:
            nonlocal checked
            if p["id"] in seen:
                return
            seen.add(p["id"])
            checked += 1
            result = await self.shop.apply_operator_status(
                topup_id=p["merchant_ref"],
                operator_payment_id=p["id"],
                amount_cents=p["amount_cents"],
                status=p["status"],
                source="reconciliation",
            )
            if result == "credited":
                recovered.append(p["merchant_ref"])
            elif result == "marked_failed":
                marked_failed.append(p["merchant_ref"])
            elif result in ("mismatch", "unknown_topup"):
                anomalies.append({"operator_payment_id": p["id"], "merchant_ref": p["merchant_ref"], "result": result})

        try:
            # 1. feed pass
            after = cursor
            can_advance = True
            while True:
                page = await self.operator.list_payments(after, self.page_size)
                for p in page["items"]:
                    await apply(p)
                    # A pending payment can be passed too: completing it allocates a new version.
                    if can_advance and _parse(p["updated_at"]) <= settle_before:
                        new_cursor = p["version"]
                    else:
                        can_advance = False
                after = page["next_after_version"]
                if not page["has_more"]:
                    break

            # 2. pending sweep
            async with engine.connect() as conn:
                pending = (
                    await conn.execute(
                        text(
                            "SELECT id, operator_payment_id FROM topups "
                            "WHERE status = 'pending' AND operator_payment_id IS NOT NULL ORDER BY created_at LIMIT 1000"
                        )
                    )
                ).all()
            # Look them up in parallel (bounded): under load each request waits in line,
            # and a sequential sweep made one run take tens of seconds.
            sweep_sem = asyncio.Semaphore(self.sweep_concurrency)

            async def sweep(row) -> None:
                async with sweep_sem:
                    p = await self.operator.get_payment(row.operator_payment_id)
                    if p is None:
                        anomalies.append({"operator_payment_id": row.operator_payment_id, "merchant_ref": row.id,
                                          "result": "missing_at_operator"})
                        return
                    await apply(p)

            await asyncio.gather(*[sweep(r) for r in pending])

            # 3. top-ups that never got registered at the operator (operator was down
            #    during POST /api/topups and the client never retried) are closed as failed.
            #    If the operator did register and the customer paid, the feed pass above
            #    still credits it: crediting does not depend on our local status.
            async with engine.begin() as conn:
                abandoned = (
                    await conn.execute(
                        text(
                            "UPDATE topups SET status = 'failed', failure_reason = 'operator_unavailable', "
                            "updated_at = now() WHERE status = 'pending' AND operator_payment_id IS NULL "
                            "AND created_at < now() - make_interval(secs => :s) RETURNING id"
                        ),
                        {"s": self.abandon_after_seconds},
                    )
                ).scalars().all()
            marked_failed.extend(abandoned)

            invariants = await self.shop.check_invariants()
            for v in invariants["violations"]:
                anomalies.append({"result": "invariant_violation", **v})

            async with engine.begin() as conn:
                await conn.execute(text("UPDATE reconciliation_cursor SET cursor = :c WHERE id = 1"), {"c": new_cursor})
                await conn.execute(
                    text(
                        "UPDATE reconciliation_runs SET finished_at = now(), status = 'ok', to_cursor = :c, "
                        "checked = :n, recovered = CAST(:r AS jsonb), marked_failed = CAST(:f AS jsonb), "
                        "anomalies = CAST(:a AS jsonb) WHERE id = :id"
                    ),
                    {"c": new_cursor, "n": checked, "r": json.dumps(recovered), "f": json.dumps(marked_failed),
                     "a": json.dumps(anomalies), "id": run_id},
                )
        except Exception as exc:
            log.exception("reconciliation run %s failed", run_id)
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE reconciliation_runs SET finished_at = now(), status = 'error', error = :e, "
                        "checked = :n, recovered = CAST(:r AS jsonb) WHERE id = :id"
                    ),
                    {"e": f"{type(exc).__name__}: {exc}", "n": checked, "r": json.dumps(recovered), "id": run_id},
                )
            raise
        if recovered or anomalies:
            log.warning("reconciliation %s recovered=%s anomalies=%s", run_id, recovered, anomalies)
        return await self.get_run(run_id)

    async def get_run(self, run_id: int) -> dict:
        async with self.shop.engine.connect() as conn:
            r = (await conn.execute(text("SELECT * FROM reconciliation_runs WHERE id = :id"), {"id": run_id})).one()
        return _run_json(r)

    async def list_runs(self, limit: int = 20) -> list[dict]:
        async with self.shop.engine.connect() as conn:
            rows = (
                await conn.execute(text("SELECT * FROM reconciliation_runs ORDER BY id DESC LIMIT :l"), {"l": limit})
            ).all()
        return [_run_json(r) for r in rows]

    async def schedule(self) -> dict:
        async with self.shop.engine.connect() as conn:
            last = (
                await conn.execute(text("SELECT started_at, trigger FROM reconciliation_runs ORDER BY id DESC LIMIT 1"))
            ).first()
        return {
            "interval_seconds": self.interval_seconds,
            "last_run_at": last.started_at.isoformat() if last else None,
            "last_trigger": last.trigger if last else None,
            "next_run_at": self.next_run_at.isoformat() if self.next_run_at else None,
        }

    async def loop(self, interval: int) -> None:
        self.interval_seconds = interval
        while True:
            self.next_run_at = datetime.now(timezone.utc) + timedelta(seconds=interval)
            await asyncio.sleep(interval)
            self.next_run_at = None  # running now
            try:
                await self.run("scheduled")
            except Exception:  # keep the scheduler alive; the run row records the error
                log.exception("scheduled reconciliation failed")


def _run_json(r) -> dict:
    return {
        "run_id": r.id,
        "trigger": r.trigger,
        "status": r.status,
        "started_at": r.started_at.isoformat(),
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "from_cursor": r.from_cursor,
        "to_cursor": r.to_cursor,
        "checked": r.checked,
        "recovered": r.recovered,
        "marked_failed": r.marked_failed,
        "anomalies": r.anomalies,
        "error": r.error,
    }
