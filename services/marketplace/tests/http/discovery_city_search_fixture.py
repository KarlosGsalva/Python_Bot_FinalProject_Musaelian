"""Test-only Marketplace ASGI fixture sharing city catalog and public search."""

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import cast
from uuid import UUID

from fastapi import FastAPI

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.search import PublicSearch
from marketplace.discovery.domain.criteria import SearchCriteria
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    ListingLocation,
)
from marketplace.discovery.domain.matching import SearchCandidate
from marketplace.discovery.domain.results import (
    SearchPage,
    SearchRequest,
    SearchRow,
    SearchSort,
)
from marketplace.http.app import create_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.application.ports import ListingDraftUnitOfWork
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingCategory, ListingId

_MARKET_TESTS = Path(__file__).resolve().parents[1]
_MEMORY_IDENTITY = run_path(str(_MARKET_TESTS / "identity/in_memory.py"))[
    "InMemoryIdentityUnitOfWork"
]
_MEMORY_CATALOG = run_path(str(_MARKET_TESTS / "discovery/in_memory.py"))[
    "InMemoryCityCatalog"
]
_MEMORY_LISTINGS = run_path(str(_MARKET_TESTS / "listings/in_memory.py"))[
    "InMemoryListingDraftUnitOfWork"
]
_RATE_LIMIT_STORE = run_path(str(_MARKET_TESTS / "identity/fake_rate_limits.py"))[
    "InMemoryRateLimitStore"
]

_ASGI_GW_TOKEN = "asgi-city-gateway-service-token"
_ASGI_VERSIONS = RequiredLegalVersions("terms-v1", "privacy-v1")
_ASGI_NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)


def _candidate(
    listing_uuid: UUID, title: str, amount: str, city: CityCatalogEntry
) -> SearchCandidate:
    return SearchCandidate(
        ListingAvailabilityState(
            ListingId(listing_uuid), ListingStatus.APPROVED, 1, 1, True
        ),
        title,
        "Координаты не указаны (LST-005).",
        RentalPrice(Decimal(amount), Currency.RUB, RentalPeriodUnit.DAY),
        ListingLocation(city.city_id, None),
    )


class _SharedSearchDouble:
    """Test-only search double sharing users and exact UUID catalog map."""

    def __init__(
        self,
        users: dict[TelegramUserId, RegisteredUser],
        cities: dict[CityId, CityCatalogEntry],
        rows: tuple[SearchCandidate, ...],
    ) -> None:
        self.users = users
        self.cities = cities
        self.rows = rows
        self.fetch_calls = 0

    async def get_by_telegram_user_id(
        self, actor_id: TelegramUserId
    ) -> RegisteredUser | None:
        return self.users.get(actor_id)

    async def may_search(self, user_id: UserId) -> bool:
        return True

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        return self.cities.get(city_id)

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        raise AssertionError("list_active must not be called by search")

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        self.fetch_calls += 1
        active_counts = Counter(
            c.name_ru for c in self.cities.values() if c.status is CityStatus.ACTIVE
        )
        items = [
            SearchRow(
                candidate,
                ListingCategory.TOOLS,
                _ASGI_NOW + timedelta(seconds=idx),
                self.cities[candidate.location.city_id],
                active_counts[self.cities[candidate.location.city_id].name_ru] > 1,
                1,
                None,
            )
            for idx, candidate in enumerate(self.rows)
        ]
        return request.fetch_matches(items)


type _SubmittedPrice = tuple[str, str, Decimal | None, Decimal | None]


class _RecordingExecutor:
    """Records submitted search criteria at the executor boundary before fetch."""

    def __init__(
        self,
        public_search: PublicSearch,
        submitted_city_ids: list[UUID | None],
        submitted_keywords: list[tuple[str, ...] | None],
        submitted_prices: list[_SubmittedPrice | None],
    ) -> None:
        self._public_search = public_search
        self._submitted_city_ids = submitted_city_ids
        self._submitted_keywords = submitted_keywords
        self._submitted_prices = submitted_prices

    async def execute(
        self,
        *,
        actor: TrustedTelegramIdentity,
        criteria: SearchCriteria,
        sort: SearchSort = SearchSort.NEWEST,
        limit: int = 5,
        offset: int = 0,
        claimed_telegram_user_id: int | None = None,
    ) -> SearchPage:
        self._submitted_city_ids.append(
            None if criteria.city_id is None else criteria.city_id.value
        )
        self._submitted_keywords.append(
            None if criteria.keyword is None else criteria.keyword.tokens
        )
        price = criteria.price
        self._submitted_prices.append(
            None
            if price is None
            else (
                price.currency.value,
                price.period_unit.value,
                price.min_amount,
                price.max_amount,
            )
        )
        return await self._public_search.execute(
            actor=actor,
            criteria=criteria,
            sort=sort,
            limit=limit,
            offset=offset,
            claimed_telegram_user_id=claimed_telegram_user_id,
        )


class DiscoveryCitySearchScenario:
    """Single test-only FastAPI app serving both cities catalog and POST search."""

    def __init__(
        self,
        actor_id: int,
        username: str | None,
        *,
        kirov_ru_id: UUID,
        kirov_kaluga_id: UUID,
        minsk_by_id: UUID,
        retired_id: UUID,
        merged_id: UUID,
        listing_kirov_ru: UUID,
        listing_kirov_saw: UUID,
        listing_kirov_kaluga: UUID,
        listing_kirov_expensive: UUID,
        listing_minsk: UUID,
    ) -> None:
        kirov_ru = CityCatalogEntry(
            CityId(kirov_ru_id), "RU", "Киров", "Кировская область"
        )
        kirov_kaluga = CityCatalogEntry(
            CityId(kirov_kaluga_id), "RU", "Киров", "Калужская область"
        )
        minsk_by = CityCatalogEntry(
            CityId(minsk_by_id), "BY", "Минск", "Минская область"
        )
        retired = CityCatalogEntry(
            CityId(retired_id),
            "RU",
            "Киров",
            "Архивная область",
            status=CityStatus.RETIRED,
        )
        merged = CityCatalogEntry(
            CityId(merged_id),
            "RU",
            "Киров",
            "Объединённая область",
            status=CityStatus.MERGED,
            merged_into_city_id=kirov_ru.city_id,
        )
        self._cities: dict[CityId, CityCatalogEntry] = {
            c.city_id: c for c in (kirov_ru, kirov_kaluga, minsk_by, retired, merged)
        }
        self._initial_cities: dict[CityId, CityCatalogEntry] = dict(self._cities)
        # Registered actor with NO optional contacts or consent.
        self._users: dict[TelegramUserId, RegisteredUser] = {
            TelegramUserId(actor_id): RegisteredUser(
                user_id=UserId(UUID(int=42)),
                telegram_identity=TrustedTelegramIdentity(
                    TelegramUserId(actor_id), username
                ),
                display_name="Анна",
                terms_acceptance=TermsOfServiceAcceptance("terms-v1", _ASGI_NOW),
                privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
                    "privacy-v1", _ASGI_NOW
                ),
            )
        }
        rows = (
            _candidate(listing_kirov_ru, "Дрель кировская", "200.00", kirov_ru),
            _candidate(listing_kirov_saw, "Пила кировская", "200.00", kirov_ru),
            _candidate(listing_kirov_kaluga, "Дрель калужская", "200.00", kirov_kaluga),
            _candidate(listing_kirov_expensive, "Дрель дорогая", "900.00", kirov_ru),
            _candidate(listing_minsk, "Дрель минская", "150.00", minsk_by),
        )
        self._double = _SharedSearchDouble(self._users, self._cities, rows)
        self.submitted_city_ids: list[UUID | None] = []
        self.submitted_keywords: list[tuple[str, ...] | None] = []
        self.submitted_prices: list[_SubmittedPrice | None] = []
        public_search = PublicSearch(
            identities=self._double,
            access=self._double,
            listings=self._double,
            catalog=CityCatalogService(self._double),
            limits=PreventiveRateLimitService(_RATE_LIMIT_STORE(lambda: _ASGI_NOW)),
            required_versions=_ASGI_VERSIONS,
        )
        executor = _RecordingExecutor(
            public_search,
            self.submitted_city_ids,
            self.submitted_keywords,
            self.submitted_prices,
        )

        def _identities() -> IdentityUnitOfWork:
            return cast(IdentityUnitOfWork, _MEMORY_IDENTITY(self._users))

        def _listing_uow() -> ListingDraftUnitOfWork:
            return cast(
                ListingDraftUnitOfWork,
                _MEMORY_LISTINGS(
                    _identities(), _MEMORY_CATALOG(tuple(self._cities.values())), {}
                ),
            )

        async def _ready() -> None:
            return None

        self.service_token = _ASGI_GW_TOKEN
        self.app: FastAPI = create_app(
            settings=MarketplaceHttpSettings(_ASGI_GW_TOKEN, _ASGI_VERSIONS),
            identity_service=IdentityService(
                _identities,
                user_id_factory=lambda: UserId(UUID(int=99)),
                clock=lambda: _ASGI_NOW,
            ),
            uow_factory=_identities,
            readiness_check=_ready,
            listing_uow_factory=_listing_uow,
            public_search_service=executor,
        )

    @property
    def fetch_calls(self) -> int:
        return self._double.fetch_calls

    def retire_city(self, city_id: UUID) -> None:
        key = CityId(city_id)
        self._cities[key] = replace(
            self._cities[key], status=CityStatus.RETIRED, merged_into_city_id=None
        )

    def merge_city(self, city_id: UUID, target_id: UUID) -> None:
        key = CityId(city_id)
        self._cities[key] = replace(
            self._cities[key],
            status=CityStatus.MERGED,
            merged_into_city_id=CityId(target_id),
        )

    def restore_city(self, city_id: UUID) -> None:
        key = CityId(city_id)
        self._cities[key] = self._initial_cities[key]

    def set_stale_legal(self, telegram_user_id: int) -> None:
        key = TelegramUserId(telegram_user_id)
        self._users[key] = replace(
            self._users[key],
            terms_acceptance=TermsOfServiceAcceptance("terms-v0", _ASGI_NOW),
        )

    def remove_user(self, telegram_user_id: int) -> None:
        self._users.pop(TelegramUserId(telegram_user_id), None)
