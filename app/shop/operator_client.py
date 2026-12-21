import httpx


class OperatorClient:
    """The shop's view of the payment operator: plain HTTP, no shared database."""

    def __init__(self, http: httpx.AsyncClient, base_url: str):
        self.http = http
        self.base_url = base_url.rstrip("/")

    async def create_payment(self, merchant_ref: str, amount_cents: int) -> dict:
        r = await self.http.post(
            f"{self.base_url}/payments", json={"merchant_ref": merchant_ref, "amount_cents": amount_cents}, timeout=10
        )
        r.raise_for_status()
        return r.json()

    async def get_payment(self, payment_id: str) -> dict | None:
        r = await self.http.get(f"{self.base_url}/payments/{payment_id}", timeout=10)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    async def list_payments(self, after_version: int, limit: int) -> dict:
        r = await self.http.get(
            f"{self.base_url}/payments", params={"after_version": after_version, "limit": limit}, timeout=30
        )
        r.raise_for_status()
        return r.json()
