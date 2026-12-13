"""Persist the curated, read-only runtime city catalog."""

from alembic import op

revision = "0005"
down_revision = "0004"

_CITY_CATALOG = """
CREATE TABLE marketplace.city_catalog (
    city_id UUID PRIMARY KEY,
    country_code CHAR(2) NOT NULL CHECK (country_code ~ '^[A-Z]{2}$'),
    name_ru VARCHAR(100) NOT NULL CHECK (btrim(name_ru) <> '' AND char_length(name_ru) <= 100),
    region_name VARCHAR(120) NOT NULL CHECK (btrim(region_name) <> '' AND char_length(region_name) <= 120),
    status VARCHAR(16) NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'RETIRED', 'MERGED')),
    merged_into_city_id UUID REFERENCES marketplace.city_catalog(city_id),
    center_latitude NUMERIC(8, 6) CHECK (center_latitude IS NULL OR center_latitude BETWEEN -90 AND 90),
    center_longitude NUMERIC(9, 6) CHECK (center_longitude IS NULL OR center_longitude BETWEEN -180 AND 180),
    max_radius_km INTEGER CHECK (
        max_radius_km IS NULL OR (max_radius_km BETWEEN 1 AND 500 AND center_latitude IS NOT NULL)
    ),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL CHECK (updated_at >= created_at),
    CONSTRAINT uq_city_catalog_country_region_name UNIQUE (country_code, region_name, name_ru),
    CHECK (
        (status = 'MERGED' AND merged_into_city_id IS NOT NULL AND merged_into_city_id <> city_id)
        OR (status <> 'MERGED' AND merged_into_city_id IS NULL)
    ),
    CHECK ((center_latitude IS NULL) = (center_longitude IS NULL))
)
"""


def upgrade() -> None:
    op.execute(_CITY_CATALOG)
    op.execute(
        "CREATE INDEX ix_city_catalog_active_country_name "
        "ON marketplace.city_catalog (country_code, name_ru) WHERE status = 'ACTIVE'"
    )
    op.execute("GRANT SELECT ON marketplace.city_catalog TO marketplace_app")


def downgrade() -> None:
    op.drop_table("city_catalog", schema="marketplace")
