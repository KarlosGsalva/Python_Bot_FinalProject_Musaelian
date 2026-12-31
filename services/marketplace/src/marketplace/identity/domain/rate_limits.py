"""Preventive limits shared by all actors, regardless of administrative access."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum, auto
from types import MappingProxyType

from marketplace.identity.domain.values import (
    IdentityValidationError,
    TrustedTelegramIdentity,
)


class RateLimitAction(Enum):
    IDENTITY_ENTER = "identity_enter"
    IDENTITY_REGISTER = "identity_register"
    IDENTITY_PROFILE_UPDATE = "identity_profile_update"
    IDENTITY_CONSENT_UPDATE = "identity_consent_update"
    LISTING_SUBMIT = "listing_submit"
    LISTING_SEARCH = "listing_search"
    LISTING_RADIUS_SEARCH = "listing_radius_search"
    LISTING_DETAIL = "listing_detail"
    DIRECT_CONTACT_DISCLOSE = "direct_contact_disclose"
    INQUIRY_CREATE = "inquiry_create"


class RateLimitFailureMode(Enum):
    FAIL_CLOSED = auto()
    FAIL_OPEN = auto()


def _validate_action(action: RateLimitAction) -> None:
    if not isinstance(action, RateLimitAction):
        raise IdentityValidationError("Invalid rate limit action")


@dataclass(frozen=True, slots=True)
class RateLimitRule:
    action: RateLimitAction
    max_requests: int
    window_seconds: int
    failure_mode: RateLimitFailureMode

    def __post_init__(self) -> None:
        _validate_action(self.action)
        if type(self.max_requests) is not int or self.max_requests <= 0:
            raise IdentityValidationError("Maximum requests must be a positive integer")
        if type(self.window_seconds) is not int or self.window_seconds <= 0:
            raise IdentityValidationError("Window seconds must be a positive integer")
        if not isinstance(self.failure_mode, RateLimitFailureMode):
            raise IdentityValidationError("Invalid rate limit failure mode")


IDENTITY_RATE_LIMIT_RULES: MappingProxyType[RateLimitAction, RateLimitRule] = (
    MappingProxyType(
        {
            rule.action: rule
            for rule in (
                RateLimitRule(
                    RateLimitAction.IDENTITY_ENTER,
                    30,
                    60,
                    RateLimitFailureMode.FAIL_OPEN,
                ),
                RateLimitRule(
                    RateLimitAction.IDENTITY_REGISTER,
                    5,
                    60,
                    RateLimitFailureMode.FAIL_CLOSED,
                ),
                RateLimitRule(
                    RateLimitAction.IDENTITY_PROFILE_UPDATE,
                    10,
                    60,
                    RateLimitFailureMode.FAIL_CLOSED,
                ),
                RateLimitRule(
                    RateLimitAction.IDENTITY_CONSENT_UPDATE,
                    10,
                    60,
                    RateLimitFailureMode.FAIL_CLOSED,
                ),
                RateLimitRule(
                    RateLimitAction.LISTING_SEARCH,
                    30,
                    60,
                    RateLimitFailureMode.FAIL_CLOSED,
                ),
                RateLimitRule(
                    RateLimitAction.LISTING_RADIUS_SEARCH,
                    5,
                    60,
                    RateLimitFailureMode.FAIL_CLOSED,
                ),
                RateLimitRule(
                    RateLimitAction.LISTING_DETAIL,
                    30,
                    60,
                    RateLimitFailureMode.FAIL_CLOSED,
                ),
                RateLimitRule(
                    RateLimitAction.DIRECT_CONTACT_DISCLOSE,
                    10,
                    60,
                    RateLimitFailureMode.FAIL_CLOSED,
                ),
                RateLimitRule(
                    RateLimitAction.INQUIRY_CREATE,
                    10,
                    3600,
                    RateLimitFailureMode.FAIL_CLOSED,
                ),
                RateLimitRule(
                    RateLimitAction.LISTING_SUBMIT,
                    10,
                    3600,
                    RateLimitFailureMode.FAIL_CLOSED,
                ),
            )
        }
    )
)


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int
    bypassed_due_to_backend_failure: bool = False

    def __post_init__(self) -> None:
        if (
            type(self.allowed) is not bool
            or type(self.bypassed_due_to_backend_failure) is not bool
        ):
            raise IdentityValidationError("Rate limit flags must be booleans")
        if type(self.limit) is not int or self.limit <= 0:
            raise IdentityValidationError("Limit must be a positive integer")
        if type(self.remaining) is not int or not 0 <= self.remaining <= self.limit:
            raise IdentityValidationError("Invalid remaining quota")
        if type(self.retry_after_seconds) is not int:
            raise IdentityValidationError("Retry delay must be an integer")
        if self.allowed:
            if self.retry_after_seconds != 0:
                raise IdentityValidationError("Allowed requests cannot require a retry")
        elif (
            self.remaining
            or self.retry_after_seconds < 1
            or self.bypassed_due_to_backend_failure
        ):
            raise IdentityValidationError("Invalid blocked rate limit decision")


def rate_limit_key(action: RateLimitAction, actor: TrustedTelegramIdentity) -> str:
    _validate_action(action)
    if not isinstance(actor, TrustedTelegramIdentity):
        raise IdentityValidationError("A trusted Telegram identity is required")
    return f"marketplace:rl:{action.value}:{actor.telegram_user_id.value}"


def rule_for_action(
    action: RateLimitAction,
    rules: Mapping[RateLimitAction, RateLimitRule] = IDENTITY_RATE_LIMIT_RULES,
) -> RateLimitRule:
    _validate_action(action)
    if not isinstance(rules, Mapping):
        raise IdentityValidationError("Rate limit rules must be a mapping")
    rule = rules.get(action)
    if not isinstance(rule, RateLimitRule) or rule.action is not action:
        raise IdentityValidationError("No matching rate limit rule")
    return rule
