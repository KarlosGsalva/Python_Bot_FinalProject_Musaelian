"""Authenticated discovery search/detail HTTP adapter tests (SRC-11a)."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest

from telegram_gateway.discovery.application.deep_link import (
    ChannelDeepLinkContinuationService,
)
from telegram_gateway.discovery.application.search import (
    Navigation,
    SearchInteraction,
    SearchState,
)
from telegram_gateway.discovery.domain.criteria import SearchDraft, SearchSort
from telegram_gateway.discovery.domain.detail import (
    ChannelDeepLinkScreen,
    PublicListingDetail,
)
from telegram_gateway.discovery.domain.results import SearchItem, SearchPage
from telegram_gateway.discovery.infrastructure.http_client import (
    HttpDiscoveryGatewayClient,
)
from telegram_gateway.discovery.infrastructure.parsing import (
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    serialize_search_payload,
)
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayEntryResponse,
    GatewayRegistrationRequest,
    GatewayRegistrationState,
    GatewayTelegramActor,
    GatewayUserSummary,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as Code,
)
from telegram_gateway.identity.infrastructure.settings import (
    MarketplaceClientSettings,
)
from telegram_gateway.identity.profile_contract import (
    GatewayLegalRecordsUpdateRequest,
    GatewayProfile,
)
from telegram_gateway.listings.draft_values import (
    GatewayContactMode as ContactMode,
)
from telegram_gateway.listings.draft_values import (
    GatewayCurrency as Currency,
)
from telegram_gateway.listings.draft_values import (
    GatewayListingCategory as Category,
)
from telegram_gateway.listings.draft_values import (
    GatewayRentalPeriodUnit as Unit,
)
from telegram_gateway.logging import (
    CorrelationIdFilter,
    active_correlation_id,
    bind_correlation_id,
    reset_correlation_id,
)

pytestmark = pytest.mark.anyio

SETTINGS = MarketplaceClientSettings(
    "https://marketplace.test", "fixture-discovery-token-991", 2.5
)
ACTOR = GatewayTelegramActor(42, "search_actor")
ACTOR_NO_NAME = GatewayTelegramActor(42)
CITY_ID = UUID("00000000-0000-4000-8000-0000000000ab")
LISTING_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
OTHER_ID = UUID("550e8400-e29b-41d4-a716-446655440001")
USER_ID = UUID("00000000-0000-4000-8000-000000000011")
TRACE = "trace.src11a-1"
CORRELATION = "X-Correlation-Id"
SECRET_KEYWORD = "секретный_маркер_991"
SECRET_DIAG = "private-upstream-diagnostic-777"
CREATED_ISO = "2026-01-01T12:00:00Z"
UPDATED_ISO = "2026-01-01T13:00:00.123456Z"
CREATED_DT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
UPDATED_DT = datetime(2026, 1, 1, 13, 0, 0, 123456, tzinfo=UTC)

BROWSE = SearchDraft(telegram_user_id=42)
COMBINED = SearchDraft(
    telegram_user_id=42,
    keyword=SECRET_KEYWORD,
    city_id=CITY_ID,
    latitude=Decimal("1E+1"),
    longitude=Decimal("37.654321"),
    radius_km=5,
    currency=Currency.RUB,
    period_unit=Unit.DAY,
    min_price=Decimal("0"),
    max_price=Decimal("1E+1"),
    sort=SearchSort.DISTANCE_ASC,
    limit=5,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def search_item_wire(**overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "listing_id": str(LISTING_ID),
        "title": "Фотоаппарат Sony",
        "category": "PHOTO_VIDEO",
        "price": {"amount": "0.00", "currency": "RUB", "period_unit": "DAY"},
        "city_label": "Киров, Кировская область",
        "photo_count": 2,
        "created_at": CREATED_ISO,
        "distance_bucket_km": 1,
    }
    return item | overrides


def search_page_wire(
    items: list[dict[str, object]] | None = None, **overrides: object
) -> dict[str, object]:
    page: dict[str, object] = {
        "items": [search_item_wire()] if items is None else items,
        "has_more": False,
        "next_offset": None,
        "navigation_limit_reached": False,
        "limit": 5,
        "offset": 0,
    }
    return page | overrides


def detail_wire(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "listing_id": str(LISTING_ID),
        "title": "Фотоаппарат Sony",
        "description": "Комплект с объективом и чехлом",
        "rental_terms": "Возврат с аккумулятором",
        "category": "PHOTO_VIDEO",
        "price": {"amount": "0.00", "currency": "RUB", "period_unit": "DAY"},
        "city_label": "Киров, Кировская область",
        "photo_positions": [0, 1],
        "contact_mode": "IN_BOT_AND_DIRECT",
        "created_at": CREATED_ISO,
        "updated_at": UPDATED_ISO,
    }
    return payload | overrides


def error_wire(
    code: str, *, trace: str = TRACE, message: str = SECRET_DIAG
) -> dict[str, object]:
    return {"error": {"code": code, "message": message, "correlation_id": trace}}


def raw_response(
    status: int, headers: list[tuple[str, str]], raw: bytes
) -> httpx.Response:
    return httpx.Response(status, headers=headers, stream=InstrumentedStream([raw]))


def json_response(
    status: int,
    body: object,
    *,
    trace: str | None = TRACE,
    extra_headers: list[tuple[str, str]] | None = None,
) -> httpx.Response:
    headers: list[tuple[str, str]] = [("Content-Type", "application/json")]
    if trace is not None:
        headers.append((CORRELATION, trace))
    if extra_headers:
        headers.extend(extra_headers)
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return raw_response(status, headers, encoded)


def assert_contract_error(
    error: GatewayContractError, code: Code, trace: str = TRACE
) -> None:
    assert error.code is code
    assert error.correlation_id == trace
    assert error.args == (code.value,)
    assert error.__cause__ is None
    assert error.__context__ is None


class InstrumentedStream(httpx.AsyncByteStream):
    """Track chunk reads, mid-stream faults, cancellation and closure."""

    def __init__(
        self,
        chunks: list[bytes],
        *,
        fail_after: int | None = None,
        error: BaseException | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self._chunks = chunks
        self._fail_after = fail_after
        self._error = error
        self._close_error = close_error
        self.chunks_yielded = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, chunk in enumerate(self._chunks):
            if self._fail_after is not None and index == self._fail_after:
                assert self._error is not None
                raise self._error
            self.chunks_yielded += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


def _stream_handler(
    status: int, headers: list[tuple[str, str]], stream: InstrumentedStream
) -> Callable[[httpx.Request], httpx.Response]:
    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, stream=stream)

    return respond


class SpoofedInt:
    """Object equal to 42 whose type is not int."""

    def __eq__(self, other: object) -> bool:
        return other == 42


class FakeIdentityEntryPort:
    def __init__(self, states: list[GatewayEntryResponse]) -> None:
        self._states = iter(states)
        self.registrations = 0

    async def enter(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse:
        return next(self._states)

    async def register(
        self,
        actor: GatewayTelegramActor,
        request: GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary:
        self.registrations += 1
        return GatewayUserSummary(
            USER_ID, request.display_name, actor.telegram_username
        )


class FakeLegalRenewalPort:
    def __init__(self, profile: GatewayProfile) -> None:
        self._profile = profile
        self.calls = 0

    async def update_legal_records(
        self,
        actor: GatewayTelegramActor,
        request: GatewayLegalRecordsUpdateRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayProfile:
        self.calls += 1
        return self._profile


async def test_default_transport_disables_retries_and_closes() -> None:
    transport = httpx.AsyncHTTPTransport(retries=0)
    with (
        patch.object(httpx, "AsyncHTTPTransport", return_value=transport) as factory,
        patch.object(transport, "aclose", wraps=transport.aclose) as close,
    ):
        client = HttpDiscoveryGatewayClient(SETTINGS)
        factory.assert_called_once_with(retries=0)
        await client.aclose()
        close.assert_awaited_once_with()


async def test_search_exact_request_headers_payload_and_response() -> None:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "POST"
        assert str(request.url) == "https://marketplace.test/api/v1/discovery/search"
        assert dict(request.url.params) == {}
        assert request.headers["Authorization"] == f"Bearer {SETTINGS.service_token}"
        assert request.headers["Accept"] == "application/json"
        assert request.headers["Accept-Encoding"] == "identity"
        assert request.headers["Content-Type"] == "application/json"
        assert request.headers["X-Actor-Telegram-User-Id"] == "42"
        assert request.headers["X-Actor-Telegram-Username"] == "search_actor"
        assert request.headers[CORRELATION] == TRACE
        assert request.extensions["timeout"]["read"] == 2.5
        body = json.loads(request.content.decode("utf-8"))
        assert body == {
            "keyword": SECRET_KEYWORD,
            "city_id": str(CITY_ID),
            "radius": {
                "latitude": "10",
                "longitude": "37.654321",
                "radius_km": 5,
            },
            "price": {
                "currency": "RUB",
                "period_unit": "DAY",
                "min_amount": "0.00",
                "max_amount": "10.00",
            },
            "sort": "DISTANCE_ASC",
            "limit": 5,
            "offset": 0,
            "claimed_telegram_user_id": 42,
        }
        return json_response(200, search_page_wire())

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        page = await client.search(ACTOR, COMBINED, 0, correlation_id=TRACE)

    assert len(seen) == 1
    assert page == SearchPage(
        items=(
            SearchItem(
                listing_id=LISTING_ID,
                title="Фотоаппарат Sony",
                category=Category.PHOTO_VIDEO,
                amount=Decimal("0.00"),
                currency=Currency.RUB,
                period_unit=Unit.DAY,
                city_label="Киров, Кировская область",
                photo_count=2,
                created_at=CREATED_DT,
                distance_bucket_km=1,
            ),
        ),
        next_offset=None,
        navigation_limit_reached=False,
    )


async def test_search_omits_username_zero_vs_none_and_microseconds() -> None:
    draft = SearchDraft(
        telegram_user_id=42,
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        min_price=Decimal("0"),
        max_price=None,
        limit=1,
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert "X-Actor-Telegram-Username" not in request.headers
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["radius"] is None
        assert payload["price"] == {
            "currency": "RUB",
            "period_unit": "DAY",
            "min_amount": "0.00",
            "max_amount": None,
        }
        return json_response(
            200,
            search_page_wire(
                [search_item_wire(distance_bucket_km=None, created_at=UPDATED_ISO)],
                limit=1,
                offset=0,
                has_more=True,
                next_offset=1,
            ),
            extra_headers=[("Content-Encoding", "identity")],
        )

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        page = await client.search(ACTOR_NO_NAME, draft, 0, correlation_id=TRACE)

    assert page.next_offset == 1
    assert page.items[0].created_at == UPDATED_DT
    assert page.items[0].distance_bucket_km is None


async def test_public_detail_request_and_response() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert (
            str(request.url)
            == f"https://marketplace.test/api/v1/discovery/listings/{LISTING_ID}"
        )
        assert dict(request.url.params) == {}
        assert request.content == b""
        assert request.headers["Authorization"] == f"Bearer {SETTINGS.service_token}"
        assert request.headers["Accept"] == "application/json"
        assert request.headers["Accept-Encoding"] == "identity"
        assert request.headers["X-Actor-Telegram-User-Id"] == "42"
        assert "X-Actor-Telegram-Username" not in request.headers
        assert request.headers[CORRELATION] == TRACE
        return json_response(
            200, detail_wire(), extra_headers=[("Cache-Control", "no-store")]
        )

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        detail = await client.get_public_listing_detail(
            ACTOR_NO_NAME, LISTING_ID, correlation_id=TRACE
        )

    assert detail == PublicListingDetail(
        listing_id=LISTING_ID,
        title="Фотоаппарат Sony",
        description="Комплект с объективом и чехлом",
        rental_terms="Возврат с аккумулятором",
        category=Category.PHOTO_VIDEO,
        amount=Decimal("0.00"),
        currency=Currency.RUB,
        period_unit=Unit.DAY,
        city_label="Киров, Кировская область",
        photo_positions=(0, 1),
        contact_mode=ContactMode.IN_BOT_AND_DIRECT,
        created_at=CREATED_DT,
        updated_at=UPDATED_DT,
    )


def test_serialize_search_payload_enforces_exact_8192_byte_guard() -> None:
    assert MAX_REQUEST_BYTES == 8192
    assert MAX_RESPONSE_BYTES == 262_144
    prefix = b'{"keyword":"'
    suffix = b'"}'
    exact_len = MAX_REQUEST_BYTES - len(prefix) - len(suffix)
    ok_bytes = serialize_search_payload({"keyword": "a" * exact_len})
    assert len(ok_bytes) == MAX_REQUEST_BYTES
    with pytest.raises(ValueError):
        serialize_search_payload({"keyword": "a" * (exact_len + 1)})


@pytest.mark.parametrize(
    ("actor", "draft", "offset", "expected"),
    [
        (object.__new__(GatewayTelegramActor), BROWSE, 0, Code.ACTOR_MISMATCH),
        (None, BROWSE, 0, Code.ACTOR_MISMATCH),
        (
            GatewayTelegramActor(1),
            replace(BROWSE, telegram_user_id=True),
            0,
            Code.ACTOR_MISMATCH,
        ),
        (
            ACTOR,
            replace(BROWSE, telegram_user_id=cast(int, SpoofedInt())),
            0,
            Code.ACTOR_MISMATCH,
        ),
        (ACTOR, replace(BROWSE, telegram_user_id=99), 0, Code.ACTOR_MISMATCH),
        (ACTOR, cast(SearchDraft, None), 0, Code.ACTOR_MISMATCH),
        (ACTOR, object.__new__(SearchDraft), 0, Code.ACTOR_MISMATCH),
        (
            ACTOR,
            replace(COMBINED, min_price=Decimal("1.005")),
            0,
            Code.VALIDATION_ERROR,
        ),
        (
            ACTOR,
            replace(COMBINED, latitude=Decimal("1.0000001")),
            0,
            Code.VALIDATION_ERROR,
        ),
        (ACTOR, replace(BROWSE, sort=SearchSort.PRICE_ASC), 0, Code.VALIDATION_ERROR),
        (ACTOR, replace(BROWSE, limit=True), 0, Code.VALIDATION_ERROR),
        (ACTOR, BROWSE, -1, Code.VALIDATION_ERROR),
        (ACTOR, BROWSE, 1000, Code.VALIDATION_ERROR),
        (ACTOR, BROWSE, True, Code.VALIDATION_ERROR),
        (ACTOR, BROWSE, False, Code.VALIDATION_ERROR),
        (ACTOR, BROWSE, cast(int, "0"), Code.VALIDATION_ERROR),
    ],
)
async def test_search_pre_network_validation_and_dto_guards(
    actor: object, draft: SearchDraft, offset: int, expected: Code
) -> None:
    def unexpected(_: httpx.Request) -> httpx.Response:
        pytest.fail("Pre-network validation must not dispatch HTTP")

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(unexpected)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.search(
                cast(GatewayTelegramActor, actor), draft, offset, correlation_id=TRACE
            )
    assert_contract_error(caught.value, expected)


async def test_tampered_actor_and_detail_uuid_fail_before_network() -> None:
    def unexpected(_: httpx.Request) -> httpx.Response:
        pytest.fail("Pre-network validation must not dispatch HTTP")

    class SubUUID(UUID):
        pass

    bad_actor = GatewayTelegramActor(42)
    object.__setattr__(bad_actor, "telegram_user_id", True)

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(unexpected)
    ) as client:
        with pytest.raises(GatewayContractError) as actor_err:
            await client.get_public_listing_detail(
                bad_actor, LISTING_ID, correlation_id=TRACE
            )
        assert_contract_error(actor_err.value, Code.ACTOR_MISMATCH)

        for bad_id in (
            str(LISTING_ID),
            None,
            object.__new__(UUID),
            SubUUID(str(LISTING_ID)),
        ):
            with pytest.raises(GatewayContractError) as id_err:
                await client.get_public_listing_detail(
                    ACTOR, cast(UUID, bad_id), correlation_id=TRACE
                )
            assert_contract_error(id_err.value, Code.VALIDATION_ERROR)


def _tampered_actor(case: str) -> GatewayTelegramActor:
    class OverflowStripStr(str):
        def strip(self, chars: str | None = None) -> str:
            raise OverflowError("strip boom")

    class BadEncodeStr(str):
        def strip(self, chars: str | None = None) -> str:
            return self

        def removeprefix(self, prefix: str, /) -> str:
            return self

        def encode(self, encoding: str = "utf-8", errors: str = "strict") -> bytes:
            raise RuntimeError("encode boom")

    if case == "overflow_strip":
        actor = GatewayTelegramActor(42)
        object.__setattr__(actor, "telegram_username", OverflowStripStr("ok"))
        return actor
    if case == "bad_encode":
        actor = GatewayTelegramActor(42)
        object.__setattr__(actor, "telegram_username", BadEncodeStr("valid_name"))
        return actor
    if case == "missing_username":
        actor = object.__new__(GatewayTelegramActor)
        object.__setattr__(actor, "telegram_user_id", 42)
        return actor
    return object.__new__(GatewayTelegramActor)


@pytest.mark.parametrize(
    "case", ["overflow_strip", "bad_encode", "missing_username", "missing_both"]
)
async def test_tampered_actor_username_and_missing_attrs_fail_safely(case: str) -> None:
    def unexpected(_: httpx.Request) -> httpx.Response:
        pytest.fail("Tampered actor must not dispatch HTTP")

    bad_actor = _tampered_actor(case)
    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(unexpected)
    ) as client:
        try:
            raise OSError(SECRET_DIAG)
        except OSError:
            with pytest.raises(GatewayContractError) as search_err:
                await client.search(bad_actor, BROWSE, 0, correlation_id=TRACE)
            assert_contract_error(search_err.value, Code.ACTOR_MISMATCH)

            with pytest.raises(GatewayContractError) as detail_err:
                await client.get_public_listing_detail(
                    bad_actor, LISTING_ID, correlation_id=TRACE
                )
            assert_contract_error(detail_err.value, Code.ACTOR_MISMATCH)


async def test_bounded_raw_stream_exact_limit_succeeds_and_closes() -> None:
    base = json.dumps(search_page_wire(), ensure_ascii=False).encode("utf-8")
    payload = base + b" " * (MAX_RESPONSE_BYTES - len(base))
    assert len(payload) == MAX_RESPONSE_BYTES
    chunks = [payload[:100_000], payload[100_000:200_000], payload[200_000:]]

    for with_length in (True, False):
        stream = InstrumentedStream(chunks)
        headers: list[tuple[str, str]] = [
            ("Content-Type", "application/json"),
            (CORRELATION, TRACE),
        ]
        if with_length:
            headers.append(("Content-Length", str(MAX_RESPONSE_BYTES)))
        transport = httpx.MockTransport(_stream_handler(200, headers, stream))
        async with HttpDiscoveryGatewayClient(SETTINGS, transport=transport) as client:
            page = await client.search(ACTOR, COMBINED, 0, correlation_id=TRACE)
        assert len(page.items) == 1
        assert stream.chunks_yielded == 3
        assert stream.closed is True


@pytest.mark.parametrize("misleading_length", [None, "10"])
async def test_bounded_raw_stream_rejects_one_byte_over_limit_without_reading_tail(
    misleading_length: str | None,
) -> None:
    chunks = [
        b" " * 131_072,
        b" " * 131_072,
        b"x",
        b"unread-tail-1",
        b"unread-tail-2",
    ]
    stream = InstrumentedStream(chunks)
    headers: list[tuple[str, str]] = [
        ("Content-Type", "application/json"),
        (CORRELATION, TRACE),
    ]
    if misleading_length is not None:
        headers.append(("Content-Length", misleading_length))

    transport = httpx.MockTransport(_stream_handler(200, headers, stream))
    async with HttpDiscoveryGatewayClient(SETTINGS, transport=transport) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.search(ACTOR, COMBINED, 0, correlation_id=TRACE)

    assert_contract_error(caught.value, Code.INVALID_RESPONSE)
    assert stream.chunks_yielded == 3
    assert stream.closed is True


@pytest.mark.parametrize(
    "length_headers",
    [
        [("Content-Length", str(MAX_RESPONSE_BYTES + 1))],
        [("Content-Length", "9" * 5000)],
        [("Content-Length", "10"), ("Content-Length", "10")],
        [("Content-Length", "abc")],
        [("Content-Length", "-1")],
        [("Content-Length", "10.0")],
    ],
)
async def test_rejects_invalid_and_extreme_content_length_without_consuming_stream(
    length_headers: list[tuple[str, str]],
) -> None:
    stream = InstrumentedStream([b'{"items":[]}'])
    headers = [
        ("Content-Type", "application/json"),
        (CORRELATION, TRACE),
        *length_headers,
    ]
    transport = httpx.MockTransport(_stream_handler(200, headers, stream))
    async with HttpDiscoveryGatewayClient(SETTINGS, transport=transport) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)

    assert_contract_error(caught.value, Code.INVALID_RESPONSE)
    assert stream.chunks_yielded == 0
    assert stream.closed is True


@pytest.mark.parametrize("status", [200, 404, 503])
@pytest.mark.parametrize(
    "encoding_headers",
    [
        [("Content-Encoding", "gzip")],
        [("Content-Encoding", "br")],
        [("Content-Encoding", "deflate")],
        [("Content-Encoding", "gzip, identity")],
        [("Content-Encoding", "identity"), ("Content-Encoding", "identity")],
    ],
)
async def test_rejects_compressed_content_encoding_without_consuming_stream(
    status: int, encoding_headers: list[tuple[str, str]]
) -> None:
    stream = InstrumentedStream([b"compressed"])
    headers = [
        ("Content-Type", "application/json"),
        (CORRELATION, TRACE),
        *encoding_headers,
    ]
    transport = httpx.MockTransport(_stream_handler(status, headers, stream))
    async with HttpDiscoveryGatewayClient(SETTINGS, transport=transport) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.get_public_listing_detail(
                ACTOR, LISTING_ID, correlation_id=TRACE
            )

    assert_contract_error(caught.value, Code.INVALID_RESPONSE)
    assert stream.chunks_yielded == 0
    assert stream.closed is True


@pytest.mark.parametrize("status", [400, 404, 503])
async def test_error_response_enforces_262144_byte_ceiling(status: int) -> None:
    stream = InstrumentedStream([b" " * 200_000, b" " * 62_145, b"never-read"])
    headers = [("Content-Type", "application/json"), (CORRELATION, TRACE)]
    transport = httpx.MockTransport(_stream_handler(status, headers, stream))
    async with HttpDiscoveryGatewayClient(SETTINGS, transport=transport) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)

    assert_contract_error(caught.value, Code.INVALID_RESPONSE)
    assert stream.chunks_yielded == 2
    assert stream.closed is True


@pytest.mark.parametrize(
    "location", ["https://other.test/redirect", "https://other.test:invalid"]
)
async def test_redirect_rejected_without_following_or_reading_body(
    location: str,
) -> None:
    stream = InstrumentedStream([b"redirect-body"])
    attempts: list[str] = []
    response = httpx.Response(
        302,
        headers=[
            ("Location", location),
            ("Content-Type", "application/json"),
            (CORRELATION, TRACE),
        ],
        stream=stream,
    )

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(str(request.url))
        return response

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)

    assert_contract_error(caught.value, Code.INVALID_RESPONSE)
    assert "location" not in response.headers
    assert len(attempts) == 1
    assert stream.chunks_yielded == 0
    assert stream.closed is True


@pytest.mark.parametrize("failure_cls", [httpx.ReadError, httpx.ReadTimeout])
async def test_mid_stream_transport_error_closes_stream_and_sanitizes(
    failure_cls: type[httpx.HTTPError],
    caplog: pytest.LogCaptureFixture,
) -> None:
    stream = InstrumentedStream(
        [b'{"items":', b"never"],
        fail_after=1,
        error=failure_cls(f"{SECRET_DIAG} {SETTINGS.service_token}"),
    )
    headers = [("Content-Type", "application/json"), (CORRELATION, TRACE)]
    transport = httpx.MockTransport(_stream_handler(200, headers, stream))

    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    try:
        async with HttpDiscoveryGatewayClient(SETTINGS, transport=transport) as client:
            with pytest.raises(GatewayContractError) as caught:
                await client.search(ACTOR, COMBINED, 0, correlation_id=TRACE)
    finally:
        caplog.handler.removeFilter(trace_filter)

    assert_contract_error(caught.value, Code.UNAVAILABLE)
    assert stream.closed is True
    records = [r for r in caplog.records if r.name.startswith("telegram_gateway.")]
    assert len(records) == 1
    expected_msg = (
        "operation=search_listings error_code=UNAVAILABLE "
        f"failure_type={failure_cls.__name__}"
    )
    assert expected_msg in records[0].getMessage()
    assert vars(records[0])["correlation_id"] == TRACE
    assert SECRET_DIAG not in caplog.text
    assert SETTINGS.service_token not in caplog.text


async def test_mid_stream_cancellation_closes_stream_and_propagates() -> None:
    stream = InstrumentedStream(
        [b'{"items":', b"never"], fail_after=1, error=asyncio.CancelledError()
    )
    headers = [("Content-Type", "application/json"), (CORRELATION, TRACE)]
    transport = httpx.MockTransport(_stream_handler(200, headers, stream))

    async with HttpDiscoveryGatewayClient(SETTINGS, transport=transport) as client:
        with pytest.raises(asyncio.CancelledError):
            await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)

    assert stream.closed is True


async def test_mid_stream_cancellation_with_cleanup_error_propagates_silently(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stream = InstrumentedStream(
        [b'{"items":', b"never"],
        fail_after=1,
        error=asyncio.CancelledError(),
        close_error=httpx.ReadError(f"close-boom {SECRET_DIAG}"),
    )
    headers = [("Content-Type", "application/json"), (CORRELATION, TRACE)]
    transport = httpx.MockTransport(_stream_handler(200, headers, stream))

    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    try:
        async with HttpDiscoveryGatewayClient(SETTINGS, transport=transport) as client:
            with pytest.raises(asyncio.CancelledError):
                await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)
    finally:
        caplog.handler.removeFilter(trace_filter)

    assert stream.closed is True
    assert not [r for r in caplog.records if r.name.startswith("telegram_gateway.")]


async def test_cleanup_error_retains_primary_failure_and_logs_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oversized = InstrumentedStream(
        [b" " * 200_000, b" " * 62_145, b"never-read"],
        close_error=httpx.ReadError(f"close-boom {SECRET_DIAG}"),
    )
    mid_stream = InstrumentedStream(
        [b'{"items":', b"never"],
        fail_after=1,
        error=httpx.ReadTimeout(f"read-boom {SECRET_DIAG}"),
        close_error=httpx.RemoteProtocolError(f"close-boom {SECRET_DIAG}"),
    )
    headers = [("Content-Type", "application/json"), (CORRELATION, TRACE)]

    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    try:
        for stream, expected_code, expected_failure in (
            (oversized, Code.INVALID_RESPONSE, None),
            (mid_stream, Code.UNAVAILABLE, "ReadTimeout"),
        ):
            caplog.clear()
            transport = httpx.MockTransport(_stream_handler(200, headers, stream))
            async with HttpDiscoveryGatewayClient(
                SETTINGS, transport=transport
            ) as client:
                with pytest.raises(GatewayContractError) as caught:
                    await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)
            assert_contract_error(caught.value, expected_code)
            assert stream.closed is True
            records = [
                r for r in caplog.records if r.name.startswith("telegram_gateway.")
            ]
            assert len(records) == 1
            msg = records[0].getMessage()
            expected_tag = f"operation=search_listings error_code={expected_code.value}"
            assert expected_tag in msg
            if expected_failure is not None:
                assert f"failure_type={expected_failure}" in msg
            assert vars(records[0])["correlation_id"] == TRACE
            assert "close-boom" not in caplog.text
            assert SECRET_DIAG not in caplog.text
    finally:
        caplog.handler.removeFilter(trace_filter)


_VALID_EMPTY_PAGE_RAW = json.dumps(
    search_page_wire(items=[]), ensure_ascii=False
).encode("utf-8")
_DUP_KEY_VALID_PAGE_RAW = (
    b'{"items":[],"has_more":false,"next_offset":null,'
    b'"navigation_limit_reached":false,"limit":5,"offset":0,"offset":0}'
)


@pytest.mark.parametrize(
    ("headers", "content"),
    [
        ([("Content-Type", "text/plain"), (CORRELATION, TRACE)], _VALID_EMPTY_PAGE_RAW),
        ([(CORRELATION, TRACE)], _VALID_EMPTY_PAGE_RAW),
        (
            [
                ("Content-Type", "application/json"),
                ("Content-Type", "application/json"),
                (CORRELATION, TRACE),
            ],
            _VALID_EMPTY_PAGE_RAW,
        ),
        ([("Content-Type", "application/json"), (CORRELATION, TRACE)], b""),
        ([("Content-Type", "application/json"), (CORRELATION, TRACE)], b"\xff\xfe"),
        (
            [("Content-Type", "application/json"), (CORRELATION, TRACE)],
            _DUP_KEY_VALID_PAGE_RAW,
        ),
        (
            [("Content-Type", "application/json"), (CORRELATION, TRACE)],
            b'{"items":NaN}',
        ),
        (
            [("Content-Type", "application/json"), (CORRELATION, TRACE)],
            b'{"items":Infinity}',
        ),
        (
            [("Content-Type", "application/json"), (CORRELATION, TRACE)],
            b"[" * 1500 + b"]" * 1500,
        ),
    ],
)
async def test_search_200_rejects_malformed_media_type_and_raw_json(
    headers: list[tuple[str, str]], content: bytes
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return raw_response(200, headers, content)

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)
    assert_contract_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    ("draft", "offset", "body"),
    [
        (COMBINED, 0, search_page_wire() | {"extra": 1}),
        (COMBINED, 0, search_page_wire([search_item_wire(city_id=str(CITY_ID))])),
        (COMBINED, 0, search_page_wire([search_item_wire(private_latitude="55.7")])),
        (COMBINED, 0, search_page_wire([search_item_wire(owner_user_id=str(USER_ID))])),
        (
            COMBINED,
            0,
            search_page_wire(
                [
                    search_item_wire(
                        price={
                            "amount": "0.00",
                            "currency": "RUB",
                            "period_unit": "DAY",
                            "extra": 1,
                        }
                    )
                ]
            ),
        ),
        (COMBINED, 0, search_page_wire(items=cast(list[dict[str, object]], {}))),
        (COMBINED, 0, search_page_wire(items=cast(list[dict[str, object]], "abc"))),
        (replace(COMBINED, limit=1), 0, search_page_wire(limit=True)),
        (COMBINED, 0, search_page_wire(offset=False)),
        (COMBINED, 0, search_page_wire(limit=4)),
        (COMBINED, 0, search_page_wire(offset=1)),
        (COMBINED, 0, search_page_wire(has_more=True, next_offset=None)),
        (COMBINED, 0, search_page_wire(has_more=False, next_offset=5)),
        (
            COMBINED,
            0,
            search_page_wire(
                has_more=True, next_offset=5, navigation_limit_reached=True
            ),
        ),
        (
            COMBINED,
            0,
            search_page_wire(
                [
                    search_item_wire(
                        price={"amount": "10", "currency": "RUB", "period_unit": "DAY"}
                    )
                ]
            ),
        ),
        (
            COMBINED,
            0,
            search_page_wire(
                [
                    search_item_wire(
                        price={
                            "amount": "10.5",
                            "currency": "RUB",
                            "period_unit": "DAY",
                        }
                    )
                ]
            ),
        ),
        (
            COMBINED,
            0,
            search_page_wire(
                [
                    search_item_wire(
                        price={
                            "amount": "01.00",
                            "currency": "RUB",
                            "period_unit": "DAY",
                        }
                    )
                ]
            ),
        ),
        (
            COMBINED,
            0,
            search_page_wire(
                [
                    search_item_wire(
                        price={
                            "amount": "15.00",
                            "currency": "RUB",
                            "period_unit": "DAY",
                        }
                    )
                ]
            ),
        ),
        (
            COMBINED,
            0,
            search_page_wire(
                [
                    search_item_wire(
                        price={
                            "amount": "0.00",
                            "currency": "EUR",
                            "period_unit": "DAY",
                        }
                    )
                ]
            ),
        ),
        (
            COMBINED,
            0,
            search_page_wire([search_item_wire(listing_id=str(LISTING_ID).upper())]),
        ),
        (
            COMBINED,
            0,
            search_page_wire([search_item_wire(listing_id=LISTING_ID.hex)]),
        ),
        (
            COMBINED,
            0,
            search_page_wire(
                [search_item_wire(created_at="2026-01-01T12:00:00.000000Z")]
            ),
        ),
        (
            COMBINED,
            0,
            search_page_wire(
                [search_item_wire(created_at="2026-01-01T12:00:00+00:00")]
            ),
        ),
        (
            COMBINED,
            0,
            search_page_wire([search_item_wire(created_at="2026-01-01 12:00:00Z")]),
        ),
        (
            COMBINED,
            0,
            search_page_wire([search_item_wire(created_at="20260101T120000Z")]),
        ),
        (
            COMBINED,
            0,
            search_page_wire([search_item_wire(created_at="2026-W01-1T00:00:00Z")]),
        ),
        (
            COMBINED,
            0,
            search_page_wire([search_item_wire(created_at="2026-01-01T12:00:00")]),
        ),
        (COMBINED, 0, search_page_wire([search_item_wire(), search_item_wire()])),
        (
            COMBINED,
            0,
            search_page_wire([search_item_wire(distance_bucket_km=10)]),
        ),
        (
            BROWSE,
            0,
            search_page_wire([search_item_wire(distance_bucket_km=1)]),
        ),
        (
            COMBINED,
            0,
            search_page_wire(
                [
                    search_item_wire(listing_id=str(OTHER_ID)),
                    search_item_wire(listing_id=str(LISTING_ID), title="x"),
                ]
            ),
        ),
    ],
)
async def test_search_rejects_invalid_wire_invariants(
    draft: SearchDraft, offset: int, body: dict[str, object]
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return json_response(200, body)

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.search(ACTOR, draft, offset, correlation_id=TRACE)
    assert_contract_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    "body",
    [
        detail_wire(city_id=str(CITY_ID)),
        detail_wire(distance_bucket_km=1),
        detail_wire(private_latitude="55.712345"),
        detail_wire(owner_user_id=str(USER_ID)),
        detail_wire(listing_id=str(OTHER_ID)),
        detail_wire(listing_id=str(LISTING_ID).upper()),
        detail_wire(photo_positions="01"),
        detail_wire(photo_positions={}),
        detail_wire(photo_positions=[0, 2]),
        detail_wire(photo_positions=[False]),
        detail_wire(photo_positions=list(range(11))),
        detail_wire(price={"amount": "0", "currency": "RUB", "period_unit": "DAY"}),
        detail_wire(created_at="2026-01-01T12:00:00.000000Z"),
        detail_wire(updated_at="2026-01-01T11:59:59Z"),
        detail_wire(contact_mode="UNKNOWN"),
    ],
)
async def test_detail_rejects_invalid_wire_invariants(
    body: dict[str, object],
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return json_response(200, body)

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.get_public_listing_detail(
                ACTOR, LISTING_ID, correlation_id=TRACE
            )
    assert_contract_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    ("status", "machine", "expected", "extra_headers"),
    [
        (400, "VALIDATION_ERROR", Code.VALIDATION_ERROR, None),
        (422, "VALIDATION_ERROR", Code.VALIDATION_ERROR, None),
        (401, "UNAUTHORIZED_SERVICE", Code.UNAUTHORIZED_SERVICE, None),
        (403, "ACTOR_MISMATCH", Code.ACTOR_MISMATCH, None),
        (403, "LEGAL_RECORDS_REQUIRED", Code.LEGAL_RECORDS_REQUIRED, None),
        (403, "FORBIDDEN", Code.FORBIDDEN, None),
        (404, "UNREGISTERED", Code.UNREGISTERED, None),
        (429, "RATE_LIMITED", Code.RATE_LIMITED, [("Retry-After", "42")]),
        (500, "UNAVAILABLE", Code.UNAVAILABLE, None),
        (503, "UNAVAILABLE", Code.UNAVAILABLE, None),
    ],
)
async def test_error_status_and_code_matrix_for_both_endpoints(
    status: int,
    machine: str,
    expected: Code,
    extra_headers: list[tuple[str, str]] | None,
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return json_response(status, error_wire(machine), extra_headers=extra_headers)

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as s_err:
            await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)
        assert_contract_error(s_err.value, expected)

        with pytest.raises(GatewayContractError) as d_err:
            await client.get_public_listing_detail(
                ACTOR, LISTING_ID, correlation_id=TRACE
            )
        assert_contract_error(d_err.value, expected)


async def test_404_not_found_returns_none_only_for_detail_and_no_error_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return json_response(404, error_wire("NOT_FOUND"))

    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    try:
        async with HttpDiscoveryGatewayClient(
            SETTINGS, transport=httpx.MockTransport(respond)
        ) as client:
            detail = await client.get_public_listing_detail(
                ACTOR, LISTING_ID, correlation_id=TRACE
            )
            assert detail is None
            assert not [
                r for r in caplog.records if r.name.startswith("telegram_gateway.")
            ]
            with pytest.raises(GatewayContractError) as search_err:
                await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)
            assert_contract_error(search_err.value, Code.INVALID_RESPONSE)
    finally:
        caplog.handler.removeFilter(trace_filter)


_JSON_TRACE_HEADERS = [("Content-Type", "application/json"), (CORRELATION, TRACE)]


@pytest.mark.parametrize(
    ("status", "headers", "content"),
    [
        (403, _JSON_TRACE_HEADERS, json.dumps(error_wire("NOT_FOUND")).encode()),
        (404, _JSON_TRACE_HEADERS, json.dumps(error_wire("FORBIDDEN")).encode()),
        (500, _JSON_TRACE_HEADERS, json.dumps(error_wire("FORBIDDEN")).encode()),
        (
            503,
            _JSON_TRACE_HEADERS,
            json.dumps(error_wire("VALIDATION_ERROR")).encode(),
        ),
        (409, _JSON_TRACE_HEADERS, json.dumps(error_wire("CONFLICT")).encode()),
        (201, _JSON_TRACE_HEADERS, json.dumps(detail_wire()).encode()),
        (
            403,
            _JSON_TRACE_HEADERS,
            json.dumps(error_wire("FORBIDDEN", message="   ")).encode(),
        ),
        (
            403,
            _JSON_TRACE_HEADERS,
            json.dumps(
                {
                    "error": {
                        "code": "FORBIDDEN",
                        "message": "x",
                        "correlation_id": TRACE,
                        "extra": 1,
                    }
                }
            ).encode(),
        ),
        (
            403,
            _JSON_TRACE_HEADERS,
            json.dumps(
                {
                    "error": {
                        "code": "FORBIDDEN",
                        "message": "x",
                        "correlation_id": TRACE,
                    },
                    "extra": 1,
                }
            ).encode(),
        ),
        (
            404,
            [("Content-Type", "text/plain"), (CORRELATION, TRACE)],
            json.dumps(error_wire("NOT_FOUND")).encode(),
        ),
        (
            500,
            [("Content-Type", "text/plain"), (CORRELATION, TRACE)],
            json.dumps(error_wire("UNAVAILABLE")).encode(),
        ),
        (
            503,
            _JSON_TRACE_HEADERS,
            (
                '{"error":{"code":"UNAVAILABLE","code":"UNAVAILABLE",'
                f'"message":"x","correlation_id":"{TRACE}"}}}}'
            ).encode(),
        ),
    ],
)
async def test_rejects_malformed_or_contradictory_business_envelopes(
    status: int, headers: list[tuple[str, str]], content: bytes
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return raw_response(status, headers, content)

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.get_public_listing_detail(
                ACTOR, LISTING_ID, correlation_id=TRACE
            )
    assert_contract_error(caught.value, Code.INVALID_RESPONSE)


@pytest.mark.parametrize(
    ("retry_headers", "expected"),
    [
        ([("Retry-After", "1")], Code.RATE_LIMITED),
        ([("Retry-After", "9999999999")], Code.RATE_LIMITED),
        ([], Code.INVALID_RESPONSE),
        ([("Retry-After", "1"), ("Retry-After", "2")], Code.INVALID_RESPONSE),
        ([("Retry-After", "0")], Code.INVALID_RESPONSE),
        ([("Retry-After", "-5")], Code.INVALID_RESPONSE),
        ([("Retry-After", "1.5")], Code.INVALID_RESPONSE),
        ([("Retry-After", "9" * 11)], Code.INVALID_RESPONSE),
        ([("Retry-After", "Wed, 21 Oct 2026 07:28:00 GMT")], Code.INVALID_RESPONSE),
    ],
)
async def test_retry_after_validation_and_zero_automatic_retries(
    retry_headers: list[tuple[str, str]], expected: Code
) -> None:
    attempts = 0

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return json_response(
            429, error_wire("RATE_LIMITED"), extra_headers=retry_headers
        )

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)

    assert_contract_error(caught.value, expected)
    assert attempts == 1


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_separated_non_json_proxy_fallback_and_correlation_guard(
    status: int,
) -> None:
    def absent_header(_: httpx.Request) -> httpx.Response:
        return raw_response(status, [("Content-Type", "text/html")], b"bad gateway")

    def matching_header(_: httpx.Request) -> httpx.Response:
        return raw_response(
            status,
            [("Content-Type", "text/plain"), (CORRELATION, TRACE)],
            b"unavailable",
        )

    def conflicting_header(_: httpx.Request) -> httpx.Response:
        return raw_response(
            status,
            [("Content-Type", "text/plain"), (CORRELATION, "other.trace")],
            b"unavailable",
        )

    for handler, expected in (
        (absent_header, Code.UNAVAILABLE),
        (matching_header, Code.UNAVAILABLE),
        (conflicting_header, Code.INVALID_RESPONSE),
    ):
        async with HttpDiscoveryGatewayClient(
            SETTINGS, transport=httpx.MockTransport(handler)
        ) as client:
            with pytest.raises(GatewayContractError) as caught:
                await client.search(ACTOR, BROWSE, 0, correlation_id=TRACE)
        assert_contract_error(caught.value, expected)


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (200, [("Content-Type", "application/json")], search_page_wire()),
        (
            200,
            [
                ("Content-Type", "application/json"),
                (CORRELATION, TRACE),
                (CORRELATION, TRACE),
            ],
            search_page_wire(),
        ),
        (
            200,
            [("Content-Type", "application/json"), (CORRELATION, "other.trace")],
            search_page_wire(),
        ),
        (
            200,
            [("Content-Type", "application/json"), (CORRELATION, "unsafe id")],
            search_page_wire(),
        ),
        (403, [("Content-Type", "application/json")], error_wire("FORBIDDEN")),
        (
            403,
            [("Content-Type", "application/json"), (CORRELATION, TRACE)],
            error_wire("FORBIDDEN", trace="other.trace"),
        ),
        (
            403,
            [("Content-Type", "application/json"), (CORRELATION, "other.trace")],
            error_wire("FORBIDDEN", trace="other.trace"),
        ),
    ],
)
async def test_mandatory_single_matching_correlation_header_never_adopts_provider_id(
    status: int, headers: list[tuple[str, str]], body: dict[str, object]
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return raw_response(
            status, headers, json.dumps(body, ensure_ascii=False).encode("utf-8")
        )

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(GatewayContractError) as caught:
            await client.search(ACTOR, COMBINED, 0, correlation_id=TRACE)
    assert_contract_error(caught.value, Code.INVALID_RESPONSE, TRACE)


async def test_active_correlation_propagation_concurrent_isolation_and_restore() -> (
    None
):
    observed: dict[int, str] = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        trace = request.headers[CORRELATION]
        offset = json.loads(request.content.decode("utf-8"))["offset"]
        observed[offset] = trace
        await asyncio.sleep(0)
        return json_response(
            200, search_page_wire(items=[], offset=offset), trace=trace
        )

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:

        async def run_with_context(name: str, offset: int) -> str:
            token = bind_correlation_id(name)
            try:
                page = await client.search(ACTOR, BROWSE, offset)
                assert page.items == ()
                assert active_correlation_id() == name
                return name
            finally:
                reset_correlation_id(token)

        results = await asyncio.gather(
            run_with_context("req-a", 0),
            run_with_context("req-b", 1),
            run_with_context("req-c", 2),
        )
        assert results == ["req-a", "req-b", "req-c"]
        assert observed == {0: "req-a", 1: "req-b", 2: "req-c"}
        assert active_correlation_id() is None


async def test_unsafe_correlation_falls_back_to_active_and_clears_context(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen_traces: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        trace = request.headers[CORRELATION]
        seen_traces.append(trace)
        return json_response(403, error_wire("FORBIDDEN", trace=trace), trace=trace)

    trace_filter = CorrelationIdFilter()
    caplog.handler.addFilter(trace_filter)
    outer_token = bind_correlation_id("outer.ctx")
    try:
        async with HttpDiscoveryGatewayClient(
            SETTINGS, transport=httpx.MockTransport(respond)
        ) as client:
            try:
                raise OSError(f"{SECRET_DIAG} {SECRET_KEYWORD}")
            except OSError:
                with pytest.raises(GatewayContractError) as s_err:
                    await client.search(
                        ACTOR, COMBINED, 0, correlation_id="unsafe\ntrace"
                    )
                with pytest.raises(GatewayContractError) as d_err:
                    await client.get_public_listing_detail(
                        ACTOR, LISTING_ID, correlation_id="unsafe trace"
                    )
        assert active_correlation_id() == "outer.ctx"
    finally:
        reset_correlation_id(outer_token)
        caplog.handler.removeFilter(trace_filter)

    assert seen_traces == ["outer.ctx", "outer.ctx"]
    assert_contract_error(s_err.value, Code.FORBIDDEN, "outer.ctx")
    assert_contract_error(d_err.value, Code.FORBIDDEN, "outer.ctx")

    records = [r for r in caplog.records if r.name.startswith("telegram_gateway.")]
    assert len(records) == 2
    assert "operation=search_listings error_code=FORBIDDEN" in records[0].getMessage()
    assert vars(records[0])["correlation_id"] == "outer.ctx"
    assert (
        "operation=get_public_listing_detail error_code=FORBIDDEN"
        in records[1].getMessage()
    )
    assert vars(records[1])["correlation_id"] == "outer.ctx"
    for record in records:
        assert record.exc_info is None
    for sentinel in (
        SECRET_DIAG,
        SECRET_KEYWORD,
        "37.654321",
        str(CITY_ID),
        "search_actor",
        SETTINGS.service_token,
    ):
        assert sentinel not in caplog.text
        assert sentinel not in repr(s_err.value)
        assert sentinel not in repr(d_err.value)


@pytest.mark.parametrize(
    ("active", "explicit"),
    [(None, None), (None, "unsafe\ntrace"), ("unsafe active", "unsafe trace")],
)
async def test_generates_uuid4_when_no_safe_correlation_exists(
    active: str | None, explicit: str | None
) -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        trace = request.headers[CORRELATION]
        parsed = UUID(trace)
        assert parsed.version == 4 and str(parsed) == trace
        seen.append(trace)
        return json_response(200, search_page_wire(items=[]), trace=trace)

    token = bind_correlation_id(active) if active is not None else None
    try:
        async with HttpDiscoveryGatewayClient(
            SETTINGS, transport=httpx.MockTransport(respond)
        ) as client:
            page = await client.search(ACTOR, BROWSE, 0, correlation_id=explicit)
        assert page.items == ()
    finally:
        if token is not None:
            reset_correlation_id(token)

    assert len(seen) == 1


async def test_search_interaction_russian_feedback_paging_and_filter_preservation() -> (
    None
):
    first_item = search_item_wire(listing_id=str(LISTING_ID))
    responses = iter(
        [
            (
                200,
                search_page_wire(
                    [first_item], limit=1, offset=0, has_more=True, next_offset=1
                ),
                None,
            ),
            (200, search_page_wire([], limit=1, offset=1), None),
            (
                200,
                search_page_wire(
                    [first_item], limit=1, offset=0, has_more=True, next_offset=1
                ),
                None,
            ),
            (
                200,
                search_page_wire(
                    [first_item],
                    limit=1,
                    offset=999,
                    has_more=False,
                    next_offset=None,
                    navigation_limit_reached=True,
                ),
                None,
            ),
            (404, error_wire("UNREGISTERED"), None),
            (403, error_wire("LEGAL_RECORDS_REQUIRED"), None),
            (403, error_wire("FORBIDDEN"), None),
            (429, error_wire("RATE_LIMITED"), [("Retry-After", "10")]),
            (503, error_wire("UNAVAILABLE"), None),
            (200, search_page_wire([first_item], limit=1, offset=1), None),
        ]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        status, body, extra = next(responses)
        trace = request.headers[CORRELATION]
        if (
            isinstance(body, dict)
            and "error" in body
            and isinstance(body["error"], dict)
        ):
            body = {"error": {**body["error"], "correlation_id": trace}}
        return json_response(status, body, trace=trace, extra_headers=extra)

    draft = replace(COMBINED, limit=1)
    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        service = SearchInteraction(client)
        page1 = await service.submit(ACTOR, draft)
        assert page1.message == "Найденные объявления"
        assert len(page1.items) == 1 and page1.state == SearchState(draft, 0, True)

        assert page1.state is not None
        empty = await service.navigate(ACTOR, page1.state, Navigation.NEXT)
        assert empty.message == (
            "На этой странице объявлений не найдено. Попробуйте изменить фильтры."
        )
        assert empty.items == () and empty.state == SearchState(draft, 1, False)

        assert empty.state is not None
        back = await service.navigate(ACTOR, empty.state, Navigation.BACK)
        assert back.message == "Найденные объявления" and back.state == page1.state

        capped = await service.navigate(
            ACTOR, SearchState(draft, 998, True), Navigation.NEXT
        )
        assert capped.navigation_limit_reached is True
        assert capped.message == (
            "Показаны первые 1000 объявлений. Уточните фильтры, чтобы продолжить поиск."
        )

        expected_errors = [
            (Code.UNREGISTERED, "Для поиска пройдите регистрацию через /start."),
            (
                Code.LEGAL_RECORDS_REQUIRED,
                "Откройте /start и подтвердите актуальные условия "
                "и уведомление о конфиденциальности.",
            ),
            (Code.FORBIDDEN, "У вас нет доступа к поиску."),
            (
                Code.RATE_LIMITED,
                "Вы ищете слишком часто. Повторите попытку позже.",
            ),
            (
                Code.UNAVAILABLE,
                "Поиск временно недоступен. Повторите попытку позже.",
            ),
        ]
        state = SearchState(draft, 1, False)
        for code, expected_msg in expected_errors:
            failed = await service.navigate(ACTOR, state, Navigation.RETRY)
            assert failed.error is code
            assert failed.message == expected_msg
            assert failed.items == ()
            assert failed.state is not None and failed.state.draft == draft

        recovered = await service.navigate(ACTOR, state, Navigation.RETRY)
        assert recovered.error is None and len(recovered.items) == 1


async def test_deep_link_continuation_through_concrete_client() -> None:
    summary = GatewayUserSummary(USER_ID, "User", "search_actor")
    entry_port = FakeIdentityEntryPort(
        [
            GatewayEntryResponse(GatewayRegistrationState.UNREGISTERED, None),
            GatewayEntryResponse(
                GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS, None
            ),
            GatewayEntryResponse(GatewayRegistrationState.REGISTERED_CURRENT, summary),
        ]
    )
    legal_port = FakeLegalRenewalPort(
        GatewayProfile(
            USER_ID,
            "User",
            "search_actor",
            registration_state=GatewayRegistrationState.REGISTERED_CURRENT,
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
        )
    )
    replies = iter(
        [
            (200, detail_wire(), None),
            (403, error_wire("FORBIDDEN"), None),
            (403, error_wire("LEGAL_RECORDS_REQUIRED"), None),
            (429, error_wire("RATE_LIMITED"), [("Retry-After", "15")]),
            (404, error_wire("NOT_FOUND"), None),
        ]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        status, body, extra = next(replies)
        trace = request.headers[CORRELATION]
        if (
            isinstance(body, dict)
            and "error" in body
            and isinstance(body["error"], dict)
        ):
            body = {"error": {**body["error"], "correlation_id": trace}}
        return json_response(status, body, trace=trace, extra_headers=extra)

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        service = ChannelDeepLinkContinuationService(
            entry=EntryInteractionService(entry_port),
            legal_renewal=legal_port,
            detail=client,
        )
        reg_gate = await service.open_listing_link(
            ACTOR, LISTING_ID, correlation_id=TRACE
        )
        assert reg_gate.screen is ChannelDeepLinkScreen.REGISTRATION_REQUIRED
        assert reg_gate.continuation is not None
        loaded = await service.complete_registration(
            ACTOR,
            reg_gate.continuation,
            display_name="User",
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
            correlation_id=TRACE,
        )
        assert loaded.screen is ChannelDeepLinkScreen.LISTING_DETAIL
        assert loaded.detail is not None and loaded.detail.listing_id == LISTING_ID

        legal_gate = await service.open_listing_link(
            ACTOR, LISTING_ID, correlation_id=TRACE
        )
        assert legal_gate.screen is ChannelDeepLinkScreen.LEGAL_UPDATE_REQUIRED
        assert legal_gate.continuation is not None
        denied = await service.complete_legal_renewal(
            ACTOR,
            legal_gate.continuation,
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
            correlation_id=TRACE,
        )
        assert denied.screen is ChannelDeepLinkScreen.ERROR
        assert denied.error_code is Code.FORBIDDEN

        stale_legal = await service.open_listing_link(
            ACTOR, LISTING_ID, correlation_id=TRACE
        )
        assert stale_legal.screen is ChannelDeepLinkScreen.ERROR
        assert stale_legal.error_code is Code.LEGAL_RECORDS_REQUIRED

        assert denied.continuation is not None
        limited = await service.complete_legal_renewal(
            ACTOR,
            denied.continuation,
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
            correlation_id=TRACE,
        )
        assert limited.screen is ChannelDeepLinkScreen.ERROR
        assert limited.error_code is Code.RATE_LIMITED

        unavailable = await service.complete_legal_renewal(
            ACTOR,
            denied.continuation,
            accepted_terms_version="terms-v1",
            acknowledged_privacy_notice_version="privacy-v1",
            correlation_id=TRACE,
        )
        assert unavailable.screen is ChannelDeepLinkScreen.LISTING_UNAVAILABLE
        assert unavailable.message == "Объявление сейчас недоступно."


async def test_search_http_accepts_ordered_tied_items_control() -> None:
    ordered_body = search_page_wire(
        [
            search_item_wire(listing_id=str(OTHER_ID)),
            search_item_wire(listing_id=str(LISTING_ID)),
        ]
    )

    def respond(_: httpx.Request) -> httpx.Response:
        return json_response(200, ordered_body)

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        page = await client.search(ACTOR, COMBINED, 0, correlation_id=TRACE)

    assert [item.listing_id for item in page.items] == [OTHER_ID, LISTING_ID]
    assert page.next_offset is None
    assert not page.navigation_limit_reached


async def test_a6_http_rejects_misordered_tied_items_and_recovers() -> None:
    ordered_body = search_page_wire(
        [
            search_item_wire(listing_id=str(OTHER_ID)),
            search_item_wire(listing_id=str(LISTING_ID)),
        ]
    )
    misordered_body = search_page_wire(
        [
            search_item_wire(listing_id=str(LISTING_ID)),
            search_item_wire(listing_id=str(OTHER_ID)),
        ]
    )
    responses = iter(
        [
            json_response(200, ordered_body),
            json_response(200, misordered_body),
            json_response(200, ordered_body),
        ]
    )
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return next(responses)

    async with HttpDiscoveryGatewayClient(
        SETTINGS, transport=httpx.MockTransport(respond)
    ) as client:
        control = await client.search(ACTOR, COMBINED, 0, correlation_id=TRACE)
        assert [item.listing_id for item in control.items] == [OTHER_ID, LISTING_ID]

        with pytest.raises(GatewayContractError) as caught:
            await client.search(ACTOR, COMBINED, 0, correlation_id=TRACE)
        assert_contract_error(caught.value, Code.INVALID_RESPONSE)

        recovered = await client.search(ACTOR, COMBINED, 0, correlation_id=TRACE)
        assert [item.listing_id for item in recovered.items] == [OTHER_ID, LISTING_ID]

    assert len(seen) == 3
