"""Authenticated lifecycle requests and hostile Marketplace wire responses."""

import asyncio
import json
from collections.abc import Mapping, Sequence
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.identity.profile_contract import GatewayUnset
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import lifecycle_contract as lifecycle
from telegram_gateway.listings.infrastructure.lifecycle_client import (
    HttpListingLifecycleGatewayClient as Client,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)
from telegram_gateway.logging import (
    CorrelationIdFilter,
    active_correlation_id,
    bind_correlation_id,
    reset_correlation_id,
)

pytestmark = pytest.mark.anyio
SETTINGS = MarketplaceClientSettings(
    "https://marketplace.test", "fixture-service-token"
)
ACTOR = Actor(123, "test_owner")
LISTING, OWNER, CITY, SUBMISSION, AUDIT = (UUID(int=n) for n in range(1, 6))
TRACE = "request.trace"
CORRELATION = "X-Correlation-Id"
REASON = "private administrative reason"
PRIVATE = "private wire diagnostics"
LATITUDE, LONGITUDE = "52.339321", "35.351123"
STAMP = "2026-12-15T10:00:00Z"
BASE = "/api/v1/listings"
DETAIL = f"{BASE}/{LISTING}"
ADMIN = f"/api/v1/moderation/listings/{LISTING}"
STATE = {
    "listing_id": str(LISTING),
    "owner_user_id": str(OWNER),
    "status": "DRAFT",
    "content_version": 1,
    "approved_content_version": None,
    "is_active": False,
    "is_restricted": False,
    "is_public_eligible": False,
    "active_submission_id": None,
    "updated_at": STAMP,
}
APPROVED = {**STATE, "status": "APPROVED", "approved_content_version": 1}
ACTIVE = {**APPROVED, "is_active": True, "is_public_eligible": True}
RESTRICTED = {**APPROVED, "is_restricted": True}
SUMMARY = {
    **STATE,
    "created_at": STAMP,
    "title": "Drill",
    "is_ready_for_submission": True,
}
PRICE = {"amount": "10.00", "currency": "RUB", "period_unit": "DAY"}
LOCATION = {"city_id": str(CITY), "has_coordinates": True}
CONTACT = {
    "mode": "IN_BOT_ONLY",
    "share_telegram_username": False,
    "share_phone": False,
    "share_email": False,
}
CONTENT = {
    "title": "Drill",
    "description": "Cordless",
    "rental_terms": "Return charged",
    "category": "TOOLS",
    "price": PRICE,
    "location": LOCATION,
    "contact_preferences": CONTACT,
    "photos": ["photo-1"],
}
EDITABLE = {
    **STATE,
    **CONTENT,
    "is_ready_for_submission": True,
    "missing_submission_fields": [],
    "created_at": STAMP,
}
EDIT = {"listing": EDITABLE, "is_material_change": False, "approval_invalidated": False}
WITHDRAWAL = {
    "listing": STATE,
    "submission": {
        "submission_id": str(SUBMISSION),
        "listing_id": str(LISTING),
        "owner_user_id": str(OWNER),
        "content_version": 1,
        "status": "WITHDRAWN",
        "is_public": False,
        "submitted_at": STAMP,
        "content": CONTENT,
    },
}
PRICE_REQUEST = draft.GatewayPrice(
    "10.00", draft.GatewayCurrency.RUB, draft.GatewayRentalPeriodUnit.DAY
)
EDIT_REQUEST = draft.Edit(
    description=None,
    rental_terms=None,
    price=PRICE_REQUEST,
    photos=(),
    location=draft.GatewayLocationInput(
        CITY, draft.GatewayCoordinates(LATITUDE, LONGITUDE)
    ),
)
RESTRICT = lifecycle.Restrict(LISTING, REASON)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def page(
    listings: Sequence[Mapping[str, object]], **fields: object
) -> dict[str, object]:
    return {"listings": listings, "has_more": False, "limit": 20, "offset": 0, **fields}


def availability(
    listing: Mapping[str, object], audit_id: UUID | None = None
) -> dict[str, object]:
    return {
        "listing": listing,
        "changed": True,
        "audit_id": str(audit_id) if audit_id else None,
    }


def assert_error(error: GatewayContractError, code: Code, trace: str = TRACE) -> None:
    assert error.code is code
    assert error.correlation_id == trace
    assert error.__cause__ is error.__context__ is None


@pytest.mark.parametrize(
    ("name", "args", "kwargs", "method", "path", "params", "payload", "body"),
    [
        (
            "list_own_listings",
            (),
            {},
            "GET",
            BASE,
            {"limit": "20", "offset": "0"},
            None,
            page([SUMMARY]),
        ),
        (
            "list_own_listings",
            (),
            {"status": Status.DRAFT, "limit": 1, "offset": 3},
            "GET",
            BASE,
            {"status": "DRAFT", "limit": "1", "offset": "3"},
            None,
            page([SUMMARY], limit=1, offset=3, has_more=True),
        ),
        ("get_own_listing", (LISTING,), {}, "GET", DETAIL, {}, None, EDITABLE),
        ("get_admin_listing_state", (LISTING,), {}, "GET", ADMIN, {}, None, STATE),
        (
            "edit_listing",
            (LISTING, EDIT_REQUEST),
            {},
            "PATCH",
            DETAIL,
            {},
            {
                "description": None,
                "rental_terms": None,
                "price": PRICE,
                "photos": [],
                "location": {
                    "city_id": str(CITY),
                    "coordinates": {"latitude": LATITUDE, "longitude": LONGITUDE},
                },
            },
            EDIT,
        ),
        (
            "withdraw_submission",
            (LISTING,),
            {},
            "POST",
            DETAIL + "/submissions/withdraw",
            {},
            {},
            WITHDRAWAL,
        ),
        (
            "unpublish_listing",
            (lifecycle.Unpublish(LISTING),),
            {},
            "POST",
            DETAIL + "/unpublish",
            {},
            {},
            availability(APPROVED),
        ),
        (
            "unpublish_listing",
            (lifecycle.Unpublish(LISTING, REASON),),
            {},
            "POST",
            DETAIL + "/unpublish",
            {},
            {"reason": REASON},
            availability(APPROVED, AUDIT),
        ),
        (
            "republish_listing",
            (LISTING,),
            {},
            "POST",
            DETAIL + "/republish",
            {},
            {},
            availability(ACTIVE),
        ),
        (
            "restrict_listing",
            (RESTRICT,),
            {},
            "POST",
            ADMIN + "/restrict",
            {},
            {"reason": REASON},
            availability(RESTRICTED, AUDIT),
        ),
        (
            "unrestrict_listing",
            (RESTRICT,),
            {},
            "POST",
            ADMIN + "/unrestrict",
            {},
            {"reason": REASON},
            availability(APPROVED, AUDIT),
        ),
    ],
)
async def test_exact_request_and_valid_response(
    name: str,
    args: tuple[object, ...],
    kwargs: dict[str, object],
    method: str,
    path: str,
    params: dict[str, str],
    payload: object,
    body: object,
) -> None:
    attempts = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        assert request.method == method
        assert request.url.path == path
        assert dict(request.url.params) == params
        assert request.headers["Authorization"] == f"Bearer {SETTINGS.service_token}"
        assert request.headers["Accept"] == "application/json"
        assert request.headers["X-Actor-Telegram-User-Id"] == "123"
        assert request.headers["X-Actor-Telegram-Username"] == "test_owner"
        assert request.headers[CORRELATION] == TRACE
        if payload is None:
            assert request.content == b""
        else:
            assert json.loads(request.content) == payload
        return httpx.Response(
            200, json=body, headers={"Content-Type": "Application/JSON; charset=utf-8"}
        )

    async with Client(SETTINGS, transport=httpx.MockTransport(respond)) as client:
        result = await getattr(client, name)(
            ACTOR, *args, **kwargs, correlation_id=TRACE
        )
    assert len(attempts) == 1
    if name == "list_own_listings":
        assert result.listings[0].listing_id == LISTING
        assert result.listings[0].status is Status.DRAFT
    else:
        selected = getattr(result, "listing", result)
        assert selected.listing_id == LISTING


def forged_price(
    *,
    currency: draft.GatewayCurrency = draft.GatewayCurrency.RUB,
    period_unit: draft.GatewayRentalPeriodUnit = draft.GatewayRentalPeriodUnit.DAY,
) -> draft.GatewayPrice:
    return draft.GatewayPrice("10.00", currency, period_unit)


@pytest.mark.parametrize(
    ("name", "actor", "args", "kwargs", "code"),
    [
        ("get_own_listing", object.__new__(Actor), (LISTING,), {}, Code.ACTOR_MISMATCH),
        ("get_own_listing", None, ("bad",), {}, Code.ACTOR_MISMATCH),
        ("get_own_listing", ACTOR, (str(LISTING),), {}, Code.VALIDATION_ERROR),
        (
            "get_admin_listing_state",
            ACTOR,
            (object.__new__(UUID),),
            {},
            Code.VALIDATION_ERROR,
        ),
        ("withdraw_submission", ACTOR, (None,), {}, Code.VALIDATION_ERROR),
        (
            "list_own_listings",
            ACTOR,
            (),
            {"status": object.__new__(Status)},
            Code.VALIDATION_ERROR,
        ),
        ("list_own_listings", ACTOR, (), {"status": "DRAFT"}, Code.VALIDATION_ERROR),
        *[
            ("list_own_listings", ACTOR, (), {key: value}, Code.VALIDATION_ERROR)
            for key, value in (
                ("limit", 0),
                ("limit", 51),
                ("limit", True),
                ("offset", -1),
                ("offset", 2**63),
                ("offset", False),
            )
        ],
        *[
            ("edit_listing", ACTOR, (LISTING, value), {}, Code.VALIDATION_ERROR)
            for value in (
                draft.Edit(category=object.__new__(draft.GatewayListingCategory)),
                draft.Edit(
                    price=forged_price(currency=object.__new__(draft.GatewayCurrency))
                ),
                draft.Edit(
                    price=forged_price(
                        period_unit=object.__new__(draft.GatewayRentalPeriodUnit)
                    )
                ),
                draft.Edit(
                    contact_preferences=draft.GatewayContactPreferences(
                        mode=object.__new__(draft.GatewayContactMode)
                    )
                ),
                draft.Edit(title="Drill", description=object.__new__(GatewayUnset)),
                draft.Edit(price=object.__new__(draft.GatewayPrice)),
                draft.Edit(location=object.__new__(draft.GatewayLocationInput)),
                draft.Edit(
                    contact_preferences=object.__new__(draft.GatewayContactPreferences)
                ),
                object.__new__(draft.Edit),
                draft.Edit(title="\ud800"),
            )
        ],
        (
            "unpublish_listing",
            ACTOR,
            (object.__new__(lifecycle.Unpublish),),
            {},
            Code.VALIDATION_ERROR,
        ),
        ("unpublish_listing", ACTOR, (None,), {}, Code.VALIDATION_ERROR),
        (
            "restrict_listing",
            ACTOR,
            (object.__new__(lifecycle.Restrict),),
            {},
            Code.VALIDATION_ERROR,
        ),
        ("unrestrict_listing", ACTOR, (None,), {}, Code.VALIDATION_ERROR),
    ],
)
async def test_pre_network_validation(
    name: str,
    actor: object,
    args: tuple[object, ...],
    kwargs: dict[str, object],
    code: Code,
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        pytest.fail("Validation must precede network I/O")

    async with Client(SETTINGS, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(GatewayContractError) as caught:
            await getattr(client, name)(actor, *args, **kwargs, correlation_id=TRACE)
    assert_error(caught.value, code)


@pytest.mark.parametrize(
    ("name", "args", "body"),
    [
        ("get_own_listing", (LISTING,), {**EDITABLE, "internal_note": PRIVATE}),
        (
            "get_own_listing",
            (LISTING,),
            {**EDITABLE, "location": {**LOCATION, "private_latitude": LATITUDE}},
        ),
        (
            "get_own_listing",
            (LISTING,),
            {**EDITABLE, "location": {**LOCATION, "private_longitude": LONGITUDE}},
        ),
        (
            "get_own_listing",
            (LISTING,),
            {**EDITABLE, "location": {**LOCATION, "has_coordinates": 1}},
        ),
        (
            "get_own_listing",
            (LISTING,),
            {**EDITABLE, "price": {**PRICE, "amount": "10,00"}},
        ),
        ("get_own_listing", (LISTING,), {**EDITABLE, "price": {**PRICE, "amount": 10}}),
        (
            "get_own_listing",
            (LISTING,),
            {**EDITABLE, "price": {**PRICE, "extra": PRIVATE}},
        ),
        ("get_own_listing", (LISTING,), {**EDITABLE, "category": "INVALID"}),
        ("get_own_listing", (LISTING,), {**EDITABLE, "category": 1}),
        ("get_own_listing", (LISTING,), {**EDITABLE, "listing_id": OWNER.hex}),
        ("get_own_listing", (LISTING,), {**EDITABLE, "listing_id": str(OWNER)}),
        ("get_admin_listing_state", (LISTING,), {**STATE, "listing_id": str(OWNER)}),
        (
            "get_admin_listing_state",
            (LISTING,),
            {**STATE, "updated_at": "2026-12-15T12:00:00+02:00"},
        ),
        ("get_admin_listing_state", (LISTING,), {**STATE, "updated_at": "2026-12-15"}),
        ("get_admin_listing_state", (LISTING,), {**STATE, "status": "APPROVED"}),
        ("list_own_listings", (), {**page([]), "listings": {}}),
        ("list_own_listings", (), page([], extra=1)),
        ("list_own_listings", (), page([SUMMARY], limit=19)),
        ("list_own_listings", (), page([SUMMARY], offset=1)),
        *[
            ("list_own_listings", (), page([{**SUMMARY, field: value}]))
            for field, value in (
                ("category", "TOOLS"),
                ("price", PRICE),
                ("city_id", str(CITY)),
                ("title", ""),
                ("content_version", True),
            )
        ],
        (
            "list_own_listings",
            (),
            page([SUMMARY, {**SUMMARY, "created_at": "2026-12-14T10:00:00Z"}]),
        ),
        (
            "list_own_listings",
            (),
            page([SUMMARY, {**SUMMARY, "listing_id": str(UUID(int=9))}]),
        ),
        (
            "list_own_listings",
            (),
            page(
                [
                    SUMMARY,
                    {
                        **SUMMARY,
                        "listing_id": str(UUID(int=0)),
                        "owner_user_id": str(CITY),
                    },
                ]
            ),
        ),
        (
            "edit_listing",
            (LISTING, EDIT_REQUEST),
            {**EDIT, "approval_invalidated": True},
        ),
        ("withdraw_submission", (LISTING,), {**WITHDRAWAL, "listing": APPROVED}),
        ("republish_listing", (LISTING,), availability(APPROVED)),
        ("restrict_listing", (RESTRICT,), availability(RESTRICTED)),
        (
            "unrestrict_listing",
            (RESTRICT,),
            availability(APPROVED, AUDIT) | {"changed": False},
        ),
    ],
)
async def test_rejects_malformed_lifecycle_responses(
    name: str,
    args: tuple[object, ...],
    body: object,
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body, headers={CORRELATION: "response.trace"})

    async with Client(SETTINGS, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(GatewayContractError) as caught:
            await getattr(client, name)(ACTOR, *args, correlation_id=TRACE)
    assert_error(caught.value, Code.INVALID_RESPONSE, "response.trace")


def error_body(code: str, trace: str = TRACE) -> bytes:
    return json.dumps(
        {"error": {"code": code, "correlation_id": trace, "message": PRIVATE}}
    ).encode()


@pytest.mark.parametrize(
    ("status", "media", "header", "content", "code"),
    [
        (200, "text/plain", None, json.dumps(STATE).encode(), Code.INVALID_RESPONSE),
        (200, None, None, json.dumps(STATE).encode(), Code.INVALID_RESPONSE),
        (200, "application/json", None, b'{"a":1,"a":2}', Code.INVALID_RESPONSE),
        (200, "application/json", None, b'{"a":NaN}', Code.INVALID_RESPONSE),
        (200, "application/json", None, b'{"a":Infinity}', Code.INVALID_RESPONSE),
        (
            200,
            "application/json",
            None,
            b"[" * 1500 + b"]" * 1500,
            Code.INVALID_RESPONSE,
        ),
        (
            302,
            "application/json",
            TRACE,
            error_body("FORBIDDEN"),
            Code.INVALID_RESPONSE,
        ),
        (
            201,
            "application/json",
            TRACE,
            json.dumps(STATE).encode(),
            Code.INVALID_RESPONSE,
        ),
        (
            500,
            "application/json",
            TRACE,
            error_body("FORBIDDEN"),
            Code.INVALID_RESPONSE,
        ),
        (403, "application/json", None, error_body("FORBIDDEN"), Code.INVALID_RESPONSE),
        (
            403,
            "application/json",
            "unsafe header",
            error_body("FORBIDDEN"),
            Code.INVALID_RESPONSE,
        ),
        (
            403,
            "application/json",
            "other.trace",
            error_body("FORBIDDEN"),
            Code.INVALID_RESPONSE,
        ),
        (
            403,
            "application/json",
            TRACE,
            b'{"error":{"code":"FORBIDDEN","code":"FORBIDDEN"}}',
            Code.INVALID_RESPONSE,
        ),
        (403, "application/json", TRACE, b'{"error":[]}', Code.INVALID_RESPONSE),
        (403, "application/json", TRACE, error_body("FORBIDDEN"), Code.FORBIDDEN),
        (
            500,
            "application/json",
            "other.trace",
            error_body("UNAVAILABLE", "other.trace"),
            Code.UNAVAILABLE,
        ),
    ],
)
async def test_http_and_json_failure_boundaries(
    status: int,
    media: str | None,
    header: str | None,
    content: bytes,
    code: Code,
) -> None:
    headers = {"Location": "https://[bad"} if status == 302 else {}
    if media is not None:
        headers["Content-Type"] = media
    if header is not None:
        headers[CORRELATION] = header
    response = httpx.Response(status, content=content, headers=headers)
    attempts = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return response

    async with Client(SETTINGS, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.get_admin_listing_state(ACTOR, LISTING, correlation_id=TRACE)
    assert_error(
        caught.value, code, "other.trace" if header == "other.trace" else TRACE
    )
    assert "Location" not in response.headers
    assert len(attempts) == 1
    assert PRIVATE not in str(caught.value)


@pytest.mark.parametrize("given", [None, "unsafe trace\n", "-", TRACE])
async def test_correlation_and_username_omission(given: str | None) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert "X-Actor-Telegram-Username" not in request.headers
        trace = request.headers[CORRELATION]
        if given in ("-", TRACE):
            assert trace == given
        else:
            generated = UUID(trace)
            assert generated.version == 4 and str(generated) == trace
        return httpx.Response(200, json=STATE)

    token = bind_correlation_id("outer")
    try:
        async with Client(SETTINGS, transport=httpx.MockTransport(respond)) as client:
            await client.get_admin_listing_state(
                Actor(123), LISTING, correlation_id=given
            )
        assert active_correlation_id() == "outer"
    finally:
        reset_correlation_id(token)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout,
        httpx.ConnectError,
        httpx.RemoteProtocolError,
        httpx.InvalidURL,
        None,
    ],
)
async def test_single_attempt_and_sanitized_logging(
    failure: type[Exception] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = []
    rich_diagnostics = (
        f"{PRIVATE} {REASON} {LATITUDE} {LONGITUDE} {SETTINGS.service_token}"
    )

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if failure is not None:
            raise failure(rich_diagnostics)
        return httpx.Response(
            200,
            json={"private": rich_diagnostics},
            headers={CORRELATION: "response.trace"},
        )

    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    token = bind_correlation_id("outer")
    try:
        async with Client(SETTINGS, transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(GatewayContractError) as caught:
                await client.restrict_listing(ACTOR, RESTRICT, correlation_id=TRACE)
        assert active_correlation_id() == "outer"
    finally:
        reset_correlation_id(token)
        caplog.handler.removeFilter(trace_filter)
    code, trace = (
        (Code.INVALID_RESPONSE, "response.trace")
        if failure is None
        else (Code.UNAVAILABLE, TRACE)
    )
    assert_error(caught.value, code, trace)
    assert len(attempts) == 1
    [record] = [
        entry for entry in caplog.records if entry.name.startswith("telegram_gateway.")
    ]
    assert f"operation=restrict_listing error_code={code.value}" in record.getMessage()
    assert vars(record)["correlation_id"] == trace
    assert record.exc_info is None
    if failure is not None:
        assert f"failure_type={failure.__name__}" in record.getMessage()
    for secret in (PRIVATE, REASON, LATITUDE, LONGITUDE, SETTINGS.service_token):
        assert secret not in caplog.text
        assert secret not in repr(caught.value)


@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError, ValueError])
async def test_transport_propagates_unexpected_failures(
    failure: type[BaseException],
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        raise failure

    async with Client(SETTINGS, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(failure):
            await client.get_own_listing(ACTOR, LISTING)


async def test_default_transport_disables_retries_and_closes() -> None:
    transport = httpx.AsyncHTTPTransport(retries=0)
    with (
        patch.object(httpx, "AsyncHTTPTransport", return_value=transport) as factory,
        patch.object(transport, "aclose", wraps=transport.aclose) as close,
    ):
        client = Client(SETTINGS)
        factory.assert_called_once_with(retries=0)
        await client.aclose()
        close.assert_awaited_once_with()


async def test_contract_error_clears_an_active_outer_exception() -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(PRIVATE)

    async with Client(SETTINGS, transport=httpx.MockTransport(respond)) as client:
        try:
            raise OSError(PRIVATE)
        except OSError:
            with pytest.raises(GatewayContractError) as caught:
                await client.get_own_listing(ACTOR, LISTING, correlation_id=TRACE)
            assert_error(caught.value, Code.UNAVAILABLE)
