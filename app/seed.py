from fastapi import FastAPI
from sqlalchemy import text

DEMO_CUSTOMER = "cust_1"
DEMO_ORDERS = [
    ("ord_headphones", "Наушники", 80_00),
    ("ord_keyboard", "Клавиатура", 80_00),
    ("ord_book", "Книга", 25_00),
    ("ord_coffee", "Кофе", 5_00),
]


async def seed_if_empty(app: FastAPI) -> None:
    shop = app.state.shop
    await shop.ensure_customer(DEMO_CUSTOMER)
    if not await shop.list_orders(DEMO_CUSTOMER):
        for oid, title, amount in DEMO_ORDERS:
            await shop.create_order(DEMO_CUSTOMER, title, amount, order_id=oid)


async def reset_and_seed(app: FastAPI, initial_balance_cents: int = 100_00) -> None:
    async with app.state.engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE ledger_entries, payment_requests, webhook_events, reconciliation_runs, orders, topups, customers, "
                "op_webhook_deliveries, op_payments RESTART IDENTITY CASCADE"
            )
        )
        await conn.execute(text("UPDATE reconciliation_cursor SET cursor = 0"))
    await seed_if_empty(app)
    if initial_balance_cents:
        await fund_customer(app, DEMO_CUSTOMER, initial_balance_cents)


async def fund_customer(app: FastAPI, customer_id: str, amount_cents: int) -> None:
    """Credit a customer through the real flow (operator payment + signed webhook), so
    the ledger explains where the money came from."""
    shop, operator = app.state.shop, app.state.operator
    topup, _ = await shop.create_topup(customer_id, amount_cents)
    payment = await operator.create_payment(topup["id"], amount_cents)
    await shop.attach_operator_payment(topup["id"], payment["id"])
    await operator.complete_payment(payment["id"], "succeeded", "deliver")
