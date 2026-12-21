"""Mock payment operator.

Behaves like an external acquirer: owns its own tables, talks to the shop only over
HTTP (signed webhooks out, REST API in). Failure modes are explicit so a demo or a
test can reproduce lost, late and duplicate notifications.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.ids import new_id
from app.signing import sign

log = logging.getLogger("mock_operator")

WEBHOOK_MODES = ("deliver", "drop", "delay", "duplicate")


class OperatorError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def _payment_json(row) -> dict:
    return {
        "id": row.id,
        "merchant_ref": row.merchant_ref,
        "amount_cents": row.amount_cents,
        "status": row.status,
        "version": row.version,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


class MockOperator:
    def __init__(
        self,
        engine: AsyncEngine,
        http: httpx.AsyncClient,
        shop_webhook_url: str,
        webhook_secret: str,
        public_base_url: str,
        default_delay_seconds: int = 30,
    ):
        self.engine = engine
        self.http = http
        self.shop_webhook_url = shop_webhook_url
        self.webhook_secret = webhook_secret
        self.public_base_url = public_base_url.rstrip("/")
        self.default_delay_seconds = default_delay_seconds
        self._tasks: set[asyncio.Task] = set()

    # ---------- payments ----------

    async def create_payment(self, merchant_ref: str, amount_cents: int) -> dict:
        if amount_cents <= 0:
            raise OperatorError(400, "invalid_amount")
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        """
                        INSERT INTO op_payments (id, merchant_ref, amount_cents, status)
                        VALUES (:id, :ref, :amount, 'pending')
                        ON CONFLICT (merchant_ref) DO NOTHING
                        RETURNING *
                        """
                    ),
                    {"id": new_id("op"), "ref": merchant_ref, "amount": amount_cents},
                )
            ).first()
            if row is None:  # idempotent retry from the shop
                row = (
                    await conn.execute(
                        text("SELECT * FROM op_payments WHERE merchant_ref = :ref"), {"ref": merchant_ref}
                    )
                ).one()
                if row.amount_cents != amount_cents:
                    raise OperatorError(409, "merchant_ref_reused_with_different_amount")
        data = _payment_json(row)
        data["checkout_url"] = f"{self.public_base_url}/checkout/{row.id}"
        return data

    async def get_payment(self, payment_id: str) -> dict:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(text("SELECT * FROM op_payments WHERE id = :id"), {"id": payment_id})
            ).first()
        if row is None:
            raise OperatorError(404, "payment_not_found")
        return _payment_json(row)

    async def list_payments(self, after_version: int, limit: int) -> dict:
        limit = max(1, min(limit, 500))
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT * FROM op_payments WHERE version > :v ORDER BY version LIMIT :limit"),
                    {"v": after_version, "limit": limit},
                )
            ).all()
        items = [_payment_json(r) for r in rows]
        return {
            "items": items,
            "next_after_version": items[-1]["version"] if items else after_version,
            "has_more": len(items) == limit,
        }

    async def complete_payment(
        self, payment_id: str, outcome: str, webhook: str, delay_seconds: int | None = None,
        background: bool = False,
    ) -> dict:
        """Customer finished checkout. Outcome is final; webhook mode controls the notification."""
        if outcome not in ("succeeded", "failed"):
            raise OperatorError(400, "invalid_outcome")
        if webhook not in WEBHOOK_MODES:
            raise OperatorError(400, "invalid_webhook_mode")
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        """
                        UPDATE op_payments
                           SET status = :outcome,
                               version = nextval('op_payment_version_seq'),
                               updated_at = now()
                         WHERE id = :id AND status = 'pending'
                     RETURNING *
                        """
                    ),
                    {"id": payment_id, "outcome": outcome},
                )
            ).first()
            if row is None:
                exists = (
                    await conn.execute(text("SELECT status FROM op_payments WHERE id = :id"), {"id": payment_id})
                ).first()
                if exists is None:
                    raise OperatorError(404, "payment_not_found")
                raise OperatorError(409, "payment_already_final")
        payment = _payment_json(row)
        await self._dispatch(payment, webhook, delay_seconds, background)
        return payment

    # ---------- webhooks ----------

    async def redeliver(self, payment_id: str) -> dict:
        """Send the final-state webhook again right now (simulates a late or retried notification)."""
        payment = await self.get_payment(payment_id)
        if payment["status"] == "pending":
            raise OperatorError(409, "payment_not_final")
        return await self._deliver(payment, "redeliver")

    async def list_deliveries(self, payment_id: str | None = None) -> list[dict]:
        q = "SELECT * FROM op_webhook_deliveries"
        params = {}
        if payment_id:
            q += " WHERE payment_id = :pid"
            params["pid"] = payment_id
        q += " ORDER BY id DESC LIMIT 200"
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text(q), params)).mappings().all()
        return [
            {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()} for r in rows
        ]

    async def _dispatch(self, payment: dict, mode: str, delay_seconds: int | None, background: bool = False) -> None:
        """background=True: answer the API call first and send deliver/duplicate webhooks
        afterwards, like a real operator. Default False keeps the demo deterministic: when
        /complete returns, an immediate webhook has already been processed."""
        if background and mode in ("deliver", "duplicate"):
            self._spawn(self._dispatch(payment, mode, delay_seconds, False))
            return
        if mode == "drop":
            await self._record(payment["id"], mode, "dropped")
            log.info("webhook for %s dropped on purpose", payment["id"])
        elif mode == "delay":
            delay = self.default_delay_seconds if delay_seconds is None else delay_seconds
            delivery_id = await self._record(
                payment["id"], mode, "scheduled", scheduled_for=datetime.now(timezone.utc) + timedelta(seconds=delay)
            )
            # Kept in memory only: if the process restarts the delayed webhook is lost,
            # which is exactly one of the failure modes reconciliation must cover.
            self._spawn(self._deliver_later(payment, delay, delivery_id))
        elif mode == "duplicate":
            await asyncio.gather(self._deliver(payment, mode), self._deliver(payment, mode))
        else:
            await self._deliver(payment, mode)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _deliver_later(self, payment: dict, delay: float, delivery_id: int) -> None:
        await asyncio.sleep(delay)
        await self._deliver(payment, "delay", delivery_id)

    async def _deliver(self, payment: dict, mode: str, delivery_id: int | None = None) -> dict:
        event = {
            "id": new_id("evt"),
            "type": f"payment.{payment['status']}",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "data": {k: payment[k] for k in ("id", "merchant_ref", "amount_cents", "status")},
        }
        body = json.dumps(event).encode()
        headers = {"Content-Type": "application/json", "X-Signature": sign(self.webhook_secret, body)}
        code, error = None, None
        try:
            resp = await self.http.post(self.shop_webhook_url, content=body, headers=headers, timeout=10)
            code = resp.status_code
            status = "delivered" if resp.is_success else "failed"
        except httpx.HTTPError as exc:  # shop down / restarting: notification is lost, no retry
            status, error = "failed", f"{type(exc).__name__}: {exc}"
            log.warning("webhook for %s failed: %s", payment["id"], error)
        if delivery_id is None:
            delivery_id = await self._record(payment["id"], mode, status, response_code=code, error=error)
        else:
            async with self.engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE op_webhook_deliveries SET status=:s, attempted_at=now(), response_code=:c, error=:e "
                        "WHERE id=:id"
                    ),
                    {"s": status, "c": code, "e": error, "id": delivery_id},
                )
        return {"delivery_id": delivery_id, "status": status, "response_code": code, "error": error}

    async def _record(self, payment_id, mode, status, scheduled_for=None, response_code=None, error=None) -> int:
        async with self.engine.begin() as conn:
            return (
                await conn.execute(
                    text(
                        """
                        INSERT INTO op_webhook_deliveries
                            (payment_id, mode, status, scheduled_for, attempted_at, response_code, error)
                        VALUES (:pid, :mode, :status, COALESCE(:sf, now()),
                                CASE WHEN :status IN ('delivered', 'failed') THEN now() END, :code, :err)
                        RETURNING id
                        """
                    ),
                    {"pid": payment_id, "mode": mode, "status": status, "sf": scheduled_for,
                     "code": response_code, "err": error},
                )
            ).scalar_one()

    async def wait_idle(self) -> None:
        """Test helper: wait for scheduled deliveries."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def shutdown(self) -> None:
        for t in list(self._tasks):
            t.cancel()
