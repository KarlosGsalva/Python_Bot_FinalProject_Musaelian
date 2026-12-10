"""Marketplace identity entry, registration, and profile use cases."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Protocol

from marketplace.identity.domain import (
    UNSET,
    PrivacyNoticeAcknowledgment,
    RegisteredUser,
    RegistrationState,
    RequiredLegalVersions,
    TelegramUserId,
    TermsOfServiceAcceptance,
    TrustedTelegramIdentity,
    Unset,
    UserId,
    register_user,
    registration_state,
)


class UnregisteredUserError(LookupError):
    """The trusted actor has no registered Marketplace user."""


class ProfileAccessDeniedError(PermissionError):
    """The requested profile does not belong to the trusted actor."""


class IdentityRepository(Protocol):
    """Access registered users within the active unit of work."""

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId
    ) -> RegisteredUser | None: ...

    async def add(self, user: RegisteredUser) -> None:
        """Insert a user, raising DuplicateRegistrationError on a Telegram ID conflict."""
        ...

    async def save(self, user: RegisteredUser) -> None:
        """Persist updates to an existing user."""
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
        if claimed_telegram_user_id is not None:
            actor.assert_actor_id(claimed_telegram_user_id)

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
        async with self._uow_factory() as uow:
            if claimed_telegram_user_id is not None:
                actor.assert_actor_id(claimed_telegram_user_id)
            identities = uow.identities
            existing = await identities.get_by_telegram_user_id(actor.telegram_user_id)
            terms, privacy = self._stamp_legal_records(
                accepted_terms_version, acknowledged_privacy_notice_version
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
        if claimed_telegram_user_id is not None:
            actor.assert_actor_id(claimed_telegram_user_id)

        async with self._uow_factory() as uow:
            identities = uow.identities
            existing = await identities.get_by_telegram_user_id(actor.telegram_user_id)
            if existing is None:
                raise UnregisteredUserError("Profile maintenance requires registration")
            if target_user_id is not None and target_user_id != existing.user_id:
                raise ProfileAccessDeniedError(
                    "Only the acting user's profile may be updated"
                )

            updated = existing.update_profile(
                actor=actor, display_name=display_name, phone=phone, email=email
            )
            if updated != existing:
                await identities.save(updated)
                await uow.commit()
            return updated

    def _stamp_legal_records(
        self,
        accepted_terms_version: str | None,
        acknowledged_privacy_notice_version: str | None,
    ) -> tuple[TermsOfServiceAcceptance | None, PrivacyNoticeAcknowledgment | None]:
        recorded_at = self._clock()
        terms = (
            TermsOfServiceAcceptance(accepted_terms_version, recorded_at)
            if accepted_terms_version is not None
            else None
        )
        privacy = (
            PrivacyNoticeAcknowledgment(
                acknowledged_privacy_notice_version, recorded_at
            )
            if acknowledged_privacy_notice_version is not None
            else None
        )
        return terms, privacy
