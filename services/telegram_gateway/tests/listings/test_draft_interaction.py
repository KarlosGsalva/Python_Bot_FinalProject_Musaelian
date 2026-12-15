"""LST-10b private listing draft application workflow and port orchestration."""

import ast
import asyncio
import re
import subprocess
import sys
from dataclasses import fields, replace
from pathlib import Path
from uuid import UUID

import pytest

from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayTelegramActor,
)
from telegram_gateway.identity.contract import (
    GatewayContractErrorCode as ErrorCode,
)
from telegram_gateway.identity.profile_contract import GATEWAY_UNSET
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.domain import draft_navigation as nav

ACTOR = GatewayTelegramActor(42)
LISTING = UUID(int=1)
OWNER = UUID(int=2)
CITY_ID = UUID(int=3)
CITY = dto.GatewayCityOption(CITY_ID, "RU", "Москва", "Москва", "Москва")
DRAFT = dto.GatewayListingDraft(LISTING, OWNER, "Дрель")
CATEGORY = dto.GatewayListingCategory.TOOLS
CURRENCY = dto.GatewayCurrency.RUB
PERIOD = dto.GatewayRentalPeriodUnit.DAY
CONTACT = dto.GatewayContactPreferences()
READY = replace(
    DRAFT,
    is_ready_for_submission=True,
    description="Дрель с набором свёрл.",
    rental_terms="Самовывоз",
    category=CATEGORY,
    price=dto.GatewayPrice("12,30", CURRENCY, PERIOD),
    location=dto.GatewayDraftLocation(CITY_ID, True),
    photos=("opaque-id",),
)
CID = "request-42"


def assert_russian(message: str) -> None:
    assert re.search(r"[А-Яа-яЁё]", message)
    assert not re.search(r"[A-Za-z_<>]", message)


def assert_error(view: nav.DraftView, code: ErrorCode, listing: UUID | None) -> None:
    assert view.screen is nav.DraftScreen.ERROR
    assert view.error_code is code
    assert view.selected_listing_id == listing
    assert view.draft is view.submission is None
    assert_russian(view.message)


def assert_correction(view: nav.DraftView, field: str, listing: UUID | None) -> None:
    assert view.screen is nav.DraftScreen.FIELD_CORRECTION
    assert view.invalid_field == field
    assert view.selected_listing_id == listing
    back = nav.DraftAction.BACK_TO_DRAFT if listing else nav.DraftAction.BACK_TO_DRAFTS
    assert back in view.options
    assert_russian(view.message)


def test_draft_application_imports_stdlib_and_gateway_only() -> None:
    src = Path(__file__).resolve().parents[2] / "src"
    names = (
        "telegram_gateway.listings.application.draft_operations",
        "telegram_gateway.listings.application.drafts",
    )
    subprocess.run(
        [sys.executable, "-E", "-B", "-S", "-c", f"import {', '.join(names)}"],
        cwd=src,
        check=True,
    )
    for path in (src / "telegram_gateway/listings/application").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.Import | ast.ImportFrom):
                imports = [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
                for name in imports:
                    assert not {
                        "aiogram",
                        "httpx",
                        "redis",
                        "marketplace",
                    }.intersection(name.split(".")), path


class FakeDraftPort:
    def __init__(self) -> None:
        self.drafts: dict[UUID, dto.GatewayListingDraft] = {}
        self.calls: list[tuple[str, GatewayTelegramActor, str | None, object]] = []
        self.failure: ErrorCode | None = None

    def record(
        self,
        name: str,
        actor: GatewayTelegramActor,
        cid: str | None,
        payload: object,
    ) -> None:
        self.calls.append((name, actor, cid, payload))
        if self.failure:
            raise GatewayContractError(self.failure, "<internal_diagnostic>")

    async def list_cities(
        self,
        actor: GatewayTelegramActor,
        *,
        country_code: str | None = None,
        query: str | None = None,
        correlation_id: str | None = None,
    ) -> tuple[dto.GatewayCityOption, ...]:
        self.record("cities", actor, correlation_id, (country_code, query))
        return (CITY,) if query in (None, "Мос") else ()

    async def create_draft(
        self,
        actor: GatewayTelegramActor,
        request: dto.GatewayCreateDraftRequest,
        *,
        correlation_id: str | None = None,
    ) -> dto.GatewayListingDraft:
        self.record("create", actor, correlation_id, request)
        draft = replace(DRAFT, title=request.title)
        self.drafts[LISTING] = draft
        return draft

    async def list_own_drafts(
        self,
        actor: GatewayTelegramActor,
        *,
        correlation_id: str | None = None,
    ) -> tuple[dto.GatewayListingDraft, ...]:
        self.record("list", actor, correlation_id, None)
        return tuple(self.drafts.values())

    def get(self, listing: UUID) -> dto.GatewayListingDraft:
        if listing not in self.drafts:
            raise GatewayContractError(ErrorCode.NOT_FOUND)
        return self.drafts[listing]

    async def get_own_draft(
        self,
        actor: GatewayTelegramActor,
        listing_id: UUID,
        *,
        correlation_id: str | None = None,
    ) -> dto.GatewayListingDraft:
        self.record("get", actor, correlation_id, listing_id)
        return self.get(listing_id)

    async def edit_draft(
        self,
        actor: GatewayTelegramActor,
        listing_id: UUID,
        request: dto.GatewayEditDraftRequest,
        *,
        correlation_id: str | None = None,
    ) -> dto.GatewayListingDraft:
        self.record("edit", actor, correlation_id, (listing_id, request))
        current = self.get(listing_id)
        patch = {
            field.name: value
            for field in fields(request)
            if (value := getattr(request, field.name)) is not GATEWAY_UNSET
        }
        if isinstance(location := patch.get("location"), dto.GatewayLocationInput):
            patch["location"] = dto.GatewayDraftLocation(
                location.city_id,
                location.coordinates is not None,
            )
        updated = replace(current, **patch)
        self.drafts[listing_id] = updated
        return updated


class FakeSubmissionPort:
    def __init__(self, draft_port: FakeDraftPort) -> None:
        self.draft_port = draft_port
        self.state = dto.GatewaySubmissionState.PENDING_MODERATION
        self.failure: ErrorCode | None = None

    async def submit_draft(
        self,
        actor: GatewayTelegramActor,
        listing_id: UUID,
        *,
        correlation_id: str | None = None,
    ) -> dto.GatewaySubmissionStatus:
        self.draft_port.record("submit", actor, correlation_id, listing_id)
        if self.failure:
            raise GatewayContractError(self.failure)
        if not self.draft_port.get(listing_id).is_ready_for_submission:
            raise GatewayContractError(ErrorCode.VALIDATION_ERROR)
        return dto.GatewaySubmissionStatus(listing_id, self.state)


def test_open_create_search_edit_clear_and_submit_workflow() -> None:
    async def exercise() -> None:
        port = FakeDraftPort()
        submission = FakeSubmissionPort(port)
        service = ListingDraftInteractionService(port, submission_port=submission)
        assert (await service.open_drafts(ACTOR, correlation_id=CID)).drafts == ()
        assert (
            await service.create_draft(ACTOR, "Дрель", correlation_id=CID)
        ).draft == DRAFT
        assert (await service.open_drafts(ACTOR, correlation_id=CID)).drafts == (DRAFT,)
        assert (
            await service.open_draft(ACTOR, str(LISTING), correlation_id=CID)
        ).draft == DRAFT
        assert (
            await service.search_cities(ACTOR, query="Мос", correlation_id=CID)
        ).cities == (CITY,)
        assert (
            await service.search_cities(
                ACTOR, query="К", country_code=None, correlation_id=CID
            )
        ).cities == ()
        edits = (
            ("update_title", ("Перфоратор",), {}, "title", "Перфоратор"),
            (
                "update_description",
                ("Описание предмета",),
                {},
                "description",
                "Описание предмета",
            ),
            ("update_rental_terms", ("Самовывоз",), {}, "rental_terms", "Самовывоз"),
            ("update_category", (CATEGORY,), {}, "category", CATEGORY),
            (
                "update_price",
                (),
                {"amount": "12,30", "currency": CURRENCY, "period_unit": PERIOD},
                "price",
                READY.price,
            ),
            (
                "update_location",
                (),
                {"city_id": str(CITY_ID)},
                "location",
                dto.GatewayDraftLocation(CITY_ID, False),
            ),
            (
                "update_location",
                (),
                {"city_id": CITY_ID, "latitude": "0", "longitude": "45.123456"},
                "location",
                READY.location,
            ),
            (
                "update_contact_preferences",
                (CONTACT,),
                {},
                "contact_preferences",
                CONTACT,
            ),
            ("update_photos", (["id", "id2"],), {}, "photos", ("id", "id2")),
            ("update_description", (None,), {}, "description", None),
            ("update_rental_terms", (None,), {}, "rental_terms", None),
            ("update_category", (None,), {}, "category", None),
            ("clear_price", (), {}, "price", None),
            ("clear_location", (), {}, "location", None),
            ("update_photos", ((),), {}, "photos", ()),
        )
        for operation, args, kwargs, field, expected in edits:
            view = await getattr(service, operation)(
                ACTOR,
                LISTING,
                *args,
                **kwargs,
                correlation_id=CID,
            )
            assert view.screen is nav.DraftScreen.DRAFT_DETAIL
            assert getattr(view.draft, field) == expected
            assert view.selected_listing_id == LISTING
            if operation == "update_location" and "latitude" in kwargs:
                sent = port.calls[-1][3]
                assert isinstance(sent, tuple)
                assert sent[1].location.coordinates.latitude == "0"
                assert "45.123456" not in repr(view)
        assert_error(
            await service.submit_draft(ACTOR, LISTING, correlation_id=CID),
            ErrorCode.VALIDATION_ERROR,
            LISTING,
        )
        port.drafts[LISTING] = READY
        ready = await service.open_draft(ACTOR, LISTING, correlation_id=CID)
        assert nav.DraftAction.SUBMIT_FOR_MODERATION in ready.options
        for state in dto.GatewaySubmissionState:
            submission.state = state
            view = await service.submit_draft(ACTOR, str(LISTING), correlation_id=CID)
            assert view.submission and view.submission.state is state
            if state is dto.GatewaySubmissionState.REJECTED:
                await service.update_description(
                    ACTOR, LISTING, "Исправленное описание", correlation_id=CID
                )
                assert port.drafts[LISTING].description == "Исправленное описание"
                submission.state = dto.GatewaySubmissionState.PENDING_MODERATION
                resubmitted = await service.submit_draft(
                    ACTOR, LISTING, correlation_id=CID
                )
                assert (
                    resubmitted.submission
                    and resubmitted.submission.state is submission.state
                )
        assert [
            (name, payload) for name, _, _, payload in port.calls if name == "cities"
        ] == [
            ("cities", ("RU", "Мос")),
            ("cities", (None, "К")),
        ]
        assert all(actor is ACTOR and cid == CID for _, actor, cid, _ in port.calls)
        assert {name for name, *_ in port.calls} == {
            "list",
            "get",
            "create",
            "edit",
            "cities",
            "submit",
        }

    asyncio.run(exercise())


OPERATIONS = (
    ("open_drafts", (), {}),
    ("open_draft", ("bad",), {}),
    ("create_draft", (" ",), {}),
    ("search_cities", (), {"query": True}),
    ("update_title", (LISTING, " "), {}),
    ("update_description", (LISTING, 1), {}),
    ("update_rental_terms", (LISTING, True), {}),
    ("update_category", (LISTING, "TOOLS"), {}),
    (
        "update_price",
        (LISTING,),
        {"amount": True, "currency": CURRENCY, "period_unit": PERIOD},
    ),
    ("clear_price", ("bad",), {}),
    ("update_location", (LISTING,), {"city_id": "bad"}),
    ("clear_location", ("bad",), {}),
    ("update_contact_preferences", (LISTING, {}), {}),
    ("update_photos", (LISTING, "file_id"), {}),
    ("submit_draft", ("bad",), {}),
)


@pytest.mark.parametrize(("operation", "args", "kwargs"), OPERATIONS)
def test_invalid_actor_preempts_all_input_processing_and_calls(
    operation: str,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> None:
    port = FakeDraftPort()
    service = ListingDraftInteractionService(
        port, submission_port=FakeSubmissionPort(port)
    )
    view = asyncio.run(getattr(service, operation)(object(), *args, **kwargs))
    assert_error(view, ErrorCode.ACTOR_MISMATCH, None)
    assert not port.calls


@pytest.mark.parametrize(
    ("operation", "args", "kwargs", "field", "listing"),
    [
        ("create_draft", (" ",), {}, "title", None),
        ("search_cities", (), {"query": 32}, "city_query", None),
        ("search_cities", (), {"country_code": 32}, "city_query", None),
        ("update_title", (LISTING, " "), {}, "title", LISTING),
        ("update_description", (LISTING, False), {}, "description", LISTING),
        ("update_rental_terms", (LISTING, 12), {}, "rental_terms", LISTING),
        ("update_category", (LISTING, "TOOLS"), {}, "category", LISTING),
        (
            "update_price",
            (LISTING,),
            {"amount": "1e2", "currency": CURRENCY, "period_unit": PERIOD},
            "price",
            LISTING,
        ),
        ("update_location", (LISTING,), {"city_id": "Москва"}, "location", LISTING),
        (
            "update_location",
            (LISTING,),
            {"city_id": CITY_ID, "latitude": "0"},
            "location",
            LISTING,
        ),
        (
            "update_location",
            (LISTING,),
            {"city_id": CITY_ID, "longitude": "0"},
            "location",
            LISTING,
        ),
        (
            "update_location",
            (LISTING,),
            {"city_id": CITY_ID, "latitude": "0", "longitude": False},
            "location",
            LISTING,
        ),
        (
            "update_contact_preferences",
            (LISTING, None),
            {},
            "contact_preferences",
            LISTING,
        ),
        ("update_photos", (LISTING, "file_id"), {}, "photos", LISTING),
        ("update_photos", (LISTING, b"file_id"), {}, "photos", LISTING),
        ("update_photos", (LISTING, iter(("id",))), {}, "photos", LISTING),
        ("update_photos", (LISTING, [True]), {}, "photos", LISTING),
    ],
)
def test_local_input_failures_keep_the_correctable_field(
    operation: str,
    args: tuple[object, ...],
    kwargs: dict[str, object],
    field: str,
    listing: UUID | None,
) -> None:
    port = FakeDraftPort()
    service = ListingDraftInteractionService(port)
    view = asyncio.run(getattr(service, operation)(ACTOR, *args, **kwargs))
    assert_correction(view, field, listing)
    assert not port.calls


@pytest.mark.parametrize("operation", ("open_draft", "clear_price", "submit_draft"))
@pytest.mark.parametrize(
    "bad_id", ("bad", 101, "{00000000-0000-0000-0000-000000000001}")
)
def test_invalid_listing_ids_never_reach_a_port(operation: str, bad_id: object) -> None:
    port = FakeDraftPort()
    service = ListingDraftInteractionService(
        port, submission_port=FakeSubmissionPort(port)
    )
    view = asyncio.run(getattr(service, operation)(ACTOR, bad_id))
    assert_error(view, ErrorCode.VALIDATION_ERROR, None)
    assert not port.calls


@pytest.mark.parametrize(
    ("operation", "args", "kwargs", "field", "listing"),
    [
        ("create_draft", ("X",), {}, "title", None),
        ("search_cities", (), {"query": "М"}, "city_query", None),
        ("update_title", (LISTING, "X"), {}, "title", LISTING),
        ("update_description", (LISTING, "X"), {}, "description", LISTING),
        ("update_rental_terms", (LISTING, " "), {}, "rental_terms", LISTING),
        ("update_category", (LISTING, CATEGORY), {}, "category", LISTING),
        (
            "update_price",
            (LISTING,),
            {
                "amount": "-9999999999999999999.000",
                "currency": CURRENCY,
                "period_unit": PERIOD,
            },
            "price",
            LISTING,
        ),
        ("clear_price", (LISTING,), {}, "price", LISTING),
        (
            "update_location",
            (LISTING,),
            {"city_id": CITY_ID, "latitude": "91.1234567", "longitude": "180.042"},
            "location",
            LISTING,
        ),
        ("clear_location", (LISTING,), {}, "location", LISTING),
        (
            "update_contact_preferences",
            (LISTING, dto.GatewayContactPreferences(share_phone=True)),
            {},
            "contact_preferences",
            LISTING,
        ),
        ("update_photos", (LISTING, ["a", "a", "bad photo"]), {}, "photos", LISTING),
    ],
)
def test_marketplace_owns_business_validation_and_preserves_draft(
    operation: str,
    args: tuple[object, ...],
    kwargs: dict[str, object],
    field: str,
    listing: UUID | None,
) -> None:
    port = FakeDraftPort()
    port.drafts[LISTING] = DRAFT
    port.failure = ErrorCode.VALIDATION_ERROR
    service = ListingDraftInteractionService(port)
    view = asyncio.run(
        getattr(service, operation)(ACTOR, *args, **kwargs, correlation_id=CID)
    )
    assert_correction(view, field, listing)
    assert len(port.calls) == 1 and port.calls[0][2] == CID
    assert port.drafts == {LISTING: DRAFT}
    for secret in ("91.1234567", "180.042"):
        assert secret not in repr(view)
        assert secret not in view.message


@pytest.mark.parametrize(
    "code",
    [
        "NOT_FOUND",
        "CONFLICT",
        "FORBIDDEN",
        "LEGAL_RECORDS_REQUIRED",
        "UNREGISTERED",
        "RATE_LIMITED",
        "UNAVAILABLE",
        "INVALID_RESPONSE",
        "ACTOR_MISMATCH",
    ],
)
def test_port_errors_propagate_safely(code: str) -> None:
    async def exercise() -> None:
        error = ErrorCode(code)
        port = FakeDraftPort()
        port.failure = error
        submission = FakeSubmissionPort(port)
        service = ListingDraftInteractionService(port, submission_port=submission)
        assert_error(await service.open_drafts(ACTOR), error, None)
        assert_error(await service.open_draft(ACTOR, LISTING), error, LISTING)
        assert_error(await service.create_draft(ACTOR, "Дрель"), error, None)
        assert_error(await service.search_cities(ACTOR), error, None)
        assert_error(
            await service.update_title(ACTOR, LISTING, "Дрель"), error, LISTING
        )
        port.failure = None
        submission.failure = error
        assert_error(await service.submit_draft(ACTOR, LISTING), error, LISTING)

    asyncio.run(exercise())


@pytest.mark.parametrize("error", tuple(ErrorCode))
def test_submission_errors_have_safe_recovery(error: ErrorCode) -> None:
    async def exercise() -> None:
        port = FakeDraftPort()
        submission = FakeSubmissionPort(port)
        submission.failure = error
        service = ListingDraftInteractionService(port, submission_port=submission)
        view = await service.submit_draft(ACTOR, LISTING)
        assert_error(view, error, LISTING)
        action = nav.DraftAction
        recoveries = {
            ErrorCode.VALIDATION_ERROR: "обязательные поля",
            ErrorCode.CONFLICT: "изменился",
            ErrorCode.NOT_FOUND: "недоступен для отправки",
            ErrorCode.RATE_LIMITED: "Слишком много попыток",
            ErrorCode.UNAVAILABLE: "Не удалось подтвердить результат",
            ErrorCode.INVALID_RESPONSE: "Не удалось подтвердить результат",
            ErrorCode.FORBIDDEN: "нет доступа",
            ErrorCode.UNREGISTERED: "Войдите",
            ErrorCode.LEGAL_RECORDS_REQUIRED: "актуальными документами",
            ErrorCode.ACTOR_MISMATCH: "доступ",
            ErrorCode.UNAUTHORIZED_SERVICE: "доступ",
            ErrorCode.DUPLICATE_REGISTRATION: "Войдите",
        }
        assert recoveries[error] in view.message
        if error in (ErrorCode.UNAVAILABLE, ErrorCode.INVALID_RESPONSE):
            assert "Статус объявления мог измениться" in view.message
            assert "проверьте позже" in view.message
        assert view.options == (
            (action.BACK_TO_DRAFT, action.BACK_TO_DRAFTS)
            if error in (ErrorCode.VALIDATION_ERROR, ErrorCode.RATE_LIMITED)
            else (action.BACK_TO_DRAFTS, action.BACK_TO_MAIN_MENU)
        )

    asyncio.run(exercise())


def test_deleted_draft_and_submission_unavailable() -> None:
    async def exercise() -> None:
        port = FakeDraftPort()
        service = ListingDraftInteractionService(port)
        assert_error(
            await service.submit_draft(ACTOR, LISTING), ErrorCode.UNAVAILABLE, LISTING
        )
        assert not port.calls
        await service.create_draft(ACTOR, "Сверло")
        port.drafts.clear()
        assert_error(
            await service.open_draft(ACTOR, LISTING), ErrorCode.NOT_FOUND, LISTING
        )
        assert_error(
            await service.clear_price(ACTOR, LISTING), ErrorCode.NOT_FOUND, LISTING
        )

    asyncio.run(exercise())


def test_response_for_unrequested_listing_is_not_shown() -> None:
    port = FakeDraftPort()
    port.drafts[LISTING] = replace(DRAFT, listing_id=UUID(int=99))
    service = ListingDraftInteractionService(port)
    view = asyncio.run(service.open_draft(ACTOR, LISTING))
    assert_error(view, ErrorCode.INVALID_RESPONSE, LISTING)


def test_submission_with_invalid_id_offers_draft_list() -> None:
    port = FakeDraftPort()
    service = ListingDraftInteractionService(
        port, submission_port=FakeSubmissionPort(port)
    )
    view = asyncio.run(service.submit_draft(ACTOR, "invalid"))
    assert_error(view, ErrorCode.VALIDATION_ERROR, None)
    assert view.options == (nav.DraftAction.BACK_TO_DRAFTS,)
    assert not port.calls
