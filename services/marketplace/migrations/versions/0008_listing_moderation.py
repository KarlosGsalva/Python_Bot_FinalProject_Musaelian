"""Persist listing moderation state, immutable submissions and audit history."""

from alembic import op

revision = "0008"
down_revision = "0007"

_LISTING_STATE = """
ALTER TABLE marketplace.listings
    DROP CONSTRAINT listings_status_check,
    ADD CONSTRAINT ck_listings_status
        CHECK (status IN ('DRAFT', 'PENDING_MODERATION', 'APPROVED', 'REJECTED')),
    ADD COLUMN content_version INTEGER NOT NULL DEFAULT 1
        CONSTRAINT ck_listings_content_version CHECK (content_version >= 1),
    ADD COLUMN approved_content_version INTEGER,
    ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN is_restricted BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN active_submission_id UUID,
    ADD CONSTRAINT ck_listings_approval_state CHECK (
        (status = 'APPROVED' AND approved_content_version IS NOT NULL
            AND approved_content_version = content_version)
        OR (status <> 'APPROVED' AND approved_content_version IS NULL)
    ),
    ADD CONSTRAINT ck_listings_active_requires_approved
        CHECK (NOT is_active OR status = 'APPROVED'),
    ADD CONSTRAINT ck_listings_pending_submission CHECK (
        (status = 'PENDING_MODERATION' AND active_submission_id IS NOT NULL)
        OR (status <> 'PENDING_MODERATION' AND active_submission_id IS NULL)
    )
"""

_SUBMISSIONS = """
CREATE TABLE marketplace.listing_submissions (
    submission_id UUID PRIMARY KEY,
    listing_id UUID NOT NULL,
    owner_user_id UUID NOT NULL REFERENCES marketplace.users(user_id),
    content_version INTEGER NOT NULL
        CONSTRAINT ck_listing_submissions_content_version CHECK (content_version >= 1),
    status VARCHAR(16) NOT NULL CONSTRAINT ck_listing_submissions_status
        CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'WITHDRAWN')),
    content_snapshot JSONB NOT NULL CONSTRAINT ck_listing_submissions_content_object
        CHECK (jsonb_typeof(content_snapshot) = 'object'),
    submitted_at TIMESTAMPTZ NOT NULL,
    row_version INTEGER NOT NULL DEFAULT 1
        CONSTRAINT ck_listing_submissions_row_version CHECK (row_version >= 1)
)
"""

_DECISIONS = """
CREATE TABLE marketplace.listing_moderation_decisions (
    decision_id UUID PRIMARY KEY,
    submission_id UUID NOT NULL UNIQUE
        REFERENCES marketplace.listing_submissions(submission_id),
    listing_id UUID NOT NULL,
    content_version INTEGER NOT NULL
        CONSTRAINT ck_listing_moderation_decisions_content_version
        CHECK (content_version >= 1),
    moderator_user_id UUID NOT NULL REFERENCES marketplace.users(user_id),
    outcome VARCHAR(16) NOT NULL CONSTRAINT ck_listing_moderation_decisions_outcome
        CHECK (outcome IN ('APPROVED', 'REJECTED')),
    reason_code VARCHAR(32),
    reason_text VARCHAR(500),
    internal_note VARCHAR(1000),
    decided_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT ck_listing_moderation_decisions_reason CHECK (
        (outcome = 'APPROVED' AND reason_code IS NULL AND reason_text IS NULL)
        OR (outcome = 'REJECTED' AND reason_code IS NOT NULL AND reason_code IN (
            'INCOMPLETE_OR_UNCLEAR', 'PROHIBITED_ITEM', 'MISLEADING_OR_DUPLICATE',
            'INVALID_PRICE_OR_LOCATION', 'POLICY_VIOLATION', 'OTHER'
        ) AND reason_text IS NOT NULL AND char_length(btrim(reason_text)) BETWEEN 3 AND 500)
    ),
    CONSTRAINT ck_listing_moderation_decisions_internal_note CHECK (
        internal_note IS NULL OR char_length(btrim(internal_note)) BETWEEN 1 AND 1000
    )
)
"""

_AUDIT_RECORDS = """
CREATE TABLE marketplace.listing_admin_audit_records (
    audit_id UUID PRIMARY KEY,
    listing_id UUID NOT NULL,
    actor_user_id UUID NOT NULL REFERENCES marketplace.users(user_id),
    action VARCHAR(32) NOT NULL CONSTRAINT ck_listing_admin_audit_records_action
        CHECK (action IN ('ADMIN_UNPUBLISHED', 'RESTRICTION_APPLIED', 'RESTRICTION_LIFTED')),
    reason VARCHAR(500) NOT NULL CONSTRAINT ck_listing_admin_audit_records_reason
        CHECK (char_length(btrim(reason)) BETWEEN 1 AND 500),
    recorded_at TIMESTAMPTZ NOT NULL
)
"""


def _create_history_indexes() -> None:
    op.execute(
        "CREATE UNIQUE INDEX uq_listing_one_pending_submission "
        "ON marketplace.listing_submissions (listing_id) WHERE status = 'PENDING'"
    )
    op.execute(
        "CREATE INDEX ix_listing_submissions_pending_fifo ON "
        "marketplace.listing_submissions (submitted_at ASC, submission_id ASC) "
        "WHERE status = 'PENDING'"
    )
    op.execute(
        "CREATE INDEX ix_listing_moderation_decisions_listing_decided ON "
        "marketplace.listing_moderation_decisions (listing_id, decided_at, decision_id)"
    )
    op.execute(
        "CREATE INDEX ix_listing_moderation_decisions_moderator_decided ON "
        "marketplace.listing_moderation_decisions (moderator_user_id, decided_at)"
    )
    op.execute(
        "CREATE INDEX ix_listing_admin_audit_records_listing_recorded ON "
        "marketplace.listing_admin_audit_records (listing_id, recorded_at, audit_id)"
    )


def upgrade() -> None:
    op.execute(_LISTING_STATE)
    op.execute(
        "CREATE INDEX ix_listings_public_eligible ON "
        "marketplace.listings (city_id, category, updated_at DESC, listing_id) "
        "WHERE status = 'APPROVED' AND is_active = TRUE "
        "AND approved_content_version = content_version AND is_restricted = FALSE"
    )
    op.execute(_SUBMISSIONS)
    op.execute(_DECISIONS)
    op.execute(_AUDIT_RECORDS)
    _create_history_indexes()
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (status, row_version) "
        "ON marketplace.listing_submissions TO marketplace_app"
    )
    op.execute(
        "GRANT SELECT, INSERT ON marketplace.listing_moderation_decisions, "
        "marketplace.listing_admin_audit_records TO marketplace_app"
    )


def downgrade() -> None:
    op.execute("DROP TABLE marketplace.listing_admin_audit_records")
    op.execute("DROP TABLE marketplace.listing_moderation_decisions")
    op.execute("DROP TABLE marketplace.listing_submissions")
    op.execute("DROP INDEX marketplace.ix_listings_public_eligible")
    op.execute("""
        ALTER TABLE marketplace.listings
            DROP CONSTRAINT ck_listings_status,
            DROP CONSTRAINT ck_listings_approval_state,
            DROP CONSTRAINT ck_listings_active_requires_approved,
            DROP CONSTRAINT ck_listings_pending_submission,
            DROP COLUMN content_version,
            DROP COLUMN approved_content_version,
            DROP COLUMN is_active,
            DROP COLUMN is_restricted,
            DROP COLUMN active_submission_id
        """)
    # Keep listing content in the only state revision 0007 supports.
    op.execute(
        "UPDATE marketplace.listings SET status = 'DRAFT' WHERE status <> 'DRAFT'"
    )
    op.execute(
        "ALTER TABLE marketplace.listings ADD CONSTRAINT listings_status_check "
        "CHECK (status IN ('DRAFT'))"
    )
