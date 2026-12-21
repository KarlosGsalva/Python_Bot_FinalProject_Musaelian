"""Fence concurrent delivery workers and index recovery scans."""

from alembic import op

revision = "0003"
down_revision = "0002"

_LEASES = """
ALTER TABLE notification.delivery_jobs
    ADD COLUMN locked_by VARCHAR(64),
    ADD COLUMN lease_expires_at TIMESTAMPTZ,
    ADD COLUMN claim_version BIGINT NOT NULL DEFAULT 0,
    ADD CONSTRAINT ck_delivery_jobs_claim_version CHECK (claim_version >= 0),
    ADD CONSTRAINT ck_delivery_jobs_lease_pair CHECK (
        (locked_by IS NULL AND lease_expires_at IS NULL) OR
        (locked_by IS NOT NULL AND locked_by ~ '^[A-Za-z0-9._-]{1,64}$'
         AND lease_expires_at IS NOT NULL AND claim_version >= 1)
    ),
    ADD CONSTRAINT ck_delivery_jobs_terminal_unleased CHECK (
        status NOT IN ('ACKNOWLEDGED', 'TERMINAL_FAILURE', 'SUPPRESSED')
        OR (locked_by IS NULL AND lease_expires_at IS NULL)
    )
"""


def upgrade() -> None:
    op.execute(_LEASES)
    op.execute("""
        CREATE INDEX ix_delivery_jobs_claimable_due ON notification.delivery_jobs
        (coalesce(next_attempt_at, accepted_at), job_id)
        WHERE status IN ('PENDING', 'RECOVERABLE_FAILURE', 'UNKNOWN')
    """)
    op.execute("""
        CREATE INDEX ix_delivery_jobs_in_progress_recovery ON notification.delivery_jobs
        (coalesce(lease_expires_at, updated_at), job_id)
        WHERE status = 'IN_PROGRESS'
    """)
    op.execute("""
        GRANT UPDATE (locked_by, lease_expires_at, claim_version)
        ON notification.delivery_jobs TO notification_app
    """)


def downgrade() -> None:
    op.execute("DROP INDEX notification.ix_delivery_jobs_in_progress_recovery")
    op.execute("DROP INDEX notification.ix_delivery_jobs_claimable_due")
    op.execute("""
        ALTER TABLE notification.delivery_jobs
            DROP CONSTRAINT ck_delivery_jobs_terminal_unleased,
            DROP CONSTRAINT ck_delivery_jobs_lease_pair,
            DROP CONSTRAINT ck_delivery_jobs_claim_version,
            DROP COLUMN claim_version,
            DROP COLUMN lease_expires_at,
            DROP COLUMN locked_by
    """)
