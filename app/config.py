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
    reconcile_interval_seconds: int = 60
    # Page size when pulling operations from the operator.
    reconcile_page_size: int = 100
    # Default delay for webhook mode "delay".
    webhook_delay_seconds: int = 30
    seed_demo_data: bool = True
    db_pool_size: int = 20


settings = Settings()
