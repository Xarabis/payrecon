import os

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.seed import reset_and_seed

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/payrecon_test"
)


@pytest.fixture
async def app():
    """App wired to the test database. Operator->shop webhooks and shop->operator API
    calls go over real HTTP semantics, routed in-process through ASGITransport."""
    settings = Settings(
        database_url=TEST_DATABASE_URL,
        shop_base_url="http://shop.test",
        operator_base_url="http://shop.test/mock/operator",
        reconcile_interval_seconds=0,
        seed_demo_data=False,
        webhook_delay_seconds=1,
    )
    holder = {}

    async def asgi(scope, receive, send):
        await holder["app"](scope, receive, send)

    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url="http://shop.test")
    application = create_app(settings, http_client=http)
    holder["app"] = application
    async with application.router.lifespan_context(application):
        await reset_and_seed(application)  # cust_1: $100, two unpaid $80 orders
        yield application
    await http.aclose()


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://shop.test") as c:
        yield c
