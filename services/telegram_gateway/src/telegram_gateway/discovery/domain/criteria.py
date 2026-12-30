"""Private search inputs. Marketplace remains authoritative for matching."""

from dataclasses import dataclass, replace
from decimal import Context, Decimal
from enum import Enum
from typing import TypeGuard
from unicodedata import category, normalize
from uuid import UUID

from telegram_gateway.listings.draft_values import (
    GatewayCurrency,
    GatewayRentalPeriodUnit,
)
from telegram_gateway.listings.lifecycle_contract import is_canonical_uuid

RADII_KM = (1, 3, 5, 10, 25, 50, 100)
MAX_PRICE = Decimal("9999999999999999.99")


class SearchSort(Enum):
    NEWEST = "NEWEST"
    PRICE_ASC = "PRICE_ASC"
    PRICE_DESC = "PRICE_DESC"
    DISTANCE_ASC = "DISTANCE_ASC"


def single_line(text: str) -> bool:
    return type(text) is str and all(
        category(char) not in {"Cc", "Zl", "Zp", "Cs"} for char in text
    )


def normalize_keyword(raw: str) -> str | None:
    """Apply authoritative SRC-003 keyword validation and normalization."""
    if type(raw) is not str or len(raw) > 256 or not single_line(raw):
        return None
    folded = normalize("NFC", raw).casefold()
    words = normalize("NFC", folded).replace("ё", "е").split()
    normalized = " ".join(words)
    if len(words) > 8 or not 2 <= len(normalized) <= 100:
        return None
    return normalized


def _valid_keyword(raw: str) -> bool:
    return normalize_keyword(raw) is not None


def _exact(value: object, scale: int) -> TypeGuard[Decimal]:
    if type(value) is not Decimal:
        return False
    exponent = value.as_tuple().exponent
    return type(exponent) is int and exponent >= -scale


def valid_amount(amount: Decimal) -> bool:
    return _exact(amount, 2) and 0 <= amount <= MAX_PRICE


def _cents(amount: Decimal | None) -> Decimal | None:
    if amount is None:
        return None
    if amount.is_zero():
        return Decimal("0.00")
    return amount.quantize(Decimal("0.01"), context=Context(prec=18))


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class SearchDraft:
    """Edit with dataclasses.replace so omitted edits leave all other inputs intact."""

    telegram_user_id: int
    keyword: str | None = None
    city_id: UUID | None = None
    latitude: Decimal | None = None
    longitude: Decimal | None = None
    radius_km: int | None = None
    currency: GatewayCurrency | None = None
    period_unit: GatewayRentalPeriodUnit | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None
    sort: SearchSort = SearchSort.NEWEST
    limit: int = 5

    def _location_hint(self) -> str | None:
        if self.city_id is not None and not is_canonical_uuid(self.city_id):
            return "Выберите город из списка."
        lat, lon, radius = self.latitude, self.longitude, self.radius_km
        if lat is None and lon is None and radius is None:
            if self.sort is SearchSort.DISTANCE_ASC:
                return "Для сортировки по расстоянию укажите центр и радиус поиска."
            return None
        if not (
            _exact(lat, 6)
            and _exact(lon, 6)
            and -90 <= lat <= 90
            and -180 <= lon <= 180
        ):
            return "Проверьте координаты центра поиска. Нужны широта и долгота."
        if type(radius) is not int or radius not in RADII_KM:
            return "Выберите радиус поиска — 1, 3, 5, 10, 25, 50 или 100 км."
        return None

    def _price_hint(self) -> str | None:
        low, high = self.min_price, self.max_price
        if (
            self.sort not in (SearchSort.PRICE_ASC, SearchSort.PRICE_DESC)
            and self.currency is None
            and self.period_unit is None
            and low is None
            and high is None
        ):
            return None
        if (
            type(self.currency) is not GatewayCurrency
            or type(self.period_unit) is not GatewayRentalPeriodUnit
        ):
            return "Выберите валюту и период аренды."
        if any(value is not None and not valid_amount(value) for value in (low, high)):
            return "Проверьте цену. Укажите сумму от нуля с точностью до двух знаков после запятой."
        if low is not None and high is not None and low > high:
            return "Минимальная цена не может превышать максимальную."
        return None

    def correction_hint(self) -> str | None:
        if type(self.limit) is not int or not 1 <= self.limit <= 20:
            return "Укажите от 1 до 20 объявлений на странице."
        if type(self.sort) is not SearchSort:
            return "Выберите способ сортировки из списка."
        if self.keyword is not None and not _valid_keyword(self.keyword):
            return (
                "Введите до 8 слов в одну строку, от 2 до 100 символов после обработки."
            )
        return self._location_hint() or self._price_hint()

    def with_exact_prices(self) -> SearchDraft:
        """Normalize validated bounds for the Marketplace port."""
        return replace(
            self, min_price=_cents(self.min_price), max_price=_cents(self.max_price)
        )
