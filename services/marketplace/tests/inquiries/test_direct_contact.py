"""Permitted on-demand direct-contact disclosure core tests (INQ-001/002/008)."""

import ast
import asyncio
import inspect
from asyncio import run
from collections.abc import Callable
from dataclasses import FrozenInstanceError, fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from sys import stdlib_module_names
from typing import Protocol, cast
from uuid import UUID

import pytest

from marketplace.discovery.application.detail import ListingDetail
from marketplace.discovery.domain.location import CityId, ListingLocation
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityUnitOfWork,
    UnregisteredUserError,
)
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitBackendError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
    RateLimitStore,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import (
    DirectContactDisclosureAction,
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import AdministrativeAccess
from marketplace.identity.domain.rate_limits import (
    RateLimitAction,
    RateLimitDecision,
    RateLimitFailureMode,
    RateLimitRule,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.inquiries.application.direct_contact import (
    DirectContactDisclosureService,
    DirectContactLegalRecordsRequiredError,
    DirectContactRateLimiter,
    DirectContactSnapshot,
    DirectContactUnavailableError,
)
from marketplace.inquiries.domain.direct_contact import (
    DirectContactDisclosureResult,
    DirectContactDisclosureStatus,
    DisclosedDirectContacts,
    DisclosedTelegramContact,
    InBotInquiryFallback,
    InquiryValidationError,
    SelfDirectContactDisclosureError,
    evaluate_direct_contact_disclosure,
    validate_disclosure_consent_version,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import (
    ListingAdminActionId,
    ListingStatus,
)
from marketplace.listings.domain.lifecycle import (
    edit_listing_content,
    set_listing_restriction,
    unpublish_listing,
)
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

NOW = datetime(2026, 2, 10, 12, 0, tzinfo=UTC)
LEGAL_VERSIONS = RequiredLegalVersions("terms-1", "privacy-1")
DISCLOSURE_VERSION = "dc-1"
CALLER_TG_ID = TelegramUserId(1001)
OWNER_TG_ID = TelegramUserId(2002)
MODERATOR_ID = UserId(UUID(int=99))
CALLER_USER_ID = UserId(UUID(int=1))
OWNER_USER_ID = UserId(UUID(int=2))
OTHER_USER_ID = UserId(UUID(int=3))
LISTING_ID = ListingId(UUID(int=10))
OTHER_LISTING_ID = ListingId(UUID(int=11))
CITY_ID = CityId(UUID(int=20))
AUDIT_ID = ListingAdminActionId(UUID(int=30))
SUBMISSION_ID = SubmissionId(UUID(int=40))

SYNTHETIC_PHONE = "+15550100101"
SYNTHETIC_EMAIL = "owner.contact@example.com"
SYNTHETIC_USERNAME = "owner_handle"
SENTINEL_PHONE = "+15550109999"
SENTINEL_EMAIL = "secret.sentinel@example.invalid"
SENTINEL_HANDLE = "secret_owner_handle"


class _ObservableStore(RateLimitStore, Protocol):
    calls: list[tuple[str, int, int]]
    unavailable: bool


class _ObservableUnitOfWork(IdentityUnitOfWork, Protocol):
    lookups: list[TelegramUserId]


class _UnitOfWorkFactory(Protocol):
    def __call__(
        self,
        committed: dict[TelegramUserId, RegisteredUser],
        *,
        administrative_access: dict[UserId, AdministrativeAccess],
    ) -> _ObservableUnitOfWork: ...


_IN_MEMORY_STORE: Callable[[Callable[[], datetime]], _ObservableStore] = run_path(
    str(Path(__file__).parents[1] / "identity" / "fake_rate_limits.py")
)["InMemoryRateLimitStore"]
_IN_MEMORY_UOW: _UnitOfWorkFactory = run_path(
    str(Path(__file__).parents[1] / "identity" / "in_memory.py")
)["InMemoryIdentityUnitOfWork"]


class _StrSubclass(str):
    """Used to confirm exact str checks reject subclasses."""


class _UserIdSubclass(UserId):
    """Used to confirm exact UserId checks reject subclasses."""


class _ListingIdSubclass(ListingId):
    """Used to confirm exact ListingId checks reject subclasses."""


class _TrustedIdentitySubclass(TrustedTelegramIdentity):
    """Used to confirm exact TrustedTelegramIdentity checks reject subclasses."""


class _RegisteredUserSubclass(RegisteredUser):
    """Used to confirm exact RegisteredUser checks reject subclasses."""


def _corrupt(instance: object, **attributes: object) -> None:
    """Mutate a fresh local immutable test object to simulate corrupted storage."""
    for name, value in attributes.items():
        object.__setattr__(instance, name, value)


def _assert_frozen(instance: object, attribute: str, value: object) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(instance, attribute, value)


def _make_caller(
    *,
    telegram_user_id: TelegramUserId = CALLER_TG_ID,
    user_id: UserId = CALLER_USER_ID,
    terms_version: str | None = "terms-1",
    privacy_version: str | None = "privacy-1",
    withdrawn_disclosure: bool = False,
) -> RegisteredUser:
    actor = TrustedTelegramIdentity(telegram_user_id, None)
    user = RegisteredUser(
        user_id=user_id,
        telegram_identity=actor,
        display_name="Caller User",
        terms_acceptance=(
            TermsOfServiceAcceptance(terms_version, NOW)
            if terms_version is not None
            else None
        ),
        privacy_notice_acknowledgment=(
            PrivacyNoticeAcknowledgment(privacy_version, NOW)
            if privacy_version is not None
            else None
        ),
    )
    if withdrawn_disclosure:
        user = user.record_direct_contact_disclosure(
            actor=actor,
            action=DirectContactDisclosureAction.WITHDRAWN,
            version=DISCLOSURE_VERSION,
            recorded_at=NOW,
        )
    return user


def _make_owner(
    *,
    telegram_user_id: TelegramUserId = OWNER_TG_ID,
    user_id: UserId = OWNER_USER_ID,
    telegram_username: str | None = SYNTHETIC_USERNAME,
    phone: str | None = SYNTHETIC_PHONE,
    email: str | None = SYNTHETIC_EMAIL,
    disclosure_actions: tuple[tuple[DirectContactDisclosureAction, str], ...] = (
        (DirectContactDisclosureAction.GRANTED, DISCLOSURE_VERSION),
    ),
) -> RegisteredUser:
    actor = TrustedTelegramIdentity(telegram_user_id, telegram_username)
    owner = RegisteredUser(
        user_id=user_id,
        telegram_identity=actor,
        display_name="Owner User",
        terms_acceptance=TermsOfServiceAcceptance("terms-1", NOW),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy-1", NOW),
        phone=phone,
        email=email,
    )
    for index, (action, version) in enumerate(disclosure_actions):
        owner = owner.record_direct_contact_disclosure(
            actor=actor,
            action=action,
            version=version,
            recorded_at=NOW + timedelta(minutes=index),
        )
    return owner


def _make_listing(
    *,
    listing_id: ListingId = LISTING_ID,
    owner_user_id: UserId = OWNER_USER_ID,
    preferences: ListingContactPreferences | None = None,
    status: ListingStatus = ListingStatus.APPROVED,
    content_version: int = 1,
    approved_content_version: int | None = 1,
    is_active: bool = True,
    is_restricted: bool = False,
    active_submission_id: SubmissionId | None = None,
) -> ModerationListing:
    prefs = (
        preferences
        if preferences is not None
        else ListingContactPreferences(
            ListingContactMode.IN_BOT_AND_DIRECT,
            share_telegram_username=True,
            share_phone=True,
            share_email=True,
        )
    )
    draft = ListingDraft(
        listing_id=listing_id,
        owner_user_id=owner_user_id,
        title="Portable projector",
        created_at=NOW,
        updated_at=NOW,
        description="Compact projector with HDMI cable.",
        rental_terms="Return in original case.",
        category=ListingCategory.ELECTRONICS,
        price=RentalPrice(Decimal("1200.00"), Currency.RUB, RentalPeriodUnit.DAY),
        location=ListingLocation(CITY_ID),
        contact_preferences=prefs,
        photos=("opaque-photo-1",),
    )
    return ModerationListing(
        draft=draft,
        status=status,
        content_version=content_version,
        approved_content_version=approved_content_version,
        is_active=is_active,
        is_restricted=is_restricted,
        active_submission_id=active_submission_id,
    )


class _ObservedRateLimitStore(RateLimitStore):
    def __init__(self, harness: _Harness) -> None:
        self._harness = harness
        self._inner = _IN_MEMORY_STORE(lambda: harness.now)
        self.override_decision: RateLimitDecision | None = None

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
        self._harness.record("quota")
        if self.override_decision is not None:
            self._inner.calls.append((key, max_requests, window_seconds))
            return self.override_decision
        return await self._inner.consume(
            key=key, max_requests=max_requests, window_seconds=window_seconds
        )


class _Harness:
    def __init__(
        self,
        *,
        caller: RegisteredUser | None = None,
        owner: RegisteredUser | None = None,
        listing: ModerationListing | None = None,
        limits: DirectContactRateLimiter | None = None,
        required_versions: RequiredLegalVersions = LEGAL_VERSIONS,
        disclosure_version: str = DISCLOSURE_VERSION,
    ) -> None:
        self.now = NOW
        self.events: list[str] = []
        self.identity_calls: list[TelegramUserId] = []
        self.access_calls: list[UserId] = []
        self.query_calls: list[ListingId] = []
        self.caller_user: object = _make_caller() if caller is None else caller
        self.access_result: object = True
        self.owner = _make_owner() if owner is None else owner
        self.listing = _make_listing() if listing is None else listing
        self.snapshot: object = DirectContactSnapshot(self.listing, self.owner)
        self.failure_stage: str | None = None
        self.failure_error: Exception | None = None
        self.cancel_stage: str | None = None
        self.store = _ObservedRateLimitStore(self)
        self.limiter: DirectContactRateLimiter = (
            PreventiveRateLimitService(self.store) if limits is None else limits
        )
        self.service = DirectContactDisclosureService(
            identities=self,
            access=self,
            contacts=self,
            limits=self.limiter,
            required_versions=required_versions,
            required_disclosure_consent_version=disclosure_version,
        )

    def record(self, stage: str) -> None:
        self.events.append(stage)
        if self.cancel_stage == stage:
            raise asyncio.CancelledError()
        if self.failure_stage == stage:
            if self.failure_error is not None:
                raise self.failure_error
            raise RuntimeError(
                f"backend failure {SENTINEL_PHONE} {SENTINEL_EMAIL} {SENTINEL_HANDLE}"
            )

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId, /
    ) -> RegisteredUser | None:
        self.identity_calls.append(telegram_user_id)
        self.record("identity")
        return cast(RegisteredUser | None, self.caller_user)

    async def may_request_direct_contact(self, user_id: UserId) -> bool:
        self.access_calls.append(user_id)
        self.record("access")
        return cast(bool, self.access_result)

    async def fetch(self, listing_id: ListingId) -> DirectContactSnapshot | None:
        self.query_calls.append(listing_id)
        self.record("query")
        return cast(DirectContactSnapshot | None, self.snapshot)

    def execute(
        self,
        *,
        actor: TrustedTelegramIdentity | None = None,
        listing_id: ListingId = LISTING_ID,
        claimed_telegram_user_id: int | None = None,
    ) -> DirectContactDisclosureResult:
        acting = TrustedTelegramIdentity(CALLER_TG_ID, None) if actor is None else actor
        return run(
            self.service.execute(
                actor=acting,
                listing_id=listing_id,
                claimed_telegram_user_id=claimed_telegram_user_id,
            )
        )


def _assert_sanitized_error(
    error: BaseException, *, expected_type: type[BaseException]
) -> None:
    assert type(error) is expected_type
    assert error.__cause__ is None
    assert error.__context__ is None
    for text in (str(error), repr(error)):
        assert SENTINEL_PHONE not in text
        assert SENTINEL_EMAIL not in text
        assert SENTINEL_HANDLE not in text
        assert SYNTHETIC_PHONE not in text
        assert SYNTHETIC_EMAIL not in text
        assert SYNTHETIC_USERNAME not in text


# ---------------------------------------------------------------------------
# Group A — Domain Value Objects, Canonical Normalization & Result Invariants
# ---------------------------------------------------------------------------


def test_disclosure_version_matches_identity_contract_and_translates_errors() -> None:
    assert validate_disclosure_consent_version("dc-1") == "dc-1"
    assert validate_disclosure_consent_version("  2026-v1  ") == "2026-v1"
    for bad in ("", "   ", "\t\n", None, 123, _StrSubclass("dc-1")):
        with pytest.raises(InquiryValidationError) as exc:
            validate_disclosure_consent_version(cast(str, bad))
        assert exc.value.__cause__ is None


@pytest.mark.parametrize(
    "bad_username",
    [
        "",
        "   ",
        f"@{SYNTHETIC_USERNAME}",
        f" {SYNTHETIC_USERNAME} ",
        "bad/name",
        "bad name",
        "bad-name",
        _StrSubclass(SYNTHETIC_USERNAME),
        None,
        123,
    ],
)
def test_telegram_contact_rejects_malformed_or_non_canonical_without_coercion(
    bad_username: object,
) -> None:
    with pytest.raises(InquiryValidationError) as exc:
        DisclosedTelegramContact.from_username(
            cast(str, bad_username), telegram_user_id=OWNER_TG_ID
        )
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None


def test_telegram_contact_validates_owner_id_handle_url_and_privacy() -> None:
    contact = DisclosedTelegramContact.from_username(
        SYNTHETIC_USERNAME, telegram_user_id=OWNER_TG_ID
    )
    assert contact.username == SYNTHETIC_USERNAME
    assert contact.handle == f"@{SYNTHETIC_USERNAME}"
    assert contact.url == f"https://t.me/{SYNTHETIC_USERNAME}"
    assert SYNTHETIC_USERNAME not in repr(contact)

    _assert_frozen(contact, "username", "changed")

    for bad_handle, bad_url in [
        (SYNTHETIC_USERNAME, f"https://t.me/{SYNTHETIC_USERNAME}"),
        (f"@{SYNTHETIC_USERNAME}", f"http://t.me/{SYNTHETIC_USERNAME}"),
        (f"@{SYNTHETIC_USERNAME}", "https://t.me/other"),
        (_StrSubclass(f"@{SYNTHETIC_USERNAME}"), f"https://t.me/{SYNTHETIC_USERNAME}"),
    ]:
        with pytest.raises(InquiryValidationError):
            DisclosedTelegramContact(SYNTHETIC_USERNAME, bad_handle, bad_url)

    bad_tid = TelegramUserId(1)
    _corrupt(bad_tid, value=True)
    with pytest.raises(InquiryValidationError):
        DisclosedTelegramContact.from_username(
            SYNTHETIC_USERNAME, telegram_user_id=bad_tid
        )


def test_disclosed_direct_contacts_non_coercive_and_non_empty() -> None:
    tg = DisclosedTelegramContact.from_username(
        SYNTHETIC_USERNAME, telegram_user_id=OWNER_TG_ID
    )
    contacts = DisclosedDirectContacts(
        telegram=tg, phone=SYNTHETIC_PHONE, email=SYNTHETIC_EMAIL
    )
    assert contacts.telegram == tg
    assert contacts.phone == SYNTHETIC_PHONE
    assert contacts.email == SYNTHETIC_EMAIL
    for secret in (SYNTHETIC_USERNAME, SYNTHETIC_PHONE, SYNTHETIC_EMAIL):
        assert secret not in repr(contacts)

    with pytest.raises(InquiryValidationError):
        DisclosedDirectContacts()

    # Non-canonical or malformed phone/email rejected without coercion.
    for bad_phone in (
        "+1 (555) 010-0101",
        " +15550100101 ",
        "5550100101",
        "not-a-phone",
        _StrSubclass(SYNTHETIC_PHONE),
        12345,
    ):
        with pytest.raises(InquiryValidationError) as phone_exc:
            DisclosedDirectContacts(phone=cast(str, bad_phone))
        assert phone_exc.value.__cause__ is None
        assert phone_exc.value.__context__ is None

    for bad_email in (
        "owner.contact@EXAMPLE.COM",
        f" {SYNTHETIC_EMAIL} ",
        "not-an-email",
        "a b@example.com",
        _StrSubclass(SYNTHETIC_EMAIL),
        12345,
    ):
        with pytest.raises(InquiryValidationError) as email_exc:
            DisclosedDirectContacts(email=cast(str, bad_email))
        assert email_exc.value.__cause__ is None
        assert email_exc.value.__context__ is None

    with pytest.raises(InquiryValidationError):
        DisclosedDirectContacts(telegram=cast(DisclosedTelegramContact, tg.url))


def test_result_constructor_invariants_and_repr_privacy() -> None:
    contacts = DisclosedDirectContacts(phone=SYNTHETIC_PHONE)
    disclosed = DirectContactDisclosureResult.disclosed(contacts)
    assert disclosed.status is DirectContactDisclosureStatus.DISCLOSED
    assert disclosed.contacts == contacts
    assert (
        disclosed.in_bot_inquiry_fallback
        is InBotInquiryFallback.CONDITIONAL_ON_INQUIRY_ELIGIBILITY
    )
    assert SYNTHETIC_PHONE not in repr(disclosed)

    unavailable = DirectContactDisclosureResult.unavailable(
        in_bot_inquiry_fallback=InBotInquiryFallback.NOT_OFFERED
    )
    assert unavailable.status is DirectContactDisclosureStatus.UNAVAILABLE
    assert unavailable.contacts is None
    assert unavailable.in_bot_inquiry_fallback is InBotInquiryFallback.NOT_OFFERED

    snapshot = DirectContactSnapshot(_make_listing(), _make_owner())
    for secret in (SYNTHETIC_USERNAME, SYNTHETIC_PHONE, SYNTHETIC_EMAIL):
        assert secret not in repr(snapshot)

    for args in (
        (
            DirectContactDisclosureStatus.DISCLOSED,
            None,
            InBotInquiryFallback.CONDITIONAL_ON_INQUIRY_ELIGIBILITY,
        ),
        (
            DirectContactDisclosureStatus.DISCLOSED,
            contacts,
            InBotInquiryFallback.NOT_OFFERED,
        ),
        (
            DirectContactDisclosureStatus.UNAVAILABLE,
            contacts,
            InBotInquiryFallback.CONDITIONAL_ON_INQUIRY_ELIGIBILITY,
        ),
        (
            cast(DirectContactDisclosureStatus, "DISCLOSED"),
            contacts,
            InBotInquiryFallback.CONDITIONAL_ON_INQUIRY_ELIGIBILITY,
        ),
        (
            DirectContactDisclosureStatus.UNAVAILABLE,
            None,
            cast(InBotInquiryFallback, True),
        ),
    ):
        with pytest.raises(InquiryValidationError):
            DirectContactDisclosureResult(*args)


# ---------------------------------------------------------------------------
# Group B — Domain Policy: Eligibility, Intersection, Consent & Integrity
# ---------------------------------------------------------------------------


def test_legitimate_registration_normalization_discloses_cleanly() -> None:
    owner = _make_owner(
        telegram_username=" @Owner_1 ",
        phone="+1 (555) 010-0101",
        email=" Owner@EXAMPLE.COM ",
    )
    listing = _make_listing()
    result = evaluate_direct_contact_disclosure(
        caller_user_id=CALLER_USER_ID,
        caller_telegram_user_id=CALLER_TG_ID,
        listing=listing,
        owner=owner,
        required_disclosure_consent_version=DISCLOSURE_VERSION,
    )
    assert result.status is DirectContactDisclosureStatus.DISCLOSED
    assert result.contacts == DisclosedDirectContacts(
        telegram=DisclosedTelegramContact.from_username(
            "Owner_1", telegram_user_id=OWNER_TG_ID
        ),
        phone="+15550100101",
        email="Owner@example.com",
    )


@pytest.mark.parametrize(
    ("share_tg", "share_phone", "share_email"),
    [
        (True, False, False),
        (False, True, False),
        (False, False, True),
        (True, True, False),
        (True, False, True),
        (False, True, True),
        (True, True, True),
    ],
)
def test_exact_intersection_for_all_seven_non_empty_subsets(
    share_tg: bool, share_phone: bool, share_email: bool
) -> None:
    owner = _make_owner()
    prefs = ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT,
        share_telegram_username=share_tg,
        share_phone=share_phone,
        share_email=share_email,
    )
    result = evaluate_direct_contact_disclosure(
        caller_user_id=CALLER_USER_ID,
        caller_telegram_user_id=CALLER_TG_ID,
        listing=_make_listing(preferences=prefs),
        owner=owner,
        required_disclosure_consent_version=DISCLOSURE_VERSION,
    )
    assert result.status is DirectContactDisclosureStatus.DISCLOSED
    assert result.contacts is not None
    expected_tg = (
        DisclosedTelegramContact.from_username(
            SYNTHETIC_USERNAME, telegram_user_id=OWNER_TG_ID
        )
        if share_tg
        else None
    )
    assert result.contacts.telegram == expected_tg
    assert result.contacts.phone == (SYNTHETIC_PHONE if share_phone else None)
    assert result.contacts.email == (SYNTHETIC_EMAIL if share_email else None)


def test_partial_profile_and_non_material_preference_edit_at_unchanged_version() -> (
    None
):
    owner = _make_owner(telegram_username=None, phone=SYNTHETIC_PHONE, email=None)
    listing = _make_listing()
    result = evaluate_direct_contact_disclosure(
        caller_user_id=CALLER_USER_ID,
        caller_telegram_user_id=CALLER_TG_ID,
        listing=listing,
        owner=owner,
        required_disclosure_consent_version=DISCLOSURE_VERSION,
    )
    assert result.contacts == DisclosedDirectContacts(phone=SYNTHETIC_PHONE)

    # Non-material contact_preferences edit at unchanged content_version.
    full_owner = _make_owner()
    edited, is_material, event = edit_listing_content(
        listing,
        updated_at=NOW + timedelta(minutes=5),
        contact_preferences=ListingContactPreferences(
            ListingContactMode.IN_BOT_AND_DIRECT,
            share_telegram_username=False,
            share_phone=True,
            share_email=False,
        ),
    )
    assert not is_material and event is None
    assert edited.content_version == listing.content_version == 1
    assert edited.approved_content_version == 1 and edited.is_public_eligible
    partial = evaluate_direct_contact_disclosure(
        caller_user_id=CALLER_USER_ID,
        caller_telegram_user_id=CALLER_TG_ID,
        listing=edited,
        owner=full_owner,
        required_disclosure_consent_version=DISCLOSURE_VERSION,
    )
    assert partial.contacts == DisclosedDirectContacts(phone=SYNTHETIC_PHONE)

    # Switch to IN_BOT_ONLY at unchanged content_version denies stale callbacks.
    in_bot_only, is_material_2, event_2 = edit_listing_content(
        edited,
        updated_at=NOW + timedelta(minutes=10),
        contact_preferences=ListingContactPreferences(),
    )
    assert not is_material_2 and event_2 is None
    assert in_bot_only.content_version == 1 and in_bot_only.is_public_eligible
    denied = evaluate_direct_contact_disclosure(
        caller_user_id=CALLER_USER_ID,
        caller_telegram_user_id=CALLER_TG_ID,
        listing=in_bot_only,
        owner=full_owner,
        required_disclosure_consent_version=DISCLOSURE_VERSION,
    )
    assert denied == DirectContactDisclosureResult.unavailable(
        in_bot_inquiry_fallback=InBotInquiryFallback.CONDITIONAL_ON_INQUIRY_ELIGIBILITY
    )


def test_independent_lst005_failure_conditions_return_uniform_not_offered() -> None:
    base = _make_listing()
    unpublished, _, _ = unpublish_listing(
        base, unpublished_at=NOW + timedelta(minutes=1)
    )
    restricted, _, _ = set_listing_restriction(
        base,
        restricted=True,
        audit_id=AUDIT_ID,
        moderator_user_id=MODERATOR_ID,
        reason="Protective visibility restriction",
        recorded_at=NOW + timedelta(minutes=1),
    )
    material_edited, is_material, _ = edit_listing_content(
        base, updated_at=NOW + timedelta(minutes=1), title="Updated projector title"
    )
    assert is_material
    assert material_edited.status is ListingStatus.DRAFT
    assert not material_edited.is_active
    assert material_edited.approved_content_version is None

    pending, _ = _make_listing(
        status=ListingStatus.DRAFT,
        approved_content_version=None,
        is_active=False,
    ).submit(submission_id=SUBMISSION_ID, submitted_at=NOW + timedelta(minutes=1))

    # Independently isolate STALE_APPROVAL (active, unrestricted APPROVED v2/v1)
    # and NOT_APPROVED (active, unrestricted APPROVED approved_content_version=None).
    stale_approval = _make_listing(
        status=ListingStatus.APPROVED,
        content_version=2,
        approved_content_version=1,
        is_active=True,
        is_restricted=False,
    )
    missing_approval = _make_listing(
        status=ListingStatus.APPROVED,
        content_version=1,
        approved_content_version=None,
        is_active=True,
        is_restricted=False,
    )
    draft_only = _make_listing(
        status=ListingStatus.DRAFT,
        approved_content_version=None,
        is_active=False,
    )
    rejected = _make_listing(
        status=ListingStatus.REJECTED,
        approved_content_version=None,
        is_active=False,
    )

    owner = _make_owner()
    expected = DirectContactDisclosureResult.unavailable(
        in_bot_inquiry_fallback=InBotInquiryFallback.NOT_OFFERED
    )
    for ineligible in (
        unpublished,
        restricted,
        stale_approval,
        missing_approval,
        draft_only,
        pending,
        rejected,
        material_edited,
    ):
        outcome = evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=ineligible,
            owner=owner,
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )
        assert outcome == expected


def test_non_leaking_unavailable_indistinguishable_across_private_reasons() -> None:
    expected = DirectContactDisclosureResult.unavailable(
        in_bot_inquiry_fallback=InBotInquiryFallback.CONDITIONAL_ON_INQUIRY_ELIGIBILITY
    )
    cases = [
        # IN_BOT_ONLY listing
        (_make_listing(preferences=ListingContactPreferences()), _make_owner()),
        # Private fallback contacts stored with zero disclosure consent
        (_make_listing(), _make_owner(disclosure_actions=())),
        # Outdated consent version
        (
            _make_listing(),
            _make_owner(
                disclosure_actions=((DirectContactDisclosureAction.GRANTED, "dc-0"),)
            ),
        ),
        # Granted then withdrawn consent
        (
            _make_listing(),
            _make_owner(
                disclosure_actions=(
                    (DirectContactDisclosureAction.GRANTED, DISCLOSURE_VERSION),
                    (DirectContactDisclosureAction.WITHDRAWN, DISCLOSURE_VERSION),
                )
            ),
        ),
        # Empty intersection: share_phone=True only, phone cleared
        (
            _make_listing(
                preferences=ListingContactPreferences(
                    ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
                )
            ),
            _make_owner(phone=None),
        ),
        # Empty intersection: share_telegram_username=True only, username absent
        (
            _make_listing(
                preferences=ListingContactPreferences(
                    ListingContactMode.IN_BOT_AND_DIRECT,
                    share_telegram_username=True,
                )
            ),
            _make_owner(telegram_username=None),
        ),
    ]
    for listing, owner in cases:
        result = evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=listing,
            owner=owner,
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )
        assert result == expected

    # Re-granting current version restores disclosure.
    regranted = _make_owner(
        disclosure_actions=(
            (DirectContactDisclosureAction.GRANTED, DISCLOSURE_VERSION),
            (DirectContactDisclosureAction.WITHDRAWN, DISCLOSURE_VERSION),
            (DirectContactDisclosureAction.GRANTED, DISCLOSURE_VERSION),
        )
    )
    restored = evaluate_direct_contact_disclosure(
        caller_user_id=CALLER_USER_ID,
        caller_telegram_user_id=CALLER_TG_ID,
        listing=_make_listing(),
        owner=regranted,
        required_disclosure_consent_version=DISCLOSURE_VERSION,
    )
    assert restored.status is DirectContactDisclosureStatus.DISCLOSED


@pytest.mark.parametrize(
    ("preferences", "disclosure_actions"),
    [
        (
            ListingContactPreferences(
                ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
            ),
            ((DirectContactDisclosureAction.GRANTED, DISCLOSURE_VERSION),),
        ),
        (ListingContactPreferences(), ()),
    ],
)
def test_owner_self_disclosure_rejected_authoritatively_on_eligible_listing(
    preferences: ListingContactPreferences,
    disclosure_actions: tuple[tuple[DirectContactDisclosureAction, str], ...],
) -> None:
    owner = _make_owner(disclosure_actions=disclosure_actions)
    with pytest.raises(SelfDirectContactDisclosureError) as exc:
        evaluate_direct_contact_disclosure(
            caller_user_id=OWNER_USER_ID,
            caller_telegram_user_id=OWNER_TG_ID,
            listing=_make_listing(preferences=preferences),
            owner=owner,
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )
    assert not isinstance(exc.value, PermissionError)
    assert not isinstance(exc.value, AuthorizationDeniedError)


@pytest.mark.parametrize("eligible", [True, False])
def test_contradictory_identity_mappings_rejected_in_both_directions(
    eligible: bool,
) -> None:
    listing = _make_listing(is_active=eligible)
    owner = _make_owner()

    # Different Marketplace UserId resolving to the same TelegramUserId as owner.
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=OWNER_TG_ID,
            listing=listing,
            owner=owner,
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )

    # Same Marketplace UserId with a different TelegramUserId from owner.
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=OWNER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=listing,
            owner=owner,
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )


def test_domain_rejects_corrupted_nested_objects_and_stored_values() -> None:
    # Subclass caller_user_id rejected by exact-type check.
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=_UserIdSubclass(CALLER_USER_ID.value),
            caller_telegram_user_id=CALLER_TG_ID,
            listing=_make_listing(),
            owner=_make_owner(),
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )

    # Corrupted caller nested TelegramUserId.
    bad_caller_tid = TelegramUserId(1001)
    _corrupt(bad_caller_tid, value=True)
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=bad_caller_tid,
            listing=_make_listing(),
            owner=_make_owner(),
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )

    # Corrupted owner nested TelegramUserId.
    bad_owner = _make_owner()
    bad_owner_tid = TelegramUserId(2002)
    _corrupt(bad_owner_tid, value=0)
    _corrupt(bad_owner.telegram_identity, telegram_user_id=bad_owner_tid)
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=_make_listing(),
            owner=bad_owner,
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )

    # Mismatched owner.user_id vs listing.owner_user_id.
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=_make_listing(owner_user_id=OWNER_USER_ID),
            owner=_make_owner(user_id=OTHER_USER_ID),
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )

    # Controlled corruption of stored contact strings (non-canonical / malformed).
    for attr, bad_val in (
        ("phone", "+1 (555) 010-0101"),
        ("phone", "not-a-phone"),
        ("email", "Owner@EXAMPLE.COM"),
        ("email", "bad email"),
    ):
        corrupted_owner = _make_owner()
        _corrupt(corrupted_owner, **{attr: bad_val})
        with pytest.raises(InquiryValidationError):
            evaluate_direct_contact_disclosure(
                caller_user_id=CALLER_USER_ID,
                caller_telegram_user_id=CALLER_TG_ID,
                listing=_make_listing(),
                owner=corrupted_owner,
                required_disclosure_consent_version=DISCLOSURE_VERSION,
            )

    for bad_username in ("@owner_handle", " owner_handle ", "", "bad/name"):
        corrupted_owner = _make_owner()
        _corrupt(corrupted_owner.telegram_identity, telegram_username=bad_username)
        with pytest.raises(InquiryValidationError):
            evaluate_direct_contact_disclosure(
                caller_user_id=CALLER_USER_ID,
                caller_telegram_user_id=CALLER_TG_ID,
                listing=_make_listing(),
                owner=corrupted_owner,
                required_disclosure_consent_version=DISCLOSURE_VERSION,
            )

    # Controlled corruption of ListingContactPreferences flags and mode.
    corrupted_listing = _make_listing()
    _corrupt(corrupted_listing.draft.contact_preferences, share_phone=1)
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=corrupted_listing,
            owner=_make_owner(),
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )

    bad_mode_listing = _make_listing()
    _corrupt(bad_mode_listing.draft.contact_preferences, mode="IN_BOT_AND_DIRECT")
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=bad_mode_listing,
            owner=_make_owner(),
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )

    # Non-ModerationListing, corrupted draft, and invalid availability state.
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=cast(ModerationListing, object()),
            owner=_make_owner(),
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )

    bad_draft_listing = _make_listing()
    _corrupt(bad_draft_listing, draft=object())
    with pytest.raises(InquiryValidationError):
        evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=bad_draft_listing,
            owner=_make_owner(),
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )

    bad_availability_listing = _make_listing()
    _corrupt(bad_availability_listing, content_version=0)
    with pytest.raises(InquiryValidationError) as avail_exc:
        evaluate_direct_contact_disclosure(
            caller_user_id=CALLER_USER_ID,
            caller_telegram_user_id=CALLER_TG_ID,
            listing=bad_availability_listing,
            owner=_make_owner(),
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )
    assert avail_exc.value.__cause__ is None
    assert avail_exc.value.__context__ is None


# ---------------------------------------------------------------------------
# Group C — Application Stage 1-3 Ordering, P01 Limiter & P02 Sanitization
# ---------------------------------------------------------------------------


def test_constructor_rejects_invalid_legal_and_disclosure_versions() -> None:
    harness = _Harness()
    with pytest.raises(IdentityValidationError):
        DirectContactDisclosureService(
            identities=harness,
            access=harness,
            contacts=harness,
            limits=harness.limiter,
            required_versions=cast(RequiredLegalVersions, ("terms-1", "privacy-1")),
            required_disclosure_consent_version=DISCLOSURE_VERSION,
        )
    for bad_version in ("", "   ", None, 42, _StrSubclass("dc-1")):
        with pytest.raises(InquiryValidationError):
            DirectContactDisclosureService(
                identities=harness,
                access=harness,
                contacts=harness,
                limits=harness.limiter,
                required_versions=LEGAL_VERSIONS,
                required_disclosure_consent_version=cast(str, bad_version),
            )


def test_caller_without_optional_contacts_or_consent_succeeds_in_stage_order() -> None:
    harness = _Harness(caller=_make_caller(withdrawn_disclosure=True))
    result = harness.execute(claimed_telegram_user_id=CALLER_TG_ID.value)
    assert harness.events == ["identity", "access", "quota", "query"]
    assert harness.identity_calls == [CALLER_TG_ID]
    assert harness.access_calls == [CALLER_USER_ID]
    assert harness.query_calls == [LISTING_ID]
    assert result.status is DirectContactDisclosureStatus.DISCLOSED
    assert result.contacts == DisclosedDirectContacts(
        telegram=DisclosedTelegramContact.from_username(
            SYNTHETIC_USERNAME, telegram_user_id=OWNER_TG_ID
        ),
        phone=SYNTHETIC_PHONE,
        email=SYNTHETIC_EMAIL,
    )
    assert (
        result.in_bot_inquiry_fallback
        is InBotInquiryFallback.CONDITIONAL_ON_INQUIRY_ELIGIBILITY
    )
    assert harness.store.calls == [
        ("marketplace:rl:direct_contact_disclose:1001", 10, 60)
    ]

    # Verify non-default actor, caller user ID, and target listing ID propagation.
    alt_tid = TelegramUserId(5005)
    alt_caller = _make_caller(telegram_user_id=alt_tid, user_id=OTHER_USER_ID)
    alt_listing = _make_listing(listing_id=OTHER_LISTING_ID)
    alt_harness = _Harness(caller=alt_caller, listing=alt_listing)
    assert (
        alt_harness.execute(
            actor=TrustedTelegramIdentity(alt_tid, None), listing_id=OTHER_LISTING_ID
        ).status
        is DirectContactDisclosureStatus.DISCLOSED
    )
    assert alt_harness.identity_calls == [alt_tid]
    assert alt_harness.access_calls == [OTHER_USER_ID]
    assert alt_harness.query_calls == [OTHER_LISTING_ID]


def test_stage_1_input_validation_rejects_with_zero_ports_and_zero_quota() -> None:
    harness = _Harness()
    corrupted_tid = TelegramUserId(1001)
    _corrupt(corrupted_tid, value=0)
    corrupted_actor = TrustedTelegramIdentity(CALLER_TG_ID)
    _corrupt(corrupted_actor, telegram_user_id=corrupted_tid)

    for bad_actor in (
        cast(TrustedTelegramIdentity, 1001),
        _TrustedIdentitySubclass(CALLER_TG_ID),
        corrupted_actor,
    ):
        with pytest.raises(IdentityValidationError):
            harness.execute(actor=bad_actor)

    with pytest.raises(ActorMismatchError):
        harness.execute(claimed_telegram_user_id=9999)

    for bad_listing_id in (
        cast(ListingId, LISTING_ID.value),
        _ListingIdSubclass(LISTING_ID.value),
    ):
        with pytest.raises(ListingValidationError):
            harness.execute(listing_id=bad_listing_id)

    assert harness.events == []
    assert harness.store.calls == []


@pytest.mark.parametrize(
    ("caller_factory", "expected_error"),
    [
        (lambda: None, UnregisteredUserError),
        (
            lambda: _make_caller(terms_version=None),
            DirectContactLegalRecordsRequiredError,
        ),
        (
            lambda: _make_caller(terms_version="old"),
            DirectContactLegalRecordsRequiredError,
        ),
        (
            lambda: _make_caller(privacy_version=None),
            DirectContactLegalRecordsRequiredError,
        ),
        (
            lambda: _make_caller(privacy_version="old"),
            DirectContactLegalRecordsRequiredError,
        ),
    ],
)
def test_stage_1_registration_and_legal_denials_consume_zero_quota(
    caller_factory: Callable[[], RegisteredUser | None],
    expected_error: type[Exception],
) -> None:
    harness = _Harness()
    harness.caller_user = caller_factory()
    with pytest.raises(expected_error) as caught:
        harness.execute()
    _assert_sanitized_error(caught.value, expected_type=expected_error)
    assert harness.events == ["identity"]
    assert harness.store.calls == []


def test_stage_1_corrupted_caller_identity_and_access_checks_consume_zero_quota(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Wrong TelegramUserId returned by IdentityLookup.
    harness = _Harness()
    harness.caller_user = _make_caller(telegram_user_id=TelegramUserId(7777))
    with pytest.raises(DirectContactUnavailableError) as wrong_tid:
        harness.execute()
    _assert_sanitized_error(
        wrong_tid.value, expected_type=DirectContactUnavailableError
    )
    assert harness.events == ["identity"] and harness.store.calls == []

    # Corrupted nested TelegramUserId on returned caller.
    harness = _Harness()
    bad_caller = _make_caller()
    bad_tid = TelegramUserId(1001)
    _corrupt(bad_tid, value=True)
    _corrupt(bad_caller.telegram_identity, telegram_user_id=bad_tid)
    harness.caller_user = bad_caller
    with pytest.raises(DirectContactUnavailableError) as bad_nested:
        harness.execute()
    _assert_sanitized_error(
        bad_nested.value, expected_type=DirectContactUnavailableError
    )
    assert harness.events == ["identity"] and harness.store.calls == []

    # Subclass / non-RegisteredUser returned by IdentityLookup.
    for fake_user in (
        object(),
        _RegisteredUserSubclass(
            user_id=CALLER_USER_ID,
            telegram_identity=TrustedTelegramIdentity(CALLER_TG_ID),
            display_name="Sub",
            terms_acceptance=TermsOfServiceAcceptance("terms-1", NOW),
            privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy-1", NOW),
        ),
    ):
        harness = _Harness()
        harness.caller_user = fake_user
        with pytest.raises(DirectContactUnavailableError) as bad_type:
            harness.execute()
        _assert_sanitized_error(
            bad_type.value, expected_type=DirectContactUnavailableError
        )
        assert harness.events == ["identity"] and harness.store.calls == []

    # Genuine False from DirectContactAccess -> AuthorizationDeniedError, 0 quota.
    harness = _Harness()
    harness.access_result = False
    with pytest.raises(AuthorizationDeniedError) as denied:
        harness.execute()
    _assert_sanitized_error(denied.value, expected_type=AuthorizationDeniedError)
    assert not isinstance(denied.value, DirectContactLegalRecordsRequiredError)
    assert harness.events == ["identity", "access"] and harness.store.calls == []

    # Truthy/falsy non-booleans from DirectContactAccess -> fail closed, 0 quota.
    for non_bool in (1, 0, "yes", [True], None, object()):
        harness = _Harness()
        harness.access_result = non_bool
        with pytest.raises(DirectContactUnavailableError) as exc:
            harness.execute()
        _assert_sanitized_error(exc.value, expected_type=DirectContactUnavailableError)
        assert harness.events == ["identity", "access"] and harness.store.calls == []

    # Stage 1 port failures sanitize private sentinels and consume 0 quota.
    for stage in ("identity", "access"):
        harness = _Harness()
        harness.failure_stage = stage
        with (
            caplog.at_level("WARNING"),
            pytest.raises(DirectContactUnavailableError) as exc,
        ):
            harness.execute()
        _assert_sanitized_error(exc.value, expected_type=DirectContactUnavailableError)
        assert harness.store.calls == []
        assert SENTINEL_PHONE not in caplog.text
        assert SENTINEL_EMAIL not in caplog.text
        assert SENTINEL_HANDLE not in caplog.text


def test_stage_2_boundary_retry_charging_burst_isolation_and_supermoderator() -> None:
    harness = _Harness()
    for _ in range(10):
        assert harness.execute().status is DirectContactDisclosureStatus.DISCLOSED

    harness.events.clear()
    for elapsed, expected_retry in ((0, 60), (1.25, 59), (59, 1)):
        harness.now = NOW + timedelta(seconds=elapsed)
        with pytest.raises(RateLimitExceededError) as denied:
            harness.execute()
        _assert_sanitized_error(denied.value, expected_type=RateLimitExceededError)
        assert denied.value.action is RateLimitAction.DIRECT_CONTACT_DISCLOSE
        assert denied.value.limit == 10
        assert denied.value.retry_after_seconds == expected_retry
        assert harness.events == ["identity", "access", "quota"]
        harness.events.clear()

    # Counter isolation: CONSENT and LISTING_DETAIL remain unaffected.
    actor = TrustedTelegramIdentity(CALLER_TG_ID)
    limiter = cast(PreventiveRateLimitService, harness.limiter)
    assert (
        run(
            limiter.enforce(actor=actor, action=RateLimitAction.IDENTITY_CONSENT_UPDATE)
        ).remaining
        == 9
    )
    assert (
        run(
            limiter.enforce(actor=actor, action=RateLimitAction.LISTING_DETAIL)
        ).remaining
        == 29
    )

    # Window recovery at t + 60s.
    harness.now = NOW + timedelta(seconds=60)
    assert harness.execute().status is DirectContactDisclosureStatus.DISCLOSED

    # Explicit retry charging across all Stage 3 unavailable/failure outcomes.
    retry_harness = _Harness()
    caller_unavailable_cases: tuple[DirectContactSnapshot | None, ...] = (
        None,
        DirectContactSnapshot(
            _make_listing(
                status=ListingStatus.APPROVED,
                content_version=2,
                approved_content_version=1,
                is_active=True,
                is_restricted=False,
            ),
            _make_owner(),
        ),
        DirectContactSnapshot(
            _make_listing(preferences=ListingContactPreferences()), _make_owner()
        ),
        DirectContactSnapshot(_make_listing(), _make_owner(disclosure_actions=())),
        DirectContactSnapshot(
            _make_listing(),
            _make_owner(
                disclosure_actions=((DirectContactDisclosureAction.GRANTED, "dc-0"),)
            ),
        ),
        DirectContactSnapshot(
            _make_listing(),
            _make_owner(
                disclosure_actions=(
                    (DirectContactDisclosureAction.GRANTED, DISCLOSURE_VERSION),
                    (DirectContactDisclosureAction.WITHDRAWN, DISCLOSURE_VERSION),
                )
            ),
        ),
        DirectContactSnapshot(
            _make_listing(
                preferences=ListingContactPreferences(
                    ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
                )
            ),
            _make_owner(phone=None),
        ),
    )
    for snap in caller_unavailable_cases:
        retry_harness.snapshot = snap
        assert (
            retry_harness.execute().status is DirectContactDisclosureStatus.UNAVAILABLE
        )
    retry_harness.snapshot = DirectContactSnapshot(
        _make_listing(), _make_owner(telegram_user_id=CALLER_TG_ID)
    )
    with pytest.raises(DirectContactUnavailableError):
        retry_harness.execute()
    retry_harness.snapshot = DirectContactSnapshot(_make_listing(), _make_owner())
    retry_harness.caller_user = _make_owner()
    with pytest.raises(SelfDirectContactDisclosureError) as self_exc:
        retry_harness.execute(actor=TrustedTelegramIdentity(OWNER_TG_ID))
    _assert_sanitized_error(
        self_exc.value, expected_type=SelfDirectContactDisclosureError
    )
    assert retry_harness.store.calls == [
        *[("marketplace:rl:direct_contact_disclose:1001", 10, 60)] * 8,
        ("marketplace:rl:direct_contact_disclose:2002", 10, 60),
    ]

    # Concurrent burst of 15 allows exactly 10 queries.
    burst_harness = _Harness()
    actor = TrustedTelegramIdentity(CALLER_TG_ID)

    async def _burst() -> list[DirectContactDisclosureResult | BaseException]:
        return await asyncio.gather(
            *(
                burst_harness.service.execute(actor=actor, listing_id=LISTING_ID)
                for _ in range(15)
            ),
            return_exceptions=True,
        )

    outcomes = run(_burst())
    disclosed = [r for r in outcomes if isinstance(r, DirectContactDisclosureResult)]
    exceeded = [r for r in outcomes if isinstance(r, RateLimitExceededError)]
    assert len(disclosed) == 10 and len(exceeded) == 5
    assert burst_harness.events.count("query") == 10

    # Uniform enforcement for bootstrapped SUPER_MODERATOR.
    users: dict[TelegramUserId, RegisteredUser] = {}
    grants: dict[UserId, AdministrativeAccess] = {}
    setup = _IN_MEMORY_UOW(users, administrative_access=grants)
    id_service = IdentityService(
        lambda: setup, user_id_factory=lambda: CALLER_USER_ID, clock=lambda: NOW
    )
    super_user = run(
        id_service.register(
            actor=actor,
            display_name="Super Mod",
            accepted_terms_version="terms-1",
            acknowledged_privacy_notice_version="privacy-1",
            required_versions=LEGAL_VERSIONS,
        )
    )
    access = run(
        SuperModeratorBootstrapService(
            lambda: setup, owner_telegram_user_id=CALLER_TG_ID
        ).bootstrap()
    )
    assert access.is_super_moderator
    super_harness = _Harness(caller=super_user)
    for _ in range(10):
        assert super_harness.execute().status is DirectContactDisclosureStatus.DISCLOSED
    super_harness.events.clear()
    with pytest.raises(RateLimitExceededError):
        super_harness.execute()
    assert super_harness.events == ["identity", "access", "quota"]


def test_stage_2_fail_closed_outage_bypass_and_malformed_limiter_responses(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Genuine FAIL_CLOSED outage -> RateLimiterUnavailableError, 0 target reads.
    harness = _Harness()
    harness.store.unavailable = True
    with pytest.raises(RateLimiterUnavailableError) as outage:
        harness.execute()
    _assert_sanitized_error(outage.value, expected_type=RateLimiterUnavailableError)
    assert outage.value.action is RateLimitAction.DIRECT_CONTACT_DISCLOSE
    assert harness.events == ["identity", "access", "quota"]

    # Chained backend outage strips secret exception chain.
    class _ChainedOutageStore(RateLimitStore):
        async def consume(
            self, *, key: str, max_requests: int, window_seconds: int
        ) -> RateLimitDecision:
            try:
                raise RuntimeError(SENTINEL_PHONE)
            except RuntimeError as exc:
                raise RateLimitBackendError(SENTINEL_EMAIL) from exc

    chained_harness = _Harness(limits=PreventiveRateLimitService(_ChainedOutageStore()))
    with pytest.raises(RateLimiterUnavailableError) as chained_err:
        chained_harness.execute()
    _assert_sanitized_error(
        chained_err.value, expected_type=RateLimiterUnavailableError
    )
    assert chained_harness.events == ["identity", "access"]

    # Misconfigured FAIL_OPEN rule returning bypassed success MUST fail closed.
    fail_open_store = _IN_MEMORY_STORE(lambda: NOW)
    fail_open_store.unavailable = True
    fail_open_limiter = PreventiveRateLimitService(
        fail_open_store,
        rules={
            RateLimitAction.DIRECT_CONTACT_DISCLOSE: RateLimitRule(
                RateLimitAction.DIRECT_CONTACT_DISCLOSE,
                10,
                60,
                RateLimitFailureMode.FAIL_OPEN,
            )
        },
    )
    with caplog.at_level("WARNING"):
        fail_open_harness = _Harness(limits=fail_open_limiter)
        with pytest.raises(DirectContactUnavailableError) as bypassed_err:
            fail_open_harness.execute()
    _assert_sanitized_error(
        bypassed_err.value, expected_type=DirectContactUnavailableError
    )
    assert fail_open_harness.events == ["identity", "access"]

    # Store returning bypassed decision (including valid remaining=9), inconsistent
    # limit, or unconsumed remaining.
    for bad_decision in (
        RateLimitDecision(True, 10, 9, 0, bypassed_due_to_backend_failure=True),
        RateLimitDecision(True, 10, 10, 0, bypassed_due_to_backend_failure=True),
        RateLimitDecision(True, 99, 98, 0),
        RateLimitDecision(True, 5, 4, 0),
        RateLimitDecision(True, 10, 10, 0),
    ):
        bad_harness = _Harness()
        bad_harness.store.override_decision = bad_decision
        with pytest.raises(DirectContactUnavailableError) as dec_err:
            bad_harness.execute()
        _assert_sanitized_error(
            dec_err.value, expected_type=DirectContactUnavailableError
        )
        assert bad_harness.events == ["identity", "access", "quota"]

    # Direct limiter stub returning invalid types or malformed exception metadata.
    class _StubLimiter:
        def __init__(self, outcome: object) -> None:
            self._outcome = outcome

        async def enforce(
            self,
            *,
            actor: TrustedTelegramIdentity,
            action: RateLimitAction,
            claimed_telegram_user_id: int | None = None,
        ) -> RateLimitDecision:
            if isinstance(self._outcome, BaseException):
                raise self._outcome
            return cast(RateLimitDecision, self._outcome)

    for malformed in (
        None,
        True,
        object(),
        RateLimitExceededError(
            RateLimitAction.LISTING_DETAIL, retry_after_seconds=10, limit=10
        ),
        RateLimitExceededError(
            RateLimitAction.DIRECT_CONTACT_DISCLOSE, retry_after_seconds=10, limit=99
        ),
        RateLimitExceededError(
            RateLimitAction.DIRECT_CONTACT_DISCLOSE, retry_after_seconds=0, limit=10
        ),
        RateLimitExceededError(
            RateLimitAction.DIRECT_CONTACT_DISCLOSE, retry_after_seconds=61, limit=10
        ),
        RateLimitExceededError(
            RateLimitAction.DIRECT_CONTACT_DISCLOSE,
            retry_after_seconds=cast(int, True),
            limit=10,
        ),
        RateLimiterUnavailableError(RateLimitAction.LISTING_DETAIL),
        RuntimeError(f"unexpected {SENTINEL_HANDLE}"),
    ):
        stub_harness = _Harness(limits=_StubLimiter(malformed))
        with pytest.raises(DirectContactUnavailableError) as stub_err:
            stub_harness.execute()
        _assert_sanitized_error(
            stub_err.value, expected_type=DirectContactUnavailableError
        )
        assert stub_harness.events == ["identity", "access"]


class _ExplodingExceededError(RateLimitExceededError):
    def __init__(self) -> None:
        RuntimeError.__init__(self, f"secret {SENTINEL_PHONE}")

    def __getattribute__(self, name: str) -> object:
        if name in {"retry_after_seconds", "limit", "action"}:
            raise RuntimeError(f"exploding {name} {SENTINEL_EMAIL}")
        return super().__getattribute__(name)


class _ExplodingUnavailableError(RateLimiterUnavailableError):
    def __init__(self) -> None:
        RuntimeError.__init__(self, f"secret {SENTINEL_HANDLE}")

    def __getattribute__(self, name: str) -> object:
        if name == "action":
            raise RuntimeError(f"exploding action {SENTINEL_PHONE}")
        return super().__getattribute__(name)


class _FactoryStubLimiter:
    def __init__(self, factory: Callable[[], object]) -> None:
        self._factory = factory

    async def enforce(
        self,
        *,
        actor: TrustedTelegramIdentity,
        action: RateLimitAction,
        claimed_telegram_user_id: int | None = None,
    ) -> RateLimitDecision:
        outcome = self._factory()
        if isinstance(outcome, BaseException):
            raise outcome
        return cast(RateLimitDecision, outcome)


def _missing_exceeded_attrs() -> RateLimitExceededError:
    err = RateLimitExceededError.__new__(RateLimitExceededError)
    RuntimeError.__init__(err, f"missing attrs {SENTINEL_PHONE}")
    err.__cause__ = RuntimeError(SENTINEL_EMAIL)
    return err


def _missing_unavailable_attrs() -> RateLimiterUnavailableError:
    err = RateLimiterUnavailableError.__new__(RateLimiterUnavailableError)
    RuntimeError.__init__(err, f"missing action {SENTINEL_HANDLE}")
    err.__cause__ = RuntimeError(SENTINEL_PHONE)
    return err


def _uninitialized_decision() -> RateLimitDecision:
    return RateLimitDecision.__new__(RateLimitDecision)


@pytest.mark.parametrize(
    "factory",
    [
        _missing_exceeded_attrs,
        _ExplodingExceededError,
        _missing_unavailable_attrs,
        _ExplodingUnavailableError,
        _uninitialized_decision,
    ],
    ids=[
        "missing-exceeded-attrs",
        "exploding-exceeded-attrs",
        "missing-unavailable-attrs",
        "exploding-unavailable-attrs",
        "uninitialized-decision",
    ],
)
def test_stage_2_malformed_limiter_attributes_and_chained_sentinels_fail_closed(
    factory: Callable[[], object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = _Harness(limits=_FactoryStubLimiter(factory))
    with (
        caplog.at_level("WARNING"),
        pytest.raises(DirectContactUnavailableError) as exc,
    ):
        harness.execute()
    _assert_sanitized_error(exc.value, expected_type=DirectContactUnavailableError)
    assert harness.events == ["identity", "access"]
    assert harness.query_calls == []
    assert SENTINEL_PHONE not in caplog.text
    assert SENTINEL_EMAIL not in caplog.text
    assert SENTINEL_HANDLE not in caplog.text


def test_stage_3_query_self_disclosure_error_fails_closed_preserving_genuine_denial(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Query-raised SelfDirectContactDisclosureError must fail closed sanitized.
    spoof_harness = _Harness()
    spoof_harness.failure_stage = "query"
    spoof_harness.failure_error = SelfDirectContactDisclosureError(
        f"spoofed query self-denial {SENTINEL_PHONE} {SENTINEL_EMAIL}"
    )
    with (
        caplog.at_level("WARNING"),
        pytest.raises(DirectContactUnavailableError) as exc,
    ):
        spoof_harness.execute()
    _assert_sanitized_error(exc.value, expected_type=DirectContactUnavailableError)
    assert spoof_harness.events == ["identity", "access", "quota", "query"]
    assert spoof_harness.store.calls == [
        ("marketplace:rl:direct_contact_disclose:1001", 10, 60)
    ]
    assert spoof_harness.query_calls == [LISTING_ID]
    assert SENTINEL_PHONE not in caplog.text
    assert SENTINEL_EMAIL not in caplog.text

    # Genuine domain-confirmed owner self-disclosure still raises sanitized denial.
    owner_user = _make_owner()
    genuine_harness = _Harness(caller=owner_user, owner=owner_user)
    with pytest.raises(SelfDirectContactDisclosureError) as self_exc:
        genuine_harness.execute(actor=TrustedTelegramIdentity(OWNER_TG_ID))
    _assert_sanitized_error(
        self_exc.value, expected_type=SelfDirectContactDisclosureError
    )
    assert genuine_harness.events == ["identity", "access", "quota", "query"]


def test_stage_3_contradictory_identities_and_malformed_owner_tid_matrix(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Direction 1: different UserId sharing caller's TelegramUserId.
    same_tid_harness = _Harness(owner=_make_owner(telegram_user_id=CALLER_TG_ID))
    with (
        caplog.at_level("WARNING"),
        pytest.raises(DirectContactUnavailableError) as exc_1,
    ):
        same_tid_harness.execute()
    _assert_sanitized_error(exc_1.value, expected_type=DirectContactUnavailableError)
    assert same_tid_harness.events == ["identity", "access", "quota", "query"]

    # Direction 2: same UserId (OWNER_USER_ID) with different TelegramUserId.
    same_uid_caller = _make_caller(telegram_user_id=CALLER_TG_ID, user_id=OWNER_USER_ID)
    same_uid_harness = _Harness(caller=same_uid_caller, owner=_make_owner())
    with (
        caplog.at_level("WARNING"),
        pytest.raises(DirectContactUnavailableError) as exc_2,
    ):
        same_uid_harness.execute()
    _assert_sanitized_error(exc_2.value, expected_type=DirectContactUnavailableError)
    assert same_uid_harness.events == ["identity", "access", "quota", "query"]

    # Malformed owner TelegramUserId values on fresh local snapshots.
    for bad_tid_val in (True, 0, -5, "2002"):
        bad_snap = DirectContactSnapshot(_make_listing(), _make_owner())
        bad_tid = TelegramUserId(2002)
        _corrupt(bad_tid, value=bad_tid_val)
        _corrupt(bad_snap.owner.telegram_identity, telegram_user_id=bad_tid)
        bad_harness = _Harness()
        bad_harness.snapshot = bad_snap
        with pytest.raises(DirectContactUnavailableError) as exc:
            bad_harness.execute()
        _assert_sanitized_error(exc.value, expected_type=DirectContactUnavailableError)
        assert bad_harness.events == ["identity", "access", "quota", "query"]

    non_tid_snap = DirectContactSnapshot(_make_listing(), _make_owner())
    _corrupt(non_tid_snap.owner.telegram_identity, telegram_user_id=object())
    non_tid_harness = _Harness()
    non_tid_harness.snapshot = non_tid_snap
    with pytest.raises(DirectContactUnavailableError) as exc:
        non_tid_harness.execute()
    _assert_sanitized_error(exc.value, expected_type=DirectContactUnavailableError)
    assert non_tid_harness.events == ["identity", "access", "quota", "query"]


def test_stage_3_stale_transitions_mismatched_snapshots_corruption_and_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = _Harness()
    # 1. Initially disclosed.
    assert harness.execute().status is DirectContactDisclosureStatus.DISCLOSED

    # 2. Non-material preference edit disables email, keeps phone.
    edited, _, _ = edit_listing_content(
        harness.listing,
        updated_at=NOW + timedelta(minutes=2),
        contact_preferences=ListingContactPreferences(
            ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
        ),
    )
    harness.snapshot = DirectContactSnapshot(edited, harness.owner)
    assert harness.execute().contacts == DisclosedDirectContacts(phone=SYNTHETIC_PHONE)

    # 3. Consent withdrawn -> generic conditional unavailable.
    withdrawn_owner = harness.owner.record_direct_contact_disclosure(
        actor=harness.owner.telegram_identity,
        action=DirectContactDisclosureAction.WITHDRAWN,
        version=DISCLOSURE_VERSION,
        recorded_at=NOW + timedelta(minutes=3),
    )
    harness.snapshot = DirectContactSnapshot(edited, withdrawn_owner)
    assert harness.execute() == DirectContactDisclosureResult.unavailable(
        in_bot_inquiry_fallback=InBotInquiryFallback.CONDITIONAL_ON_INQUIRY_ELIGIBILITY
    )

    # 4. Listing unpublished / deleted -> NOT_OFFERED.
    unpublished, _, _ = unpublish_listing(
        edited, unpublished_at=NOW + timedelta(minutes=4)
    )
    harness.snapshot = DirectContactSnapshot(unpublished, harness.owner)
    assert harness.execute() == DirectContactDisclosureResult.unavailable(
        in_bot_inquiry_fallback=InBotInquiryFallback.NOT_OFFERED
    )
    harness.snapshot = None
    assert harness.execute() == DirectContactDisclosureResult.unavailable(
        in_bot_inquiry_fallback=InBotInquiryFallback.NOT_OFFERED
    )

    # Explicit application regressions for mismatched listing/owner and corruption.
    wrong_listing_snap = DirectContactSnapshot(
        _make_listing(listing_id=OTHER_LISTING_ID), _make_owner()
    )
    corrupted_owner_snap = DirectContactSnapshot(_make_listing(), _make_owner())
    _corrupt(corrupted_owner_snap.owner, phone="+1 (555) 010-0101")
    contradictory_owner_snap = DirectContactSnapshot(
        _make_listing(), _make_owner(telegram_user_id=CALLER_TG_ID)
    )
    mismatched_owner_snap = DirectContactSnapshot(_make_listing(), _make_owner())
    _corrupt(mismatched_owner_snap, owner=_make_owner(user_id=OTHER_USER_ID))

    for bad_snapshot in (
        wrong_listing_snap,
        corrupted_owner_snap,
        contradictory_owner_snap,
        mismatched_owner_snap,
        object(),
    ):
        bad_harness = _Harness()
        bad_harness.snapshot = bad_snapshot
        with (
            caplog.at_level("WARNING"),
            pytest.raises(DirectContactUnavailableError) as exc,
        ):
            bad_harness.execute()
        _assert_sanitized_error(exc.value, expected_type=DirectContactUnavailableError)
        assert bad_harness.events == ["identity", "access", "quota", "query"]

    # Stage 3 query errors (including spoofed quota/auth errors) fail closed sanitized.
    for query_err in (
        RuntimeError(f"db leak {SENTINEL_PHONE} {SENTINEL_EMAIL}"),
        RateLimitExceededError(
            RateLimitAction.DIRECT_CONTACT_DISCLOSE, retry_after_seconds=60, limit=10
        ),
        AuthorizationDeniedError(f"spoof {SENTINEL_HANDLE}"),
    ):
        err_harness = _Harness()
        err_harness.failure_stage = "query"
        err_harness.failure_error = query_err
        with (
            caplog.at_level("WARNING"),
            pytest.raises(DirectContactUnavailableError) as exc,
        ):
            err_harness.execute()
        _assert_sanitized_error(exc.value, expected_type=DirectContactUnavailableError)
        assert SENTINEL_PHONE not in caplog.text
        assert SENTINEL_EMAIL not in caplog.text
        assert SENTINEL_HANDLE not in caplog.text

    # Snapshot constructor rejects mismatched listing.owner_user_id != owner.user_id.
    with pytest.raises(InquiryValidationError):
        DirectContactSnapshot(
            _make_listing(owner_user_id=OWNER_USER_ID),
            _make_owner(user_id=OTHER_USER_ID),
        )

    # Cancellation propagates without sanitization at every stage.
    for stage in ("identity", "access", "quota", "query"):
        cancel_harness = _Harness()
        cancel_harness.cancel_stage = stage
        with pytest.raises(asyncio.CancelledError):
            cancel_harness.execute()
        assert cancel_harness.events[-1] == stage


# ---------------------------------------------------------------------------
# Group D — Ordinary-Detail Separation, Non-Fabrication & Layered AST Guard
# ---------------------------------------------------------------------------


def test_ordinary_listing_detail_and_read_only_disclosure_boundaries() -> None:
    detail_fields = {item.name for item in fields(ListingDetail)}
    assert "contact_mode" in detail_fields
    assert detail_fields.isdisjoint(
        {"phone", "email", "telegram_username", "owner_user_id", "contacts"}
    )

    init_params = set(
        inspect.signature(DirectContactDisclosureService.__init__).parameters
    )
    assert init_params == {
        "self",
        "identities",
        "access",
        "contacts",
        "limits",
        "required_versions",
        "required_disclosure_consent_version",
    }


def test_inquiries_core_layered_ast_import_boundary() -> None:
    source = Path(__file__).resolve().parents[2] / "src" / "marketplace" / "inquiries"
    domain_files = tuple((source / "domain").rglob("*.py"))
    application_files = tuple((source / "application").rglob("*.py"))
    assert domain_files
    assert application_files

    allowed_domain_prefixes = (
        "marketplace.inquiries.domain",
        "marketplace.identity.domain",
        "marketplace.listings.domain",
    )
    allowed_application_exact = {
        "marketplace.identity.application.authorization",
        "marketplace.identity.application.ports",
        "marketplace.identity.application.rate_limits",
    }
    allowed_application_prefixes = (
        *allowed_domain_prefixes,
        "marketplace.inquiries.application",
    )

    def _imported_modules(path: Path) -> list[str]:
        modules: list[str] = []
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, path
                modules.append(node.module or "")
        return modules

    for path in domain_files:
        for module in _imported_modules(path):
            assert ".application" not in module and not module.endswith(
                ".application"
            ), (path, module)
            assert module.split(".")[0] in stdlib_module_names or any(
                module == prefix or module.startswith(f"{prefix}.")
                for prefix in allowed_domain_prefixes
            ), (path, module)

    for path in application_files:
        for module in _imported_modules(path):
            assert ".infrastructure" not in module, (path, module)
            assert (
                module.split(".")[0] in stdlib_module_names
                or module in allowed_application_exact
                or any(
                    module == prefix or module.startswith(f"{prefix}.")
                    for prefix in allowed_application_prefixes
                )
            ), (path, module)
