"""Identity use cases enforce actor quotas before opening a unit of work."""

from asyncio import run
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from typing import Protocol, cast
from unittest.mock import Mock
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
from marketplace.identity.domain.legal import (
    DirectContactDisclosureAction,
    RequiredLegalVersions,
)
from marketplace.identity.domain.rate_limits import RateLimitAction, rate_limit_key
from marketplace.identity.domain.user import RegisteredUser, RegistrationState
from marketplace.identity.domain.values import (
    ActorMismatchError,
    DuplicateRegistrationError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)


class ObservableStore(RateLimitStore, Protocol):
    calls: list[tuple[str, int, int]]
    unavailable: bool


class ObservableUnitOfWork(IdentityUnitOfWork, Protocol):
    committed: dict[TelegramUserId, RegisteredUser]
    lookups: list[TelegramUserId]
    adds: int
    saves: int
    commits: int


# Importlib test mode leaves sibling modules off the import path.
in_memory_store: Callable[[Callable[[], datetime]], ObservableStore] = run_path(
    str(Path(__file__).with_name("fake_rate_limits.py"))
)["InMemoryRateLimitStore"]
in_memory_uow: Callable[[], ObservableUnitOfWork] = run_path(
    str(Path(__file__).with_name("in_memory.py"))
)["InMemoryIdentityUnitOfWork"]

ACTOR = TrustedTelegramIdentity(TelegramUserId(12345))
REQUIRED = RequiredLegalVersions("terms-v1", "privacy-v1")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
USER_ID = UserId(UUID(int=1))
ENTER = RateLimitAction.IDENTITY_ENTER
REGISTER = RateLimitAction.IDENTITY_REGISTER
PROFILE = RateLimitAction.IDENTITY_PROFILE_UPDATE
CONSENT = RateLimitAction.IDENTITY_CONSENT_UPDATE


class Scenario:
    def __init__(self) -> None:
        self.now = NOW
        self.store = in_memory_store(lambda: self.now)
        self.uow = in_memory_uow()
        self.factory = Mock(return_value=self.uow)
        self.service = IdentityService(
            self.factory,
            user_id_factory=lambda: USER_ID,
            clock=lambda: self.now,
            rate_limiter=PreventiveRateLimitService(self.store),
        )

    def register(self, claim: int | None = None) -> RegisteredUser:
        return run(
            self.service.register(
                actor=ACTOR,
                display_name="Original",
                required_versions=REQUIRED,
                accepted_terms_version=REQUIRED.terms_version,
                acknowledged_privacy_notice_version=REQUIRED.privacy_notice_version,
                claimed_telegram_user_id=claim,
            )
        )

    def enter(self, claim: int | None = None) -> RegistrationState:
        return run(
            self.service.enter(
                actor=ACTOR, required_versions=REQUIRED, claimed_telegram_user_id=claim
            )
        ).state

    def profile(self, claim: int | None = None) -> RegisteredUser:
        return run(
            self.service.update_profile(
                actor=ACTOR, display_name="Changed", claimed_telegram_user_id=claim
            )
        )

    def legal(self, claim: int | None = None) -> RegisteredUser:
        return run(
            self.service.update_legal_records(
                actor=ACTOR,
                accepted_terms_version="terms-v2",
                claimed_telegram_user_id=claim,
            )
        )

    def disclosure(self, claim: int | None = None) -> RegisteredUser:
        return run(
            self.service.record_direct_contact_disclosure(
                actor=ACTOR,
                action=DirectContactDisclosureAction.GRANTED,
                version="v1",
                claimed_telegram_user_id=claim,
            )
        )

    def assert_denied(
        self, attempt: Callable[[], object], action: RateLimitAction, limit: int
    ) -> None:
        before = self.uow.committed.copy()
        counts = len(self.uow.lookups), self.uow.adds, self.uow.saves, self.uow.commits
        self.factory.reset_mock()
        with pytest.raises(RateLimitExceededError) as error:
            attempt()
        assert error.value.action is action
        assert error.value.limit == limit
        assert error.value.retry_after_seconds == 60
        self.factory.assert_not_called()
        assert counts == (
            len(self.uow.lookups),
            self.uow.adds,
            self.uow.saves,
            self.uow.commits,
        )
        assert self.uow.committed == before


def test_registration_counts_duplicate_attempts_before_repository_access() -> None:
    case = Scenario()
    registered = case.register()
    for _ in range(4):
        with pytest.raises(DuplicateRegistrationError):
            case.register()
    case.assert_denied(case.register, REGISTER, 5)
    assert case.store.calls == [(rate_limit_key(REGISTER, ACTOR), 5, 60)] * 6
    assert case.uow.committed == {ACTOR.telegram_user_id: registered}
    assert (len(case.uow.lookups), case.uow.adds, case.uow.commits) == (5, 1, 1)


@pytest.fixture(params=["ordinary", "supermoderator"])
def registered(request: pytest.FixtureRequest) -> Scenario:
    case = Scenario()
    case.register()
    if request.param == "supermoderator":
        bootstrap = SuperModeratorBootstrapService(
            case.factory, owner_telegram_user_id=ACTOR.telegram_user_id
        )
        assert run(bootstrap.bootstrap()).is_super_moderator
    case.store.calls.clear()
    return case


def test_entry_limit_and_recovery(registered: Scenario) -> None:
    for _ in range(30):
        assert registered.enter() is RegistrationState.REGISTERED_CURRENT
    registered.assert_denied(registered.enter, ENTER, 30)
    assert registered.store.calls == [(rate_limit_key(ENTER, ACTOR), 30, 60)] * 31
    registered.now += timedelta(seconds=60)
    assert registered.enter() is RegistrationState.REGISTERED_CURRENT


def test_profile_limit(registered: Scenario) -> None:
    for _ in range(10):
        assert registered.profile().display_name == "Changed"
    registered.assert_denied(registered.profile, PROFILE, 10)
    assert registered.store.calls == [(rate_limit_key(PROFILE, ACTOR), 10, 60)] * 11


def test_consent_operations_share_one_window(registered: Scenario) -> None:
    for count in range(1, 6):
        registered.legal()
        assert len(registered.disclosure().direct_contact_disclosure_history) == count
    registered.assert_denied(registered.legal, CONSENT, 10)
    registered.assert_denied(registered.disclosure, CONSENT, 10)
    assert registered.store.calls == [(rate_limit_key(CONSENT, ACTOR), 10, 60)] * 12


@pytest.mark.parametrize(
    ("attempt", "action"),
    [
        (Scenario.register, REGISTER),
        (Scenario.profile, PROFILE),
        (Scenario.legal, CONSENT),
        (Scenario.disclosure, CONSENT),
    ],
)
def test_outage_blocks_writes_before_opening_uow(
    attempt: Callable[[Scenario], RegisteredUser], action: RateLimitAction
) -> None:
    case = Scenario()
    if action is not REGISTER:
        case.uow.committed[ACTOR.telegram_user_id] = Scenario().register()
    before = case.uow.committed.copy()
    case.store.unavailable = True
    with pytest.raises(RateLimiterUnavailableError) as error:
        attempt(case)
    assert error.value.action is action
    case.factory.assert_not_called()
    assert case.uow.lookups == []
    assert case.uow.adds == case.uow.saves == case.uow.commits == 0
    assert case.uow.committed == before


def test_entry_still_reads_identity_during_outage() -> None:
    case = Scenario()
    case.store.unavailable = True
    assert case.enter() is RegistrationState.UNREGISTERED
    assert case.store.calls == [(rate_limit_key(ENTER, ACTOR), 30, 60)]
    assert case.uow.lookups == [ACTOR.telegram_user_id]


@pytest.mark.parametrize(
    "attempt",
    [
        Scenario.enter,
        Scenario.register,
        Scenario.profile,
        Scenario.legal,
        Scenario.disclosure,
    ],
)
def test_spoofed_claim_never_consumes_quota(
    attempt: Callable[[Scenario, int], object],
) -> None:
    case = Scenario()
    with pytest.raises(ActorMismatchError):
        attempt(case, 999)
    assert case.store.calls == []
    case.factory.assert_not_called()


def test_invalid_limiter_is_rejected() -> None:
    with pytest.raises(IdentityValidationError):
        IdentityService(
            in_memory_uow,
            user_id_factory=lambda: USER_ID,
            clock=lambda: NOW,
            rate_limiter=cast(PreventiveRateLimitService, object()),
        )
