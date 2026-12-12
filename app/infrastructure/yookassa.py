"""YooKassa checkout and verification through its authenticated payments API."""

from ipaddress import ip_address, ip_network
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.config import Settings

PAYMENTS_URL = "https://api.yookassa.ru/v3/payments"
WEBHOOK_NETWORKS = tuple(ip_network(value) for value in (
    "185.71.76.0/27", "185.71.77.0/27", "77.75.153.0/25", "77.75.156.11",
    "77.75.156.35", "77.75.154.128/25", "2a02:5180::/32",
))


def webhook_ip_allowed(host: str) -> bool:
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in WEBHOOK_NETWORKS)


class YooKassaError(Exception):
    """The provider did not return a usable payment."""

    def __init__(self, message: str, *, rejected: bool = False) -> None:
        super().__init__(message)
        self.rejected = rejected


class PaymentAmount(BaseModel):
    value: str
    currency: str


class Confirmation(BaseModel):
    confirmation_url: str | None = None


class RemotePayment(BaseModel):
    id: UUID
    status: str
    amount: PaymentAmount
    paid: bool = False
    metadata: dict[str, str] = Field(default_factory=dict)
    confirmation: Confirmation | None = None


class YooKassa:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def create(self, key: str, payload: dict) -> RemotePayment:
        return await self.request("POST", PAYMENTS_URL, headers={"Idempotence-Key": key}, json=payload)

    async def get(self, payment_id: UUID) -> RemotePayment:
        return await self.request("GET", f"{PAYMENTS_URL}/{payment_id}")

    async def request(self, method: str, url: str, **kwargs) -> RemotePayment:
        auth = (self.settings.yookassa_shop_id, self.settings.yookassa_secret_key.get_secret_value())
        if not all(auth):
            raise YooKassaError("ЮKassa не настроена.")
        try:
            async with httpx.AsyncClient(auth=auth, timeout=12) as client:
                response = await client.request(method, url, **kwargs)
                response.raise_for_status()
                return RemotePayment.model_validate_json(response.content)
        except httpx.HTTPStatusError as error:
            if method == "POST" and error.response.status_code in (400, 422):
                raise YooKassaError("ЮKassa отклонила параметры счёта.", rejected=True) from None
            raise YooKassaError("ЮKassa временно недоступна. Повторите попытку позже.") from None
        except (httpx.HTTPError, ValidationError):
            raise YooKassaError("ЮKassa временно недоступна. Повторите попытку позже.") from None
