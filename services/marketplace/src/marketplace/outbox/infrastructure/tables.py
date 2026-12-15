"""SQLAlchemy Core mapping for outbox queries. Alembic owns DDL."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

MARKETPLACE_METADATA = sa.MetaData(schema="marketplace")
outbox_events = sa.Table(
    "outbox_events",
    MARKETPLACE_METADATA,
    sa.Column("event_id", sa.Uuid, primary_key=True),
    sa.Column("event_type", sa.String(64), nullable=False),
    sa.Column("aggregate_type", sa.String(32), nullable=False),
    sa.Column("aggregate_id", sa.Uuid, nullable=False),
    sa.Column("routing_key", sa.String(64), nullable=False),
    sa.Column("payload", JSONB, nullable=False),
    sa.Column("correlation_id", sa.String(64)),
    sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
    sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("published_at", sa.DateTime(timezone=True)),
    sa.Column("publish_attempts", sa.Integer, nullable=False, server_default="0"),
    sa.Column("locked_by", sa.String(64)),
    sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
    sa.Column("last_error_code", sa.String(64)),
)
