"""Authenticated city catalog and private listing draft wire tests."""

import json
import logging
from collections.abc import Iterator
from dataclasses import replace
from io import StringIO
from typing import cast
from uuid import UUID

import httpx
import pytest

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings.infrastructure.draft_client import (
    HttpListingDraftGatewayClient,
)
from telegram_gateway.listings.infrastructure.draft_parsing import (
    parse_city_catalog,
    parse_draft,
    parse_draft_list,
)
from telegram_gateway.logging import configure_gateway_logging

pytestmark = pytest.mark.anyio
SETTINGS = MarketplaceClientSettings("https://drafts.test", "fake-draft-token", 2)
CITIES = "/api/v1/discovery/cities"
DRAFTS = "/api/v1/listings/drafts"
ACTOR = Actor(42, "owner")
LISTING = UUID("a2700ced-6308-492e-991b-a65be9989a21")
OWNER = UUID(int=42)
CITY = UUID("f63c893c-cce9-4925-8744-cfaec414537a")
TRACE_HEADER = "X-Correlation-Id"
TRACE = "draft-trace.42"
TITLE = "private-draft-title"
DESCRIPTION = "private-draft-description"
TERMS = "private-rental-terms"
PHOTO = "private-photo-id"
QUERY = "Железногорск"
LATITUDE, LONGITUDE = "55.751233", "37.612345"
PRICE = {"amount": "9999999999999999.99", "currency": "RUB", "period_unit": "DAY"}
CONTACT = {
    "mode": "IN_BOT_AND_DIRECT",
    "share_telegram_username": True,
    "share_phone": False,
    "share_email": True,
}
LOCATION = {"city_id": str(CITY), "has_coordinates": True}
CITY_RESULT = {
    "city_id": str(CITY),
    "country_code": "RU",
    "name_ru": QUERY,
    "region_name": "Курская область",
    "label": "Железногорск, Курская область",
}
DRAFT_RESULT = {
    "listing_id": str(LISTING),
    "owner_user_id": str(OWNER),
    "status": "DRAFT",
    "is_public": False,
    "is_ready_for_submission": True,
    "missing_submission_fields": [],
    "title": TITLE,
    "description": DESCRIPTION,
    "rental_terms": TERMS,
    "category": "TOOLS",
    "price": PRICE,
    "location": LOCATION,
    "contact_preferences": CONTACT,
    "photos": [PHOTO],
    "created_at": "2026-12-13T00:00:00Z",
    "updated_at": "2026-12-13T00:00:00Z",
}
CREATE = draft.Create(
    title=TITLE,
    description=DESCRIPTION,
    rental_terms=TERMS,
    category=draft.GatewayListingCategory.TOOLS,
    price=draft.GatewayPrice(
        "9999999999999999,99",
        draft.GatewayCurrency.RUB,
        draft.GatewayRentalPeriodUnit.DAY,
    ),
    location=draft.GatewayLocationInput(
        CITY, draft.GatewayCoordinates(LATITUDE, LONGITUDE)
    ),
    contact_preferences=draft.GatewayContactPreferences(
        draft.GatewayContactMode.IN_BOT_AND_DIRECT,
        share_telegram_username=True,
        share_email=True,
    ),
    photos=(PHOTO,),
)
DRAFT = draft.Draft(
    LISTING,
    OWNER,
    TITLE,
    is_ready_for_submission=True,
    description=DESCRIPTION,
    rental_terms=TERMS,
    category=CREATE.category,
    price=CREATE.price,
    location=draft.GatewayDraftLocation(CITY, True),
    contact_preferences=draft.GatewayContactPreferences(
        draft.GatewayContactMode.IN_BOT_AND_DIRECT,
        share_telegram_username=True,
        share_email=True,
    ),
    photos=(PHOTO,),
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def operational_log() -> Iterator[StringIO]:
    names = ("telegram_gateway", "httpx", "httpcore", "aiogram.event")
    levels = {name: logging.getLogger(name).level for name in names}
    stream = StringIO()
    logger = configure_gateway_logging(stream=stream)
    try:
        yield stream
    finally:
        for handler in logger.handlers.copy():
            if getattr(handler, "stream", None) is stream:
                logger.removeHandler(handler)
                handler.close()
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)


def _assert_headers(
    request: httpx.Request, *, username: str | None = "owner", trace: str = TRACE
) -> None:
    assert request.url.host == "drafts.test"
    assert request.headers["Authorization"] == f"Bearer {SETTINGS.service_token}"
    assert request.headers["Accept"] == "application/json"
    assert request.headers["X-Actor-Telegram-User-Id"] == "42"
    assert request.headers.get("X-Actor-Telegram-Username") == username
    assert request.headers[TRACE_HEADER] == trace
    assert request.extensions["timeout"] == dict.fromkeys(
        ("connect", "read", "write", "pool"), 2
    )


async def test_catalog_request_and_exact_city_record() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        _assert_headers(request)
        assert (request.method, request.url.path, request.content) == (
            "GET",
            CITIES,
            b"",
        )
        assert dict(request.url.params) == {"query": QUERY, "country_code": "RU"}
        return httpx.Response(200, json={"cities": [CITY_RESULT]})

    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        cities = await client.list_cities(
            ACTOR, query=QUERY, country_code="RU", correlation_id=TRACE
        )
    assert cities == (
        draft.City(
            CITY, "RU", QUERY, "Курская область", "Железногорск, Курская область"
        ),
    )


@pytest.mark.parametrize(
    ("trace", "query", "params"),
    [(None, None, {}), ("unsafe\n", QUERY, {"query": QUERY})],
)
async def test_catalog_omits_unsupplied_filters_and_generates_trace(
    trace: str | None, query: str | None, params: dict[str, str]
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        generated = request.headers[TRACE_HEADER]
        assert UUID(generated).version == 4
        assert str(UUID(generated)) == generated
        _assert_headers(request, username=None, trace=generated)
        assert dict(request.url.params) == params
        return httpx.Response(200, json={"cities": []})

    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        assert (
            await client.list_cities(Actor(42), query=query, correlation_id=trace) == ()
        )


@pytest.mark.parametrize(
    ("request_dto", "payload"),
    [
        (
            CREATE,
            {
                "title": TITLE,
                "description": DESCRIPTION,
                "rental_terms": TERMS,
                "category": "TOOLS",
                "price": PRICE,
                "location": {
                    "city_id": str(CITY),
                    "coordinates": {"latitude": LATITUDE, "longitude": LONGITUDE},
                },
                "contact_preferences": CONTACT,
                "photos": [PHOTO],
            },
        ),
        (draft.Create(TITLE), {"title": TITLE, "photos": []}),
        (
            draft.Create(TITLE, location=draft.GatewayLocationInput(CITY)),
            {"title": TITLE, "photos": [], "location": {"city_id": str(CITY)}},
        ),
    ],
)
async def test_create_draft_wire(
    request_dto: draft.Create, payload: dict[str, object]
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        _assert_headers(request)
        assert (request.method, request.url.path) == ("POST", DRAFTS)
        assert not request.url.query
        assert json.loads(request.content) == payload
        return httpx.Response(201, json=DRAFT_RESULT)

    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        assert (
            await client.create_draft(ACTOR, request_dto, correlation_id=TRACE) == DRAFT
        )


@pytest.mark.parametrize("detail", [False, True])
async def test_read_draft_wire(detail: bool) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        _assert_headers(request)
        assert request.method == "GET"
        assert request.url.path == (f"{DRAFTS}/{LISTING}" if detail else DRAFTS)
        assert request.content == request.url.query == b""
        body = DRAFT_RESULT if detail else {"drafts": [DRAFT_RESULT]}
        return httpx.Response(200, json=body)

    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        if detail:
            assert (
                await client.get_own_draft(ACTOR, LISTING, correlation_id=TRACE)
                == DRAFT
            )
        else:
            assert await client.list_own_drafts(ACTOR, correlation_id=TRACE) == (DRAFT,)


@pytest.mark.parametrize(
    ("request_dto", "payload"),
    [
        (draft.Edit(title=TITLE, photos=()), {"title": TITLE, "photos": []}),
        (
            draft.Edit(
                description=None,
                rental_terms=None,
                category=None,
                price=None,
                location=None,
            ),
            dict.fromkeys(
                ("description", "rental_terms", "category", "price", "location")
            ),
        ),
        (
            draft.Edit(
                description=DESCRIPTION,
                rental_terms=TERMS,
                category=CREATE.category,
                price=CREATE.price,
                location=CREATE.location,
                photos=(PHOTO,),
                contact_preferences=draft.GatewayContactPreferences(
                    draft.GatewayContactMode.IN_BOT_AND_DIRECT,
                    share_telegram_username=True,
                    share_email=True,
                ),
            ),
            {
                "description": DESCRIPTION,
                "rental_terms": TERMS,
                "category": "TOOLS",
                "price": PRICE,
                "location": {
                    "city_id": str(CITY),
                    "coordinates": {"latitude": LATITUDE, "longitude": LONGITUDE},
                },
                "contact_preferences": CONTACT,
                "photos": [PHOTO],
            },
        ),
    ],
)
async def test_edit_draft_wire(
    request_dto: draft.Edit, payload: dict[str, object]
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        _assert_headers(request)
        assert (request.method, request.url.path) == ("PATCH", f"{DRAFTS}/{LISTING}")
        assert not request.url.query
        assert json.loads(request.content) == payload
        return httpx.Response(200, json=DRAFT_RESULT)

    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        assert (
            await client.edit_draft(ACTOR, LISTING, request_dto, correlation_id=TRACE)
            == DRAFT
        )


@pytest.mark.parametrize("field", tuple(DRAFT_RESULT))
def test_draft_requires_all_wire_fields(field: str) -> None:
    body = {key: value for key, value in DRAFT_RESULT.items() if key != field}
    with pytest.raises(ValueError):
        parse_draft(body)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("extra", None),
        ("status", "PENDING_MODERATION"),
        ("is_public", True),
        ("is_public", 0),
        ("is_ready_for_submission", 1),
        ("listing_id", LISTING.hex),
        ("listing_id", str(LISTING).upper()),
        ("owner_user_id", f"{{{OWNER}}}"),
        ("title", None),
        ("description", []),
        ("rental_terms", 12),
        ("category", "BAD"),
        ("price", {**PRICE, "amount": 12.5}),
        ("price", {**PRICE, "amount": 12}),
        ("price", {**PRICE, "amount": True}),
        ("price", {**PRICE, "amount": "1e2"}),
        ("price", {**PRICE, "amount": "1,23"}),
        ("price", {**PRICE, "currency": "BAD"}),
        ("price", {**PRICE, "period_unit": "BAD"}),
        ("price", {**PRICE, "extra": None}),
        ("price", {"amount": "0", "currency": "RUB"}),
        ("location", {**LOCATION, "coordinates": {}}),
        ("location", {**LOCATION, "latitude": LATITUDE}),
        ("location", {**LOCATION, "longitude": LONGITUDE}),
        ("location", {**LOCATION, "has_coordinates": 1}),
        ("location", {**LOCATION, "city_id": CITY.hex}),
        ("location", {"city_id": str(CITY)}),
        ("contact_preferences", {**CONTACT, "share_telegram_username": 1}),
        ("contact_preferences", {**CONTACT, "share_phone": "false"}),
        ("contact_preferences", {**CONTACT, "share_email": None}),
        ("contact_preferences", {**CONTACT, "mode": "BAD"}),
        ("contact_preferences", {**CONTACT, "extra": None}),
        ("contact_preferences", {"mode": "IN_BOT_ONLY"}),
        ("photos", [False]),
        ("photos", "photo"),
        ("missing_submission_fields", [""]),
        ("missing_submission_fields", [False]),
        ("missing_submission_fields", {"price": True}),
        ("created_at", ""),
        ("updated_at", 1),
    ],
)
def test_draft_rejects_malformed_fields(field: str, value: object) -> None:
    with pytest.raises(ValueError):
        parse_draft({**DRAFT_RESULT, field: value})


@pytest.mark.parametrize(
    "city",
    [
        {**CITY_RESULT, "center": {}},
        {**CITY_RESULT, "max_radius_km": 10},
        {**CITY_RESULT, "city_id": str(CITY).upper()},
        {**CITY_RESULT, "name_ru": ""},
        {**CITY_RESULT, "region_name": False},
        {key: value for key, value in CITY_RESULT.items() if key != "label"},
    ],
)
def test_city_catalog_rejects_malformed_city(city: object) -> None:
    with pytest.raises(ValueError):
        parse_city_catalog({"cities": [city]})


@pytest.mark.parametrize(
    "body", [None, [], {}, {"drafts": {}}, {"drafts": [], "extra": 1}]
)
def test_draft_list_requires_exact_envelope(body: object) -> None:
    with pytest.raises(ValueError):
        parse_draft_list(body)
    with pytest.raises(ValueError):
        parse_draft_list({"drafts": [DRAFT_RESULT, body]})


@pytest.mark.parametrize(
    "body", [None, [], {}, {"cities": {}}, {"cities": [], "extra": 1}]
)
def test_catalog_requires_exact_envelope(body: object) -> None:
    with pytest.raises(ValueError):
        parse_city_catalog(body)


def test_draft_nullable_wire_fields_and_readiness() -> None:
    body = {
        **DRAFT_RESULT,
        "is_ready_for_submission": False,
        "missing_submission_fields": ["description", "location"],
        "description": None,
        "rental_terms": None,
        "category": None,
        "price": None,
        "location": None,
        "photos": [],
        "contact_preferences": {**CONTACT, "mode": "IN_BOT_ONLY"},
    }
    assert parse_draft(body) == replace(
        DRAFT,
        is_ready_for_submission=False,
        missing_submission_fields=("description", "location"),
        description=None,
        rental_terms=None,
        category=None,
        price=None,
        location=None,
        photos=(),
        contact_preferences=draft.GatewayContactPreferences(
            share_telegram_username=True, share_email=True
        ),
    )


@pytest.mark.parametrize(
    ("status", "content", "media_type"),
    [
        (200, json.dumps(DRAFT_RESULT), "application/json"),
        (201, "upstream text", "text/plain"),
        (201, "{broken", "application/json"),
        (
            201,
            json.dumps(DRAFT_RESULT).replace('"title":', '"title": "first", "title":'),
            "application/json",
        ),
        (
            201,
            json.dumps(DRAFT_RESULT).replace('"amount":', '"amount": "0", "amount":'),
            "application/json",
        ),
        (
            201,
            json.dumps(
                {**DRAFT_RESULT, "location": {**LOCATION, "latitude": LATITUDE}}
            ),
            "application/json",
        ),
    ],
)
async def test_invalid_success_response(
    status: int, content: str, media_type: str
) -> None:
    response = httpx.Response(
        status,
        content=content,
        headers={
            "Content-Type": media_type,
            TRACE_HEADER: "reply-trace",
        },
    )
    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(GatewayContractError) as error:
            await client.create_draft(ACTOR, CREATE, correlation_id=TRACE)
    assert error.value.code is Code.INVALID_RESPONSE
    assert error.value.correlation_id == "reply-trace"


async def test_redirect_target_is_stripped_and_never_followed() -> None:
    response = httpx.Response(307, headers={"Location": "http://[malformed"})
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as error:
            await client.list_cities(ACTOR, correlation_id=TRACE)
    assert error.value.code is Code.INVALID_RESPONSE
    assert error.value.correlation_id == TRACE
    assert len(requests) == 1
    assert "location" not in response.headers
    assert response.next_request is None


@pytest.mark.parametrize(
    ("status", "wire_code", "code"),
    [
        (400, "VALIDATION_ERROR", Code.VALIDATION_ERROR),
        (401, "UNAUTHORIZED_SERVICE", Code.UNAUTHORIZED_SERVICE),
        (403, "FORBIDDEN", Code.FORBIDDEN),
        (403, "ACTOR_MISMATCH", Code.ACTOR_MISMATCH),
        (404, "NOT_FOUND", Code.NOT_FOUND),
        (404, "UNREGISTERED", Code.UNREGISTERED),
        (409, "CONFLICT", Code.CONFLICT),
        (422, "VALIDATION_ERROR", Code.VALIDATION_ERROR),
        (429, "RATE_LIMITED", Code.RATE_LIMITED),
        (500, "INTERNAL_ERROR", Code.UNAVAILABLE),
        (503, "UNAVAILABLE", Code.UNAVAILABLE),
    ],
)
async def test_remote_errors(status: int, wire_code: str, code: Code) -> None:
    response = httpx.Response(
        status,
        json={
            "error": {
                "code": wire_code,
                "message": DESCRIPTION,
                "correlation_id": "remote-trace",
            }
        },
    )
    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(GatewayContractError) as error:
            await client.get_own_draft(ACTOR, LISTING, correlation_id=TRACE)
    assert error.value.code is code
    assert error.value.correlation_id == "remote-trace"


@pytest.mark.parametrize(
    ("status", "code"), [(422, Code.VALIDATION_ERROR), (503, Code.UNAVAILABLE)]
)
async def test_non_json_error_uses_status_and_safe_trace(
    status: int, code: Code
) -> None:
    response = httpx.Response(
        status, text=DESCRIPTION, headers={TRACE_HEADER: "unsafe trace"}
    )
    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(GatewayContractError) as error:
            await client.list_own_drafts(ACTOR, correlation_id=TRACE)
    assert error.value.code is code
    assert error.value.correlation_id == TRACE


@pytest.mark.parametrize(
    "operation",
    [
        "list_cities",
        "create_draft",
        "list_own_drafts",
        "get_own_draft",
        "edit_draft",
    ],
)
async def test_operational_failure_metadata_and_privacy(
    operation: str, operational_log: StringIO, caplog: pytest.LogCaptureFixture
) -> None:
    private_values = (
        f"Bearer {SETTINGS.service_token}",
        SETTINGS.service_token,
        TITLE,
        DESCRIPTION,
        TERMS,
        PHOTO,
        QUERY,
        LATITUDE,
        LONGITUDE,
    )
    caplog.set_level(logging.INFO)
    response = httpx.Response(
        503,
        json={
            "error": {
                "code": "UNAVAILABLE",
                "message": " ".join(private_values),
                "correlation_id": "envelope-trace",
            }
        },
        headers={TRACE_HEADER: "provider-trace"},
    )
    arguments = {
        "list_cities": ((ACTOR,), {"query": QUERY}),
        "create_draft": ((ACTOR, CREATE), {}),
        "list_own_drafts": ((ACTOR,), {}),
        "get_own_draft": ((ACTOR, LISTING), {}),
        "edit_draft": ((ACTOR, LISTING, draft.Edit(location=CREATE.location)), {}),
    }
    args, kwargs = arguments[operation]
    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(GatewayContractError) as error:
            await getattr(client, operation)(*args, **kwargs, correlation_id=TRACE)
    assert error.value.correlation_id == "provider-trace"
    output = operational_log.getvalue()
    assert f"operation={operation} error_code=UNAVAILABLE" in output
    assert "correlation_id=provider-trace" in output
    for secret in private_values:
        assert secret not in output
        assert secret not in caplog.text
    assert "%D0%96" not in caplog.text


@pytest.mark.parametrize(
    ("title", "code", "failure_type"),
    [
        (TITLE, Code.UNAVAILABLE, "ReadTimeout"),
        ("\ud800", Code.VALIDATION_ERROR, "UnicodeEncodeError"),
    ],
)
async def test_transport_and_encoding_failures(
    title: str, code: Code, failure_type: str, operational_log: StringIO
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ReadTimeout(f"{request.url} {TITLE} {SETTINGS.service_token}")

    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as error:
            await client.create_draft(
                ACTOR, replace(CREATE, title=title), correlation_id=TRACE
            )
    assert error.value.code is code
    assert error.value.correlation_id == TRACE
    assert len(requests) == (1 if code is Code.UNAVAILABLE else 0)
    output = operational_log.getvalue()
    assert (
        f"operation=create_draft error_code={code.value} failure_type={failure_type}"
        in output
    )
    assert f"correlation_id={TRACE}" in output
    assert TITLE not in output
    assert SETTINGS.service_token not in output


@pytest.mark.parametrize(
    "case",
    [
        "actor-type",
        "actor-mutated",
        "id-type",
        "edit-id-type",
        "query-type",
        "country-code-type",
        "request-type",
        "create-mutated",
        "edit-mutated",
        "nested-mutated",
    ],
)
async def test_invalid_inputs_are_rejected_before_io(case: str) -> None:
    def unexpected(_: httpx.Request) -> httpx.Response:
        pytest.fail("Invalid inputs reached the transport")

    actor, create, edit = Actor(42), replace(CREATE), draft.Edit(title=TITLE)
    if case == "actor-mutated":
        object.__setattr__(actor, "telegram_user_id", True)
    elif case == "create-mutated":
        object.__setattr__(create, "photos", (True,))
    elif case == "edit-mutated":
        object.__setattr__(edit, "title", None)
    elif case == "nested-mutated":
        price = draft.GatewayPrice(
            "1", draft.GatewayCurrency.RUB, draft.GatewayRentalPeriodUnit.DAY
        )
        object.__setattr__(price, "amount", 1.0)
        create = replace(create, price=price)

    async with HttpListingDraftGatewayClient(
        SETTINGS, transport=httpx.MockTransport(unexpected)
    ) as client:
        operations = {
            "actor-type": lambda: client.list_own_drafts(
                cast(Actor, object()), correlation_id=TRACE
            ),
            "actor-mutated": lambda: client.list_own_drafts(
                actor, correlation_id=TRACE
            ),
            "id-type": lambda: client.get_own_draft(
                actor, cast(UUID, str(LISTING)), correlation_id=TRACE
            ),
            "edit-id-type": lambda: client.edit_draft(
                actor, cast(UUID, None), edit, correlation_id=TRACE
            ),
            "query-type": lambda: client.list_cities(
                actor, query=cast(str, 12), correlation_id=TRACE
            ),
            "country-code-type": lambda: client.list_cities(
                actor, country_code=cast(str, True), correlation_id=TRACE
            ),
            "request-type": lambda: client.create_draft(
                actor, cast(draft.Create, edit), correlation_id=TRACE
            ),
            "create-mutated": lambda: client.create_draft(
                actor, create, correlation_id=TRACE
            ),
            "edit-mutated": lambda: client.edit_draft(
                actor, LISTING, edit, correlation_id=TRACE
            ),
            "nested-mutated": lambda: client.create_draft(
                actor, create, correlation_id=TRACE
            ),
        }
        with pytest.raises(GatewayContractError) as error:
            await operations[case]()
    assert error.value.code is (
        Code.ACTOR_MISMATCH if case.startswith("actor") else Code.VALIDATION_ERROR
    )
    assert error.value.correlation_id == TRACE


@pytest.mark.parametrize("use_context", [True, False])
async def test_client_closes_transport(use_context: bool) -> None:
    class Transport(httpx.MockTransport):
        closed = False

        async def aclose(self) -> None:
            self.closed = True

    transport = Transport(lambda _: httpx.Response(200, json={"cities": []}))
    client = HttpListingDraftGatewayClient(SETTINGS, transport=transport)
    if use_context:
        async with client as entered:
            assert entered is client
            assert not transport.closed
    else:
        await client.aclose()
    assert transport.closed
