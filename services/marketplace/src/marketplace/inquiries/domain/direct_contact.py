"""Permitted direct-contact disclosure value objects and policy (INQ-001/002)."""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import NoReturn
from uuid import UUID

from marketplace.identity.domain import values as idv
from marketplace.identity.domain.legal import normalize_policy_version
from marketplace.identity.domain.permissions import is_resource_owner
from marketplace.identity.domain.user import RegisteredUser
from marketplace.listings.domain import values as lstv
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import evaluate_public_eligibility
from marketplace.listings.domain.submission import ModerationListing


class InquiryValidationError(ValueError):
    """An inquiry or direct-contact disclosure value or invariant is invalid."""


class SelfDirectContactDisclosureError(RuntimeError):
    """A listing owner cannot request third-party direct-contact disclosure."""


def _fail(message: str) -> NoReturn:
    try:
        raise InquiryValidationError(message) from None
    except InquiryValidationError as caught:
        caught.__context__ = None
        raise


def validate_disclosure_consent_version(version: str) -> str:
    """Validate disclosure consent version under the Identity policy contract."""
    if type(version) is not str:
        _fail("Disclosure consent version must be a string")
    try:
        return normalize_policy_version(version)
    except idv.IdentityValidationError:
        _fail("Disclosure consent version must not be blank")


def validate_exact_telegram_user_id(tid: idv.TelegramUserId) -> idv.TelegramUserId:
    if type(tid) is not idv.TelegramUserId or type(tid.value) is not int:
        _fail("A validated Telegram user ID is required")
    if tid.value <= 0:
        _fail("A validated Telegram user ID is required")
    return tid


def _require_canonical(
    value: str, normalize: Callable[[str], str | None], label: str
) -> str:
    if type(value) is not str:
        _fail(f"{label} must be a string")
    try:
        canonical = normalize(value)
    except idv.IdentityValidationError:
        _fail(f"Invalid {label}")
    if canonical != value:
        _fail(f"{label} must already be canonical")
    return value


def _validate_username(username: str, tid: idv.TelegramUserId) -> str:
    validate_exact_telegram_user_id(tid)
    if type(username) is not str or not username:
        _fail("Telegram username must be a non-empty string")
    try:
        canonical = idv.TrustedTelegramIdentity(tid, username).telegram_username
    except idv.IdentityValidationError:
        _fail("Invalid Telegram username")
    if canonical != username:
        _fail("Telegram username must already be canonical")
    return username


@dataclass(frozen=True, slots=True, repr=False)
class DisclosedTelegramContact:
    """Canonical Telegram username contact; parse-mode escaping belongs to Gateway."""

    username: str
    handle: str
    url: str

    def __post_init__(self) -> None:
        _validate_username(self.username, idv.TelegramUserId(1))
        if type(self.handle) is not str or self.handle != f"@{self.username}":
            _fail("Telegram handle must match @<username>")
        if type(self.url) is not str or self.url != f"https://t.me/{self.username}":
            _fail("Telegram URL must match https://t.me/<username>")

    @classmethod
    def from_username(
        cls, username: str, *, telegram_user_id: idv.TelegramUserId | None = None
    ) -> DisclosedTelegramContact:
        tid = idv.TelegramUserId(1) if telegram_user_id is None else telegram_user_id
        canonical = _validate_username(username, tid)
        return cls(canonical, f"@{canonical}", f"https://t.me/{canonical}")


@dataclass(frozen=True, slots=True, repr=False)
class DisclosedDirectContacts:
    """Non-empty intersection of permitted listing sharing flags and owner profile."""

    telegram: DisclosedTelegramContact | None = None
    phone: str | None = None
    email: str | None = None

    def __post_init__(self) -> None:
        if (
            self.telegram is not None
            and type(self.telegram) is not DisclosedTelegramContact
        ):
            _fail("Telegram contact must be a DisclosedTelegramContact")
        if self.phone is not None:
            _require_canonical(self.phone, idv.normalize_phone, "Phone")
        if self.email is not None:
            _require_canonical(self.email, idv.normalize_email, "Email")
        if self.telegram is None and self.phone is None and self.email is None:
            _fail("At least one disclosed direct contact is required")


class DirectContactDisclosureStatus(Enum):
    DISCLOSED = "DISCLOSED"
    UNAVAILABLE = "UNAVAILABLE"


class InBotInquiryFallback(Enum):
    """Conditional in-bot fallback signal; never asserts INQ-03 inquiry permission."""

    CONDITIONAL_ON_INQUIRY_ELIGIBILITY = "CONDITIONAL_ON_INQUIRY_ELIGIBILITY"
    NOT_OFFERED = "NOT_OFFERED"


_DISCLOSED = DirectContactDisclosureStatus.DISCLOSED
_UNAVAILABLE = DirectContactDisclosureStatus.UNAVAILABLE
_CONDITIONAL = InBotInquiryFallback.CONDITIONAL_ON_INQUIRY_ELIGIBILITY
_NOT_OFFERED = InBotInquiryFallback.NOT_OFFERED


@dataclass(frozen=True, slots=True)
class DirectContactDisclosureResult:
    status: DirectContactDisclosureStatus
    contacts: DisclosedDirectContacts | None = field(default=None, repr=False)
    in_bot_inquiry_fallback: InBotInquiryFallback = _NOT_OFFERED

    def __post_init__(self) -> None:
        if type(self.status) is not DirectContactDisclosureStatus:
            _fail("A valid disclosure status is required")
        if type(self.in_bot_inquiry_fallback) is not InBotInquiryFallback:
            _fail("A valid in-bot inquiry fallback value is required")
        if self.status is _DISCLOSED:
            if type(self.contacts) is not DisclosedDirectContacts:
                _fail("Disclosed result requires validated contacts")
            if self.in_bot_inquiry_fallback is not _CONDITIONAL:
                _fail("Disclosed result requires conditional fallback")
        elif self.contacts is not None:
            _fail("Unavailable result cannot contain contacts")

    @classmethod
    def disclosed(
        cls, contacts: DisclosedDirectContacts
    ) -> DirectContactDisclosureResult:
        return cls(_DISCLOSED, contacts, _CONDITIONAL)

    @classmethod
    def unavailable(
        cls, *, in_bot_inquiry_fallback: InBotInquiryFallback
    ) -> DirectContactDisclosureResult:
        return cls(_UNAVAILABLE, None, in_bot_inquiry_fallback)


UNAVAILABLE_NOT_OFFERED = DirectContactDisclosureResult.unavailable(
    in_bot_inquiry_fallback=_NOT_OFFERED
)
UNAVAILABLE_CONDITIONAL = DirectContactDisclosureResult.unavailable(
    in_bot_inquiry_fallback=_CONDITIONAL
)


def validate_registered_user(user: RegisteredUser) -> RegisteredUser:
    if (
        type(user) is not RegisteredUser
        or type(user.user_id) is not idv.UserId
        or type(user.user_id.value) is not UUID
        or type(user.telegram_identity) is not idv.TrustedTelegramIdentity
    ):
        _fail("A validated registered user is required")
    validate_exact_telegram_user_id(user.telegram_identity.telegram_user_id)
    return user


def validate_moderation_listing(listing: ModerationListing) -> ModerationListing:
    if (
        type(listing) is not ModerationListing
        or type(listing.draft) is not ListingDraft
    ):
        _fail("A validated moderation listing is required")
    draft = listing.draft
    prefs = draft.contact_preferences
    if (
        type(draft.listing_id) is not lstv.ListingId
        or type(draft.listing_id.value) is not UUID
        or type(draft.owner_user_id) is not idv.UserId
        or type(draft.owner_user_id.value) is not UUID
        or type(listing.is_active) is not bool
        or type(listing.is_restricted) is not bool
        or type(prefs) is not lstv.ListingContactPreferences
        or prefs.mode
        not in (
            lstv.ListingContactMode.IN_BOT_ONLY,
            lstv.ListingContactMode.IN_BOT_AND_DIRECT,
        )
    ):
        _fail("A validated moderation listing is required")
    flags = (prefs.share_telegram_username, prefs.share_phone, prefs.share_email)
    if any(type(flag) is not bool for flag in flags) or any(flags) != (
        prefs.mode is lstv.ListingContactMode.IN_BOT_AND_DIRECT
    ):
        _fail("Contact mode and sharing flags must agree")
    return listing


def _intersect_contacts(
    prefs: lstv.ListingContactPreferences, owner: RegisteredUser
) -> DisclosedDirectContacts | None:
    username = owner.telegram_identity.telegram_username
    tg = (
        DisclosedTelegramContact.from_username(
            username, telegram_user_id=owner.telegram_identity.telegram_user_id
        )
        if prefs.share_telegram_username and username is not None
        else None
    )
    phone = (
        _require_canonical(owner.phone, idv.normalize_phone, "Phone")
        if prefs.share_phone and owner.phone is not None
        else None
    )
    email = (
        _require_canonical(owner.email, idv.normalize_email, "Email")
        if prefs.share_email and owner.email is not None
        else None
    )
    if tg is None and phone is None and email is None:
        return None
    return DisclosedDirectContacts(telegram=tg, phone=phone, email=email)


def _disclose_if_permitted(
    prefs: lstv.ListingContactPreferences, owner: RegisteredUser, version: str
) -> DirectContactDisclosureResult:
    if prefs.mode is not lstv.ListingContactMode.IN_BOT_AND_DIRECT:
        return UNAVAILABLE_CONDITIONAL
    try:
        consented = owner.has_current_direct_contact_disclosure(version) is True
    except idv.IdentityValidationError:
        _fail("Invalid owner disclosure consent history")
    contacts = _intersect_contacts(prefs, owner) if consented else None
    if contacts is None:
        return UNAVAILABLE_CONDITIONAL
    return DirectContactDisclosureResult.disclosed(contacts)


def evaluate_direct_contact_disclosure(
    *,
    caller_user_id: idv.UserId,
    caller_telegram_user_id: idv.TelegramUserId,
    listing: ModerationListing,
    owner: RegisteredUser,
    required_disclosure_consent_version: str,
) -> DirectContactDisclosureResult:
    """Revalidate LST-005, self-disclosure, preferences, consent, and profile."""
    if type(caller_user_id) is not idv.UserId or type(caller_user_id.value) is not UUID:
        _fail("A validated user ID is required")
    validate_exact_telegram_user_id(caller_telegram_user_id)
    validate_moderation_listing(listing)
    validate_registered_user(owner)
    version = validate_disclosure_consent_version(required_disclosure_consent_version)
    if owner.user_id != listing.owner_user_id:
        _fail("Owner does not match listing owner")
    same_user = is_resource_owner(caller_user_id, owner.user_id)
    owner_tid = owner.telegram_identity.telegram_user_id.value
    if same_user != (caller_telegram_user_id.value == owner_tid):
        _fail("Contradictory caller and owner identity mapping")
    try:
        eligible = evaluate_public_eligibility(listing.availability()).is_eligible
    except lstv.ListingValidationError:
        _fail("Invalid listing availability state")
    if not eligible:
        return UNAVAILABLE_NOT_OFFERED
    if same_user:
        raise SelfDirectContactDisclosureError(
            "Listing owner cannot request direct contact disclosure"
        )
    return _disclose_if_permitted(listing.draft.contact_preferences, owner, version)
