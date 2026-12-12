"""Authenticated billing endpoints and the verified YooKassa webhook."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from app.adapters.http.auth import bearer, invalid_session
from app.application.auth import SessionService
from app.application.billing import BillingError, BillingService, ReceiptEmail, active, allowance, subscription_for
from app.infrastructure.db.models import BillingOffer, BillingPayment
from app.infrastructure.yookassa import YooKassaError, webhook_ip_allowed


class CheckoutInput(BaseModel):
    code: Literal["start", "business", "pro", "credits", "sku"]
    months: Literal[1, 3, 6, 12] = 1
    email: ReceiptEmail | None = None


class OfferView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    kind: str
    title: str
    price_kopecks: int
    shops: int
    sku: int
    scan_minutes: int
    credits: int
    report_hours: int
    report_export: bool
    discount_3: int
    discount_6: int
    discount_12: int


class PaymentView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    status: Literal["pending", "succeeded", "canceled"]
    amount_kopecks: int
    months: int
    created_at: datetime
    confirmation_url: str | None


class BillingView(BaseModel):
    enabled: bool
    receipt_required: bool
    plan: str | None
    status: Literal["active", "expired"]
    subscription_expires_at: datetime | None
    monthly_ai_replies_left: int
    bonus_ai_replies_left: int
    active_sku: int
    scan_minutes: int
    sku_addon_expires_at: datetime | None
    offers: list[OfferView]
    payments: list[PaymentView]


class WebhookObject(BaseModel):
    id: UUID


class PaymentWebhook(BaseModel):
    event: Literal["payment.succeeded", "payment.canceled"]
    object: WebhookObject


def create_billing_router(auth: SessionService, service: BillingService) -> APIRouter:
    router = APIRouter(prefix="/api/v1/billing", tags=["billing"])

    async def owner(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> int:
        account = await auth.current_account(credentials.credentials) if credentials else None
        if account is None:
            raise invalid_session()
        return account.id

    Owner = Annotated[int, Depends(owner)]

    @router.get("")
    async def billing(user_id: Owner, response: Response) -> BillingView:
        response.headers["Cache-Control"] = "no-store"
        now = datetime.now(UTC)
        async with service.sessions() as db:
            offers = await service.offers(db)
            subscription = await subscription_for(db, user_id)
            plan = await db.get(BillingOffer, subscription.plan) if subscription else None
            payments = await db.scalars(select(BillingPayment).where(
                BillingPayment.user_id == user_id,
            ).order_by(BillingPayment.created_at.desc(), BillingPayment.id.desc()).limit(100))
            rows = [
                PaymentView.model_validate(payment).model_copy(update={
                    "confirmation_url": payment.confirmation_url if payment.status == "pending" else None,
                })
                for payment in payments
            ]
        is_active = active(subscription, now)
        monthly_left = allowance(subscription, now, service.settings)[1] if is_active and subscription else 0
        addon_until = subscription.sku_addon_expires_at if subscription else None
        extra_sku = subscription.sku_addon_slots if subscription and addon_until and addon_until > now else 0
        return BillingView(
            enabled=service.enabled, receipt_required=service.settings.yookassa_send_receipt,
            plan=subscription.plan if subscription else None, status="active" if is_active else "expired",
            subscription_expires_at=subscription.expires_at if subscription else None,
            monthly_ai_replies_left=monthly_left,
            bonus_ai_replies_left=subscription.bonus_ai_replies_left if subscription else 0,
            active_sku=((plan.sku if plan else 0) + extra_sku) if is_active else 0,
            scan_minutes=plan.scan_minutes if plan and is_active else 0,
            sku_addon_expires_at=addon_until, offers=[OfferView.model_validate(offer) for offer in offers],
            payments=rows,
        )

    @router.post("/checkout")
    async def checkout(data: CheckoutInput, user_id: Owner, response: Response) -> PaymentView:
        response.headers["Cache-Control"] = "no-store"
        try:
            payment = await service.checkout(user_id, data.code, data.months, data.email)
        except BillingError as error:
            raise HTTPException(error.status, str(error)) from None
        return PaymentView.model_validate(payment)

    @router.post("/webhook/yookassa", status_code=200)
    async def webhook(data: PaymentWebhook, request: Request) -> Response:
        if request.client is None or not webhook_ip_allowed(request.client.host):
            raise HTTPException(403, "Источник уведомления не разрешён.")
        try:
            payment = await service.provider.get(data.object.id)
            if payment.id == data.object.id and f"payment.{payment.status}" == data.event:
                await service.apply_remote(payment)
        except (YooKassaError, BillingError) as error:
            raise HTTPException(503, str(error)) from None
        return Response(status_code=200)

    return router
