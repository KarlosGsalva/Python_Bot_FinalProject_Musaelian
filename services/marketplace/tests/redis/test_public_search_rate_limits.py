"""Public search admission, isolated Redis windows and request-local read histories."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from math import ceil
from secrets import randbelow
from socket import socket
from typing import cast
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.search import (
    PublicSearch,
    SearchUnavailableError,
)
from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    GeoPoint,
    ListingLocation,
)
from marketplace.discovery.domain.matching import SearchCandidate, matches_listing
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.domain.results import (
    SearchPage,
    SearchRequest,
    SearchRow,
    SearchSort,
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
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
)
from marketplace.identity.domain.rate_limits import RateLimitAction, RateLimitDecision
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.rate_limits import RedisRateLimitStore
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingCategory, ListingId
from marketplace.redis.client import create_redis_client
from marketplace.redis.settings import RedisSettings

pytestmark = pytest.mark.redis
NOW = datetime(2026, 1, 1, tzinfo=UTC)
CITY = CityCatalogEntry(CityId(UUID(int=2)), "RU", "Москва", "Москва")
POINT = GeoPoint(Decimal("55.75183"), Decimal("37.61572"))
TEXT = "private-search-fixture"
CONTACT = "fixture-contact@example.test"
DIAGNOSTIC = "private-fixture-diagnostic"
PRIVATE_SENTINELS = (TEXT, CONTACT, DIAGNOSTIC, "55.75183", "37.61572")
BACKEND_SENTINELS = ("127.0.0.1", "marketplace_rl")


def assert_safe_diagnostics(message: str, logs: str) -> None:
    for sentinel in (*PRIVATE_SENTINELS, *BACKEND_SENTINELS):
        assert sentinel not in message and sentinel not in logs, (
            "private diagnostic disclosed"
        )


PRICE = RentalPrice(Decimal(5), Currency.RUB, RentalPeriodUnit.DAY)
ROW = SearchCandidate(
    ListingAvailabilityState(
        ListingId(UUID(int=5)), ListingStatus.APPROVED, 1, 1, True
    ),
    "Camera",
    TEXT,
    PRICE,
    ListingLocation(CITY.city_id, POINT),
)
PLAIN = SearchCriteria()
RADIUS = RadiusFilter(POINT, 3)
COMBINED = SearchCriteria(
    keyword=KeywordFilter(TEXT),
    price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY),
    radius=RADIUS,
    city_id=CITY.city_id,
)


@dataclass(frozen=True)
class Policy:
    literal: str
    quota: int
    action: RateLimitAction

    def key(self, actor: TrustedTelegramIdentity) -> str:
        # Independent oracle: never derive the key from production serialization.
        return f"marketplace:rl:{self.literal}:{actor.telegram_user_id.value}"


PL = Policy("listing_search", 30, RateLimitAction.LISTING_SEARCH)
RA = Policy("listing_radius_search", 5, RateLimitAction.LISTING_RADIUS_SEARCH)


def actor() -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(TelegramUserId(1 + randbelow(2**52 - 1)), "fixture")


@asynccontextmanager
async def window(
    settings: RedisSettings, *actors: TrustedTelegramIdentity
) -> AsyncGenerator[Redis]:
    keys = [p.key(a) for a in actors for p in (PL, RA)]
    assert len(set(keys)) == len(keys)
    async with create_redis_client(settings) as client:
        for key in keys:
            assert await client.execute_command("PTTL", key) == -2
        try:
            yield client
        finally:
            await client.execute_command("DEL", *keys)
            for key in keys:
                assert await client.execute_command("PTTL", key) == -2


@dataclass
class History:
    invocation_id: UUID = field(default_factory=uuid4)
    shape: (
        tuple[TrustedTelegramIdentity, SearchCriteria, SearchSort, int, int] | None
    ) = None
    events: list[object] = field(default_factory=list)
    decision: RateLimitDecision | None = None
    outcome: SearchPage | BaseException | None = None


class ObservedStore:
    def __init__(self, client: Redis, history: History) -> None:
        self.real = RedisRateLimitStore(client)
        self.history = history

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        self.history.events.append((key, max_requests, window_seconds))
        try:
            decision = await self.real.consume(
                key=key, max_requests=max_requests, window_seconds=window_seconds
            )
        except RateLimitBackendError:
            self.history.events.append("backend-error")
            raise
        self.history.decision = decision
        self.history.events.append("store-admit" if decision.allowed else "store-deny")
        return decision


class ObservedLimiter(PreventiveRateLimitService):
    def __init__(self, client: Redis, history: History) -> None:
        super().__init__(ObservedStore(client, history))
        self.history = history

    async def enforce(
        self,
        *,
        actor: TrustedTelegramIdentity,
        action: RateLimitAction,
        claimed_telegram_user_id: int | None = None,
    ) -> RateLimitDecision:
        try:
            decision = await super().enforce(
                actor=actor,
                action=action,
                claimed_telegram_user_id=claimed_telegram_user_id,
            )
        except RateLimitExceededError:
            self.history.events.append("throttled")
            raise
        except RateLimiterUnavailableError:
            self.history.events.append("unavailable")
            raise
        self.history.events.append("admitted")
        return decision


class Reads:
    def __init__(
        self, who: TrustedTelegramIdentity, *, privileged: bool = False
    ) -> None:
        self.who = who
        self.id = UserId(uuid4())
        self.user: RegisteredUser | None = RegisteredUser(
            user_id=self.id,
            telegram_identity=who,
            display_name="Test viewer",
            terms_acceptance=TermsOfServiceAcceptance("1", NOW),
            privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("1", NOW),
        )
        self.grant = AdministrativeAccess(
            self.id, privileged, ALL_ADMIN_PERMISSIONS if privileged else frozenset()
        )
        self.allowed = True
        self.candidates: tuple[SearchCandidate, ...] = (ROW,)
        self.error = False
        self.query_started: asyncio.Event | None = None


class Invocation:
    """One real use-case invocation with its own independently inspectable trace."""

    def __init__(self, client: Redis, reads: Reads) -> None:
        self.reads = reads
        self.trace = History()
        self.use_case = PublicSearch(
            identities=self,
            access=self,
            listings=self,
            catalog=CityCatalogService(self),
            limits=ObservedLimiter(client, self.trace),
            required_versions=RequiredLegalVersions("1", "1"),
        )

    async def get_by_telegram_user_id(
        self, actor_id: TelegramUserId
    ) -> RegisteredUser | None:
        self.trace.events.append("identity")
        assert actor_id == self.reads.who.telegram_user_id
        return self.reads.user

    async def may_search(self, user_id: UserId) -> bool:
        self.trace.events.append("access")
        assert user_id == self.reads.grant.user_id
        return self.reads.allowed

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry:
        self.trace.events.append("city")
        assert city_id == CITY.city_id
        return CITY

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        raise AssertionError("Unexpected city list request")

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        self.trace.events.append("query")
        if self.reads.query_started is not None:
            self.reads.query_started.set()
            await asyncio.Event().wait()
        if self.reads.error:
            raise TimeoutError(" ".join(PRIVATE_SENTINELS))
        rows = []
        for candidate in self.reads.candidates:
            radius = request.criteria.radius
            point = candidate.location.coordinates
            distance = (
                radius.search_center.distance_m_to(point) if radius and point else None
            )
            rows.append(
                SearchRow(
                    candidate,
                    ListingCategory.PHOTO_VIDEO,
                    NOW,
                    CITY,
                    False,
                    2,
                    distance,
                )
            )
        return request.fetch_matches(rows)

    async def execute(
        self,
        criteria: SearchCriteria,
        *,
        who: TrustedTelegramIdentity | None = None,
        offset: int = 0,
        limit: int = 5,
        sort: SearchSort = SearchSort.NEWEST,
        claim: int | None = None,
    ) -> SearchPage:
        assert self.trace.shape is None and self.trace.outcome is None
        self.trace.shape = (who or self.reads.who, criteria, sort, offset, limit)
        try:
            page = await self.use_case.execute(
                actor=who or self.reads.who,
                criteria=criteria,
                offset=offset,
                limit=limit,
                sort=sort,
                claimed_telegram_user_id=claim,
            )
        except BaseException as exc:
            self.trace.outcome = exc
            raise
        self.trace.outcome = page
        return page


def expect(
    trace: History,
    who: TrustedTelegramIdentity,
    policy: Policy,
    phases: tuple[str, ...],
) -> None:
    assert (
        trace.shape is not None
        and trace.shape[0].telegram_user_id == who.telegram_user_id
    )
    assert trace.events == [(policy.key(who), policy.quota, 60), *phases], (
        "wrong consumption or event order"
    )
    decision = trace.decision
    if phases[0] == "backend-error":
        assert decision is None and isinstance(
            trace.outcome, RateLimiterUnavailableError
        )
        assert trace.outcome.action is policy.action
    else:
        assert decision is not None and decision.limit == policy.quota
        assert decision.allowed == (phases[0] == "store-admit")
        assert not decision.bypassed_due_to_backend_failure
        if not decision.allowed:
            assert isinstance(trace.outcome, RateLimitExceededError)
            assert_safe_diagnostics(str(trace.outcome), "")
            assert str(trace.outcome) == "Preventive rate limit exceeded"
            assert (
                trace.outcome.action is policy.action
                and trace.outcome.limit == policy.quota
            )
            assert (
                0
                < trace.outcome.retry_after_seconds
                == decision.retry_after_seconds
                <= 60
            )


ADMIT = ("store-admit", "admitted")
DENY = ("store-deny", "throttled")
READ = ("identity", "access", "query")
CITY_READ = ("identity", "access", "city", "query")


async def counts(client: Redis, who: TrustedTelegramIdentity) -> tuple[int, int]:
    async def one(p: Policy) -> int:
        raw = await client.execute_command("GET", p.key(who))
        if raw is None:
            assert await client.execute_command("PTTL", p.key(who)) == -2
            return 0
        return int(raw)

    return await one(PL), await one(RA)


def test_selects_exactly_one_action_per_request(settings: RedisSettings) -> None:
    async def exercise() -> None:
        who = actor()
        shapes = [
            (PL, PLAIN, 0, 5),
            (PL, SearchCriteria(keyword=KeywordFilter(TEXT)), 0, 1),
            (PL, SearchCriteria(city_id=CITY.city_id), 1, 1),
            (PL, SearchCriteria(price=COMBINED.price), 1, 2),
            (RA, SearchCriteria(radius=RADIUS), 0, 5),
            (RA, COMBINED, 1, 1),
            (
                RA,
                replace(
                    COMBINED,
                    radius=RadiusFilter(
                        GeoPoint(Decimal("55.752"), POINT.longitude), 3
                    ),
                ),
                1,
                2,
            ),
        ]
        async with window(settings, who) as client:
            ordinary = radius = 0
            for policy, criteria, offset, limit in shapes:
                call = Invocation(client, Reads(who))
                page = await call.execute(criteria, limit=limit, offset=offset)
                assert call.trace.outcome is page
                assert len(page.items) == (1 if offset == 0 else 0)
                expect(
                    call.trace,
                    who,
                    policy,
                    ADMIT + (CITY_READ if criteria.city_id else READ),
                )
                ordinary += policy == PL
                radius += policy == RA
                assert await counts(client, who) == (ordinary, radius)
                assert (
                    0 < await client.execute_command("PTTL", policy.key(who)) <= 60000
                )

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("policy", "criteria"),
    [(PL, SearchCriteria(keyword=KeywordFilter(TEXT))), (RA, COMBINED)],
)
def test_exact_threshold_and_fixed_expiry_for_both_roles(
    settings: RedisSettings,
    policy: Policy,
    criteria: SearchCriteria,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def exercise() -> None:
        ordinary, owner = actor(), actor()
        async with window(settings, ordinary, owner) as client:
            for privileged, who in [(False, ordinary), (True, owner)]:
                reads = Reads(who, privileged=privileged)
                assert reads.grant.is_super_moderator is privileged
                assert reads.user is not None
                reads.user = replace(reads.user, email=CONTACT)
                key = policy.key(who)
                assert await counts(client, who) == (0, 0)
                for index in range(policy.quota):
                    call = Invocation(client, reads)
                    await call.execute(criteria, offset=index)
                    expect(
                        call.trace,
                        who,
                        policy,
                        ADMIT + (CITY_READ if criteria.city_id else READ),
                    )
                    assert call.trace.decision == RateLimitDecision(
                        True, policy.quota, policy.quota - index - 1, 0
                    )
                    if index == 0:
                        ttl = await client.execute_command("PTTL", key)
                        assert 55000 <= ttl <= 60000
                        assert await client.execute_command("PEXPIRE", key, 22000)
                before = await client.execute_command("PTTL", key)
                assert 0 < before <= 22000
                denied = Invocation(client, reads)
                renamed = replace(who, telegram_username="renamed")
                with pytest.raises(RateLimitExceededError) as error:
                    await denied.execute(criteria, who=renamed)
                expect(denied.trace, who, policy, DENY)
                assert_safe_diagnostics(str(error.value), caplog.text)
                # Same assertion path must reject every synthetic leaking message
                # or log while valid, actual backend denial remains accepted.
                for sentinel in PRIVATE_SENTINELS:
                    leaking = RateLimitExceededError(
                        policy.action,
                        retry_after_seconds=error.value.retry_after_seconds,
                        limit=policy.quota,
                    )
                    leaking.args = (f"denied: {sentinel}",)
                    with pytest.raises(
                        AssertionError, match="private diagnostic disclosed"
                    ):
                        expect(
                            replace(denied.trace, outcome=leaking), who, policy, DENY
                        )
                    with pytest.raises(
                        AssertionError, match="private diagnostic disclosed"
                    ):
                        assert_safe_diagnostics(
                            str(error.value), f"denial log: {sentinel}"
                        )
                after = await client.execute_command("PTTL", key)
                assert 0 < after <= before
                assert (
                    ceil(after / 1000)
                    <= error.value.retry_after_seconds
                    <= ceil(before / 1000)
                )
                assert await counts(client, who) == (
                    (policy.quota + 1, 0) if policy == PL else (0, policy.quota + 1)
                )
                assert await client.execute_command("PEXPIRE", key, 25)
                async with asyncio.timeout(3):
                    while await client.execute_command("PTTL", key) != -2:
                        await asyncio.sleep(0.01)
                restored = Invocation(client, reads)
                await restored.execute(criteria)
                expect(
                    restored.trace,
                    who,
                    policy,
                    ADMIT + (CITY_READ if criteria.city_id else READ),
                )
                assert restored.trace.decision == RateLimitDecision(
                    True, policy.quota, policy.quota - 1, 0
                )
                assert await client.execute_command("GET", key) == "1"
                assert 55000 <= await client.execute_command("PTTL", key) <= 60000

    asyncio.run(exercise())


async def burst(
    client: Redis, reads: Reads, policies: list[Policy]
) -> list[tuple[Policy, History]]:
    barrier = asyncio.Barrier(len(policies))

    async def worker(policy: Policy) -> tuple[Policy, History]:
        call = Invocation(client, reads)
        await barrier.wait()
        try:
            page = await call.execute(PLAIN if policy == PL else COMBINED)
        except RateLimitExceededError as exc:
            assert exc is call.trace.outcome
            expect(call.trace, reads.who, policy, DENY)
        else:
            assert page is call.trace.outcome and len(page.items) == 1
            expect(
                call.trace,
                reads.who,
                policy,
                ADMIT + (READ if policy == PL else CITY_READ),
            )
        return policy, call.trace

    async with asyncio.timeout(15):
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(worker(p)) for p in policies]
    return [task.result() for task in tasks]


def test_atomic_concurrent_mixed_admission_and_request_local_evidence(
    settings: RedisSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def exercise() -> None:
        who = actor()
        policies = [PL, RA] * 8 + [PL] * 26
        async with window(settings, who) as client:
            records = await burst(client, Reads(who), policies)
            assert len({h.invocation_id for _, h in records}) == len(policies)
            for policy in (PL, RA):
                admitted = [
                    h
                    for p, h in records
                    if p == policy and isinstance(h.outcome, SearchPage)
                ]
                denied = [
                    h
                    for p, h in records
                    if p == policy and isinstance(h.outcome, RateLimitExceededError)
                ]
                for trace in denied:
                    assert_safe_diagnostics(str(trace.outcome), caplog.text)
                assert len(admitted) == policy.quota
                assert len(denied) == policies.count(policy) - policy.quota
                assert {h.decision.remaining for h in admitted if h.decision} == set(
                    range(policy.quota)
                )
            assert await counts(client, who) == (policies.count(PL), policies.count(RA))
            # These copies intentionally corrupt observations, not the backend or the policy.
            success = next(
                h for p, h in records if p == PL and isinstance(h.outcome, SearchPage)
            )
            denied_one = next(
                h
                for p, h in records
                if p == PL and isinstance(h.outcome, RateLimitExceededError)
            )
            events = success.events
            for corrupt in [
                [(RA.key(who), PL.quota, 60), *events[1:]],
                [events[0], *events],
                [events[0], "identity", *events[1:3], *events[4:]],
            ]:
                with pytest.raises(
                    AssertionError, match="wrong consumption or event order"
                ):
                    expect(replace(success, events=corrupt), who, PL, ADMIT + READ)
            # Move a single read between requests: the global event multiset is identical.
            missing = replace(success, events=events[:-1])
            extra = replace(denied_one, events=[*denied_one.events, events[-1]])
            for history, expected in [(missing, ADMIT + READ), (extra, DENY)]:
                with pytest.raises(
                    AssertionError, match="wrong consumption or event order"
                ):
                    expect(history, who, PL, expected)

    asyncio.run(exercise())


def test_validation_never_consumes_or_reads(settings: RedisSettings) -> None:
    async def exercise() -> None:
        who = actor()
        reads = Reads(who)
        async with window(settings, who) as client:
            for criteria, sort, offset, limit, claim, error in [
                (
                    PLAIN,
                    SearchSort.NEWEST,
                    0,
                    5,
                    who.telegram_user_id.value + 1,
                    ActorMismatchError,
                ),
                (
                    cast(SearchCriteria, None),
                    SearchSort.NEWEST,
                    0,
                    1,
                    None,
                    SearchCriteriaValidationError,
                ),
                (
                    PLAIN,
                    SearchSort.DISTANCE_ASC,
                    0,
                    1,
                    None,
                    SearchCriteriaValidationError,
                ),
                (
                    PLAIN,
                    SearchSort.PRICE_ASC,
                    0,
                    1,
                    None,
                    SearchCriteriaValidationError,
                ),
                (
                    COMBINED,
                    SearchSort.NEWEST,
                    1000,
                    2,
                    None,
                    SearchCriteriaValidationError,
                ),
                (
                    COMBINED,
                    SearchSort.NEWEST,
                    0,
                    0,
                    None,
                    SearchCriteriaValidationError,
                ),
            ]:
                call = Invocation(client, reads)
                with pytest.raises(error) as caught:
                    await call.execute(
                        criteria, sort=sort, offset=offset, limit=limit, claim=claim
                    )
                assert call.trace.outcome is caught.value and call.trace.events == []
                assert await counts(client, who) == (0, 0)

    asyncio.run(exercise())


def test_rechecks_registration_legal_records_and_permission_per_page(
    settings: RedisSettings,
) -> None:
    async def exercise() -> None:
        who = actor()
        reads = Reads(who)
        current = reads.user
        assert (
            current
            and current.phone is current.email is None
            and not current.direct_contact_disclosure_history
        )
        async with window(settings, who) as client:
            first = Invocation(client, reads)
            reads.candidates = (
                ROW,
                replace(
                    ROW,
                    availability=replace(
                        ROW.availability, listing_id=ListingId(UUID(int=9))
                    ),
                ),
            )
            page = await first.execute(PLAIN, limit=1)
            assert len(page.items) == 1 and page.has_more and page.next_offset == 1
            expect(first.trace, who, PL, ADMIT + READ)
            cases = [
                (None, UnregisteredUserError),
                (replace(current, terms_acceptance=None), AuthorizationDeniedError),
                (
                    replace(current, privacy_notice_acknowledgment=None),
                    AuthorizationDeniedError,
                ),
                (
                    replace(
                        current, terms_acceptance=TermsOfServiceAcceptance("old", NOW)
                    ),
                    AuthorizationDeniedError,
                ),
                (
                    replace(
                        current,
                        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
                            "old", NOW
                        ),
                    ),
                    AuthorizationDeniedError,
                ),
            ]
            for index, (user, error) in enumerate(cases, 2):
                reads.user = user
                call = Invocation(client, reads)
                with pytest.raises(error) as caught:
                    await call.execute(PLAIN, offset=page.next_offset, limit=1)
                assert call.trace.outcome is caught.value
                expect(call.trace, who, PL, ADMIT + ("identity",))
                assert await counts(client, who) == (index, 0)
            reads.user, reads.allowed = current, False
            denied = Invocation(client, reads)
            with pytest.raises(AuthorizationDeniedError) as error:
                await denied.execute(PLAIN, offset=page.next_offset, limit=1)
            assert denied.trace.outcome is error.value
            expect(denied.trace, who, PL, ADMIT + ("identity", "access"))
            assert await counts(client, who) == (len(cases) + 2, 0)

    asyncio.run(exercise())


@pytest.mark.parametrize(("policy", "criteria"), [(PL, PLAIN), (RA, COMBINED)])
def test_outage_and_recovery_without_fallback(
    settings: RedisSettings,
    policy: Policy,
    criteria: SearchCriteria,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def exercise() -> None:
        who = actor()
        reads = Reads(who)
        key = policy.key(who)
        phases = ADMIT + (CITY_READ if criteria.city_id else READ)
        async with window(settings, who) as healthy:
            first = Invocation(healthy, reads)
            await first.execute(criteria)
            expect(first.trace, who, policy, phases)
            with socket() as reserved:
                reserved.bind(("127.0.0.1", 0))
                async with Redis(
                    host="127.0.0.1",
                    port=reserved.getsockname()[1],
                    username="marketplace_rl",
                    password=DIAGNOSTIC,
                    socket_connect_timeout=0.5,
                    socket_timeout=0.5,
                    retry=Retry(NoBackoff(), 0),
                ) as offline:
                    broken = Invocation(offline, reads)
                    async with asyncio.timeout(3):
                        with pytest.raises(RateLimiterUnavailableError) as caught:
                            await broken.execute(criteria)
                    expect(broken.trace, who, policy, ("backend-error", "unavailable"))
                    assert (
                        broken.trace.outcome is caught.value
                        and caught.value.__suppress_context__
                    )
                    assert str(caught.value) == "Preventive rate limiter unavailable"
                    assert_safe_diagnostics(str(caught.value), caplog.text)
            assert await healthy.execute_command("GET", key) == "1"
            recovered = Invocation(healthy, reads)
            await recovered.execute(criteria)
            expect(recovered.trace, who, policy, phases)
            assert await counts(healthy, who) == ((2, 0) if policy == PL else (0, 2))

    asyncio.run(exercise())


def test_projection_matching_and_query_failure(
    settings: RedisSettings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    async def exercise() -> None:
        who = actor()
        reads = Reads(who)
        assert reads.user
        reads.user = replace(reads.user, email=CONTACT)
        hidden = replace(
            ROW,
            availability=replace(
                ROW.availability, is_active=False, listing_id=ListingId(UUID(int=6))
            ),
        )
        async with window(settings, who) as client:
            assert matches_listing(COMBINED, ROW) and not matches_listing(
                COMBINED, hidden
            )
            assert await counts(client, who) == (0, 0)
            reads.candidates = (hidden, ROW)
            for policy, criteria, distance in [(RA, COMBINED, 1), (PL, PLAIN, None)]:
                call = Invocation(client, reads)
                page = await call.execute(criteria)
                expect(
                    call.trace,
                    who,
                    policy,
                    ADMIT + (CITY_READ if criteria.city_id else READ),
                )
                (item,) = page.items
                assert asdict(item) == {
                    "listing_id": asdict(ROW.availability.listing_id),
                    "title": ROW.title,
                    "category": ListingCategory.PHOTO_VIDEO,
                    "price": asdict(PRICE),
                    "city_label": CITY.name_ru,
                    "photo_count": 2,
                    "created_at": NOW,
                    "distance_bucket_km": distance,
                }
                assert set(asdict(page)) == {
                    "items",
                    "next_offset",
                    "navigation_limit_reached",
                }
                assert_safe_diagnostics(repr(asdict(page)), caplog.text)
            reads.candidates = (hidden,)
            empty = Invocation(client, reads)
            assert (await empty.execute(COMBINED)).items == ()
            expect(empty.trace, who, RA, ADMIT + CITY_READ)
            reads.error = True
            for policy, criteria in [
                (RA, COMBINED),
                (PL, SearchCriteria(keyword=KeywordFilter(TEXT))),
            ]:
                broken = Invocation(client, reads)
                with pytest.raises(
                    SearchUnavailableError, match="^Search unavailable$"
                ) as caught:
                    await broken.execute(criteria)
                assert (
                    broken.trace.outcome is caught.value
                    and caught.value.__suppress_context__
                )
                expect(
                    broken.trace,
                    who,
                    policy,
                    ADMIT + (CITY_READ if criteria.city_id else READ),
                )
                assert_safe_diagnostics(str(caught.value), caplog.text)
                for sentinel in PRIVATE_SENTINELS:
                    with pytest.raises(
                        AssertionError, match="private diagnostic disclosed"
                    ):
                        assert_safe_diagnostics(
                            str(SearchUnavailableError(f"failure: {sentinel}")), ""
                        )
                    with pytest.raises(
                        AssertionError, match="private diagnostic disclosed"
                    ):
                        assert_safe_diagnostics(
                            str(caught.value), f"failure log: {sentinel}"
                        )

    asyncio.run(exercise())


def test_cancellation_propagates_and_cleans_up(settings: RedisSettings) -> None:
    async def exercise() -> None:
        who = actor()
        reads = Reads(who)
        reads.query_started = asyncio.Event()
        async with window(settings, who) as client:
            call = Invocation(client, reads)
            async with asyncio.timeout(3):
                task = asyncio.create_task(call.execute(COMBINED))
                try:
                    await reads.query_started.wait()
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            assert isinstance(call.trace.outcome, asyncio.CancelledError)
            expect(call.trace, who, RA, ADMIT + CITY_READ)
            assert await counts(client, who) == (0, 1)
        # Re-open the exact same keys: the fixture must not have left a live counter.
        async with window(settings, who) as client:
            assert await counts(client, who) == (0, 0)

    asyncio.run(exercise())


def test_radius_projection_returns_only_approved_public_bands(
    settings: RedisSettings,
) -> None:
    async def exercise() -> None:
        who = actor()
        reads = Reads(who)
        # Longitude stays fixed. Offset latitudes are safely within each bucket,
        # not boundary cases depending on floating-point distance rounding.
        offsets = (".004", ".018", ".036", ".067", ".15", ".32", ".70", "1.1")
        bands = (1, 3, 5, 10, 25, 50, 100)
        reads.candidates = tuple(
            replace(
                ROW,
                availability=replace(
                    ROW.availability, listing_id=ListingId(UUID(int=i))
                ),
                location=ListingLocation(
                    CITY.city_id,
                    GeoPoint(POINT.latitude + Decimal(offset), POINT.longitude),
                ),
            )
            for i, offset in enumerate(offsets, start=1)
        )
        async with window(settings, who) as client:
            for radius in (3, 100):
                criteria = SearchCriteria(radius=RadiusFilter(POINT, radius))
                call = Invocation(client, reads)
                page = await call.execute(
                    criteria, limit=20, sort=SearchSort.DISTANCE_ASC
                )
                assert [
                    (i.listing_id.value.int, i.distance_bucket_km) for i in page.items
                ] == [
                    (number, band)
                    for number, band in enumerate(bands, 1)
                    if band <= radius
                ]
                expect(call.trace, who, RA, ADMIT + READ)
            assert await counts(client, who) == (0, 2)

    asyncio.run(exercise())
