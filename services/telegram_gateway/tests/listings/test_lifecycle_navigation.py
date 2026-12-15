"""LST-005–010 listing lifecycle navigation and visibility copy."""

from dataclasses import FrozenInstanceError, fields, replace
from datetime import UTC, datetime
from itertools import product
from typing import cast
from uuid import UUID

import pytest

from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import lifecycle_contract as dto
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.domain import lifecycle_navigation as nav
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationListingState as State,
)

Action = nav.LifecycleAction
Screen = nav.LifecycleScreen
LISTING = UUID(int=801)
NOW = datetime(2026, 12, 15, tzinfo=UTC)
BACK = (Action.BACK_TO_LISTINGS, Action.BACK_TO_MAIN_MENU)
PUBLIC = "доступно для публичного показа"
COORDINATES = ("44.542967", "26.838563")


def snapshot(
    status: Status = Status.DRAFT, *, active: bool = False, restricted: bool = False
) -> dto.GatewayEditableListing:
    return dto.GatewayEditableListing(
        LISTING,
        UUID(int=802),
        status,
        1,
        1 if status is Status.APPROVED else None,
        active,
        restricted,
        active and not restricted,
        UUID(int=803) if status is Status.PENDING_MODERATION else None,
        NOW,
        False,
        ("description", "rental_terms", "category", "price", "location"),
        "Drill",
        None,
        None,
        None,
        None,
        None,
        draft.GatewayContactPreferences(),
        (),
        NOW,
    )


def forbid_external_claim(message: str) -> None:
    assert not any(word in message.lower() for word in ("telegram", "канал", "синхрон"))


@pytest.mark.parametrize(
    "status,active,restricted,choices,copy",
    [
        (Status.DRAFT, False, False, (Action.EDIT,), "черновик"),
        (Status.PENDING_MODERATION, False, False, (Action.WITHDRAW,), "отзовите"),
        (Status.APPROVED, True, False, (Action.EDIT, Action.OWNER_UNPUBLISH), PUBLIC),
        (
            Status.APPROVED,
            True,
            True,
            (Action.EDIT, Action.OWNER_UNPUBLISH),
            "ограничение",
        ),
        (Status.APPROVED, False, False, (Action.EDIT, Action.REPUBLISH), "неактивно"),
        (Status.APPROVED, False, True, (Action.EDIT,), "ограничение"),
        (Status.REJECTED, False, False, (Action.EDIT,), "отклонено"),
    ],
)
def test_owner_uses_authoritative_actions(
    status: Status,
    active: bool,
    restricted: bool,
    choices: tuple[Action, ...],
    copy: str,
) -> None:
    listing = snapshot(status, active=active, restricted=restricted)
    view = nav.owner_actions_view(listing)
    assert ListingLifecycleInteractionService.select_owner_actions(listing) == view
    assert view.screen is Screen.OWNER_ACTIONS
    assert view.options == (*choices, *BACK)
    assert view.editable_listing is listing
    assert view.selected_listing_id == LISTING
    assert copy in view.message.lower()
    assert (PUBLIC in view.message.lower()) is listing.is_public_eligible
    if not listing.is_public_eligible:
        assert "недоступ" in view.message.lower()
    if status is Status.DRAFT:
        for label in (
            "описание",
            "условия аренды",
            "категория",
            "цена",
            "местоположение",
        ):
            assert label in view.message
        assert all(
            name not in view.message for name in listing.missing_submission_fields
        )
    if restricted and not active:
        assert "повторн" in view.message and "препятствует" in view.message
    forbid_external_claim(view.message)


def test_ready_draft_and_immutable_view() -> None:
    listing = replace(
        snapshot(),
        description="Cordless",
        rental_terms="Return charged",
        category=draft.GatewayListingCategory.TOOLS,
        price=draft.GatewayPrice(
            "10", draft.GatewayCurrency.RUB, draft.GatewayRentalPeriodUnit.DAY
        ),
        location=draft.GatewayDraftLocation(UUID(int=805), True),
        missing_submission_fields=(),
        is_ready_for_submission=True,
    )
    view = nav.owner_actions_view(listing)
    assert "готов к отправке на модерацию" in view.message
    assert not hasattr(view, "__dict__")
    with pytest.raises(FrozenInstanceError):
        view.screen = Screen.ERROR  # ty: ignore[invalid-assignment]


@pytest.mark.parametrize(
    "status,active",
    [(status, False) for status in Status] + [(Status.APPROVED, True)],
)
@pytest.mark.parametrize(
    "restricted,own,editable", tuple(product((False, True), repeat=3))
)
@pytest.mark.parametrize(
    "moderate,safety", [(True, False), (False, True), (True, True)]
)
def test_admin_action_matrix(
    status: Status,
    active: bool,
    restricted: bool,
    own: bool,
    editable: bool,
    moderate: bool,
    safety: bool,
) -> None:
    snapshot_value = snapshot(status, active=active, restricted=restricted)
    listing = (
        snapshot_value
        if editable
        else State(
            **{item.name: getattr(snapshot_value, item.name) for item in fields(State)}
        )
    )
    flags = dict(
        can_moderate_listings=moderate,
        can_handle_safety_reports=safety,
        is_own_listing=own,
    )
    view = nav.admin_actions_view(listing, **flags)
    assert (
        ListingLifecycleInteractionService.select_admin_actions(listing, **flags)
        == view
    )
    expected = [Action.ADMIN_UNPUBLISH] if moderate and active and not own else []
    expected.append(Action.UNRESTRICT if restricted else Action.RESTRICT)
    assert view.options == (*expected, *BACK)
    assert view.screen is Screen.ADMIN_ACTIONS
    assert view.editable_listing is (listing if editable else None)
    assert view.listing_state is (None if editable else listing)
    assert view.selected_listing_id == LISTING
    assert ("как владелец" in view.message) is (own and active)
    assert (
        "Объявление активно." if active else "Объявление неактивно."
    ) in view.message
    assert (
        "Ограничение действует." if restricted else "Ограничение отсутствует."
    ) in view.message
    assert {
        Status.DRAFT: "Черновик",
        Status.PENDING_MODERATION: "На модерации",
        Status.APPROVED: "Одобрено",
        Status.REJECTED: "Отклонено",
    }[status] in view.message
    assert (PUBLIC in view.message.lower()) is listing.is_public_eligible
    forbid_external_claim(view.message)


def assert_error(view: nav.LifecycleView, code: ErrorCode) -> None:
    assert view.screen is Screen.ERROR
    assert view.error_code is code
    assert view.listing_state is None and view.editable_listing is None
    assert view.selected_listing_id is None
    assert view.options == BACK
    assert all(
        value not in repr(view) and value not in view.message for value in COORDINATES
    )


def test_admin_requires_own_flag_and_suppresses_denied_snapshot() -> None:
    listing = snapshot()
    with pytest.raises(TypeError):
        nav.admin_actions_view(
            listing, can_moderate_listings=True, can_handle_safety_reports=False
        )  # ty: ignore[missing-argument]
    for denied in (listing, object.__new__(State)):
        assert_error(
            nav.admin_actions_view(
                denied,
                can_moderate_listings=False,
                can_handle_safety_reports=False,
                is_own_listing=False,
            ),
            ErrorCode.FORBIDDEN,
        )


@pytest.mark.parametrize(
    "flag", ("can_moderate_listings", "can_handle_safety_reports", "is_own_listing")
)
def test_admin_requires_strict_booleans_before_reading_snapshot(flag: str) -> None:
    flags = dict(
        can_moderate_listings=True, can_handle_safety_reports=True, is_own_listing=False
    )
    flags[flag] = cast("bool", 1)
    view = nav.admin_actions_view(object.__new__(State), **flags)
    assert_error(view, ErrorCode.VALIDATION_ERROR)


def test_selection_rejects_malformed_and_forged_snapshots() -> None:
    forged = snapshot()
    object.__setattr__(
        forged,
        "location",
        draft.GatewayLocationInput(
            UUID(int=804), draft.GatewayCoordinates(*COORDINATES)
        ),
    )
    for bad in (
        object.__new__(dto.GatewayEditableListing),
        forged,
        replace(snapshot(), missing_submission_fields=("internal_field_name",)),
    ):
        assert_error(nav.owner_actions_view(bad), ErrorCode.INVALID_RESPONSE)
        assert_error(
            nav.admin_actions_view(
                bad,
                can_moderate_listings=True,
                can_handle_safety_reports=False,
                is_own_listing=False,
            ),
            ErrorCode.INVALID_RESPONSE,
        )
    assert_error(
        nav.admin_actions_view(
            object.__new__(State),
            can_moderate_listings=True,
            can_handle_safety_reports=False,
            is_own_listing=False,
        ),
        ErrorCode.INVALID_RESPONSE,
    )
