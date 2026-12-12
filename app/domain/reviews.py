"""Rules, input data and report contracts for the review workflow."""

from datetime import datetime
from string import Formatter
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

Route = Literal["auto", "telegram", "ignore"]
Bucket = Literal["1", "2", "3", "4", "5", "question"]
Kind = Literal["review", "question"]
ReplyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=3000)]
StopWord = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
DEFAULT_ROUTES: dict[Bucket, Route] = {
    "1": "telegram",
    "2": "telegram",
    "3": "telegram",
    "4": "auto",
    "5": "auto",
    "question": "telegram",
}
DEFAULT_TEMPLATES = [
    "Спасибо за высокую оценку!",
    "Благодарим за пять звёзд!",
    "Очень рады, что покупка вам понравилась!",
    "Ценим ваше доверие. Спасибо за оценку!",
    "Спасибо, что нашли время поставить оценку!",
]
LEGACY_DEFAULT_TEMPLATES = {
    "{buyer}, спасибо за высокую оценку товара «{product}»!": "{buyer}, спасибо за высокую оценку!",
    "Благодарим за оценку! Рады, что вы выбрали «{product}».": "Благодарим за оценку! Рады, что покупка понравилась.",
    "Спасибо за пять звёзд! Пусть «{product}» радует вас.": "Спасибо за пять звёзд! Пусть покупка радует вас.",
    "Спасибо, что оценили «{product}»! Будем рады видеть вас снова.": "Спасибо за оценку! Будем рады видеть вас снова.",
}


class ReviewRules(BaseModel):
    """Shop defaults and partial per-article routing overrides."""

    routes: dict[Bucket, Route] = Field(default_factory=lambda: DEFAULT_ROUTES.copy())
    overrides: dict[str, dict[Bucket, Route]] = Field(default_factory=dict, max_length=100)
    address: Literal["formal", "informal"] = "formal"
    tone: Literal["friendly", "business"] = "friendly"
    emojis: bool = False
    signature: str = Field(default="", max_length=200)
    stop_words: list[StopWord] = Field(default_factory=list, max_length=100)
    templates_enabled: bool = False
    templates: list[ReplyText] = Field(default_factory=lambda: DEFAULT_TEMPLATES.copy(), max_length=10)
    seo_enabled: bool = False

    @model_validator(mode="after")
    def check_rules(self):
        """Keep template interpolation limited to plain buyer and product placeholders."""
        if self.templates_enabled and not 5 <= len(self.templates) <= 10:
            raise ValueError("Добавьте от 5 до 10 шаблонов.")
        if any(not article.strip() or len(article) > 255 for article in self.overrides):
            raise ValueError("Укажите действительный артикул.")
        for template in self.templates:
            if any(
                field is not None and (field not in {"buyer", "product"} or spec or conversion)
                for _, field, spec, conversion in Formatter().parse(template)
            ):
                raise ValueError("В шаблоне допустимы только {buyer} и {product}.")
        return self

    def route(self, rating: int | None, article: str) -> Route:
        """Resolve the article override before falling back to the shop matrix."""
        bucket = str(rating) if rating else "question"
        return self.overrides.get(article, {}).get(bucket, self.routes.get(bucket, DEFAULT_ROUTES[bucket]))


class IncomingReview(BaseModel):
    """Normalized incoming message from a marketplace."""

    external_id: str = Field(min_length=1, max_length=128)
    type: Kind
    product_ref: str = Field(default="", max_length=128)
    article: str = Field(default="", max_length=255)
    product_name: str = Field(default="", max_length=255)
    buyer: str = Field(default="", max_length=255)
    rating: Annotated[int, Field(ge=1, le=5)] | None = None
    text: str = ""
    pros: str = ""
    cons: str = ""
    returned: bool = False
    received_at: datetime


class ReportReason(BaseModel):
    """A distinct theme and the number of records assigned to it."""

    reason: str = Field(min_length=1, max_length=240)
    count: int = Field(ge=1)
    percent: float = Field(default=0, ge=0, le=100)


class Analysis(BaseModel):
    """Structured output for the dashboard and Telegram report."""

    sample_size: int = Field(default=0, ge=0)
    reasons: list[ReportReason] = Field(default_factory=list, max_length=3)
    recommendations: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=5
    )
