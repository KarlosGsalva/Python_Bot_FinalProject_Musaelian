"""Core DML metadata for Notification revision 0002. Alembic owns DDL."""

import sqlalchemy as sa

NOTIFICATION_METADATA = sa.MetaData(schema="notification")
_TIMESTAMP = sa.DateTime(timezone=True)

delivery_jobs = sa.Table(
    "delivery_jobs",
    NOTIFICATION_METADATA,
    sa.Column("job_id", sa.UUID, primary_key=True),
    sa.Column("source_event_id", sa.UUID, nullable=False, unique=True),
    sa.Column("source_event_type", sa.String(64), nullable=False),
    sa.Column("category", sa.String(64), nullable=False),
    sa.Column("recipient_user_id", sa.UUID, nullable=False),
    sa.Column("target_entity_id", sa.UUID, nullable=False),
    sa.Column("content_version", sa.Integer, nullable=False),
    sa.Column("occurred_at", _TIMESTAMP, nullable=False),
    sa.Column("correlation_id", sa.String(64)),
    sa.Column("accepted_at", _TIMESTAMP, nullable=False),
    sa.Column("status", sa.String(32), nullable=False),
    sa.Column("broker_delivery_acknowledged_at", _TIMESTAMP),
    sa.Column("terminal_reason_code", sa.String(64)),
    sa.Column("suppressed_at", _TIMESTAMP),
    sa.Column("terminated_at", _TIMESTAMP),
    sa.Column("terminal_at", _TIMESTAMP),
    sa.Column("next_attempt_at", _TIMESTAMP),
    sa.Column(
        "consecutive_revalidation_deferrals",
        sa.Integer,
        nullable=False,
        server_default="0",
    ),
    sa.Column("deferral_until", _TIMESTAMP),
    sa.Column("updated_at", _TIMESTAMP, nullable=False),
    sa.Column("row_version", sa.Integer, nullable=False, server_default="1"),
)

delivery_attempts = sa.Table(
    "delivery_attempts",
    NOTIFICATION_METADATA,
    sa.Column("attempt_id", sa.UUID, primary_key=True),
    sa.Column("job_id", sa.ForeignKey(delivery_jobs.c.job_id), nullable=False),
    sa.Column("attempt_number", sa.Integer, nullable=False),
    sa.Column("channel", sa.String(16), nullable=False),
    sa.Column("destination_id", sa.BigInteger, nullable=False),
    sa.Column("started_at", _TIMESTAMP, nullable=False),
    sa.Column("outcome", sa.String(32), nullable=False),
    sa.Column("completed_at", _TIMESTAMP),
    sa.Column("telegram_message_id", sa.BigInteger),
    sa.Column("outcome_code", sa.String(64)),
    sa.Column("retry_after_microseconds", sa.BigInteger),
    sa.UniqueConstraint(
        "job_id", "attempt_number", name="uq_delivery_attempts_job_number"
    ),
)
