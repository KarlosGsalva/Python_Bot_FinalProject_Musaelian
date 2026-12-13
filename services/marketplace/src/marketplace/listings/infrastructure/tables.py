"""SQLAlchemy Core mappings for listing queries. Alembic owns DDL."""

import sqlalchemy as sa

metadata = sa.MetaData(schema="marketplace")
listings = sa.Table(
    "listings",
    metadata,
    sa.Column("listing_id", sa.Uuid, primary_key=True),
    sa.Column("owner_user_id", sa.Uuid, nullable=False),
    sa.Column("status", sa.String(32), nullable=False, server_default="DRAFT"),
    sa.Column("title", sa.String(120), nullable=False),
    sa.Column("description", sa.String(4000)),
    sa.Column("rental_terms", sa.String(2000)),
    sa.Column("category", sa.String(32)),
    sa.Column("price_amount", sa.Numeric(18, 2)),
    sa.Column("price_currency", sa.CHAR(3)),
    sa.Column("price_period_unit", sa.String(16)),
    sa.Column("city_id", sa.Uuid),
    sa.Column("private_latitude", sa.Numeric(8, 6)),
    sa.Column("private_longitude", sa.Numeric(9, 6)),
    sa.Column(
        "contact_mode", sa.String(32), nullable=False, server_default="IN_BOT_ONLY"
    ),
    sa.Column(
        "share_telegram_username", sa.Boolean, nullable=False, server_default=sa.false()
    ),
    sa.Column("share_phone", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("share_email", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("row_version", sa.Integer, nullable=False, server_default="1"),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)
listing_photos = sa.Table(
    "listing_photos",
    metadata,
    sa.Column("listing_id", sa.Uuid, primary_key=True),
    sa.Column("position", sa.SmallInteger, primary_key=True),
    sa.Column("file_id", sa.String(256), nullable=False),
)
