"""Start Notification revision history in the provisioned schema."""

revision = "0001"
down_revision = None


def upgrade() -> None:
    """Alembic creates and stamps its own version table."""


def downgrade() -> None:
    """Only the revision stamp changes at this boundary."""
