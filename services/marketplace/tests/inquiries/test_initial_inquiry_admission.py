"""Observable behavior at the preliminary admission entry point; no stage-3 ports."""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from typing import Protocol, cast
from uuid import UUID

import pytest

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
from marketplace.identity.domain import legal
from marketplace.identity.domain.rate_limits import RateLimitAction, RateLimitDecision
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.inquiries.application.initial_inquiry_admission import (
    InitialInquiryAdmission,
    InitialInquiryLegalRecordsRequiredError,
    InitialInquiryUnavailableError,
)
from marketplace.inquiries.application.initial_inquiry_inputs import InitialInquiryInput
from marketplace.inquiries.domain.initial_inquiry import (
    InquirySubmissionKey,
    InquiryValidationError,
)
from marketplace.listings.domain.values import ListingId

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTOR = TrustedTelegramIdentity(TelegramUserId(22), "PrivateActor")
VERSIONS = legal.RequiredLegalVersions("t1", "p1")
USER = RegisteredUser(
    user_id=UserId(UUID(int=912)),
    telegram_identity=ACTOR,
    display_name="private-display",
    terms_acceptance=legal.TermsOfServiceAcceptance("t1", NOW),
    privacy_notice_acknowledgment=legal.PrivacyNoticeAcknowledgment("p1", NOW),
)
CMD = InitialInquiryInput.from_raw(
    actor=ACTOR,
    listing_id=ListingId(UUID(int=55)),
    text="private-body",
    submission_key=InquirySubmissionKey("private-key"),
    correlation_id="private-trace",
)
ACTION = RateLimitAction.INQUIRY_CREATE
ARGS = ("marketplace:rl:inquiry_create:22", 10, 3600)


class Fake(RateLimitStore, Protocol):
    calls: list[tuple[str, int, int]]


make_fake: Callable[[Callable[[], datetime]], Fake] = run_path(
    str(Path(__file__).resolve().parents[1] / "identity" / "fake_rate_limits.py")
)["InMemoryRateLimitStore"]


class Dependencies:
    def __init__(self) -> None:
        self.user: RegisteredUser | None = USER
        self.permission: object = True
        self.steps: list[object] = []
        self.failure: tuple[str, Exception] | None = None

    def fail(self, stage: str) -> None:
        if self.failure and self.failure[0] == stage:
            try:
                raise ValueError("private-cause")
            except ValueError as cause:
                self.failure[1].add_note("private-note")
                if stage == "identity":
                    raise self.failure[1] from cause
                raise self.failure[1]  # noqa: B904 -- intentional implicit dependency context

    async def get_by_telegram_user_id(
        self, key: TelegramUserId, /
    ) -> RegisteredUser | None:
        self.steps.append(("identity", key))
        self.fail("identity")
        return self.user

    async def may_initiate_inquiry(self, user_id: UserId) -> bool:
        self.steps.append(("access", user_id))
        self.fail("access")
        return cast(bool, self.permission)

    def service(self, store: RateLimitStore) -> InitialInquiryAdmission:
        return InitialInquiryAdmission(
            identities=self, access=self, store=store, required_versions=VERSIONS
        )


def assert_private(error: BaseException, caplog: pytest.LogCaptureFixture) -> None:
    assert error.__cause__ is None and error.__context__ is None
    observable = repr((str(error), repr(error), error.args, vars(error), caplog.text))
    for sentinel in [
        "private-body",
        "private-key",
        "private-trace",
        "private-display",
        "PrivateActor",
        "private-cause",
        "private-note",
        "private-error",
    ]:
        assert sentinel not in observable


def test_admits_current_without_contacts_and_charges_after_authorization() -> None:
    dep = Dependencies()

    class OrderedStore:
        async def consume(
            self, *, key: str, max_requests: int, window_seconds: int
        ) -> RateLimitDecision:
            dep.steps.append((key, max_requests, window_seconds))
            return RateLimitDecision(True, 10, 9, 0)

    assert asyncio.run(dep.service(OrderedStore()).admit(CMD)) == USER.user_id
    assert dep.steps == [
        ("identity", ACTOR.telegram_user_id),
        ("access", USER.user_id),
        ARGS,
    ]


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("unregistered", UnregisteredUserError),
        ("missing", InitialInquiryLegalRecordsRequiredError),
        ("outdated", InitialInquiryLegalRecordsRequiredError),
        ("restricted", AuthorizationDeniedError),
        ("bad_permission", InitialInquiryUnavailableError),
        ("wrong_actor", InitialInquiryUnavailableError),
        ("bad_type", InitialInquiryUnavailableError),
        ("broken_user", InitialInquiryUnavailableError),
        ("corrupt_terms", InitialInquiryUnavailableError),
        ("identity", InitialInquiryUnavailableError),
        ("access", InitialInquiryUnavailableError),
        ("command", InquiryValidationError),
        ("claim", ActorMismatchError),
    ],
)
def test_preliminary_failure_has_no_charge(
    scenario: str, expected: type[Exception], caplog: pytest.LogCaptureFixture
) -> None:
    d, fake, cmd = Dependencies(), make_fake(lambda: NOW), replace(CMD)
    if scenario == "unregistered":
        d.user = None
    if scenario == "missing":
        d.user = replace(USER, terms_acceptance=None)
    if scenario == "outdated":
        d.user = replace(
            USER,
            privacy_notice_acknowledgment=legal.PrivacyNoticeAcknowledgment("old", NOW),
        )
    if scenario in ("restricted", "bad_permission"):
        d.permission = False if scenario == "restricted" else 1
    if scenario == "wrong_actor":
        d.user = replace(
            USER, telegram_identity=TrustedTelegramIdentity(TelegramUserId(33))
        )
    if scenario == "bad_type":
        d.user = cast(RegisteredUser, object())
    if scenario == "broken_user":
        d.user = object.__new__(RegisteredUser)
    if scenario == "corrupt_terms":
        damaged = replace(USER)
        object.__setattr__(
            damaged, "terms_acceptance", object.__new__(legal.TermsOfServiceAcceptance)
        )
        d.user = damaged
    if scenario in ("identity", "access"):
        d.failure = (scenario, AuthorizationDeniedError("private-error"))
    if scenario == "command":
        object.__setattr__(cmd, "text", object())
    if scenario == "claim":
        object.__setattr__(cmd, "claimed_telegram_user_id", 33)
    with pytest.raises(expected) as info:
        asyncio.run(d.service(fake).admit(cmd))
    assert type(info.value) is expected
    assert not fake.calls
    assert len(d.steps) == (
        0
        if scenario in ("command", "claim")
        else 2
        if scenario in ("restricted", "bad_permission", "access")
        else 1
    )
    assert_private(info.value, caplog)


class RawStore:
    def __init__(self, result: object) -> None:
        self.result = result
        self.calls: list[tuple[str, int, int]] = []

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        self.calls.append((key, max_requests, window_seconds))
        if isinstance(self.result, Exception):
            try:
                raise RuntimeError("private-cause")
            except RuntimeError as cause:
                self.result.add_note("private-note")
                raise self.result from cause
        return cast(RateLimitDecision, self.result)


class NoTruth:
    def __bool__(self) -> bool:
        pytest.fail("unvalidated flag evaluated")


class SubDecision(RateLimitDecision):
    pass


@pytest.mark.parametrize(
    ("admitted", "field", "value"),
    [
        (False, "remaining", 1),
        (False, "bypassed_due_to_backend_failure", True),
        (False, "allowed", 0),
        (False, "allowed", None),
        (False, "allowed", NoTruth()),
        (True, "allowed", 1),
        (True, "bypassed_due_to_backend_failure", 0),
        (False, "bypassed_due_to_backend_failure", 1),
        (False, "remaining", False),
        (False, "limit", True),
        (False, "retry_after_seconds", True),
        (True, "remaining", 10),
        (True, "remaining", -1),
        (True, "retry_after_seconds", 2),
        (True, "limit", 11),
        (False, "retry_after_seconds", 0),
        (False, "retry_after_seconds", 3601),
    ],
)
def test_malformed_raw_decision_fails_before_translation(
    admitted: bool, field: str, value: object, caplog: pytest.LogCaptureFixture
) -> None:
    raw = RateLimitDecision(admitted, 10, 9 if admitted else 0, 0 if admitted else 30)
    object.__setattr__(raw, field, value)
    store = RawStore(raw)
    with pytest.raises(InitialInquiryUnavailableError) as err:
        asyncio.run(Dependencies().service(store).admit(CMD))
    assert type(err.value) is InitialInquiryUnavailableError
    assert_private(err.value, caplog)
    assert store.calls == [ARGS]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (object(), InitialInquiryUnavailableError),
        (object.__new__(RateLimitDecision), InitialInquiryUnavailableError),
        (SubDecision(True, 10, 9, 0), InitialInquiryUnavailableError),
        (
            RateLimitExceededError(ACTION, limit=10, retry_after_seconds=30),
            InitialInquiryUnavailableError,
        ),
        (RateLimiterUnavailableError(ACTION), InitialInquiryUnavailableError),
        (RuntimeError("private-error"), InitialInquiryUnavailableError),
        (RateLimitBackendError("private-error"), RateLimiterUnavailableError),
        (RateLimitDecision(False, 10, 0, 1), RateLimitExceededError),
        (RateLimitDecision(False, 10, 0, 3600), RateLimitExceededError),
    ],
)
def test_quota_provenance(
    raw: object, expected: type[Exception], caplog: pytest.LogCaptureFixture
) -> None:
    store = RawStore(raw)
    with pytest.raises(expected) as info:
        asyncio.run(Dependencies().service(store).admit(CMD))
    assert type(info.value) is expected
    assert_private(info.value, caplog)
    if isinstance(info.value, RateLimitExceededError):
        assert isinstance(raw, RateLimitDecision)
        assert (
            info.value.limit == 10
            and info.value.retry_after_seconds == raw.retry_after_seconds
        )
        assert info.value.action is ACTION
    if isinstance(info.value, RateLimiterUnavailableError):
        assert info.value.action is ACTION
    assert store.calls == [ARGS]


def test_fixed_window_separate_actors_actions_and_submissions() -> None:
    async def exercise() -> None:
        now = NOW
        store = make_fake(lambda: now)
        d = Dependencies()
        service = d.service(store)
        # Registration has no administrative privilege input; the same trusted ID is charged even when the username changes.
        changed = replace(ACTOR, telegram_username="ChangedName")
        retry = replace(CMD, actor=changed)
        other_submission = replace(
            retry, submission_key=InquirySubmissionKey("second-key")
        )
        for request in [CMD, CMD, other_submission] + [retry] * 7:
            assert await service.admit(request) == USER.user_id
        for seconds, retry_seconds in [(0, 3600), (3599, 1)]:
            now = NOW + timedelta(seconds=seconds)
            with pytest.raises(RateLimitExceededError) as denied:
                await service.admit(CMD)
            assert denied.value.retry_after_seconds == retry_seconds
        assert store.calls == [ARGS] * 12
        other_actor = TrustedTelegramIdentity(TelegramUserId(220))
        other_id = UserId(UUID(int=2))
        d.user = replace(USER, telegram_identity=other_actor, user_id=other_id)
        assert await service.admit(replace(CMD, actor=other_actor)) == other_id
        assert store.calls[-1] == ("marketplace:rl:inquiry_create:220", 10, 3600)
        shared = PreventiveRateLimitService(store)
        decision = await shared.enforce(
            actor=ACTOR, action=RateLimitAction.DIRECT_CONTACT_DISCLOSE
        )
        assert decision.allowed and decision.remaining == 9
        d.user = USER
        now = NOW + timedelta(seconds=3600)
        assert await service.admit(retry) == USER.user_id

    asyncio.run(exercise())


def test_simultaneous_attempts_do_not_overshoot() -> None:
    async def exercise() -> None:
        store = make_fake(lambda: NOW)
        service = Dependencies().service(store)
        results = await asyncio.gather(
            *(service.admit(CMD) for _ in range(24)), return_exceptions=True
        )
        assert results.count(USER.user_id) == 10
        assert sum(type(item) is RateLimitExceededError for item in results) == 14
        assert store.calls == [ARGS] * 24

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "stage", ["identity", "access", "before_increment", "after_increment"]
)
def test_cancel_at_real_suspension_point(stage: str) -> None:
    async def exercise() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        store = make_fake(lambda: NOW)

        async def pause(here: str) -> None:
            if stage == here:
                entered.set()
                await release.wait()

        class PausingDependencies(Dependencies):
            async def get_by_telegram_user_id(
                self, key: TelegramUserId, /
            ) -> RegisteredUser | None:
                await pause("identity")
                return await super().get_by_telegram_user_id(key)

            async def may_initiate_inquiry(self, user_id: UserId) -> bool:
                await pause("access")
                return await super().may_initiate_inquiry(user_id)

        class PausingStore:
            async def consume(
                self, *, key: str, max_requests: int, window_seconds: int
            ) -> RateLimitDecision:
                await pause("before_increment")
                result = await store.consume(
                    key=key, max_requests=max_requests, window_seconds=window_seconds
                )
                await pause("after_increment")
                return result

        service = PausingDependencies().service(PausingStore())
        task = asyncio.create_task(service.admit(CMD))
        async with asyncio.timeout(5):
            await entered.wait()
            assert task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert task.cancelled()
        consumed = int(stage == "after_increment")
        assert store.calls == [ARGS] * consumed
        # Inspect the actual counter through subsequent, intentional admissions.
        release.set()
        for _ in range(10 - consumed):
            assert await service.admit(CMD) == USER.user_id
        with pytest.raises(RateLimitExceededError):
            await service.admit(CMD)
        assert store.calls == [ARGS] * 11

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "which",
    [
        "terms",
        "privacy",
        "required_type",
        "required_blank",
        "required_damaged",
        "user_id",
        "telegram",
        "terms_type",
        "notice_type",
        "notice_time",
    ],
)
def test_corrupt_effective_authorization_fields(which: str) -> None:
    store = make_fake(lambda: NOW)
    d = Dependencies()
    if which.startswith("required"):
        cfg = replace(VERSIONS)
        if which == "required_type":
            cfg = cast(legal.RequiredLegalVersions, object())
        if which == "required_blank":
            object.__setattr__(cfg, "terms_version", " ")
        if which == "required_damaged":
            object.__delattr__(cfg, "privacy_notice_version")
        from marketplace.identity.domain.values import IdentityValidationError

        with pytest.raises(IdentityValidationError):
            InitialInquiryAdmission(
                identities=d, access=d, store=store, required_versions=cfg
            )
    else:
        user = replace(USER)
        if which == "terms":
            terms = legal.TermsOfServiceAcceptance("t1", NOW)
            object.__setattr__(terms, "version", True)
            object.__setattr__(user, "terms_acceptance", terms)
        elif which == "terms_type":
            object.__setattr__(user, "terms_acceptance", object())
        elif which == "privacy":
            object.__setattr__(
                user,
                "privacy_notice_acknowledgment",
                object.__new__(legal.PrivacyNoticeAcknowledgment),
            )
        elif which == "notice_type":
            object.__setattr__(user, "privacy_notice_acknowledgment", object())
        elif which == "notice_time":
            notice = legal.PrivacyNoticeAcknowledgment("p1", NOW)
            object.__setattr__(notice, "acknowledged_at", NOW.replace(tzinfo=None))
            object.__setattr__(user, "privacy_notice_acknowledgment", notice)
        elif which == "user_id":
            object.__setattr__(user, "user_id", object())
        elif which == "telegram":
            object.__setattr__(user, "telegram_identity", object())
        d.user = user
        with pytest.raises(InitialInquiryUnavailableError):
            asyncio.run(d.service(store).admit(CMD))
    assert not store.calls


@pytest.mark.parametrize(
    "kind",
    ["wrong_action", "bad_metadata", "missing", "wrong_outage_action", "unexpected"],
)
def test_malformed_translated_failure_is_not_a_business_denial(
    kind: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Separate from store-origin spoofing: simulate a broken enforcement seam.
    failure: Exception
    if kind == "wrong_outage_action":
        failure = RateLimiterUnavailableError(RateLimitAction.IDENTITY_ENTER)
    elif kind == "unexpected":
        failure = ValueError("private-error")
    else:
        failure = RateLimitExceededError(ACTION, limit=10, retry_after_seconds=1)
        if kind == "wrong_action":
            failure.action = RateLimitAction.IDENTITY_ENTER
        elif kind == "missing":
            del failure.limit
        else:
            failure.retry_after_seconds = True

    async def broken(
        self: PreventiveRateLimitService,
        *,
        actor: TrustedTelegramIdentity,
        action: RateLimitAction,
    ) -> RateLimitDecision:
        raise failure

    monkeypatch.setattr(PreventiveRateLimitService, "enforce", broken)
    with pytest.raises(InitialInquiryUnavailableError) as err:
        asyncio.run(Dependencies().service(make_fake(lambda: NOW)).admit(CMD))
    assert type(err.value) is InitialInquiryUnavailableError
    assert_private(err.value, caplog)


def test_supermoderator_and_ordinary_actor_use_identical_quota() -> None:
    async def exercise() -> None:
        store = make_fake(lambda: NOW)
        super_id = UserId(UUID(int=4))
        super_actor = TrustedTelegramIdentity(TelegramUserId(44))

        # Permission provider knows both principals; admission receives only initiation permission.
        class StaffAware(Dependencies):
            async def may_initiate_inquiry(self, user_id: UserId) -> bool:
                return user_id in {super_id, USER.user_id}

        dep = StaffAware()
        service = dep.service(store)
        for person, actor in [
            (
                replace(USER, user_id=super_id, telegram_identity=super_actor),
                super_actor,
            ),
            (USER, ACTOR),
        ]:
            dep.user = person
            cmd = replace(CMD, actor=actor)
            for _ in range(10):
                assert await service.admit(cmd) == person.user_id
            with pytest.raises(RateLimitExceededError):
                await service.admit(cmd)
            assert (
                store.calls[-11:]
                == [
                    (
                        f"marketplace:rl:inquiry_create:{actor.telegram_user_id.value}",
                        10,
                        3600,
                    )
                ]
                * 11
            )

    asyncio.run(exercise())
