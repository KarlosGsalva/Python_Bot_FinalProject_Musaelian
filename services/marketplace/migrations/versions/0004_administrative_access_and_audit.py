"""Persist current administrative grants and append-only permission audits."""

from alembic import op

revision = "0004"
down_revision = "0003"

_ACCESS = """
CREATE TABLE marketplace.administrative_access (
    user_id UUID PRIMARY KEY REFERENCES marketplace.users(user_id),
    is_super_moderator BOOLEAN NOT NULL DEFAULT FALSE,
    row_version INTEGER NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL
)
"""

_PERMISSIONS = """
CREATE TABLE marketplace.administrative_access_permissions (
    user_id UUID NOT NULL REFERENCES marketplace.administrative_access(user_id),
    permission VARCHAR(64) NOT NULL CHECK (permission IN (
        'MODERATE_LISTINGS', 'MODERATE_REVIEWS', 'RESOLVE_DISPUTES',
        'HANDLE_SAFETY_REPORTS', 'ACCESS_PRIVATE_BOT_FEEDBACK',
        'PERFORM_DISPUTE_FALLBACK', 'MANAGE_MODERATORS'
    )),
    PRIMARY KEY (user_id, permission)
)
"""

_AUDIT = """
CREATE TABLE marketplace.permission_audit_records (
    id BIGSERIAL PRIMARY KEY,
    actor_user_id UUID NOT NULL REFERENCES marketplace.users(user_id),
    target_user_id UUID NOT NULL REFERENCES marketplace.users(user_id),
    action VARCHAR(16) NOT NULL CHECK (action IN ('GRANT', 'REVOKE')),
    permissions TEXT[] NOT NULL CHECK (cardinality(permissions) > 0),
    reason VARCHAR(500) NOT NULL CHECK (btrim(reason) <> ''),
    recorded_at TIMESTAMPTZ NOT NULL
)
"""


def upgrade() -> None:
    op.execute(_ACCESS)
    op.execute(
        "CREATE UNIQUE INDEX uq_single_super_moderator "
        "ON marketplace.administrative_access (is_super_moderator) "
        "WHERE is_super_moderator = TRUE"
    )
    op.execute(_PERMISSIONS)
    op.execute(_AUDIT)
    for participant in ("target", "actor"):
        op.create_index(
            f"ix_permission_audit_records_{participant}_id",
            "permission_audit_records",
            [f"{participant}_user_id", "id"],
            schema="marketplace",
        )
    for table, privileges in (
        ("administrative_access", "SELECT, INSERT, UPDATE"),
        ("administrative_access_permissions", "SELECT, INSERT, DELETE"),
        ("permission_audit_records", "SELECT, INSERT"),
    ):
        op.execute(f"GRANT {privileges} ON marketplace.{table} TO marketplace_app")
    op.execute(
        "GRANT USAGE ON SEQUENCE marketplace.permission_audit_records_id_seq "
        "TO marketplace_app"
    )


def downgrade() -> None:
    op.drop_table("permission_audit_records", schema="marketplace")
    op.drop_table("administrative_access_permissions", schema="marketplace")
    op.drop_table("administrative_access", schema="marketplace")
