from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/payrecon"
    # Where the shop's API is reachable (the mock operator sends webhooks here).
    shop_base_url: str = "http://127.0.0.1:8000"
    # Where the operator's API is reachable (the shop creates payments and reconciles here).
    operator_base_url: str = "http://127.0.0.1:8000/mock/operator"
    # Shared secret for webhook signatures (HMAC-SHA256 of the raw body).
    webhook_secret: str = "whsec_demo_secret"
    # Background reconciliation period; 0 disables the scheduler.
    reconcile_interval_seconds: int = 15
    # Page size when pulling operations from the operator.
    reconcile_page_size: int = 100
    # Default delay for webhook mode "delay".
    webhook_delay_seconds: int = 30
    seed_demo_data: bool = True
    # Allow X-Fault-Inject on /pay for operations-test customers (cust_op_...) only.
    allow_fault_injection: bool = True
    db_pool_size: int = 20
    # Postgres kills sessions idle inside a transaction for longer than this (ms), so a
    # request that dies mid-transaction cannot hold row locks forever.
    db_idle_in_transaction_timeout_ms: int = 30_000


settings = Settings()
