"""Tests for saved-search identity, legal, access, and city boundary checks."""

import ast
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from pathlib import Path
from traceback import format_exception
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
)
from marketplace.discovery.domain.saved_search import SavedSearchValidationError
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser, RegistrationState
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)

UTC_TS = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
USER_ID = UserId(UUID(int=101))
TELEGRAM_ID = TelegramUserId(777_001)
OTHER_TELEGRAM_ID = TelegramUserId(888_002)
ACTOR = TrustedTelegramIdentity(TELEGRAM_ID, "alice_01")
REQUIRED_VERSIONS = RequiredLegalVersions("tos-v2", "privacy-v2")
CURRENT_TERMS = TermsOfServiceAcceptance("tos-v2", UTC_TS)
CURRENT_PRIVACY = PrivacyNoticeAcknowledgment("privacy-v2", UTC_TS)
STALE_TERMS = TermsOfServiceAcceptance("tos-v1", UTC_TS)
STALE_PRIVACY = PrivacyNoticeAcknowledgment("privacy-v1", UTC_TS)


def _bypass[T](cls: type[T], **fields: object) -> T:
    instance = object.__new__(cls)
    for name, value in fields.items():
        object.__setattr__(instance, name, value)
    return instance


def _bypass_uuid(*, set_int: bool, raw_int: object = None) -> UUID:
    raw = object.__new__(UUID)
    if set_int:
        object.__setattr__(raw, "int", raw_int)
    return raw


def _make_registered_user(
    *,
    user_id: UserId = USER_ID,
    telegram_identity: TrustedTelegramIdentity = ACTOR,
    terms_acceptance: TermsOfServiceAcceptance | None = CURRENT_TERMS,
    privacy_notice_acknowledgment: PrivacyNoticeAcknowledgment | None = CURRENT_PRIVACY,
) -> RegisteredUser:
    return RegisteredUser(
        user_id=user_id,
        telegram_identity=telegram_identity,
        display_name="Alice Example",
        terms_acceptance=terms_acceptance,
        privacy_notice_acknowledgment=privacy_notice_acknowledgment,
    )


class _HostileTzInfo(tzinfo):
    def __init__(self, *, should_raise: bool = False) -> None:
        self.calls = 0
        self._should_raise = should_raise

    def utcoffset(self, dt: datetime | None) -> timedelta:
        self.calls += 1
        if self._should_raise:
            raise RuntimeError("hostile utcoffset")
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta:
        self.calls += 1
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        self.calls += 1
        return "HOSTILE"

    def fromutc(self, dt: datetime) -> datetime:
        self.calls += 1
        if self._should_raise:
            raise RuntimeError("hostile fromutc")
        return dt


class _HostileBool:
    def __init__(self, *, result: bool = True, should_raise: bool = False) -> None:
        self.calls = 0
        self._result = result
        self._should_raise = should_raise

    def __bool__(self) -> bool:
        self.calls += 1
        if self._should_raise:
            raise RuntimeError("hostile bool")
        return self._result


class _HostileEnumLike:
    eq_calls: int
    hash_calls: int
    access_calls: int

    def __init__(self) -> None:
        object.__setattr__(self, "eq_calls", 0)
        object.__setattr__(self, "hash_calls", 0)
        object.__setattr__(self, "access_calls", 0)

    def __getattribute__(self, name: str) -> object:
        if name in {"eq_calls", "hash_calls", "access_calls"}:
            return object.__getattribute__(self, name)
        count = cast(int, object.__getattribute__(self, "access_calls"))
        object.__setattr__(self, "access_calls", count + 1)
        return "REGISTERED_CURRENT"

    def __eq__(self, other: object) -> bool:
        count = cast(int, object.__getattribute__(self, "eq_calls"))
        object.__setattr__(self, "eq_calls", count + 1)
        return True

    def __hash__(self) -> int:
        count = cast(int, object.__getattribute__(self, "hash_calls"))
        object.__setattr__(self, "hash_calls", count + 1)
        return 1


class _HostileInt(int):
    eq_calls: int
    hash_calls: int

    def __new__(cls, value: int) -> _HostileInt:
        obj = super().__new__(cls, value)
        obj.eq_calls = 0
        obj.hash_calls = 0
        return obj

    def __eq__(self, other: object) -> bool:
        self.eq_calls += 1
        return super().__eq__(other)

    def __hash__(self) -> int:
        self.hash_calls += 1
        return super().__hash__()


class _HostileStr(str):
    eq_calls: int
    hash_calls: int

    def __new__(cls, value: str) -> _HostileStr:
        obj = super().__new__(cls, value)
        obj.eq_calls = 0
        obj.hash_calls = 0
        return obj

    def __eq__(self, other: object) -> bool:
        self.eq_calls += 1
        return super().__eq__(other)

    def __hash__(self) -> int:
        self.hash_calls += 1
        return super().__hash__()


class _HostileUuid(UUID):
    eq_calls: int
    hash_calls: int

    def __init__(self, *, int_value: int) -> None:
        super().__init__(int=int_value)
        object.__setattr__(self, "eq_calls", 0)
        object.__setattr__(self, "hash_calls", 0)

    def __eq__(self, other: object) -> bool:
        count = cast(int, object.__getattribute__(self, "eq_calls"))
        object.__setattr__(self, "eq_calls", count + 1)
        return super().__eq__(other)

    def __hash__(self) -> int:
        count = cast(int, object.__getattribute__(self, "hash_calls"))
        object.__setattr__(self, "hash_calls", count + 1)
        return super().__hash__()


class _HostileFieldProbe:
    calls: int

    def __init__(self) -> None:
        object.__setattr__(self, "calls", 0)

    def _bump(self) -> None:
        count = cast(int, object.__getattribute__(self, "calls"))
        object.__setattr__(self, "calls", count + 1)

    def __getattribute__(self, name: str) -> object:
        if name in {"calls", "_bump"}:
            return object.__getattribute__(self, name)
        self._bump()
        return None

    def __eq__(self, other: object) -> bool:
        self._bump()
        return False

    def __hash__(self) -> int:
        self._bump()
        return 0

    def __bool__(self) -> bool:
        self._bump()
        return True

    def __repr__(self) -> str:
        self._bump()
        return "probe"


class _DatetimeSub(datetime):
    pass


# --- TelegramUserId & TrustedTelegramIdentity ---


def test_validate_telegram_user_id_preserves_valid_instance() -> None:
    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_telegram_user_id,
    )

    assert validate_telegram_user_id(TELEGRAM_ID) is TELEGRAM_ID


@pytest.mark.parametrize("raw_value", [True, False, 0, -1, "777001", None])
def test_validate_telegram_user_id_rejects_bypassed_invalid_values(
    raw_value: object,
) -> None:
    bad = _bypass(TelegramUserId, value=raw_value)
    assert type(bad) is TelegramUserId
    assert bad.value is raw_value

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_telegram_user_id,
    )

    with pytest.raises(SavedSearchValidationError):
        validate_telegram_user_id(bad)


def test_validate_telegram_user_id_rejects_missing_slot_subclass_and_hostile_int() -> (
    None
):
    missing_slot = _bypass(TelegramUserId)
    assert not hasattr(missing_slot, "value")

    hostile_int = _HostileInt(777_001)
    bypassed_int_sub = _bypass(TelegramUserId, value=hostile_int)
    assert type(bypassed_int_sub.value) is _HostileInt

    access_calls: list[str] = []

    class _TelegramIdSub(TelegramUserId):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    sub_instance = object.__new__(_TelegramIdSub)
    assert access_calls == []

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_telegram_user_id,
    )

    with pytest.raises(SavedSearchValidationError):
        validate_telegram_user_id(missing_slot)
    with pytest.raises(SavedSearchValidationError):
        validate_telegram_user_id(777_001)
    with pytest.raises(SavedSearchValidationError):
        validate_telegram_user_id(bypassed_int_sub)
    assert hostile_int.eq_calls == 0
    assert hostile_int.hash_calls == 0
    with pytest.raises(SavedSearchValidationError):
        validate_telegram_user_id(sub_instance)
    assert access_calls == []


def test_validate_trusted_actor_accepts_constructor_normalized_usernames() -> None:
    trimmed = TrustedTelegramIdentity(TELEGRAM_ID, "  @Alice_1  ")
    cleared = TrustedTelegramIdentity(TELEGRAM_ID, "   ")
    absent = TrustedTelegramIdentity(TELEGRAM_ID, None)
    assert trimmed.telegram_username == "Alice_1"
    assert cleared.telegram_username is None
    assert absent.telegram_username is None

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_trusted_actor,
    )

    assert validate_trusted_actor(trimmed) is trimmed
    assert validate_trusted_actor(cleared) is cleared
    assert validate_trusted_actor(absent) is absent


@pytest.mark.parametrize(
    "bad_username",
    ["", "   ", "@alice", " alice ", "bad-name", "абв", 123],
)
def test_validate_trusted_actor_rejects_bypassed_invalid_usernames(
    bad_username: object,
) -> None:
    bad = _bypass(
        TrustedTelegramIdentity,
        telegram_user_id=TELEGRAM_ID,
        telegram_username=bad_username,
    )
    assert bad.telegram_username == bad_username

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_trusted_actor,
    )

    with pytest.raises(SavedSearchValidationError):
        validate_trusted_actor(bad)


def test_validate_trusted_actor_rejects_missing_slots_hostile_str_and_subclass() -> (
    None
):
    missing_id = _bypass(TrustedTelegramIdentity, telegram_username=None)
    missing_username = _bypass(TrustedTelegramIdentity, telegram_user_id=TELEGRAM_ID)
    assert not hasattr(missing_id, "telegram_user_id")
    assert not hasattr(missing_username, "telegram_username")

    nested_bad_id = _bypass(
        TrustedTelegramIdentity,
        telegram_user_id=_bypass(TelegramUserId, value=0),
        telegram_username="alice_01",
    )
    assert nested_bad_id.telegram_user_id.value == 0

    hostile_name = _HostileStr("alice_01")
    with_hostile_name = _bypass(
        TrustedTelegramIdentity,
        telegram_user_id=TELEGRAM_ID,
        telegram_username=hostile_name,
    )
    assert type(with_hostile_name.telegram_username) is _HostileStr

    access_calls: list[str] = []

    class _ActorSub(TrustedTelegramIdentity):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    sub_actor = object.__new__(_ActorSub)
    assert access_calls == []

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_trusted_actor,
    )

    for candidate in (missing_id, missing_username, nested_bad_id, "not-an-actor"):
        with pytest.raises(SavedSearchValidationError):
            validate_trusted_actor(candidate)
    with pytest.raises(SavedSearchValidationError):
        validate_trusted_actor(with_hostile_name)
    assert hostile_name.eq_calls == 0
    assert hostile_name.hash_calls == 0
    with pytest.raises(SavedSearchValidationError):
        validate_trusted_actor(sub_actor)
    assert access_calls == []


# --- Legal Records & RequiredLegalVersions ---


def test_legal_validators_accept_canonical_and_named_zero_offset_records() -> None:
    named_zero = timezone(timedelta(0), "test-zero")
    assert named_zero is not UTC
    normalized_terms = TermsOfServiceAcceptance(
        "  tos-v2  ", datetime(2026, 3, 1, 12, 0, tzinfo=named_zero)
    )
    normalized_privacy = PrivacyNoticeAcknowledgment(
        "  privacy-v2  ", datetime(2026, 3, 1, 12, 0, tzinfo=named_zero)
    )
    assert normalized_terms.version == "tos-v2"
    assert normalized_terms.accepted_at.tzinfo is UTC
    assert normalized_privacy.version == "privacy-v2"
    assert normalized_privacy.acknowledged_at.tzinfo is UTC

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_privacy_acknowledgment,
        validate_required_legal_versions,
        validate_terms_acceptance,
    )

    assert validate_terms_acceptance(normalized_terms) is normalized_terms
    assert validate_privacy_acknowledgment(normalized_privacy) is normalized_privacy
    assert validate_required_legal_versions(REQUIRED_VERSIONS) is REQUIRED_VERSIONS


@pytest.mark.parametrize("bad_version", ["", "   ", " v1 ", "\nv1", None, 123])
def test_legal_validators_reject_bypassed_invalid_versions(
    bad_version: object,
) -> None:
    bad_terms = _bypass(
        TermsOfServiceAcceptance, version=bad_version, accepted_at=UTC_TS
    )
    bad_privacy = _bypass(
        PrivacyNoticeAcknowledgment, version=bad_version, acknowledged_at=UTC_TS
    )
    bad_req_terms = _bypass(
        RequiredLegalVersions,
        terms_version=bad_version,
        privacy_notice_version="privacy-v2",
    )
    bad_req_privacy = _bypass(
        RequiredLegalVersions,
        terms_version="tos-v2",
        privacy_notice_version=bad_version,
    )
    assert bad_terms.version == bad_version
    assert bad_privacy.version == bad_version

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_privacy_acknowledgment,
        validate_required_legal_versions,
        validate_terms_acceptance,
    )

    with pytest.raises(SavedSearchValidationError):
        validate_terms_acceptance(bad_terms)
    with pytest.raises(SavedSearchValidationError):
        validate_privacy_acknowledgment(bad_privacy)
    with pytest.raises(SavedSearchValidationError):
        validate_required_legal_versions(bad_req_terms)
    with pytest.raises(SavedSearchValidationError):
        validate_required_legal_versions(bad_req_privacy)


def test_legal_validators_reject_missing_slots_hostile_str_and_subclasses() -> None:
    missing_terms_ver = _bypass(TermsOfServiceAcceptance, accepted_at=UTC_TS)
    missing_terms_ts = _bypass(TermsOfServiceAcceptance, version="tos-v2")
    missing_priv_ver = _bypass(PrivacyNoticeAcknowledgment, acknowledged_at=UTC_TS)
    missing_priv_ts = _bypass(PrivacyNoticeAcknowledgment, version="privacy-v2")
    missing_req_terms = _bypass(
        RequiredLegalVersions, privacy_notice_version="privacy-v2"
    )
    missing_req_priv = _bypass(RequiredLegalVersions, terms_version="tos-v2")
    assert not hasattr(missing_terms_ver, "version")
    assert not hasattr(missing_terms_ts, "accepted_at")
    assert not hasattr(missing_priv_ver, "version")
    assert not hasattr(missing_priv_ts, "acknowledged_at")
    assert not hasattr(missing_req_terms, "terms_version")
    assert not hasattr(missing_req_priv, "privacy_notice_version")

    hostile_ver = _HostileStr("tos-v2")
    bad_terms = _bypass(
        TermsOfServiceAcceptance, version=hostile_ver, accepted_at=UTC_TS
    )
    bad_priv = _bypass(
        PrivacyNoticeAcknowledgment, version=hostile_ver, acknowledged_at=UTC_TS
    )
    bad_req = _bypass(
        RequiredLegalVersions,
        terms_version=hostile_ver,
        privacy_notice_version="privacy-v2",
    )

    access_calls: list[str] = []

    class _TermsSub(TermsOfServiceAcceptance):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    class _PrivacySub(PrivacyNoticeAcknowledgment):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    class _ReqSub(RequiredLegalVersions):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    terms_sub = object.__new__(_TermsSub)
    priv_sub = object.__new__(_PrivacySub)
    req_sub = object.__new__(_ReqSub)
    assert access_calls == []

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_privacy_acknowledgment,
        validate_required_legal_versions,
        validate_terms_acceptance,
    )

    for candidate in (missing_terms_ver, missing_terms_ts, bad_terms, terms_sub):
        with pytest.raises(SavedSearchValidationError):
            validate_terms_acceptance(candidate)
    for candidate in (missing_priv_ver, missing_priv_ts, bad_priv, priv_sub):
        with pytest.raises(SavedSearchValidationError):
            validate_privacy_acknowledgment(candidate)
    for candidate in (missing_req_terms, missing_req_priv, bad_req, req_sub):
        with pytest.raises(SavedSearchValidationError):
            validate_required_legal_versions(candidate)
    assert hostile_ver.eq_calls == 0
    assert hostile_ver.hash_calls == 0
    assert access_calls == []


def test_legal_validators_reject_bypassed_timestamps_and_zero_callback_hostile_tz() -> (
    None
):
    naive_ts = datetime(2026, 3, 1, 12, 0)
    assert naive_ts.tzinfo is None
    offset_ts = datetime(2026, 3, 1, 15, 0, tzinfo=timezone(timedelta(hours=3)))
    named_zero = timezone(timedelta(0), "test-zero")
    assert named_zero is not UTC
    named_zero_ts = datetime(2026, 3, 1, 12, 0, tzinfo=named_zero)
    assert named_zero_ts.tzinfo is not UTC
    sub_ts = _DatetimeSub(2026, 3, 1, 12, 0, tzinfo=UTC)
    assert type(sub_ts) is _DatetimeSub

    hostile_zero_tz = _HostileTzInfo(should_raise=False)
    hostile_raise_tz = _HostileTzInfo(should_raise=True)
    hostile_zero_ts = datetime(2026, 3, 1, 12, 0, tzinfo=hostile_zero_tz)
    hostile_raise_ts = datetime(2026, 3, 1, 12, 0, tzinfo=hostile_raise_tz)
    assert hostile_zero_ts.tzinfo is hostile_zero_tz
    assert hostile_raise_ts.tzinfo is hostile_raise_tz
    assert hostile_zero_tz.calls == 0
    assert hostile_raise_tz.calls == 0

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_privacy_acknowledgment,
        validate_terms_acceptance,
    )

    for bad_ts in (
        naive_ts,
        offset_ts,
        named_zero_ts,
        sub_ts,
        hostile_zero_ts,
        hostile_raise_ts,
        "2026-03-01T12:00:00Z",
    ):
        with pytest.raises(SavedSearchValidationError):
            validate_terms_acceptance(
                _bypass(TermsOfServiceAcceptance, version="tos-v2", accepted_at=bad_ts)
            )
        with pytest.raises(SavedSearchValidationError):
            validate_privacy_acknowledgment(
                _bypass(
                    PrivacyNoticeAcknowledgment,
                    version="privacy-v2",
                    acknowledged_at=bad_ts,
                )
            )
    assert hostile_zero_tz.calls == 0
    assert hostile_raise_tz.calls == 0


# --- Identity Lookup Response: Legitimate Outcomes, Scope & Precedence ---


def test_identity_lookup_returns_unregistered_for_absent_user() -> None:
    from marketplace.discovery.application.saved_search_boundary_checks import (
        ActorRegistrationOutcome,
        validate_identity_lookup_response,
    )

    outcome = validate_identity_lookup_response(ACTOR, None, REQUIRED_VERSIONS)
    assert outcome == ActorRegistrationOutcome(
        state=RegistrationState.UNREGISTERED,
        user_id=None,
    )
    assert outcome.state is RegistrationState.UNREGISTERED
    assert outcome.user_id is None


def test_identity_lookup_returns_current_and_allows_lawful_username_rename() -> None:
    user = _make_registered_user(
        telegram_identity=TrustedTelegramIdentity(TELEGRAM_ID, "renamed_alice")
    )
    assert user.telegram_identity.telegram_username != ACTOR.telegram_username

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_identity_lookup_response,
    )

    outcome = validate_identity_lookup_response(ACTOR, user, REQUIRED_VERSIONS)
    assert outcome.state is RegistrationState.REGISTERED_CURRENT
    assert outcome.user_id is USER_ID


@pytest.mark.parametrize(
    ("terms", "privacy"),
    [
        (STALE_TERMS, CURRENT_PRIVACY),
        (CURRENT_TERMS, STALE_PRIVACY),
        (None, CURRENT_PRIVACY),
        (CURRENT_TERMS, None),
        (None, None),
    ],
)
def test_identity_lookup_classifies_stale_or_missing_legal_records_and_keeps_user_id(
    terms: TermsOfServiceAcceptance | None,
    privacy: PrivacyNoticeAcknowledgment | None,
) -> None:
    user = _make_registered_user(
        terms_acceptance=terms,
        privacy_notice_acknowledgment=privacy,
    )

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_identity_lookup_response,
    )

    outcome = validate_identity_lookup_response(ACTOR, user, REQUIRED_VERSIONS)
    assert outcome.state is RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS
    assert outcome.user_id is USER_ID


def test_identity_lookup_never_inspects_or_retains_unrelated_protected_fields() -> None:
    minimal_bypass = _bypass(
        RegisteredUser,
        user_id=USER_ID,
        telegram_identity=ACTOR,
        terms_acceptance=CURRENT_TERMS,
        privacy_notice_acknowledgment=CURRENT_PRIVACY,
    )
    for hidden_slot in (
        "display_name",
        "phone",
        "email",
        "past_terms_acceptances",
        "past_privacy_notice_acknowledgments",
        "direct_contact_disclosure_history",
    ):
        assert not hasattr(minimal_bypass, hidden_slot)

    probes = {
        "display_name": _HostileFieldProbe(),
        "phone": _HostileFieldProbe(),
        "email": _HostileFieldProbe(),
        "past_terms_acceptances": _HostileFieldProbe(),
        "past_privacy_notice_acknowledgments": _HostileFieldProbe(),
        "direct_contact_disclosure_history": _HostileFieldProbe(),
    }
    probed_user = _bypass(
        RegisteredUser,
        user_id=USER_ID,
        telegram_identity=ACTOR,
        terms_acceptance=CURRENT_TERMS,
        privacy_notice_acknowledgment=CURRENT_PRIVACY,
        **probes,
    )

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_identity_lookup_response,
    )

    outcome_minimal = validate_identity_lookup_response(
        ACTOR, minimal_bypass, REQUIRED_VERSIONS
    )
    outcome_probed = validate_identity_lookup_response(
        ACTOR, probed_user, REQUIRED_VERSIONS
    )
    assert outcome_minimal.state is RegistrationState.REGISTERED_CURRENT
    assert outcome_minimal.user_id is USER_ID
    assert outcome_probed.state is RegistrationState.REGISTERED_CURRENT
    assert outcome_probed.user_id is USER_ID
    assert not hasattr(outcome_probed, "user")
    for probe in probes.values():
        assert probe.calls == 0


def test_identity_lookup_rejects_foreign_identity_before_legal_inspection() -> None:
    foreign_identity = TrustedTelegramIdentity(OTHER_TELEGRAM_ID, "bob_02")
    foreign_missing_legal = _bypass(
        RegisteredUser,
        user_id=USER_ID,
        telegram_identity=foreign_identity,
    )
    assert not hasattr(foreign_missing_legal, "terms_acceptance")
    assert not hasattr(foreign_missing_legal, "privacy_notice_acknowledgment")

    terms_probe = _HostileFieldProbe()
    privacy_probe = _HostileFieldProbe()
    foreign_probed_legal = _bypass(
        RegisteredUser,
        user_id=USER_ID,
        telegram_identity=foreign_identity,
        terms_acceptance=terms_probe,
        privacy_notice_acknowledgment=privacy_probe,
    )

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_identity_lookup_response,
    )

    with pytest.raises(
        SavedSearchValidationError,
        match=r"^Registered user does not match trusted actor$",
    ):
        validate_identity_lookup_response(
            ACTOR, foreign_missing_legal, REQUIRED_VERSIONS
        )
    with pytest.raises(
        SavedSearchValidationError,
        match=r"^Registered user does not match trusted actor$",
    ):
        validate_identity_lookup_response(
            ACTOR, foreign_probed_legal, REQUIRED_VERSIONS
        )
    assert terms_probe.calls == 0
    assert privacy_probe.calls == 0


def test_identity_lookup_distinguishes_missing_legal_slots_from_none() -> None:
    missing_terms_slot = _bypass(
        RegisteredUser,
        user_id=USER_ID,
        telegram_identity=ACTOR,
        privacy_notice_acknowledgment=CURRENT_PRIVACY,
    )
    missing_privacy_slot = _bypass(
        RegisteredUser,
        user_id=USER_ID,
        telegram_identity=ACTOR,
        terms_acceptance=CURRENT_TERMS,
    )
    assert not hasattr(missing_terms_slot, "terms_acceptance")
    assert not hasattr(missing_privacy_slot, "privacy_notice_acknowledgment")

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_identity_lookup_response,
    )

    with pytest.raises(SavedSearchValidationError):
        validate_identity_lookup_response(ACTOR, missing_terms_slot, REQUIRED_VERSIONS)
    with pytest.raises(SavedSearchValidationError):
        validate_identity_lookup_response(
            ACTOR, missing_privacy_slot, REQUIRED_VERSIONS
        )


def test_identity_lookup_malformed_legal_takes_precedence_over_ineligibility() -> None:
    bad_terms = _bypass(TermsOfServiceAcceptance, version=" ", accepted_at=UTC_TS)
    bad_privacy = _bypass(
        PrivacyNoticeAcknowledgment,
        version="privacy-v2",
        acknowledged_at=datetime(2026, 3, 1, 12, 0),
    )
    assert bad_terms.version == " "
    assert bad_privacy.acknowledged_at.tzinfo is None

    combinations = (
        (None, bad_privacy),
        (STALE_TERMS, bad_privacy),
        (bad_terms, None),
        (bad_terms, STALE_PRIVACY),
    )

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_identity_lookup_response,
    )

    for terms, privacy in combinations:
        corrupt_user = _bypass(
            RegisteredUser,
            user_id=USER_ID,
            telegram_identity=ACTOR,
            terms_acceptance=terms,
            privacy_notice_acknowledgment=privacy,
        )
        with pytest.raises(SavedSearchValidationError):
            validate_identity_lookup_response(ACTOR, corrupt_user, REQUIRED_VERSIONS)


def test_identity_lookup_rejects_bad_actor_or_versions_when_user_is_none() -> None:
    bad_actor = _bypass(
        TrustedTelegramIdentity, telegram_user_id=TELEGRAM_ID, telegram_username=""
    )
    bad_versions = _bypass(
        RequiredLegalVersions, terms_version="", privacy_notice_version="privacy-v2"
    )
    assert bad_actor.telegram_username == ""
    assert bad_versions.terms_version == ""

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_identity_lookup_response,
    )

    with pytest.raises(SavedSearchValidationError):
        validate_identity_lookup_response(bad_actor, None, REQUIRED_VERSIONS)
    with pytest.raises(SavedSearchValidationError):
        validate_identity_lookup_response(ACTOR, None, bad_versions)


def test_identity_lookup_rejects_malformed_user_identity_slots_and_uuids() -> None:
    missing_user_id = _bypass(
        RegisteredUser,
        telegram_identity=ACTOR,
        terms_acceptance=CURRENT_TERMS,
        privacy_notice_acknowledgment=CURRENT_PRIVACY,
    )
    missing_tg = _bypass(
        RegisteredUser,
        user_id=USER_ID,
        terms_acceptance=CURRENT_TERMS,
        privacy_notice_acknowledgment=CURRENT_PRIVACY,
    )
    assert not hasattr(missing_user_id, "user_id")
    assert not hasattr(missing_tg, "telegram_identity")

    hostile_uuid = _HostileUuid(int_value=101)
    bad_user_ids: tuple[object, ...] = (
        UUID(int=101),
        _bypass(UserId),
        _bypass(UserId, value="not-a-uuid"),
        _bypass(UserId, value=hostile_uuid),
        _bypass(UserId, value=_bypass_uuid(set_int=False)),
        _bypass(UserId, value=_bypass_uuid(set_int=True, raw_int=-1)),
        _bypass(UserId, value=_bypass_uuid(set_int=True, raw_int=1 << 128)),
    )

    access_calls: list[str] = []

    class _RegisteredUserSub(RegisteredUser):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    class _UserIdSub(UserId):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    user_sub = object.__new__(_RegisteredUserSub)
    uid_sub = object.__new__(_UserIdSub)
    assert access_calls == []

    nested_bad_tg = _bypass(
        RegisteredUser,
        user_id=USER_ID,
        telegram_identity=_bypass(
            TrustedTelegramIdentity,
            telegram_user_id=TELEGRAM_ID,
            telegram_username="",
        ),
        terms_acceptance=CURRENT_TERMS,
        privacy_notice_acknowledgment=CURRENT_PRIVACY,
    )
    assert nested_bad_tg.telegram_identity.telegram_username == ""

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_identity_lookup_response,
    )

    for candidate in (
        missing_user_id,
        missing_tg,
        nested_bad_tg,
        user_sub,
        "not-a-user",
    ):
        with pytest.raises(SavedSearchValidationError):
            validate_identity_lookup_response(ACTOR, candidate, REQUIRED_VERSIONS)

    for bad_uid in (*bad_user_ids, uid_sub):
        user_with_bad_uid = _bypass(
            RegisteredUser,
            user_id=bad_uid,
            telegram_identity=ACTOR,
            terms_acceptance=CURRENT_TERMS,
            privacy_notice_acknowledgment=CURRENT_PRIVACY,
        )
        with pytest.raises(SavedSearchValidationError):
            validate_identity_lookup_response(
                ACTOR, user_with_bad_uid, REQUIRED_VERSIONS
            )
    assert hostile_uuid.eq_calls == 0
    assert hostile_uuid.hash_calls == 0
    assert access_calls == []


# --- Feature Access Decision ---


def test_validate_access_decision_distinguishes_exact_bool_from_malformed() -> None:
    hostile_true = _HostileBool(result=True)
    hostile_false = _HostileBool(result=False)
    hostile_raise = _HostileBool(should_raise=True)
    assert hostile_true.calls == 0
    assert hostile_false.calls == 0
    assert hostile_raise.calls == 0

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_access_decision,
    )

    assert validate_access_decision(True) is True
    assert validate_access_decision(False) is False
    for bad in (
        None,
        0,
        1,
        "true",
        "false",
        (),
        object(),
        hostile_true,
        hostile_false,
        hostile_raise,
    ):
        with pytest.raises(SavedSearchValidationError):
            validate_access_decision(bad)
    assert hostile_true.calls == 0
    assert hostile_false.calls == 0
    assert hostile_raise.calls == 0


# --- Direct Construction of ActorRegistrationOutcome & Sanitization ---


def _assert_chain_suppressed(
    action: Callable[[], object], sentinel: str
) -> SavedSearchValidationError:
    with pytest.raises(SavedSearchValidationError) as exc_info:
        try:
            raise RuntimeError(sentinel)
        except RuntimeError:
            action()
    exc = exc_info.value
    formatted = "".join(format_exception(type(exc), exc, exc.__traceback__))
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    assert sentinel not in str(exc)
    assert sentinel not in formatted
    return exc


def test_actor_registration_outcome_direct_construction_enforces_invariants() -> None:
    undeclared_state = object.__new__(RegistrationState)
    assert type(undeclared_state) is RegistrationState
    assert all(undeclared_state is not member for member in RegistrationState)
    hostile_enum = _HostileEnumLike()
    hostile_uid_probe = _HostileFieldProbe()

    from marketplace.discovery.application.saved_search_boundary_checks import (
        ActorRegistrationOutcome,
    )

    class _OutcomeSub(ActorRegistrationOutcome):
        pass

    unregistered = ActorRegistrationOutcome(RegistrationState.UNREGISTERED, None)
    assert unregistered.user_id is None
    assert (
        ActorRegistrationOutcome(RegistrationState.REGISTERED_CURRENT, USER_ID).user_id
        is USER_ID
    )
    assert (
        ActorRegistrationOutcome(
            RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, USER_ID
        ).user_id
        is USER_ID
    )

    with pytest.raises(SavedSearchValidationError):
        _OutcomeSub(RegistrationState.UNREGISTERED, None)
    with pytest.raises(SavedSearchValidationError):
        ActorRegistrationOutcome(undeclared_state, USER_ID)
    with pytest.raises(SavedSearchValidationError):
        ActorRegistrationOutcome(undeclared_state, None)
    with pytest.raises(SavedSearchValidationError):
        ActorRegistrationOutcome(cast(RegistrationState, hostile_enum), USER_ID)
    with pytest.raises(SavedSearchValidationError):
        ActorRegistrationOutcome(cast(RegistrationState, hostile_enum), None)
    assert hostile_enum.eq_calls == 0
    assert hostile_enum.hash_calls == 0
    assert hostile_enum.access_calls == 0

    with pytest.raises(SavedSearchValidationError):
        ActorRegistrationOutcome(RegistrationState.UNREGISTERED, USER_ID)
    with pytest.raises(SavedSearchValidationError):
        ActorRegistrationOutcome(
            RegistrationState.UNREGISTERED, cast(UserId, hostile_uid_probe)
        )
    with pytest.raises(SavedSearchValidationError):
        ActorRegistrationOutcome(RegistrationState.REGISTERED_CURRENT, None)
    with pytest.raises(SavedSearchValidationError):
        ActorRegistrationOutcome(
            RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, None
        )
    with pytest.raises(SavedSearchValidationError):
        ActorRegistrationOutcome(
            RegistrationState.REGISTERED_CURRENT, cast(UserId, hostile_uid_probe)
        )
    assert hostile_uid_probe.calls == 0


def test_identity_errors_and_outcome_repr_never_leak_private_values() -> None:
    secret_uuid = UUID("00000000-0000-0000-0000-000000deadbe")
    secret_user_id = UserId(secret_uuid)
    secret_tg = TelegramUserId(777_001_999)
    secret_actor = TrustedTelegramIdentity(secret_tg, "secret_user_99")
    bad_actor = _bypass(
        TrustedTelegramIdentity,
        telegram_user_id=secret_tg,
        telegram_username="bad-secret_user_99",
    )
    bad_versions = _bypass(
        RequiredLegalVersions,
        terms_version=" secret-policy-v99 ",
        privacy_notice_version="privacy-v2",
    )
    delegated_bad_uid_user = _bypass(
        RegisteredUser,
        user_id="bad-user-id",
        telegram_identity=ACTOR,
        terms_acceptance=CURRENT_TERMS,
        privacy_notice_acknowledgment=CURRENT_PRIVACY,
    )
    missing_terms_slot = _bypass(TermsOfServiceAcceptance, version="tos-v2")
    missing_privacy_slot = _bypass(PrivacyNoticeAcknowledgment, version="privacy-v2")
    undeclared_state = object.__new__(RegistrationState)
    sentinel = "PRIVATE_IDENTITY_SENTINEL_4917"

    from marketplace.discovery.application.saved_search_boundary_checks import (
        ActorRegistrationOutcome,
        validate_access_decision,
        validate_identity_lookup_response,
        validate_privacy_acknowledgment,
        validate_required_legal_versions,
        validate_telegram_user_id,
        validate_terms_acceptance,
        validate_trusted_actor,
    )

    actor_exc = _assert_chain_suppressed(
        lambda: validate_trusted_actor(bad_actor), sentinel
    )
    assert "secret_user_99" not in str(actor_exc)
    assert "777001999" not in str(actor_exc)

    ver_exc = _assert_chain_suppressed(
        lambda: validate_required_legal_versions(bad_versions), sentinel
    )
    assert "secret-policy-v99" not in str(ver_exc)

    # Direct rejections and delegated helper failures must suppress active context.
    _assert_chain_suppressed(lambda: validate_telegram_user_id(0), sentinel)
    _assert_chain_suppressed(lambda: validate_access_decision(1), sentinel)
    _assert_chain_suppressed(
        lambda: validate_terms_acceptance(missing_terms_slot), sentinel
    )
    _assert_chain_suppressed(
        lambda: validate_privacy_acknowledgment(missing_privacy_slot), sentinel
    )
    _assert_chain_suppressed(
        lambda: validate_identity_lookup_response(
            ACTOR, delegated_bad_uid_user, REQUIRED_VERSIONS
        ),
        sentinel,
    )
    _assert_chain_suppressed(
        lambda: ActorRegistrationOutcome(
            RegistrationState.UNREGISTERED, secret_user_id
        ),
        sentinel,
    )
    _assert_chain_suppressed(
        lambda: ActorRegistrationOutcome(undeclared_state, USER_ID), sentinel
    )

    outcome = ActorRegistrationOutcome(
        RegistrationState.REGISTERED_CURRENT, secret_user_id
    )
    outcome_repr = repr(outcome)
    assert str(secret_uuid) not in outcome_repr
    assert "user_id" not in outcome_repr
    assert secret_actor.telegram_username == "secret_user_99"


# --- Stage 2: City-Catalog Entry, Lookup, Active Collection & Disambiguation ---

CITY_KURSK_ID = CityId(UUID(int=201))
CITY_KRASNOYARSK_ID = CityId(UUID(int=202))
CITY_MINSK_ID = CityId(UUID(int=203))
CITY_RETIRED_MINSK_ID = CityId(UUID(int=204))
CITY_MERGED_ID = CityId(UUID(int=205))
CITY_BOR_NN_ID = CityId(UUID(int=206))
CITY_BORISOGLEBSK_ID = CityId(UUID(int=207))
CITY_VYBORG_ID = CityId(UUID(int=208))

CITY_KURSK = CityCatalogEntry(
    CITY_KURSK_ID,
    "RU",
    "Железногорск",
    "Курская область",
    center=GeoPoint(Decimal("52.339"), Decimal("35.351")),
    max_radius_km=10,
)
CITY_KRASNOYARSK = CityCatalogEntry(
    CITY_KRASNOYARSK_ID, "RU", "Железногорск", "Красноярский край"
)
CITY_MINSK = CityCatalogEntry(CITY_MINSK_ID, "BY", "Минск", "Минская область")
CITY_RETIRED_MINSK = CityCatalogEntry(
    CITY_RETIRED_MINSK_ID,
    "BY",
    "Минск",
    "Историческое название",
    CityStatus.RETIRED,
)
CITY_MERGED = CityCatalogEntry(
    CITY_MERGED_ID,
    "RU",
    "Посёлок",
    "Курская область",
    CityStatus.MERGED,
    merged_into_city_id=CITY_KURSK_ID,
)
CITY_BOR_NN = CityCatalogEntry(CITY_BOR_NN_ID, "RU", "Бор", "Нижегородская область")
CITY_BORISOGLEBSK = CityCatalogEntry(
    CITY_BORISOGLEBSK_ID, "RU", "Борисоглебск", "Воронежская область"
)
CITY_VYBORG = CityCatalogEntry(CITY_VYBORG_ID, "RU", "Выборг", "Ленинградская область")

_CITY_ENTRY_DEFAULTS: dict[str, object] = {
    "city_id": CITY_KURSK_ID,
    "country_code": "RU",
    "name_ru": "Железногорск",
    "region_name": "Курская область",
    "status": CityStatus.ACTIVE,
    "merged_into_city_id": None,
    "center": None,
    "max_radius_km": None,
}


def _bypass_city_entry(
    *, omit: str | None = None, **overrides: object
) -> CityCatalogEntry:
    fields = dict(_CITY_ENTRY_DEFAULTS)
    fields.update(overrides)
    if omit is not None:
        fields.pop(omit, None)
    return _bypass(CityCatalogEntry, **fields)


class _HostileDecimal(Decimal):
    eq_calls: int
    hash_calls: int

    def __new__(cls, value: str) -> _HostileDecimal:
        obj = super().__new__(cls, value)
        obj.eq_calls = 0
        obj.hash_calls = 0
        return obj

    def __eq__(self, other: object) -> bool:
        self.eq_calls += 1
        return super().__eq__(other)

    def __hash__(self) -> int:
        self.hash_calls += 1
        return super().__hash__()


def test_validate_city_catalog_entry_preserves_lawful_active_and_inactive_entries() -> (
    None
):
    zero_norm = GeoPoint(Decimal("-0"), Decimal("12.34"))
    assert str(zero_norm.latitude) == "0.000000"
    assert str(zero_norm.longitude) == "12.340000"
    center_only = CityCatalogEntry(
        CityId(UUID(int=209)),
        "RU",
        f" {'а' * 100} ",
        f" {'б' * 120} ",
        center=zero_norm,
    )
    assert len(center_only.name_ru) == 100
    assert len(center_only.region_name) == 120
    assert center_only.max_radius_km is None
    boundary_max = CityCatalogEntry(
        CityId(UUID(int=210)),
        "RU",
        "Край",
        "Область",
        center=GeoPoint(Decimal("-90"), Decimal("180")),
        max_radius_km=500,
    )
    boundary_min = CityCatalogEntry(
        CityId(UUID(int=211)),
        "RU",
        "Центр",
        "Область",
        center=GeoPoint(Decimal("90"), Decimal("-180")),
        max_radius_km=1,
    )

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_city_catalog_entry,
    )

    for valid in (
        CITY_KURSK,
        CITY_KRASNOYARSK,
        CITY_RETIRED_MINSK,
        CITY_MERGED,
        center_only,
        boundary_max,
        boundary_min,
    ):
        assert validate_city_catalog_entry(valid) is valid


@pytest.mark.parametrize(
    "missing_slot",
    [
        "city_id",
        "country_code",
        "name_ru",
        "region_name",
        "status",
        "merged_into_city_id",
        "center",
        "max_radius_km",
    ],
)
def test_validate_city_catalog_entry_rejects_missing_slots(
    missing_slot: str,
) -> None:
    bad = _bypass_city_entry(omit=missing_slot)
    assert not hasattr(bad, missing_slot)

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_city_catalog_entry,
    )

    with pytest.raises(SavedSearchValidationError):
        validate_city_catalog_entry(bad)


def test_validate_city_catalog_entry_rejects_bad_ids_text_status_and_callbacks() -> (
    None
):
    hostile_uuid = _HostileUuid(int_value=201)
    hostile_str = _HostileStr("RU")
    hostile_name = _HostileStr("Казань")
    hostile_enum = _HostileEnumLike()
    undeclared_status = object.__new__(CityStatus)

    access_calls: list[str] = []

    class _CityEntrySub(CityCatalogEntry):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    class _CityIdSub(CityId):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    entry_sub = object.__new__(_CityEntrySub)
    city_id_sub = object.__new__(_CityIdSub)
    assert access_calls == []

    bad_entries: list[object] = [
        "not-a-city",
        entry_sub,
        _bypass_city_entry(city_id=CITY_KURSK_ID.value),
        _bypass_city_entry(city_id=_bypass(CityId)),
        _bypass_city_entry(city_id=_bypass(CityId, value=hostile_uuid)),
        _bypass_city_entry(city_id=_bypass(CityId, value=_bypass_uuid(set_int=False))),
        _bypass_city_entry(
            city_id=_bypass(CityId, value=_bypass_uuid(set_int=True, raw_int=-1))
        ),
        _bypass_city_entry(
            city_id=_bypass(CityId, value=_bypass_uuid(set_int=True, raw_int=1 << 128))
        ),
        _bypass_city_entry(city_id=city_id_sub),
        _bypass_city_entry(country_code=hostile_str),
        _bypass_city_entry(name_ru=hostile_name),
        _bypass_city_entry(region_name=hostile_name),
        _bypass_city_entry(status="ACTIVE"),
        _bypass_city_entry(status=undeclared_status),
        _bypass_city_entry(status=hostile_enum),
    ]
    for bad_code in ("ru", "R", "RUS", " R", "RФ", "R1", None):
        bad_entries.append(_bypass_city_entry(country_code=bad_code))
    for bad_text in (
        "",
        "  ",
        " Казань ",
        "Ка\nзань",
        "Ка\tзань",
        "Ка\x00зань",
        "Ка\u2028зань",
        "Ка\ud800зань",
        None,
    ):
        bad_entries.append(_bypass_city_entry(name_ru=bad_text))
        bad_entries.append(_bypass_city_entry(region_name=bad_text))
    bad_entries.append(_bypass_city_entry(name_ru="а" * 101))
    bad_entries.append(_bypass_city_entry(region_name="б" * 121))

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_city_catalog_entry,
    )

    for candidate in bad_entries:
        with pytest.raises(SavedSearchValidationError):
            validate_city_catalog_entry(candidate)
    assert hostile_uuid.eq_calls == 0
    assert hostile_uuid.hash_calls == 0
    assert hostile_str.eq_calls == 0
    assert hostile_str.hash_calls == 0
    assert hostile_name.eq_calls == 0
    assert hostile_name.hash_calls == 0
    assert hostile_enum.eq_calls == 0
    assert hostile_enum.hash_calls == 0
    assert hostile_enum.access_calls == 0
    assert access_calls == []


def test_validate_city_catalog_entry_rejects_merge_target_inconsistencies() -> None:
    hostile_uuid = _HostileUuid(int_value=202)
    bad_merges = (
        _bypass_city_entry(status=CityStatus.ACTIVE, merged_into_city_id=CITY_MINSK_ID),
        _bypass_city_entry(
            status=CityStatus.RETIRED, merged_into_city_id=CITY_MINSK_ID
        ),
        _bypass_city_entry(status=CityStatus.MERGED, merged_into_city_id=None),
        _bypass_city_entry(status=CityStatus.MERGED, merged_into_city_id=CITY_KURSK_ID),
        _bypass_city_entry(
            status=CityStatus.MERGED, merged_into_city_id=CITY_MINSK_ID.value
        ),
        _bypass_city_entry(
            status=CityStatus.MERGED, merged_into_city_id=_bypass(CityId)
        ),
        _bypass_city_entry(
            status=CityStatus.MERGED,
            merged_into_city_id=_bypass(CityId, value=hostile_uuid),
        ),
    )

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_city_catalog_entry,
    )

    for candidate in bad_merges:
        with pytest.raises(SavedSearchValidationError):
            validate_city_catalog_entry(candidate)
    assert hostile_uuid.eq_calls == 0
    assert hostile_uuid.hash_calls == 0


def test_validate_city_catalog_entry_rejects_bypassed_geopoint_and_radius() -> None:
    unquantized = _bypass(
        GeoPoint, latitude=Decimal("52.339"), longitude=Decimal("35.351000")
    )
    assert unquantized.latitude.as_tuple().exponent == -3
    neg_zero = _bypass(
        GeoPoint, latitude=Decimal("-0.000000"), longitude=Decimal("0.000000")
    )
    assert neg_zero.latitude.as_tuple().sign == 1

    hostile_dec = _HostileDecimal("52.339000")
    hostile_rad = _HostileInt(10)
    access_calls: list[str] = []

    class _GeoPointSub(GeoPoint):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    geo_sub = object.__new__(_GeoPointSub)
    assert access_calls == []

    missing_lat = _bypass(GeoPoint, longitude=Decimal("0.000000"))
    missing_lon = _bypass(GeoPoint, latitude=Decimal("0.000000"))
    assert not hasattr(missing_lat, "latitude")
    assert not hasattr(missing_lon, "longitude")

    canonical_zero = Decimal("0.000000")
    out_of_range_points = (
        _bypass(GeoPoint, latitude=Decimal("-90.000001"), longitude=canonical_zero),
        _bypass(GeoPoint, latitude=Decimal("90.000001"), longitude=canonical_zero),
        _bypass(GeoPoint, latitude=canonical_zero, longitude=Decimal("-180.000001")),
        _bypass(GeoPoint, latitude=canonical_zero, longitude=Decimal("180.000001")),
    )
    for point in out_of_range_points[:2]:
        assert point.longitude.as_tuple() == canonical_zero.as_tuple()
        assert abs(point.latitude) > Decimal("90")
    for point in out_of_range_points[2:]:
        assert point.latitude.as_tuple() == canonical_zero.as_tuple()
        assert abs(point.longitude) > Decimal("180")

    bad_points: list[object] = [
        (Decimal("0.000000"), Decimal("0.000000")),
        geo_sub,
        missing_lat,
        missing_lon,
        unquantized,
        neg_zero,
        _bypass(GeoPoint, latitude=hostile_dec, longitude=canonical_zero),
        _bypass(GeoPoint, latitude=canonical_zero, longitude=hostile_dec),
        *out_of_range_points,
    ]
    for bad_coord in (
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        Decimal("1.2345678"),
        Decimal("0.0000000"),
        0.0,
        0,
        False,
        "0.000000",
        None,
    ):
        bad_points.append(
            _bypass(GeoPoint, latitude=bad_coord, longitude=Decimal("0.000000"))
        )
        bad_points.append(
            _bypass(GeoPoint, latitude=Decimal("0.000000"), longitude=bad_coord)
        )

    valid_center = GeoPoint(Decimal("52.339"), Decimal("35.351"))
    bad_radii: tuple[object, ...] = (0, -1, 501, True, False, 1.0, "10", hostile_rad)

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_city_catalog_entry,
    )

    for bad_point in bad_points:
        with pytest.raises(SavedSearchValidationError):
            validate_city_catalog_entry(_bypass_city_entry(center=bad_point))
    with pytest.raises(SavedSearchValidationError):
        validate_city_catalog_entry(_bypass_city_entry(center=None, max_radius_km=10))
    for bad_radius in bad_radii:
        with pytest.raises(SavedSearchValidationError):
            validate_city_catalog_entry(
                _bypass_city_entry(center=valid_center, max_radius_km=bad_radius)
            )
    assert hostile_dec.eq_calls == 0
    assert hostile_dec.hash_calls == 0
    assert hostile_rad.eq_calls == 0
    assert hostile_rad.hash_calls == 0
    assert access_calls == []


def test_validate_city_lookup_distinguishes_missing_inactive_and_mismatch() -> None:
    hostile_uuid = _HostileUuid(int_value=201)
    access_calls: list[str] = []

    class _CityIdSub(CityId):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    id_sub = object.__new__(_CityIdSub)
    assert access_calls == []

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_city_lookup_response,
    )

    assert validate_city_lookup_response(CITY_KURSK_ID, None) is None
    assert validate_city_lookup_response(CITY_KURSK_ID, CITY_KURSK) is CITY_KURSK
    assert (
        validate_city_lookup_response(CITY_RETIRED_MINSK_ID, CITY_RETIRED_MINSK)
        is CITY_RETIRED_MINSK
    )
    assert validate_city_lookup_response(CITY_MERGED_ID, CITY_MERGED) is CITY_MERGED

    # Silent redirect from MERGED ID to merge target must be rejected.
    with pytest.raises(SavedSearchValidationError):
        validate_city_lookup_response(CITY_MERGED_ID, CITY_KURSK)
    with pytest.raises(SavedSearchValidationError):
        validate_city_lookup_response(CITY_KURSK_ID, CITY_MINSK)
    with pytest.raises(SavedSearchValidationError):
        validate_city_lookup_response(CITY_KURSK_ID, "not-an-entry")

    # Malformed expected_city_id rejected even when lookup returns None.
    for bad_expected in (
        CITY_KURSK_ID.value,
        _bypass(CityId),
        _bypass(CityId, value=hostile_uuid),
        id_sub,
    ):
        with pytest.raises(SavedSearchValidationError):
            validate_city_lookup_response(bad_expected, None)
    assert hostile_uuid.eq_calls == 0
    assert hostile_uuid.hash_calls == 0
    assert access_calls == []


def test_validate_active_cities_requires_exact_unique_active_tuple() -> None:
    duplicate_same_id = CityCatalogEntry(
        CITY_MINSK_ID, "BY", "Минск", "Минская область"
    )
    access_calls: list[str] = []

    class _TupleSub(tuple[CityCatalogEntry, ...]):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    tuple_sub = _TupleSub((CITY_MINSK,))
    access_calls.clear()
    assert access_calls == []

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_active_cities,
    )

    empty: tuple[CityCatalogEntry, ...] = ()
    active = (CITY_KURSK, CITY_KRASNOYARSK, CITY_MINSK)
    assert validate_active_cities(empty) is empty
    assert validate_active_cities(active) is active

    for bad_collection in (
        [CITY_KURSK],
        {CITY_KURSK},
        (item for item in active),
        None,
        tuple_sub,
        (CITY_KURSK, CITY_KURSK),
        (CITY_MINSK, duplicate_same_id),
        (CITY_KURSK, CITY_RETIRED_MINSK),
        (CITY_KURSK, CITY_MERGED),
        (_bypass_city_entry(country_code="ru"),),
    ):
        with pytest.raises(SavedSearchValidationError):
            validate_active_cities(bad_collection)
    assert access_calls == []


def test_validate_city_disambiguation_separates_exact_homonyms_from_substrings() -> (
    None
):
    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_city_disambiguation,
    )

    homonym = validate_city_disambiguation(
        CITY_KURSK, (CITY_KURSK, CITY_KRASNOYARSK, CITY_MINSK)
    )
    assert homonym.selected_city is CITY_KURSK
    assert homonym.exact_homonyms == (CITY_KURSK, CITY_KRASNOYARSK)
    assert homonym.has_other_active_homonym is True

    # Separately constructed, fully equivalent selected and active entries match.
    kursk_copy = CityCatalogEntry(
        CityId(UUID(int=201)),
        "RU",
        "Железногорск",
        "Курская область",
        center=GeoPoint(Decimal("52.339"), Decimal("35.351")),
        max_radius_km=10,
    )
    assert kursk_copy is not CITY_KURSK
    assert kursk_copy.city_id is not CITY_KURSK.city_id
    assert kursk_copy.center is not CITY_KURSK.center
    assert kursk_copy == CITY_KURSK
    equiv = validate_city_disambiguation(CITY_KURSK, (kursk_copy, CITY_KRASNOYARSK))
    assert equiv.selected_city is CITY_KURSK
    assert equiv.exact_homonyms == (kursk_copy, CITY_KRASNOYARSK)
    assert equiv.has_other_active_homonym is True

    unique_active = validate_city_disambiguation(
        CITY_MINSK, (CITY_KURSK, CITY_KRASNOYARSK, CITY_MINSK)
    )
    assert unique_active.exact_homonyms == (CITY_MINSK,)
    assert unique_active.has_other_active_homonym is False

    substring_only = validate_city_disambiguation(
        CITY_BOR_NN, (CITY_BOR_NN, CITY_BORISOGLEBSK, CITY_VYBORG)
    )
    assert substring_only.exact_homonyms == (CITY_BOR_NN,)
    assert substring_only.has_other_active_homonym is False

    retired_collides = validate_city_disambiguation(CITY_RETIRED_MINSK, (CITY_MINSK,))
    assert retired_collides.selected_city is CITY_RETIRED_MINSK
    assert retired_collides.exact_homonyms == (CITY_MINSK,)
    assert retired_collides.has_other_active_homonym is True

    merged_no_collision = validate_city_disambiguation(
        CITY_MERGED, (CITY_KURSK, CITY_MINSK)
    )
    assert merged_no_collision.selected_city is CITY_MERGED
    assert merged_no_collision.exact_homonyms == ()
    assert merged_no_collision.has_other_active_homonym is False


def test_validate_city_disambiguation_rejects_missing_divergent_or_inactive_id() -> (
    None
):
    divergent_country = replace(CITY_KURSK, country_code="BY")
    divergent_name = replace(CITY_KURSK, name_ru="Железногорск-2")
    divergent_region = replace(CITY_KURSK, region_name="Другая область")
    divergent_lat = replace(
        CITY_KURSK, center=GeoPoint(Decimal("52.340"), Decimal("35.351"))
    )
    divergent_lon = replace(
        CITY_KURSK, center=GeoPoint(Decimal("52.339"), Decimal("35.352"))
    )
    divergent_radius = replace(CITY_KURSK, max_radius_km=25)
    divergent_no_radius = replace(CITY_KURSK, max_radius_km=None)

    assert divergent_country.center == CITY_KURSK.center
    assert divergent_country.max_radius_km == CITY_KURSK.max_radius_km
    assert divergent_name.center == CITY_KURSK.center
    assert divergent_name.max_radius_km == CITY_KURSK.max_radius_km
    assert divergent_region.center == CITY_KURSK.center
    assert divergent_region.max_radius_km == CITY_KURSK.max_radius_km
    assert divergent_lat.center is not None
    assert CITY_KURSK.center is not None
    assert divergent_lat.center.latitude != CITY_KURSK.center.latitude
    assert divergent_lat.center.longitude == CITY_KURSK.center.longitude
    assert divergent_lon.center is not None
    assert divergent_lon.center.latitude == CITY_KURSK.center.latitude
    assert divergent_lon.center.longitude != CITY_KURSK.center.longitude
    assert divergent_radius.center == CITY_KURSK.center
    assert divergent_no_radius.center == CITY_KURSK.center

    center_only = replace(CITY_KURSK, max_radius_km=None)
    center_absent = replace(center_only, center=None)
    assert center_only.center is not None
    assert center_absent.center is None
    assert center_only.max_radius_km is None
    assert center_absent.max_radius_km is None

    divergent_variants = (
        divergent_country,
        divergent_name,
        divergent_region,
        divergent_lat,
        divergent_lon,
        divergent_radius,
        divergent_no_radius,
    )
    retired_as_active = CityCatalogEntry(
        CITY_RETIRED_MINSK_ID, "BY", "Минск", "Историческое название"
    )
    merged_as_active = CityCatalogEntry(
        CITY_MERGED_ID, "RU", "Посёлок", "Курская область"
    )

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_city_disambiguation,
    )

    with pytest.raises(SavedSearchValidationError):
        validate_city_disambiguation(CITY_KURSK, ())
    with pytest.raises(SavedSearchValidationError):
        validate_city_disambiguation(CITY_KURSK, (CITY_MINSK,))
    for variant in divergent_variants:
        with pytest.raises(SavedSearchValidationError):
            validate_city_disambiguation(CITY_KURSK, (variant, CITY_MINSK))
    with pytest.raises(SavedSearchValidationError):
        validate_city_disambiguation(center_only, (center_absent, CITY_MINSK))
    with pytest.raises(SavedSearchValidationError):
        validate_city_disambiguation(CITY_RETIRED_MINSK, (retired_as_active,))
    with pytest.raises(SavedSearchValidationError):
        validate_city_disambiguation(CITY_MERGED, (merged_as_active, CITY_KURSK))


def test_active_city_disambiguation_direct_construction_and_derived_fields() -> None:
    access_calls: list[str] = []

    class _EntrySub(CityCatalogEntry):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    class _TupleSub(tuple[CityCatalogEntry, ...]):
        def __getattribute__(self, name: str) -> object:
            access_calls.append(name)
            return super().__getattribute__(name)

    entry_sub = object.__new__(_EntrySub)
    tuple_sub = _TupleSub((CITY_KURSK,))
    access_calls.clear()
    assert access_calls == []

    from marketplace.discovery.application.saved_search_boundary_checks import (
        ActiveCityDisambiguation,
    )

    class _DisambigSub(ActiveCityDisambiguation):
        pass

    helper_calls: list[str] = []

    class _DisambigOverrideSub(ActiveCityDisambiguation):
        def _validate_and_populate(self) -> None:
            helper_calls.append("_validate_and_populate")

    assert _DisambigOverrideSub.__post_init__ is ActiveCityDisambiguation.__post_init__
    assert helper_calls == []

    direct = ActiveCityDisambiguation(CITY_KURSK, (CITY_KURSK, CITY_KRASNOYARSK))
    assert direct.exact_homonyms == (CITY_KURSK, CITY_KRASNOYARSK)
    assert direct.has_other_active_homonym is True

    with pytest.raises(SavedSearchValidationError):
        _DisambigSub(CITY_KURSK, (CITY_KURSK,))
    with pytest.raises(SavedSearchValidationError):
        _DisambigOverrideSub(CITY_KURSK, (CITY_KURSK,))
    assert helper_calls == []
    with pytest.raises(SavedSearchValidationError):
        ActiveCityDisambiguation(entry_sub, (CITY_KURSK,))
    with pytest.raises(SavedSearchValidationError):
        ActiveCityDisambiguation(CITY_KURSK, tuple_sub)
    assert access_calls == []

    ctor = cast(Callable[..., ActiveCityDisambiguation], ActiveCityDisambiguation)
    with pytest.raises(TypeError):
        ctor(CITY_KURSK, (CITY_KURSK,), exact_homonyms=())
    with pytest.raises(TypeError):
        ctor(CITY_KURSK, (CITY_KURSK,), has_other_active_homonym=True)


def test_city_errors_and_disambiguation_repr_never_leak_private_values() -> None:
    secret_uuid = UUID("00000000-0000-0000-0000-000000cafe99")
    bad_geo = _bypass(
        GeoPoint,
        latitude=Decimal("52.3390012"),
        longitude=Decimal("-35.3510023"),
    )
    bad_geo_entry = _bypass_city_entry(city_id=CityId(secret_uuid), center=bad_geo)
    bad_text_entry = _bypass_city_entry(
        city_id=CityId(secret_uuid),
        name_ru=" СекретныйГород99 ",
        region_name="СекретныйРегион99",
    )
    bad_status_entry = _bypass_city_entry(status=object.__new__(CityStatus))
    sentinel = "PRIVATE_CITY_SENTINEL_8241"

    from marketplace.discovery.application.saved_search_boundary_checks import (
        ActiveCityDisambiguation,
        validate_active_cities,
        validate_city_catalog_entry,
        validate_city_disambiguation,
        validate_city_lookup_response,
    )

    # Translated GeoPoint failure and delegated text validation failure.
    geo_exc = _assert_chain_suppressed(
        lambda: validate_city_catalog_entry(bad_geo_entry), sentinel
    )
    text_exc = _assert_chain_suppressed(
        lambda: validate_city_catalog_entry(bad_text_entry), sentinel
    )
    for exc in (geo_exc, text_exc):
        msg = str(exc)
        for secret in (
            "52.3390012",
            "-35.3510023",
            "СекретныйГород99",
            "СекретныйРегион99",
            str(secret_uuid),
        ):
            assert secret not in msg

    # Direct rejections and delegated helper failures across city entry points.
    _assert_chain_suppressed(
        lambda: validate_city_catalog_entry(bad_status_entry), sentinel
    )
    _assert_chain_suppressed(
        lambda: validate_city_lookup_response("bad-city-id", None), sentinel
    )
    _assert_chain_suppressed(
        lambda: validate_city_lookup_response(CITY_KURSK_ID, CITY_MINSK), sentinel
    )
    _assert_chain_suppressed(lambda: validate_active_cities([CITY_KURSK]), sentinel)
    _assert_chain_suppressed(
        lambda: validate_city_disambiguation(CITY_KURSK, ()), sentinel
    )
    _assert_chain_suppressed(lambda: ActiveCityDisambiguation(CITY_KURSK, ()), sentinel)

    disambig = ActiveCityDisambiguation(CITY_KURSK, (CITY_KURSK,))
    disambig_repr = repr(disambig)
    for private in (
        "Железногорск",
        "Курская область",
        "52.339",
        "35.351",
        str(CITY_KURSK_ID.value),
    ):
        assert private not in disambig_repr


_FORBIDDEN_BOUNDARY_PREFIXES = (
    "marketplace.discovery.application.saved_search_ports",
    "marketplace.discovery.application.saved_search_service",
    "marketplace.discovery.application.saved_search_reads",
    "marketplace.discovery.application.saved_search_read_catalog",
    "marketplace.discovery.application.catalog",
    "marketplace.discovery.application.detail",
    "marketplace.discovery.application.search",
    "marketplace.discovery.infrastructure",
    "marketplace.http",
)


def _is_forbidden_boundary_target(target: str) -> bool:
    return any(
        target == prefix or target.startswith(f"{prefix}.")
        for prefix in _FORBIDDEN_BOUNDARY_PREFIXES
    )


def _import_from_targets(node: ast.ImportFrom) -> tuple[list[str], list[str]]:
    if node.level != 0:
        return [], [f"relative:{'.' * node.level}{node.module or ''}"]
    if node.module is None:
        return [], []
    targets = [node.module]
    direct_violations: list[str] = []
    for alias in node.names:
        if alias.name == "*":
            if node.module == "marketplace.discovery.application":
                direct_violations.append(f"{node.module}.*")
        else:
            targets.append(f"{node.module}.{alias.name}")
    return targets, direct_violations


def _forbidden_sibling_imports(source_text: str, filename: str) -> list[str]:
    tree = ast.parse(source_text, filename=filename)
    targets: list[str] = []
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            node_targets, node_violations = _import_from_targets(node)
            targets.extend(node_targets)
            violations.extend(node_violations)
    violations.extend(t for t in targets if _is_forbidden_boundary_target(t))
    return violations


def test_boundary_checks_module_never_imports_ports_or_orchestration_siblings() -> None:
    module_path = (
        Path(__file__).resolve().parents[2]
        / "src/marketplace/discovery/application/saved_search_boundary_checks.py"
    )
    violations = _forbidden_sibling_imports(
        module_path.read_text(encoding="utf-8"), str(module_path)
    )
    assert not violations, violations


@pytest.mark.parametrize(
    ("snippet", "expected_violations"),
    [
        (
            "from marketplace.discovery.application import saved_search_reads",
            ["marketplace.discovery.application.saved_search_reads"],
        ),
        (
            "from marketplace.discovery.application import saved_search_read_catalog",
            ["marketplace.discovery.application.saved_search_read_catalog"],
        ),
        (
            "from marketplace.discovery.application import saved_search_ports\n",
            ["marketplace.discovery.application.saved_search_ports"],
        ),
        (
            "from marketplace.discovery.application import (\n"
            "    saved_search_ports as ports,\n"
            ")\n",
            ["marketplace.discovery.application.saved_search_ports"],
        ),
        (
            "from marketplace.discovery.application import saved_search_service\n",
            ["marketplace.discovery.application.saved_search_service"],
        ),
        (
            "from marketplace.discovery.application import (\n"
            "    saved_search_service as service,\n"
            ")\n",
            ["marketplace.discovery.application.saved_search_service"],
        ),
        (
            "import marketplace.discovery.application.saved_search_service as service\n",
            ["marketplace.discovery.application.saved_search_service"],
        ),
        (
            "from marketplace.discovery.application.saved_search_service import (\n"
            "    SavedSearchService,\n"
            ")\n",
            [
                "marketplace.discovery.application.saved_search_service",
                "marketplace.discovery.application.saved_search_service."
                "SavedSearchService",
            ],
        ),
        (
            "from marketplace.discovery.application import catalog\n",
            ["marketplace.discovery.application.catalog"],
        ),
        (
            "from marketplace.discovery.application import catalog as city_catalog\n",
            ["marketplace.discovery.application.catalog"],
        ),
        (
            "from marketplace.discovery.application import detail\n",
            ["marketplace.discovery.application.detail"],
        ),
        (
            "from marketplace.discovery.application import detail as listing_detail\n",
            ["marketplace.discovery.application.detail"],
        ),
        (
            "from marketplace.discovery.application import search\n",
            ["marketplace.discovery.application.search"],
        ),
        (
            "from marketplace.discovery.application import search as public_search\n",
            ["marketplace.discovery.application.search"],
        ),
        (
            "from marketplace.discovery.application import (\n"
            "    saved_search_validation,\n"
            "    saved_search_ports,\n"
            ")\n",
            ["marketplace.discovery.application.saved_search_ports"],
        ),
        (
            "from marketplace.discovery.application import *\n",
            ["marketplace.discovery.application.*"],
        ),
        (
            "import marketplace.discovery.application.saved_search_ports as ports\n",
            ["marketplace.discovery.application.saved_search_ports"],
        ),
        (
            "from marketplace.discovery.application.saved_search_ports import (\n"
            "    SavedSearchView,\n"
            ")\n",
            [
                "marketplace.discovery.application.saved_search_ports",
                "marketplace.discovery.application.saved_search_ports.SavedSearchView",
            ],
        ),
        (
            "from marketplace.discovery.infrastructure import repository\n",
            [
                "marketplace.discovery.infrastructure",
                "marketplace.discovery.infrastructure.repository",
            ],
        ),
        (
            "from marketplace.http import discovery\n",
            ["marketplace.http", "marketplace.http.discovery"],
        ),
        (
            "from . import saved_search_ports\n",
            ["relative:."],
        ),
        (
            "from marketplace.discovery.application import saved_search_validation\n",
            [],
        ),
        (
            "from marketplace.discovery.application.saved_search_validation import (\n"
            "    read_slot,\n"
            ")\n",
            [],
        ),
    ],
)
def test_boundary_checks_isolation_guard_rejects_package_and_aliased_imports(
    snippet: str, expected_violations: list[str]
) -> None:
    assert _forbidden_sibling_imports(snippet, "probe.py") == expected_violations
