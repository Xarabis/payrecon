"""Shop domain: balances, top-ups, orders, ledger.

Money invariants and how they are enforced (all in Postgres, so they hold with any
number of app instances):

* A top-up hits the balance at most once: the credit is a conditional
  `UPDATE topups ... WHERE credited = false` in the same transaction as the balance
  change and the ledger row; `UNIQUE (kind, ref_id)` on the ledger is the backstop.
* The balance never goes negative: the debit is
  `UPDATE customers SET balance = balance - X WHERE balance >= X`, which Postgres
  re-evaluates after waiting for the row lock; `CHECK (balance >= 0)` is the backstop.
* balance == sum(ledger) per customer (checked by `check_invariants`).
"""

import json
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.ids import new_id

log = logging.getLogger("shop")


class ShopError(Exception):
    def __init__(self, status: int, code: str, **extra):
        super().__init__(code)
        self.status = status
        self.code = code
        self.extra = extra


def _iso(v):
    return v.isoformat() if v is not None else None


def topup_json(r) -> dict:
    return {
        "id": r.id,
        "customer_id": r.customer_id,
        "amount_cents": r.amount_cents,
        "status": r.status,
        "operator_payment_id": r.operator_payment_id,
        "credited": r.credited,
        "credited_via": r.credited_via,
        "failure_reason": r.failure_reason,
        "order_id": r.order_id,
        "idempotency_key": r.idempotency_key,
        "created_at": _iso(r.created_at),
        "credited_at": _iso(r.credited_at),
    }


def order_json(r) -> dict:
    return {
        "id": r.id,
        "customer_id": r.customer_id,
        "title": r.title,
        "amount_cents": r.amount_cents,
        "status": r.status,
        "created_at": _iso(r.created_at),
        "paid_at": _iso(r.paid_at),
    }


class Shop:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine
        # In-process callbacks (topup_id, credited_via, credited_at) called right after a
        # credit commits. The operations test uses it instead of waiting for its DB poll.
        self.credit_listeners: set = set()

    # ---------- customers ----------

    async def ensure_customer(self, customer_id: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO customers (id) VALUES (:id) ON CONFLICT DO NOTHING"), {"id": customer_id}
            )

    async def get_customer(self, customer_id: str) -> dict:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(text("SELECT * FROM customers WHERE id = :id"), {"id": customer_id})
            ).first()
        if row is None:
            raise ShopError(404, "customer_not_found")
        return {"id": row.id, "balance_cents": row.balance_cents}

    # ---------- top-ups ----------

    async def create_topup(
        self, customer_id: str, amount_cents: int, *, idempotency_key: str | None = None, order_id: str | None = None
    ) -> tuple[dict, bool]:
        """Create a pending top-up. Returns (topup, created).

        With an idempotency key, a retry of the same attempt (double click, network
        retry, page reload) returns the existing top-up instead of creating a second
        one; the unique index makes this hold under concurrent retries too.
        """
        if amount_cents <= 0 or amount_cents > 10_000_00:
            raise ShopError(400, "invalid_amount")
        if idempotency_key is not None and not (1 <= len(idempotency_key) <= 200):
            raise ShopError(400, "invalid_idempotency_key")
        await self.get_customer(customer_id)
        async with self.engine.begin() as conn:
            if order_id is not None:
                owned = (
                    await conn.execute(
                        text("SELECT 1 FROM orders WHERE id = :o AND customer_id = :c"), {"o": order_id, "c": customer_id}
                    )
                ).first()
                if owned is None:  # unknown, or someone else's: same answer, nothing leaks
                    raise ShopError(422, "order_not_found")
            row = (
                await conn.execute(
                    text(
                        """
                        INSERT INTO topups (id, customer_id, amount_cents, status, idempotency_key, order_id)
                        VALUES (:id, :c, :a, 'pending', :k, :o)
                        ON CONFLICT (customer_id, idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
                        RETURNING *
                        """
                    ),
                    {"id": new_id("top"), "c": customer_id, "a": amount_cents, "k": idempotency_key, "o": order_id},
                )
            ).first()
            if row is not None:
                return topup_json(row), True
            row = (
                await conn.execute(
                    text("SELECT * FROM topups WHERE customer_id = :c AND idempotency_key = :k"),
                    {"c": customer_id, "k": idempotency_key},
                )
            ).one()
        if row.amount_cents != amount_cents or (order_id is not None and row.order_id != order_id):
            raise ShopError(422, "idempotency_key_reused", topup_id=row.id)
        return topup_json(row), False

    async def attach_operator_payment(self, topup_id: str, operator_payment_id: str) -> dict:
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "UPDATE topups SET operator_payment_id = :op, updated_at = now() "
                        "WHERE id = :id AND (operator_payment_id IS NULL OR operator_payment_id = :op) RETURNING *"
                    ),
                    {"id": topup_id, "op": operator_payment_id},
                )
            ).one()
        return topup_json(row)

    async def get_topup(self, topup_id: str) -> dict:
        async with self.engine.connect() as conn:
            row = (await conn.execute(text("SELECT * FROM topups WHERE id = :id"), {"id": topup_id})).first()
        if row is None:
            raise ShopError(404, "topup_not_found")
        return topup_json(row)

    async def list_topups(self, customer_id: str, limit: int = 100) -> list[dict]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT * FROM topups WHERE customer_id = :c ORDER BY created_at DESC LIMIT :l"),
                    {"c": customer_id, "l": limit},
                )
            ).all()
        return [topup_json(r) for r in rows]

    async def apply_operator_status(
        self, *, topup_id: str, operator_payment_id: str, amount_cents: int, status: str, source: str
    ) -> str:
        """Apply the operator's final status for a payment. Idempotent and safe under concurrency.

        Used by both the webhook handler and reconciliation. Returns one of:
        credited | already_credited | marked_failed | already_failed | still_pending |
        unknown_topup | mismatch
        """
        async with self.engine.begin() as conn:
            topup = (
                await conn.execute(text("SELECT * FROM topups WHERE id = :id"), {"id": topup_id})
            ).first()
            if topup is None:
                return "unknown_topup"
            if topup.amount_cents != amount_cents or (
                topup.operator_payment_id is not None and topup.operator_payment_id != operator_payment_id
            ):
                log.error(
                    "operator data mismatch for %s: ours=(%s,%s) theirs=(%s,%s)",
                    topup_id, topup.operator_payment_id, topup.amount_cents, operator_payment_id, amount_cents,
                )
                return "mismatch"
            if status == "pending":
                return "still_pending"
            if status == "failed":
                res = await conn.execute(
                    text(
                        "UPDATE topups SET status = 'failed', operator_payment_id = :op, "
                        "failure_reason = 'declined_by_operator', updated_at = now() "
                        "WHERE id = :id AND status = 'pending'"
                    ),
                    {"id": topup_id, "op": operator_payment_id},
                )
                return "marked_failed" if res.rowcount else "already_failed"
            if status != "succeeded":
                return "mismatch"
            info: dict = {}
            result = await self._credit(conn, topup_id, operator_payment_id, source, info)
        if result == "credited":  # committed by now
            self._notify_credit(topup_id, source, info["credited_at"])
        return result

    def _notify_credit(self, topup_id: str, source: str, credited_at: str) -> None:
        for cb in list(self.credit_listeners):
            try:
                cb(topup_id, source, credited_at)
            except Exception:  # a listener must never break crediting
                log.exception("credit listener failed for %s", topup_id)

    async def _credit(self, conn: AsyncConnection, topup_id: str, operator_payment_id: str, source: str,
                      info: dict | None = None) -> str:
        # The WHERE clause is the idempotency gate: under concurrent delivery (webhook +
        # reconciliation, duplicate webhooks) the second transaction blocks on the row
        # lock, re-checks `credited = false` after the first commits and updates nothing.
        # A top-up we had marked failed is still credited if the operator says it
        # succeeded: the operator's money movement is the source of truth.
        row = (
            await conn.execute(
                text(
                    """
                    UPDATE topups
                       SET status = 'succeeded', credited = true, credited_via = :src,
                           credited_at = now(), updated_at = now(), operator_payment_id = :op,
                           failure_reason = NULL
                     WHERE id = :id AND credited = false
                 RETURNING customer_id, amount_cents, credited_at
                    """
                ),
                {"id": topup_id, "src": source, "op": operator_payment_id},
            )
        ).first()
        if row is None:
            return "already_credited"
        balance = (
            await conn.execute(
                text(
                    "UPDATE customers SET balance_cents = balance_cents + :a WHERE id = :c RETURNING balance_cents"
                ),
                {"a": row.amount_cents, "c": row.customer_id},
            )
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO ledger_entries (customer_id, kind, amount_cents, balance_after_cents, ref_id, source) "
                "VALUES (:c, 'topup', :a, :b, :ref, :src)"
            ),
            {"c": row.customer_id, "a": row.amount_cents, "b": balance, "ref": topup_id, "src": source},
        )
        log.info("credited %s (%s cents) via %s", topup_id, row.amount_cents, source)
        if info is not None:
            info["credited_at"] = _iso(row.credited_at)
        return "credited"

    async def mark_topup_failed(self, topup_id: str, reason: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE topups SET status='failed', failure_reason=:r, updated_at=now() "
                    "WHERE id=:id AND status='pending'"
                ),
                {"id": topup_id, "r": reason},
            )

    # ---------- orders ----------

    async def create_order(self, customer_id: str, title: str, amount_cents: int, order_id: str | None = None) -> dict:
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "INSERT INTO orders (id, customer_id, title, amount_cents, status) "
                        "VALUES (:id, :c, :t, :a, 'unpaid') RETURNING *"
                    ),
                    {"id": order_id or new_id("ord"), "c": customer_id, "t": title, "a": amount_cents},
                )
            ).one()
        return order_json(row)

    async def list_orders(self, customer_id: str) -> list[dict]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT * FROM orders WHERE customer_id = :c ORDER BY created_at, id"), {"c": customer_id}
                )
            ).all()
        return [order_json(r) for r in rows]

    async def pay_order(self, order_id: str, customer_id: str, idempotency_key: str | None = None) -> dict:
        """Pay an order from the internal balance, atomically.

        Both statements run in one transaction. Two concurrent payments for different
        orders contend on the customer row: the second waits for the first to commit,
        re-evaluates `balance_cents >= amount` against the new balance and fails, which
        rolls back its order update too.
        """
        # One connection for the whole operation. The error paths read the current state
        # on the same connection: taking a second pool connection while holding this one
        # deadlocks the pool under load (every request holds one and waits for another);
        # tests/test_load.py::test_200_parallel_payments_no_overdraft caught exactly that.
        # Leaving the `connect()` block without commit rolls back.
        async with self.engine.connect() as conn:
            if idempotency_key is not None:
                # Claim the key first. A concurrent request with the same key blocks here
                # until the first one commits (then we replay its stored response) or rolls
                # back (then we proceed). The row is only kept if the payment commits.
                claimed = (
                    await conn.execute(
                        text(
                            "INSERT INTO payment_requests (customer_id, idempotency_key, order_id, response) "
                            "VALUES (:c, :k, :o, '{}'::jsonb) ON CONFLICT DO NOTHING RETURNING 1"
                        ),
                        {"c": customer_id, "k": idempotency_key, "o": order_id},
                    )
                ).first()
                if claimed is None:
                    prev = (
                        await conn.execute(
                            text(
                                "SELECT order_id, response FROM payment_requests "
                                "WHERE customer_id = :c AND idempotency_key = :k"
                            ),
                            {"c": customer_id, "k": idempotency_key},
                        )
                    ).one()
                    await conn.rollback()
                    if prev.order_id != order_id:
                        raise ShopError(422, "idempotency_key_reused")
                    return {**prev.response, "replayed": True}
            order = (
                await conn.execute(
                    text(
                        "UPDATE orders SET status = 'paid', paid_at = now() "
                        "WHERE id = :o AND customer_id = :c AND status = 'unpaid' RETURNING *"
                    ),
                    {"o": order_id, "c": customer_id},
                )
            ).first()
            if order is None:
                existing = (
                    await conn.execute(
                        text("SELECT status FROM orders WHERE id = :o AND customer_id = :c"),
                        {"o": order_id, "c": customer_id},
                    )
                ).first()
                await conn.rollback()
                if existing is None:
                    raise ShopError(404, "order_not_found")
                raise ShopError(409, "already_paid")
            balance = (
                await conn.execute(
                    text(
                        "UPDATE customers SET balance_cents = balance_cents - :a "
                        "WHERE id = :c AND balance_cents >= :a RETURNING balance_cents"
                    ),
                    {"a": order.amount_cents, "c": customer_id},
                )
            ).scalar_one_or_none()
            if balance is None:
                await conn.rollback()  # also un-marks the order
                current = (
                    await conn.execute(text("SELECT balance_cents FROM customers WHERE id = :c"), {"c": customer_id})
                ).scalar_one()
                await conn.rollback()
                raise ShopError(409, "insufficient_funds", balance_cents=current, required_cents=order.amount_cents)
            await conn.execute(
                text(
                    "INSERT INTO ledger_entries (customer_id, kind, amount_cents, balance_after_cents, ref_id, source) "
                    "VALUES (:c, 'order_payment', :a, :b, :ref, 'order')"
                ),
                {"c": customer_id, "a": -order.amount_cents, "b": balance, "ref": order_id},
            )
            result = {"order": order_json(order), "balance_cents": balance}
            if idempotency_key is not None:
                await conn.execute(
                    text(
                        "UPDATE payment_requests SET response = CAST(:r AS jsonb) "
                        "WHERE customer_id = :c AND idempotency_key = :k"
                    ),
                    {"r": json.dumps(result), "c": customer_id, "k": idempotency_key},
                )
            await conn.commit()
        log.info("order %s paid by %s, balance now %s", order_id, customer_id, balance)
        return {**result, "replayed": False}

    # ---------- history & checks ----------

    async def ledger(self, customer_id: str, limit: int = 200) -> list[dict]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT * FROM ledger_entries WHERE customer_id = :c ORDER BY id DESC LIMIT :l"),
                    {"c": customer_id, "l": limit},
                )
            ).all()
        return [
            {
                "id": r.id,
                "created_at": _iso(r.created_at),
                "kind": r.kind,
                "amount_cents": r.amount_cents,
                "balance_after_cents": r.balance_after_cents,
                "ref_id": r.ref_id,
                "source": r.source,
            }
            for r in rows
        ]

    async def check_invariants(self) -> dict:
        """Cheap consistency audit; returns the list of violations (empty when healthy)."""
        async with self.engine.connect() as conn:
            drift = (
                await conn.execute(
                    text(
                        """
                        SELECT c.id, c.balance_cents, COALESCE(SUM(l.amount_cents), 0) AS ledger_sum
                          FROM customers c LEFT JOIN ledger_entries l ON l.customer_id = c.id
                         GROUP BY c.id HAVING c.balance_cents <> COALESCE(SUM(l.amount_cents), 0)
                        """
                    )
                )
            ).all()
            uncredited_ledger = (
                await conn.execute(
                    text(
                        """
                        SELECT t.id FROM topups t
                         WHERE t.credited <> EXISTS (
                               SELECT 1 FROM ledger_entries l WHERE l.kind = 'topup' AND l.ref_id = t.id)
                        """
                    )
                )
            ).scalars().all()
            paid_mismatch = (
                await conn.execute(
                    text(
                        """
                        SELECT o.id FROM orders o
                         WHERE (o.status = 'paid') <> EXISTS (
                               SELECT 1 FROM ledger_entries l WHERE l.kind = 'order_payment' AND l.ref_id = o.id)
                        """
                    )
                )
            ).scalars().all()
        violations = (
            [{"type": "balance_ne_ledger", "customer_id": r.id, "balance": r.balance_cents, "ledger": r.ledger_sum}
             for r in drift]
            + [{"type": "topup_ledger_mismatch", "topup_id": t} for t in uncredited_ledger]
            + [{"type": "order_ledger_mismatch", "order_id": o} for o in paid_mismatch]
        )
        return {"ok": not violations, "violations": violations}
