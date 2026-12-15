"""Persist Marketplace event intent and fence relay claims."""

from alembic import op

revision = "0007"
down_revision = "0006"

_OUTBOX_EVENTS = """
CREATE TABLE marketplace.outbox_events (
    event_id UUID PRIMARY KEY,
    event_type VARCHAR(64) NOT NULL,
    aggregate_type VARCHAR(32) NOT NULL,
    aggregate_id UUID NOT NULL,
    routing_key VARCHAR(64) NOT NULL,
    payload JSONB NOT NULL,
    correlation_id VARCHAR(64),
    status VARCHAR(16) NOT NULL DEFAULT 'PENDING',
    occurred_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    next_attempt_at TIMESTAMPTZ NOT NULL,
    published_at TIMESTAMPTZ,
    publish_attempts INTEGER NOT NULL DEFAULT 0,
    locked_by VARCHAR(64),
    lease_expires_at TIMESTAMPTZ,
    last_error_code VARCHAR(64),
    CONSTRAINT ck_outbox_event_type_nonblank CHECK (btrim(event_type) <> ''),
    CONSTRAINT ck_outbox_aggregate_type_nonblank CHECK (btrim(aggregate_type) <> ''),
    CONSTRAINT ck_outbox_routing_key_nonblank CHECK (btrim(routing_key) <> ''),
    CONSTRAINT ck_outbox_payload_object CHECK (jsonb_typeof(payload) = 'object'),
    CONSTRAINT ck_outbox_status CHECK (status IN ('PENDING', 'PUBLISHED')),
    CONSTRAINT ck_outbox_publish_attempts CHECK (publish_attempts >= 0),
    CONSTRAINT ck_outbox_status_fields CHECK (
        (status = 'PENDING' AND published_at IS NULL)
        OR (status = 'PUBLISHED' AND published_at IS NOT NULL AND publish_attempts >= 1
            AND locked_by IS NULL AND lease_expires_at IS NULL)
    ),
    CONSTRAINT ck_outbox_lease_pair CHECK (
        (locked_by IS NULL AND lease_expires_at IS NULL)
        OR (locked_by IS NOT NULL AND btrim(locked_by) <> ''
            AND lease_expires_at IS NOT NULL AND publish_attempts >= 1)
    ),
    CONSTRAINT ck_outbox_correlation_id CHECK (
        correlation_id IS NULL OR correlation_id ~ '^[A-Za-z0-9._-]{1,64}$'
    ),
    CONSTRAINT ck_outbox_last_error_code CHECK (
        last_error_code IS NULL OR btrim(last_error_code) <> ''
    )
)
"""


def upgrade() -> None:
    op.execute(_OUTBOX_EVENTS)
    op.execute(
        "CREATE INDEX ix_outbox_pending_claim "
        "ON marketplace.outbox_events (next_attempt_at ASC, event_id ASC) "
        "WHERE status = 'PENDING'"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE ON marketplace.outbox_events TO marketplace_app"
    )


def downgrade() -> None:
    op.drop_table("outbox_events", schema="marketplace")
