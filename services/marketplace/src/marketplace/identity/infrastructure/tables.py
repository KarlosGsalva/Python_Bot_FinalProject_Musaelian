"""SQLAlchemy Core mappings for identity queries. Alembic owns DDL."""

import sqlalchemy as sa

metadata = sa.MetaData(schema="marketplace")
users = sa.Table(
    "users",
    metadata,
    sa.Column("user_id", sa.Uuid, primary_key=True),
    sa.Column("telegram_user_id", sa.BigInteger, nullable=False),
    sa.Column("telegram_username", sa.String(64)),
    sa.Column("display_name", sa.String(100), nullable=False),
    sa.Column("phone", sa.String(16)),
    sa.Column("email", sa.String(254)),
    sa.Column("current_terms_version", sa.String(64)),
    sa.Column("current_terms_accepted_at", sa.DateTime(timezone=True)),
    sa.Column("current_privacy_version", sa.String(64)),
    sa.Column("current_privacy_acknowledged_at", sa.DateTime(timezone=True)),
    sa.Column("row_version", sa.Integer, nullable=False, server_default="1"),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)
events = sa.Table(
    "user_legal_record_events",
    metadata,
    sa.Column("id", sa.BigInteger, primary_key=True),
    sa.Column("user_id", sa.Uuid, nullable=False),
    sa.Column("record_type", sa.String(32), nullable=False),
    sa.Column("version", sa.String(64), nullable=False),
    sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
)
disclosure_events = sa.Table(
    "direct_contact_disclosure_events",
    metadata,
    sa.Column("id", sa.BigInteger, primary_key=True),
    sa.Column("user_id", sa.Uuid, nullable=False),
    sa.Column("action", sa.String(16), nullable=False),
    sa.Column("version", sa.String(64), nullable=False),
    sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
)
