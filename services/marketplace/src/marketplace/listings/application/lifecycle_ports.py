"""Atomic persistence contracts for listing lifecycle operations."""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import NotRequired, Protocol, TypedDict

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.identity.application.ports import IdentityRepository
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import TrustedTelegramIdentity
from marketplace.listings.application.moderation_ports import ModerationAccessRepository
from marketplace.listings.domain.lifecycle import (
    ListingAdminAuditRecord,
    ListingLifecycleEventIntent,
)
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import ListingId


class ListingLifecycleRequest(TypedDict):
    actor: TrustedTelegramIdentity
    listing_id: ListingId
    required_versions: RequiredLegalVersions
    claimed_telegram_user_id: NotRequired[int | None]


@dataclass(frozen=True, slots=True)
class ListingEditResult:
    listing: ModerationListing
    is_material_change: bool
    event_intent: ListingLifecycleEventIntent | None


@dataclass(frozen=True, slots=True)
class ListingAvailabilityChangeResult:
    listing: ModerationListing
    audit_record: ListingAdminAuditRecord | None
    event_intent: ListingLifecycleEventIntent | None


class ListingLifecycleRepository(Protocol):
    async def get_listing(self, listing_id: ListingId) -> ModerationListing | None: ...

    async def save_listing(self, listing: ModerationListing) -> None:
        """Stage a change, rejecting concurrent writes to the observed listing."""
        ...

    async def add_admin_audit(self, audit_record: ListingAdminAuditRecord) -> None: ...

    async def add_lifecycle_event(
        self, event_intent: ListingLifecycleEventIntent
    ) -> None: ...


class ListingLifecycleUnitOfWork(
    AbstractAsyncContextManager["ListingLifecycleUnitOfWork", None], Protocol
):
    """Discard uncommitted changes on exit, including after a failed commit."""

    @property
    def identities(self) -> IdentityRepository: ...

    @property
    def administrative_access(self) -> ModerationAccessRepository: ...

    @property
    def cities(self) -> CityCatalogPort: ...

    @property
    def lifecycle(self) -> ListingLifecycleRepository: ...

    async def commit(self) -> None:
        """Atomically persist listing changes, audits and event intents."""
        ...

    async def rollback(self) -> None: ...
