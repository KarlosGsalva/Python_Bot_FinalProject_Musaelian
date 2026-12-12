"""Record immutable direct contact disclosure grants and withdrawals."""

from alembic import op

revision = "0003"
down_revision = "0002"

_EVENTS = """
CREATE TABLE marketplace.direct_contact_disclosure_events (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES marketplace.users(user_id),
    action VARCHAR(16) NOT NULL CHECK (action IN ('GRANTED', 'WITHDRAWN')),
    version VARCHAR(64) NOT NULL CHECK (btrim(version) <> ''),
    recorded_at TIMESTAMPTZ NOT NULL
)
"""


def upgrade() -> None:
    op.execute(_EVENTS)
    op.execute(
        "CREATE INDEX ix_direct_contact_disclosure_events_user_id "
        "ON marketplace.direct_contact_disclosure_events (user_id, id)"
    )
    op.execute(
        "GRANT SELECT, INSERT ON marketplace.direct_contact_disclosure_events "
        "TO marketplace_app"
    )
    op.execute(
        "GRANT USAGE ON SEQUENCE marketplace.direct_contact_disclosure_events_id_seq "
        "TO marketplace_app"
    )


def downgrade() -> None:
    op.drop_table("direct_contact_disclosure_events", schema="marketplace")
