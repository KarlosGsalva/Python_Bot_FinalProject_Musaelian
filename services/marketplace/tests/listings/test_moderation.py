"""MOD-03 through MOD-05 listing moderation behavior and transaction contracts."""

import ast
import asyncio
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import FrozenInstanceError, fields, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Any, NotRequired, TypedDict, cast
from unittest.mock import create_autospec
from uuid import UUID

import pytest

from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityRepository,
    UnregisteredUserError,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
    AdminPermission,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.moderation_ports import (
    ModerationAccessRepository,
    ModerationDecisionResult,
    ModerationQueueEntry,
)
from marketplace.listings.application.ports import (
    ListingAccessDeniedError,
    ListingNotFoundError,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.moderation import (
    ListingRejectionReasonCode,
    ModerationConflictError,
    ModerationDecisionId,
    ModerationDecisionOutcome,
    ModerationDecisionRecord,
    ModerationEventIntent,
    ModerationEventKind,
    SelfModerationDeniedError,
    SubmissionNotFoundError,
    approve_listing_submission,
    is_current_pending_submission,
    reject_listing_submission,
    withdraw_listing_submission,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmissionId,
    SubmissionStatus,
)
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingId,
    ListingValidationError,
)

T0 = datetime(2026, 12, 14, 10, tzinfo=UTC)
T1 = T0 + timedelta(minutes=5)
T2 = T1 + timedelta(minutes=5)
VERSIONS = RequiredLegalVersions("terms-1", "privacy-1")
OWNER = TrustedTelegramIdentity(TelegramUserId(101))
MODERATOR = TrustedTelegramIdentity(TelegramUserId(202))
GHOST = TrustedTelegramIdentity(TelegramUserId(303))
OWNER_ID = UserId(UUID(int=1))
MODERATOR_ID = UserId(UUID(int=2))
LISTING = ListingId(UUID(int=10))
SUBMISSION = SubmissionId(UUID(int=20))
DECISION = ModerationDecisionId(UUID(int=30))
PERMISSION = AdminPermission.MODERATE_LISTINGS
REASON = ListingRejectionReasonCode.INVALID_PRICE_OR_LOCATION
PUBLIC_REASON = "Confirm the rental location."
PRIVATE_NOTE = "Compare with previous reports."


class ActorInput(TypedDict):
    actor: TrustedTelegramIdentity
    required_versions: RequiredLegalVersions
    claimed_telegram_user_id: NotRequired[int | None]


OWNER_INPUT: ActorInput = {"actor": OWNER, "required_versions": VERSIONS}
ADMIN_INPUT: ActorInput = {"actor": MODERATOR, "required_versions": VERSIONS}


class DecisionInput(TypedDict):
    decision_id: ModerationDecisionId
    moderator_user_id: UserId
    decided_at: datetime


APPROVE_INPUT: DecisionInput = {
    "decision_id": DECISION,
    "moderator_user_id": MODERATOR_ID,
    "decided_at": T1,
}


def registered(actor: TrustedTelegramIdentity, user_id: UserId) -> RegisteredUser:
    return RegisteredUser(
        user_id=user_id,
        telegram_identity=actor,
        display_name="Test user",
        terms_acceptance=TermsOfServiceAcceptance("terms-1", T0),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy-1", T0),
    )


def pending(
    *,
    listing_id: ListingId = LISTING,
    submission_id: SubmissionId = SUBMISSION,
    submitted_at: datetime = T0,
    restricted: bool = False,
) -> tuple[ModerationListing, ListingSubmission]:
    draft = ListingDraft(
        listing_id=listing_id,
        owner_user_id=OWNER_ID,
        title="Cordless drill",
        created_at=T0,
        updated_at=T0,
        description="Drill with spare battery.",
        rental_terms="Collection only.",
        category=ListingCategory.TOOLS,
        price=RentalPrice(Decimal("1500.00"), Currency.RUB, RentalPeriodUnit.DAY),
        location=ListingLocation(
            CityId(UUID(int=40)), GeoPoint(Decimal("55.755800"), Decimal("37.617300"))
        ),
    )
    return ModerationListing(draft, is_restricted=restricted).submit(
        submission_id=submission_id, submitted_at=submitted_at
    )


class Store:
    def __init__(self) -> None:
        self.users = {
            OWNER.telegram_user_id: registered(OWNER, OWNER_ID),
            MODERATOR.telegram_user_id: registered(MODERATOR, MODERATOR_ID),
        }
        self.access = {
            MODERATOR_ID: AdministrativeAccess(
                MODERATOR_ID, permissions=frozenset({PERMISSION})
            )
        }
        self.listings: dict[ListingId, ModerationListing] = {}
        self.submissions: dict[SubmissionId, ListingSubmission] = {}
        self.decisions: list[ModerationDecisionRecord] = []
        self.events: list[ModerationEventIntent] = []
        self.queue_reads = 0
        self.target_reads = 0
        self.commits = 0
        self.writes = 0

    def add(self, listing: ModerationListing, submission: ListingSubmission) -> None:
        self.listings[listing.listing_id] = listing
        self.submissions[submission.submission_id] = submission

    def get_access(self, user_id: UserId) -> AdministrativeAccess | None:
        return self.access.get(user_id)

    def require_permission_for_commit(
        self, user_id: UserId, permission: AdminPermission
    ) -> None:
        access = self.get_access(user_id)
        if access is None or not access.has_permission(permission):
            raise AuthorizationDeniedError("Permission was revoked")


class MemoryUnitOfWork:
    def __init__(
        self,
        store: Store,
        *,
        before_gate: Callable[[], Awaitable[None]] | None = None,
        fail_commit: bool = False,
    ) -> None:
        identities = create_autospec(IdentityRepository, instance=True, spec_set=True)
        identities.get_by_telegram_user_id.side_effect = store.users.get
        grants = create_autospec(
            ModerationAccessRepository, instance=True, spec_set=True
        )
        grants.get_by_user_id.side_effect = store.get_access

        async def gate(user_id: UserId, permission: AdminPermission) -> None:
            if before_gate is not None:
                await before_gate()
            store.require_permission_for_commit(user_id, permission)

        grants.require_permission_for_commit.side_effect = gate
        self.identities: IdentityRepository = identities
        self.administrative_access: ModerationAccessRepository = grants
        self.moderation = self
        self.store = store
        self.fail_commit = fail_commit
        self.listings: dict[ListingId, ModerationListing] = {}
        self.submissions: dict[SubmissionId, ListingSubmission] = {}
        self.observed_listings: dict[ListingId, ModerationListing | None] = {}
        self.observed_submissions: dict[SubmissionId, ListingSubmission | None] = {}
        self.decisions: list[ModerationDecisionRecord] = []
        self.events: list[ModerationEventIntent] = []

    async def __aenter__(self) -> MemoryUnitOfWork:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.rollback()

    async def list_pending_queue_entries(self) -> tuple[ModerationQueueEntry, ...]:
        self.store.queue_reads += 1
        pending = sorted(
            self.store.submissions.values(),
            key=lambda item: (item.submitted_at, item.submission_id.value),
        )
        return tuple(
            ModerationQueueEntry(item, listing.is_restricted)
            for item in pending
            if (listing := self.store.listings.get(item.listing_id)) is not None
            and is_current_pending_submission(listing, item)
        )

    async def get_listing(self, listing_id: ListingId) -> ModerationListing | None:
        self.store.target_reads += 1
        return self.observed_listings.setdefault(
            listing_id, self.store.listings.get(listing_id)
        )

    async def get_submission(
        self, submission_id: SubmissionId
    ) -> ListingSubmission | None:
        self.store.target_reads += 1
        return self.observed_submissions.setdefault(
            submission_id, self.store.submissions.get(submission_id)
        )

    async def save_listing(self, listing: ModerationListing) -> None:
        self.store.writes += 1
        self.listings[listing.listing_id] = listing

    async def save_submission(self, submission: ListingSubmission) -> None:
        self.store.writes += 1
        self.submissions[submission.submission_id] = submission

    async def add_decision(self, decision: ModerationDecisionRecord) -> None:
        self.store.writes += 1
        self.decisions.append(decision)

    async def add_event_intent(self, event_intent: ModerationEventIntent) -> None:
        self.store.writes += 1
        self.events.append(event_intent)

    async def commit(self) -> None:
        if self.fail_commit:
            raise RuntimeError("Injected commit failure")
        if any(
            self.store.listings.get(key) is not snapshot
            for key, snapshot in self.observed_listings.items()
        ):
            raise ModerationConflictError("Listing changed")
        if any(
            self.store.submissions.get(key) is not snapshot
            for key, snapshot in self.observed_submissions.items()
        ):
            raise ModerationConflictError("Submission changed")
        self.store.listings.update(self.listings)
        self.store.submissions.update(self.submissions)
        self.store.decisions.extend(self.decisions)
        self.store.events.extend(self.events)
        self.store.commits += 1

    async def rollback(self) -> None:
        self.listings.clear()
        self.submissions.clear()
        self.decisions.clear()
        self.events.clear()


def service(
    store: Store,
    *,
    before_gate: Callable[[], Awaitable[None]] | None = None,
    fail_commit: bool = False,
    decision_id: ModerationDecisionId = DECISION,
    now: datetime = T1,
) -> ListingModerationService:
    return ListingModerationService(
        lambda: MemoryUnitOfWork(
            store, before_gate=before_gate, fail_commit=fail_commit
        ),
        clock=lambda: now,
        decision_id_factory=lambda: decision_id,
    )


def reject(service: ListingModerationService) -> ModerationDecisionResult:
    return asyncio.run(
        service.reject_submission(
            **ADMIN_INPUT,
            submission_id=SUBMISSION,
            reason_code=REASON,
            reason_text=f"  {PUBLIC_REASON} ",
            internal_note=f" {PRIVATE_NOTE}\r\nCheck city. ",
        )
    )


def test_core_modules_import_without_frameworks_or_adapters() -> None:
    src = Path(__file__).resolve().parents[2] / "src"
    modules = (
        "marketplace.listings.domain.moderation",
        "marketplace.listings.application.moderation_ports",
        "marketplace.listings.application.moderation",
    )
    subprocess.run(
        [sys.executable, "-E", "-B", "-S", "-c", f"import {', '.join(modules)}"],
        cwd=src,
        check=True,
    )
    for module in modules:
        path = src / (module.replace(".", "/") + ".py")
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0 and node.module is not None
                names = [node.module]
            else:
                continue
            for name in names:
                root, *parts = name.split(".")
                assert root in sys.stdlib_module_names or (
                    root == "marketplace"
                    and {"application", "domain"}.intersection(parts)
                ), (path, name)


def test_fifo_queue_uses_current_listing_restriction_and_skips_stale_entries() -> None:
    store = Store()
    early_listing, early = pending()
    late_listing, late = pending(
        listing_id=ListingId(UUID(int=2)),
        submission_id=SubmissionId(UUID(int=2)),
        submitted_at=T1,
    )
    tie_listing, tie = pending(
        listing_id=ListingId(UUID(int=3)),
        submission_id=SubmissionId(UUID(int=3)),
        restricted=True,
    )
    for listing, submission in [
        (late_listing, late),
        (early_listing, early),
        (tie_listing, tie),
    ]:
        store.add(listing, submission)
    historical = replace(
        early, submission_id=SubmissionId(UUID(int=4)), status=SubmissionStatus.REJECTED
    )
    superseded = replace(early, submission_id=SubmissionId(UUID(int=5)))
    orphan = replace(
        early,
        submission_id=SubmissionId(UUID(int=6)),
        listing_id=ListingId(UUID(int=6)),
    )
    for submission in (historical, superseded, orphan):
        store.submissions[submission.submission_id] = submission

    queue = asyncio.run(service(store).list_pending_queue(**ADMIN_INPUT))

    assert queue == (
        ModerationQueueEntry(tie, True),
        ModerationQueueEntry(early, False),
        ModerationQueueEntry(late, False),
    )
    assert store.queue_reads == 1
    assert store.target_reads == 0
    assert store.commits == store.writes == 0


def test_authorized_empty_queue() -> None:
    store = Store()
    assert asyncio.run(service(store).list_pending_queue(**ADMIN_INPUT)) == ()
    assert store.queue_reads == 1


@pytest.mark.parametrize(
    "scenario", ["ordinary", "review", "dispute", "ghost", "legal", "spoof"]
)
@pytest.mark.parametrize("operation", ["queue", "approve", "reject"])
def test_authorization_denies_before_any_moderation_read(
    scenario: str, operation: str
) -> None:
    store = Store()
    store.add(*pending())
    actor = MODERATOR
    claim = None
    if scenario == "ordinary":
        store.access.clear()
    elif scenario in {"review", "dispute"}:
        permission = (
            AdminPermission.MODERATE_REVIEWS
            if scenario == "review"
            else AdminPermission.RESOLVE_DISPUTES
        )
        store.access[MODERATOR_ID] = AdministrativeAccess(
            MODERATOR_ID, permissions=frozenset({permission})
        )
    elif scenario == "ghost":
        actor = GHOST
    elif scenario == "legal":
        store.users[MODERATOR.telegram_user_id] = replace(
            store.users[MODERATOR.telegram_user_id], terms_acceptance=None
        )
    else:
        claim = OWNER.telegram_user_id.value
    inputs = ActorInput(
        actor=actor, required_versions=VERSIONS, claimed_telegram_user_id=claim
    )
    moderation = service(store)
    expected: type[Exception] = AuthorizationDeniedError
    if scenario == "ghost":
        expected = UnregisteredUserError
    elif scenario == "spoof":
        expected = ActorMismatchError
    with pytest.raises(expected) as error:
        if operation == "queue":
            asyncio.run(moderation.list_pending_queue(**inputs))
        elif operation == "approve":
            asyncio.run(
                moderation.approve_submission(**inputs, submission_id=SUBMISSION)
            )
        else:
            asyncio.run(
                moderation.reject_submission(
                    **inputs,
                    submission_id=SUBMISSION,
                    reason_code=REASON,
                    reason_text=PUBLIC_REASON,
                )
            )
    assert not vars(error.value)
    assert store.queue_reads == store.target_reads == store.writes == store.commits == 0
    assert not store.decisions and not store.events


@pytest.mark.parametrize("restricted", [False, True])
def test_approval_persists_state_audit_and_eligibility_intent(restricted: bool) -> None:
    store = Store()
    listing, submission = pending(restricted=restricted)
    store.add(listing, submission)
    result = asyncio.run(
        service(store).approve_submission(
            **ADMIN_INPUT,
            submission_id=SUBMISSION,
            internal_note=f"  {PRIVATE_NOTE}  ",
        )
    )
    assert result.listing == store.listings[LISTING]
    assert result.listing.status is ListingStatus.APPROVED
    assert result.listing.approved_content_version == submission.content_version
    assert result.listing.draft.updated_at == T1
    assert result.listing.is_active and result.listing.active_submission_id is None
    assert result.listing.is_restricted is restricted
    assert result.listing.is_public_eligible is (not restricted)
    assert (
        result.submission
        == store.submissions[SUBMISSION]
        == replace(submission, status=SubmissionStatus.APPROVED)
    )
    assert (
        store.decisions
        == [result.decision]
        == [
            ModerationDecisionRecord(
                DECISION,
                SUBMISSION,
                LISTING,
                1,
                MODERATOR_ID,
                ModerationDecisionOutcome.APPROVED,
                T1,
                None,
                None,
                PRIVATE_NOTE,
            )
        ]
    )
    assert (
        store.events
        == [result.event_intent]
        == [
            ModerationEventIntent(
                ModerationEventKind.LISTING_APPROVED,
                DECISION,
                SUBMISSION,
                LISTING,
                OWNER_ID,
                1,
                T1,
                not restricted,
            )
        ]
    )
    assert PRIVATE_NOTE not in repr(result)
    assert not asyncio.run(service(store).list_pending_queue(**ADMIN_INPUT))
    assert store.commits == 1


def test_rejection_and_resubmission_preserve_both_historical_decisions() -> None:
    store = Store()
    store.add(*pending(restricted=True))
    rejected = reject(service(store))
    assert rejected.listing.status is ListingStatus.REJECTED
    assert not rejected.listing.is_active and not rejected.listing.is_public_eligible
    assert (
        rejected.listing.approved_content_version is None
        and rejected.listing.active_submission_id is None
    )
    assert rejected.listing.is_restricted
    assert rejected.submission.status is SubmissionStatus.REJECTED
    assert rejected.decision.outcome is ModerationDecisionOutcome.REJECTED
    assert rejected.decision.reason_code is REASON
    assert rejected.decision.reason_text == PUBLIC_REASON
    assert rejected.decision.internal_note == f"{PRIVATE_NOTE}\nCheck city."
    assert rejected.event_intent == ModerationEventIntent(
        ModerationEventKind.LISTING_REJECTED,
        DECISION,
        SUBMISSION,
        LISTING,
        OWNER_ID,
        1,
        T1,
        False,
        REASON,
        PUBLIC_REASON,
    )
    assert {field.name for field in fields(rejected.event_intent)} == {
        "kind",
        "decision_id",
        "submission_id",
        "listing_id",
        "owner_user_id",
        "content_version",
        "occurred_at",
        "is_public_eligible",
        "reason_code",
        "reason_text",
    }
    assert not next(
        field for field in fields(rejected.decision) if field.name == "internal_note"
    ).repr
    assert PRIVATE_NOTE not in repr(rejected)
    assert PRIVATE_NOTE not in repr(
        asyncio.run(service(store).list_pending_queue(**ADMIN_INPUT))
    )

    corrected = replace(
        rejected.listing,
        draft=rejected.listing.draft.with_updates(
            updated_at=T2, title="Cordless drill with spare battery"
        ),
        content_version=2,
    )
    next_submission = SubmissionId(UUID(int=21))
    store.add(*corrected.submit(submission_id=next_submission, submitted_at=T2))
    approved = asyncio.run(
        service(
            store, now=T2, decision_id=ModerationDecisionId(UUID(int=31))
        ).approve_submission(
            **ADMIN_INPUT,
            submission_id=next_submission,
        )
    )
    assert approved.listing.approved_content_version == 2
    assert store.submissions[SUBMISSION] == rejected.submission
    assert store.decisions == [rejected.decision, approved.decision]
    assert store.events == [rejected.event_intent, approved.event_intent]


@pytest.mark.parametrize("supermoderator", [False, True])
@pytest.mark.parametrize("operation", ["approve", "reject"])
def test_self_moderation_denied_for_all_roles(
    supermoderator: bool, operation: str
) -> None:
    store = Store()
    listing, submission = pending()
    store.add(
        replace(listing, draft=replace(listing.draft, owner_user_id=MODERATOR_ID)),
        replace(submission, owner_user_id=MODERATOR_ID),
    )
    if supermoderator:
        store.access[MODERATOR_ID] = AdministrativeAccess(
            MODERATOR_ID, True, ALL_ADMIN_PERMISSIONS
        )
    with pytest.raises(SelfModerationDeniedError):
        if operation == "approve":
            asyncio.run(
                service(store).approve_submission(
                    **ADMIN_INPUT, submission_id=SUBMISSION
                )
            )
        else:
            reject(service(store))
    assert (
        store.writes == store.commits == 0 and not store.events and not store.decisions
    )


@pytest.mark.parametrize("target", ["submission", "listing", "active_submission"])
def test_missing_targets_raise_the_specific_error(target: str) -> None:
    store = Store()
    store.add(*pending())
    moderation = service(store)
    if target == "active_submission":
        store.submissions.clear()
        with pytest.raises(SubmissionNotFoundError):
            asyncio.run(
                moderation.withdraw_own_submission(**OWNER_INPUT, listing_id=LISTING)
            )
    else:
        if target == "listing":
            store.listings.clear()
        else:
            store.submissions.clear()
        expected = (
            ListingNotFoundError if target == "listing" else SubmissionNotFoundError
        )
        with pytest.raises(expected):
            asyncio.run(
                moderation.approve_submission(**ADMIN_INPUT, submission_id=SUBMISSION)
            )
        with pytest.raises(ListingNotFoundError):
            asyncio.run(
                moderation.withdraw_own_submission(
                    **OWNER_INPUT, listing_id=ListingId(UUID(int=99))
                )
            )
    assert store.commits == store.writes == 0


def test_owner_withdrawal_clears_active_submission_and_unblocks_resubmission() -> None:
    store = Store()
    listing, submission = pending(restricted=True)
    store.add(listing, submission)
    moderation = service(store)
    withdrawn = asyncio.run(
        moderation.withdraw_own_submission(**OWNER_INPUT, listing_id=LISTING)
    )
    assert withdrawn.listing == store.listings[LISTING]
    assert withdrawn.listing.status is ListingStatus.DRAFT
    assert withdrawn.listing.active_submission_id is None
    assert withdrawn.listing.is_restricted and not withdrawn.listing.is_public_eligible
    assert withdrawn.listing.draft.updated_at == T1
    assert (
        withdrawn.submission
        == store.submissions[SUBMISSION]
        == replace(submission, status=SubmissionStatus.WITHDRAWN)
    )
    with pytest.raises(ModerationConflictError):
        asyncio.run(
            moderation.approve_submission(**ADMIN_INPUT, submission_id=SUBMISSION)
        )
    with pytest.raises(ModerationConflictError):
        asyncio.run(
            moderation.withdraw_own_submission(**OWNER_INPUT, listing_id=LISTING)
        )
    assert (
        store.commits == 1
        and store.writes == 2
        and not store.events
        and not store.decisions
    )

    next_submission = SubmissionId(UUID(int=21))
    store.add(*withdrawn.listing.submit(submission_id=next_submission, submitted_at=T1))
    with pytest.raises(ModerationConflictError):
        asyncio.run(
            moderation.approve_submission(**ADMIN_INPUT, submission_id=SUBMISSION)
        )
    assert tuple(
        entry.submission.submission_id
        for entry in asyncio.run(moderation.list_pending_queue(**ADMIN_INPUT))
    ) == (next_submission,)


@pytest.mark.parametrize("role", ["ordinary", "moderator", "supermoderator"])
def test_nonowner_cannot_withdraw_even_with_administrative_access(role: str) -> None:
    store = Store()
    store.add(*pending())
    if role == "ordinary":
        store.access.clear()
    if role == "supermoderator":
        store.access[MODERATOR_ID] = AdministrativeAccess(
            MODERATOR_ID, True, ALL_ADMIN_PERMISSIONS
        )
    with pytest.raises(ListingAccessDeniedError):
        asyncio.run(
            service(store).withdraw_own_submission(**ADMIN_INPUT, listing_id=LISTING)
        )
    assert (
        store.commits == store.writes == 0 and not store.events and not store.decisions
    )


@pytest.mark.parametrize("prior", ["approved", "rejected", "withdrawn", "stale"])
def test_stale_or_repeated_decision_does_not_add_writes(prior: str) -> None:
    store = Store()
    listing, submission = pending()
    store.add(listing, submission)
    moderation = service(store)
    if prior == "approved":
        asyncio.run(
            moderation.approve_submission(**ADMIN_INPUT, submission_id=SUBMISSION)
        )
    elif prior == "rejected":
        reject(moderation)
    elif prior == "withdrawn":
        asyncio.run(
            moderation.withdraw_own_submission(**OWNER_INPUT, listing_id=LISTING)
        )
    else:
        store.listings[LISTING] = replace(listing, content_version=2)
    before = (
        dict(store.listings),
        dict(store.submissions),
        list(store.decisions),
        list(store.events),
        store.writes,
        store.commits,
    )
    with pytest.raises(ModerationConflictError):
        asyncio.run(
            moderation.approve_submission(**ADMIN_INPUT, submission_id=SUBMISSION)
        )
    with pytest.raises(ModerationConflictError):
        reject(moderation)
    assert before == (
        store.listings,
        store.submissions,
        store.decisions,
        store.events,
        store.writes,
        store.commits,
    )


@pytest.mark.parametrize("operation", ["approve", "reject", "withdraw"])
def test_commit_failure_rolls_back_every_effect(operation: str) -> None:
    store = Store()
    listing, submission = pending()
    store.add(listing, submission)
    moderation = service(store, fail_commit=True)
    with pytest.raises(RuntimeError, match="Injected commit failure"):
        if operation == "approve":
            asyncio.run(
                moderation.approve_submission(**ADMIN_INPUT, submission_id=SUBMISSION)
            )
        elif operation == "reject":
            reject(moderation)
        else:
            asyncio.run(
                moderation.withdraw_own_submission(**OWNER_INPUT, listing_id=LISTING)
            )
    assert store.listings == {LISTING: listing} and store.submissions == {
        SUBMISSION: submission
    }
    assert not store.decisions and not store.events and store.commits == 0
    assert store.writes == (2 if operation == "withdraw" else 4)


@pytest.mark.parametrize("winner", ["rejection", "withdrawal", "revocation"])
def test_in_flight_approval_loses_to_committed_change(winner: str) -> None:
    store = Store()
    listing, submission = pending()
    store.add(listing, submission)

    async def race() -> None:
        ready, resume = asyncio.Event(), asyncio.Event()

        async def before_gate() -> None:
            ready.set()
            await resume.wait()

        losing = asyncio.create_task(
            service(store, before_gate=before_gate).approve_submission(
                **ADMIN_INPUT,
                submission_id=SUBMISSION,
            )
        )
        await asyncio.wait_for(ready.wait(), timeout=3)
        if winner == "rejection":
            await service(
                store, decision_id=ModerationDecisionId(UUID(int=31))
            ).reject_submission(
                **ADMIN_INPUT,
                submission_id=SUBMISSION,
                reason_code=REASON,
                reason_text=PUBLIC_REASON,
            )
        elif winner == "withdrawal":
            await service(store).withdraw_own_submission(
                **OWNER_INPUT, listing_id=LISTING
            )
        else:
            store.access.clear()
        resume.set()
        expected = (
            AuthorizationDeniedError
            if winner == "revocation"
            else ModerationConflictError
        )
        with pytest.raises(expected):
            await losing

    asyncio.run(race())
    assert len(store.decisions) == len(store.events) == (winner == "rejection")
    if winner == "rejection":
        assert store.listings[LISTING].status is ListingStatus.REJECTED
        assert store.submissions[SUBMISSION].status is SubmissionStatus.REJECTED
        assert store.events[0].kind is ModerationEventKind.LISTING_REJECTED
    elif winner == "withdrawal":
        assert store.listings[LISTING].status is ListingStatus.DRAFT
        assert store.submissions[SUBMISSION].status is SubmissionStatus.WITHDRAWN
    else:
        assert store.listings == {LISTING: listing} and store.submissions == {
            SUBMISSION: submission
        }
    assert store.commits == (winner != "revocation")


def test_decision_id_uses_uuid() -> None:
    value = UUID(int=1)
    assert ModerationDecisionId(value).value == value
    with pytest.raises(ListingValidationError):
        ModerationDecisionId(cast(UUID, "1"))
    for bad in (
        {"submission_id": "bad"},
        {"listing_id": "bad"},
        {"content_version": 0},
        {"content_version": True},
    ):
        params: dict[str, object] = {
            "decision_id": DECISION,
            "submission_id": SUBMISSION,
            "listing_id": LISTING,
            "content_version": 1,
            "moderator_user_id": MODERATOR_ID,
            "outcome": ModerationDecisionOutcome.APPROVED,
            "decided_at": T2,
            **bad,
        }
        with pytest.raises(ListingValidationError):
            ModerationDecisionRecord(**cast("dict[str, Any]", params))


@pytest.mark.parametrize("operation", ["approve", "reject", "withdraw"])
@pytest.mark.parametrize(
    "mismatch",
    [
        "listing_status",
        "submission_status",
        "listing_id",
        "submission_id",
        "content_version",
        "owner",
    ],
)
def test_all_transitions_reject_stale_or_mismatched_submission(
    operation: str, mismatch: str
) -> None:
    listing, submission = pending()
    if mismatch == "listing_status":
        listing = replace(
            listing, status=ListingStatus.DRAFT, active_submission_id=None
        )
    elif mismatch == "submission_status":
        submission = replace(submission, status=SubmissionStatus.WITHDRAWN)
    elif mismatch == "listing_id":
        submission = replace(submission, listing_id=ListingId(UUID(int=999)))
    elif mismatch == "submission_id":
        submission = replace(submission, submission_id=SubmissionId(UUID(int=999)))
    elif mismatch == "content_version":
        submission = replace(submission, content_version=2)
    else:
        submission = replace(submission, owner_user_id=MODERATOR_ID)
    with pytest.raises(ModerationConflictError):
        if operation == "approve":
            approve_listing_submission(listing, submission, **APPROVE_INPUT)
        elif operation == "reject":
            reject_listing_submission(
                listing,
                submission,
                **APPROVE_INPUT,
                reason_code=REASON,
                reason_text=PUBLIC_REASON,
            )
        else:
            withdraw_listing_submission(listing, submission, withdrawn_at=T1)


@pytest.mark.parametrize("operation", ["approve", "reject", "withdraw"])
@pytest.mark.parametrize(
    "timestamp",
    [
        T0 - timedelta(seconds=1),
        T0,
        T1.replace(tzinfo=None),
        T1.astimezone(timezone(timedelta(hours=2))),
    ],
)
def test_transition_rejects_time_before_submission_or_latest_update(
    operation: str,
    timestamp: datetime,
) -> None:
    listing, submission = pending()
    listing = replace(listing, draft=listing.draft.with_updates(updated_at=T1))
    inputs = DecisionInput(**APPROVE_INPUT)
    inputs["decided_at"] = timestamp
    with pytest.raises(ListingValidationError):
        if operation == "approve":
            approve_listing_submission(listing, submission, **inputs)
        elif operation == "reject":
            reject_listing_submission(
                listing,
                submission,
                **inputs,
                reason_code=REASON,
                reason_text=PUBLIC_REASON,
            )
        else:
            withdraw_listing_submission(listing, submission, withdrawn_at=timestamp)


def test_transition_requires_validated_listing_submission_and_time() -> None:
    listing, submission = pending()
    for listing_input, submission_input, timestamp in [
        (cast(ModerationListing, None), submission, T1),
        (listing, cast(ListingSubmission, None), T1),
        (listing, submission, cast(datetime, "2026-12-14")),
    ]:
        with pytest.raises(ListingValidationError):
            withdraw_listing_submission(
                listing_input, submission_input, withdrawn_at=timestamp
            )


@pytest.mark.parametrize(
    "text",
    ["  ", "ab", "x" * 501, "abc\t", "abc\n", "abc\x00", "abc\ud800", "abc\u2028", 123],
)
def test_invalid_owner_reason_commits_nothing(text: object) -> None:
    store = Store()
    store.add(*pending())
    with pytest.raises(ListingValidationError):
        asyncio.run(
            service(store).reject_submission(
                **ADMIN_INPUT,
                submission_id=SUBMISSION,
                reason_code=REASON,
                reason_text=cast(str, text),
            )
        )
    assert (
        store.writes == store.commits == 0 and not store.decisions and not store.events
    )


@pytest.mark.parametrize("note", ["  ", "x" * 1001, "note\u2029", "note\ud800", 123])
def test_invalid_internal_note_commits_nothing(note: object) -> None:
    store = Store()
    store.add(*pending())
    with pytest.raises(ListingValidationError):
        asyncio.run(
            service(store).approve_submission(
                **ADMIN_INPUT,
                submission_id=SUBMISSION,
                internal_note=cast(str, note),
            )
        )
    assert (
        store.writes == store.commits == 0 and not store.decisions and not store.events
    )


@pytest.mark.parametrize("length", [3, 500])
def test_rejection_reason_boundary_and_immutability(length: int) -> None:
    listing, submission = pending()
    text = "x" * length
    _, _, record, intent = reject_listing_submission(
        listing,
        submission,
        **APPROVE_INPUT,
        reason_code=REASON,
        reason_text=f" {text} ",
        internal_note="y" * 1000,
    )
    assert record.reason_text == intent.reason_text == text
    assert record.internal_note == "y" * 1000
    for value in (record, intent):
        reason_field = next(
            field for field in fields(value) if field.name == "reason_text"
        )
        with pytest.raises(FrozenInstanceError):
            setattr(value, reason_field.name, "mutated")


def test_decision_record_validates_outcome_actor_and_required_reason() -> None:
    record = ModerationDecisionRecord(
        DECISION,
        SUBMISSION,
        LISTING,
        1,
        MODERATOR_ID,
        ModerationDecisionOutcome.APPROVED,
        T1,
    )
    with pytest.raises(ListingValidationError):
        replace(record, decision_id=cast(ModerationDecisionId, UUID(int=30)))
    with pytest.raises(ListingValidationError):
        replace(record, moderator_user_id=cast(UserId, "moderator"))
    with pytest.raises(ListingValidationError):
        replace(record, reason_code=REASON)
    with pytest.raises(ListingValidationError):
        replace(record, reason_text=PUBLIC_REASON)
    with pytest.raises(ListingValidationError):
        replace(record, outcome=cast(ModerationDecisionOutcome, "APPROVED"))
    rejected = replace(
        record,
        outcome=ModerationDecisionOutcome.REJECTED,
        reason_code=REASON,
        reason_text=PUBLIC_REASON,
        internal_note="x",
    )
    assert rejected.internal_note == "x"
    with pytest.raises(ListingValidationError):
        replace(rejected, reason_code=cast(ListingRejectionReasonCode, "OTHER"))
    with pytest.raises(ListingValidationError):
        replace(rejected, reason_text=None)


def test_application_rejects_invalid_actor_versions_and_ids() -> None:
    store = Store()
    store.add(*pending())
    moderation = service(store)
    with pytest.raises(IdentityValidationError):
        asyncio.run(
            moderation.list_pending_queue(
                actor=cast(TrustedTelegramIdentity, None), required_versions=VERSIONS
            )
        )
    with pytest.raises(IdentityValidationError):
        asyncio.run(
            moderation.list_pending_queue(
                actor=MODERATOR, required_versions=cast(RequiredLegalVersions, None)
            )
        )
    with pytest.raises(ListingValidationError):
        asyncio.run(
            moderation.approve_submission(
                **ADMIN_INPUT, submission_id=cast(SubmissionId, UUID(int=20))
            )
        )
    with pytest.raises(ListingValidationError):
        asyncio.run(
            moderation.withdraw_own_submission(
                **OWNER_INPUT, listing_id=cast(ListingId, UUID(int=10))
            )
        )
    assert store.queue_reads == store.target_reads == store.commits == store.writes == 0


def test_permission_is_rechecked_after_queue_read() -> None:
    store = Store()
    store.add(*pending())
    moderation = service(store)
    assert asyncio.run(moderation.list_pending_queue(**ADMIN_INPUT))
    store.access.clear()
    with pytest.raises(AuthorizationDeniedError):
        asyncio.run(
            moderation.approve_submission(**ADMIN_INPUT, submission_id=SUBMISSION)
        )
    assert store.queue_reads == 1
    assert store.target_reads == 0
    assert store.writes == store.commits == 0
