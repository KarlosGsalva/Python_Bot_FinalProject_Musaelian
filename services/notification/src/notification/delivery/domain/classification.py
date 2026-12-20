"""Controlled observations at the two external boundaries."""

from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, auto

from notification.delivery.domain.values import DeliveryOutcome as Outcome
from notification.delivery.domain.values import require, require_type


class TelegramFailure(Enum):
    CONNECT_BEFORE_SEND = auto()  # Includes DNS and TLS failures.
    RATE_LIMITED = auto()
    REJECTED_5XX = auto()
    BOT_AUTH_FAILED = auto()  # 401
    UNCERTAIN_5XX = auto()  # Includes 504 without proof of rejection.
    TIMEOUT_AFTER_SEND = auto()
    RESET_AFTER_SEND = auto()
    UNREADABLE_RESPONSE = auto()
    INTERRUPTED = auto()
    BOT_BLOCKED = auto()
    CHAT_UNAVAILABLE = auto()
    BAD_REQUEST = auto()

    def classify(self, retry_after: timedelta | None = None) -> Failure:
        return Failure(self, retry_after)


class RevalidationFailure(Enum):
    TIMEOUT = auto()
    CONNECT_FAILED = auto()
    HTTP_5XX = auto()
    RATE_LIMITED = auto()
    INVALID_RESPONSE = auto()
    SERVICE_AUTH_FAILED = auto()  # 401 or 403

    def classify(self, retry_after: timedelta | None = None) -> Failure:
        return Failure(self, retry_after)


@dataclass(frozen=True, slots=True)
class Failure:
    evidence: TelegramFailure | RevalidationFailure
    retry_after: timedelta | None = None

    def __post_init__(self) -> None:
        require(type(self.evidence) in (TelegramFailure, RevalidationFailure))
        if self.retry_after is not None:
            require(
                self.evidence
                in (TelegramFailure.RATE_LIMITED, RevalidationFailure.RATE_LIMITED)
            )
            require_type(self.retry_after, timedelta)
            require(self.retry_after >= timedelta(0))

    @property
    def code(self) -> str:
        prefix = "TELEGRAM" if self.outcome else "REVALIDATION"
        return f"{prefix}_{self.evidence.name}"

    @property
    def requires_operational_escalation(self) -> bool:
        return self.evidence in (
            TelegramFailure.BOT_AUTH_FAILED,
            RevalidationFailure.SERVICE_AUTH_FAILED,
        )

    @property
    def outcome(self) -> Outcome | None:
        if isinstance(self.evidence, RevalidationFailure):
            return None
        if self.evidence in (
            TelegramFailure.BOT_BLOCKED,
            TelegramFailure.CHAT_UNAVAILABLE,
            TelegramFailure.BAD_REQUEST,
        ):
            return Outcome.TERMINAL_FAILURE
        if self.evidence in (
            TelegramFailure.CONNECT_BEFORE_SEND,
            TelegramFailure.RATE_LIMITED,
            TelegramFailure.REJECTED_5XX,
            TelegramFailure.BOT_AUTH_FAILED,
        ):
            return Outcome.RECOVERABLE_FAILURE
        return Outcome.UNKNOWN


_CANONICAL_OUTCOMES = {
    failure.code: failure.outcome
    for failure in (
        kind.classify() for kind in (*TelegramFailure, *RevalidationFailure)
    )
}


def validate_attempt_code(code: str | None, outcome: Outcome) -> None:
    """Keep generic codes compatible while enforcing known boundary classifications."""
    require(_CANONICAL_OUTCOMES.get(code, outcome) is outcome)
