"""Authenticated city catalog and private listing draft ASGI contracts."""

import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest

from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
)
from marketplace.http.app import create_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import (
    AdministrativeAccess,
    AdminPermission,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.application.ports import (
    ConcurrentListingUpdateError,
    ListingDraftUnitOfWork,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.values import ListingId

pytestmark = pytest.mark.anyio
CITIES = "/api/v1/discovery/cities"
DRAFTS = "/api/v1/listings/drafts"
ACTOR = "X-Actor-Telegram-User-Id"
TOKEN = "fixture-drafts-service-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
OWNER = {ACTOR: "42"}
OTHER = {ACTOR: "43"}
MODERATOR = {ACTOR: "44"}
NOW = datetime(2026, 12, 13, tzinfo=UTC)
VERSIONS = RequiredLegalVersions("terms-v2", "privacy-v2")
LATITUDE, LONGITUDE = "55.751233", "37.612345"
CENTER = GeoPoint(Decimal("55.750000"), Decimal("37.610000"))
CITY = CityCatalogEntry(
    CityId(UUID(int=100)),
    "RU",
    "Киров",
    "Кировская область",
    center=CENTER,
    max_radius_km=10,
)
SAME_NAME = CityCatalogEntry(CityId(UUID(int=101)), "RU", "Киров", "Калужская область")
FOREIGN = CityCatalogEntry(CityId(UUID(int=102)), "BY", "Минск", "Минская область")
RETIRED = replace(FOREIGN, city_id=CityId(UUID(int=103)), status=CityStatus.RETIRED)
MERGED = replace(
    FOREIGN,
    city_id=CityId(UUID(int=104)),
    status=CityStatus.MERGED,
    merged_into_city_id=FOREIGN.city_id,
)
CITY_ID = str(CITY.city_id.value)
NOT_FOUND = str(UUID(int=999))
TITLE = "Private draft title"
DESCRIPTION = "Private full description"
PHOTO = "private-photo-file-id"
PRICE = {"amount": "0.00", "currency": "RUB", "period_unit": "DAY"}
LOCATION = {"city_id": CITY_ID}
COORDINATES = {"latitude": LATITUDE, "longitude": LONGITUDE}
FULL = {
    "title": TITLE,
    "description": DESCRIPTION,
    "rental_terms": "Pickup at noon",
    "category": "TOOLS",
    "price": PRICE,
    "location": LOCATION,
    "contact_preferences": {"mode": "IN_BOT_AND_DIRECT", "share_phone": True},
    "photos": [PHOTO],
}
ADAPTERS = Path(__file__).parents[1]
memory_identity = run_path(str(ADAPTERS / "identity/in_memory.py"))[
    "InMemoryIdentityUnitOfWork"
]
memory_catalog = run_path(str(ADAPTERS / "discovery/in_memory.py"))[
    "InMemoryCityCatalog"
]
memory_listings = run_path(str(ADAPTERS / "listings/in_memory.py"))[
    "InMemoryListingDraftUnitOfWork"
]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def registered_user(
    number: int, terms: str | None = VERSIONS.terms_version
) -> RegisteredUser:
    return RegisteredUser(
        user_id=UserId(UUID(int=number)),
        telegram_identity=TrustedTelegramIdentity(TelegramUserId(number)),
        display_name="Registered user",
        terms_acceptance=TermsOfServiceAcceptance(terms, NOW) if terms else None,
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            VERSIONS.privacy_notice_version, NOW
        ),
    )


class Scenario:
    def __init__(self) -> None:
        self.users = {
            user.telegram_identity.telegram_user_id: user
            for user in (
                registered_user(42),
                registered_user(43),
                registered_user(44),
                registered_user(45, "terms-v1"),
                registered_user(46, None),
            )
        }
        self.cities = {
            city.city_id: city for city in (CITY, SAME_NAME, FOREIGN, RETIRED, MERGED)
        }
        self.drafts: dict[ListingId, ListingDraft] = {}
        self.conflict = False

    def identities(self) -> IdentityUnitOfWork:
        moderator = self.users[TelegramUserId(44)].user_id
        access = AdministrativeAccess(
            moderator, permissions=frozenset({AdminPermission.MODERATE_LISTINGS})
        )
        return memory_identity(self.users, administrative_access={moderator: access})

    async def before_save(self) -> None:
        if self.conflict:
            raise ConcurrentListingUpdateError("Private conflict details")

    def uow(self) -> ListingDraftUnitOfWork:
        return memory_listings(
            self.identities(),
            memory_catalog(tuple(self.cities.values())),
            self.drafts,
            before_save=self.before_save,
        )

    def client(self) -> httpx.AsyncClient:
        app = create_app(
            settings=MarketplaceHttpSettings(TOKEN, VERSIONS),
            identity_service=IdentityService(
                self.identities,
                clock=lambda: NOW,
                user_id_factory=lambda: UserId(UUID(int=1)),
            ),
            uow_factory=self.identities,
            readiness_check=AsyncMock(),
            listing_uow_factory=self.uow,
        )
        return httpx.AsyncClient(
            base_url="http://test",
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        )


@pytest.fixture
def scenario() -> Scenario:
    return Scenario()


@pytest.fixture
async def client(scenario: Scenario) -> AsyncIterator[httpx.AsyncClient]:
    async with scenario.client() as client:
        yield client


def assert_error(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert set(error) == {"code", "message", "correlation_id"}
    assert error["code"] == code
    assert error["correlation_id"] == response.headers["X-Correlation-Id"]


async def create(client: httpx.AsyncClient, **body: object) -> dict[str, object]:
    response = await client.post(
        DRAFTS, headers=AUTH | OWNER, json={"title": TITLE} | body
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ({ACTOR: "bad"}, 401, "UNAUTHORIZED_SERVICE"),
        ({"Authorization": "Bearer wrong", **OWNER}, 401, "UNAUTHORIZED_SERVICE"),
        (AUTH, 400, "VALIDATION_ERROR"),
        (AUTH | {ACTOR: "4x"}, 400, "VALIDATION_ERROR"),
        (AUTH | {ACTOR: "9223372036854775808"}, 400, "VALIDATION_ERROR"),
        (AUTH | {ACTOR: "99"}, 404, "UNREGISTERED"),
        (AUTH | {ACTOR: "45"}, 403, "FORBIDDEN"),
        (AUTH | {ACTOR: "46"}, 403, "FORBIDDEN"),
    ],
)
async def test_protected_routes(
    client: httpx.AsyncClient, headers: dict[str, str], status: int, code: str
) -> None:
    detail = f"{DRAFTS}/{NOT_FOUND}"
    for method, path, body in (
        ("GET", CITIES, None),
        ("GET", DRAFTS, None),
        ("GET", detail, None),
        ("POST", DRAFTS, {"title": TITLE}),
        ("PATCH", detail, {"title": TITLE}),
    ):
        response = await client.request(method, path, headers=headers, json=body)
        assert_error(response, status, code)


async def test_mutations_reject_actor_spoofing_and_echo_correlation(
    client: httpx.AsyncClient, scenario: Scenario
) -> None:
    headers = AUTH | OWNER | {"X-Correlation-Id": "draft-review_42"}
    spoof = {"title": TITLE, "claimed_telegram_user_id": 43}
    response = await client.post(DRAFTS, headers=headers, json=spoof)
    assert_error(response, 403, "ACTOR_MISMATCH")
    assert response.headers["X-Correlation-Id"] == "draft-review_42"
    assert not scenario.drafts

    draft = await create(client, claimed_telegram_user_id=42)
    response = await client.patch(
        f"{DRAFTS}/{draft['listing_id']}", headers=AUTH | OWNER, json=spoof
    )
    assert_error(response, 403, "ACTOR_MISMATCH")
    assert UUID(response.headers["X-Correlation-Id"]).version == 4


async def test_city_selection(client: httpx.AsyncClient) -> None:
    response = await client.get(CITIES, headers=AUTH | OWNER)
    assert response.status_code == 200
    assert response.json() == {
        "cities": [
            {
                "city_id": str(city.city_id.value),
                "country_code": city.country_code,
                "name_ru": city.name_ru,
                "region_name": city.region_name,
                "label": label,
            }
            for city, label in (
                (CITY, "Киров, Кировская область"),
                (SAME_NAME, "Киров, Калужская область"),
                (FOREIGN, "Минск"),
            )
        ]
    }
    filtered = await client.get(
        CITIES, headers=AUTH | OWNER, params={"country_code": "BY", "query": "  МИН  "}
    )
    assert filtered.status_code == 200
    assert [city["label"] for city in filtered.json()["cities"]] == ["Минск"]
    no_match = await client.get(
        CITIES, headers=AUTH | OWNER, params={"country_code": "BY", "query": "Киров"}
    )
    assert no_match.json() == {"cities": []}


@pytest.mark.parametrize(
    "params",
    [
        {"country_code": "ru"},
        {"country_code": "РУ"},
        {"country_code": "RUS"},
        {"country_code": ""},
        {"query": ""},
        {"query": "  "},
        {"query": "\tКиров"},
        {"query": "Кир\x00ов"},
        {"query": "Киров\u2028"},
        {"query": "я" * 101},
    ],
)
async def test_city_filter_validation(
    client: httpx.AsyncClient, params: dict[str, str]
) -> None:
    assert_error(
        await client.get(CITIES, headers=AUTH | OWNER, params=params),
        400,
        "VALIDATION_ERROR",
    )


async def test_minimal_draft(client: httpx.AsyncClient, scenario: Scenario) -> None:
    draft = await create(client)
    assert draft == {
        "listing_id": draft["listing_id"],
        "owner_user_id": str(UUID(int=42)),
        "status": "DRAFT",
        "is_public": False,
        "is_ready_for_submission": False,
        "missing_submission_fields": [
            "description",
            "rental_terms",
            "category",
            "price",
            "location",
        ],
        "title": TITLE,
        "description": None,
        "rental_terms": None,
        "category": None,
        "price": None,
        "location": None,
        "photos": [],
        "contact_preferences": {
            "mode": "IN_BOT_ONLY",
            "share_telegram_username": False,
            "share_phone": False,
            "share_email": False,
        },
        "created_at": draft["created_at"],
        "updated_at": draft["created_at"],
    }
    created_at = str(draft["created_at"])
    assert created_at.endswith("Z") and datetime.fromisoformat(created_at).tzinfo is UTC
    stored = scenario.drafts[ListingId(UUID(str(draft["listing_id"])))]
    assert stored.owner_user_id == UserId(UUID(int=42))


@pytest.mark.parametrize(
    ("amount", "coordinates"),
    [("0.00", None), ("9999999999999999.99", COORDINATES)],
)
async def test_complete_draft(
    client: httpx.AsyncClient,
    scenario: Scenario,
    amount: str,
    coordinates: dict[str, str] | None,
) -> None:
    price = PRICE | {"amount": amount}
    draft = await create(
        client,
        **(
            FULL | {"price": price, "location": LOCATION | {"coordinates": coordinates}}
        ),
    )
    assert draft["is_ready_for_submission"] is True
    assert draft["missing_submission_fields"] == []
    assert draft["price"] == price
    assert draft["location"] == {
        "city_id": CITY_ID,
        "has_coordinates": coordinates is not None,
    }
    assert draft["photos"] == [PHOTO]
    assert draft["contact_preferences"] == {
        "mode": "IN_BOT_AND_DIRECT",
        "share_telegram_username": False,
        "share_phone": True,
        "share_email": False,
    }
    saved = scenario.drafts[ListingId(UUID(str(draft["listing_id"])))]
    assert saved.location and saved.price
    assert saved.price.amount == Decimal(amount)
    assert saved.location.coordinates == (
        GeoPoint(Decimal(LATITUDE), Decimal(LONGITUDE)) if coordinates else None
    )


@pytest.mark.parametrize(
    ("patch", "status"),
    [
        *[({"price": PRICE | {"amount": value}}, 422) for value in (0.25, 1, False)],
        *[
            ({"price": PRICE | {"amount": value}}, 400)
            for value in (
                "0.001",
                " 1",
                "1\n",
                "١.٠٠",
                "1e2",
                "NaN",
                "1_2",
                "1..0",
                "-1",
            )
        ],
        ({"price": PRICE | {"currency": "GBP"}}, 422),
        ({"price": PRICE | {"extra": "value"}}, 422),
        ({"title": True}, 422),
        ({"owner_user_id": str(UUID(int=1))}, 422),
        ({"contact_preferences": {"mode": "IN_BOT_AND_DIRECT", "share_phone": 1}}, 422),
        (
            {"location": LOCATION | {"coordinates": COORDINATES | {"latitude": 55.75}}},
            422,
        ),
        (
            {"location": LOCATION | {"coordinates": COORDINATES | {"latitude": "91"}}},
            400,
        ),
        (
            {
                "location": LOCATION
                | {"coordinates": COORDINATES | {"longitude": "38.0"}}
            },
            400,
        ),
        (
            {
                "location": LOCATION
                | {"coordinates": COORDINATES | {"latitude": "55e0"}}
            },
            400,
        ),
        *[
            ({"location": {"city_id": value}}, 400)
            for value in (
                NOT_FOUND,
                str(RETIRED.city_id.value),
                str(MERGED.city_id.value),
                "{" + CITY_ID + "}",
            )
        ],
    ],
)
async def test_invalid_create(
    client: httpx.AsyncClient, scenario: Scenario, patch: dict[str, object], status: int
) -> None:
    response = await client.post(
        DRAFTS, headers=AUTH | OWNER, json={"title": TITLE} | patch
    )
    assert_error(response, status, "VALIDATION_ERROR")
    assert scenario.drafts == {}


async def test_owner_listing_and_private_reads(client: httpx.AsyncClient) -> None:
    first = await create(client)
    second = await create(client, title="Another draft")
    other = await client.post(
        DRAFTS, headers=AUTH | OTHER, json={"title": "Other owner"}
    )
    assert other.status_code == 201
    own = await client.get(DRAFTS, headers=AUTH | OWNER)
    assert own.status_code == 200
    assert sorted(own.json()["drafts"], key=lambda item: item["title"]) == [
        second,
        first,
    ]
    assert (await client.get(DRAFTS, headers=AUTH | MODERATOR)).json() == {"drafts": []}
    path = f"{DRAFTS}/{first['listing_id']}"
    response = await client.get(path, headers=AUTH | OWNER)
    assert response.status_code == 200 and response.json() == first
    compact = UUID(str(first["listing_id"])).hex
    assert (
        await client.get(f"{DRAFTS}/{compact}", headers=AUTH | OWNER)
    ).json() == first
    for actor in (OTHER, MODERATOR):
        assert_error(await client.get(path, headers=AUTH | actor), 403, "FORBIDDEN")
        assert_error(
            await client.patch(
                path, headers=AUTH | actor, json={"title": "Unauthorized edit"}
            ),
            403,
            "FORBIDDEN",
        )
    for method, body in (("GET", None), ("PATCH", {"title": TITLE})):
        assert_error(
            await client.request(
                method, f"{DRAFTS}/{NOT_FOUND}", headers=AUTH | OWNER, json=body
            ),
            404,
            "NOT_FOUND",
        )
        assert_error(
            await client.request(
                method, f"{DRAFTS}/bad-uuid", headers=AUTH | OWNER, json=body
            ),
            400,
            "VALIDATION_ERROR",
        )


@pytest.mark.parametrize("inactive", [RETIRED, MERGED])
async def test_patch_preserves_location_until_explicitly_cleared(
    client: httpx.AsyncClient, scenario: Scenario, inactive: CityCatalogEntry
) -> None:
    draft = await create(
        client, **(FULL | {"location": LOCATION | {"coordinates": COORDINATES}})
    )
    path = f"{DRAFTS}/{draft['listing_id']}"
    identifier = ListingId(UUID(str(draft["listing_id"])))
    stored = scenario.drafts[identifier]
    scenario.cities[CITY.city_id] = replace(inactive, city_id=CITY.city_id)

    updated = await client.patch(
        path, headers=AUTH | OWNER, json={"title": "Updated title"}
    )
    assert updated.status_code == 200
    assert updated.json() == draft | {
        "title": "Updated title",
        "updated_at": updated.json()["updated_at"],
    }
    assert scenario.drafts[identifier].location == stored.location
    invalid = await client.patch(
        path, headers=AUTH | OWNER, json={"location": LOCATION}
    )
    assert_error(invalid, 400, "VALIDATION_ERROR")

    clears = dict.fromkeys(
        ("description", "rental_terms", "category", "price", "location")
    )
    cleared = await client.patch(path, headers=AUTH | OWNER, json=clears)
    assert cleared.status_code == 200
    assert cleared.json() == updated.json() | clears | {
        "is_ready_for_submission": False,
        "missing_submission_fields": list(clears),
        "updated_at": cleared.json()["updated_at"],
    }


@pytest.mark.parametrize(
    ("patch", "status"),
    [
        ({}, 422),
        ({"claimed_telegram_user_id": 42}, 422),
        ({"title": None}, 422),
        ({"contact_preferences": None}, 422),
        ({"photos": None}, 422),
        ({"title": "ab", "description": None}, 400),
        ({"photos": [PHOTO, PHOTO]}, 400),
        ({"price": PRICE | {"amount": "1.999"}}, 400),
        ({"extra": None}, 422),
    ],
)
async def test_invalid_patch_leaves_draft_unchanged(
    client: httpx.AsyncClient, scenario: Scenario, patch: dict[str, object], status: int
) -> None:
    draft = await create(client, **FULL)
    identifier = ListingId(UUID(str(draft["listing_id"])))
    before = scenario.drafts[identifier]
    path = f"{DRAFTS}/{draft['listing_id']}"
    response = await client.patch(path, headers=AUTH | OWNER, json=patch)
    assert_error(response, status, "VALIDATION_ERROR")
    assert scenario.drafts[identifier] is before


async def test_conflict_leaves_draft_unchanged(
    client: httpx.AsyncClient, scenario: Scenario
) -> None:
    draft = await create(client)
    scenario.conflict = True
    path = f"{DRAFTS}/{draft['listing_id']}"
    response = await client.patch(
        path, headers=AUTH | OWNER, json={"title": "Updated title"}
    )
    assert_error(response, 409, "CONFLICT")
    assert "Private conflict details" not in response.text
    assert (await client.get(path, headers=AUTH | OWNER)).json() == draft


async def test_logs_omit_private_inputs(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="marketplace.http"):
        draft = await create(
            client, **(FULL | {"location": LOCATION | {"coordinates": COORDINATES}})
        )
        path = f"{DRAFTS}/{draft['listing_id']}"
        response = await client.patch(
            path,
            headers=AUTH | OWNER,
            json={"location": LOCATION | {"coordinates": COORDINATES}},
        )
        assert response.status_code == 200
        assert response.json()["location"] == {
            "city_id": CITY_ID,
            "has_coordinates": True,
        }
        invalid = await client.patch(
            path, headers=AUTH | OWNER, json={"photos": [PHOTO, PHOTO]}
        )
        assert_error(invalid, 400, "VALIDATION_ERROR")
        query = await client.get(
            CITIES, headers=AUTH | OWNER, params={"query": "private-query-marker"}
        )
        assert query.status_code == 200
    logs = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name == "marketplace.http.access"
    )
    assert f"route={DRAFTS}/{{listing_id}}" in logs
    for private in (
        TOKEN,
        LATITUDE,
        LONGITUDE,
        TITLE,
        DESCRIPTION,
        PHOTO,
        "private-query-marker",
        "query=",
        str(draft["listing_id"]),
    ):
        assert private not in logs
