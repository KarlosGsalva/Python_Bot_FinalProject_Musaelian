"""LST-005–010 and MOD-001–005 lifecycle wire boundary checks."""

import ast
import inspect
import subprocess
import sys
from dataclasses import fields, is_dataclass, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import InvalidOperation
from itertools import product
from pathlib import Path
from runpy import run_path
from typing import Any, cast
from uuid import UUID

import pytest

from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.profile_contract import GatewayUnset
from telegram_gateway.listings import lifecycle_contract as contract
from telegram_gateway.listings import lifecycle_validation as validate
from telegram_gateway.listings.draft_contract import (
    GatewayDraftLocation as Location,
)
from telegram_gateway.listings.draft_contract import (
    GatewayEditDraftRequest as EditRequest,
)
from telegram_gateway.listings.draft_values import (
    GatewayContactMode as ContactMode,
)
from telegram_gateway.listings.draft_values import (
    GatewayContactPreferences as Contact,
)
from telegram_gateway.listings.draft_values import (
    GatewayCoordinates as Coordinates,
)
from telegram_gateway.listings.draft_values import (
    GatewayCurrency as Currency,
)
from telegram_gateway.listings.draft_values import (
    GatewayListingCategory as Category,
)
from telegram_gateway.listings.draft_values import (
    GatewayLocationInput as LocationInput,
)
from telegram_gateway.listings.draft_values import (
    GatewayPrice as Price,
)
from telegram_gateway.listings.draft_values import (
    GatewayRentalPeriodUnit as Period,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationListingState as State,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationSubmission as Submission,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationSubmissionStatus as SubmissionStatus,
)
from telegram_gateway.listings.moderation_responses import (
    GatewaySubmittedContent as Content,
)

Operation = contract.LifecycleOperation
Unpublish = contract.GatewayUnpublishListingRequest
Restriction = contract.GatewayListingRestrictionRequest
Editable = contract.GatewayEditableListing
EditResult = contract.GatewayListingEditResult
Withdrawal = contract.GatewaySubmissionWithdrawalResult
Availability = contract.GatewayAvailabilityChangeResult


class DerivedLocation(LocationInput):
    pass


LISTING, OWNER, CITY, SUBMISSION, AUDIT = (UUID(int=n) for n in range(1, 6))
NOW = datetime(2026, 12, 15, tzinfo=UTC)
LATER = NOW + timedelta(seconds=1)
STATE = State(LISTING, OWNER, Status.DRAFT, 1, None, False, False, False, None, LATER)
PRICE = Price("10.00", Currency.RUB, Period.DAY)
CONTACT = Contact()
LOCATION = Location(CITY, True)
SNAPSHOT = Content(
    "Drill",
    "Cordless",
    "Return charged",
    Category.TOOLS,
    PRICE,
    LOCATION,
    CONTACT,
    ("photo",),
)
SUBMITTED = Submission(
    SUBMISSION, LISTING, OWNER, 1, SubmissionStatus.WITHDRAWN, False, NOW, SNAPSHOT
)
EDITABLE = Editable(
    **{item.name: getattr(STATE, item.name) for item in fields(STATE)},
    is_ready_for_submission=True,
    missing_submission_fields=(),
    **{item.name: getattr(SNAPSHOT, item.name) for item in fields(SNAPSHOT)},
    created_at=NOW,
)
APPROVED = replace(STATE, status=Status.APPROVED, approved_content_version=1)
PUBLIC = replace(APPROVED, is_active=True, is_public_eligible=True)
PENDING = replace(
    STATE, status=Status.PENDING_MODERATION, active_submission_id=SUBMISSION
)
REASON = "Private operations note"


def forge[T](value: T, /, **overrides: object) -> T:
    cloned = object.__new__(type(value))
    names = (
        (item.name for item in fields(value))
        if is_dataclass(value)
        else ("int", "is_safe")
    )
    for name in names:
        object.__setattr__(cloned, name, overrides.get(name, getattr(value, name)))
    return cloned


def test_isolated_imports_and_async_port() -> None:
    source = Path(contract.__file__).resolve().parents[2]
    import_roots = {"aiogram", "httpx", "redis", "marketplace"}
    modules = (contract, validate)
    # Audit every module reached inside the lifecycle boundary.
    for path in Path(contract.__file__).parent.glob("lifecycle_*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                assert all(
                    alias.name.split(".")[0] not in import_roots for alias in node.names
                )
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] not in import_roots
    script = "import sys; sys.path.insert(0, sys.argv[1]); " + "; ".join(
        f"import {module.__name__}" for module in modules
    )
    subprocess.run(
        [sys.executable, "-E", "-B", "-S", "-c", script, str(source)], check=True
    )
    port = contract.ListingLifecycleGatewayPort
    assert {name for name in vars(port) if not name.startswith("_")} == {
        "edit_listing",
        "withdraw_submission",
        "unpublish_listing",
        "republish_listing",
        "restrict_listing",
        "unrestrict_listing",
    }
    assert all(
        inspect.iscoroutinefunction(method)
        for name, method in vars(port).items()
        if not name.startswith("_")
    )


@pytest.mark.parametrize("value", (LISTING, str(LISTING), LISTING.hex))
def test_parse_listing_id(value: UUID | str) -> None:
    assert contract.parse_listing_id(value) == LISTING


@pytest.mark.parametrize(
    "value",
    (
        "invalid",
        "{" + str(LISTING) + "}",
        None,
        object.__new__(UUID),
        forge(LISTING, int=-1),
        forge(LISTING, int=True),
        forge(LISTING, int=2**128),
    ),
)
def test_listing_id_rejects_malformed_values(value: object) -> None:
    with pytest.raises(contract.LifecycleInputError, match="^listing_id$") as caught:
        contract.parse_listing_id(cast("UUID | str", value))
    assert caught.value.field == "listing_id"
    for request_type in (Unpublish, Restriction):
        with pytest.raises(contract.LifecycleInputError, match="^listing_id$"):
            request_type(cast("UUID", value), REASON)


@pytest.mark.parametrize("reason", ("x", "x" * 500, f" {REASON} "))
def test_administrative_requests_normalize_and_keep_reason_private(reason: str) -> None:
    for request_type, validator in (
        (
            Unpublish,
            lambda value: validate.is_valid_unpublish_request(
                value, require_reason=True
            ),
        ),
        (Restriction, validate.is_valid_restriction_request),
    ):
        request = request_type(LISTING, reason)
        assert request.reason == reason.strip()
        assert not next(item for item in fields(request) if item.name == "reason").repr
        assert REASON not in repr(request)
        assert validator(request)


@pytest.mark.parametrize(
    "reason",
    (
        "",
        "  ",
        "x" * 501,
        "hidden\nreason",
        "hidden\rreason",
        "hidden\x00reason",
        "hidden\u2028reason",
        "hidden\u2029reason",
        "hidden\ud800reason",
        42,
        False,
    ),
)
def test_bad_admin_reason(reason: object) -> None:
    for request_type in (Unpublish, Restriction):
        with pytest.raises(contract.LifecycleInputError, match="^reason$") as caught:
            request_type(LISTING, cast("str", reason))
        assert caught.value.field == "reason"
    with pytest.raises(contract.LifecycleInputError, match="^reason$"):
        Restriction(LISTING, cast("str", None))


@pytest.mark.parametrize("require_reason", (False, True))
def test_unpublish_revalidates_both_modes(require_reason: bool) -> None:
    assert validate.is_valid_unpublish_request(
        Unpublish(LISTING, REASON if require_reason else None),
        require_reason=require_reason,
    )
    assert not validate.is_valid_unpublish_request(
        Unpublish(LISTING, None if require_reason else REASON),
        require_reason=require_reason,
    )
    base = Unpublish(LISTING, REASON if require_reason else None)
    for malformed in (
        object(),
        object.__new__(Unpublish),
        Restriction(LISTING, REASON),
        forge(base, listing_id=str(LISTING)),
        forge(base, listing_id=object.__new__(UUID)),
        forge(base, reason="bad\nreason"),
        forge(base, reason=f" {REASON} "),
    ):
        assert not validate.is_valid_unpublish_request(
            malformed, require_reason=require_reason
        )


@pytest.mark.parametrize(
    "value",
    (
        object(),
        object.__new__(Restriction),
        Unpublish(LISTING, REASON),
        forge(Restriction(LISTING, REASON), listing_id=forge(LISTING, int="1")),
        forge(Restriction(LISTING, REASON), reason=None),
        forge(Restriction(LISTING, REASON), reason=f" {REASON} "),
    ),
)
def test_restriction_revalidates_malformed_requests(value: object) -> None:
    assert not validate.is_valid_restriction_request(value)


@pytest.mark.parametrize(
    "value, valid",
    (
        (Actor(42, " @owner "), True),
        (object(), False),
        (object.__new__(Actor), False),
        (forge(Actor(42), telegram_user_id=0), False),
        (forge(Actor(42), telegram_username=" @owner "), False),
    ),
)
def test_revalidates_actor(value: object, valid: bool) -> None:
    assert validate.is_valid_actor(value) is valid


@pytest.mark.parametrize(
    "request_value",
    (
        EditRequest(title="New title"),
        EditRequest(
            description=None,
            rental_terms=None,
            category=None,
            price=None,
            location=None,
        ),
        EditRequest(description="", rental_terms="   "),
        EditRequest(
            category=Category.TOOLS,
            price=forge(PRICE, amount="-1.234"),
            contact_preferences=Contact(share_phone=True),
            photos=("",),
            location=LocationInput(CITY, Coordinates("100", "200")),
        ),
        EditRequest(location=LocationInput(CITY)),
    ),
)
def test_edit_request_checks_structure_without_applying_marketplace_rules(
    request_value: EditRequest,
) -> None:
    assert validate.is_valid_edit_request(request_value)


@pytest.mark.parametrize(
    "value",
    (
        object(),
        object.__new__(EditRequest),
        forge(EditRequest(title="Drill"), title=""),
        EditRequest(category=object.__new__(Category)),
        EditRequest(price=object.__new__(Price)),
        EditRequest(price=forge(PRICE, amount="1,00")),
        EditRequest(contact_preferences=object.__new__(Contact)),
        EditRequest(contact_preferences=forge(CONTACT, share_email=1)),
        EditRequest(location=LocationInput(object.__new__(UUID))),
        EditRequest(
            location=LocationInput(CITY, forge(Coordinates("1", "2"), latitude="1,00"))
        ),
        EditRequest(location=object.__new__(LocationInput)),
        EditRequest(location=DerivedLocation(CITY)),
        EditRequest(location=LocationInput(CITY, object.__new__(Coordinates))),
        EditRequest(
            location=LocationInput(CITY, forge(Coordinates("1", "2"), latitude="bad"))
        ),
        EditRequest(location=forge(LocationInput(CITY), city_id=str(CITY))),
        forge(EditRequest(title="Drill"), photos=("photo", 1)),
        forge(EditRequest(title="Drill"), photos=None),
    ),
)
def test_edit_request_rejects_malformed_fields(value: object) -> None:
    assert not validate.is_valid_edit_request(value)


@pytest.mark.parametrize(
    "field_name",
    (
        "title",
        "description",
        "rental_terms",
        "category",
        "price",
        "location",
        "contact_preferences",
        "photos",
    ),
)
def test_edit_request_rejects_forged_gateway_unset(field_name: str) -> None:
    forged = object.__new__(GatewayUnset)
    assert not validate.is_valid_edit_request(
        forge(EditRequest(title="Drill"), **{field_name: forged})
    )
    if field_name in {"description", "rental_terms", "category", "price", "location"}:
        constructed = EditRequest(**cast("dict[str, Any]", {field_name: forged}))
        assert not validate.is_valid_edit_request(constructed)


def assert_withdrawal(result: object, valid: bool, listing_id: UUID = LISTING) -> None:
    assert (
        validate.is_valid_withdrawal_result(result, expected_listing_id=listing_id)
        is valid
    )


def assert_snapshot(**overrides: object) -> None:
    assert_withdrawal(
        Withdrawal(STATE, replace(SUBMITTED, content=forge(SNAPSHOT, **overrides))),
        False,
    )


@pytest.mark.parametrize(
    "price",
    [
        forge(PRICE, amount=amount)
        for amount in (
            "abc",
            " 10.00",
            "1_000.00",
            "１０.00",
            "1,00",
            "",
            "1e2",
            "1E-2",
            "NaN",
            "Infinity",
            "-inf",
            "-1.00",
            "1.234",
            "10000000000000000.00",
            None,
        )
    ]
    + [
        object.__new__(Price),
        forge(PRICE, currency="RUB"),
        forge(PRICE, period_unit="DAY"),
        forge(PRICE, currency=object.__new__(Currency)),
        forge(PRICE, period_unit=object.__new__(Period)),
        object(),
    ],
)
def test_invalid_price_is_rejected_at_every_response_boundary(price: object) -> None:
    assert not validate.is_valid_marketplace_price(price)
    assert not validate.is_valid_editable_listing(forge(EDITABLE, price=price))
    assert_snapshot(price=price)


@pytest.mark.parametrize("amount", ("0.00", "12.5", "9999999999999999.99"))
def test_accepts_exact_marketplace_prices(amount: str) -> None:
    price = replace(PRICE, amount=amount)
    assert validate.is_valid_marketplace_price(price)
    assert validate.is_valid_editable_listing(replace(EDITABLE, price=price))
    assert_withdrawal(
        Withdrawal(STATE, replace(SUBMITTED, content=replace(SNAPSHOT, price=price))),
        True,
    )


@pytest.mark.parametrize(
    "prefs",
    (
        Contact(share_phone=True),
        Contact(ContactMode.IN_BOT_AND_DIRECT),
        forge(CONTACT, share_phone=1),
        object.__new__(Contact),
        forge(CONTACT, mode=object.__new__(ContactMode)),
        "invalid",
    ),
)
def test_invalid_contact_preferences_are_rejected_at_every_boundary(
    prefs: object,
) -> None:
    assert not validate.is_valid_marketplace_contact_preferences(prefs)
    assert not validate.is_valid_editable_listing(
        forge(EDITABLE, contact_preferences=prefs)
    )
    assert_snapshot(contact_preferences=prefs)


def test_contact_modes_with_consistent_flags() -> None:
    assert validate.is_valid_marketplace_contact_preferences(CONTACT)
    assert validate.is_valid_marketplace_contact_preferences(
        Contact(ContactMode.IN_BOT_AND_DIRECT, share_phone=True)
    )


@pytest.mark.parametrize(
    "location",
    (
        forge(LOCATION, has_coordinates=1),
        object.__new__(Location),
        LocationInput(CITY),
        forge(LOCATION, city_id=object.__new__(UUID)),
    ),
)
def test_invalid_locations(location: object) -> None:
    assert not validate.is_valid_editable_listing(forge(EDITABLE, location=location))
    assert_snapshot(location=location)


@pytest.mark.parametrize(
    "updates",
    (
        {"description": "   "},
        {"rental_terms": ""},
        {"title": "   "},
        {"description": False},
        {"category": "TOOLS"},
        {"category": object.__new__(Category)},
        {"photos": ["photo"]},
        {"photos": (1,)},
        {"created_at": LATER + timedelta(seconds=1)},
        {"created_at": NOW.replace(tzinfo=None)},
        {"created_at": "yesterday"},
        {"updated_at": NOW.astimezone(timezone(timedelta(hours=1)))},
        {"missing_submission_fields": ("internal_flag",)},
        {"missing_submission_fields": ("price", "price")},
        {"missing_submission_fields": ("price",), "is_ready_for_submission": False},
        {"missing_submission_fields": ["price"]},
        {"missing_submission_fields": ([],)},
        {"description": None, "is_ready_for_submission": False},
        {"description": None, "missing_submission_fields": ("description",)},
        {"is_ready_for_submission": False},
        {"is_ready_for_submission": 1},
    ),
)
def test_invalid_editable_listing_fields(updates: dict[str, object]) -> None:
    assert not validate.is_valid_editable_listing(forge(EDITABLE, **updates))


def test_editable_listing_accepts_nullable_content_and_field_order() -> None:
    changes = {
        name: None
        for name in ("description", "rental_terms", "category", "price", "location")
    }
    listing = replace(
        EDITABLE,
        **changes,
        missing_submission_fields=tuple(reversed(changes)),
        is_ready_for_submission=False,
    )
    assert validate.is_valid_editable_listing(listing)


@pytest.mark.parametrize(
    "updates",
    (
        {"listing_id": "wrong"},
        {"owner_user_id": object.__new__(UUID)},
        {"status": "DRAFT"},
        {"status": object.__new__(Status)},
        {"content_version": 0},
        {"content_version": True},
        {"approved_content_version": True},
        {"approved_content_version": 0},
        {"is_active": 0},
        {"is_restricted": 0},
        {"is_public_eligible": 0},
        {"active_submission_id": object.__new__(UUID)},
        {"updated_at": NOW.replace(tzinfo=None)},
        {"updated_at": None},
    ),
)
def test_both_listing_responses_reject_malformed_state(
    updates: dict[str, object],
) -> None:
    assert not validate.is_valid_listing_state(forge(STATE, **updates))
    assert not validate.is_valid_editable_listing(forge(EDITABLE, **updates))


def test_boolean_approval_version_cannot_match_an_approved_version() -> None:
    assert not validate.is_valid_listing_state(
        forge(APPROVED, approved_content_version=True)
    )
    listing = replace(EDITABLE, status=Status.APPROVED, approved_content_version=1)
    assert not validate.is_valid_editable_listing(
        forge(listing, approved_content_version=True)
    )


def test_db9_listing_state_truth_table() -> None:
    for status, approval, active, restricted, public, pending in product(
        Status,
        (None, 1, 2),
        (False, True),
        (False, True),
        (False, True),
        (None, SUBMISSION),
    ):
        state = replace(
            STATE,
            status=status,
            approved_content_version=approval,
            is_active=active,
            is_restricted=restricted,
            is_public_eligible=public,
            active_submission_id=pending,
        )
        expected = (
            approval == (1 if status is Status.APPROVED else None)
            and (pending is not None) is (status is Status.PENDING_MODERATION)
            and (not active or status is Status.APPROVED)
            and public is (active and not restricted)
        )
        listing = replace(
            EDITABLE, **{item.name: getattr(state, item.name) for item in fields(State)}
        )
        assert validate.is_valid_listing_state(state) is expected, state
        assert validate.is_valid_editable_listing(listing) is expected, listing


def test_edit_result_truth_table() -> None:
    for state, material, invalidated in product(
        (STATE, replace(STATE, status=Status.REJECTED), APPROVED, PENDING),
        (False, True),
        (False, True),
    ):
        listing = replace(
            EDITABLE, **{item.name: getattr(state, item.name) for item in fields(State)}
        )
        expected = (
            state.status is not Status.PENDING_MODERATION
            and (not material or state.status is Status.DRAFT)
            and (not invalidated or material)
        )
        result = EditResult(listing, material, invalidated)
        assert (
            validate.is_valid_edit_result(result, expected_listing_id=LISTING)
            is expected
        ), result


@pytest.mark.parametrize(
    "value",
    (
        object(),
        object.__new__(EditResult),
        EditResult(object.__new__(Editable), False, False),
        forge(EditResult(EDITABLE, False, False), is_material_change=0),
        forge(EditResult(EDITABLE, False, False), approval_invalidated=0),
        EditResult(replace(EDITABLE, listing_id=OWNER), False, False),
    ),
)
def test_edit_result_rejects_malformed_values(value: object) -> None:
    assert not validate.is_valid_edit_result(value, expected_listing_id=LISTING)


@pytest.mark.parametrize(
    "updates",
    (
        {"submission_id": object.__new__(UUID)},
        {"listing_id": OWNER},
        {"owner_user_id": LISTING},
        {"content_version": 2},
        {"content_version": True},
        {"submitted_at": LATER + timedelta(seconds=1)},
        {"submitted_at": NOW.replace(tzinfo=None)},
        {"status": SubmissionStatus.PENDING},
        {"status": "WITHDRAWN"},
        {"is_public": True},
        {"is_public": 0},
        {"content": object.__new__(Content)},
    ),
)
def test_withdrawal_rejects_malformed_or_unrelated_submissions(
    updates: dict[str, object],
) -> None:
    assert_withdrawal(Withdrawal(STATE, forge(SUBMITTED, **updates)), False)


@pytest.mark.parametrize(
    "updates",
    (
        {"title": ""},
        {"description": "  "},
        {"rental_terms": ""},
        {"category": "TOOLS"},
        {"photos": ["photo"]},
        {"photos": (1,)},
    ),
)
def test_withdrawal_checks_submitted_content(updates: dict[str, object]) -> None:
    assert_snapshot(**updates)


def test_withdrawal_listing_and_submission_agree() -> None:
    assert_withdrawal(Withdrawal(STATE, SUBMITTED), True)
    assert_withdrawal(
        Withdrawal(replace(STATE, is_restricted=True, updated_at=NOW), SUBMITTED), True
    )
    assert_withdrawal(Withdrawal(STATE, SUBMITTED), False, OWNER)
    for state in (
        PENDING,
        PUBLIC,
        replace(STATE, status=Status.REJECTED),
        replace(STATE, active_submission_id=SUBMISSION),
        object.__new__(State),
    ):
        assert_withdrawal(Withdrawal(state, SUBMITTED), False)
    for result in (
        object(),
        object.__new__(Withdrawal),
        forge(Withdrawal(STATE, SUBMITTED), submission=object()),
        Withdrawal(STATE, object.__new__(Submission)),
    ):
        assert_withdrawal(result, False)


class BadOffset(tzinfo):
    def tzname(self, dt: datetime | None) -> str:
        return "Invalid"

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        raise InvalidOperation


def test_boolean_validators_fail_closed_on_uninitialized_and_invalid_timestamps() -> (
    None
):
    bad_time = NOW.replace(tzinfo=BadOffset())
    assert not validate.is_valid_listing_state(object.__new__(State))
    assert not validate.is_valid_editable_listing(object.__new__(Editable))
    assert not validate.is_valid_editable_listing(STATE)
    assert not validate.is_valid_listing_state(EDITABLE)
    assert not validate.is_valid_listing_state(replace(STATE, updated_at=bad_time))
    assert not validate.is_valid_editable_listing(
        replace(EDITABLE, created_at=bad_time)
    )
    assert_withdrawal(
        Withdrawal(STATE, replace(SUBMITTED, submitted_at=bad_time)), False
    )


@pytest.mark.parametrize(
    "operation, state, audit_rule",
    (
        (Operation.OWNER_UNPUBLISH, APPROVED, "none"),
        (Operation.ADMIN_UNPUBLISH, APPROVED, "changed"),
        (Operation.REPUBLISH, PUBLIC, "none"),
        (
            Operation.RESTRICT,
            replace(PUBLIC, is_restricted=True, is_public_eligible=False),
            "changed",
        ),
        (Operation.RESTRICT, replace(PENDING, is_restricted=True), "changed"),
        (Operation.UNRESTRICT, PUBLIC, "changed"),
        (Operation.UNRESTRICT, APPROVED, "changed"),
        (Operation.UNRESTRICT, PENDING, "changed"),
    ),
)
def test_availability_result_audit_matrix(
    operation: Operation,
    state: State,
    audit_rule: str,
) -> None:
    for changed, audit in product((False, True), (None, AUDIT)):
        result = Availability(state, changed, audit)
        expected = (audit is not None) is (changed and audit_rule == "changed")
        assert (
            validate.is_valid_availability_result(
                result, expected_listing_id=LISTING, operation=operation
            )
            is expected
        )


@pytest.mark.parametrize(
    "operation, state",
    (
        (Operation.OWNER_UNPUBLISH, STATE),
        (Operation.OWNER_UNPUBLISH, PUBLIC),
        (Operation.ADMIN_UNPUBLISH, STATE),
        (Operation.ADMIN_UNPUBLISH, PUBLIC),
        (Operation.REPUBLISH, APPROVED),
        (Operation.REPUBLISH, STATE),
        (
            Operation.REPUBLISH,
            replace(PUBLIC, is_restricted=True, is_public_eligible=False),
        ),
        (Operation.RESTRICT, PUBLIC),
        (Operation.RESTRICT, replace(PUBLIC, is_restricted=True)),
        (Operation.UNRESTRICT, replace(STATE, is_restricted=True)),
        (Operation.UNRESTRICT, replace(STATE, is_public_eligible=True)),
        (Operation.EDIT, APPROVED),
        (Operation.WITHDRAW, APPROVED),
        (cast("Operation", "OWNER_UNPUBLISH"), APPROVED),
    ),
)
def test_availability_rejects_wrong_state_or_operation(
    operation: Operation, state: State
) -> None:
    assert not validate.is_valid_availability_result(
        Availability(state, False, None),
        expected_listing_id=LISTING,
        operation=operation,
    )


@pytest.mark.parametrize(
    "result",
    (
        object(),
        object.__new__(Availability),
        Availability(object.__new__(State), True, None),
        forge(Availability(APPROVED, True, None), changed=1),
        forge(Availability(APPROVED, True, None), audit_id=str(AUDIT)),
        Availability(APPROVED, True, object.__new__(UUID)),
        Availability(replace(APPROVED, listing_id=OWNER), True, None),
    ),
)
def test_availability_rejects_malformed_result(result: object) -> None:
    assert not validate.is_valid_availability_result(
        result, expected_listing_id=LISTING, operation=Operation.OWNER_UNPUBLISH
    )


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_marketplace_admin_unpublishing_own_listing_uses_owner_contract() -> None:
    tests = Path(__file__).parents[3] / "marketplace/tests/http"
    fixtures = run_path(str(tests / "test_lifecycle_http.py"))
    store = fixtures["scenario"]("unpublish")
    core = fixtures["CORE"]
    store.grants[core["OWNER_ID"]] = replace(
        store.grants[core["MODERATOR_ID"]], user_id=core["OWNER_ID"]
    )
    response = await fixtures["send"](store, "unpublish", actor=fixtures["OWNER"])
    assert response.status_code == 200
    raw = response.json()
    listing = raw["listing"]
    assert listing["status"] == "APPROVED"
    assert listing["is_active"] is listing["is_public_eligible"] is False
    assert raw["changed"] is True and raw["audit_id"] is None
    listing_id = UUID(fixtures["LISTING"])
    state = State(
        **(
            listing
            | {
                "listing_id": UUID(listing["listing_id"]),
                "owner_user_id": UUID(listing["owner_user_id"]),
                "status": Status(listing["status"]),
                "updated_at": datetime.fromisoformat(listing["updated_at"]),
            }
        )
    )
    result = Availability(state, raw["changed"], raw["audit_id"])
    assert validate.is_valid_availability_result(
        result, expected_listing_id=listing_id, operation=Operation.OWNER_UNPUBLISH
    )
    assert not validate.is_valid_availability_result(
        result, expected_listing_id=listing_id, operation=Operation.ADMIN_UNPUBLISH
    )
