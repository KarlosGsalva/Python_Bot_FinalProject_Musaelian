"""Add normalized listing search text columns for SRC-003 Unicode parity."""

from unicodedata import normalize

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"

BACKFILL_BATCH_SIZE = 500
_MAX_TITLE, _MAX_DESC = 360, 12000

_ADD_COLUMNS = (
    "ALTER TABLE marketplace.listings "
    "ADD COLUMN normalized_title VARCHAR(360), "
    "ADD COLUMN normalized_description VARCHAR(12000)"
)
_FINALIZE = """
ALTER TABLE marketplace.listings
    ALTER COLUMN normalized_title SET NOT NULL,
    ADD CONSTRAINT ck_listings_normalized_title_nonempty CHECK (
        normalized_title <> '' AND char_length(normalized_title) <= 360
    ),
    ADD CONSTRAINT ck_listings_normalized_description_pair CHECK (
        (description IS NULL AND normalized_description IS NULL)
        OR (
            description IS NOT NULL AND normalized_description IS NOT NULL
            AND normalized_description <> ''
            AND char_length(normalized_description) <= 12000
        )
    )
"""
_DROP_COLUMNS = (
    "ALTER TABLE marketplace.listings "
    "DROP CONSTRAINT ck_listings_normalized_description_pair, "
    "DROP CONSTRAINT ck_listings_normalized_title_nonempty, "
    "DROP COLUMN normalized_description, "
    "DROP COLUMN normalized_title"
)
_FIRST_BATCH = sa.text(
    "SELECT listing_id, title, description FROM marketplace.listings "
    "ORDER BY listing_id ASC LIMIT :limit"
)
_NEXT_BATCH = sa.text(
    "SELECT listing_id, title, description FROM marketplace.listings "
    "WHERE listing_id > :last_id ORDER BY listing_id ASC LIMIT :limit"
)
_UPDATE_ROW = sa.text(
    "UPDATE marketplace.listings "
    "SET normalized_title = :nt, normalized_description = :nd "
    "WHERE listing_id = :lid"
)


def _normalize_keyword_text(text: str) -> str:
    folded = normalize("NFC", text).casefold()
    composed = normalize("NFC", folded).replace("ё", "е")
    return " ".join(composed.split())


def _checked_norm(listing_id: object, column: str, raw: str, limit: int) -> str:
    value = _normalize_keyword_text(raw)
    if not value or len(value) > limit:
        raise RuntimeError(f"Cannot backfill {column} for listing {listing_id}")
    return value


def _backfill_normalized_text() -> None:
    conn = op.get_bind()
    last_id: object | None = None
    while True:
        stmt = _FIRST_BATCH if last_id is None else _NEXT_BATCH
        params = {"limit": BACKFILL_BATCH_SIZE} | (
            {} if last_id is None else {"last_id": last_id}
        )
        rows = conn.execute(stmt, params).fetchall()
        if not rows:
            return
        updates = [
            {
                "lid": lid,
                "nt": _checked_norm(lid, "normalized_title", title, _MAX_TITLE),
                "nd": (
                    _checked_norm(lid, "normalized_description", desc, _MAX_DESC)
                    if desc is not None
                    else None
                ),
            }
            for lid, title, desc in rows
        ]
        conn.execute(_UPDATE_ROW, updates)
        last_id = rows[-1][0]


def upgrade() -> None:
    op.execute(_ADD_COLUMNS)
    _backfill_normalized_text()
    op.execute(_FINALIZE)


def downgrade() -> None:
    op.execute(_DROP_COLUMNS)
