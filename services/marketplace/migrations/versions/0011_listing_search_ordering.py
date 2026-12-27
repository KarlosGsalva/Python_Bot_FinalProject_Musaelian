"""Support deterministic ordering of current publicly eligible listings."""

from alembic import op

revision = "0011"
down_revision = "0010"

_TIES = "created_at DESC, listing_id DESC"
_PRICE_UNIT = "price_currency, price_period_unit"
_KEYS = {
    "public_newest": _TIES,
    "public_city_newest": f"city_id, {_TIES}",
    "public_price_asc": f"{_PRICE_UNIT}, price_amount ASC, {_TIES}",
    "public_price_desc": f"{_PRICE_UNIT}, price_amount DESC, {_TIES}",
}
_PUBLIC = (
    "status = 'APPROVED' AND is_active = TRUE AND "
    "approved_content_version = content_version AND is_restricted = FALSE"
)


def upgrade() -> None:
    for suffix, keys in _KEYS.items():
        op.execute(
            f"CREATE INDEX ix_listings_{suffix} ON marketplace.listings "
            f"USING btree ({keys}) WHERE {_PUBLIC}"
        )


def downgrade() -> None:
    for suffix in reversed(_KEYS):
        op.execute(f"DROP INDEX marketplace.ix_listings_{suffix}")
