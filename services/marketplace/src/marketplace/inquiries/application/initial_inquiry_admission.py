"""Initial inquiry admission only: identify actor, check access, charge attempt.

This does not consult the target listing, authorize a later transaction, or
accept a message. The transaction must revalidate all authoritative decisions.
"""

from datetime import UTC, datetime
from typing import Never, Protocol

from marketplace.identity.application.authorization import (
    validate_authorization_request,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityLookup,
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
from marketplace.identity.domain import rate_limits as rl
from marketplace.identity.domain import user as users
from marketplace.identity.domain import values as idv
from marketplace.inquiries.application.initial_inquiry_inputs import (
    InitialInquiryInput,
    raise_clean,
    valid_actor,
    valid_uuid,
    validate_input,
)

_ACTION = rl.RateLimitAction.INQUIRY_CREATE


class InitialInquiryUnavailableError(RuntimeError):
    """Infrastructure or integrity prevented reliable admission."""


class InitialInquiryLegalRecordsRequiredError(AuthorizationDeniedError):
    """The registered actor has missing or outdated legal records."""


def _unavailable() -> Never:
    raise_clean(InitialInquiryUnavailableError("Initial inquiry admission unavailable"))


class InitialInquiryAccess(Protocol):
    async def may_initiate_inquiry(self, user_id: idv.UserId) -> bool: ...


def _version_valid(value: str) -> bool:
    return type(value) is str and bool(value) and value.strip() == value


def _copy_versions(config: legal.RequiredLegalVersions) -> legal.RequiredLegalVersions:
    try:
        if (
            type(config) is legal.RequiredLegalVersions
            and _version_valid(config.terms_version)
            and _version_valid(config.privacy_notice_version)
        ):
            return legal.RequiredLegalVersions(
                config.terms_version, config.privacy_notice_version
            )
    except Exception:
        pass
    raise_clean(
        idv.IdentityValidationError("Valid required legal versions are required")
    )


def _record_valid(version: str, timestamp: datetime) -> bool:
    return (
        _version_valid(version)
        and type(timestamp) is datetime
        and timestamp.tzinfo is UTC
    )


def _actor_status(
    actor: idv.TrustedTelegramIdentity,
    user: users.RegisteredUser,
    versions: legal.RequiredLegalVersions,
) -> tuple[idv.UserId, users.RegistrationState]:
    # Only the effective authorization fields are evidence. Do not query PII or history.
    if (
        type(user) is not users.RegisteredUser
        or type(user.user_id) is not idv.UserId
        or not valid_uuid(user.user_id.value)
    ):
        _unavailable()
    if (
        not valid_actor(user.telegram_identity)
        or user.telegram_identity.telegram_user_id != actor.telegram_user_id
    ):
        _unavailable()
    terms = user.terms_acceptance
    if terms is not None and (
        type(terms) is not legal.TermsOfServiceAcceptance
        or not _record_valid(terms.version, terms.accepted_at)
    ):
        _unavailable()
    notice = user.privacy_notice_acknowledgment
    if notice is not None and (
        type(notice) is not legal.PrivacyNoticeAcknowledgment
        or not _record_valid(notice.version, notice.acknowledged_at)
    ):
        _unavailable()
    return user.user_id, users.registration_state(actor, user, versions)


def _decision_valid(decision: rl.RateLimitDecision) -> bool:
    if type(decision) is not rl.RateLimitDecision:
        return False
    if (
        type(decision.allowed) is not bool
        or decision.bypassed_due_to_backend_failure is not False
        or type(decision.limit) is not int
        or decision.limit != 10
        or type(decision.remaining) is not int
        or type(decision.retry_after_seconds) is not int
    ):
        return False
    if decision.allowed:
        return 0 <= decision.remaining < 10 and decision.retry_after_seconds == 0
    return decision.remaining == 0 and 1 <= decision.retry_after_seconds <= 3600


class _ValidatingStore:
    """Check all five fields before SAF-02 translates a raw denial."""

    def __init__(self, store: RateLimitStore) -> None:
        self._store = store

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> rl.RateLimitDecision:
        try:
            decision = await self._store.consume(
                key=key, max_requests=max_requests, window_seconds=window_seconds
            )
        except RateLimitBackendError:
            raise_clean(RateLimitBackendError("Counter unavailable"))
        except Exception:
            # Even a plausible application denial from the store is untrusted.
            _unavailable()
        try:
            if _decision_valid(decision):
                return decision
        except Exception:
            pass
        _unavailable()


def _safe_quota_failure(error: Exception) -> Never:
    try:
        if type(error) is RateLimitExceededError and error.action is _ACTION:
            limit, retry = error.limit, error.retry_after_seconds
            if (
                type(limit) is int
                and limit == 10
                and type(retry) is int
                and 1 <= retry <= 3600
            ):
                safe = RateLimitExceededError(
                    _ACTION, limit=limit, retry_after_seconds=retry
                )
            else:
                _unavailable()
        elif type(error) is RateLimiterUnavailableError and error.action is _ACTION:
            safe = RateLimiterUnavailableError(_ACTION)
        else:
            _unavailable()
    except Exception:
        _unavailable()
    raise_clean(safe)


class InitialInquiryAdmission:
    def __init__(
        self,
        *,
        identities: IdentityLookup,
        access: InitialInquiryAccess,
        store: RateLimitStore,
        required_versions: legal.RequiredLegalVersions,
    ) -> None:
        self._identities = identities
        self._access = access
        self._versions = _copy_versions(required_versions)
        self._limits = PreventiveRateLimitService(_ValidatingStore(store))

    async def _authorize(self, actor: idv.TrustedTelegramIdentity) -> idv.UserId:
        try:
            user = await self._identities.get_by_telegram_user_id(
                actor.telegram_user_id
            )
        except Exception:
            _unavailable()
        if user is None:
            raise_clean(UnregisteredUserError("Registration required"))
        try:
            user_id, state = _actor_status(actor, user, self._versions)
        except Exception:
            _unavailable()
        if state is not users.RegistrationState.REGISTERED_CURRENT:
            raise_clean(
                InitialInquiryLegalRecordsRequiredError(
                    "Current legal records required"
                )
            )
        try:
            permission = await self._access.may_initiate_inquiry(user_id)
        except Exception:
            _unavailable()
        if type(permission) is not bool:
            _unavailable()
        if not permission:
            raise_clean(AuthorizationDeniedError("Initial inquiry not permitted"))
        return user_id

    async def admit(self, command: InitialInquiryInput) -> idv.UserId:
        """Charge one independently received attempt; return only the internal actor ID."""
        validate_input(command)
        actor = command.actor
        validate_authorization_request(
            actor, self._versions, command.claimed_telegram_user_id
        )
        user_id = await self._authorize(actor)
        try:
            await self._limits.enforce(actor=actor, action=_ACTION)
        except Exception as error:
            _safe_quota_failure(error)
        return user_id
