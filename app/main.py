import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, settings as default_settings
from app.db import apply_schema, make_engine
from app.mock_operator import api as operator_api
from app.mock_operator.service import MockOperator
from app.seed import seed_if_empty
from app.shop import api as shop_api
from app.shop.demo_jobs import JobRegistry
from app.shop.operator_client import OperatorClient
from app.shop.optest import OpTestManager
from app.shop.reconcile import Reconciler
from app.shop.service import Shop

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def create_app(settings: Settings = default_settings, http_client: httpx.AsyncClient | None = None) -> FastAPI:
    """`http_client` is injectable so tests can route operator<->shop HTTP in-process."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = make_engine(settings.database_url, settings.db_pool_size, settings.db_idle_in_transaction_timeout_ms)
        await apply_schema(engine)
        http = http_client or httpx.AsyncClient()
        app.state.settings = settings
        app.state.http = http
        app.state.http_injected = http_client is not None
        app.state.engine = engine
        app.state.shop = Shop(engine)
        app.state.operator = MockOperator(
            engine, http,
            shop_webhook_url=f"{settings.shop_base_url.rstrip('/')}/api/webhooks/operator",
            webhook_secret=settings.webhook_secret,
            public_base_url="/mock/operator",
            default_delay_seconds=settings.webhook_delay_seconds,
        )
        app.state.operator_client = OperatorClient(http, settings.operator_base_url)
        app.state.demo_jobs = JobRegistry()
        app.state.optest = OpTestManager(app)
        app.state.reconciler = Reconciler(app.state.shop, app.state.operator_client, settings.reconcile_page_size)
        if settings.seed_demo_data:
            await seed_if_empty(app)
        loop_task = None
        if settings.reconcile_interval_seconds > 0:
            app.state.reconciler.interval_seconds = settings.reconcile_interval_seconds
            loop_task = asyncio.create_task(app.state.reconciler.loop(settings.reconcile_interval_seconds))
        try:
            yield
        finally:
            if loop_task:
                loop_task.cancel()
            app.state.demo_jobs.cancel_all()
            app.state.optest.cancel_all()
            await app.state.operator.shutdown()
            if http_client is None:
                await http.aclose()
            await engine.dispose()

    app = FastAPI(title="payrecon", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc: RequestValidationError):
        return JSONResponse({"error": "validation_error", "detail": jsonable_encoder(exc.errors())}, status_code=422)
    app.include_router(shop_api.router)
    app.include_router(operator_api.router)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    if WEB_DIR.is_dir():
        app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app


app = create_app()
