"""Persist Marketplace registrations and immutable legal records."""

from alembic import op

revision = "0002"
down_revision = "0001"

_USERS = """
CREATE TABLE marketplace.users (
    user_id UUID PRIMARY KEY,
    telegram_user_id BIGINT NOT NULL CHECK (telegram_user_id > 0),
    CONSTRAINT uq_users_telegram_user_id UNIQUE (telegram_user_id),
    telegram_username VARCHAR(64),
    display_name VARCHAR(100) NOT NULL
        CHECK (btrim(display_name) <> '' AND char_length(display_name) <= 100),
    phone VARCHAR(16),
    email VARCHAR(254),
    current_terms_version VARCHAR(64),
    current_terms_accepted_at TIMESTAMPTZ,
    CHECK ((current_terms_version IS NULL) = (current_terms_accepted_at IS NULL)),
    CHECK (current_terms_version IS NULL OR btrim(current_terms_version) <> ''),
    current_privacy_version VARCHAR(64),
    current_privacy_acknowledged_at TIMESTAMPTZ,
    CHECK ((current_privacy_version IS NULL) = (current_privacy_acknowledged_at IS NULL)),
    CHECK (current_privacy_version IS NULL OR btrim(current_privacy_version) <> ''),
    row_version INTEGER NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
)
"""

_EVENTS = """
CREATE TABLE marketplace.user_legal_record_events (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES marketplace.users(user_id),
    record_type VARCHAR(32) NOT NULL
        CHECK (record_type IN ('TERMS_OF_SERVICE', 'PRIVACY_NOTICE')),
    version VARCHAR(64) NOT NULL CHECK (btrim(version) <> ''),
    recorded_at TIMESTAMPTZ NOT NULL
)
"""


def upgrade() -> None:
    op.execute(_USERS)
    op.execute(_EVENTS)
    op.execute(
        "CREATE INDEX ix_user_legal_record_events_user_type_id "
        "ON marketplace.user_legal_record_events (user_id, record_type, id)"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON marketplace.users TO marketplace_app")
    op.execute(
        "GRANT SELECT, INSERT ON marketplace.user_legal_record_events TO marketplace_app"
    )
    op.execute(
        "GRANT USAGE ON SEQUENCE marketplace.user_legal_record_events_id_seq "
        "TO marketplace_app"
    )


def downgrade() -> None:
    op.drop_table("user_legal_record_events", schema="marketplace")
    op.drop_table("users", schema="marketplace")
