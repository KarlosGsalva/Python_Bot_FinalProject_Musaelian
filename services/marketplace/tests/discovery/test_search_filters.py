"""Unit tests for SRC-07 keyword normalization, migration equivalence, and SQL filters."""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import fields
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import cast
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
    SearchCriteriaValidationError,
    normalize_keyword_text,
)
from marketplace.discovery.domain.location import CityId, GeoPoint
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.infrastructure.search_filters import (
    build_combined_search_query,
    escape_like_literal,
)
from marketplace.discovery.infrastructure.search_query import (
    CombinedSearchMatch,
    CombinedSearchQueryError,
    map_search_match_row,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingCategory, ListingId

MIGRATION_0010 = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "0010_listing_search_normalized_text.py"
)
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
CITY_ID = CityId(UUID("00000000-0000-0000-0000-000000000201"))
MOSCOW = GeoPoint(Decimal("55.755800"), Decimal("37.617300"))


def _load_migration_0010() -> dict[str, object]:
    return run_path(str(MIGRATION_0010))


def test_normalize_keyword_text_unicode_rules_and_three_x_expansions() -> None:
    assert normalize_keyword_text("  Е\u0308жик\u00a0\u2003ЁЛКА\n\tе\u0308ж  ") == (
        "ежик елка еж"
    )
    assert normalize_keyword_text("Straße") == "strasse"
    assert normalize_keyword_text("İstanbul") == "i\u0307stanbul"
    assert normalize_keyword_text("ﬁle ﬃ") == "file ffi"
    assert normalize_keyword_text("Йогурт и café") == "йогурт и café"
    assert normalize_keyword_text("100%_\\*? test") == "100%_\\*? test"

    # CPython 3.14.10 actual 3-code-point expansions after second NFC pass.
    assert len(normalize_keyword_text("\ufb03" * 120)) == 360
    assert len(normalize_keyword_text("\U0001d160" * 120)) == 360
    assert len(normalize_keyword_text("\ufb03" * 4000)) == 12000
    assert len(normalize_keyword_text("\U0001d160" * 4000)) == 12000


def test_migration_0010_is_self_contained_and_equivalent_to_domain_normalizer() -> None:
    source = MIGRATION_0010.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("marketplace")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("marketplace")

    namespace = _load_migration_0010()
    batch_size = namespace["BACKFILL_BATCH_SIZE"]
    assert type(batch_size) is int and 1 <= batch_size <= 1000
    migrate_normalize = cast(Callable[[str], str], namespace["_normalize_keyword_text"])

    samples = (
        "Камера Ёжик",
        "Е\u0308жик е\u0308ж ЁЛКА",
        "Straße İstanbul ﬁlm ﬃ \U0001d160",
        "  \u00a0Много\u2003\tпробелов\nстрок  ",
        "Йогурт café résumé",
        "100%_\\*? '; DROP TABLE marketplace.listings; --",
        "   \u00a0\t\n  ",
        "",
    )
    for sample in samples:
        assert migrate_normalize(sample) == normalize_keyword_text(sample)


def test_escape_like_literal_escapes_only_like_metacharacters() -> None:
    assert escape_like_literal(r"100%_a\b*?''") == r"100\%\_a\\b*?''"
    assert escape_like_literal("\\") == "\\\\"
    assert escape_like_literal("plain") == "plain"


def test_combined_sql_uses_bound_parameters_and_protects_private_columns() -> None:
    malicious = KeywordFilter("100%_\\'; drop table")
    criteria = SearchCriteria(
        keyword=malicious,
        city_id=CITY_ID,
        price=PriceFilter(
            Currency.RUB,
            RentalPeriodUnit.DAY,
            min_amount=Decimal("0.00"),
            max_amount=Decimal("1500.50"),
        ),
        radius=RadiusFilter(MOSCOW, 10),
    )
    stmt = build_combined_search_query(criteria)
    compiled = stmt.compile(dialect=postgresql.dialect())
    sql = str(compiled)

    for forbidden_literal in (
        "55.7558",
        "37.6173",
        "10000.0",
        "1500.50",
        "drop",
        "table",
        str(CITY_ID.value),
    ):
        assert forbidden_literal not in sql

    assert compiled.params["city_id"] == CITY_ID.value
    assert compiled.params["price_currency"] == "RUB"
    assert compiled.params["price_period_unit"] == "DAY"
    assert compiled.params["price_min"] == Decimal("0.00")
    assert compiled.params["price_max"] == Decimal("1500.50")
    assert compiled.params["center_lon"] == 37.6173
    assert compiled.params["center_lat"] == 55.7558
    assert compiled.params["radius_m"] == 10000.0
    assert compiled.params["kw_0"] == r"%100\%\_\\';%"
    assert compiled.params["kw_1"] == "%drop%"
    assert compiled.params["kw_2"] == "%table%"

    assert "selected_city" in sql
    assert "LEFT OUTER JOIN" in sql
    assert "COLLATE" in sql
    assert "ESCAPE" in sql
    assert "EXISTS (SELECT 1" in sql
    assert "param_1" not in compiled.params

    outer_select = sql.split("SELECT ")[-1].split("FROM")[0]
    for private_col in (
        "private_latitude",
        "private_longitude",
        "owner_user_id",
        "rental_terms",
        "share_phone",
        "share_email",
        "share_telegram_username",
        "internal_note",
    ):
        assert private_col not in outer_select


def test_non_radius_sql_excludes_coordinates_and_uses_left_join_on_catalog() -> None:
    unfiltered = build_combined_search_query(SearchCriteria())
    sql = str(unfiltered.compile(dialect=postgresql.dialect()))
    assert "private_latitude" not in sql
    assert "private_longitude" not in sql
    assert "ST_DWithin" not in sql
    assert "LEFT OUTER JOIN marketplace.city_catalog" in sql


def test_build_combined_search_query_rejects_unvalidated_criteria() -> None:
    with pytest.raises(SearchCriteriaValidationError):
        build_combined_search_query(cast(SearchCriteria, None))
    with pytest.raises(SearchCriteriaValidationError):
        build_combined_search_query(cast(SearchCriteria, object()))


def test_combined_search_match_allowlist_redaction_and_fail_closed_mapping() -> None:
    price = RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY)
    match = CombinedSearchMatch(
        listing_id=ListingId(UUID(int=1)),
        title="Camera Kit",
        category=ListingCategory.PHOTO_VIDEO,
        price=price,
        city_label="Москва",
        photo_count=2,
        created_at=NOW,
        distance_bucket_km=5,
    )
    assert [field.name for field in fields(match)] == [
        "listing_id",
        "title",
        "category",
        "price",
        "city_label",
        "photo_count",
        "created_at",
        "distance_bucket_km",
    ]
    assert "Camera Kit" not in repr(match)
    assert "Москва" not in repr(match)

    base_row = {
        "listing_id": UUID(int=1),
        "title": "Camera Kit",
        "has_description": True,
        "category": "PHOTO_VIDEO",
        "price_amount": Decimal("0.00"),
        "price_currency": "RUB",
        "price_period_unit": "DAY",
        "city_id": CITY_ID.value,
        "city_name_ru": "Москва",
        "city_region_name": "Москва",
        "duplicate_city_name": False,
        "photo_count": 2,
        "created_at": NOW,
        "distance_bucket_km": None,
    }
    mapped = map_search_match_row(base_row, radius=None)
    assert mapped == CombinedSearchMatch(
        listing_id=ListingId(UUID(int=1)),
        title="Camera Kit",
        category=ListingCategory.PHOTO_VIDEO,
        price=price,
        city_label="Москва",
        photo_count=2,
        created_at=NOW,
        distance_bucket_km=None,
    )

    # Corrupted missing required fields or mismatched distance buckets fail closed.
    bad_cases = (
        ({**base_row, "city_id": None, "city_name_ru": None}, None),
        ({**base_row, "has_description": False}, None),
        ({**base_row, "category": None}, None),
        ({**base_row, "price_amount": None}, None),
        ({**base_row, "distance_bucket_km": 3}, None),
        ({**base_row, "distance_bucket_km": None}, RadiusFilter(MOSCOW, 5)),
        ({**base_row, "distance_bucket_km": 10}, RadiusFilter(MOSCOW, 5)),
        ({**base_row, "distance_bucket_km": 7}, RadiusFilter(MOSCOW, 10)),
    )
    for bad_row, radius in bad_cases:
        with pytest.raises(CombinedSearchQueryError) as exc:
            map_search_match_row(bad_row, radius=radius)
        assert exc.value.__cause__ is None
        assert exc.value.__context__ is None
