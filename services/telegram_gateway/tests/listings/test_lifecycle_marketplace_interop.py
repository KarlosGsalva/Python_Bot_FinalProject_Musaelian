"""Gateway against the real Marketplace HTTP routes and in-memory units of work."""

from collections.abc import Awaitable
from dataclasses import fields, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from runpy import run_path
from typing import Any, Protocol
from unittest.mock import AsyncMock, Mock, create_autospec
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import lifecycle_contract as lifecycle
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.domain.lifecycle_navigation import Action, Screen
from telegram_gateway.listings.infrastructure.lifecycle_client import (
    HttpListingLifecycleGatewayClient as Client,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationListingState,
    GatewayModerationSubmissionStatus,
)
from telegram_gateway.listings.read_contract import GatewayOwnerListingSummary

pytestmark = pytest.mark.anyio
TESTS = Path(__file__).resolve().parents[3] / "marketplace/tests"
LIFECYCLE = run_path(str(TESTS / "http/test_lifecycle_http.py"))
CORE = LIFECYCLE["CORE"]
MODERATION = run_path(str(TESTS / "http/test_moderation_http.py"))
READS = run_path(str(TESTS / "listings/test_listing_reads.py"))
TOKEN = "fixture-lifecycle-interop"
OWNER, MODERATOR, SAFETY, OTHER = (
    Actor(LIFECYCLE[key]) for key in ("OWNER", "MODERATOR", "SAFETY", "OTHER")
)
SUBMITTER = Actor(MODERATION["OWNER"])
LISTING = CORE["LISTING"].value
PENDING = MODERATION["LISTING"].value
MISSING = UUID(int=9999)
REASON = "Verified safety concern"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def projection(listing: ListingRecord) -> dict[str, Any]:
    return {
        field.name: getattr(listing, field.name)
        for field in fields(READS["AdminListingState"])
        if field.name != "updated_at"
    } | {"updated_at": listing.draft.updated_at}


class ListingKey(Protocol):
    @property
    def value(self) -> UUID: ...


class DraftRecord(Protocol):
    created_at: datetime
    updated_at: datetime
    title: str


class ListingRecord(Protocol):
    draft: DraftRecord
    listing_id: ListingKey
    owner_user_id: object
    status: object


class ListingStore(Protocol):
    listing: ListingRecord


class MemoryReads:
    def __init__(self, store: ListingStore) -> None:
        self.store = store
        self.extra: dict[UUID, ListingRecord] = {}
        self.admin_lookups: list[UUID] = []

    async def list_owner_listings(
        self,
        owner_user_id: object,
        *,
        status: object,
        limit: int,
        offset: int,
    ) -> tuple[object, ...]:
        own = (
            listing
            for listing in (self.store.listing, *self.extra.values())
            if listing.owner_user_id == owner_user_id
            and (status is None or listing.status is status)
        )
        ordered = sorted(
            own,
            key=lambda listing: (listing.draft.created_at, listing.listing_id.value),
            reverse=True,
        )
        return tuple(
            READS["OwnerListingSummary"](
                **projection(listing),
                title=listing.draft.title,
                is_ready_for_submission=True,
                created_at=listing.draft.created_at,
            )
            for listing in ordered[offset : offset + limit + 1]
        )

    async def get_owner_listing(
        self,
        owner_user_id: object,
        listing_id: ListingKey,
    ) -> ListingRecord | None:
        listing = self.get(listing_id)
        return (
            listing
            if listing is not None and listing.owner_user_id == owner_user_id
            else None
        )

    async def get_admin_listing_state(self, listing_id: ListingKey) -> object | None:
        self.admin_lookups.append(listing_id.value)
        listing = self.get(listing_id)
        return (
            None
            if listing is None
            else READS["AdminListingState"](**projection(listing))
        )

    def get(self, listing_id: ListingKey) -> ListingRecord | None:
        listing = self.store.listing
        return (
            listing
            if listing.listing_id == listing_id
            else self.extra.get(listing_id.value)
        )

    def add(
        self,
        number: int,
        status: Status,
        *,
        days: int = 0,
        owner: object = CORE["OWNER_ID"],
    ) -> UUID:
        original = CORE["approved"]()
        if status is not Status.APPROVED:
            original = CORE["with_status"](
                original, READS["ListingStatus"](status.value)
            )
        key = READS["ListingId"](UUID(int=number))
        date = CORE["T0"] + timedelta(days=days)
        listing = replace(
            original,
            draft=replace(
                original.draft,
                listing_id=key,
                owner_user_id=owner,
                created_at=date,
                updated_at=date,
            ),
        )
        self.extra[key.value] = listing
        return key.value


class RecordingTransport(httpx.ASGITransport):
    def __init__(self, app: FastAPI, *, lose_response: bool = False) -> None:
        super().__init__(app=app)
        self.lose_response = lose_response
        self.responses: list[httpx.Response] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        await response.aread()
        self.responses.append(response)
        assert (
            response.headers["X-Correlation-Id"] == request.headers["X-Correlation-Id"]
        )
        if self.lose_response:
            assert response.status_code == 200
            await response.aclose()
            raise httpx.ReadTimeout("Lost response after commit", request=request)
        return response


class Marketplace:
    def __init__(self) -> None:
        self.store = LIFECYCLE["scenario"]()
        self.reads = MemoryReads(self.store)
        self.moderation = MODERATION["Scenario"]()
        MODERATION["seed_command_listing"](self.moderation)
        for key, user in self.moderation.store.users.items():
            self.moderation.store.users[key] = CORE["registered"](
                user.telegram_identity, user.user_id
            )
        identity = MODERATION["IdentityService"](
            self.moderation.identity_uow,
            user_id_factory=lambda: MODERATION["UserId"](uuid4()),
            clock=lambda: MODERATION["NOW"],
        )
        self.app: FastAPI = MODERATION["create_app"](
            settings=MODERATION["MarketplaceHttpSettings"](TOKEN, CORE["VERSIONS"]),
            identity_service=identity,
            uow_factory=self.moderation.identity_uow,
            readiness_check=AsyncMock(),
            lifecycle_service=self.store.service(),
            listing_read_service=READS["ListingReadService"](self.read_uow),
            moderation_service=MODERATION["ListingModerationService"](
                partial(
                    MODERATION["moderation_adapters"]["MemoryUnitOfWork"],
                    self.moderation.store,
                ),
                clock=lambda: MODERATION["NOW"],
                decision_id_factory=lambda: MODERATION["ModerationDecisionId"](uuid4()),
            ),
        )

    def read_uow(self) -> Mock:
        uow = create_autospec(READS["ListingReadUnitOfWork"], instance=True)
        uow.__aenter__.return_value = uow
        uow.identities = AsyncMock()
        uow.identities.get_by_telegram_user_id.side_effect = self.store.users.get
        uow.administrative_access = AsyncMock()
        uow.administrative_access.get_by_user_id.side_effect = self.store.grants.get
        uow.reads = self.reads
        return uow

    def connection(
        self, *, lose_response: bool = False
    ) -> tuple[Client, RecordingTransport]:
        transport = RecordingTransport(self.app, lose_response=lose_response)
        return Client(
            MarketplaceClientSettings("http://marketplace.test", TOKEN),
            transport=transport,
        ), transport


async def assert_denied(call: Awaitable[object], code: Code) -> None:
    with pytest.raises(GatewayContractError) as caught:
        await call
    assert caught.value.code is code
    assert caught.value.__cause__ is caught.value.__context__ is None


async def test_owner_collection_and_all_status_detail() -> None:
    marketplace = Marketplace()
    rejected = marketplace.reads.add(11, Status.REJECTED)
    draft_id = marketplace.reads.add(12, Status.DRAFT, days=1)
    pending = marketplace.reads.add(9, Status.PENDING_MODERATION)
    marketplace.reads.add(13, Status.DRAFT, days=1, owner=CORE["MODERATOR_ID"])
    client, transport = marketplace.connection()
    async with client:
        page = await client.list_own_listings(OWNER)
        assert [item.listing_id for item in page.listings] == [
            draft_id,
            rejected,
            LISTING,
            pending,
        ]
        assert page.has_more is False
        wire = transport.responses[-1].json()
        expected = {field.name for field in fields(GatewayOwnerListingSummary)}
        assert len(expected) == 13
        assert all(set(item) == expected for item in wire["listings"])
        first = await client.list_own_listings(OWNER, limit=2)
        assert first.has_more and first.listings == page.listings[:2]
        next_page = await client.list_own_listings(OWNER, limit=2, offset=2)
        assert not next_page.has_more and next_page.listings == page.listings[2:]
        filtered = await client.list_own_listings(OWNER, status=Status.REJECTED)
        assert filtered.listings == (page.listings[1],)
        empty = await client.list_own_listings(OWNER, offset=4)
        assert empty.listings == () and empty.has_more is False
        for summary in page.listings:
            listing = await client.get_own_listing(OWNER, summary.listing_id)
            assert listing.status is summary.status
            assert listing.location == draft.GatewayDraftLocation(
                CORE["CITY"].value, True
            )
            assert listing.photos == ("photo-a", "photo-b")
            assert set(transport.responses[-1].json()["location"]) == {
                "city_id",
                "has_coordinates",
            }
        await assert_denied(client.get_own_listing(OTHER, LISTING), Code.NOT_FOUND)
        await assert_denied(client.get_own_listing(OWNER, MISSING), Code.NOT_FOUND)


async def test_administrative_lookup_checks_permission_before_target() -> None:
    marketplace = Marketplace()
    marketplace.store.grants[CORE["OWNER_ID"]] = CORE["supermoderator"](
        CORE["OWNER_ID"]
    )
    targets = {Status.APPROVED: LISTING}
    for number, status in enumerate(
        (Status.DRAFT, Status.REJECTED, Status.PENDING_MODERATION), 20
    ):
        targets[status] = marketplace.reads.add(number, status)
    client, transport = marketplace.connection()
    async with client:
        for actor in (MODERATOR, SAFETY, OWNER):
            for status, target in targets.items():
                state = await client.get_admin_listing_state(actor, target)
                assert state.status is status and state.listing_id == target
                assert set(transport.responses[-1].json()) == {
                    field.name for field in fields(GatewayModerationListingState)
                }
        await assert_denied(
            client.get_admin_listing_state(MODERATOR, MISSING), Code.NOT_FOUND
        )
        before = marketplace.reads.admin_lookups.copy()
        for target in (LISTING, MISSING):
            await assert_denied(
                client.get_admin_listing_state(OTHER, target), Code.FORBIDDEN
            )
        assert marketplace.reads.admin_lookups == before


async def test_approved_edit_preserves_then_invalidates_approval() -> None:
    marketplace = Marketplace()
    client, _ = marketplace.connection()
    async with client:
        before = await client.get_own_listing(OWNER, LISTING)
        preferences = draft.GatewayContactPreferences(
            draft.GatewayContactMode.IN_BOT_AND_DIRECT,
            share_phone=True,
        )
        changed = await client.edit_listing(
            OWNER, LISTING, draft.Edit(contact_preferences=preferences)
        )
        assert not changed.is_material_change and not changed.approval_invalidated
        assert changed.listing.status is Status.APPROVED
        assert changed.listing.is_active
        assert changed.listing.approved_content_version == before.content_version
        assert changed.listing.contact_preferences == preferences
        result = await client.edit_listing(
            OWNER,
            LISTING,
            draft.Edit(
                title="Drill kit",
                description=None,
                rental_terms=None,
                category=None,
                price=None,
                location=None,
                photos=(),
            ),
        )
        assert result.is_material_change and result.approval_invalidated
        listing = result.listing
        assert (
            listing.status is Status.DRAFT and listing.approved_content_version is None
        )
        assert listing.title == "Drill kit" and listing.photos == ()
        assert (
            listing.description
            is listing.rental_terms
            is listing.category
            is listing.price
            is listing.location
            is None
        )
        assert listing.contact_preferences == preferences
        assert not listing.is_ready_for_submission
        assert set(listing.missing_submission_fields) == {
            "description",
            "rental_terms",
            "category",
            "price",
            "location",
        }
        assert marketplace.store.commit_count == 2


async def test_withdrawal_commits_draft_and_withdrawn_submission() -> None:
    marketplace = Marketplace()
    client, _ = marketplace.connection()
    async with client:
        result = await client.withdraw_submission(SUBMITTER, PENDING)
    assert (
        result.listing.status is Status.DRAFT
        and result.listing.active_submission_id is None
    )
    assert result.submission.status is GatewayModerationSubmissionStatus.WITHDRAWN
    assert result.submission.listing_id == PENDING
    assert marketplace.moderation.store.commits == 1


@pytest.mark.parametrize("as_admin", [False, True])
async def test_unpublish_and_republish_are_idempotent(as_admin: bool) -> None:
    marketplace = Marketplace()
    client, _ = marketplace.connection()
    actor, reason = (MODERATOR, REASON) if as_admin else (OWNER, None)
    request = lifecycle.Unpublish(LISTING, reason)
    async with client:
        first = await client.unpublish_listing(actor, request)
        second = await client.unpublish_listing(actor, request)
        assert first.changed and not second.changed and not second.listing.is_active
        assert first.audit_id == (CORE["AUDIT"].value if as_admin else None)
        assert second.audit_id is None
        assert marketplace.store.commit_count == 1
        republished = await client.republish_listing(OWNER, LISTING)
        repeated = await client.republish_listing(OWNER, LISTING)
        assert republished.changed and republished.listing.is_public_eligible
        assert not repeated.changed and repeated.audit_id is None
        assert marketplace.store.commit_count == 2


async def test_admin_reason_on_own_listing_is_an_uncertain_committed_outcome() -> None:
    marketplace = Marketplace()
    marketplace.store.grants[CORE["OWNER_ID"]] = CORE["supermoderator"](
        CORE["OWNER_ID"]
    )
    client, transport = marketplace.connection()
    async with client:
        await assert_denied(
            client.unpublish_listing(OWNER, lifecycle.Unpublish(LISTING, REASON)),
            Code.INVALID_RESPONSE,
        )
    [response] = transport.responses
    assert response.status_code == 200
    assert response.json()["changed"] is True and response.json()["audit_id"] is None
    assert (
        not marketplace.store.listing.is_active and marketplace.store.commit_count == 1
    )


async def test_restrictions_audit_changes_and_protect_supermoderator() -> None:
    marketplace = Marketplace()
    client, _ = marketplace.connection()
    request = lifecycle.Restrict(LISTING, REASON)
    async with client:
        changed = await client.restrict_listing(SAFETY, request)
        repeated = await client.restrict_listing(SAFETY, request)
        assert (
            changed.changed
            and changed.listing.is_restricted
            and changed.audit_id == CORE["AUDIT"].value
        )
        assert not repeated.changed and repeated.audit_id is None
        await assert_denied(client.republish_listing(OWNER, LISTING), Code.CONFLICT)
        changed = await client.unrestrict_listing(SAFETY, request)
        repeated = await client.unrestrict_listing(SAFETY, request)
        assert (
            changed.changed
            and not changed.listing.is_restricted
            and isinstance(changed.audit_id, UUID)
        )
        assert not repeated.changed and repeated.audit_id is None
        assert len(marketplace.store.audits) == marketplace.store.commit_count == 2
        marketplace.store.grants[CORE["OWNER_ID"]] = CORE["supermoderator"](
            CORE["OWNER_ID"]
        )
        await assert_denied(client.restrict_listing(MODERATOR, request), Code.FORBIDDEN)
        marketplace.store.listing = replace(
            marketplace.store.listing, is_restricted=True
        )
        await assert_denied(
            client.unrestrict_listing(MODERATOR, request), Code.FORBIDDEN
        )
        assert marketplace.store.commit_count == 2


async def test_lost_mutation_response_offers_refresh_and_does_not_replay() -> None:
    marketplace = Marketplace()
    client, transport = marketplace.connection(lose_response=True)
    async with client:
        view = await ListingLifecycleInteractionService(client).unpublish_as_owner(
            OWNER, LISTING
        )
    assert len(transport.responses) == marketplace.store.commit_count == 1
    assert not marketplace.store.listing.is_active
    assert view.screen is Screen.ERROR and view.error_code is Code.UNAVAILABLE
    assert view.availability_result is None and view.selected_listing_id == LISTING
    assert Action.BACK_TO_LISTINGS in view.options
    assert view.message == (
        "Не удалось подтвердить результат действия. Состояние объявления могло измениться. "
        "Не повторяйте действие. Обновите список объявлений или проверьте состояние позже."
    )
