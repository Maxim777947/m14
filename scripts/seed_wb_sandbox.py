"""Fill a connected Wildberries sandbox with synthetic standalone listings."""

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from itertools import batched
from time import monotonic
from uuid import UUID

import httpx
import jwt
from cryptography.fernet import InvalidToken
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.infrastructure.db import create_database_engine
from app.infrastructure.db.models import Product, Shop
from app.infrastructure.marketplaces import photo_url, retry_delay

BASE_URL = "https://content-api-sandbox.wildberries.ru"
PREFIX = "M14-WB-SBX-V2-"
MAX_CARDS = 1000
PAGE_LIMIT = 100
CLEANUP_BATCH_SIZE = 50
UPLOAD_BATCH_SIZE = 50
COLORS = ("белый", "чёрный", "серый", "синий", "зелёный", "розовый", "бежевый", "красный", "голубой", "жёлтый")
SERIES = ("Базовая", "Линия", "Палитра", "Акцент", "Моно", "Графика", "Город", "Лето")


class SeedError(Exception):
    """Report a safe error without printing API credentials or unrelated catalog data."""


class UncertainWrite(SeedError):
    """WB may have changed state before the client lost the response."""


type Cards = dict[int, dict]


class CursorStalled(SeedError):
    """WB returned a non-advancing page, so the listing is only partially known."""

    def __init__(self, path: str, cards: Cards) -> None:
        super().__init__(f"WB вернул повторяющийся курсор для {path}.")
        self.cards = cards


@dataclass(frozen=True)
class VerifiedCatalog:
    cards: Cards
    removed_ids: set[int]
    complete: bool


class SubjectUnavailable(SeedError):
    """A proposed test subject is absent or has unsupported mandatory characteristics."""


@dataclass(frozen=True)
class ProductTemplate:
    subject: str
    label: str
    material: str
    feature: str
    values: tuple[int, ...]
    unit: str
    dimensions: tuple[int, int, int]
    attributes: dict[str, int | str] | None = None

    def choices(self, variant: int) -> tuple[str, int, str]:
        """Vary color, size or package contents and model independently."""
        color = COLORS[variant % len(COLORS)]
        option = self.values[variant // len(COLORS) % len(self.values)]
        model = SERIES[variant // (len(COLORS) * len(self.values)) % len(SERIES)]
        return color, option, model

    def values_for(self, variant: int) -> dict[str, int | str]:
        color, option, _ = self.choices(variant)
        length, width, height = self.dimensions
        return {
            "страна производства": "Россия",
            "цвет": color,
            "ставка ндс": "Без НДС",
            "ставка ндс (%)": "Без НДС",
            "комплектация": self.label,
            "количество предметов в упаковке": option if self.unit == "шт." else 1,
            "количество предметов": option if self.unit == "шт." else 1,
            "материал": self.material,
            "материал изделия": self.material,
            "материал корпуса": self.material,
            "состав": self.material,
            "длина предмета": option if self.feature == "длина" else length,
            "ширина предмета": option if self.feature == "ширина" else width,
            "высота предмета": height,
            "диаметр предмета": option if self.feature == "диаметр" else width,
            "объем товара (мл)": option if self.unit == "мл" else 350,
            "объем (мл)": option if self.unit == "мл" else 350,
            "объем": option if self.unit == "мл" else 350,
            "вес товара без упаковки (г)": 100,
            **(self.attributes or {}),
            **({"количество листов": option} if self.unit == "листов" else {}),
        }


PRODUCT_TEMPLATES = (
    ProductTemplate(
        "Блокноты",
        "Блокнот А5",
        "бумага",
        "листы",
        (24, 32, 48, 64, 80, 96),
        "листов",
        (21, 15, 2),
        {
            "формат бумаги": "А5",
            "формат": "А5",
            "линовка": "в клетку",
            "материал обложки": "картон",
            "вид обложки": "мягкая",
        },
    ),
    ProductTemplate("Карандаши", "Набор карандашей", "дерево", "комплект", (4, 6, 8, 10, 12, 16), "шт.", (22, 12, 3)),
    ProductTemplate("Пеналы", "Пенал на молнии", "полиэстер", "длина", (16, 18, 19, 20, 21, 22), "см", (24, 9, 5)),
    ProductTemplate(
        "Кружки", "Керамическая кружка", "керамика", "объём", (180, 220, 270, 320, 350, 420), "мл", (14, 14, 14)
    ),
    ProductTemplate(
        "Контейнеры пищевые",
        "Контейнер для кухни",
        "пластик",
        "объём",
        (250, 400, 500, 700, 900, 1200),
        "мл",
        (20, 15, 12),
    ),
    ProductTemplate(
        "Тарелки", "Сервировочная тарелка", "керамика", "диаметр", (16, 18, 20, 22, 24, 26), "см", (29, 29, 5)
    ),
    ProductTemplate("Полотенца", "Полотенце для рук", "хлопок", "ширина", (25, 30, 35, 40, 45, 50), "см", (25, 17, 7)),
    ProductTemplate("Наволочки", "Наволочка тканевая", "хлопок", "ширина", (30, 35, 40, 45, 50, 60), "см", (25, 20, 4)),
    ProductTemplate("Расчески", "Расчёска карманная", "пластик", "длина", (10, 12, 14, 16, 18, 20), "см", (22, 7, 3)),
    ProductTemplate("Заколки", "Набор заколок", "металл", "комплект", (2, 3, 4, 6, 8, 10), "шт.", (12, 8, 4)),
    ProductTemplate("Кашпо", "Кашпо для растений", "пластик", "диаметр", (8, 10, 12, 14, 16, 18), "см", (21, 21, 20)),
    ProductTemplate(
        "Лейки", "Лейка для растений", "пластик", "объём", (250, 400, 500, 700, 900, 1200), "мл", (25, 15, 18)
    ),
    ProductTemplate(
        "Фитнес-резинки", "Набор фитнес-резинок", "силикон", "комплект", (2, 3, 4, 5, 6, 8), "шт.", (24, 18, 5)
    ),
    ProductTemplate("Мячи", "Мяч для игр", "резина", "диаметр", (8, 10, 12, 14, 16, 18), "см", (20, 20, 20)),
    ProductTemplate(
        "Коврики для мыши",
        "Настольный коврик для мыши",
        "резина",
        "ширина",
        (16, 18, 20, 22, 24, 28),
        "см",
        (31, 31, 3),
    ),
    ProductTemplate(
        "Кабели",
        "Кабель USB-C",
        "пластик",
        "длина",
        (25, 35, 50, 70, 100, 150),
        "см",
        (18, 11, 3),
        {
            "разъем 1": "USB Type-C",
            "разъем 2": "USB Type-C",
        },
    ),
    ProductTemplate(
        "Наклейки", "Набор декоративных наклеек", "бумага", "комплект", (6, 8, 10, 12, 16, 20), "шт.", (16, 12, 2)
    ),
    ProductTemplate(
        "Магниты", "Набор декоративных магнитов", "пластик", "комплект", (2, 3, 4, 5, 6, 8), "шт.", (14, 10, 3)
    ),
)


@dataclass(frozen=True)
class Subject:
    template: ProductTemplate
    id: int
    parent_id: int
    required: tuple[dict, ...]

    def characteristics(self, variant: int) -> list[dict]:
        values = self.template.values_for(variant)
        result = []
        for field in self.required:
            name = field["name"]
            value = values.get(name.strip().casefold())
            match field.get("charcType"):
                case 1 if value is not None:
                    formatted = [str(value)]
                case 4 if isinstance(value, int):
                    formatted = value
                case _:
                    raise SubjectUnavailable(f"Предмет «{self.template.subject}» требует характеристику «{name}».")
            result.append({"id": field["charcID"], "value": formatted})
        return result


class Sandbox:
    """Apply the sandbox-wide Content rate limit and avoid replaying uncertain writes."""

    def __init__(self, http: httpx.AsyncClient, interval: float = 1.05) -> None:
        self.http = http
        self.interval = interval
        self.next_request = 0.0

    async def request(self, method: str, path: str, *, writes: bool = False, **kwargs) -> dict:
        for attempt in range(3):
            await asyncio.sleep(max(0, self.next_request - monotonic()))
            self.next_request = monotonic() + self.interval
            try:
                response = await self.http.request(method, path, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
                if attempt < 2:
                    continue
                raise SeedError(f"Не удалось подключиться к WB для {path} ({type(error).__name__}).") from None
            except httpx.RequestError as error:
                if not writes and attempt < 2:
                    continue
                error_type = UncertainWrite if writes else SeedError
                raise error_type(f"WB не вернул ответ на {path} ({type(error).__name__}).") from None

            if response.status_code == 429:
                error = httpx.HTTPStatusError("Rate limit", request=response.request, response=response)
                wait = retry_delay(error) or 2
                if attempt < 2 and wait <= 60:
                    self.next_request = max(self.next_request, monotonic() + wait)
                    continue
            if response.status_code >= 500 and not writes and attempt < 2:
                continue
            if not response.is_success:
                error_type = UncertainWrite if writes and response.status_code >= 500 else SeedError
                raise error_type(f"WB вернул HTTP {response.status_code} для {path}.")
            try:
                data = response.json()
            except ValueError:
                error_type = UncertainWrite if writes else SeedError
                raise error_type(f"WB вернул непонятный ответ для {path}.") from None
            if not isinstance(data, dict):
                error_type = UncertainWrite if writes else SeedError
                raise error_type(f"WB вернул неожиданный формат ответа для {path}.")
            if data.get("error"):
                raise SeedError(f"WB отклонил запрос {path}.")
            return data
        raise SeedError(f"WB не выполнил запрос {path} после повторов.")

    async def listing_page(
        self,
        cursor: dict,
        *,
        trash: bool = False,
        filters: dict | None = None,
        ascending: bool = True,
    ) -> tuple[Cards, dict]:
        path = "/content/v2/get/cards/trash" if trash else "/content/v2/get/cards/list"
        settings = {"cursor": cursor, "sort": {"ascending": ascending}}
        if not trash:
            settings["filter"] = {"withPhoto": -1, **(filters or {})}
        page = await self.request("POST", path, json={"settings": settings})
        cards = {item["nmID"]: item for item in page["cards"]}
        if not cards and page["cursor"]["total"] > 0:
            raise SeedError(f"WB вернул пустую страницу с ненулевым числом карточек для {path}.")
        return cards, page["cursor"]

    async def first_page(self, *, trash: bool = False, limit: int = PAGE_LIMIT) -> Cards:
        cards, _ = await self.listing_page({"limit": limit}, trash=trash)
        return cards

    async def listings(self, *, trash: bool = False, filters: dict | None = None) -> Cards:
        """Read all pages, preserving partial results on a repeated or cycling cursor."""
        path = "/content/v2/get/cards/trash" if trash else "/content/v2/get/cards/list"
        timestamp = "trashedAt" if trash else "updatedAt"
        cursor = {"limit": PAGE_LIMIT}
        cards: Cards = {}
        visited = set()
        while True:
            page, end = await self.listing_page(cursor, trash=trash, filters=filters)
            new_ids = page.keys() - cards.keys()
            cards.update(page)
            if page and not new_ids:
                raise CursorStalled(path, cards)
            if end["total"] < PAGE_LIMIT:
                return cards
            pair = (end[timestamp], end["nmID"])
            if pair in visited:
                raise CursorStalled(path, cards)
            visited.add(pair)
            cursor = {"limit": PAGE_LIMIT, timestamp: pair[0], "nmID": pair[1]}

    async def verify_articles(self, articles: set[str], subjects: set[int]) -> tuple[Cards, bool]:
        """Check missing articles even when the general catalog reports an apparently final page."""
        complete = True
        try:
            cards = await self.listings()
        except CursorStalled as error:
            cards = error.cards
            complete = False
            print(f"{error} Сверяем известные артикулы по предметам и точному поиску.", flush=True)
        initial_ids = set(cards)

        def missing() -> set[str]:
            return articles - {item["vendorCode"] for item in cards.values()}

        if cards and missing():
            last_page, _ = await self.listing_page({"limit": PAGE_LIMIT}, ascending=False)
            cards.update(last_page)

        for subject in sorted(subjects):
            if not missing():
                break
            filters = {"objectIDs": [subject]}
            try:
                cards.update(await self.listings(filters=filters))
            except CursorStalled as error:
                cards.update(error.cards)
                last_page, _ = await self.listing_page({"limit": PAGE_LIMIT}, filters=filters, ascending=False)
                cards.update(last_page)

        to_check = sorted(missing())
        if to_check:
            print(f"Точный поиск в WB: осталось сверить {len(to_check)} артикулов.", flush=True)
        for checked, article in enumerate(to_check, start=1):
            matches, _ = await self.listing_page({"limit": PAGE_LIMIT}, filters={"textSearch": article})
            cards.update((key, item) for key, item in matches.items() if item["vendorCode"] == article)
            if checked % 50 == 0:
                print(f"Проверено точным поиском: {checked}/{len(to_check)}.", flush=True)
        return cards, complete and initial_ids == set(cards)

    async def subject(self, template: ProductTemplate) -> Subject:
        """Resolve the current WB subject and required values before any deletion."""
        response = await self.request("GET", "/content/v2/object/all", params={"name": template.subject, "limit": 100})
        matches = [item for item in response["data"] if item["subjectName"].casefold() == template.subject.casefold()]
        if len(matches) != 1:
            raise SubjectUnavailable(f"Не найден однозначный предмет WB «{template.subject}».")
        match = matches[0]
        subject_id = match["subjectID"]
        schema = (await self.request("GET", f"/content/v2/object/charcs/{subject_id}"))["data"]
        subject = Subject(
            template,
            subject_id,
            match["parentID"],
            tuple(
                field
                for field in schema
                if field.get("subjectID", subject_id) == subject_id
                and field.get("required")
                and not field.get("existNamedField")
                and field.get("charcType") != 0
            ),
        )
        subject.characteristics(0)
        return subject

    async def remove_batch(self, ids: tuple[int, ...], *, permanently: bool) -> None:
        """Reconcile ambiguous batch results before retrying only still-present IDs."""
        path = "/content/v1/cards/delete" if permanently else "/content/v2/cards/delete/trash"
        parameter = "nmIds" if permanently else "nmIDs"
        remaining = set(ids)
        for _ in range(3):
            try:
                response = await self.request("POST", path, writes=True, json={parameter: sorted(remaining)})
            except UncertainWrite as error:
                print(f"{error} Сверяем состояние карточек в WB.", flush=True)
            else:
                if not permanently:
                    return
                results = response.get("data")
                if isinstance(results, list):
                    confirmed = {item["nmId"] for item in results if item.get("success") is True}
                    if remaining <= confirmed:
                        return
            await asyncio.sleep(self.interval)
            current = await self.first_page(trash=permanently, limit=CLEANUP_BATCH_SIZE)
            remaining.intersection_update(current)
            if not remaining:
                return
        raise SeedError(f"WB ещё показывает {len(remaining)} карточек после попыток {path}.")

    async def drain(self, *, trash: bool) -> set[int]:
        """Remove the first page repeatedly so cleanup never needs a cursor."""
        label = "Удалено из корзины" if trash else "Перенесено в корзину"
        processed: set[int] = set()
        page = await self.first_page(trash=trash, limit=CLEANUP_BATCH_SIZE)
        while page:
            if page.keys() & processed:
                raise SeedError(f"WB снова показал карточки из обработанной партии. {label}: {len(processed)}.")
            if len(processed | page.keys()) > MAX_CARDS:
                raise SeedError("Состав песочницы изменился во время очистки. Превышен ожидаемый объём карточек.")
            await self.remove_batch(tuple(page), permanently=trash)
            current = await self.first_page(trash=trash, limit=CLEANUP_BATCH_SIZE)
            for _ in range(2):
                if not page.keys() & current.keys():
                    break
                await asyncio.sleep(self.interval)
                current = await self.first_page(trash=trash, limit=CLEANUP_BATCH_SIZE)
            if page.keys() & current.keys():
                raise SeedError(f"WB всё ещё показывает карточки из последней партии. {label}: {len(processed)}.")
            processed.update(page)
            print(f"{label}: {len(processed)}.", flush=True)
            page = current
        return processed

    async def clear(self) -> set[int]:
        """Confirm both sandbox lists are empty without traversing a cursor."""
        await self.drain(trash=False)
        removed = await self.drain(trash=True)
        if await self.first_page() or await self.first_page(trash=True):
            raise SeedError("В песочнице появились карточки во время очистки. Загрузка остановлена.")
        print(f"WB подтвердил очистку песочницы: {len(removed)} карточек.", flush=True)
        return removed

    async def barcodes(self, count: int) -> list[str]:
        values = (await self.request("POST", "/content/v2/barcodes", json={"count": count}))["data"]
        if not isinstance(values, list) or len(values) != count or len(set(values)) != count:
            raise SeedError("WB не выдал нужное число уникальных баркодов.")
        return values

    async def available_slots(self, occupied: int) -> int:
        """Read the sandbox's reported availability without subtracting occupied cards twice."""
        limits = (await self.request("GET", "/content/v2/cards/limits"))["data"]
        return max(0, min(limits["freeLimits"] + limits["paidLimits"], MAX_CARDS - occupied))

    async def upload(self, payload: tuple[dict, ...] | list[dict]) -> None:
        try:
            await self.request("POST", "/content/v2/cards/upload", writes=True, json=payload)
        except UncertainWrite as error:
            articles = {item["variants"][0]["vendorCode"] for item in payload}
            active, _ = await self.verify_articles(articles, {item["subjectID"] for item in payload})
            missing = articles - {item["vendorCode"] for item in active.values()}
            if missing:
                raise SeedError(
                    f"{error} WB пока не показывает {len(missing)} карточек из этой партии. "
                    "Для продолжения загрузки запустите команду без --replace-all."
                ) from None
            print(f"WB подтвердил все {len(articles)} карточек партии по каталогу.", flush=True)

    async def summarize_errors(self, articles: set[str]) -> str:
        """Look through WB rejection batches and show a few distinct causes for this series."""
        path = "/content/v2/cards/error/list"
        cursor = {"limit": 100}
        seen = set()
        reasons: dict[str, set[str]] = {}
        try:
            for _ in range(10):
                data = (await self.request("POST", path, json={"cursor": cursor, "order": {"ascending": False}}))[
                    "data"
                ]
                for batch in data.get("items") or []:
                    for article, errors in (batch.get("errors") or {}).items():
                        if article in articles:
                            for reason in errors:
                                reasons.setdefault(reason, set()).add(article)
                end = data.get("cursor") or {}
                if not end.get("next"):
                    break
                pair = (end["updatedAt"], end["batchUUID"])
                if pair in seen:
                    break
                seen.add(pair)
                cursor.update(updatedAt=pair[0], batchUUID=pair[1])
        except (SeedError, KeyError, TypeError, AttributeError) as error:
            print(f"WB не вернул полный список ошибок карточек ({type(error).__name__}).", flush=True)
        return "".join(
            f" WB: {reason[:240]} ({len(codes)} шт., например {min(codes)})."
            for reason, codes in sorted(reasons.items(), key=lambda entry: -len(entry[1]))[:3]
        )


def card(subject: Subject, variant: int, article: str, barcode: str) -> dict:
    """Build one independent listing with a unique combination of real test attributes."""
    template = subject.template
    color, option, model = template.choices(variant)
    length, width, height = template.dimensions
    return {
        "subjectID": subject.id,
        "variants": [
            {
                "vendorCode": article,
                "title": f"{template.label} {option} {template.unit}, {color}, {model}",
                "description": (
                    f"{template.label}. {template.feature.capitalize()}: {option} {template.unit}. "
                    f"Материал: {template.material}. Серия «{model}». Карточка для тестового контура WB."
                ),
                "brand": "",
                "dimensions": {
                    "length": max(length, option + 2)
                    if template.feature in ("длина", "диаметр") and option < 70
                    else length,
                    "width": max(width, option + 2) if template.feature == "диаметр" else width,
                    "height": height,
                    "weightBrutto": round(length * width * height / 20000, 3),
                },
                "characteristics": subject.characteristics(variant),
                "sizes": [{"skus": [barcode]}],
            }
        ],
    }


async def prepare_subjects(sandbox: Sandbox, count: int) -> list[Subject]:
    subjects: dict[int, Subject] = {}
    for template in PRODUCT_TEMPLATES:
        try:
            subject = await sandbox.subject(template)
            subjects[subject.id] = subject
        except SubjectUnavailable as error:
            print(f"Пропущен предмет: {error}", flush=True)
    available = list(subjects.values())
    parents = {item.parent_id for item in available}
    if len(available) < min(count, 7) or len(parents) < min(count, 3):
        raise SeedError("WB не подтвердил достаточно разных предметов и категорий. Очистка и загрузка остановлены.")
    print(f"Подготовлено предметов WB: {len(available)}. Родительских категорий: {len(parents)}.", flush=True)
    return available


async def seed(
    sandbox: Sandbox,
    count: int,
    apply: bool,
    *,
    replace_all: bool = False,
    on_catalog: Callable[[VerifiedCatalog], Awaitable[None]] | None = None,
) -> VerifiedCatalog | None:
    target = {f"{PREFIX}{index:05d}" for index in range(1, count + 1)}
    subjects: list[Subject] = []
    complete = True
    if replace_all:
        active = await sandbox.first_page()
        trashed = await sandbox.first_page(trash=True)
        missing = target
    else:
        trashed = await sandbox.listings(trash=True)
        try:
            active = await sandbox.listings()
        except CursorStalled as error:
            active = error.cards
            complete = False
        missing = target - {item["vendorCode"] for item in active.values()}
        if active and missing:
            subjects = await prepare_subjects(sandbox, count)
            active, complete = await sandbox.verify_articles(target, {subject.id for subject in subjects})
        missing = target - {item["vendorCode"] for item in active.values()}
        if apply and on_catalog is not None:
            await on_catalog(VerifiedCatalog(active, set(), complete or len(active) >= MAX_CARDS))
        if missing & {item["vendorCode"] for item in trashed.values()}:
            raise SeedError("Часть артикулов этой серии уже в корзине WB.")

    clears_existing = replace_all and bool(active or trashed)
    print(f"Цель: {count} карточек. Требуется создать: {len(missing)}.", flush=True)
    if clears_existing:
        print("Очистка обработает активные карточки и корзину. Квота проверяется после удаления.", flush=True)
    if not missing:
        print(f"Подтверждено в каталоге WB Sandbox: {count}/{count}.", flush=True)
        return VerifiedCatalog(active, set(), complete or len(active) >= MAX_CARDS)
    if not clears_existing:
        free_slots = await sandbox.available_slots(len(active.keys() | trashed.keys()))
        print(f"Доступно мест: {free_slots}.", flush=True)
        if len(missing) > free_slots:
            raise SeedError(f"Квоты WB Sandbox недостаточно: нужно {len(missing)}, доступно {free_slots}.")
    if not apply:
        print("Проверка завершена. Для выполнения добавьте --apply.")
        return None

    subjects = subjects or await prepare_subjects(sandbox, count)
    subject_ids = {subject.id for subject in subjects}
    items = []
    for article, barcode in zip(sorted(missing), await sandbox.barcodes(len(missing)), strict=True):
        index = int(article.removeprefix(PREFIX)) - 1
        variant, offset = divmod(index, len(subjects))
        items.append(card(subjects[offset], variant, article, barcode))

    removed_ids = set()
    if clears_existing:
        removed_ids = await sandbox.clear()
        if on_catalog is not None:
            await on_catalog(VerifiedCatalog({}, removed_ids, True))
        # A cleared catalog can be visible before the quota counter has caught up.
        for _ in range(4):
            free_slots = await sandbox.available_slots(0)
            if free_slots >= len(missing):
                break
        else:
            raise SeedError(
                f"После подтверждённой очистки WB сообщает {free_slots} свободных мест. "
                f"Для загрузки требуется {len(missing)}."
            )
        print(f"Доступно мест после очистки: {free_slots}.", flush=True)

    pilots = {}
    remaining = []
    for item in items:
        if item["subjectID"] in pilots:
            remaining.append(item)
        else:
            pilots[item["subjectID"]] = item
    upload_error = None
    try:
        await sandbox.upload(list(pilots.values()))
        pilot_articles = {item["variants"][0]["vendorCode"] for item in pilots.values()}
        pilot_cards, _ = await sandbox.verify_articles(pilot_articles, subject_ids)
        unconfirmed = pilot_articles - {item["vendorCode"] for item in pilot_cards.values()}
        if unconfirmed:
            raise SeedError(f"WB не показал {len(unconfirmed)} пробных карточек. Остальные партии остановлены.")
        print(f"WB подтвердил пробные карточки по {len(pilot_articles)} предметам.", flush=True)

        for sent, batch in enumerate(batched(remaining, UPLOAD_BATCH_SIZE), start=1):
            await sandbox.upload(batch)
            submitted = min(len(pilots) + sent * UPLOAD_BATCH_SIZE, len(items))
            print(f"Принято к обработке: {submitted}/{len(items)} новых карточек.", flush=True)
    except SeedError as error:
        upload_error = str(error)
        print(upload_error, flush=True)

    active, complete = await sandbox.verify_articles(target, subject_ids)
    missing_at_end = target - {item["vendorCode"] for item in active.values()}
    verified = VerifiedCatalog(active, removed_ids, complete or len(active) >= MAX_CARDS)
    if on_catalog is not None:
        await on_catalog(verified)
    print(f"Подтверждено в каталоге WB Sandbox: {count - len(missing_at_end)}/{count}.", flush=True)
    if missing_at_end:
        detail = await sandbox.summarize_errors(missing_at_end)
        prefix = f"{upload_error} " if upload_error else ""
        raise SeedError(f"{prefix}В каталоге WB пока отсутствует {len(missing_at_end)} карточек.{detail}")
    return verified


async def stored_test_token(shop_id: int) -> tuple[str, str]:
    """Read the selected shop's encrypted token and verify its sandbox identity."""
    settings = Settings()
    cipher = settings.shop_cipher()
    if cipher is None:
        raise SeedError("В m14/.env не задан SHOP_FERNET_KEY.")
    engine = create_database_engine(settings.database_url)
    try:
        async with async_sessionmaker(engine)() as session:
            shop = await session.scalar(
                select(Shop).where(
                    Shop.id == shop_id,
                    Shop.marketplace == "wb",
                    Shop.sandbox.is_(True),
                )
            )
        if shop is None or not shop.api_key_encrypted:
            raise SeedError(f"Магазин №{shop_id} не найден среди подключений WB Sandbox.")
        try:
            token = cipher.decrypt(shop.api_key_encrypted.encode()).decode()
            claims = jwt.decode(token, options={"verify_signature": False})
            seller = str(UUID(claims["sid"]))
        except (InvalidToken, jwt.PyJWTError, ValueError, TypeError, KeyError, AttributeError):
            raise SeedError("Не удалось прочитать сохранённый тестовый токен WB.") from None
        if claims.get("t") is not True or claims.get("acc") != 2 or shop.external_id != f"sandbox:{seller}":
            raise SeedError("Сохранённый токен не соответствует выбранному магазину WB Sandbox.")
        return token, shop.external_id
    finally:
        await engine.dispose()


async def save_local_catalog(shop_id: int, external_id: str, verified: VerifiedCatalog) -> None:
    """Import verified test cards even when WB's generic cursor export is unavailable."""
    engine = create_database_engine(Settings().database_url)
    try:
        async with async_sessionmaker(engine).begin() as session:
            shop = await session.scalar(
                select(Shop)
                .where(
                    Shop.id == shop_id,
                    Shop.marketplace == "wb",
                    Shop.sandbox.is_(True),
                    Shop.external_id == external_id,
                )
                .with_for_update()
            )
            if shop is None:
                raise SeedError("Подключение M14 изменилось. Локальный каталог не обновлён.")
            current_ids = {str(nm_id) for nm_id in verified.cards}
            obsolete = (
                Product.external_id.not_in(current_ids)
                if verified.complete
                else Product.external_id.in_({str(nm_id) for nm_id in verified.removed_ids} - current_ids)
            )
            await session.execute(delete(Product).where(Product.shop_id == shop.id, obsolete))
            values = []
            for nm_id, item in verified.cards.items():
                article = item["vendorCode"]
                if not article.startswith(PREFIX):
                    continue
                photos = item.get("photos") or []
                first_photo = photos[0] if photos else {}
                values.append(
                    {
                        "shop_id": shop.id,
                        "external_id": str(nm_id),
                        "article": article,
                        "name": item.get("title") or article,
                        "category": item.get("subjectName"),
                        "photo_url": photo_url(first_photo.get("c246x328")) or photo_url(first_photo.get("big")),
                        "characteristics": {
                            str(field["name"])[:100]: str(field["value"])[:255]
                            for field in (item.get("characteristics") or [])[:20]
                            if field.get("name") and field.get("value")
                        },
                    }
                )
            for batch in batched(values, 500):
                statement = insert(Product).values(batch)
                await session.execute(
                    statement.on_conflict_do_update(
                        index_elements=[Product.shop_id, Product.external_id],
                        set_={
                            field: statement.excluded[field]
                            for field in (
                                "article",
                                "name",
                                "category",
                                "photo_url",
                                "characteristics",
                            )
                        },
                    )
                )
            shop.sync_id, shop.sync_status = None, "ready"
    finally:
        await engine.dispose()


async def run(shop_id: int, count: int, apply: bool, *, replace_all: bool) -> None:
    token, external_id = await stored_test_token(shop_id)

    async def import_snapshot(verified: VerifiedCatalog) -> None:
        await save_local_catalog(shop_id, external_id, verified)
        imported = sum(item["vendorCode"].startswith(PREFIX) for item in verified.cards.values())
        print(f"Карточки новой серии в разделе «Товары» M14: {imported}.", flush=True)

    async with httpx.AsyncClient(
        base_url=BASE_URL,
        headers={"Authorization": token},
        timeout=30,
        follow_redirects=False,
    ) as http:
        await seed(Sandbox(http), count, apply, replace_all=replace_all, on_catalog=import_snapshot if apply else None)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shop-id", required=True, type=int, help="ID подключённого магазина M14 WB Sandbox")
    parser.add_argument("--count", type=int, default=MAX_CARDS, help="Целевое число карточек, по умолчанию 1000")
    parser.add_argument("--apply", action="store_true", help="Создать карточки после проверки квоты")
    parser.add_argument(
        "--replace-all",
        action="store_true",
        help="Безвозвратно удалить все карточки выбранной песочницы перед загрузкой",
    )
    args = parser.parse_args()
    if args.shop_id < 1 or not 1 <= args.count <= MAX_CARDS:
        parser.error("Нужен положительный --shop-id и --count от 1 до 1000.")
    try:
        asyncio.run(run(args.shop_id, args.count, args.apply, replace_all=args.replace_all))
    except SeedError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, SQLAlchemyError) as error:
        print(f"Не удалось подключиться к локальной базе M14 ({type(error).__name__}).", file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError) as error:
        print(f"Проверьте конфигурацию M14 и схему ответа WB ({type(error).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
