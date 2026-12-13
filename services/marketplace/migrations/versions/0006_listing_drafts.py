"""Persist private Marketplace listing drafts and ordered photos."""

from alembic import op

revision = "0006"
down_revision = "0005"

_LISTINGS = """
CREATE TABLE marketplace.listings (
    listing_id UUID PRIMARY KEY,
    owner_user_id UUID NOT NULL REFERENCES marketplace.users(user_id),
    status VARCHAR(32) NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT')),
    title VARCHAR(120) NOT NULL CHECK (char_length(btrim(title)) BETWEEN 3 AND 120),
    description VARCHAR(4000)
        CHECK (description IS NULL OR char_length(btrim(description)) BETWEEN 10 AND 4000),
    rental_terms VARCHAR(2000)
        CHECK (rental_terms IS NULL OR char_length(btrim(rental_terms)) BETWEEN 1 AND 2000),
    category VARCHAR(32) CHECK (category IS NULL OR category IN (
        'TOOLS', 'ELECTRONICS', 'SPORTS_OUTDOOR', 'HOME_APPLIANCES', 'EVENTS_PARTY',
        'KIDS_BABY', 'PHOTO_VIDEO', 'MUSIC_AUDIO', 'TRANSPORT_ACCESSORIES', 'OTHER'
    )),
    price_amount NUMERIC(18, 2) CHECK (price_amount IS NULL OR price_amount >= 0),
    price_currency CHAR(3) CHECK (price_currency IS NULL OR price_currency IN ('RUB', 'USD', 'EUR')),
    price_period_unit VARCHAR(16)
        CHECK (price_period_unit IS NULL OR price_period_unit IN ('HOUR', 'DAY', 'WEEK', 'MONTH')),
    city_id UUID REFERENCES marketplace.city_catalog(city_id),
    private_latitude NUMERIC(8, 6)
        CHECK (private_latitude IS NULL OR private_latitude BETWEEN -90 AND 90),
    private_longitude NUMERIC(9, 6)
        CHECK (private_longitude IS NULL OR private_longitude BETWEEN -180 AND 180),
    contact_mode VARCHAR(32) NOT NULL DEFAULT 'IN_BOT_ONLY'
        CHECK (contact_mode IN ('IN_BOT_ONLY', 'IN_BOT_AND_DIRECT')),
    share_telegram_username BOOLEAN NOT NULL DEFAULT FALSE,
    share_phone BOOLEAN NOT NULL DEFAULT FALSE,
    share_email BOOLEAN NOT NULL DEFAULT FALSE,
    row_version INTEGER NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL CHECK (updated_at >= created_at),
    CHECK (
        (price_amount IS NULL AND price_currency IS NULL AND price_period_unit IS NULL)
        OR (price_amount IS NOT NULL AND price_currency IS NOT NULL AND price_period_unit IS NOT NULL)
    ),
    CHECK (
        (private_latitude IS NULL) = (private_longitude IS NULL)
        AND (private_latitude IS NULL OR city_id IS NOT NULL)
    ),
    CHECK (
        (contact_mode = 'IN_BOT_ONLY' AND NOT share_telegram_username AND NOT share_phone AND NOT share_email)
        OR (contact_mode = 'IN_BOT_AND_DIRECT' AND (share_telegram_username OR share_phone OR share_email))
    )
)
"""

_LISTING_PHOTOS = """
CREATE TABLE marketplace.listing_photos (
    listing_id UUID NOT NULL REFERENCES marketplace.listings(listing_id),
    position SMALLINT NOT NULL CHECK (position BETWEEN 0 AND 9),
    file_id VARCHAR(256) NOT NULL CHECK (char_length(file_id) BETWEEN 1 AND 256),
    PRIMARY KEY (listing_id, position),
    CONSTRAINT uq_listing_photos_listing_file UNIQUE (listing_id, file_id)
)
"""


def upgrade() -> None:
    op.execute(_LISTINGS)
    op.execute(
        "CREATE INDEX ix_listings_owner_created "
        "ON marketplace.listings (owner_user_id, created_at, listing_id)"
    )
    op.execute(_LISTING_PHOTOS)
    op.execute(
        "GRANT SELECT, INSERT, UPDATE ON marketplace.listings TO marketplace_app"
    )
    op.execute(
        "GRANT SELECT, INSERT, DELETE ON marketplace.listing_photos TO marketplace_app"
    )


def downgrade() -> None:
    op.drop_table("listing_photos", schema="marketplace")
    op.drop_table("listings", schema="marketplace")
