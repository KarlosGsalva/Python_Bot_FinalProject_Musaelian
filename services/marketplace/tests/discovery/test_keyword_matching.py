from typing import cast

import pytest

from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit

TITLE = "Зелёный велосипед"
DESCRIPTION = "С корзиной\nи\tзамком"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        123,
        b"bike",
        "",
        " \u00a0",
        " я ",
        "е\u0308",
        "x" * 101,
        "ß" * 51,
        " " * 255 + "ok",
        "да " * 9,
        "ab\ncd",
        "ab\tcd",
        "ab\x00",
        "ab\u2028",
        "ab\u2029",
        "ab\ud800",
    ],
)
def test_invalid_input_never_becomes_an_omitted_filter(raw: object) -> None:
    with pytest.raises(SearchCriteriaValidationError):
        KeywordFilter(cast(str, raw))


def test_criteria_reject_unvalidated_keyword() -> None:
    with pytest.raises(SearchCriteriaValidationError):
        SearchCriteria(keyword=cast(KeywordFilter, ""))


@pytest.mark.parametrize(
    ("raw", "tokens"),
    [
        (" " * 254 + "ok", ("ok",)),
        ("ß" * 50, ("s" * 100,)),
        ("да " * 8, ("да",)),
        (" Е\u0308ж\u00a0\u2003ЕЖ  и İ  ", ("еж", "и", "i\u0307")),
        ("ǰß", ("ǰss",)),
    ],
)
def test_normalization_and_inclusive_limits(raw: str, tokens: tuple[str, ...]) -> None:
    assert KeywordFilter(raw).tokens == tokens


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("ЗЕЛЕ\u0308НЫЙ", True),
        ("корз", True),
        ("ВЕЛО И зам", True),
        ("замком корзиной", True),
        ("вело шлем", False),
        ("педс", False),
        ("зеленыи", False),
        ("вело в", True),
        ("вело у", False),
    ],
)
def test_literal_tokens_can_match_either_field(query: str, expected: bool) -> None:
    criteria = SearchCriteria(keyword=KeywordFilter(query))
    assert criteria.matches_keyword(title=TITLE, description=DESCRIPTION) is expected


@pytest.mark.parametrize("literal", ["%", "_", "\\", "*", "?", ".", "|", "OR"])
def test_operators_are_literal(literal: str) -> None:
    criteria = SearchCriteria(keyword=KeywordFilter("a" + literal))
    assert criteria.matches_keyword(title=f"a{literal}b", description=DESCRIPTION)
    assert not criteria.matches_keyword(title="axb", description=DESCRIPTION)


def test_full_casefold_and_preserved_accents() -> None:
    criteria = SearchCriteria(keyword=KeywordFilter("STRASSE cafe\u0301"))
    assert criteria.matches_keyword(title="Straße", description="Near a CAFÉ")
    assert not criteria.matches_keyword(title="Straße", description="Near a cafe")


def test_optional_keyword_and_price_are_independent() -> None:
    assert SearchCriteria().matches_keyword(title=TITLE, description=DESCRIPTION)
    keyword = KeywordFilter("санки")
    assert not SearchCriteria(keyword=keyword).is_unfiltered
    criteria = SearchCriteria(
        price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY), keyword=keyword
    )
    assert not criteria.matches_keyword(title=TITLE, description=DESCRIPTION)


@pytest.mark.parametrize(("title", "description"), [("ab", DESCRIPTION), (TITLE, "")])
def test_invalid_listing_text_is_rejected(title: str, description: str) -> None:
    with pytest.raises(SearchCriteriaValidationError):
        SearchCriteria(keyword=KeywordFilter("вело")).matches_keyword(
            title=title, description=description
        )
