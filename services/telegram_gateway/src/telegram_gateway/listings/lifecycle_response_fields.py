"""Structural and consistency checks for Marketplace listing response fields."""

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import partial, wraps

from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import lifecycle_contract as dto
from telegram_gateway.listings import moderation_responses as mod

Status = mod.GatewayListingStatus
State = mod.GatewayModerationListingState
Price = draft.GatewayPrice
Contact = draft.GatewayContactPreferences
Submission = mod.GatewayModerationSubmission
Content = dto.GatewayEditableListing | mod.GatewaySubmittedContent
is_uuid = dto.is_canonical_uuid
shape = mod.has_valid_response_fields


def reject_malformed[**P](check: Callable[P, bool]) -> Callable[P, bool]:
    @wraps(check)
    def validate(*args: P.args, **kwargs: P.kwargs) -> bool:
        try:
            return check(*args, **kwargs)
        except AttributeError, TypeError, ValueError, InvalidOperation:
            return False

    return validate


is_text_tuple = partial(shape, expected=tuple[str, ...])


def is_nonblank_text(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def _location(value: object) -> bool:
    city_id = getattr(value, "city_id", None)
    return shape(value, draft.GatewayDraftLocation) and is_uuid(city_id)


@reject_malformed
def is_valid_marketplace_price(price: object) -> bool:
    if type(price) is not Price or not shape(price, Price):
        return False
    amount = Decimal(price.amount)
    exponent = amount.as_tuple().exponent
    within_scale = isinstance(exponent, int) and exponent >= -2
    return within_scale and Decimal("0.00") <= amount <= Decimal("9999999999999999.99")


@reject_malformed
def is_valid_marketplace_contact_preferences(prefs: object) -> bool:
    if type(prefs) is not Contact or not shape(prefs, Contact):
        return False
    direct = prefs.share_telegram_username or prefs.share_phone or prefs.share_email
    return direct is (prefs.mode is draft.GatewayContactMode.IN_BOT_AND_DIRECT)


def has_consistent_listing_state(listing: State) -> bool:
    approved = listing.status is Status.APPROVED
    pending = listing.status is Status.PENDING_MODERATION
    version, submission = listing.approved_content_version, listing.active_submission_id
    active, restricted = listing.is_active, listing.is_restricted
    return (
        shape(listing.status, Status)
        and all(map(is_uuid, (listing.listing_id, listing.owner_user_id)))
        and shape(listing.content_version, int)
        and (version is None or shape(version, int))
        and (submission is None or is_uuid(submission))
        and shape(listing.updated_at, datetime)
        and type(active) is type(restricted) is bool
        and version == (listing.content_version if approved else None)
        and (submission is not None) is pending
        and (approved or not active)
        and listing.is_public_eligible is (active and not restricted)
    )


@reject_malformed
def is_valid_listing_state(listing: object) -> bool:
    return type(listing) is State and has_consistent_listing_state(listing)


is_category = partial(shape, expected=draft.GatewayListingCategory)
_SUBMISSION_CHECKS = {
    "description": is_nonblank_text,
    "rental_terms": is_nonblank_text,
    "category": is_category,
    "price": is_valid_marketplace_price,
    "location": _location,
}
KNOWN_SUBMISSION_FIELDS = tuple(_SUBMISSION_CHECKS)


def _valid_content(content: Content, *, allow_missing: bool) -> bool:
    return (
        is_nonblank_text(content.title)
        and all(
            ((value := getattr(content, name)) is None and allow_missing)
            or check(value)
            for name, check in _SUBMISSION_CHECKS.items()
        )
        and is_valid_marketplace_contact_preferences(content.contact_preferences)
        and is_text_tuple(content.photos)
    )


@reject_malformed
def is_valid_editable_listing(listing: object) -> bool:
    if type(listing) is not dto.GatewayEditableListing:
        return False
    missing = listing.missing_submission_fields
    expected = {name for name in _SUBMISSION_CHECKS if getattr(listing, name) is None}
    return (
        has_consistent_listing_state(listing)
        and shape(listing.created_at, datetime)
        and listing.created_at <= listing.updated_at
        and _valid_content(listing, allow_missing=True)
        and is_text_tuple(missing)
        and set(missing) == expected
        and len(missing) == len(expected)
        and listing.is_ready_for_submission is (not missing)
    )


@reject_malformed
def is_withdrawn(submission: object) -> bool:
    if type(submission) is not Submission:
        return False
    ids = (submission.submission_id, submission.listing_id, submission.owner_user_id)
    return (
        submission.status is mod.GatewayModerationSubmissionStatus.WITHDRAWN
        and submission.is_public is False
        and all(map(is_uuid, ids))
        and shape(submission, Submission)
        and _valid_content(submission.content, allow_missing=False)
    )
