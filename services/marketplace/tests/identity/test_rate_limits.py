"""Preventive limits for trusted identity actions (ID-010)."""

import asyncio
from asyncio import run
from collections.abc import Callable, Mapping
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from runpy import run_path
from types import MappingProxyType
from typing import Protocol, cast
from uuid import UUID

import pytest

from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimiterUnavailableError,
    RateLimitExceededError,
    RateLimitStore,
)
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import AdministrativeAccess
from marketplace.identity.domain.rate_limits import (
    IDENTITY_RATE_LIMIT_RULES,
    RateLimitAction,
    RateLimitDecision,
    RateLimitFailureMode,
    RateLimitRule,
    rate_limit_key,
    rule_for_action,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)


class ObservableStore(RateLimitStore, Protocol):
    calls: list[tuple[str, int, int]]
    unavailable: bool


class ObservableUnitOfWork(IdentityUnitOfWork, Protocol):
    lookups: list[TelegramUserId]
    saves: int
    adds: int
    commits: int


class UnitOfWorkFactory(Protocol):
    def __call__(
        self,
        committed: dict[TelegramUserId, RegisteredUser],
        *,
        administrative_access: dict[UserId, AdministrativeAccess],
    ) -> ObservableUnitOfWork: ...


# Pytest importlib mode leaves sibling test modules off the import path.
in_memory_store: Callable[[Callable[[], datetime]], ObservableStore] = run_path(
    str(Path(__file__).with_name("fake_rate_limits.py"))
)["InMemoryRateLimitStore"]
in_memory_uow: UnitOfWorkFactory = run_path(
    str(Path(__file__).with_name("in_memory.py"))
)["InMemoryIdentityUnitOfWork"]


NOW = datetime(2026, 1, 1, 12, 0, 17, tzinfo=UTC)
ENTER = RateLimitAction.IDENTITY_ENTER
REGISTER = RateLimitAction.IDENTITY_REGISTER
PROFILE = RateLimitAction.IDENTITY_PROFILE_UPDATE
CONSENT = RateLimitAction.IDENTITY_CONSENT_UPDATE
SUBMIT = RateLimitAction.LISTING_SUBMIT
SEARCH = RateLimitAction.LISTING_SEARCH
RADIUS = RateLimitAction.LISTING_RADIUS_SEARCH
CLOSED = RateLimitFailureMode.FAIL_CLOSED
OPEN = RateLimitFailureMode.FAIL_OPEN
ACTOR = TrustedTelegramIdentity(TelegramUserId(12345), "@First_Name")


def _detail_action() -> RateLimitAction:
    detail = getattr(RateLimitAction, "LISTING_DETAIL", None)
    assert isinstance(detail, RateLimitAction)
    return detail


def _direct_contact_action() -> RateLimitAction:
    action = getattr(RateLimitAction, "DIRECT_CONTACT_DISCLOSE", None)
    assert isinstance(action, RateLimitAction)
    return action


def test_approved_rules() -> None:
    detail = _detail_action()
    direct_contact = _direct_contact_action()
    inquiry = getattr(RateLimitAction, "INQUIRY_CREATE", None)
    assert isinstance(inquiry, RateLimitAction)
    assert inquiry.value == "inquiry_create"
    assert detail.value == "listing_detail"
    assert direct_contact.value == "direct_contact_disclose"
    assert set(IDENTITY_RATE_LIMIT_RULES) == set(RateLimitAction)
    assert IDENTITY_RATE_LIMIT_RULES == {
        ENTER: RateLimitRule(ENTER, 30, 60, OPEN),
        REGISTER: RateLimitRule(REGISTER, 5, 60, CLOSED),
        PROFILE: RateLimitRule(PROFILE, 10, 60, CLOSED),
        CONSENT: RateLimitRule(CONSENT, 10, 60, CLOSED),
        SUBMIT: RateLimitRule(SUBMIT, 10, 3600, CLOSED),
        SEARCH: RateLimitRule(SEARCH, 30, 60, CLOSED),
        RADIUS: RateLimitRule(RADIUS, 5, 60, CLOSED),
        detail: RateLimitRule(detail, 30, 60, CLOSED),
        direct_contact: RateLimitRule(direct_contact, 10, 60, CLOSED),
        inquiry: RateLimitRule(inquiry, 10, 3600, CLOSED),
    }
    assert isinstance(IDENTITY_RATE_LIMIT_RULES, MappingProxyType)
    rule = rule_for_action(REGISTER)
    assert rule is IDENTITY_RATE_LIMIT_RULES[REGISTER]
    assert rule_for_action(detail) is IDENTITY_RATE_LIMIT_RULES[detail]
    assert rule_for_action(direct_contact) is IDENTITY_RATE_LIMIT_RULES[direct_contact]
    assert rule_for_action(SEARCH) == RateLimitRule(SEARCH, 30, 60, CLOSED)
    assert rule_for_action(RADIUS) == RateLimitRule(RADIUS, 5, 60, CLOSED)


@pytest.mark.parametrize(
    ("instance", "attribute"),
    [
        (rule_for_action(REGISTER), "max_requests"),
        (RateLimitDecision(True, 5, 0, 0), "allowed"),
    ],
)
def test_rule_and_decision_are_frozen(instance: object, attribute: str) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(instance, attribute, None)


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.0, "1", None])
def test_rule_requires_positive_strict_integers(value: object) -> None:
    with pytest.raises(IdentityValidationError):
        RateLimitRule(ENTER, cast(int, value), 60, OPEN)
    with pytest.raises(IdentityValidationError):
        RateLimitRule(ENTER, 1, cast(int, value), OPEN)


def test_invalid_action_mode_actor_and_rule_lookup() -> None:
    action = cast(RateLimitAction, ENTER.value)
    with pytest.raises(IdentityValidationError):
        RateLimitRule(action, 1, 2, OPEN)
    with pytest.raises(IdentityValidationError):
        RateLimitRule(ENTER, 1, 2, cast(RateLimitFailureMode, "FAIL_OPEN"))
    with pytest.raises(IdentityValidationError):
        rate_limit_key(action, ACTOR)
    with pytest.raises(IdentityValidationError):
        rate_limit_key(ENTER, cast(TrustedTelegramIdentity, ACTOR.telegram_user_id))
    with pytest.raises(IdentityValidationError):
        rule_for_action(action)
    with pytest.raises(IdentityValidationError):
        rule_for_action(ENTER, {})
    with pytest.raises(IdentityValidationError):
        rule_for_action(ENTER, {ENTER: rule_for_action(REGISTER)})


@pytest.mark.parametrize(
    ("action", "name"),
    [
        (ENTER, "identity_enter"),
        (REGISTER, "identity_register"),
        (PROFILE, "identity_profile_update"),
        (CONSENT, "identity_consent_update"),
        (SUBMIT, "listing_submit"),
    ],
)
def test_key_uses_only_action_and_trusted_id(
    action: RateLimitAction, name: str
) -> None:
    assert rate_limit_key(action, ACTOR) == f"marketplace:rl:{name}:12345"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("allowed", 1),
        ("limit", True),
        ("limit", 0),
        ("limit", -1),
        ("remaining", False),
        ("remaining", -1),
        ("remaining", 6),
        ("retry_after_seconds", False),
        ("retry_after_seconds", -1),
        ("retry_after_seconds", 1),
        ("bypassed_due_to_backend_failure", 0),
    ],
)
def test_invalid_decision_field(field: str, value: object) -> None:
    with pytest.raises(IdentityValidationError):
        replace(RateLimitDecision(True, 5, 0, 0), **{field: value})


@pytest.mark.parametrize(
    ("remaining", "retry", "bypassed"),
    [(1, 1, False), (0, 0, False), (0, -1, False), (0, 1, True)],
)
def test_blocked_decision_invariants(
    remaining: int, retry: int, bypassed: bool
) -> None:
    with pytest.raises(IdentityValidationError):
        RateLimitDecision(False, 5, remaining, retry, bypassed)


@pytest.fixture
def store() -> ObservableStore:
    return in_memory_store(lambda: NOW)


@pytest.fixture
def limiter(store: ObservableStore) -> PreventiveRateLimitService:
    return PreventiveRateLimitService(store)


@pytest.mark.parametrize(
    "rules",
    [
        {},
        None,
        [(ENTER, rule_for_action(ENTER))],
        {ENTER.value: rule_for_action(ENTER)},
        {ENTER: object()},
        {ENTER: rule_for_action(ENTER), REGISTER: rule_for_action(PROFILE)},
    ],
)
def test_invalid_rules_rejected_at_construction(
    store: ObservableStore, rules: object
) -> None:
    with pytest.raises(IdentityValidationError):
        PreventiveRateLimitService(
            store, rules=cast(Mapping[RateLimitAction, RateLimitRule], rules)
        )


def test_lookup_rejects_non_mapping() -> None:
    with pytest.raises(IdentityValidationError):
        rule_for_action(ENTER, cast(Mapping[RateLimitAction, RateLimitRule], None))


def test_custom_rules_are_snapshotted_and_missing_actions_rejected(
    store: ObservableStore,
) -> None:
    rules = {ENTER: RateLimitRule(ENTER, 1, 7, CLOSED)}
    limiter = PreventiveRateLimitService(store, rules=rules)
    rules.clear()
    with pytest.raises(IdentityValidationError):
        run(limiter.enforce(actor=ACTOR, action=REGISTER))
    assert store.calls == []
    assert run(limiter.enforce(actor=ACTOR, action=ENTER)) == RateLimitDecision(
        True, 1, 0, 0
    )
    assert store.calls == [("marketplace:rl:identity_enter:12345", 1, 7)]
    store.unavailable = True
    with pytest.raises(RateLimiterUnavailableError):
        run(limiter.enforce(actor=ACTOR, action=ENTER))


def test_invalid_or_spoofed_requests_never_touch_store(
    limiter: PreventiveRateLimitService, store: ObservableStore
) -> None:
    with pytest.raises(IdentityValidationError):
        run(limiter.enforce(actor=cast(TrustedTelegramIdentity, 12345), action=ENTER))
    with pytest.raises(IdentityValidationError):
        run(limiter.enforce(actor=ACTOR, action=cast(RateLimitAction, ENTER.value)))
    with pytest.raises(ActorMismatchError):
        run(limiter.enforce(actor=ACTOR, action=REGISTER, claimed_telegram_user_id=999))
    assert store.calls == []
    decision = run(
        limiter.enforce(actor=ACTOR, action=REGISTER, claimed_telegram_user_id=12345)
    )
    assert decision == RateLimitDecision(True, 5, 4, 0)


@pytest.mark.parametrize(
    ("action", "limit"), [(ENTER, 30), (REGISTER, 5), (PROFILE, 10), (CONSENT, 10)]
)
def test_fixed_window_boundary_and_retry_delay(
    action: RateLimitAction, limit: int
) -> None:
    now = NOW.astimezone(timezone(timedelta(hours=2)))
    limiter = PreventiveRateLimitService(in_memory_store(lambda: now))
    for remaining in reversed(range(limit)):
        assert run(limiter.enforce(actor=ACTOR, action=action)) == RateLimitDecision(
            True, limit, remaining, 0
        )

    for elapsed, retry in [(0, 60), (1.25, 59), (59, 1), (59.999999, 1)]:
        now = NOW + timedelta(seconds=elapsed)
        with pytest.raises(RateLimitExceededError) as denied:
            run(limiter.enforce(actor=ACTOR, action=action))
        assert denied.value.action is action
        assert denied.value.limit == limit
        assert denied.value.retry_after_seconds == retry
        assert not isinstance(denied.value, PermissionError)

    for elapsed in (60, 121):
        now = NOW + timedelta(seconds=elapsed)
        assert run(limiter.enforce(actor=ACTOR, action=action)) == RateLimitDecision(
            True, limit, limit - 1, 0
        )


def test_fake_rejects_naive_clock() -> None:
    limiter = PreventiveRateLimitService(
        in_memory_store(lambda: NOW.replace(tzinfo=None))
    )
    with pytest.raises(IdentityValidationError):
        run(limiter.enforce(actor=ACTOR, action=ENTER))


def test_quota_is_per_action_and_telegram_id(
    limiter: PreventiveRateLimitService,
) -> None:
    renamed = replace(ACTOR, telegram_username="renamed")
    other = replace(ACTOR, telegram_user_id=TelegramUserId(67890))
    assert run(limiter.enforce(actor=ACTOR, action=PROFILE)).remaining == 9
    assert run(limiter.enforce(actor=other, action=PROFILE)).remaining == 9
    assert run(limiter.enforce(actor=ACTOR, action=CONSENT)).remaining == 9
    assert run(limiter.enforce(actor=renamed, action=PROFILE)).remaining == 8


def test_concurrent_burst(limiter: PreventiveRateLimitService) -> None:
    async def burst() -> list[RateLimitDecision | BaseException]:
        return await asyncio.gather(
            *(limiter.enforce(actor=ACTOR, action=REGISTER) for _ in range(10)),
            return_exceptions=True,
        )

    results = run(burst())
    allowed = [r for r in results if isinstance(r, RateLimitDecision)]
    denied = [r for r in results if isinstance(r, RateLimitExceededError)]
    assert sorted(r.remaining for r in allowed if r.allowed) == [0, 1, 2, 3, 4]
    assert len(denied) == 5
    assert all(r.retry_after_seconds == 60 and r.limit == 5 for r in denied)


@pytest.mark.parametrize("action", [REGISTER, PROFILE, CONSENT])
def test_failure_closes_writes_without_leaking_details(
    limiter: PreventiveRateLimitService,
    store: ObservableStore,
    action: RateLimitAction,
) -> None:
    store.unavailable = True
    with pytest.raises(RateLimiterUnavailableError) as error:
        run(limiter.enforce(actor=ACTOR, action=action))
    assert error.value.action is action
    assert "secret" not in str(error.value)
    assert error.value.__suppress_context__
    assert error.value.__cause__ is None
    assert not isinstance(error.value, PermissionError)


def test_entry_bypass_is_explicit_and_preserves_quota_on_recovery(
    limiter: PreventiveRateLimitService,
    store: ObservableStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert run(limiter.enforce(actor=ACTOR, action=ENTER)).remaining == 29
    store.unavailable = True
    assert run(limiter.enforce(actor=ACTOR, action=ENTER)) == RateLimitDecision(
        True, 30, 30, 0, bypassed_due_to_backend_failure=True
    )
    assert "identity_enter" in caplog.text
    assert "secret" not in caplog.text
    assert "12345" not in caplog.text
    store.unavailable = False
    assert run(limiter.enforce(actor=ACTOR, action=ENTER)).remaining == 28


def test_malformed_store_response_never_bypasses_enforcement() -> None:
    class InvalidStore:
        async def consume(
            self, *, key: str, max_requests: int, window_seconds: int
        ) -> object:
            return object()

    limiter = PreventiveRateLimitService(cast(RateLimitStore, InvalidStore()))
    with pytest.raises(IdentityValidationError):
        run(limiter.enforce(actor=ACTOR, action=ENTER))


def identity_service(uow: ObservableUnitOfWork) -> IdentityService:
    return IdentityService(
        lambda: uow, user_id_factory=lambda: UserId(UUID(int=1)), clock=lambda: NOW
    )


def register(identity: IdentityService) -> RegisteredUser:
    return run(
        identity.register(
            actor=ACTOR,
            display_name="Owner",
            accepted_terms_version="1",
            acknowledged_privacy_notice_version="1",
            required_versions=RequiredLegalVersions("1", "1"),
        )
    )


def test_registration_outage_prevents_any_identity_work(
    limiter: PreventiveRateLimitService, store: ObservableStore
) -> None:
    store.unavailable = True
    users: dict[TelegramUserId, RegisteredUser] = {}
    uow = in_memory_uow(users, administrative_access={})
    with pytest.raises(RateLimiterUnavailableError):
        run(limiter.enforce(actor=ACTOR, action=REGISTER))
        register(identity_service(uow))
    assert uow.lookups == []
    assert uow.adds == uow.commits == 0
    assert users == {}


def test_bootstrapped_supermoderator_cannot_write_after_limit(
    limiter: PreventiveRateLimitService,
) -> None:
    users: dict[TelegramUserId, RegisteredUser] = {}
    grants: dict[UserId, AdministrativeAccess] = {}
    setup = in_memory_uow(users, administrative_access=grants)
    owner = register(identity_service(setup))
    bootstrap = SuperModeratorBootstrapService(
        lambda: setup, owner_telegram_user_id=ACTOR.telegram_user_id
    )
    access = run(bootstrap.bootstrap())
    assert access.is_super_moderator
    guarded = in_memory_uow(users, administrative_access=grants)
    updates = identity_service(guarded)
    for remaining in reversed(range(10)):
        assert run(limiter.enforce(actor=ACTOR, action=PROFILE)).remaining == remaining
    with pytest.raises(RateLimitExceededError):
        run(limiter.enforce(actor=ACTOR, action=PROFILE))
        run(updates.update_profile(actor=ACTOR, display_name="Changed"))
    assert guarded.lookups == []
    assert guarded.saves == guarded.commits == 0
    assert users == {ACTOR.telegram_user_id: owner}
    assert grants == {owner.user_id: access}


def test_listing_detail_key_fixed_window_and_search_isolation() -> None:
    detail = _detail_action()
    assert rate_limit_key(detail, ACTOR) == "marketplace:rl:listing_detail:12345"
    renamed = replace(ACTOR, telegram_username="renamed")
    other = replace(ACTOR, telegram_user_id=TelegramUserId(67890))
    assert rate_limit_key(detail, renamed) == "marketplace:rl:listing_detail:12345"
    assert rate_limit_key(detail, other) == "marketplace:rl:listing_detail:67890"

    now = NOW.astimezone(timezone(timedelta(hours=2)))
    store = in_memory_store(lambda: now)
    limiter = PreventiveRateLimitService(store)
    for remaining in reversed(range(30)):
        decision = run(limiter.enforce(actor=ACTOR, action=detail))
        assert decision == RateLimitDecision(True, 30, remaining, 0)

    for elapsed, retry in [(0, 60), (1.25, 59), (59, 1), (59.999999, 1)]:
        now = NOW + timedelta(seconds=elapsed)
        with pytest.raises(RateLimitExceededError) as denied:
            run(limiter.enforce(actor=ACTOR, action=detail))
        assert denied.value.action is detail
        assert denied.value.limit == 30
        assert denied.value.retry_after_seconds == retry
        assert not isinstance(denied.value, PermissionError)

    # Independent per-actor and per-action counters: search limits stay unchanged.
    assert run(limiter.enforce(actor=other, action=detail)) == RateLimitDecision(
        True, 30, 29, 0
    )
    assert run(limiter.enforce(actor=ACTOR, action=SEARCH)) == RateLimitDecision(
        True, 30, 29, 0
    )
    assert run(limiter.enforce(actor=ACTOR, action=RADIUS)) == RateLimitDecision(
        True, 5, 4, 0
    )

    now = NOW + timedelta(seconds=60)
    assert run(limiter.enforce(actor=ACTOR, action=detail)) == RateLimitDecision(
        True, 30, 29, 0
    )


def test_listing_detail_fails_closed_on_backend_outage(
    limiter: PreventiveRateLimitService,
    store: ObservableStore,
) -> None:
    detail = _detail_action()
    store.unavailable = True
    with pytest.raises(RateLimiterUnavailableError) as error:
        run(limiter.enforce(actor=ACTOR, action=detail))
    assert error.value.action is detail
    assert "secret" not in str(error.value)
    assert error.value.__suppress_context__
    assert error.value.__cause__ is None
    assert not isinstance(error.value, PermissionError)


def test_bootstrapped_supermoderator_obeys_listing_detail_limit(
    limiter: PreventiveRateLimitService,
) -> None:
    detail = _detail_action()
    users: dict[TelegramUserId, RegisteredUser] = {}
    grants: dict[UserId, AdministrativeAccess] = {}
    setup = in_memory_uow(users, administrative_access=grants)
    register(identity_service(setup))
    bootstrap = SuperModeratorBootstrapService(
        lambda: setup, owner_telegram_user_id=ACTOR.telegram_user_id
    )
    access = run(bootstrap.bootstrap())
    assert access.is_super_moderator
    for remaining in reversed(range(30)):
        assert run(limiter.enforce(actor=ACTOR, action=detail)).remaining == remaining
    with pytest.raises(RateLimitExceededError) as denied:
        run(limiter.enforce(actor=ACTOR, action=detail))
    assert denied.value.action is detail
    assert denied.value.limit == 30
    assert denied.value.retry_after_seconds == 60


def test_direct_contact_key_fixed_window_and_action_isolation() -> None:
    direct = _direct_contact_action()
    detail = _detail_action()
    assert (
        rate_limit_key(direct, ACTOR) == "marketplace:rl:direct_contact_disclose:12345"
    )
    renamed = replace(ACTOR, telegram_username="renamed")
    other = replace(ACTOR, telegram_user_id=TelegramUserId(67890))
    assert (
        rate_limit_key(direct, renamed)
        == "marketplace:rl:direct_contact_disclose:12345"
    )
    assert (
        rate_limit_key(direct, other) == "marketplace:rl:direct_contact_disclose:67890"
    )

    now = NOW.astimezone(timezone(timedelta(hours=2)))
    store = in_memory_store(lambda: now)
    limiter = PreventiveRateLimitService(store)
    for remaining in reversed(range(10)):
        decision = run(limiter.enforce(actor=ACTOR, action=direct))
        assert decision == RateLimitDecision(True, 10, remaining, 0)

    for elapsed, retry in [(0, 60), (1.25, 59), (59, 1), (59.999999, 1)]:
        now = NOW + timedelta(seconds=elapsed)
        with pytest.raises(RateLimitExceededError) as denied:
            run(limiter.enforce(actor=ACTOR, action=direct))
        assert denied.value.action is direct
        assert denied.value.limit == 10
        assert denied.value.retry_after_seconds == retry
        assert not isinstance(denied.value, PermissionError)

    # Independent per-actor and per-action counters: consent and detail stay untouched.
    assert run(limiter.enforce(actor=other, action=direct)) == RateLimitDecision(
        True, 10, 9, 0
    )
    assert run(limiter.enforce(actor=ACTOR, action=CONSENT)) == RateLimitDecision(
        True, 10, 9, 0
    )
    assert run(limiter.enforce(actor=ACTOR, action=detail)) == RateLimitDecision(
        True, 30, 29, 0
    )

    now = NOW + timedelta(seconds=60)
    assert run(limiter.enforce(actor=ACTOR, action=direct)) == RateLimitDecision(
        True, 10, 9, 0
    )


def test_direct_contact_fails_closed_on_backend_outage(
    limiter: PreventiveRateLimitService,
    store: ObservableStore,
) -> None:
    direct = _direct_contact_action()
    store.unavailable = True
    with pytest.raises(RateLimiterUnavailableError) as error:
        run(limiter.enforce(actor=ACTOR, action=direct))
    assert error.value.action is direct
    assert "secret" not in str(error.value)
    assert error.value.__suppress_context__
    assert error.value.__cause__ is None
    assert not isinstance(error.value, PermissionError)


def test_bootstrapped_supermoderator_obeys_direct_contact_limit(
    limiter: PreventiveRateLimitService,
) -> None:
    direct = _direct_contact_action()
    users: dict[TelegramUserId, RegisteredUser] = {}
    grants: dict[UserId, AdministrativeAccess] = {}
    setup = in_memory_uow(users, administrative_access=grants)
    register(identity_service(setup))
    bootstrap = SuperModeratorBootstrapService(
        lambda: setup, owner_telegram_user_id=ACTOR.telegram_user_id
    )
    access = run(bootstrap.bootstrap())
    assert access.is_super_moderator
    for remaining in reversed(range(10)):
        assert run(limiter.enforce(actor=ACTOR, action=direct)).remaining == remaining
    with pytest.raises(RateLimitExceededError) as denied:
        run(limiter.enforce(actor=ACTOR, action=direct))
    assert denied.value.action is direct
    assert denied.value.limit == 10
    assert denied.value.retry_after_seconds == 60
