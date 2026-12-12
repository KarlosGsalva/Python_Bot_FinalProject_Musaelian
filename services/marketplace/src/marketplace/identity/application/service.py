"""Marketplace identity and consent use cases."""

from collections.abc import Callable
from datetime import datetime

from marketplace.identity.application import authorization, ports
from marketplace.identity.application.ports import ProtectedReadAccessDeniedError
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.domain import legal, user, values
from marketplace.identity.domain.rate_limits import RateLimitAction as Limit


class IdentityService:
    def __init__(
        self,
        uow_factory: Callable[[], ports.IdentityUnitOfWork],
        *,
        user_id_factory: Callable[[], values.UserId],
        clock: Callable[[], datetime],
        rate_limiter: PreventiveRateLimitService | None = None,
    ) -> None:
        if not isinstance(rate_limiter, PreventiveRateLimitService | None):
            raise values.IdentityValidationError("Invalid preventive rate limiter")
        self._rate_limiter = rate_limiter
        self._uow_factory = uow_factory
        self._user_id_factory = user_id_factory
        self._clock = clock

    async def _gate(
        self, actor: values.TrustedTelegramIdentity, claim: int | None, action: Limit
    ) -> None:
        authorization.assert_claimed_actor(actor, claim)
        if self._rate_limiter is not None:
            await self._rate_limiter.enforce(actor=actor, action=action)

    async def enter(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        required_versions: legal.RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> ports.EntryResult:
        await self._gate(actor, claimed_telegram_user_id, Limit.IDENTITY_ENTER)
        async with self._uow_factory() as uow:
            found = await uow.identities.get_by_telegram_user_id(actor.telegram_user_id)
            if found is None:
                return ports.EntryResult(user.RegistrationState.UNREGISTERED, None)
            synced = found.sync_telegram_username(actor)
            state = user.registration_state(actor, synced, required_versions)
            if synced != found:
                await uow.identities.save(synced)
                await uow.commit()
            return ports.EntryResult(state, synced)

    async def register(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        display_name: str,
        accepted_terms_version: str | None,
        acknowledged_privacy_notice_version: str | None,
        required_versions: legal.RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> user.RegisteredUser:
        await self._gate(actor, claimed_telegram_user_id, Limit.IDENTITY_REGISTER)
        async with self._uow_factory() as uow:
            found = await uow.identities.get_by_telegram_user_id(actor.telegram_user_id)
            recorded_at = self._clock()
            terms, privacy = legal.stamp_registration_legal_records(
                accepted_terms_version, acknowledged_privacy_notice_version, recorded_at
            )
            registered = user.register_user(
                actor=actor,
                existing_user=found,
                user_id=self._user_id_factory(),
                display_name=display_name,
                terms_acceptance=terms,
                privacy_notice_acknowledgment=privacy,
                required_versions=required_versions,
            )
            await uow.identities.add(registered)
            await uow.commit()
            return registered

    async def update_profile(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        target_user_id: values.UserId | None = None,
        claimed_telegram_user_id: int | None = None,
        display_name: str | values.Unset = values.UNSET,
        phone: str | None | values.Unset = values.UNSET,
        email: str | None | values.Unset = values.UNSET,
    ) -> user.RegisteredUser:
        await self._gate(actor, claimed_telegram_user_id, Limit.IDENTITY_PROFILE_UPDATE)
        return await self._update_own_user(
            actor,
            target_user_id,
            lambda user: user.update_profile(
                actor=actor, display_name=display_name, phone=phone, email=email
            ),
            unregistered_message="Profile maintenance requires registration",
        )

    async def record_direct_contact_disclosure(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        action: legal.DirectContactDisclosureAction,
        version: str,
        target_user_id: values.UserId | None = None,
        claimed_telegram_user_id: int | None = None,
    ) -> user.RegisteredUser:
        await self._gate(actor, claimed_telegram_user_id, Limit.IDENTITY_CONSENT_UPDATE)
        return await self._update_own_user(
            actor,
            target_user_id,
            lambda user: user.record_direct_contact_disclosure(
                actor=actor, action=action, version=version, recorded_at=self._clock()
            ),
        )

    async def update_legal_records(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        accepted_terms_version: str | None | values.Unset = values.UNSET,
        acknowledged_privacy_notice_version: str | None | values.Unset = values.UNSET,
        target_user_id: values.UserId | None = None,
        claimed_telegram_user_id: int | None = None,
    ) -> user.RegisteredUser:
        """Record supplied versions, clearing effective records for explicit None."""
        await self._gate(actor, claimed_telegram_user_id, Limit.IDENTITY_CONSENT_UPDATE)
        return await self._update_own_user(
            actor,
            target_user_id,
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
        actor: values.TrustedTelegramIdentity,
        required_versions: legal.RequiredLegalVersions,
        operation_authorized: bool,
        claimed_telegram_user_id: int | None = None,
    ) -> None:
        """Require the caller's current trusted decision for this actor and operation."""
        authorization.assert_claimed_actor(actor, claimed_telegram_user_id)
        async with self._uow_factory() as uow:
            me = await authorization.require_registered_user(
                uow.identities, actor, reason="Protected reads require registration"
            )
            if not user.protected_read_allowed(
                actor, me, required_versions, operation_authorized=operation_authorized
            ):
                raise ProtectedReadAccessDeniedError("Protected read access denied")

    async def can_disclose_direct_contact(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        required_disclosure_consent_version: str,
        claimed_telegram_user_id: int | None = None,
    ) -> bool:
        """Check consent eligibility for the actor's own contact information."""
        authorization.assert_claimed_actor(actor, claimed_telegram_user_id)
        version = legal.normalize_policy_version(required_disclosure_consent_version)
        async with self._uow_factory() as uow:
            user = await uow.identities.get_by_telegram_user_id(actor.telegram_user_id)
            if user is None:
                return False
            actor.assert_actor_id(user.telegram_identity.telegram_user_id.value)
            return user.has_current_direct_contact_disclosure(version)

    async def _update_own_user(
        self,
        actor: values.TrustedTelegramIdentity,
        target_user_id: values.UserId | None,
        update: Callable[[user.RegisteredUser], user.RegisteredUser],
        *,
        unregistered_message: str = "Identity maintenance requires registration",
    ) -> user.RegisteredUser:
        async with self._uow_factory() as uow:
            existing = await authorization.require_registered_user(
                uow.identities, actor, reason=unregistered_message
            )
            if target_user_id is not None and target_user_id != existing.user_id:
                reason = "Only the acting user's profile may be updated"
                raise ports.ProfileAccessDeniedError(reason)
            updated = update(existing)
            if updated != existing:
                await uow.identities.save(updated)
                await uow.commit()
            return updated
