"""Exercise the YooKassa webhook and checkout HTTP requests with respx."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.http.billing import create_billing_router
from app.application.billing import BillingService
from app.config import Settings
from app.infrastructure.db.models import BillingPayment, Subscription
from app.infrastructure.yookassa import PAYMENTS_URL


class PaymentStore:
    """Small transaction double so webhook tests need no running PostgreSQL."""

    def __init__(self) -> None:
        now = datetime.now(UTC)
        self.order = BillingPayment(
            id=str(uuid4()), user_id=1, kind="credits", offer_code="credits", title="Пакет",
            months=1, amount_kopecks=49000, status="pending", terms={"credits": 500},
        )
        self.subscription = Subscription(
            user_id=1, plan="start", starts_at=now, expires_at=now + timedelta(days=30),
            monthly_ai_replies_left=300, monthly_ai_replies_limit=300, bonus_ai_replies_left=0,
        )

    @asynccontextmanager
    async def begin(self):
        yield self

    async def get(self, model, key, *, with_for_update):
        assert model is BillingPayment and with_for_update
        return self.order if key == self.order.id else None

    async def scalar(self, query):
        assert "FOR UPDATE" in str(query)
        return self.subscription


def fixture():
    store = PaymentStore()
    service = BillingService(Settings(
        _env_file=None, yookassa_shop_id="123", yookassa_secret_key="private",
        yookassa_return_url="https://example.test/dashboard?section=billing",
    ), store)
    api = FastAPI()
    api.include_router(create_billing_router(None, service))
    return store, service, api


@pytest.mark.parametrize("ip", ["127.0.0.1", "203.0.113.9"])
def test_untrusted_webhook_does_not_call_provider(ip):
    store, _, api = fixture()
    with respx.mock(assert_all_called=False) as mock, TestClient(api, client=(ip, 123)) as client:
        route = mock.get(url__regex=r"https://api.yookassa.ru/v3/payments/.*").respond(500)
        response = client.post("/api/v1/billing/webhook/yookassa", json={
            "event": "payment.succeeded", "object": {"id": str(uuid4())},
        }, headers={"X-Forwarded-For": "185.71.76.10"})
        assert response.status_code == 403
        assert not route.called and store.subscription.bonus_ai_replies_left == 0


@pytest.mark.parametrize(
    ("status", "event", "amount", "paid", "expected_status", "credits"),
    [
        ("succeeded", "payment.succeeded", "490.00", True, "succeeded", 500),
        ("succeeded", "payment.succeeded", "490.00", False, "pending", 0),
        ("succeeded", "payment.succeeded", "491.00", True, "pending", 0),
        ("pending", "payment.succeeded", "490.00", False, "pending", 0),
        ("canceled", "payment.canceled", "490.00", False, "canceled", 0),
    ],
)
def test_verified_payment_webhooks_are_idempotent(status, event, amount, paid, expected_status, credits):
    store, _, api = fixture()
    remote_id = str(uuid4())
    data = {"event": event, "object": {"id": remote_id, "status": "succeeded"}}
    with respx.mock as mock, TestClient(api, client=("185.71.76.10", 123)) as client:
        route = mock.get(f"{PAYMENTS_URL}/{remote_id}").respond(200, json={
            "id": remote_id, "status": status, "paid": paid,
            "amount": {"currency": "RUB", "value": amount},
            "metadata": {"m14_payment_id": store.order.id},
        })
        assert client.post("/api/v1/billing/webhook/yookassa", json=data).status_code == 200
        assert client.post("/api/v1/billing/webhook/yookassa", json=data).status_code == 200
        assert route.call_count == 2
        assert store.order.status == expected_status
        assert store.subscription.bonus_ai_replies_left == credits


@pytest.mark.parametrize("use_receipt", [False, True])
def test_provider_checkout_sends_idempotency_key_and_optional_receipt(use_receipt):
    import asyncio

    store, service, _ = fixture()
    service.settings.yookassa_send_receipt = use_receipt
    with respx.mock as mock:
        route = mock.post(PAYMENTS_URL).respond(200, json={
            "id": str(uuid4()), "status": "pending", "amount": {"currency": "RUB", "value": "490.00"},
        })
        payload = service.payload(store.order.id, store.order.title, 49000, "buyer@example.test")
        asyncio.run(service.provider.create(store.order.id, payload))
        request: httpx.Request = route.calls.last.request
        sent = json.loads(request.content)
        assert request.headers["Idempotence-Key"] == store.order.id
        assert request.headers["Authorization"].startswith("Basic ")
        assert ("receipt" in sent) == use_receipt
        if use_receipt:
            assert sent["receipt"]["customer"]["email"] == "buyer@example.test"
