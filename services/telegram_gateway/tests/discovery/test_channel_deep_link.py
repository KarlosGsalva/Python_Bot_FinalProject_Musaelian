"""Channel deep-link registration/legal continuation and fresh detail reads (PUB-12)."""

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from telegram_gateway.discovery.application.deep_link import (
    ChannelDeepLinkContinuationService,
)
from telegram_gateway.discovery.domain.detail import (
    ChannelDeepLinkScreen,
    ChannelDeepLinkView,
    DeepLinkContinuationState,
    PublicListingDetail,
    clear_entry_continuation,
    is_valid_continuation_state,
)
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayAdminPermission,
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationRequest,
    GatewayRegistrationState,
    GatewayTelegramActor,
    GatewayUserSummary,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as ErrorCode,
)
from telegram_gateway.identity.domain.navigation import (
    EntryNavigationView,
    NavigationAction,
    NavigationOption,
    NavigationScreen,
    build_entry_view,
)
from telegram_gateway.identity.profile_contract import (
    GATEWAY_UNSET,
    GatewayDirectContactDisclosure,
    GatewayDisclosureAction,
    GatewayLegalRecordsUpdateRequest,
    GatewayProfile,
)
from telegram_gateway.listings.draft_values import (
    GatewayContactMode,
    GatewayCurrency,
    GatewayListingCategory,
    GatewayRentalPeriodUnit,
)

ACTOR = GatewayTelegramActor(101, "renter_user")
OTHER_ACTOR = GatewayTelegramActor(202, "other_user")
USER_ID = UUID(int=1001)
LISTING_ID = UUID(int=5001)
OTHER_LISTING_ID = UUID(int=5002)
CREATED_AT = datetime(2026, 2, 1, 10, 0, tzinfo=UTC)
UPDATED_AT = datetime(2026, 2, 2, 12, 30, tzinfo=UTC)

USER_SUMMARY = GatewayUserSummary(
    user_id=USER_ID,
    display_name="Анна Смирнова",
    telegram_username="renter_user",
)
VALID_DETAIL = PublicListingDetail(
    listing_id=LISTING_ID,
    title="Дрель ударная Makita",
    description="Исправная ударная дрель в кейсе.\nКомплект сверел прилагается.",
    rental_terms="Самовывоз по договорённости.\tВозврат в чистом виде.",
    category=GatewayListingCategory.TOOLS,
    amount=Decimal("500.00"),
    currency=GatewayCurrency.RUB,
    period_unit=GatewayRentalPeriodUnit.DAY,
    city_label="Казань, Республика Татарстан",
    photo_positions=(0, 1),
    contact_mode=GatewayContactMode.IN_BOT_ONLY,
    created_at=CREATED_AT,
    updated_at=UPDATED_AT,
)


class _SpoofedInt(int):
    def __eq__(self, other: object) -> bool:
        return True

    def __hash__(self) -> int:
        return int.__hash__(self)


class _StrSubclass(str):
    pass


class _UuidSubclass(UUID):
    pass


class _ActorSubclass(GatewayTelegramActor):
    pass


class _DetailSubclass(PublicListingDetail):
    pass


class _StateSubclass(DeepLinkContinuationState):
    pass


class _ProfileSubclass(GatewayProfile):
    pass


class _RaisingStateSubclass(DeepLinkContinuationState):
    @property
    def telegram_user_id(self) -> int:
        raise ValueError("unexpected state telegram_user_id read")

    @property
    def listing_id(self) -> UUID:
        raise ValueError("unexpected state listing_id read")


class _RaisingActorSubclass(GatewayTelegramActor):
    @property
    def telegram_user_id(self) -> int:
        raise ValueError("unexpected actor telegram_user_id read")


class _RaisingUuidSubclass(UUID):
    @property
    def int(self) -> object:
        raise ValueError("unexpected uuid int read")


class _RaisingObject:
    @property
    def telegram_user_id(self) -> int:
        raise ValueError("unexpected arbitrary object read")


class _RaisingUserSummarySubclass(GatewayUserSummary):
    @property
    def user_id(self) -> UUID:
        raise ValueError("unexpected summary user_id read")

    @property
    def permissions(self) -> frozenset[GatewayAdminPermission]:
        raise ValueError("unexpected summary permissions read")


class _RaisingEntryResponseSubclass(GatewayEntryResponse):
    @property
    def state(self) -> GatewayRegistrationState:
        raise ValueError("unexpected entry response state read")

    @property
    def user(self) -> GatewayUserSummary | None:
        raise ValueError("unexpected entry response user read")


class _PermissionsProbe:
    def __init__(self) -> None:
        self.checks = 0

    def __contains__(self, item: object) -> bool:
        self.checks += 1
        return True

    def __iter__(self) -> Iterator[GatewayAdminPermission]:
        self.checks += 1
        return iter(())


class _FrozensetProbe(frozenset[GatewayAdminPermission]):
    checks: int

    def __new__(cls, items: tuple[GatewayAdminPermission, ...]) -> _FrozensetProbe:
        obj = super().__new__(cls, items)
        obj.checks = 0
        return obj

    def __contains__(self, item: object) -> bool:
        self.checks += 1
        return super().__contains__(item)

    def __iter__(self) -> Iterator[GatewayAdminPermission]:
        self.checks += 1
        return super().__iter__()


class _EqProbe:
    def __init__(self) -> None:
        self.checks = 0

    def __hash__(self) -> int:
        return hash(GatewayAdminPermission.MODERATE_LISTINGS)

    def __eq__(self, other: object) -> bool:
        self.checks += 1
        return False


class _RaisingEntryViewSubclass(EntryNavigationView):
    @property
    def screen(self) -> NavigationScreen:
        raise ValueError("unexpected entry screen read")


class _RaisingOptionSubclass(NavigationOption):
    @property
    def action(self) -> NavigationAction:
        raise ValueError("unexpected option action read")


class _FakeIdentityPort:
    def __init__(
        self,
        *,
        enter_responses: list[GatewayEntryResponse | ErrorCode] | None = None,
        register_responses: list[GatewayUserSummary | ErrorCode] | None = None,
    ) -> None:
        self._enter = iter(enter_responses or [])
        self._register = iter(register_responses or [])
        self.enter_calls: list[tuple[GatewayTelegramActor, str | None]] = []
        self.register_calls: list[
            tuple[GatewayTelegramActor, GatewayRegistrationRequest, str | None]
        ] = []

    async def enter(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse:
        self.enter_calls.append((actor, correlation_id))
        outcome = next(self._enter)
        if isinstance(outcome, ErrorCode):
            raise GatewayContractError(outcome, correlation_id="secret-enter-cid")
        return outcome

    async def register(
        self,
        actor: GatewayTelegramActor,
        request: GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary:
        self.register_calls.append((actor, request, correlation_id))
        outcome = next(self._register)
        if isinstance(outcome, ErrorCode):
            raise GatewayContractError(outcome, correlation_id="secret-reg-cid")
        return outcome


class _FakeLegalRenewalPort:
    def __init__(self, *responses: GatewayProfile | ErrorCode | object) -> None:
        self._responses = iter(responses)
        self.calls: list[
            tuple[GatewayTelegramActor, GatewayLegalRecordsUpdateRequest, str | None]
        ] = []

    async def update_legal_records(
        self,
        actor: GatewayTelegramActor,
        request: GatewayLegalRecordsUpdateRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayProfile:
        self.calls.append((actor, request, correlation_id))
        outcome = next(self._responses)
        if isinstance(outcome, ErrorCode):
            raise GatewayContractError(outcome, correlation_id="secret-legal-cid")
        return cast(GatewayProfile, outcome)


class _FakeDetailPort:
    def __init__(
        self, *responses: PublicListingDetail | None | ErrorCode | object
    ) -> None:
        self._responses = iter(responses)
        self.calls: list[tuple[GatewayTelegramActor, UUID, str | None]] = []

    async def get_public_listing_detail(
        self,
        actor: GatewayTelegramActor,
        listing_id: UUID,
        *,
        correlation_id: str | None = None,
    ) -> PublicListingDetail | None:
        self.calls.append((actor, listing_id, correlation_id))
        outcome = next(self._responses)
        if isinstance(outcome, ErrorCode):
            raise GatewayContractError(outcome, correlation_id="secret-detail-cid")
        return cast(PublicListingDetail | None, outcome)


class _MutableMarketplaceDetailPort:
    """Fake Marketplace detail backend whose current eligibility can change mid-flow."""

    def __init__(self, detail: PublicListingDetail | None) -> None:
        self.current_detail: PublicListingDetail | None = detail
        self.error: ErrorCode | None = None
        self.calls: list[tuple[GatewayTelegramActor, UUID, str | None]] = []

    async def get_public_listing_detail(
        self,
        actor: GatewayTelegramActor,
        listing_id: UUID,
        *,
        correlation_id: str | None = None,
    ) -> PublicListingDetail | None:
        self.calls.append((actor, listing_id, correlation_id))
        if self.error is not None:
            raise GatewayContractError(self.error, correlation_id="secret-mutable-cid")
        return self.current_detail


class _StubEntryService:
    def __init__(
        self,
        *,
        start_view: object = None,
        register_view: object = None,
    ) -> None:
        self._start_view = start_view
        self._register_view = register_view

    async def handle_start(
        self,
        actor: GatewayTelegramActor,
        *,
        pending_deep_link: str | None = None,
        correlation_id: str | None = None,
    ) -> EntryNavigationView:
        return cast(EntryNavigationView, self._start_view)

    async def submit_registration(
        self,
        actor: GatewayTelegramActor,
        *,
        display_name: str,
        accepted_terms_version: str,
        acknowledged_privacy_notice_version: str,
        pending_deep_link: str | None = None,
        correlation_id: str | None = None,
    ) -> EntryNavigationView:
        return cast(EntryNavigationView, self._register_view)


def _service(
    identity: _FakeIdentityPort,
    legal: _FakeLegalRenewalPort | None = None,
    detail: _FakeDetailPort | _MutableMarketplaceDetailPort | None = None,
) -> ChannelDeepLinkContinuationService:
    return ChannelDeepLinkContinuationService(
        entry=EntryInteractionService(identity),
        legal_renewal=legal or _FakeLegalRenewalPort(),
        detail=detail or _FakeDetailPort(),
    )


def _profile(
    *,
    state: GatewayRegistrationState = GatewayRegistrationState.REGISTERED_CURRENT,
    terms: str | None = "terms-v2",
    privacy: str | None = "privacy-v2",
    phone: str | None = None,
    email: str | None = None,
    disclosure: GatewayDirectContactDisclosure | None = None,
) -> GatewayProfile:
    return GatewayProfile(
        user_id=USER_ID,
        display_name="Анна Смирнова",
        telegram_username=None,
        phone=phone,
        email=email,
        registration_state=state,
        accepted_terms_version=terms,
        acknowledged_privacy_notice_version=privacy,
        direct_contact_disclosure=disclosure,
    )


def test_registration_continuation_returns_fresh_detail_without_optional_contacts() -> (
    None
):
    free_detail = replace(VALID_DETAIL, amount=Decimal("0.00"), photo_positions=())
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(GatewayRegistrationState.UNREGISTERED, None)
        ],
        register_responses=[USER_SUMMARY],
    )
    detail_port = _FakeDetailPort(free_detail)
    service = _service(identity, detail=detail_port)

    opened = asyncio.run(
        service.open_listing_link(ACTOR, LISTING_ID, correlation_id="cid-open")
    )
    assert opened.screen is ChannelDeepLinkScreen.REGISTRATION_REQUIRED
    assert opened.detail is None
    assert opened.error_code is None
    assert opened.entry_view is not None
    assert opened.entry_view.screen is NavigationScreen.REGISTRATION_REQUIRED
    assert opened.entry_view.pending_deep_link == str(LISTING_ID)
    assert opened.continuation == DeepLinkContinuationState(
        ACTOR.telegram_user_id, LISTING_ID
    )
    assert detail_port.calls == []

    completed = asyncio.run(
        service.complete_registration(
            ACTOR,
            opened.continuation,
            display_name="Анна Смирнова",
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
            correlation_id="cid-reg",
        )
    )
    assert completed.screen is ChannelDeepLinkScreen.LISTING_DETAIL
    assert completed.detail == free_detail
    assert completed.entry_view is None
    assert completed.continuation is None
    assert completed.error_code is None
    assert identity.enter_calls == [(ACTOR, "cid-open")]
    assert identity.register_calls == [
        (
            ACTOR,
            GatewayRegistrationRequest("Анна Смирнова", "terms-v1", "privacy-v1"),
            "cid-reg",
        )
    ]
    assert detail_port.calls == [(ACTOR, LISTING_ID, "cid-reg")]


@pytest.mark.parametrize("ineligible_outcome", [None, ErrorCode.NOT_FOUND])
def test_ac_pub_22_eligibility_loss_during_registration_returns_uniform_unavailable(
    ineligible_outcome: None | ErrorCode,
) -> None:
    """Explicit AC-PUB-22 check: listing eligible at open loses LST-005 during registration."""
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(GatewayRegistrationState.UNREGISTERED, None)
        ],
        register_responses=[USER_SUMMARY],
    )
    market_detail = _MutableMarketplaceDetailPort(VALID_DETAIL)
    service = _service(identity, detail=market_detail)

    opened = asyncio.run(
        service.open_listing_link(ACTOR, LISTING_ID, correlation_id="cid-1")
    )
    assert opened.screen is ChannelDeepLinkScreen.REGISTRATION_REQUIRED
    assert opened.detail is None
    assert opened.continuation is not None
    assert market_detail.calls == []

    # Listing loses LST-005 eligibility (unpublished / restricted / deleted / edited) mid-flow.
    if ineligible_outcome is None:
        market_detail.current_detail = None
    else:
        market_detail.error = ineligible_outcome

    completed = asyncio.run(
        service.complete_registration(
            ACTOR,
            opened.continuation,
            display_name="Анна Смирнова",
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
            correlation_id="cid-2",
        )
    )
    assert completed.screen is ChannelDeepLinkScreen.LISTING_UNAVAILABLE
    assert completed.detail is None
    assert completed.entry_view is None
    assert completed.continuation is None
    assert completed.error_code is None
    assert market_detail.calls == [(ACTOR, LISTING_ID, "cid-2")]
    assert "недоступ" in completed.message.lower()
    for forbidden_leak in (
        VALID_DETAIL.title,
        "удал",
        "модерац",
        "огранич",
        "secret-mutable-cid",
    ):
        assert forbidden_leak not in completed.message.lower()


def test_eligibility_loss_during_legal_renewal_returns_uniform_unavailable() -> None:
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, None
            )
        ]
    )
    legal = _FakeLegalRenewalPort(_profile())
    market_detail = _MutableMarketplaceDetailPort(VALID_DETAIL)
    service = _service(identity, legal=legal, detail=market_detail)

    opened = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
    assert opened.screen is ChannelDeepLinkScreen.LEGAL_UPDATE_REQUIRED
    assert opened.continuation is not None
    assert market_detail.calls == []

    # Listing becomes unavailable while user reviews updated legal documents.
    market_detail.current_detail = None
    completed = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            opened.continuation,
            accepted_terms_version="terms-v2",
            acknowledged_privacy_notice_version="privacy-v2",
        )
    )
    assert completed.screen is ChannelDeepLinkScreen.LISTING_UNAVAILABLE
    assert completed.detail is None
    assert completed.entry_view is None
    assert completed.continuation is None
    assert market_detail.calls == [(ACTOR, LISTING_ID, None)]


def test_registered_current_actor_loads_detail_directly_without_retaining_entry_view() -> (
    None
):
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            )
        ]
    )
    detail_port = _FakeDetailPort(VALID_DETAIL)
    service = _service(identity, detail=detail_port)

    view = asyncio.run(
        service.open_listing_link(ACTOR, LISTING_ID, correlation_id="cid-direct")
    )
    assert view.screen is ChannelDeepLinkScreen.LISTING_DETAIL
    assert view.detail == VALID_DETAIL
    assert view.entry_view is None
    assert view.continuation is None
    assert view.error_code is None
    assert detail_port.calls == [(ACTOR, LISTING_ID, "cid-direct")]


@pytest.mark.parametrize(
    ("terms", "privacy"),
    [
        (None, "privacy-v2"),
        ("terms-v2", None),
        (GATEWAY_UNSET, "privacy-v2"),
        ("terms-v2", GATEWAY_UNSET),
        (123, "privacy-v2"),
        ("terms-v2", 456),
        (_StrSubclass("terms-v2"), "privacy-v2"),
        ("terms-v2", _StrSubclass("privacy-v2")),
        ("", "privacy-v2"),
        ("   ", "privacy-v2"),
        ("terms-v2", "   "),
        ("terms\nv2", "privacy-v2"),
        ("terms-v2", "privacy\rv2"),
        ("terms\x00v2", "privacy-v2"),
        ("terms-v2", "privacy\u2028v2"),
        ("terms\ud800v2", "privacy-v2"),
    ],
)
def test_p12_01_legal_renewal_rejects_invalid_or_withdrawing_versions_before_port(
    terms: object, privacy: object
) -> None:
    identity = _FakeIdentityPort()
    legal = _FakeLegalRenewalPort()
    detail_port = _FakeDetailPort()
    service = _service(identity, legal=legal, detail=detail_port)
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)

    view = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            state,
            accepted_terms_version=cast(str, terms),
            acknowledged_privacy_notice_version=cast(str, privacy),
            correlation_id="cid-bad-legal",
        )
    )
    assert view.screen is ChannelDeepLinkScreen.ERROR
    assert view.error_code is ErrorCode.VALIDATION_ERROR
    assert view.entry_view is None
    assert view.detail is None
    assert view.continuation == state
    assert legal.calls == []
    assert detail_port.calls == []


@pytest.mark.parametrize(
    "disclosure",
    [
        None,
        GatewayDirectContactDisclosure(GatewayDisclosureAction.WITHDRAWN, "disc-v1"),
    ],
)
def test_p12_01_legal_renewal_succeeds_without_contacts_or_disclosure_and_hides_profile(
    disclosure: GatewayDirectContactDisclosure | None,
) -> None:
    identity = _FakeIdentityPort()
    profile = _profile(
        terms="terms-v2",
        privacy="privacy-v2",
        phone="+79991112233",
        email="private@example.com",
        disclosure=disclosure,
    )
    legal = _FakeLegalRenewalPort(profile)
    detail_port = _FakeDetailPort(VALID_DETAIL)
    service = _service(identity, legal=legal, detail=detail_port)
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)

    view = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            state,
            accepted_terms_version="  terms-v2  ",
            acknowledged_privacy_notice_version="  privacy-v2 ",
            correlation_id="cid-renew",
        )
    )
    assert view.screen is ChannelDeepLinkScreen.LISTING_DETAIL
    assert view.detail == VALID_DETAIL
    assert view.entry_view is None
    assert view.continuation is None
    assert legal.calls == [
        (
            ACTOR,
            GatewayLegalRecordsUpdateRequest("terms-v2", "privacy-v2"),
            "cid-renew",
        )
    ]
    assert detail_port.calls == [(ACTOR, LISTING_ID, "cid-renew")]
    for secret in ("+79991112233", "private@example.com", "cid-renew", "Анна Смирнова"):
        assert secret not in view.message and secret not in repr(view)


def test_p12_01_legal_renewal_requiring_newer_records_withholds_detail() -> None:
    identity = _FakeIdentityPort()
    legal = _FakeLegalRenewalPort(
        _profile(
            state=GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS,
            terms="terms-v2",
            privacy=None,
        )
    )
    detail_port = _FakeDetailPort()
    service = _service(identity, legal=legal, detail=detail_port)
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)

    view = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            state,
            accepted_terms_version="terms-v2",
            acknowledged_privacy_notice_version="privacy-v2",
        )
    )
    assert view.screen is ChannelDeepLinkScreen.LEGAL_UPDATE_REQUIRED
    assert view.entry_view is not None
    assert view.entry_view.screen is NavigationScreen.LEGAL_UPDATE_REQUIRED
    assert view.entry_view.pending_deep_link == str(LISTING_ID)
    assert view.detail is None
    assert view.continuation == state
    assert detail_port.calls == []


@pytest.mark.parametrize(
    "bad_profile",
    [
        None,
        "not-a-profile",
        object.__new__(GatewayProfile),
        _ProfileSubclass(
            user_id=USER_ID,
            display_name="Анна",
            registration_state=GatewayRegistrationState.REGISTERED_CURRENT,
            accepted_terms_version="terms-v2",
            acknowledged_privacy_notice_version="privacy-v2",
        ),
        replace(_profile(), user_id=cast(UUID, "not-uuid")),
        replace(_profile(), user_id=object.__new__(UUID)),
        replace(_profile(), user_id=_UuidSubclass(int=1001)),
        replace(_profile(), display_name="   "),
        replace(_profile(), display_name="А" * 101),
        replace(_profile(), display_name="Анна\nСмирнова"),
        replace(_profile(), display_name=_StrSubclass("Анна")),
        replace(_profile(), registration_state=GatewayRegistrationState.UNREGISTERED),
        replace(
            _profile(),
            registration_state=cast(GatewayRegistrationState, "REGISTERED_CURRENT"),
        ),
        replace(_profile(), accepted_terms_version=None),
        replace(_profile(), acknowledged_privacy_notice_version=None),
        replace(_profile(), accepted_terms_version="terms-v1"),
        replace(_profile(), acknowledged_privacy_notice_version="privacy-v1"),
        replace(_profile(), accepted_terms_version=_StrSubclass("terms-v2")),
        replace(
            _profile(
                state=GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS,
                terms="   ",
                privacy="privacy-v2",
            )
        ),
        replace(
            _profile(
                state=GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS,
                terms="terms-v2",
                privacy="privacy\nv2",
            )
        ),
    ],
)
def test_p12_01_malformed_or_inconsistent_renewal_profile_fails_closed(
    bad_profile: object,
) -> None:
    legal = _FakeLegalRenewalPort(bad_profile)
    detail_port = _FakeDetailPort()
    service = _service(_FakeIdentityPort(), legal=legal, detail=detail_port)
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)

    view = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            state,
            accepted_terms_version="terms-v2",
            acknowledged_privacy_notice_version="privacy-v2",
        )
    )
    assert view.screen is ChannelDeepLinkScreen.ERROR
    assert view.error_code is ErrorCode.INVALID_RESPONSE
    assert view.detail is None
    assert view.entry_view is None
    assert view.continuation == state
    assert detail_port.calls == []


def test_p12_02_generic_forbidden_after_registration_and_recovery_via_retry_continuation() -> (
    None
):
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(GatewayRegistrationState.UNREGISTERED, None),
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, None
            ),
        ],
        register_responses=[USER_SUMMARY],
    )
    legal = _FakeLegalRenewalPort(_profile(terms="terms-v3", privacy="privacy-v3"))
    detail_port = _FakeDetailPort(ErrorCode.FORBIDDEN, VALID_DETAIL)
    service = _service(identity, legal=legal, detail=detail_port)

    opened = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
    assert opened.continuation is not None

    denied = asyncio.run(
        service.complete_registration(
            ACTOR,
            opened.continuation,
            display_name="Анна Смирнова",
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
        )
    )
    assert denied.screen is ChannelDeepLinkScreen.ERROR
    assert denied.error_code is ErrorCode.FORBIDDEN
    assert denied.detail is None
    assert denied.entry_view is None
    assert denied.continuation == opened.continuation
    # Generic safe Russian denial must not assume/imply which SRC-06 cause fired.
    for specific_claim in ("лимит", "услови", "конфиденциаль", "secret-detail-cid"):
        assert specific_claim not in denied.message.lower()

    # retry_continuation runs a fresh entry check -> discovers legal renewal needed -> renews -> loads detail.
    retried = asyncio.run(
        service.retry_continuation(
            ACTOR, denied.continuation, correlation_id="cid-retry"
        )
    )
    assert retried.screen is ChannelDeepLinkScreen.LEGAL_UPDATE_REQUIRED
    assert retried.detail is None
    assert retried.continuation == denied.continuation
    assert len(identity.enter_calls) == 2
    assert identity.enter_calls[-1] == (ACTOR, "cid-retry")
    assert len(detail_port.calls) == 1

    recovered = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            retried.continuation,
            accepted_terms_version="terms-v3",
            acknowledged_privacy_notice_version="privacy-v3",
            correlation_id="cid-recover",
        )
    )
    assert recovered.screen is ChannelDeepLinkScreen.LISTING_DETAIL
    assert recovered.detail == VALID_DETAIL
    assert recovered.continuation is None
    assert detail_port.calls[-1] == (ACTOR, LISTING_ID, "cid-recover")


def test_p12_02_generic_forbidden_after_legal_renewal_stays_safe_or_recovers_on_retry() -> (
    None
):
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            ),
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            ),
        ]
    )
    legal = _FakeLegalRenewalPort(_profile())
    detail_port = _FakeDetailPort(
        ErrorCode.FORBIDDEN, ErrorCode.FORBIDDEN, VALID_DETAIL
    )
    service = _service(identity, legal=legal, detail=detail_port)
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)

    denied = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            state,
            accepted_terms_version="terms-v2",
            acknowledged_privacy_notice_version="privacy-v2",
        )
    )
    assert denied.screen is ChannelDeepLinkScreen.ERROR
    assert denied.error_code is ErrorCode.FORBIDDEN
    assert denied.detail is None
    assert denied.entry_view is None
    assert denied.continuation == state

    still_denied = asyncio.run(service.retry_continuation(ACTOR, denied.continuation))
    assert still_denied.screen is ChannelDeepLinkScreen.ERROR
    assert still_denied.error_code is ErrorCode.FORBIDDEN
    assert still_denied.continuation == state

    granted = asyncio.run(service.retry_continuation(ACTOR, still_denied.continuation))
    assert granted.screen is ChannelDeepLinkScreen.LISTING_DETAIL
    assert granted.detail == VALID_DETAIL
    assert granted.continuation is None
    assert len(identity.enter_calls) == 2
    assert len(detail_port.calls) == 3


def test_detail_unregistered_and_retryable_errors_preserve_continuation() -> None:
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            ),
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            ),
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            ),
        ]
    )
    detail_port = _FakeDetailPort(
        ErrorCode.UNREGISTERED,
        ErrorCode.UNAVAILABLE,
        ErrorCode.UNAUTHORIZED_SERVICE,
    )
    service = _service(identity, detail=detail_port)

    unregistered = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
    assert unregistered.screen is ChannelDeepLinkScreen.REGISTRATION_REQUIRED
    assert unregistered.entry_view is not None
    assert unregistered.entry_view.pending_deep_link == str(LISTING_ID)
    assert unregistered.continuation == DeepLinkContinuationState(
        ACTOR.telegram_user_id, LISTING_ID
    )

    for expected_code in (ErrorCode.UNAVAILABLE, ErrorCode.UNAUTHORIZED_SERVICE):
        failed = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
        assert failed.screen is ChannelDeepLinkScreen.ERROR
        assert failed.error_code is expected_code
        assert failed.detail is None
        assert failed.entry_view is None
        assert failed.continuation == DeepLinkContinuationState(
            ACTOR.telegram_user_id, LISTING_ID
        )
        assert "secret-detail-cid" not in failed.message


def test_uniform_unavailable_for_none_and_not_found() -> None:
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            ),
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            ),
        ]
    )
    detail_port = _FakeDetailPort(None, ErrorCode.NOT_FOUND)
    service = _service(identity, detail=detail_port)

    from_none = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
    from_not_found = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))

    assert from_none == from_not_found
    assert from_none.screen is ChannelDeepLinkScreen.LISTING_UNAVAILABLE
    assert from_none.detail is None
    assert from_none.entry_view is None
    assert from_none.continuation is None
    assert from_none.error_code is None


@pytest.mark.parametrize(
    "bad_detail",
    [
        "not-a-detail",
        object.__new__(PublicListingDetail),
        _DetailSubclass(
            listing_id=LISTING_ID,
            title=VALID_DETAIL.title,
            description=VALID_DETAIL.description,
            rental_terms=VALID_DETAIL.rental_terms,
            category=VALID_DETAIL.category,
            amount=VALID_DETAIL.amount,
            currency=VALID_DETAIL.currency,
            period_unit=VALID_DETAIL.period_unit,
            city_label=VALID_DETAIL.city_label,
            photo_positions=VALID_DETAIL.photo_positions,
            contact_mode=VALID_DETAIL.contact_mode,
            created_at=CREATED_AT,
            updated_at=UPDATED_AT,
        ),
        replace(VALID_DETAIL, listing_id=OTHER_LISTING_ID),
        replace(VALID_DETAIL, listing_id=object.__new__(UUID)),
        replace(VALID_DETAIL, listing_id=_UuidSubclass(int=5001)),
        replace(VALID_DETAIL, title="Аб"),
        replace(VALID_DETAIL, title="А" * 121),
        replace(VALID_DETAIL, title=" Дрель"),
        replace(VALID_DETAIL, title="Дрель\nMakita"),
        replace(VALID_DETAIL, description="Коротко"),
        replace(VALID_DETAIL, description="Д" * 4001),
        replace(VALID_DETAIL, description=" Длинное описание тут"),
        replace(VALID_DETAIL, description="Описание\x00с нулём и текстом"),
        replace(VALID_DETAIL, description="Описание\rс переносом текста"),
        replace(VALID_DETAIL, rental_terms=""),
        replace(VALID_DETAIL, rental_terms="У" * 2001),
        replace(VALID_DETAIL, rental_terms=" Самовывоз"),
        replace(VALID_DETAIL, rental_terms="Условия\u2028аренды"),
        replace(VALID_DETAIL, category=cast(GatewayListingCategory, "TOOLS")),
        replace(VALID_DETAIL, amount=Decimal("-0.01")),
        replace(VALID_DETAIL, amount=Decimal("10.001")),
        replace(VALID_DETAIL, amount=Decimal("NaN")),
        replace(VALID_DETAIL, amount=cast(Decimal, 100)),
        replace(VALID_DETAIL, currency=cast(GatewayCurrency, "RUB")),
        replace(VALID_DETAIL, period_unit=cast(GatewayRentalPeriodUnit, "DAY")),
        replace(VALID_DETAIL, city_label=""),
        replace(VALID_DETAIL, city_label="Казань "),
        replace(VALID_DETAIL, city_label="Г" * 223),
        replace(VALID_DETAIL, photo_positions=cast(tuple[int, ...], [0, 1])),
        replace(VALID_DETAIL, photo_positions=(0, 2)),
        replace(VALID_DETAIL, photo_positions=(False, True)),
        replace(VALID_DETAIL, photo_positions=(_SpoofedInt(0),)),
        replace(VALID_DETAIL, photo_positions=tuple(range(11))),
        replace(VALID_DETAIL, contact_mode=cast(GatewayContactMode, "IN_BOT_ONLY")),
        replace(VALID_DETAIL, created_at=datetime(2026, 2, 1, 10, 0)),
        replace(
            VALID_DETAIL,
            created_at=CREATED_AT.astimezone(timezone(timedelta(hours=3))),
        ),
        replace(VALID_DETAIL, updated_at=datetime(2026, 2, 2, 12, 30)),
        replace(VALID_DETAIL, updated_at=CREATED_AT - timedelta(seconds=1)),
    ],
)
def test_malformed_or_wrong_target_detail_fails_closed(bad_detail: object) -> None:
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            )
        ]
    )
    detail_port = _FakeDetailPort(bad_detail)
    service = _service(identity, detail=detail_port)

    view = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
    assert view.screen is ChannelDeepLinkScreen.ERROR
    assert view.error_code is ErrorCode.INVALID_RESPONSE
    assert view.detail is None
    assert view.entry_view is None
    assert view.continuation == DeepLinkContinuationState(
        ACTOR.telegram_user_id, LISTING_ID
    )


def test_public_listing_detail_valid_for_rejects_non_canonical_expected_id() -> None:
    assert VALID_DETAIL.valid_for(LISTING_ID) is True
    assert VALID_DETAIL.valid_for(object.__new__(UUID)) is False
    assert VALID_DETAIL.valid_for(_UuidSubclass(int=5001)) is False
    assert VALID_DETAIL.valid_for(cast(UUID, str(LISTING_ID))) is False


@pytest.mark.parametrize(
    "bad_listing_id",
    [
        None,
        str(LISTING_ID),
        12345,
        _UuidSubclass(int=5001),
        object.__new__(UUID),
    ],
)
def test_p12_03_invalid_listing_id_returns_uniform_unavailable_with_zero_port_calls(
    bad_listing_id: object,
) -> None:
    identity = _FakeIdentityPort()
    detail_port = _FakeDetailPort()
    service = _service(identity, detail=detail_port)

    view = asyncio.run(service.open_listing_link(ACTOR, cast(UUID, bad_listing_id)))
    assert view.screen is ChannelDeepLinkScreen.LISTING_UNAVAILABLE
    assert view.detail is None
    assert view.entry_view is None
    assert view.continuation is None
    assert identity.enter_calls == []
    assert detail_port.calls == []


def test_p12_03_actor_and_state_validation_defeat_spoofed_equality_and_tampering() -> (
    None
):
    identity = _FakeIdentityPort()
    legal = _FakeLegalRenewalPort()
    detail_port = _FakeDetailPort()
    service = _service(identity, legal=legal, detail=detail_port)
    valid_state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)

    # Forged state with spoofed int subclass that always returns True for __eq__.
    spoofed_state = object.__new__(DeepLinkContinuationState)
    object.__setattr__(spoofed_state, "telegram_user_id", _SpoofedInt(999))
    object.__setattr__(spoofed_state, "listing_id", LISTING_ID)

    # Forged state with valid actor ID but tampered listing_id.
    tampered_id_state = object.__new__(DeepLinkContinuationState)
    object.__setattr__(tampered_id_state, "telegram_user_id", ACTOR.telegram_user_id)
    object.__setattr__(tampered_id_state, "listing_id", object.__new__(UUID))

    # Forged empty state, subclass state, wrong-actor state.
    empty_state = object.__new__(DeepLinkContinuationState)
    subclass_state = _StateSubclass(ACTOR.telegram_user_id, LISTING_ID)
    other_actor_state = DeepLinkContinuationState(
        OTHER_ACTOR.telegram_user_id, LISTING_ID
    )

    assert is_valid_continuation_state(valid_state) is True
    assert is_valid_continuation_state(spoofed_state) is False
    assert is_valid_continuation_state(tampered_id_state) is False
    assert is_valid_continuation_state(empty_state) is False
    assert is_valid_continuation_state(subclass_state) is False
    assert valid_state.belongs_to(ACTOR) is True
    assert valid_state.belongs_to(OTHER_ACTOR) is False
    assert spoofed_state.belongs_to(ACTOR) is False

    # Invalid actors on open_listing_link
    for bad_actor in (
        None,
        True,
        101,
        object.__new__(GatewayTelegramActor),
        _ActorSubclass(101),
    ):
        opened = asyncio.run(
            service.open_listing_link(cast(GatewayTelegramActor, bad_actor), LISTING_ID)
        )
        assert opened.screen is ChannelDeepLinkScreen.ERROR
        assert opened.error_code is ErrorCode.ACTOR_MISMATCH
        assert opened.continuation is None and opened.entry_view is None

    # Bad actors and actor-mismatch states across all continuation operations
    for bad_state in (
        spoofed_state,
        empty_state,
        subclass_state,
        other_actor_state,
        "bad",
    ):
        for result in (
            asyncio.run(
                service.complete_registration(
                    ACTOR,
                    cast(DeepLinkContinuationState, bad_state),
                    display_name="Анна",
                    accepted_terms_version="v1",
                    acknowledged_privacy_notice_version="v1",
                )
            ),
            asyncio.run(
                service.complete_legal_renewal(
                    ACTOR,
                    cast(DeepLinkContinuationState, bad_state),
                    accepted_terms_version="v2",
                    acknowledged_privacy_notice_version="v2",
                )
            ),
            asyncio.run(
                service.retry_continuation(
                    ACTOR, cast(DeepLinkContinuationState, bad_state)
                )
            ),
        ):
            assert result.screen is ChannelDeepLinkScreen.ERROR
            assert result.error_code is ErrorCode.ACTOR_MISMATCH
            assert result.continuation is None
            assert result.entry_view is None
            assert result.detail is None

    # Valid actor + valid actor binding + tampered listing_id -> uniform LISTING_UNAVAILABLE
    for result in (
        asyncio.run(
            service.complete_registration(
                ACTOR,
                tampered_id_state,
                display_name="Анна",
                accepted_terms_version="v1",
                acknowledged_privacy_notice_version="v1",
            )
        ),
        asyncio.run(
            service.complete_legal_renewal(
                ACTOR,
                tampered_id_state,
                accepted_terms_version="v2",
                acknowledged_privacy_notice_version="v2",
            )
        ),
        asyncio.run(service.retry_continuation(ACTOR, tampered_id_state)),
    ):
        assert result.screen is ChannelDeepLinkScreen.LISTING_UNAVAILABLE
        assert result.continuation is None
        assert result.entry_view is None
        assert result.detail is None

    assert identity.enter_calls == []
    assert identity.register_calls == []
    assert legal.calls == []
    assert detail_port.calls == []


@pytest.mark.parametrize(
    "terminal_code", [ErrorCode.ACTOR_MISMATCH, ErrorCode.FORBIDDEN]
)
def test_p12_03_terminal_entry_and_registration_errors_clear_outer_and_nested_links(
    terminal_code: ErrorCode,
) -> None:
    identity = _FakeIdentityPort(
        enter_responses=[terminal_code],
        register_responses=[terminal_code],
    )
    legal = _FakeLegalRenewalPort(terminal_code)
    detail_port = _FakeDetailPort()
    service = _service(identity, legal=legal, detail=detail_port)
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)

    # Entry terminal error (EntryInteractionService preserves pending_deep_link; PUB-12 must strip it)
    opened = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
    assert opened.screen is ChannelDeepLinkScreen.ERROR
    assert opened.error_code is terminal_code
    assert opened.continuation is None
    assert opened.entry_view is not None
    assert opened.entry_view.pending_deep_link is None
    assert opened.entry_view.resume_deep_link is None

    # Registration terminal error
    registered = asyncio.run(
        service.complete_registration(
            ACTOR,
            state,
            display_name="Анна Смирнова",
            accepted_terms_version="v1",
            acknowledged_privacy_notice_version="v1",
        )
    )
    assert registered.screen is ChannelDeepLinkScreen.ERROR
    assert registered.error_code is terminal_code
    assert registered.continuation is None
    assert registered.entry_view is not None
    assert registered.entry_view.pending_deep_link is None
    assert registered.entry_view.resume_deep_link is None

    # Legal renewal terminal error
    renewed = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            state,
            accepted_terms_version="v2",
            acknowledged_privacy_notice_version="v2",
        )
    )
    assert renewed.screen is ChannelDeepLinkScreen.ERROR
    assert renewed.error_code is terminal_code
    assert renewed.continuation is None
    assert renewed.entry_view is None
    assert detail_port.calls == []


def test_p12_03_detail_actor_mismatch_clears_continuation() -> None:
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY
            )
        ]
    )
    detail_port = _FakeDetailPort(ErrorCode.ACTOR_MISMATCH)
    service = _service(identity, detail=detail_port)

    view = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
    assert view.screen is ChannelDeepLinkScreen.ERROR
    assert view.error_code is ErrorCode.ACTOR_MISMATCH
    assert view.continuation is None
    assert view.entry_view is None
    assert view.detail is None


def test_retryable_entry_registration_and_renewal_errors_preserve_continuation() -> (
    None
):
    identity = _FakeIdentityPort(
        enter_responses=[ErrorCode.UNAVAILABLE, ErrorCode.RATE_LIMITED],
        register_responses=[ErrorCode.DUPLICATE_REGISTRATION],
    )
    legal = _FakeLegalRenewalPort(ErrorCode.UNREGISTERED, ErrorCode.RATE_LIMITED)
    detail_port = _FakeDetailPort()
    service = _service(identity, legal=legal, detail=detail_port)
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)

    for expected_code in (ErrorCode.UNAVAILABLE, ErrorCode.RATE_LIMITED):
        opened = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
        assert opened.screen is ChannelDeepLinkScreen.ERROR
        assert opened.error_code is expected_code
        assert opened.continuation == state
        assert opened.entry_view is not None
        assert opened.entry_view.pending_deep_link == str(LISTING_ID)

    # Validation error in registration preserves continuation
    bad_reg = asyncio.run(
        service.complete_registration(
            ACTOR,
            state,
            display_name="   ",
            accepted_terms_version="v1",
            acknowledged_privacy_notice_version="v1",
        )
    )
    assert bad_reg.screen is ChannelDeepLinkScreen.ERROR
    assert bad_reg.error_code is ErrorCode.VALIDATION_ERROR
    assert bad_reg.continuation == state

    dup_reg = asyncio.run(
        service.complete_registration(
            ACTOR,
            state,
            display_name="Анна",
            accepted_terms_version="v1",
            acknowledged_privacy_notice_version="v1",
        )
    )
    assert dup_reg.screen is ChannelDeepLinkScreen.ERROR
    assert dup_reg.error_code is ErrorCode.DUPLICATE_REGISTRATION
    assert dup_reg.continuation == state

    # Legal renewal returning UNREGISTERED routes back to REGISTRATION_REQUIRED
    unreg_renew = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            state,
            accepted_terms_version="v2",
            acknowledged_privacy_notice_version="v2",
        )
    )
    assert unreg_renew.screen is ChannelDeepLinkScreen.REGISTRATION_REQUIRED
    assert unreg_renew.entry_view is not None
    assert unreg_renew.entry_view.pending_deep_link == str(LISTING_ID)
    assert unreg_renew.continuation == state

    # Legal renewal returning RATE_LIMITED preserves continuation
    rate_renew = asyncio.run(
        service.complete_legal_renewal(
            ACTOR,
            state,
            accepted_terms_version="v2",
            acknowledged_privacy_notice_version="v2",
        )
    )
    assert rate_renew.screen is ChannelDeepLinkScreen.ERROR
    assert rate_renew.error_code is ErrorCode.RATE_LIMITED
    assert rate_renew.continuation == state
    assert detail_port.calls == []


def test_malformed_entry_views_and_invariants_fail_closed() -> None:
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)
    bad_user_menu = EntryNavigationView(
        NavigationScreen.MAIN_MENU,
        "С возвращением! Выберите действие.",
        (NavigationOption(NavigationAction.VIEW_HELP, "Помощь"),),
        resume_deep_link=str(LISTING_ID),
        user=replace(USER_SUMMARY, user_id=object.__new__(UUID)),
    )
    assert bad_user_menu.screen is NavigationScreen.MAIN_MENU
    unexpected_reg_screen = build_entry_view(
        GatewayEntryResponse(GatewayRegistrationState.UNREGISTERED, None),
        pending_deep_link=str(LISTING_ID),
    )
    malformed_error_view = EntryNavigationView(
        NavigationScreen.ERROR, "Ошибка", (), error_code=None
    )
    resume_only_menu = build_entry_view(
        GatewayEntryResponse(GatewayRegistrationState.REGISTERED_CURRENT, USER_SUMMARY),
        pending_deep_link=str(LISTING_ID),
    )
    detail_port = _FakeDetailPort()

    for bad_start in ("not-a-view", bad_user_menu, malformed_error_view):
        svc = ChannelDeepLinkContinuationService(
            entry=cast(
                EntryInteractionService, _StubEntryService(start_view=bad_start)
            ),
            legal_renewal=_FakeLegalRenewalPort(),
            detail=detail_port,
        )
        res = asyncio.run(svc.open_listing_link(ACTOR, LISTING_ID))
        assert res.screen is ChannelDeepLinkScreen.ERROR
        assert res.error_code is ErrorCode.INVALID_RESPONSE
        assert res.entry_view is None
        assert res.continuation == state

    for bad_reg in ("not-a-view", bad_user_menu, unexpected_reg_screen):
        svc = ChannelDeepLinkContinuationService(
            entry=cast(
                EntryInteractionService, _StubEntryService(register_view=bad_reg)
            ),
            legal_renewal=_FakeLegalRenewalPort(),
            detail=detail_port,
        )
        res = asyncio.run(
            svc.complete_registration(
                ACTOR,
                state,
                display_name="Анна",
                accepted_terms_version="v1",
                acknowledged_privacy_notice_version="v1",
            )
        )
        assert res.screen is ChannelDeepLinkScreen.ERROR
        assert res.error_code is ErrorCode.INVALID_RESPONSE
        assert res.entry_view is None
        assert res.continuation == state

    assert detail_port.calls == []

    # Domain invariants on ChannelDeepLinkView & DeepLinkContinuationState
    with pytest.raises(ValueError):
        DeepLinkContinuationState(0, LISTING_ID)
    with pytest.raises(ValueError):
        DeepLinkContinuationState(ACTOR.telegram_user_id, cast(UUID, "not-uuid"))
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            screen=cast(ChannelDeepLinkScreen, "ERROR"), message="Ошибка"
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            screen=ChannelDeepLinkScreen.LISTING_UNAVAILABLE, message="   "
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            screen=ChannelDeepLinkScreen.LISTING_DETAIL,
            message="Детали",
            detail=VALID_DETAIL,
            continuation=state,
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            screen=ChannelDeepLinkScreen.LISTING_UNAVAILABLE,
            message="Недоступно",
            detail=VALID_DETAIL,
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            screen=ChannelDeepLinkScreen.ERROR,
            message="Ошибка",
            continuation=cast(DeepLinkContinuationState, "bad"),
            error_code=ErrorCode.UNAVAILABLE,
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            screen=ChannelDeepLinkScreen.ERROR,
            message="Ошибка",
            entry_view=cast(EntryNavigationView, "bad"),
            error_code=ErrorCode.FORBIDDEN,
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            screen=ChannelDeepLinkScreen.ERROR,
            message="Ошибка",
            entry_view=unexpected_reg_screen,
            continuation=None,
            error_code=ErrorCode.FORBIDDEN,
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            screen=ChannelDeepLinkScreen.ERROR,
            message="Ошибка",
            entry_view=resume_only_menu,
            continuation=None,
            error_code=ErrorCode.FORBIDDEN,
        )
    assert clear_entry_continuation(None) is None
    cleared = clear_entry_continuation(resume_only_menu)
    assert cleared is not None
    assert cleared.pending_deep_link is None and cleared.resume_deep_link is None


def test_p12_03_raising_subclasses_never_read_attributes_before_type_check() -> None:
    identity = _FakeIdentityPort()
    legal = _FakeLegalRenewalPort()
    detail_port = _FakeDetailPort()
    service = _service(identity, legal=legal, detail=detail_port)
    valid_state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)
    raising_state = object.__new__(_RaisingStateSubclass)
    raising_actor = object.__new__(_RaisingActorSubclass)
    raising_uuid = object.__new__(_RaisingUuidSubclass)

    for bad_state in (raising_state, _RaisingObject()):
        for result in (
            asyncio.run(
                service.complete_registration(
                    ACTOR,
                    cast(DeepLinkContinuationState, bad_state),
                    display_name="Анна",
                    accepted_terms_version="v1",
                    acknowledged_privacy_notice_version="v1",
                )
            ),
            asyncio.run(
                service.complete_legal_renewal(
                    ACTOR,
                    cast(DeepLinkContinuationState, bad_state),
                    accepted_terms_version="v2",
                    acknowledged_privacy_notice_version="v2",
                )
            ),
            asyncio.run(
                service.retry_continuation(
                    ACTOR, cast(DeepLinkContinuationState, bad_state)
                )
            ),
        ):
            assert result.screen is ChannelDeepLinkScreen.ERROR
            assert result.error_code is ErrorCode.ACTOR_MISMATCH
            assert result.continuation is None
            assert result.entry_view is None
            assert result.detail is None

    for result in (
        asyncio.run(
            service.open_listing_link(
                cast(GatewayTelegramActor, raising_actor), LISTING_ID
            )
        ),
        asyncio.run(
            service.complete_registration(
                cast(GatewayTelegramActor, raising_actor),
                valid_state,
                display_name="Анна",
                accepted_terms_version="v1",
                acknowledged_privacy_notice_version="v1",
            )
        ),
        asyncio.run(
            service.complete_legal_renewal(
                cast(GatewayTelegramActor, raising_actor),
                valid_state,
                accepted_terms_version="v2",
                acknowledged_privacy_notice_version="v2",
            )
        ),
        asyncio.run(
            service.retry_continuation(
                cast(GatewayTelegramActor, raising_actor), valid_state
            )
        ),
    ):
        assert result.screen is ChannelDeepLinkScreen.ERROR
        assert result.error_code is ErrorCode.ACTOR_MISMATCH
        assert result.continuation is None
        assert result.entry_view is None
        assert result.detail is None

    bad_link_view = asyncio.run(
        service.open_listing_link(ACTOR, cast(UUID, raising_uuid))
    )
    assert bad_link_view.screen is ChannelDeepLinkScreen.LISTING_UNAVAILABLE
    assert bad_link_view.continuation is None
    assert bad_link_view.entry_view is None
    assert bad_link_view.detail is None
    assert identity.enter_calls == []
    assert identity.register_calls == []
    assert legal.calls == []
    assert detail_port.calls == []


def _summary_missing_slot(missing: str) -> GatewayUserSummary:
    summary = object.__new__(GatewayUserSummary)
    defaults: dict[str, object] = {
        "user_id": USER_ID,
        "display_name": "Анна",
        "telegram_username": None,
        "is_super_moderator": False,
        "permissions": frozenset(),
    }
    for name, value in defaults.items():
        if name != missing:
            object.__setattr__(summary, name, value)
    return summary


def _malformed_user_summaries() -> list[GatewayUserSummary]:
    return [
        object.__new__(GatewayUserSummary),
        _summary_missing_slot("user_id"),
        _summary_missing_slot("display_name"),
        _summary_missing_slot("telegram_username"),
        _summary_missing_slot("is_super_moderator"),
        _summary_missing_slot("permissions"),
        object.__new__(_RaisingUserSummarySubclass),
        replace(USER_SUMMARY, user_id=object.__new__(UUID)),
        replace(USER_SUMMARY, user_id=_UuidSubclass(int=1001)),
        replace(USER_SUMMARY, user_id=object.__new__(_RaisingUuidSubclass)),
        replace(USER_SUMMARY, display_name="   "),
        replace(USER_SUMMARY, display_name="А" * 101),
        replace(USER_SUMMARY, display_name=" " * 100 + "А"),
        replace(USER_SUMMARY, display_name="Анна\nСмирнова"),
        replace(USER_SUMMARY, display_name=_StrSubclass("Анна")),
        replace(USER_SUMMARY, telegram_username="@bad"),
        replace(USER_SUMMARY, telegram_username="bad user"),
        replace(USER_SUMMARY, telegram_username=_StrSubclass("renter_user")),
        replace(USER_SUMMARY, is_super_moderator=cast(bool, 1)),
        replace(
            USER_SUMMARY,
            permissions=cast(frozenset[GatewayAdminPermission], None),
        ),
        replace(
            USER_SUMMARY,
            permissions=cast(frozenset[GatewayAdminPermission], 42),
        ),
        replace(
            USER_SUMMARY,
            permissions=cast(frozenset[GatewayAdminPermission], set()),
        ),
        replace(
            USER_SUMMARY,
            permissions=cast(
                frozenset[GatewayAdminPermission],
                [GatewayAdminPermission.MODERATE_LISTINGS],
            ),
        ),
        replace(
            USER_SUMMARY,
            permissions=cast(
                frozenset[GatewayAdminPermission], frozenset({"MODERATE_LISTINGS"})
            ),
        ),
        replace(
            USER_SUMMARY,
            permissions=cast(
                frozenset[GatewayAdminPermission],
                frozenset({GatewayAdminPermission.MODERATE_LISTINGS, None}),
            ),
        ),
    ]


@pytest.mark.parametrize("bad_summary", _malformed_user_summaries())
def test_p12_04_malformed_user_summary_fails_closed_via_real_entry_service(
    bad_summary: GatewayUserSummary,
) -> None:
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, bad_summary
            ),
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, bad_summary
            ),
        ],
        register_responses=[bad_summary],
    )
    detail_port = _FakeDetailPort()
    service = _service(identity, detail=detail_port)

    for result in (
        asyncio.run(service.open_listing_link(ACTOR, LISTING_ID)),
        asyncio.run(service.retry_continuation(ACTOR, state)),
        asyncio.run(
            service.complete_registration(
                ACTOR,
                state,
                display_name="Анна Смирнова",
                accepted_terms_version="terms-v1",
                acknowledged_privacy_notice_version="privacy-v1",
            )
        ),
    ):
        assert result.screen is ChannelDeepLinkScreen.ERROR
        assert result.error_code is ErrorCode.INVALID_RESPONSE
        assert result.detail is None
        assert result.entry_view is None
        assert result.continuation == state
    assert detail_port.calls == []


def test_p12_04_malformed_nested_entry_views_never_leak_profile_or_bad_fields() -> None:
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)
    private_profile = _profile(phone="+79991112233", email="secret@example.com")
    raising_view = object.__new__(_RaisingEntryViewSubclass)
    raising_option = object.__new__(_RaisingOptionSubclass)
    valid_opt = NavigationOption(NavigationAction.VIEW_HELP, "Помощь")
    bad_views: list[object] = [
        object.__new__(EntryNavigationView),
        raising_view,
        EntryNavigationView(
            NavigationScreen.REGISTRATION_REQUIRED,
            "Нужна регистрация",
            (valid_opt,),
            pending_deep_link=str(LISTING_ID),
            user=cast(GatewayUserSummary, private_profile),
        ),
        EntryNavigationView(
            NavigationScreen.LEGAL_UPDATE_REQUIRED,
            "Обновите документы",
            (valid_opt,),
            pending_deep_link=str(LISTING_ID),
            user=cast(GatewayUserSummary, private_profile),
        ),
        EntryNavigationView(
            NavigationScreen.ERROR,
            "Ошибка",
            (valid_opt,),
            pending_deep_link=str(LISTING_ID),
            user=cast(GatewayUserSummary, private_profile),
            error_code=ErrorCode.UNAVAILABLE,
        ),
        EntryNavigationView(
            NavigationScreen.ERROR,
            "Доступ запрещён",
            (valid_opt,),
            pending_deep_link=str(LISTING_ID),
            user=cast(GatewayUserSummary, private_profile),
            error_code=ErrorCode.FORBIDDEN,
        ),
        EntryNavigationView(
            NavigationScreen.REGISTRATION_REQUIRED,
            "Нужна регистрация",
            (valid_opt,),
            pending_deep_link=str(LISTING_ID),
            resume_deep_link=str(LISTING_ID),
        ),
        EntryNavigationView(
            NavigationScreen.REGISTRATION_REQUIRED,
            "Нужна регистрация",
            (valid_opt,),
            pending_deep_link=str(LISTING_ID),
            error_code=ErrorCode.UNAVAILABLE,
        ),
        EntryNavigationView(
            NavigationScreen.ERROR,
            "Ошибка",
            (valid_opt,),
            pending_deep_link=str(OTHER_LISTING_ID),
            error_code=ErrorCode.UNAVAILABLE,
        ),
        EntryNavigationView(
            NavigationScreen.REGISTRATION_REQUIRED,
            "Нужна регистрация",
            (valid_opt,),
            pending_deep_link=_StrSubclass(str(LISTING_ID)),
        ),
        EntryNavigationView(
            NavigationScreen.REGISTRATION_REQUIRED,
            "Нужна регистрация",
            cast(tuple[NavigationOption, ...], (private_profile,)),
            pending_deep_link=str(LISTING_ID),
        ),
        EntryNavigationView(
            NavigationScreen.ERROR,
            "Ошибка",
            cast(tuple[NavigationOption, ...], (raising_option,)),
            pending_deep_link=str(LISTING_ID),
            error_code=ErrorCode.UNAVAILABLE,
        ),
        EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "Меню",
            (valid_opt,),
            pending_deep_link=str(LISTING_ID),
            resume_deep_link=str(LISTING_ID),
            user=USER_SUMMARY,
        ),
        EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "Меню",
            (valid_opt,),
            resume_deep_link=str(OTHER_LISTING_ID),
            user=USER_SUMMARY,
        ),
        EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "Меню",
            (valid_opt,),
            resume_deep_link=str(LISTING_ID),
            user=USER_SUMMARY,
            error_code=ErrorCode.UNAVAILABLE,
        ),
    ]
    detail_port = _FakeDetailPort()

    for bad_view in bad_views:
        svc = ChannelDeepLinkContinuationService(
            entry=cast(
                EntryInteractionService,
                _StubEntryService(start_view=bad_view, register_view=bad_view),
            ),
            legal_renewal=_FakeLegalRenewalPort(),
            detail=detail_port,
        )
        for result in (
            asyncio.run(svc.open_listing_link(ACTOR, LISTING_ID)),
            asyncio.run(svc.retry_continuation(ACTOR, state)),
            asyncio.run(
                svc.complete_registration(
                    ACTOR,
                    state,
                    display_name="Анна",
                    accepted_terms_version="v1",
                    acknowledged_privacy_notice_version="v1",
                )
            ),
        ):
            assert result.screen is ChannelDeepLinkScreen.ERROR
            assert result.error_code is ErrorCode.INVALID_RESPONSE
            assert result.detail is None
            assert result.entry_view is None
            assert result.continuation == state
            for secret in ("+79991112233", "secret@example.com"):
                assert secret not in result.message and secret not in repr(result)

    assert detail_port.calls == []

    # Domain-level ChannelDeepLinkView invariants also block leaked profiles & mismatched screens.
    leaked_reg = EntryNavigationView(
        NavigationScreen.REGISTRATION_REQUIRED,
        "Нужна регистрация",
        (valid_opt,),
        pending_deep_link=str(LISTING_ID),
        user=cast(GatewayUserSummary, private_profile),
    )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            ChannelDeepLinkScreen.REGISTRATION_REQUIRED,
            "Нужна регистрация",
            entry_view=leaked_reg,
            continuation=state,
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            ChannelDeepLinkScreen.ERROR,
            "Ошибка",
            entry_view=object.__new__(EntryNavigationView),
            continuation=state,
            error_code=ErrorCode.UNAVAILABLE,
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            ChannelDeepLinkScreen.ERROR,
            "Ошибка",
            error_code=None,
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            ChannelDeepLinkScreen.LISTING_UNAVAILABLE,
            "Недоступно",
            continuation=state,
        )
    with pytest.raises(ValueError):
        ChannelDeepLinkView(
            ChannelDeepLinkScreen.LISTING_UNAVAILABLE,
            "Недоступно",
            error_code=ErrorCode.NOT_FOUND,
        )


def test_p12_04_permissions_probe_never_consumed_via_real_entry_service() -> None:
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)
    raw_probe = _PermissionsProbe()
    frozenset_probe = _FrozensetProbe((GatewayAdminPermission.MODERATE_LISTINGS,))
    eq_probe = _EqProbe()
    cases: list[
        tuple[GatewayUserSummary, _PermissionsProbe | _FrozensetProbe | _EqProbe]
    ] = [
        (
            replace(
                USER_SUMMARY,
                permissions=cast(frozenset[GatewayAdminPermission], raw_probe),
            ),
            raw_probe,
        ),
        (
            replace(
                USER_SUMMARY,
                permissions=cast(frozenset[GatewayAdminPermission], frozenset_probe),
            ),
            frozenset_probe,
        ),
        (
            replace(
                USER_SUMMARY,
                permissions=cast(
                    frozenset[GatewayAdminPermission], frozenset({eq_probe})
                ),
            ),
            eq_probe,
        ),
    ]
    for bad_summary, probe in cases:
        identity = _FakeIdentityPort(
            enter_responses=[
                GatewayEntryResponse(
                    GatewayRegistrationState.REGISTERED_CURRENT, bad_summary
                ),
                GatewayEntryResponse(
                    GatewayRegistrationState.REGISTERED_CURRENT, bad_summary
                ),
            ],
            register_responses=[bad_summary],
        )
        detail_port = _FakeDetailPort()
        service = _service(identity, detail=detail_port)
        for result in (
            asyncio.run(service.open_listing_link(ACTOR, LISTING_ID)),
            asyncio.run(service.retry_continuation(ACTOR, state)),
            asyncio.run(
                service.complete_registration(
                    ACTOR,
                    state,
                    display_name="Анна Смирнова",
                    accepted_terms_version="terms-v1",
                    acknowledged_privacy_notice_version="privacy-v1",
                )
            ),
        ):
            assert result.screen is ChannelDeepLinkScreen.ERROR
            assert result.error_code is ErrorCode.INVALID_RESPONSE
            assert result.detail is None
            assert result.entry_view is None
            assert result.continuation == state
        assert detail_port.calls == []
        assert probe.checks == 0


def test_p12_04_malformed_entry_responses_and_missing_slots_via_real_entry_service() -> (
    None
):
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)
    missing_user_unreg = object.__new__(GatewayEntryResponse)
    object.__setattr__(
        missing_user_unreg, "state", GatewayRegistrationState.UNREGISTERED
    )
    missing_user_legal = object.__new__(GatewayEntryResponse)
    object.__setattr__(
        missing_user_legal,
        "state",
        GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS,
    )
    missing_user_current = object.__new__(GatewayEntryResponse)
    object.__setattr__(
        missing_user_current, "state", GatewayRegistrationState.REGISTERED_CURRENT
    )
    missing_state = object.__new__(GatewayEntryResponse)
    object.__setattr__(missing_state, "user", None)

    bad_responses: list[object] = [
        None,
        "bad-response",
        object.__new__(GatewayEntryResponse),
        object.__new__(_RaisingEntryResponseSubclass),
        missing_user_unreg,
        missing_user_legal,
        missing_user_current,
        missing_state,
        GatewayEntryResponse(cast(GatewayRegistrationState, None), None),
        GatewayEntryResponse(
            cast(GatewayRegistrationState, "REGISTERED_CURRENT"), USER_SUMMARY
        ),
    ]
    for bad_response in bad_responses:
        identity = _FakeIdentityPort(
            enter_responses=[
                cast(GatewayEntryResponse, bad_response),
                cast(GatewayEntryResponse, bad_response),
            ]
        )
        detail_port = _FakeDetailPort()
        service = _service(identity, detail=detail_port)
        for result in (
            asyncio.run(service.open_listing_link(ACTOR, LISTING_ID)),
            asyncio.run(service.retry_continuation(ACTOR, state)),
        ):
            assert result.screen is ChannelDeepLinkScreen.ERROR
            assert result.error_code is ErrorCode.INVALID_RESPONSE
            assert result.detail is None
            assert result.entry_view is None
            assert result.continuation == state
        assert detail_port.calls == []


def test_p12_04_valid_current_user_with_none_username_and_permissions_loads_detail() -> (
    None
):
    moderator_summary = GatewayUserSummary(
        user_id=USER_ID,
        display_name="Анна Смирнова",
        telegram_username=None,
        is_super_moderator=False,
        permissions=frozenset({GatewayAdminPermission.MODERATE_LISTINGS}),
    )
    identity = _FakeIdentityPort(
        enter_responses=[
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_CURRENT, moderator_summary
            )
        ]
    )
    detail_port = _FakeDetailPort(VALID_DETAIL)
    service = _service(identity, detail=detail_port)

    view = asyncio.run(service.open_listing_link(ACTOR, LISTING_ID))
    assert view.screen is ChannelDeepLinkScreen.LISTING_DETAIL
    assert view.detail == VALID_DETAIL
    assert view.entry_view is None
    assert view.continuation is None
    assert detail_port.calls == [(ACTOR, LISTING_ID, None)]


def test_p12_04_independent_malformed_main_menu_views_fail_closed() -> None:
    state = DeepLinkContinuationState(ACTOR.telegram_user_id, LISTING_ID)
    valid_opt = NavigationOption(NavigationAction.VIEW_HELP, "Помощь")
    private_profile = _profile(phone="+79991112233", email="secret@example.com")
    probe = _PermissionsProbe()
    bad_menus = [
        EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "Меню",
            (valid_opt,),
            resume_deep_link=str(LISTING_ID),
            user=None,
        ),
        EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "Меню",
            (valid_opt,),
            resume_deep_link=str(LISTING_ID),
            user=cast(GatewayUserSummary, private_profile),
        ),
        EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "Меню",
            (valid_opt,),
            resume_deep_link=str(LISTING_ID),
            user=_summary_missing_slot("permissions"),
        ),
        EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "Меню",
            (valid_opt,),
            resume_deep_link=str(LISTING_ID),
            user=replace(
                USER_SUMMARY,
                permissions=cast(frozenset[GatewayAdminPermission], None),
            ),
        ),
        EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "Меню",
            (valid_opt,),
            resume_deep_link=str(LISTING_ID),
            user=replace(
                USER_SUMMARY,
                permissions=cast(frozenset[GatewayAdminPermission], 42),
            ),
        ),
        EntryNavigationView(
            NavigationScreen.MAIN_MENU,
            "Меню",
            (valid_opt,),
            resume_deep_link=str(LISTING_ID),
            user=replace(
                USER_SUMMARY,
                permissions=cast(frozenset[GatewayAdminPermission], probe),
            ),
        ),
    ]
    detail_port = _FakeDetailPort()
    for bad_menu in bad_menus:
        assert bad_menu.screen is NavigationScreen.MAIN_MENU
        svc = ChannelDeepLinkContinuationService(
            entry=cast(
                EntryInteractionService,
                _StubEntryService(start_view=bad_menu, register_view=bad_menu),
            ),
            legal_renewal=_FakeLegalRenewalPort(),
            detail=detail_port,
        )
        for result in (
            asyncio.run(svc.open_listing_link(ACTOR, LISTING_ID)),
            asyncio.run(svc.retry_continuation(ACTOR, state)),
            asyncio.run(
                svc.complete_registration(
                    ACTOR,
                    state,
                    display_name="Анна",
                    accepted_terms_version="v1",
                    acknowledged_privacy_notice_version="v1",
                )
            ),
        ):
            assert result.screen is ChannelDeepLinkScreen.ERROR
            assert result.error_code is ErrorCode.INVALID_RESPONSE
            assert result.detail is None
            assert result.entry_view is None
            assert result.continuation == state
            for secret in ("+79991112233", "secret@example.com"):
                assert secret not in result.message and secret not in repr(result)
    assert detail_port.calls == []
    assert probe.checks == 0
