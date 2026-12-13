"""SQLAlchemy Core mapping for the city catalog. Alembic owns DDL."""

import sqlalchemy as sa

metadata = sa.MetaData(schema="marketplace")
city_catalog = sa.Table(
    "city_catalog",
    metadata,
    sa.Column("city_id", sa.Uuid, primary_key=True),
    sa.Column("country_code", sa.CHAR(2), nullable=False),
    sa.Column("name_ru", sa.String(100), nullable=False),
    sa.Column("region_name", sa.String(120), nullable=False),
    sa.Column("status", sa.String(16), nullable=False, server_default="ACTIVE"),
    sa.Column(
        "merged_into_city_id",
        sa.Uuid,
        sa.ForeignKey("marketplace.city_catalog.city_id"),
    ),
    sa.Column("center_latitude", sa.Numeric(8, 6)),
    sa.Column("center_longitude", sa.Numeric(9, 6)),
    sa.Column("max_radius_km", sa.Integer),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)
