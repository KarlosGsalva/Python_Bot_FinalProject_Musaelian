"""Add partial PostGIS GiST expression index for eligible listing coordinates."""

from alembic import op

revision = "0009"
down_revision = "0008"

_CREATE_SPATIAL_INDEX = """
CREATE INDEX ix_listings_public_eligible_location
ON marketplace.listings
USING GIST (
    (
        public.ST_SetSRID(
            public.ST_MakePoint(
                private_longitude::double precision,
                private_latitude::double precision
            ),
            4326
        )::public.geography
    )
)
WHERE status = 'APPROVED'
  AND is_active = TRUE
  AND approved_content_version = content_version
  AND is_restricted = FALSE
  AND private_latitude IS NOT NULL
  AND private_longitude IS NOT NULL
"""


def upgrade() -> None:
    op.execute(_CREATE_SPATIAL_INDEX)


def downgrade() -> None:
    op.execute("DROP INDEX marketplace.ix_listings_public_eligible_location")
