"""Dedicated on-demand authenticated direct-contact disclosure use case (INQ-02)."""

from dataclasses import dataclass
from typing import NoReturn, Protocol
from uuid import UUID

from marketplace.identity.application.authorization import (
    validate_authorization_request,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityLookup,
    UnregisteredUserError,
)
from marketplace.identity.application.rate_limits import (
    RateLimiterUnavailableError,
    RateLimitExceededError,
)
from marketplace.identity.domain import rate_limits as rl
from marketplace.identity.domain import user as id_user
from marketplace.identity.domain import values as idv
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.inquiries.domain import direct_contact as dc
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import ListingId, ListingValidationError

_ACTION = rl.RateLimitAction.DIRECT_CONTACT_DISCLOSE


class DirectContactLegalRecordsRequiredError(AuthorizationDeniedError):
    """Registered actor lacks current Terms or Privacy Notice records."""


class DirectContactUnavailableError(RuntimeError):
    """The operation could not establish a trustworthy disclosure outcome."""


def _raise_sanitized(error: Exception | None = None) -> NoReturn:
    out = DirectContactUnavailableError("Direct contact unavailable")
    try:
        raise (out if error is None else error) from None
    except Exception as caught:
        caught.__context__ = None
        raise


class DirectContactRateLimiter(Protocol):
    async def enforce(
        self,
        *,
        actor: idv.TrustedTelegramIdentity,
        action: rl.RateLimitAction,
        claimed_telegram_user_id: int | None = None,
    ) -> rl.RateLimitDecision: ...


class DirectContactAccess(Protocol):
    """Actor-only eligibility check independent of listing existence or INQ-03."""

    async def may_request_direct_contact(self, user_id: idv.UserId) -> bool: ...


@dataclass(frozen=True, slots=True, repr=False)
class DirectContactSnapshot:
    """Consistent read-only snapshot of a listing and its authoritative owner."""

    listing: ModerationListing
    owner: id_user.RegisteredUser

    def __post_init__(self) -> None:
        dc.validate_moderation_listing(self.listing)
        dc.validate_registered_user(self.owner)
        if self.owner.user_id != self.listing.owner_user_id:
            raise dc.InquiryValidationError("Snapshot owner mismatch")


class DirectContactQuery(Protocol):
    async def fetch(self, listing_id: ListingId) -> DirectContactSnapshot | None: ...


class DirectContactDisclosureService:
    """Enforce three-stage direct-contact disclosure (INQ-001, INQ-002, INQ-008)."""

    def __init__(
        self,
        *,
        identities: IdentityLookup,
        access: DirectContactAccess,
        contacts: DirectContactQuery,
        limits: DirectContactRateLimiter,
        required_versions: RequiredLegalVersions,
        required_disclosure_consent_version: str,
    ) -> None:
        if type(required_versions) is not RequiredLegalVersions:
            raise idv.IdentityValidationError("Validated legal versions are required")
        version = dc.validate_disclosure_consent_version(
            required_disclosure_consent_version
        )
        rule = rl.rule_for_action(_ACTION)
        if (
            rule.max_requests != 10
            or rule.window_seconds != 60
            or rule.failure_mode is not rl.RateLimitFailureMode.FAIL_CLOSED
        ):
            raise dc.InquiryValidationError("Invalid direct contact rate limit rule")
        self._identities = identities
        self._access = access
        self._contacts = contacts
        self._limits = limits
        self._versions = required_versions
        self._disclosure_version = version
        self._rule: rl.RateLimitRule = rule

    def _validate_inputs(
        self,
        actor: idv.TrustedTelegramIdentity,
        listing_id: ListingId,
        claimed_telegram_user_id: int | None,
    ) -> None:
        if (
            type(actor) is not idv.TrustedTelegramIdentity
            or type(actor.telegram_user_id) is not idv.TelegramUserId
            or type(actor.telegram_user_id.value) is not int
            or actor.telegram_user_id.value <= 0
        ):
            raise idv.IdentityValidationError("A validated Telegram identity required")
        validate_authorization_request(actor, self._versions, claimed_telegram_user_id)
        if type(listing_id) is not ListingId or type(listing_id.value) is not UUID:
            raise ListingValidationError("A validated listing ID is required")

    async def _load_caller(
        self, actor: idv.TrustedTelegramIdentity
    ) -> id_user.RegisteredUser:
        try:
            user = await self._identities.get_by_telegram_user_id(
                actor.telegram_user_id
            )
        except Exception:
            _raise_sanitized()
        if user is None:
            _raise_sanitized(UnregisteredUserError("Registration required"))
        try:
            validated = dc.validate_registered_user(user)
            if validated.telegram_identity.telegram_user_id != actor.telegram_user_id:
                _raise_sanitized()
            state = id_user.registration_state(actor, validated, self._versions)
        except Exception:
            _raise_sanitized()
        if state is not id_user.RegistrationState.REGISTERED_CURRENT:
            _raise_sanitized(
                DirectContactLegalRecordsRequiredError("Current legal records required")
            )
        return validated

    async def _authorize_caller(
        self, actor: idv.TrustedTelegramIdentity
    ) -> id_user.RegisteredUser:
        caller = await self._load_caller(actor)
        try:
            allowed = await self._access.may_request_direct_contact(caller.user_id)
        except Exception:
            _raise_sanitized()
        if type(allowed) is not bool:
            _raise_sanitized()
        if not allowed:
            _raise_sanitized(AuthorizationDeniedError("Direct contact access denied"))
        return caller

    def _validate_decision(self, decision: object) -> None:
        max_req = self._rule.max_requests
        try:
            valid = (
                type(decision) is rl.RateLimitDecision
                and decision.allowed is True
                and decision.bypassed_due_to_backend_failure is False
                and type(decision.limit) is int
                and decision.limit == max_req
                and type(decision.remaining) is int
                and 0 <= decision.remaining < max_req
                and type(decision.retry_after_seconds) is int
                and decision.retry_after_seconds == 0
            )
        except Exception:
            _raise_sanitized()
        if not valid:
            _raise_sanitized()

    def _sanitize_exceeded(self, exc: RateLimitExceededError) -> NoReturn:
        rule = self._rule
        try:
            action = exc.action
            limit = exc.limit
            retry = exc.retry_after_seconds
        except Exception:
            _raise_sanitized()
        if (
            action is not _ACTION
            or type(limit) is not int
            or limit != rule.max_requests
            or type(retry) is not int
            or not 1 <= retry <= rule.window_seconds
        ):
            _raise_sanitized()
        _raise_sanitized(
            RateLimitExceededError(_ACTION, retry_after_seconds=retry, limit=limit)
        )

    async def _enforce_quota(self, actor: idv.TrustedTelegramIdentity) -> None:
        try:
            decision = await self._limits.enforce(actor=actor, action=_ACTION)
        except RateLimitExceededError as exc:
            self._sanitize_exceeded(exc)
        except RateLimiterUnavailableError as exc:
            try:
                action = exc.action
            except Exception:
                _raise_sanitized()
            if action is not _ACTION:
                _raise_sanitized()
            _raise_sanitized(RateLimiterUnavailableError(_ACTION))
        except Exception:
            _raise_sanitized()
        self._validate_decision(decision)

    async def _disclose_for_caller(
        self, caller: id_user.RegisteredUser, listing_id: ListingId
    ) -> dc.DirectContactDisclosureResult:
        try:
            snapshot = await self._contacts.fetch(listing_id)
        except Exception:
            _raise_sanitized()
        if snapshot is None:
            return dc.UNAVAILABLE_NOT_OFFERED
        try:
            if (
                type(snapshot) is not DirectContactSnapshot
                or snapshot.listing.listing_id != listing_id
            ):
                _raise_sanitized()
            return dc.evaluate_direct_contact_disclosure(
                caller_user_id=caller.user_id,
                caller_telegram_user_id=caller.telegram_identity.telegram_user_id,
                listing=snapshot.listing,
                owner=snapshot.owner,
                required_disclosure_consent_version=self._disclosure_version,
            )
        except dc.SelfDirectContactDisclosureError:
            _raise_sanitized(
                dc.SelfDirectContactDisclosureError(
                    "Listing owner cannot request direct contact disclosure"
                )
            )
        except Exception:
            _raise_sanitized()

    async def execute(
        self,
        *,
        actor: idv.TrustedTelegramIdentity,
        listing_id: ListingId,
        claimed_telegram_user_id: int | None = None,
    ) -> dc.DirectContactDisclosureResult:
        """Authorize caller, consume quota, and evaluate current direct disclosure."""
        self._validate_inputs(actor, listing_id, claimed_telegram_user_id)
        caller = await self._authorize_caller(actor)
        await self._enforce_quota(actor)
        return await self._disclose_for_caller(caller, listing_id)
