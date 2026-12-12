"""Credit and review workflow regression tests, runnable with unittest or pytest."""

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from app.application.billing import MONTH, allowance, consume_credit, grant, quote
from app.application.reviews import ReviewService
from app.config import Settings
from app.domain.reviews import ReviewRules
from app.infrastructure.db.models import BillingOffer, BillingPayment, Subscription
from app.infrastructure.review_ai import AIError


def subscription_at(now: datetime) -> Subscription:
    return Subscription(
        plan="start", starts_at=now - timedelta(days=5), expires_at=now + timedelta(days=25),
        monthly_ai_replies_limit=300, monthly_ai_replies_left=1, bonus_ai_replies_left=500,
        next_credit_at=now + timedelta(days=25), paid_month_kopecks=99000,
    )


class BillingRulesTests(unittest.TestCase):
    def test_rating_question_defaults_and_article_override(self):
        rules = ReviewRules(overrides={"sku": {"5": "ignore", "question": "auto"}})
        self.assertEqual([rules.route(stars, "") for stars in (1, 2, 3, 4, 5)],
                         ["telegram"] * 3 + ["auto"] * 2)
        self.assertEqual(rules.route(None, ""), "telegram")
        self.assertEqual(rules.route(5, "sku"), "ignore")
        self.assertEqual(rules.route(None, "sku"), "auto")

    def test_monthly_balance_before_bonus_and_30_day_reset(self):
        now = datetime.now(UTC)
        settings = Settings(_env_file=None)
        subscription = subscription_at(now)
        consume_credit(subscription, now, settings)
        self.assertEqual((subscription.monthly_ai_replies_left, subscription.bonus_ai_replies_left), (0, 500))
        consume_credit(subscription, now, settings)
        self.assertEqual(subscription.bonus_ai_replies_left, 499)
        consume_credit(subscription, now + MONTH * 2, settings)
        self.assertEqual(subscription.monthly_ai_replies_left, 299)
        self.assertEqual(subscription.bonus_ai_replies_left, 499)

    def test_multi_month_upgrade_prorates_and_renews_from_now(self):
        now = datetime.now(UTC)
        subscription = subscription_at(now)
        offer = BillingOffer(code="business", kind="plan", title="Бизнес", price_kopecks=249000,
                             credits=1500, sku=100, discount_3=5)
        price, terms = quote(offer, 3, subscription, now)
        self.assertEqual(terms["discount_kopecks"], 82500)
        self.assertEqual(price, 627150)
        payment = BillingPayment(kind="plan", offer_code="business", months=3, terms=terms)
        grant(subscription, payment, now, Settings(_env_file=None))
        self.assertEqual(subscription.expires_at, now + MONTH * 3)
        self.assertEqual(subscription.plan, "business")
        self.assertEqual(subscription.monthly_ai_replies_left, 1500)
        self.assertEqual(subscription.bonus_ai_replies_left, 500)
        self.assertEqual(allowance(subscription, now + MONTH, Settings(_env_file=None)), (1500, 1500))

    def test_early_renewal_preserves_used_monthly_credits(self):
        now = datetime.now(UTC)
        subscription = subscription_at(now)
        before = subscription.expires_at
        payment = BillingPayment(
            kind="plan", offer_code="start", months=1, terms={"credits": 400, "paid_month_kopecks": 99000},
        )
        grant(subscription, payment, now, Settings(_env_file=None))
        self.assertEqual(subscription.expires_at, before + MONTH)
        self.assertEqual(subscription.monthly_ai_replies_left, 1)
        self.assertEqual(allowance(subscription, before, Settings(_env_file=None)), (400, 400))


class ReviewQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_successful_ai_generation_charges(self):
        subscription = subscription_at(datetime.now(UTC))
        shop = SimpleNamespace(id=1, user_id=1, marketplace="ozon", sandbox=False)
        review = SimpleNamespace(
            id=7, type="review", rating=5, external_id="r", text="", pros="", cons="", buyer="",
            article="", product_ref="", status="new", draft=None, routing=None,
        )
        service = ReviewService.__new__(ReviewService)
        service.settings = Settings(_env_file=None, marketplace_mock_mode=False)
        service.sessions = MagicMock()
        service.get_review = AsyncMock(return_value=(review, shop))
        service.find_product = AsyncMock(return_value=None)
        service.policies = AsyncMock(return_value=ReviewRules(templates_enabled=True))
        service.check_quota = AsyncMock(return_value=subscription)
        service.ai = SimpleNamespace(reply=AsyncMock(side_effect=[AIError("Сбой"), "Спасибо за отзыв!"]))

        await service.generate(review.id, user_id=1)
        self.assertEqual(subscription.monthly_ai_replies_left, 1)
        service.check_quota.assert_not_awaited()
        service.ai.reply.assert_not_awaited()
        review.text = "Отличный товар"
        await service.generate(review.id, user_id=1)
        self.assertEqual(subscription.monthly_ai_replies_left, 1)
        await service.generate(review.id, user_id=1)
        self.assertEqual((subscription.monthly_ai_replies_left, subscription.bonus_ai_replies_left), (0, 500))
