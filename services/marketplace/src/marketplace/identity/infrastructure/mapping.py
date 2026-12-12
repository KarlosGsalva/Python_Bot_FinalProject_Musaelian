"""Translate identity snapshots and append-only changes to and from database rows."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from sqlalchemy import RowMapping

from marketplace.identity.domain import legal, values
from marketplace.identity.domain.user import RegisteredUser


def _records[Record](
    rows: Sequence[RowMapping],
    record_type: str,
    make: Callable[[str, datetime], Record],
    version: str | None,
    timestamp: datetime | None,
) -> tuple[Record | None, tuple[Record, ...]]:
    current = (
        make(version, timestamp.astimezone(UTC)) if version and timestamp else None
    )
    history = tuple(
        make(row["version"], row["recorded_at"].astimezone(UTC))
        for row in rows
        if row["record_type"] == record_type
    )
    if history and history[-1] == current:
        history = history[:-1]
    return current, history


def _disclosures(
    rows: Sequence[RowMapping],
) -> tuple[legal.DirectContactDisclosureRecord, ...]:
    return tuple(
        legal.DirectContactDisclosureRecord(
            legal.DirectContactDisclosureAction[row["action"]],
            row["version"],
            row["recorded_at"].astimezone(UTC),
        )
        for row in rows
        if row["action"] is not None
    )


def restore(rows: Sequence[RowMapping]) -> RegisteredUser:
    row = rows[0]
    terms, past_terms = _records(
        rows,
        "TERMS_OF_SERVICE",
        legal.TermsOfServiceAcceptance,
        row["current_terms_version"],
        row["current_terms_accepted_at"],
    )
    privacy, past_privacy = _records(
        rows,
        "PRIVACY_NOTICE",
        legal.PrivacyNoticeAcknowledgment,
        row["current_privacy_version"],
        row["current_privacy_acknowledged_at"],
    )
    return RegisteredUser(
        user_id=values.UserId(row["user_id"]),
        telegram_identity=values.TrustedTelegramIdentity(
            values.TelegramUserId(row["telegram_user_id"]), row["telegram_username"]
        ),
        display_name=row["display_name"],
        phone=row["phone"],
        email=row["email"],
        terms_acceptance=terms,
        privacy_notice_acknowledgment=privacy,
        past_terms_acceptances=past_terms,
        past_privacy_notice_acknowledgments=past_privacy,
        direct_contact_disclosure_history=_disclosures(rows),
    )


def user_fields(user: RegisteredUser, now: datetime) -> dict[str, object]:
    terms = user.terms_acceptance
    privacy = user.privacy_notice_acknowledgment
    return {
        "telegram_username": user.telegram_identity.telegram_username,
        "display_name": user.display_name,
        "phone": user.phone,
        "email": user.email,
        "current_terms_version": terms.version if terms else None,
        "current_terms_accepted_at": terms.accepted_at if terms else None,
        "current_privacy_version": privacy.version if privacy else None,
        "current_privacy_acknowledged_at": privacy.acknowledged_at if privacy else None,
        "updated_at": now,
    }


def legal_rows(
    user: RegisteredUser, previous: RegisteredUser | None
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    terms = user.terms_acceptance
    if terms and (previous is None or terms != previous.terms_acceptance):
        rows.append(
            {
                "record_type": "TERMS_OF_SERVICE",
                "version": terms.version,
                "recorded_at": terms.accepted_at,
            }
        )
    privacy = user.privacy_notice_acknowledgment
    if privacy and (
        previous is None or privacy != previous.privacy_notice_acknowledgment
    ):
        rows.append(
            {
                "record_type": "PRIVACY_NOTICE",
                "version": privacy.version,
                "recorded_at": privacy.acknowledged_at,
            }
        )
    return rows


def disclosure_rows(
    user: RegisteredUser, previous: RegisteredUser | None
) -> list[dict[str, object]]:
    history = user.direct_contact_disclosure_history
    prefix = previous.direct_contact_disclosure_history if previous else ()
    if history[: len(prefix)] != prefix:
        raise values.IdentityValidationError("Disclosure history is append-only")
    return [
        {
            "action": record.action.name,
            "version": record.version,
            "recorded_at": record.recorded_at,
        }
        for record in history[len(prefix) :]
    ]
