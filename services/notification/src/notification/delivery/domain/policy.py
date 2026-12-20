"""Approved listing moderation delivery bounds."""

from dataclasses import dataclass
from datetime import timedelta

from notification.delivery.domain import values
from notification.delivery.domain.values import NotificationCategory as Category
from notification.delivery.domain.values import require, require_type

_DELAYS = tuple(timedelta(seconds=n) for n in (30, 120, 600, 1800))


@dataclass(frozen=True, slots=True)
class DeliveryRetryPolicy:
    max_total_attempts: int = 5
    max_ambiguous_retries: int = 1
    retry_delays: tuple[timedelta, ...] = _DELAYS
    max_revalidation_deferrals: int = 5
    revalidation_deferral_delays: tuple[timedelta, ...] = (*_DELAYS, timedelta(hours=1))
    expiry_window: timedelta = timedelta(days=1)
    allows_retry_after_acknowledgement: bool = False
    allows_alternative_contact_fallback: bool = False

    def __post_init__(self) -> None:
        values.require_positive_int(self.max_total_attempts)
        require_type(self.max_ambiguous_retries, int)
        require(0 <= self.max_ambiguous_retries < self.max_total_attempts)
        require_type(self.max_revalidation_deferrals, int)
        require(self.max_revalidation_deferrals >= 0)
        retries = self.retry_delays
        deferrals = self.revalidation_deferral_delays
        require_type(retries, tuple)
        require_type(deferrals, tuple)
        require(len(retries) == self.max_total_attempts - 1)
        require(len(deferrals) == self.max_revalidation_deferrals)
        for delay in (*retries, *deferrals, self.expiry_window):
            require_type(delay, timedelta)
            require(delay > timedelta(0))
        require_type(self.allows_retry_after_acknowledgement, bool)
        require_type(self.allows_alternative_contact_fallback, bool)


_MODERATION = DeliveryRetryPolicy()


def policy_for(category: Category) -> DeliveryRetryPolicy:
    require_type(category, Category)
    require(
        category
        in (Category.LISTING_MODERATION_APPROVED, Category.LISTING_MODERATION_REJECTED)
    )
    return _MODERATION
