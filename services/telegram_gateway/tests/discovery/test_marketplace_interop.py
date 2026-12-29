"""Gateway discovery HTTP client against real Marketplace ASGI discovery routes."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import Protocol
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from telegram_gateway.discovery.application.deep_link import (
    ChannelDeepLinkContinuationService,
)
from telegram_gateway.discovery.application.search import (
    Navigation,
    SearchInteraction,
)
from telegram_gateway.discovery.domain.criteria import SearchDraft, SearchSort
from telegram_gateway.discovery.domain.detail import ChannelDeepLinkScreen
from telegram_gateway.discovery.infrastructure.http_client import (
    HttpDiscoveryGatewayClient,
)
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationRequest,
    GatewayRegistrationState,
    GatewayTelegramActor,
    GatewayUserSummary,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as Code,
)
from telegram_gateway.identity.infrastructure.settings import (
    MarketplaceClientSettings,
)
from telegram_gateway.identity.profile_contract import (
    GatewayLegalRecordsUpdateRequest,
    GatewayProfile,
)
from telegram_gateway.listings.draft_values import (
    GatewayCurrency as Currency,
)
from telegram_gateway.listings.draft_values import (
    GatewayRentalPeriodUnit as Unit,
)

pytestmark = pytest.mark.anyio

TESTS = Path(__file__).resolve().parents[3] / "marketplace/tests"
SEARCH_MOD = run_path(str(TESTS / "http/test_discovery_search.py"))
DETAIL_MOD = run_path(str(TESTS / "http/test_discovery_detail.py"))

SEARCH_ACTOR = GatewayTelegramActor(SEARCH_MOD["ACTOR_ID"], "search_actor")
DETAIL_ACTOR = GatewayTelegramActor(DETAIL_MOD["ACTOR_ID"], "detail_actor")
SEARCH_CITY_ID: UUID = SEARCH_MOD["CITY_UUID"]
SEARCH_LISTING_ID: UUID = SEARCH_MOD["LISTING_UUID"]
DETAIL_LISTING_ID: UUID = DETAIL_MOD["LISTING_UUID"]
NO_COORDS_ID = UUID("00000000-0000-4000-8000-000000000045")
RESTRICTED_ID = UUID("00000000-0000-4000-8000-000000000046")
INACTIVE_ID = UUID("00000000-0000-4000-8000-000000000047")
PENDING_ID = UUID("00000000-0000-4000-8000-000000000048")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class HeaderInspectingASGITransport(httpx.ASGITransport):
    """Inspect status/headers without eagerly reading the raw response stream."""

    def __init__(self, app: FastAPI) -> None:
        super().__init__(app=app)
        self.statuses: list[int] = []
        self.cache_controls: list[str | None] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        assert response.headers.get_list("x-correlation-id") == [
            request.headers["X-Correlation-Id"]
        ]
        self.statuses.append(response.status_code)
        self.cache_controls.append(response.headers.get("Cache-Control"))
        return response


class UserIdRef(Protocol):
    @property
    def value(self) -> UUID: ...


class LegalRecordRef(Protocol):
    @property
    def version(self) -> str: ...


class RegisteredUserRef(Protocol):
    @property
    def user_id(self) -> UserIdRef: ...

    @property
    def display_name(self) -> str: ...

    @property
    def terms_acceptance(self) -> LegalRecordRef | None: ...

    @property
    def privacy_notice_acknowledgment(self) -> LegalRecordRef | None: ...


class DetailDoubleRef(Protocol):
    user: RegisteredUserRef | None


class AppHarness(Protocol):
    @property
    def app(self) -> FastAPI: ...


class DetailHarness(AppHarness, Protocol):
    @property
    def double(self) -> DetailDoubleRef: ...


class HarnessEntryPort:
    def __init__(self, harness: DetailHarness) -> None:
        self._harness = harness

    async def enter(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse:
        user = self._harness.double.user
        if user is None:
            return GatewayEntryResponse(GatewayRegistrationState.UNREGISTERED, None)
        versions = DETAIL_MOD["VERSIONS"]
        current_legal = (
            user.terms_acceptance is not None
            and user.terms_acceptance.version == versions.terms_version
            and user.privacy_notice_acknowledgment is not None
            and user.privacy_notice_acknowledgment.version
            == versions.privacy_notice_version
        )
        summary = GatewayUserSummary(
            user.user_id.value, user.display_name, actor.telegram_username
        )
        if not current_legal:
            return GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, None
            )
        return GatewayEntryResponse(
            GatewayRegistrationState.REGISTERED_CURRENT, summary
        )

    async def register(
        self,
        actor: GatewayTelegramActor,
        request: GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary:
        self._harness.double.user = DETAIL_MOD["USER"]
        user = self._harness.double.user
        return GatewayUserSummary(
            user.user_id.value, request.display_name, actor.telegram_username
        )


class HarnessLegalRenewalPort:
    def __init__(self, harness: DetailHarness) -> None:
        self._harness = harness

    async def update_legal_records(
        self,
        actor: GatewayTelegramActor,
        request: GatewayLegalRecordsUpdateRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayProfile:
        self._harness.double.user = DETAIL_MOD["USER"]
        user = self._harness.double.user
        return GatewayProfile(
            user.user_id.value,
            user.display_name,
            actor.telegram_username,
            registration_state=GatewayRegistrationState.REGISTERED_CURRENT,
            accepted_terms_version=str(request.accepted_terms_version),
            acknowledged_privacy_notice_version=str(
                request.acknowledged_privacy_notice_version
            ),
        )


def search_client(
    harness: AppHarness,
) -> tuple[HttpDiscoveryGatewayClient, HeaderInspectingASGITransport]:
    transport = HeaderInspectingASGITransport(harness.app)
    settings = MarketplaceClientSettings(
        "http://marketplace.test", SEARCH_MOD["GW_TOKEN"]
    )
    return HttpDiscoveryGatewayClient(settings, transport=transport), transport


def detail_client(
    harness: AppHarness,
) -> tuple[HttpDiscoveryGatewayClient, HeaderInspectingASGITransport]:
    transport = HeaderInspectingASGITransport(harness.app)
    settings = MarketplaceClientSettings(
        "http://marketplace.test", DETAIL_MOD["GW_TOKEN"]
    )
    return HttpDiscoveryGatewayClient(settings, transport=transport), transport


async def test_search_interop_free_restricted_absent_coords_and_fresh_reads() -> None:
    harness = SEARCH_MOD["_Harness"]()
    assert harness.double.user.phone is None
    assert harness.double.user.email is None

    candidate_cls = SEARCH_MOD["SearchCandidate"]
    state_cls = SEARCH_MOD["ListingAvailabilityState"]
    status_enum = SEARCH_MOD["ListingStatus"]
    listing_id_cls = SEARCH_MOD["ListingId"]
    location_cls = SEARCH_MOD["ListingLocation"]
    price_cls = SEARCH_MOD["RentalPrice"]
    currency_enum = SEARCH_MOD["Currency"]
    unit_enum = SEARCH_MOD["RentalPeriodUnit"]
    city = SEARCH_MOD["CITY"]

    free_no_coords = candidate_cls(
        state_cls(listing_id_cls(NO_COORDS_ID), status_enum.APPROVED, 1, 1, True),
        "Самокат без координат",
        "Отличный самокат в центре",
        price_cls(Decimal("0.00"), currency_enum.RUB, unit_enum.DAY),
        location_cls(city.city_id, None),
    )
    restricted = candidate_cls(
        state_cls(
            listing_id_cls(RESTRICTED_ID),
            status_enum.APPROVED,
            1,
            1,
            True,
            is_restricted=True,
        ),
        "Скрытый лот",
        "Ограниченное объявление",
        price_cls(Decimal("0.00"), currency_enum.RUB, unit_enum.DAY),
        location_cls(city.city_id, None),
    )
    inactive = candidate_cls(
        state_cls(listing_id_cls(INACTIVE_ID), status_enum.APPROVED, 1, 1, False),
        "Снятый лот",
        "Неактивное объявление",
        price_cls(Decimal("0.00"), currency_enum.RUB, unit_enum.DAY),
        location_cls(city.city_id, None),
    )
    pending = candidate_cls(
        state_cls(
            listing_id_cls(PENDING_ID), status_enum.PENDING_MODERATION, 1, None, True
        ),
        "Лот на модерации",
        "Неодобренное объявление",
        price_cls(Decimal("0.00"), currency_enum.RUB, unit_enum.DAY),
        location_cls(city.city_id, None),
    )
    harness.double.rows = (
        SEARCH_MOD["ROW"],
        free_no_coords,
        restricted,
        inactive,
        pending,
    )

    client, transport = search_client(harness)
    async with client:
        interaction = SearchInteraction(client)

        city_free = SearchDraft(
            telegram_user_id=SEARCH_ACTOR.telegram_user_id,
            city_id=SEARCH_CITY_ID,
            currency=Currency.RUB,
            period_unit=Unit.DAY,
            min_price=Decimal("0"),
            max_price=Decimal("0"),
            limit=5,
        )
        city_view = await interaction.submit(SEARCH_ACTOR, city_free)
        assert city_view.error is None
        assert {item.listing_id for item in city_view.items} == {
            SEARCH_LISTING_ID,
            NO_COORDS_ID,
        }
        assert all(item.amount == Decimal("0.00") for item in city_view.items)
        assert all(item.distance_bucket_km is None for item in city_view.items)

        radius_draft = replace(
            city_free,
            latitude=Decimal(SEARCH_MOD["PRIVATE_CENTER_LAT"]),
            longitude=Decimal(SEARCH_MOD["PRIVATE_CENTER_LON"]),
            radius_km=5,
            sort=SearchSort.DISTANCE_ASC,
        )
        radius_view = await interaction.submit(SEARCH_ACTOR, radius_draft)
        assert radius_view.error is None
        assert [item.listing_id for item in radius_view.items] == [SEARCH_LISTING_ID]
        assert radius_view.items[0].distance_bucket_km == 1

        # Fresh non-cached retry reflects live restriction applied after page 1.
        harness.double.rows = (
            replace(
                SEARCH_MOD["ROW"],
                availability=replace(SEARCH_MOD["STATE"], is_restricted=True),
            ),
            free_no_coords,
        )
        assert radius_view.state is not None
        refreshed = await interaction.navigate(
            SEARCH_ACTOR, radius_view.state, Navigation.RETRY
        )
        assert refreshed.error is None
        assert refreshed.items == ()
        assert "не найдено" in refreshed.message

    assert transport.statuses == [200, 200, 200]


async def test_search_interop_access_gates_and_fail_closed_rate_limits() -> None:
    harness = SEARCH_MOD["_Harness"]()
    client, _ = search_client(harness)
    browse = SearchDraft(telegram_user_id=SEARCH_ACTOR.telegram_user_id)
    radius = replace(
        browse,
        latitude=Decimal(SEARCH_MOD["PRIVATE_CENTER_LAT"]),
        longitude=Decimal(SEARCH_MOD["PRIVATE_CENTER_LON"]),
        radius_km=5,
    )

    async with client:
        interaction = SearchInteraction(client)

        harness.double.user = None
        unreg = await interaction.submit(SEARCH_ACTOR, browse)
        assert unreg.error is Code.UNREGISTERED
        assert "/start" in unreg.message

        harness.double.user = replace(
            SEARCH_MOD["USER"],
            terms_acceptance=SEARCH_MOD["TermsOfServiceAcceptance"](
                "terms-old", SEARCH_MOD["NOW"]
            ),
        )
        stale_legal = await interaction.submit(SEARCH_ACTOR, browse)
        assert stale_legal.error is Code.LEGAL_RECORDS_REQUIRED

        harness.double.user = SEARCH_MOD["USER"]
        harness.double.allowed = False
        denied = await interaction.submit(SEARCH_ACTOR, browse)
        assert denied.error is Code.FORBIDDEN

        # Non-radius search quota is 30/60s fail-closed (3 prior calls consumed 3).
        harness.double.allowed = True
        for _ in range(27):
            ok = await interaction.submit(SEARCH_ACTOR, browse)
            assert ok.error is None
        limited = await interaction.submit(SEARCH_ACTOR, browse)
        assert limited.error is Code.RATE_LIMITED
        assert "часто" in limited.message

        # Radius search quota is independent 5/60s fail-closed.
        for _ in range(5):
            ok_rad = await interaction.submit(SEARCH_ACTOR, radius)
            assert ok_rad.error is None
        limited_rad = await interaction.submit(SEARCH_ACTOR, radius)
        assert limited_rad.error is Code.RATE_LIMITED

        # Window reset restores access; limiter outage fails closed with 503.
        harness.now += timedelta(seconds=60)
        recovered = await interaction.submit(SEARCH_ACTOR, browse)
        assert recovered.error is None

        harness.store.unavailable = True
        outage = await interaction.submit(SEARCH_ACTOR, browse)
        assert outage.error is Code.UNAVAILABLE
        assert outage.state is not None and outage.state.draft == browse


async def test_detail_interop_deep_link_access_fresh_reads_and_rate_limits() -> None:
    harness = DETAIL_MOD["_Harness"]()
    assert harness.double.user.phone is None
    assert harness.double.user.email is None
    client, transport = detail_client(harness)

    async with client:
        service = ChannelDeepLinkContinuationService(
            entry=EntryInteractionService(HarnessEntryPort(harness)),
            legal_renewal=HarnessLegalRenewalPort(harness),
            detail=client,
        )

        # Unregistered -> complete registration -> fresh public detail read.
        harness.double.user = None
        reg_prompt = await service.open_listing_link(DETAIL_ACTOR, DETAIL_LISTING_ID)
        assert reg_prompt.screen is ChannelDeepLinkScreen.REGISTRATION_REQUIRED
        assert reg_prompt.continuation is not None
        after_reg = await service.complete_registration(
            DETAIL_ACTOR,
            reg_prompt.continuation,
            display_name="Detail User",
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
        )
        assert after_reg.screen is ChannelDeepLinkScreen.LISTING_DETAIL
        assert after_reg.detail is not None
        assert after_reg.detail.listing_id == DETAIL_LISTING_ID
        assert after_reg.detail.amount == Decimal("0.00")
        assert after_reg.detail.photo_positions == (0, 1)
        assert transport.cache_controls[-1] == "no-store"

        # Stale legal acceptance on direct detail call returns distinct code.
        harness.double.user = replace(
            DETAIL_MOD["USER"],
            terms_acceptance=DETAIL_MOD["TermsOfServiceAcceptance"](
                "terms-old", DETAIL_MOD["NOW"]
            ),
        )
        with pytest.raises(GatewayContractError) as stale_err:
            await client.get_public_listing_detail(DETAIL_ACTOR, DETAIL_LISTING_ID)
        assert stale_err.value.code is Code.LEGAL_RECORDS_REQUIRED

        # Stale legal -> renewal -> authorization revoked before detail read.
        legal_prompt = await service.open_listing_link(DETAIL_ACTOR, DETAIL_LISTING_ID)
        assert legal_prompt.screen is ChannelDeepLinkScreen.LEGAL_UPDATE_REQUIRED
        assert legal_prompt.continuation is not None
        harness.double.allowed = False
        revoked = await service.complete_legal_renewal(
            DETAIL_ACTOR,
            legal_prompt.continuation,
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
        )
        assert revoked.screen is ChannelDeepLinkScreen.ERROR
        assert revoked.error_code is Code.FORBIDDEN

        # Fresh read sees live restriction -> uniform unavailable outcome.
        harness.double.allowed = True
        restricted_listing = replace(DETAIL_MOD["LISTING"], is_restricted=True)
        harness.double.snapshot = replace(
            DETAIL_MOD["CURRENT"], listing=restricted_listing
        )
        unavailable = await service.open_listing_link(DETAIL_ACTOR, DETAIL_LISTING_ID)
        assert unavailable.screen is ChannelDeepLinkScreen.LISTING_UNAVAILABLE
        assert unavailable.message == "Объявление сейчас недоступно."

        # Restore eligible snapshot and verify 30/60s fail-closed detail rate limit
        # (4 prior detail HTTP calls consumed: 1 ok, 1 stale legal, 1 forbidden, 1 404).
        harness.double.snapshot = DETAIL_MOD["CURRENT"]
        for _ in range(26):
            detail = await client.get_public_listing_detail(
                DETAIL_ACTOR, DETAIL_LISTING_ID
            )
            assert detail is not None and detail.listing_id == DETAIL_LISTING_ID

        limited = await service.open_listing_link(DETAIL_ACTOR, DETAIL_LISTING_ID)
        assert limited.screen is ChannelDeepLinkScreen.ERROR
        assert limited.error_code is Code.RATE_LIMITED

        # Window reset + limiter outage -> 503 UNAVAILABLE.
        harness.now += timedelta(seconds=60)
        harness.store.unavailable = True
        outage = await service.open_listing_link(DETAIL_ACTOR, DETAIL_LISTING_ID)
        assert outage.screen is ChannelDeepLinkScreen.ERROR
        assert outage.error_code is Code.UNAVAILABLE
