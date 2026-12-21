"""Persist forward-only listing moderation delivery."""

from alembic import op

revision = "0002"
down_revision = "0001"

_JOBS = """
CREATE TABLE notification.delivery_jobs (
    job_id UUID PRIMARY KEY,
    source_event_id UUID NOT NULL,
    source_event_type VARCHAR(64) NOT NULL,
    category VARCHAR(64) NOT NULL,
    recipient_user_id UUID NOT NULL,
    target_entity_id UUID NOT NULL,
    content_version INTEGER NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL,
    correlation_id VARCHAR(64),
    accepted_at TIMESTAMPTZ NOT NULL,
    status VARCHAR(32) NOT NULL,
    broker_delivery_acknowledged_at TIMESTAMPTZ,
    terminal_reason_code VARCHAR(64),
    suppressed_at TIMESTAMPTZ,
    terminated_at TIMESTAMPTZ,
    terminal_at TIMESTAMPTZ,
    next_attempt_at TIMESTAMPTZ,
    consecutive_revalidation_deferrals INTEGER NOT NULL DEFAULT 0,
    deferral_until TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL,
    row_version INTEGER NOT NULL DEFAULT 1,
    CONSTRAINT uq_delivery_jobs_source_event_id UNIQUE (source_event_id),
    CONSTRAINT ck_delivery_jobs_category_event CHECK (
        (category = 'LISTING_MODERATION_APPROVED'
         AND source_event_type = 'listing.moderation.approved.v1')
        OR (category = 'LISTING_MODERATION_REJECTED'
            AND source_event_type = 'listing.moderation.rejected.v1')
    ),
    CONSTRAINT ck_delivery_jobs_content_version CHECK (content_version >= 1),
    CONSTRAINT ck_delivery_jobs_correlation_id CHECK (
        correlation_id IS NULL OR correlation_id ~ '^[A-Za-z0-9._-]{1,64}$'
    ),
    CONSTRAINT ck_delivery_jobs_status CHECK (
        status IN ('PENDING', 'IN_PROGRESS', 'ACKNOWLEDGED', 'RECOVERABLE_FAILURE',
                   'UNKNOWN', 'TERMINAL_FAILURE', 'SUPPRESSED')
    ),
    CONSTRAINT ck_delivery_jobs_terminal_reason CHECK (
        (status IN ('TERMINAL_FAILURE', 'SUPPRESSED') AND terminal_reason_code IS NOT NULL
         AND terminal_reason_code ~ '^[A-Za-z0-9._-]{1,64}$')
        OR (status NOT IN ('TERMINAL_FAILURE', 'SUPPRESSED') AND terminal_reason_code IS NULL)
    ),
    CONSTRAINT ck_delivery_jobs_suppressed_at CHECK (
        (status = 'SUPPRESSED' AND suppressed_at IS NOT NULL AND suppressed_at >= accepted_at)
        OR (status <> 'SUPPRESSED' AND suppressed_at IS NULL)
    ),
    CONSTRAINT ck_delivery_jobs_terminated_at CHECK (
        (status = 'TERMINAL_FAILURE' AND terminated_at IS NOT NULL AND terminated_at >= accepted_at)
        OR (status <> 'TERMINAL_FAILURE' AND terminated_at IS NULL)
    ),
    CONSTRAINT ck_delivery_jobs_terminal_at CHECK (
        (status = 'SUPPRESSED' AND terminal_at IS NOT NULL AND terminal_at = suppressed_at)
        OR (status = 'TERMINAL_FAILURE' AND terminal_at IS NOT NULL AND terminal_at = terminated_at)
        OR (status = 'ACKNOWLEDGED' AND terminal_at IS NOT NULL AND terminal_at >= accepted_at)
        OR (status NOT IN ('ACKNOWLEDGED', 'TERMINAL_FAILURE', 'SUPPRESSED') AND terminal_at IS NULL)
    ),
    CONSTRAINT ck_delivery_jobs_deferral_count CHECK (consecutive_revalidation_deferrals >= 0),
    CONSTRAINT ck_delivery_jobs_schedule CHECK (
        (status IN ('PENDING', 'RECOVERABLE_FAILURE', 'UNKNOWN')
         AND (next_attempt_at IS NULL OR next_attempt_at >= accepted_at)
         AND ((consecutive_revalidation_deferrals = 0 AND deferral_until IS NULL)
              OR (consecutive_revalidation_deferrals > 0 AND deferral_until IS NOT NULL
                  AND next_attempt_at IS NOT NULL AND deferral_until >= accepted_at
                  AND next_attempt_at >= deferral_until)))
        OR (status = 'TERMINAL_FAILURE' AND next_attempt_at IS NULL AND deferral_until IS NULL)
        OR (status IN ('IN_PROGRESS', 'ACKNOWLEDGED', 'SUPPRESSED')
            AND consecutive_revalidation_deferrals = 0
            AND next_attempt_at IS NULL AND deferral_until IS NULL)
    ),
    CONSTRAINT ck_delivery_jobs_timestamps CHECK (
        updated_at >= accepted_at
        AND (broker_delivery_acknowledged_at IS NULL
             OR (broker_delivery_acknowledged_at >= accepted_at
                 AND updated_at >= broker_delivery_acknowledged_at))
        AND (suppressed_at IS NULL OR updated_at >= suppressed_at)
        AND (terminated_at IS NULL OR updated_at >= terminated_at)
        AND (terminal_at IS NULL OR updated_at >= terminal_at)
    ),
    CONSTRAINT ck_delivery_jobs_row_version CHECK (row_version >= 1)
)
"""

_ATTEMPTS = """
CREATE TABLE notification.delivery_attempts (
    attempt_id UUID PRIMARY KEY,
    job_id UUID NOT NULL REFERENCES notification.delivery_jobs(job_id),
    attempt_number INTEGER NOT NULL,
    channel VARCHAR(16) NOT NULL,
    destination_id BIGINT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    outcome VARCHAR(32) NOT NULL,
    completed_at TIMESTAMPTZ,
    telegram_message_id BIGINT,
    outcome_code VARCHAR(64),
    retry_after_microseconds BIGINT,
    CONSTRAINT uq_delivery_attempts_job_number UNIQUE (job_id, attempt_number),
    CONSTRAINT ck_delivery_attempts_number CHECK (attempt_number >= 1),
    CONSTRAINT ck_delivery_attempts_channel CHECK (channel IN ('TELEGRAM')),
    CONSTRAINT ck_delivery_attempts_destination_id CHECK (destination_id > 0),
    CONSTRAINT ck_delivery_attempts_outcome CHECK (
        outcome IN ('IN_PROGRESS', 'ACKNOWLEDGED', 'RECOVERABLE_FAILURE',
                    'UNKNOWN', 'TERMINAL_FAILURE')
    ),
    CONSTRAINT ck_delivery_attempts_completion CHECK (
        (outcome = 'IN_PROGRESS' AND completed_at IS NULL AND telegram_message_id IS NULL
         AND outcome_code IS NULL AND retry_after_microseconds IS NULL)
        OR (outcome = 'ACKNOWLEDGED' AND completed_at IS NOT NULL AND completed_at >= started_at
            AND telegram_message_id IS NOT NULL AND telegram_message_id > 0
            AND outcome_code IS NULL AND retry_after_microseconds IS NULL)
        OR (outcome IN ('RECOVERABLE_FAILURE', 'UNKNOWN', 'TERMINAL_FAILURE')
            AND completed_at IS NOT NULL AND completed_at >= started_at
            AND telegram_message_id IS NULL AND outcome_code IS NOT NULL
            AND outcome_code ~ '^[A-Za-z0-9._-]{1,64}$'
            AND (retry_after_microseconds IS NULL
                 OR (outcome = 'RECOVERABLE_FAILURE' AND outcome_code = 'TELEGRAM_RATE_LIMITED'
                     AND retry_after_microseconds >= 0)))
    )
)
"""


def upgrade() -> None:
    op.execute(_JOBS)
    op.execute(_ATTEMPTS)
    op.execute(
        "CREATE INDEX ix_delivery_jobs_terminal_retention "
        "ON notification.delivery_jobs (terminal_at ASC, job_id ASC) "
        "WHERE terminal_at IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_delivery_attempts_one_active_per_job "
        "ON notification.delivery_attempts (job_id) WHERE outcome = 'IN_PROGRESS'"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_delivery_attempts_one_acknowledged_per_job "
        "ON notification.delivery_attempts (job_id) WHERE outcome = 'ACKNOWLEDGED'"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (status, broker_delivery_acknowledged_at, "
        "terminal_reason_code, suppressed_at, terminated_at, terminal_at, next_attempt_at, "
        "consecutive_revalidation_deferrals, deferral_until, updated_at, row_version) "
        "ON notification.delivery_jobs TO notification_app"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (outcome, completed_at, telegram_message_id, "
        "outcome_code, retry_after_microseconds) ON notification.delivery_attempts "
        "TO notification_app"
    )


def downgrade() -> None:
    op.drop_table("delivery_attempts", schema="notification")
    op.drop_table("delivery_jobs", schema="notification")
