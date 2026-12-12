"""Subscription terms, credit balances and atomic payment application."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import StringConstraints
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.infrastructure.db.models import BillingOffer, BillingPayment, Subscription, User
from app.infrastructure.yookassa import RemotePayment, YooKassa, YooKassaError

MONTH = timedelta(days=30)
TERMS = (1, 3, 6, 12)
ReceiptEmail = Annotated[str, StringConstraints(
    strip_whitespace=True, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$",
)]


class BillingError(Exception):
    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def active(subscription: Subscription | None, now: datetime) -> bool:
    return subscription is not None and subscription.starts_at <= now < subscription.expires_at


def allowance(subscription: Subscription, now: datetime, settings: Settings) -> tuple[int, int]:
    """Project the 30-day allowance without mutating a subscription on reads."""
    limit = subscription.monthly_ai_replies_limit
    if limit is None:
        limit = settings.review_trial_limit if subscription.plan == "trial" else settings.review_paid_limit
        used = subscription.ai_used if subscription.ai_period == now.date().replace(day=1) else 0
        return limit, max(0, limit - used)
    if subscription.next_credit_at is not None and now >= subscription.next_credit_at:
        return limit, limit
    return limit, subscription.monthly_ai_replies_left or 0


def consume_credit(subscription: Subscription, now: datetime, settings: Settings) -> None:
    """Consume one credit under the caller's subscription row lock."""
    limit, left = allowance(subscription, now, settings)
    if subscription.next_credit_at is not None and now >= subscription.next_credit_at:
        elapsed = (now - subscription.next_credit_at) // MONTH + 1
        subscription.next_credit_at += elapsed * MONTH
    if subscription.monthly_ai_replies_limit is None:
        subscription.monthly_ai_replies_limit = limit
        if subscription.plan != "trial":
            subscription.next_credit_at = subscription.starts_at + ((now - subscription.starts_at) // MONTH + 1) * MONTH
    subscription.monthly_ai_replies_left = left
    if left:
        subscription.monthly_ai_replies_left -= 1
    else:
        subscription.bonus_ai_replies_left -= 1


async def subscription_for(db: AsyncSession, user_id: int, *, lock: bool = False) -> Subscription | None:
    query = select(Subscription).where(Subscription.user_id == user_id)
    return await db.scalar(query.with_for_update() if lock else query)


def rubles(kopecks: int) -> str:
    return f"{Decimal(kopecks) / 100:.2f}"


def discounted_price(offer: BillingOffer, months: int) -> int:
    discount = getattr(offer, f"discount_{months}", 0)
    return max(100, offer.price_kopecks * months * (100 - discount) // 100)


def quote(offer: BillingOffer, months: int, subscription: Subscription | None, now: datetime) -> tuple[int, dict]:
    price = discounted_price(offer, months)
    terms = {"credits": offer.credits, "sku": offer.sku, "base_month_kopecks": offer.price_kopecks,
             "paid_month_kopecks": price // months, "upgrade": False, "discount_kopecks": 0}
    if offer.kind == "plan" and subscription and active(subscription, now) and subscription.plan != offer.code:
        old_month = subscription.paid_month_kopecks
        if old_month and offer.price_kopecks <= old_month:
            raise BillingError("Перейти на более дешёвый тариф можно после окончания текущей подписки.")
        remaining = Decimal(str((subscription.expires_at - now).total_seconds()))
        credit = int(remaining * old_month / int(MONTH.total_seconds()))
        credit = min(max(0, price - 100), credit)
        terms.update(upgrade=True, discount_kopecks=credit)
        price -= credit
    return price, terms


def grant(subscription: Subscription, payment: BillingPayment, now: datetime, settings: Settings) -> None:
    terms = payment.terms
    if payment.kind == "credits":
        subscription.bonus_ai_replies_left += terms["credits"]
    elif payment.kind == "sku":
        expiry = subscription.sku_addon_expires_at
        if expiry is None or expiry <= now:
            subscription.sku_addon_slots = terms["sku"]
        subscription.sku_addon_expires_at = max(now, expiry or now) + MONTH
    else:
        renewing = active(subscription, now) and subscription.plan == payment.offer_code
        old_expiry = subscription.expires_at
        if renewing:
            _, monthly_left = allowance(subscription, now, settings)
            subscription.monthly_ai_replies_left = monthly_left
            if subscription.next_credit_at is None:
                subscription.next_credit_at = old_expiry
            elif subscription.next_credit_at <= now:
                subscription.next_credit_at += ((now - subscription.next_credit_at) // MONTH + 1) * MONTH
            days_left = Decimal(str((old_expiry - now).total_seconds())) / int(MONTH.total_seconds())
            amount_left = days_left * subscription.paid_month_kopecks
            subscription.paid_month_kopecks = int(
                (amount_left + terms["paid_month_kopecks"] * payment.months) / (days_left + payment.months)
            )
        else:
            subscription.starts_at = now
            subscription.monthly_ai_replies_left = terms["credits"]
            subscription.next_credit_at = now + MONTH
            subscription.paid_month_kopecks = terms["paid_month_kopecks"]
        subscription.expires_at = (old_expiry if renewing else now) + MONTH * payment.months
        subscription.plan = payment.offer_code
        subscription.monthly_ai_replies_limit = terms["credits"]
        subscription.expired_at = subscription.expiry_notified_at = None


class BillingService:
    def __init__(self, settings: Settings, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.settings = settings
        self.sessions = sessions
        self.provider = YooKassa(settings)

    @property
    def enabled(self) -> bool:
        return bool(
            self.settings.yookassa_shop_id and self.settings.yookassa_secret_key.get_secret_value()
            and https_url(self.settings.yookassa_return_url)
        )

    async def offers(self, db: AsyncSession) -> list[BillingOffer]:
        return list(await db.scalars(
            select(BillingOffer).where(BillingOffer.enabled.is_(True)).order_by(
                BillingOffer.kind, BillingOffer.price_kopecks
            )
        ))

    def payload(self, payment_id: str, title: str, price: int, email: str | None) -> dict:
        amount = {"value": rubles(price), "currency": "RUB"}
        result = {
            "amount": amount, "capture": True, "description": title,
            "confirmation": {"type": "redirect", "return_url": self.settings.yookassa_return_url},
            "metadata": {"m14_payment_id": payment_id},
        }
        if self.settings.yookassa_send_receipt:
            if email is None:
                raise BillingError("Укажите электронную почту для чека.", 422)
            result["receipt"] = {
                "customer": {"email": email},
                "items": [{
                    "description": title, "quantity": "1.00", "amount": amount,
                    "vat_code": self.settings.yookassa_vat_code, "payment_mode": "full_payment",
                    "payment_subject": "service",
                }],
            }
        return result

    async def checkout(self, user_id: int, code: str, months: int, email: str | None = None) -> BillingPayment:
        if not self.enabled:
            raise BillingError("Оплата пока не настроена.", 503)
        async with self.sessions.begin() as db:
            await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
            offer = await db.get(BillingOffer, code)
            if offer is None or not offer.enabled:
                raise BillingError("Предложение недоступно.", 404)
            if months not in (TERMS if offer.kind == "plan" else (1,)):
                raise BillingError("Недопустимый срок оплаты.", 422)
            payment = await db.scalar(select(BillingPayment).where(
                BillingPayment.user_id == user_id,
                BillingPayment.kind == offer.kind,
                BillingPayment.status == "pending",
            ))
            if payment is not None:
                if (payment.offer_code, payment.months) != (code, months):
                    raise BillingError("У вас уже есть ожидающий оплаты счёт. Откройте его в истории платежей.")
                if payment.confirmation_url is not None:
                    return payment
                if datetime.now(UTC) - payment.created_at >= timedelta(hours=24):
                    raise BillingError("Счёт проверяется. Обратитесь в поддержку, если статус не обновится.")
            else:
                subscription = await subscription_for(db, user_id, lock=True)
                price, terms = quote(offer, months, subscription, datetime.now(UTC))
                payment_id = str(uuid4())
                title = f"{offer.title} · {months} мес." if offer.kind == "plan" else offer.title
                terms["request"] = self.payload(payment_id, title, price, email)
                payment = BillingPayment(
                    id=payment_id, user_id=user_id, kind=offer.kind, offer_code=code, title=title,
                    months=months, amount_kopecks=price, terms=terms,
                )
                db.add(payment)
        try:
            remote = await self.provider.create(payment.id, payment.terms["request"])
        except YooKassaError as error:
            if error.rejected:
                async with self.sessions.begin() as db:
                    await db.execute(update(BillingPayment).where(
                        BillingPayment.id == payment.id, BillingPayment.status == "pending",
                        BillingPayment.yookassa_payment_id.is_(None),
                    ).values(
                        status="canceled", completed_at=datetime.now(UTC),
                        terms={key: value for key, value in payment.terms.items() if key != "request"},
                    ))
            raise BillingError(str(error), 503) from None
        updated = await self.apply_remote(remote, expected_id=payment.id)
        if updated is None:
            raise BillingError("ЮKassa вернула неожиданные параметры платежа.", 502)
        return updated

    async def apply_remote(self, remote: RemotePayment, *, expected_id: str | None = None) -> BillingPayment | None:
        """Verify the order and apply entitlements once while holding the payment and subscription locks."""
        try:
            order_id = str(UUID(remote.metadata["m14_payment_id"]))
        except (ValueError, KeyError):
            return None
        if expected_id is not None and order_id != expected_id:
            return None
        async with self.sessions.begin() as db:
            payment = await db.get(BillingPayment, order_id, with_for_update=True)
            if payment is None or payment.yookassa_payment_id not in (None, str(remote.id)):
                return None
            if remote.amount.currency != "RUB" or remote.amount.value != rubles(payment.amount_kopecks):
                return None
            if payment.status != "pending":
                return payment
            payment.yookassa_payment_id = str(remote.id)
            if remote.confirmation and remote.confirmation.confirmation_url:
                url = https_url(remote.confirmation.confirmation_url)
                if url:
                    payment.confirmation_url = url
            if remote.status == "succeeded" and remote.paid:
                now = datetime.now(UTC)
                subscription = await subscription_for(db, payment.user_id, lock=True)
                if subscription is None:
                    raise BillingError("Подписка платежа не найдена.", 503)
                grant(subscription, payment, now, self.settings)
                payment.status, payment.completed_at = "succeeded", now
            elif remote.status == "canceled":
                payment.status, payment.completed_at = "canceled", datetime.now(UTC)
            if payment.status != "pending":
                payment.terms = {key: value for key, value in payment.terms.items() if key != "request"}
            return payment


def https_url(value: str) -> str | None:
    try:
        url = urlsplit(value)
        return value if url.scheme == "https" and url.hostname and not url.username else None
    except ValueError:
        return None
