"""A reconciliation run that lasts longer than idle_in_transaction_session_timeout must
keep its advisory lock and finish cleanly (found under the 5000-operation load run:
"scheduled reconciliation failed: connection is closed")."""

import asyncio

import httpx

from app.config import Settings
from app.main import create_app
from app.seed import reset_and_seed
from tests.conftest import TEST_DATABASE_URL


async def test_long_reconciliation_keeps_lock_and_succeeds():
    settings = Settings(database_url=TEST_DATABASE_URL, shop_base_url="http://shop.test",
                        operator_base_url="http://shop.test/mock/operator", reconcile_interval_seconds=0,
                        seed_demo_data=False, db_idle_in_transaction_timeout_ms=300)
    holder = {}

    async def asgi(scope, receive, send):
        await holder["app"](scope, receive, send)

    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url="http://shop.test")
    app = create_app(settings, http_client=http)
    holder["app"] = app
    async with app.router.lifespan_context(app):
        await reset_and_seed(app)
        client = app.state.operator_client
        real = client.list_payments

        async def slow_list(*a, **kw):  # the operator answers slowly, as under heavy load
            await asyncio.sleep(1.0)
            return await real(*a, **kw)

        client.list_payments = slow_list
        run = await app.state.reconciler.run("manual")
        assert run["status"] == "ok"
        # The lock was released: a second run can start and finish.
        client.list_payments = real
        assert (await asyncio.wait_for(app.state.reconciler.run("manual"), 10))["status"] == "ok"
    await http.aclose()
