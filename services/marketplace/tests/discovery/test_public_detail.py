"""Public detail reads from direct and historical links (SRC-001, SRC-007)."""

import asyncio
from asyncio import run
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.application import detail as detail_mod
from marketplace.discovery.application.detail import (
    DetailSnapshot,
    DetailUnavailableError,
    ListingDetail,
    PublicListingDetail,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    ListingLocation,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    UnregisteredUserError,
)
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitBackendError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
    RateLimitStore,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.rate_limits import RateLimitAction, RateLimitDecision
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.lifecycle import edit_listing_content
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
    SubmissionId,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTOR = TrustedTelegramIdentity(TelegramUserId(123))
USER = RegisteredUser(
    user_id=UserId(UUID(int=1)),
    telegram_identity=ACTOR,
    display_name="Alex",
    terms_acceptance=TermsOfServiceAcceptance("1", NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("2", NOW),
)
CITY = CityCatalogEntry(CityId(UUID(int=2)), "RU", "Киров", "Кировская область")
TARGET = ListingId(UUID(int=3))
DRAFT = ListingDraft(
    listing_id=TARGET,
    owner_user_id=UserId(UUID(int=4)),
    title="Camera",
    description="Blue digital camera",
    rental_terms="Return with battery",
    category=ListingCategory.PHOTO_VIDEO,
    price=RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
    location=ListingLocation(CITY.city_id, GeoPoint(Decimal("58.6"), Decimal("49.6"))),
    contact_preferences=ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
    ),
    photos=("opaque-b", "opaque-a"),
    created_at=NOW,
    updated_at=NOW + timedelta(hours=1),
)
LISTING = ModerationListing(DRAFT, ListingStatus.APPROVED, 2, 2, is_active=True)
CURRENT = DetailSnapshot(LISTING, CITY, duplicate_city_name=True)
STORE = run_path(str(Path(__file__).parents[1] / "identity" / "fake_rate_limits.py"))[
    "InMemoryRateLimitStore"
]


class _ObservedStore(RateLimitStore):
    def __init__(self, reads: Reads) -> None:
        self._reads = reads
        self._inner = STORE(lambda: reads.now)

    @property
    def calls(self) -> list[tuple[str, int, int]]:
        return self._inner.calls

    @property
    def unavailable(self) -> bool:
        return self._inner.unavailable

    @unavailable.setter
    def unavailable(self, value: bool) -> None:
        self._inner.unavailable = value

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        self._reads.record("limit")
        return await self._inner.consume(
            key=key, max_requests=max_requests, window_seconds=window_seconds
        )


class Reads:
    def __init__(self) -> None:
        self.now = NOW
        self.user: RegisteredUser | None = USER
        self.allowed = True
        self.snapshot: DetailSnapshot | None = CURRENT
        self.expected_listing_id = TARGET
        self.calls: list[str] = []
        self.failure: str | None = None
        self.cancel_at: str | None = None
        self.store = _ObservedStore(self)
        self.limits = PreventiveRateLimitService(self.store)
        self.service = PublicListingDetail(
            identities=self,
            access=self,
            listings=self,
            limits=self.limits,
            required_versions=RequiredLegalVersions("1", "2"),
        )

    def record(self, operation: str) -> None:
        self.calls.append(operation)
        if self.cancel_at == operation:
            raise asyncio.CancelledError()
        if self.failure == operation:
            raise RuntimeError("private backend details")

    async def get_by_telegram_user_id(
        self, actor_id: TelegramUserId
    ) -> RegisteredUser | None:
        assert actor_id == ACTOR.telegram_user_id
        self.record("identity")
        return self.user

    async def may_view_detail(self, user_id: UserId, listing_id: ListingId) -> bool:
        assert user_id == USER.user_id and listing_id == self.expected_listing_id
        self.record("access")
        return self.allowed

    async def fetch(self, listing_id: ListingId) -> DetailSnapshot | None:
        assert listing_id == self.expected_listing_id
        self.record("query")
        return self.snapshot

    def open(self, listing_id: ListingId = TARGET) -> ListingDetail | None:
        self.expected_listing_id = listing_id
        return run(self.service.execute(actor=ACTOR, listing_id=listing_id))


def test_direct_open_returns_only_current_public_fields() -> None:
    reads = Reads()
    detail = reads.open()
    assert reads.calls == ["limit", "identity", "access", "query"]
    assert detail is not None
    assert {field.name: getattr(detail, field.name) for field in fields(detail)} == {
        "listing_id": TARGET,
        "title": "Camera",
        "description": "Blue digital camera",
        "rental_terms": "Return with battery",
        "category": ListingCategory.PHOTO_VIDEO,
        "price": RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
        "city_label": "Киров, Кировская область",
        "photo_positions": (0, 1),
        "contact_mode": ListingContactMode.IN_BOT_AND_DIRECT,
        "created_at": NOW,
        "updated_at": NOW + timedelta(hours=1),
    }


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        DetailSnapshot(ModerationListing(replace(DRAFT, location=None)), None, False),
        DetailSnapshot(
            ModerationListing(
                DRAFT,
                ListingStatus.PENDING_MODERATION,
                active_submission_id=SubmissionId(UUID(int=5)),
            ),
            CITY,
            True,
        ),
        DetailSnapshot(ModerationListing(DRAFT, ListingStatus.REJECTED), CITY, True),
        replace(CURRENT, listing=replace(LISTING, is_active=False)),
        replace(CURRENT, listing=replace(LISTING, is_restricted=True)),
        replace(CURRENT, listing=replace(LISTING, approved_content_version=1)),
        replace(CURRENT, listing=replace(LISTING, approved_content_version=None)),
    ],
)
def test_stale_links_have_one_unavailable_result(
    snapshot: DetailSnapshot | None,
) -> None:
    reads = Reads()
    assert reads.open() is not None
    reads.snapshot = snapshot
    assert reads.open() is None
    assert reads.calls == ["limit", "identity", "access", "query"] * 2


def test_material_edit_never_falls_back_to_old_approval() -> None:
    reads = Reads()
    assert reads.open() is not None
    edited, _, _ = edit_listing_content(
        LISTING, updated_at=NOW + timedelta(days=1), title="New camera", photos=()
    )
    reads.snapshot = replace(CURRENT, listing=edited)
    assert reads.open() is None
    approved = replace(
        edited,
        status=ListingStatus.APPROVED,
        approved_content_version=3,
        is_active=True,
    )
    reads.snapshot = DetailSnapshot(
        approved, replace(CITY, status=CityStatus.RETIRED), False
    )
    result = reads.open()
    assert result is not None and result.title == "New camera"
    assert result.photo_positions == ()
    assert result.city_label == "Киров"


@pytest.mark.parametrize(
    "user",
    [
        None,
        replace(USER, terms_acceptance=None),
        replace(USER, terms_acceptance=TermsOfServiceAcceptance("old", NOW)),
        replace(USER, privacy_notice_acknowledgment=None),
        replace(
            USER, privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("1", NOW)
        ),
    ],
)
def test_rechecks_registration_and_both_legal_records(
    user: RegisteredUser | None,
) -> None:
    legal_err = getattr(detail_mod, "DetailLegalRecordsRequiredError", None)
    assert isinstance(legal_err, type)
    assert issubclass(legal_err, AuthorizationDeniedError)
    reads = Reads()
    assert reads.open() is not None
    reads.calls.clear()
    reads.user = user
    expected = UnregisteredUserError if user is None else legal_err
    with pytest.raises(expected) as caught:
        reads.open()
    assert type(caught.value) is expected
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert reads.calls == ["limit", "identity"]
    assert len(reads.store.calls) == 2


@pytest.mark.parametrize("allowed", [False, None, 1])
def test_rechecks_permission_before_query(allowed: object) -> None:
    legal_err = getattr(detail_mod, "DetailLegalRecordsRequiredError", None)
    assert isinstance(legal_err, type)
    assert issubclass(legal_err, AuthorizationDeniedError)
    reads = Reads()
    assert reads.open() is not None
    reads.calls.clear()
    reads.allowed = cast(bool, allowed)
    with pytest.raises(AuthorizationDeniedError) as caught:
        reads.open()
    assert type(caught.value) is AuthorizationDeniedError
    assert not isinstance(caught.value, legal_err)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert reads.calls == ["limit", "identity", "access"]
    assert len(reads.store.calls) == 2


def test_invalid_requests_never_touch_ports() -> None:
    reads = Reads()
    execute = reads.service.execute
    with pytest.raises(IdentityValidationError):
        run(execute(actor=cast(TrustedTelegramIdentity, 123), listing_id=TARGET))
    with pytest.raises(ActorMismatchError):
        run(execute(actor=ACTOR, listing_id=TARGET, claimed_telegram_user_id=456))
    with pytest.raises(ListingValidationError):
        run(execute(actor=ACTOR, listing_id=cast(ListingId, TARGET.value)))
    assert not reads.calls
    assert not reads.store.calls


@pytest.mark.parametrize("failure", ["limit", "identity", "access", "query"])
def test_failed_checks_are_sanitized_and_stop_work(failure: str) -> None:
    reads = Reads()
    reads.failure = failure
    with pytest.raises(DetailUnavailableError) as error:
        reads.open()
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert reads.calls[-1] == failure


@pytest.mark.parametrize(
    "snapshot",
    [
        replace(
            CURRENT,
            listing=replace(
                LISTING, draft=replace(DRAFT, listing_id=ListingId(UUID(int=6)))
            ),
        ),
        replace(CURRENT, listing=replace(LISTING, draft=replace(DRAFT, price=None))),
        replace(CURRENT, city=None),
        replace(CURRENT, city=replace(CITY, city_id=CityId(UUID(int=7)))),
        replace(CURRENT, duplicate_city_name=cast(bool, 1)),
        cast(DetailSnapshot, object()),
    ],
)
def test_inconsistent_query_never_exposes_partial_content(
    snapshot: DetailSnapshot,
) -> None:
    reads = Reads()
    reads.snapshot = snapshot
    with pytest.raises(DetailUnavailableError) as error:
        reads.open()
    assert reads.calls == ["limit", "identity", "access", "query"]
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


def test_exhausted_detail_quota_prevents_reads_across_listing_ids() -> None:
    detail_action = getattr(RateLimitAction, "LISTING_DETAIL", None)
    assert isinstance(detail_action, RateLimitAction)
    reads = Reads()
    other_target = ListingId(UUID(int=99))
    for index in range(30):
        if index % 2 == 0:
            reads.snapshot = CURRENT
            assert reads.open(TARGET) is not None
        else:
            reads.snapshot = None
            assert reads.open(other_target) is None
    reads.calls.clear()
    with pytest.raises(RateLimitExceededError) as denied:
        reads.open(TARGET)
    assert denied.value.action is detail_action
    assert denied.value.limit == 30
    assert denied.value.retry_after_seconds == 60
    assert reads.calls == ["limit"]
    assert reads.store.calls[-1] == ("marketplace:rl:listing_detail:123", 30, 60)
    reads.now += timedelta(seconds=60)
    reads.snapshot = CURRENT
    assert reads.open(TARGET) is not None


def test_limiter_outage_fails_closed_before_reads() -> None:
    detail_action = getattr(RateLimitAction, "LISTING_DETAIL", None)
    assert isinstance(detail_action, RateLimitAction)
    reads = Reads()
    reads.store.unavailable = True
    with pytest.raises(RateLimiterUnavailableError) as error:
        reads.open()
    assert type(error.value) is RateLimiterUnavailableError
    assert error.value.action is detail_action
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert "secret" not in str(error.value)
    assert reads.calls == ["limit"]


def test_chained_backend_outage_strips_private_exception_chain() -> None:
    secret = "private-redis-password-sentinel-881"

    class ChainedOutageStore:
        async def consume(
            self, *, key: str, max_requests: int, window_seconds: int
        ) -> RateLimitDecision:
            try:
                raise RuntimeError(secret)
            except RuntimeError as exc:
                raise RateLimitBackendError(f"backend leak {secret}") from exc

    reads = Reads()
    service = PublicListingDetail(
        identities=reads,
        access=reads,
        listings=reads,
        limits=PreventiveRateLimitService(cast(RateLimitStore, ChainedOutageStore())),
        required_versions=RequiredLegalVersions("1", "2"),
    )
    with pytest.raises(RateLimiterUnavailableError) as error:
        run(service.execute(actor=ACTOR, listing_id=TARGET))
    assert type(error.value) is RateLimiterUnavailableError
    assert error.value.action is RateLimitAction.LISTING_DETAIL
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert secret not in str(error.value) and secret not in repr(error.value)
    assert reads.calls == []


@pytest.mark.parametrize("stage", ["identity", "access", "query"])
@pytest.mark.parametrize("kind", ["exceeded", "unavailable"])
def test_downstream_quota_shaped_errors_are_sanitized_not_impersonated(
    stage: str, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = Reads()
    injected: Exception = (
        RateLimitExceededError(
            RateLimitAction.LISTING_DETAIL, retry_after_seconds=60, limit=30
        )
        if kind == "exceeded"
        else RateLimiterUnavailableError(RateLimitAction.LISTING_DETAIL)
    )

    async def spoof(*_args: object) -> object:
        reads.record(stage)
        raise injected

    attr = {
        "identity": "get_by_telegram_user_id",
        "access": "may_view_detail",
        "query": "fetch",
    }[stage]
    monkeypatch.setattr(reads, attr, spoof)
    with pytest.raises(DetailUnavailableError) as error:
        reads.open()
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert reads.calls[-1] == stage


def test_malformed_limiter_decision_is_sanitized_before_reads() -> None:
    consumed: list[tuple[str, int, int]] = []

    class MalformedStore:
        async def consume(
            self, *, key: str, max_requests: int, window_seconds: int
        ) -> object:
            consumed.append((key, max_requests, window_seconds))
            return object()

    reads = Reads()
    service = PublicListingDetail(
        identities=reads,
        access=reads,
        listings=reads,
        limits=PreventiveRateLimitService(cast(RateLimitStore, MalformedStore())),
        required_versions=RequiredLegalVersions("1", "2"),
    )
    with pytest.raises(DetailUnavailableError) as error:
        run(service.execute(actor=ACTOR, listing_id=TARGET))
    assert consumed == [("marketplace:rl:listing_detail:123", 30, 60)]
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert reads.calls == []


@pytest.mark.parametrize("cancel_at", ["limit", "identity", "access", "query"])
def test_cancellation_propagates_without_sanitization(cancel_at: str) -> None:
    reads = Reads()
    reads.cancel_at = cancel_at
    with pytest.raises(asyncio.CancelledError):
        reads.open()
    assert reads.calls[-1] == cancel_at


def test_access_exception_is_sanitized_and_distinct_from_legal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legal_err = getattr(detail_mod, "DetailLegalRecordsRequiredError", None)
    assert isinstance(legal_err, type)
    reads = Reads()

    async def deny(user_id: UserId, listing_id: ListingId) -> bool:
        reads.record("access")
        raise AuthorizationDeniedError("private access reason")

    monkeypatch.setattr(reads, "may_view_detail", deny)
    with pytest.raises(AuthorizationDeniedError) as caught:
        reads.open()
    assert type(caught.value) is AuthorizationDeniedError
    assert not isinstance(caught.value, legal_err)
    assert "private" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert reads.calls == ["limit", "identity", "access"]


def test_detail_not_found_error_contract_symbol_is_distinct() -> None:
    not_found = getattr(detail_mod, "DetailNotFoundError", None)
    assert isinstance(not_found, type)
    assert issubclass(not_found, Exception)
    assert not issubclass(not_found, DetailUnavailableError)
    assert not issubclass(not_found, AuthorizationDeniedError)
    assert not issubclass(not_found, UnregisteredUserError)


def test_reopen_refreshes_contact_mode_and_catalog_without_a_new_version() -> None:
    reads = Reads()
    assert reads.open() is not None
    changed = replace(
        DRAFT,
        contact_preferences=ListingContactPreferences(),
        updated_at=NOW + timedelta(days=1),
    )
    reads.snapshot = DetailSnapshot(
        replace(LISTING, draft=changed), replace(CITY, name_ru="Новое имя"), False
    )
    result = reads.open()
    assert result is not None
    assert result.contact_mode is ListingContactMode.IN_BOT_ONLY
    assert result.city_label == "Новое имя"
    assert result.updated_at == changed.updated_at


def test_wrong_identity_record_stops_before_permission_check() -> None:
    reads = Reads()
    reads.user = replace(
        USER, telegram_identity=TrustedTelegramIdentity(TelegramUserId(456))
    )
    with pytest.raises(DetailUnavailableError) as error:
        reads.open()
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert reads.calls == ["limit", "identity"]
