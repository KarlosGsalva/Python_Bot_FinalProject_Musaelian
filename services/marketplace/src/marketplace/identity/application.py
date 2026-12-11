"""Marketplace identity, consent, and access use cases."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Protocol

from marketplace.identity.domain.legal import (
    DirectContactDisclosureAction,
    RequiredLegalVersions,
    normalize_policy_version,
    stamp_registration_legal_records,
)
from marketplace.identity.domain.user import (
    RegisteredUser,
    RegistrationState,
    protected_read_allowed,
    register_user,
    registration_state,
)
from marketplace.identity.domain.values import (
    UNSET,
    TelegramUserId,
    TrustedTelegramIdentity,
    Unset,
    UserId,
)


class UnregisteredUserError(LookupError):
    """The trusted actor has no registered Marketplace user."""


class ProfileAccessDeniedError(PermissionError):
    """The requested profile does not belong to the trusted actor."""


class ProtectedReadAccessDeniedError(PermissionError):
    """The registered actor lacks current legal records or operation authorization."""


class ConcurrentIdentityUpdateError(RuntimeError):
    """An identity update conflicts with a concurrently committed update."""


class IdentityRepository(Protocol):
    """Access registered users within the active unit of work."""

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId
    ) -> RegisteredUser | None: ...

    async def add(self, user: RegisteredUser) -> None:
        """Insert a user, raising DuplicateRegistrationError on a Telegram ID conflict."""
        ...

    async def save(self, user: RegisteredUser) -> None:
        """Save an update based on the user read in this unit of work.

        Serialize the read-modify-write sequence or reject a stale snapshot
        with ConcurrentIdentityUpdateError here or at commit.
        """
        ...


class IdentityUnitOfWork(Protocol):
    """Atomically persist identity changes and enforce Telegram ID uniqueness."""

    @property
    def identities(self) -> IdentityRepository: ...

    async def __aenter__(self) -> IdentityUnitOfWork: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Roll back uncommitted work and propagate any exception."""
        ...

    async def commit(self) -> None:
        """Commit atomically, raising DuplicateRegistrationError on an insert conflict."""
        ...

    async def rollback(self) -> None: ...


@dataclass(frozen=True, slots=True)
class EntryResult:
    state: RegistrationState
    user: RegisteredUser | None


def _assert_claimed_actor(
    actor: TrustedTelegramIdentity, claimed_id: int | None
) -> None:
    if claimed_id is not None:
        actor.assert_actor_id(claimed_id)


class IdentityService:
    """Manage identity use cases with one unit of work per operation."""

    def __init__(
        self,
        uow_factory: Callable[[], IdentityUnitOfWork],
        *,
        user_id_factory: Callable[[], UserId],
        clock: Callable[[], datetime],
    ) -> None:
        self._uow_factory = uow_factory
        self._user_id_factory = user_id_factory
        self._clock = clock

    async def enter(
        self,
        *,
        actor: TrustedTelegramIdentity,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> EntryResult:
        _assert_claimed_actor(actor, claimed_telegram_user_id)
        async with self._uow_factory() as uow:
            existing = await uow.identities.get_by_telegram_user_id(
                actor.telegram_user_id
            )
            if existing is None:
                return EntryResult(RegistrationState.UNREGISTERED, None)

            synced = existing.sync_telegram_username(actor)
            state = registration_state(actor, synced, required_versions)
            if synced != existing:
                await uow.identities.save(synced)
                await uow.commit()
            return EntryResult(state, synced)

    async def register(
        self,
        *,
        actor: TrustedTelegramIdentity,
        display_name: str,
        accepted_terms_version: str | None,
        acknowledged_privacy_notice_version: str | None,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> RegisteredUser:
        _assert_claimed_actor(actor, claimed_telegram_user_id)
        async with self._uow_factory() as uow:
            identities = uow.identities
            existing = await identities.get_by_telegram_user_id(actor.telegram_user_id)
            recorded_at = self._clock()
            terms, privacy = stamp_registration_legal_records(
                accepted_terms_version, acknowledged_privacy_notice_version, recorded_at
            )
            user = register_user(
                actor=actor,
                existing_user=existing,
                user_id=self._user_id_factory(),
                display_name=display_name,
                terms_acceptance=terms,
                privacy_notice_acknowledgment=privacy,
                required_versions=required_versions,
            )
            await identities.add(user)
            await uow.commit()
            return user

    async def update_profile(
        self,
        *,
        actor: TrustedTelegramIdentity,
        target_user_id: UserId | None = None,
        claimed_telegram_user_id: int | None = None,
        display_name: str | Unset = UNSET,
        phone: str | None | Unset = UNSET,
        email: str | None | Unset = UNSET,
    ) -> RegisteredUser:
        return await self._update_own_user(
            actor,
            target_user_id,
            claimed_telegram_user_id,
            lambda user: user.update_profile(
                actor=actor, display_name=display_name, phone=phone, email=email
            ),
            unregistered_message="Profile maintenance requires registration",
        )

    async def record_direct_contact_disclosure(
        self,
        *,
        actor: TrustedTelegramIdentity,
        action: DirectContactDisclosureAction,
        version: str,
        target_user_id: UserId | None = None,
        claimed_telegram_user_id: int | None = None,
    ) -> RegisteredUser:
        return await self._update_own_user(
            actor,
            target_user_id,
            claimed_telegram_user_id,
            lambda user: user.record_direct_contact_disclosure(
                actor=actor, action=action, version=version, recorded_at=self._clock()
            ),
        )

    async def update_legal_records(
        self,
        *,
        actor: TrustedTelegramIdentity,
        accepted_terms_version: str | None | Unset = UNSET,
        acknowledged_privacy_notice_version: str | None | Unset = UNSET,
        target_user_id: UserId | None = None,
        claimed_telegram_user_id: int | None = None,
    ) -> RegisteredUser:
        """Record supplied versions, clearing effective records for explicit None."""
        return await self._update_own_user(
            actor,
            target_user_id,
            claimed_telegram_user_id,
            lambda user: user.update_legal_records(
                actor=actor,
                recorded_at=self._clock(),
                accepted_terms_version=accepted_terms_version,
                acknowledged_privacy_notice_version=acknowledged_privacy_notice_version,
            ),
        )

    async def authorize_protected_read(
        self,
        *,
        actor: TrustedTelegramIdentity,
        required_versions: RequiredLegalVersions,
        operation_authorized: bool,
        claimed_telegram_user_id: int | None = None,
    ) -> None:
        """Require the caller's current trusted decision for this actor and operation."""
        _assert_claimed_actor(actor, claimed_telegram_user_id)
        async with self._uow_factory() as uow:
            user = await uow.identities.get_by_telegram_user_id(actor.telegram_user_id)
            if user is None:
                raise UnregisteredUserError("Protected reads require registration")
            if not protected_read_allowed(
                actor,
                user,
                required_versions,
                operation_authorized=operation_authorized,
            ):
                raise ProtectedReadAccessDeniedError("Protected read access denied")

    async def can_disclose_direct_contact(
        self,
        *,
        actor: TrustedTelegramIdentity,
        required_disclosure_consent_version: str,
        claimed_telegram_user_id: int | None = None,
    ) -> bool:
        """Check consent eligibility for the actor's own contact information."""
        _assert_claimed_actor(actor, claimed_telegram_user_id)
        required_version = normalize_policy_version(required_disclosure_consent_version)
        async with self._uow_factory() as uow:
            user = await uow.identities.get_by_telegram_user_id(actor.telegram_user_id)
            if user is None:
                return False
            actor.assert_actor_id(user.telegram_identity.telegram_user_id.value)
            return user.has_current_direct_contact_disclosure(required_version)

    async def _update_own_user(
        self,
        actor: TrustedTelegramIdentity,
        target_user_id: UserId | None,
        claimed_telegram_user_id: int | None,
        update: Callable[[RegisteredUser], RegisteredUser],
        *,
        unregistered_message: str = "Identity maintenance requires registration",
    ) -> RegisteredUser:
        _assert_claimed_actor(actor, claimed_telegram_user_id)
        async with self._uow_factory() as uow:
            identities = uow.identities
            existing = await identities.get_by_telegram_user_id(actor.telegram_user_id)
            if existing is None:
                raise UnregisteredUserError(unregistered_message)
            if target_user_id is not None and target_user_id != existing.user_id:
                raise ProfileAccessDeniedError(
                    "Only the acting user's profile may be updated"
                )

            updated = update(existing)
            if updated != existing:
                await identities.save(updated)
                await uow.commit()
            return updated
