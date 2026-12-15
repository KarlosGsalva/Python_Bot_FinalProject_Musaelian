"""Owner edits through the dispatcher with fake Marketplace ports and audited FSM."""

import re
from dataclasses import fields, replace
from pathlib import Path
from runpy import run_path
from typing import Any, Protocol
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.methods import SendMessage

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.profile_contract import GATEWAY_UNSET
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings.draft_labels import CORRECTION_HINTS
from telegram_gateway.listings.lifecycle_contract import GatewayListingEditResult
from telegram_gateway.listings.lifecycle_labels import ERROR_MESSAGES

OWNER = run_path(str(Path(__file__).with_name("test_owner_listings_handlers.py")))
chat = OWNER["chat"]
anyio_backend = OWNER["anyio_backend"]
pytestmark = pytest.mark.anyio
LISTING, OPEN, STALE, UNAVAILABLE = (
    OWNER[name] for name in ("LISTING", "OPEN", "STALE", "UNAVAILABLE")
)
EDIT = f"olst:edit:{LISTING.hex}"
CITY = dto.City(UUID(int=20), "RU", "Город", "Область", "Город <&>")
FIELDS = {
    "title": "title",
    "desc": "description",
    "terms": "rental_terms",
    "cat": "category",
    "price": "price",
    "loc": "location",
    "contact": "contact_preferences",
    "photos": "photos",
}
OPTIONAL = {"desc", "terms", "cat", "price", "loc", "photos"}
GPS = {"latitude": 55.75123349, "longitude": 37.61234591}


class AuditedStorage(Protocol):
    writes: list[object]


class OwnerChat(Protocol):
    bot: Bot
    chat: dict[str, object]
    sender: dict[str, object]
    draft_port: AsyncMock
    port: AsyncMock
    read: AsyncMock
    session: AsyncMock
    state: FSMContext
    storage: AuditedStorage

    @property
    def reply(self) -> SendMessage: ...

    @property
    def buttons(self) -> dict[str, str]: ...

    async def click(
        self, *, label: str | None = None, token: str | None = None
    ) -> str | None: ...
    async def feed(self, *, callback: str | None = None, **content: object) -> None: ...
    async def photo(self, name: str) -> None: ...


def button(chat: OwnerChat, *parts: str) -> str:
    prefix = ":".join(("olst", *parts)) + ":"
    return next(token for token in chat.buttons.values() if token.startswith(prefix))


async def snapshot(chat: OwnerChat, step: str) -> dict[str, Any]:
    assert await chat.state.get_state() == f"OwnerEditStates:{step}"
    data = await chat.state.get_data()
    assert re.fullmatch("[0-9a-f]{16}", data["token"])
    assert data["token"] not in chat.reply.text
    assert chat.buttons["К объявлению"] == f"olst:open:{data['listing_id']}"
    return data


async def open_edit(chat: OwnerChat, raw: str = EDIT) -> dict[str, Any]:
    assert await chat.click(token=raw) is None
    data = await snapshot(chat, "choosing_field")
    assert set(data) == {"token", "listing_id"}
    return data


async def start(chat: OwnerChat, field: str) -> str:
    data = await open_edit(chat)
    assert await chat.click(token=f"olst:ef:{field}:{data['token']}") is None
    token = (await chat.state.get_data())["token"]
    assert token != data["token"]
    return token


async def choose(chat: OwnerChat, kind: str, value: str = "") -> str | None:
    data = await chat.state.get_data()
    raw = f"olst:ec:{kind}:{data['token']}" + (f":{value}" if value else "")
    assert raw in chat.buttons.values()
    await chat.click(token=raw)
    return raw


async def assert_cleared(chat: OwnerChat) -> None:
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}


def assert_patch(chat: OwnerChat, name: str, expected: object) -> None:
    request = chat.port.edit_listing.await_args.args[2]
    assert isinstance(request, dto.Edit)
    assert {
        item.name: value
        for item in fields(request)
        if (value := getattr(request, item.name)) is not GATEWAY_UNSET
    } == {name: expected}


async def arm_patch(chat: OwnerChat, error: Code | None = None) -> None:
    async def patch_listing(
        *_args: object, **_kwargs: object
    ) -> GatewayListingEditResult:
        await assert_cleared(chat)
        if error is not None:
            raise GatewayContractError(error)
        return GatewayListingEditResult(
            chat.read.get_own_listing.return_value, False, False
        )

    chat.port.edit_listing.side_effect = patch_listing


@pytest.mark.parametrize(
    "status", ["DRAFT", "ACTIVE", "APPROVED", "RESTRICTED", "REJECTED"]
)
@pytest.mark.parametrize("chunk", ["<>&\"'", "🧰", "<🧰>&\"'"])
async def test_edit_menu(chat: OwnerChat, status: str, chunk: str) -> None:
    content = chunk * 4000
    listing = replace(
        OWNER["editable"](OWNER[status]),
        title=content[:120],
        description=content[:4000],
        rental_terms=content[:2000],
        photos=("file",),
    )
    chat.read.get_own_listing.return_value = listing
    await chat.click(token=OPEN)
    assert chat.buttons["Редактировать"] == EDIT
    data = await open_edit(chat)
    token = data["token"]
    assert set(chat.buttons.values()) == {
        *(f"olst:ef:{key}:{token}" for key in FIELDS),
        *(f"olst:clr:{key}:{token}" for key in OPTIONAL),
        OPEN,
        OWNER["LIST"],
    }
    text = chat.reply.text
    assert len(text.encode("utf-16-le")) // 2 < 4096
    if status in {"ACTIVE", "APPROVED", "RESTRICTED"}:
        for word in (
            "Фактические изменения",
            "одобрение",
            "непубличный черновик",
            "повторн",
            "Неизменённые значения",
            "настроек связи",
        ):
            assert word in text
    assert chat.read.get_own_listing.await_count == 2


@pytest.mark.parametrize("action", ["edit", "ef", "clr"])
async def test_pending_during_edit_entry(chat: OwnerChat, action: str) -> None:
    if action == "edit":
        raw = EDIT
        await open_edit(chat)
    else:
        raw = f"olst:{action}:desc:{(await open_edit(chat))['token']}"
    chat.read.reset_mock()
    chat.read.get_own_listing.return_value = OWNER["editable"](OWNER["PENDING"])
    assert await chat.click(token=raw) is None
    await assert_cleared(chat)
    chat.read.get_own_listing.assert_awaited_once()
    assert not chat.port.mock_calls
    assert "На модерации" in chat.reply.text and "Редактировать" not in chat.buttons


async def test_empty_optional_fields_and_fresh_read_errors(chat: OwnerChat) -> None:
    chat.read.get_own_listing.return_value = replace(
        OWNER["editable"](complete=False),
        rental_terms=None,
        category=None,
        price=None,
        location=None,
        photos=(),
        missing_submission_fields=(
            "description",
            "rental_terms",
            "category",
            "price",
            "location",
        ),
    )
    await open_edit(chat)
    assert not any(raw.startswith("olst:clr:") for raw in chat.buttons.values())
    callback = button(chat, "ef", "desc")
    chat.read.get_own_listing.side_effect = GatewayContractError(Code.FORBIDDEN)
    await chat.click(token=callback)
    await assert_cleared(chat)
    assert ERROR_MESSAGES[Code.FORBIDDEN] in chat.reply.text
    assert not chat.port.mock_calls


@pytest.mark.parametrize("key", sorted(OPTIONAL))
@pytest.mark.parametrize("error", [None, Code.UNAVAILABLE])
async def test_clear_is_single_use_and_explicit(
    chat: OwnerChat, key: str, error: Code | None
) -> None:
    chat.read.get_own_listing.return_value = replace(
        OWNER["editable"](), photos=("file",)
    )
    await arm_patch(chat, error)
    data = await open_edit(chat)
    raw = f"olst:clr:{key}:{data['token']}"
    assert raw in chat.buttons.values()
    await chat.click(token=raw)
    await assert_cleared(chat)
    expected = () if key == "photos" else None
    assert_patch(chat, FIELDS[key], expected)
    assert data["token"] not in str(chat.port.mock_calls)
    assert data["token"] not in chat.reply.text
    calls, writes = chat.read.get_own_listing.await_count, list(chat.storage.writes)
    assert calls == 2 and await chat.click(token=raw) == STALE
    assert chat.read.get_own_listing.await_count == calls
    assert chat.port.edit_listing.await_count == 1 and chat.storage.writes == writes


@pytest.mark.parametrize("key", FIELDS)
@pytest.mark.parametrize("correct", [False, True])
async def test_edit_commit_and_recovery(
    chat: OwnerChat, key: str, correct: bool
) -> None:
    await arm_patch(chat, Code.VALIDATION_ERROR if correct else None)
    chat.draft_port.list_cities.return_value = (CITY,)
    await start(chat, key)
    field = FIELDS[key]
    raw = None
    if key in {"title", "desc", "terms"}:
        data = await snapshot(chat, "waiting_text")
        await chat.feed(text="  Новое значение  ")
        value, step, recovery = "  Новое значение  ", "waiting_text", {"field": field}
    elif key == "cat":
        data = await snapshot(chat, "selecting_category")
        raw = await choose(chat, "cat", "TOOLS")
        value, step, recovery = (
            dto.GatewayListingCategory.TOOLS,
            "selecting_category",
            {},
        )
    elif key == "price":
        currency = await snapshot(chat, "selecting_currency")
        await choose(chat, "cur", "RUB")
        period = await snapshot(chat, "selecting_period")
        await choose(chat, "per", "DAY")
        data = await snapshot(chat, "waiting_price_amount")
        assert len({currency["token"], period["token"], data["token"]}) == 3
        await chat.feed(text="12,50")
        value = dto.GatewayPrice(
            "12.50", dto.GatewayCurrency.RUB, dto.GatewayRentalPeriodUnit.DAY
        )
        step, recovery = (
            "waiting_price_amount",
            {"currency": "RUB", "period_unit": "DAY"},
        )
    elif key == "loc":
        await chat.feed(text="Город")
        assert chat.buttons[CITY.label] == button(chat, "ec", "c")
        await choose(chat, "c", CITY.city_id.hex)
        data = await snapshot(chat, "waiting_location_coords")
        raw = await choose(chat, "cityonly")
        value, step, recovery = (
            dto.GatewayLocationInput(CITY.city_id),
            "waiting_city_query",
            {},
        )
    elif key == "contact":
        data = await snapshot(chat, "selecting_mode")
        raw = await choose(chat, "mode", "IN_BOT_ONLY")
        value, step, recovery = dto.GatewayContactPreferences(), "selecting_mode", {}
    else:
        await chat.photo("file")
        data = await snapshot(chat, "waiting_photos")
        raw = await choose(chat, "photos", "save")
        value, step, recovery = ("file",), "waiting_photos", {"photos": []}
    assert_patch(chat, field, value)
    assert data["token"] not in chat.reply.text
    if correct:
        after = await snapshot(chat, step)
        assert after["token"] != data["token"]
        assert after == {"listing_id": LISTING.hex, "token": after["token"], **recovery}
        assert CORRECTION_HINTS[field] in chat.reply.text
        replacements = {"cat": "cat", "loc": "all", "contact": "mode"}
        if key in replacements:
            replacement = button(chat, "ec", replacements[key])
            assert after["token"] in replacement
            if key == "loc":
                await chat.click(token=replacement)
                await choose(chat, "c", CITY.city_id.hex)
                await snapshot(chat, "waiting_location_coords")
    else:
        await assert_cleared(chat)
        assert chat.buttons["К объявлению"] == OPEN
    if raw is not None:
        writes = list(chat.storage.writes)
        assert await chat.click(token=raw) == STALE and chat.storage.writes == writes
    assert chat.port.edit_listing.await_count == 1


async def test_gps_is_private_and_catalog_is_bounded(
    chat: OwnerChat, caplog: pytest.LogCaptureFixture
) -> None:
    await arm_patch(chat)
    chat.draft_port.list_cities.return_value = (
        CITY,
        *(
            replace(CITY, city_id=UUID(int=i), label=f"Город {i}")
            for i in range(21, 43)
        ),
    )
    await start(chat, "loc")
    await choose(chat, "all")
    assert sum(raw.startswith("olst:ec:c:") for raw in chat.buttons.values()) == 20
    await choose(chat, "c", CITY.city_id.hex)
    data = await snapshot(chat, "waiting_location_coords")
    views = [chat.reply.text]
    for axis, value in (("latitude", float("nan")), ("longitude", float("inf"))):
        await chat.feed(location=GPS | {axis: value})
        assert await snapshot(chat, "waiting_location_coords") == data
        assert CORRECTION_HINTS["location"] in chat.reply.text
        assert not chat.port.mock_calls
        views.append(chat.reply.text)
    await chat.feed(location=GPS)
    request = chat.port.edit_listing.await_args.args[2]
    assert request.location.coordinates == dto.GatewayCoordinates(
        "55.751233", "37.612346"
    )
    for secret in (*map(str, GPS.values()), "55.751233", "37.612346", chat.bot.token):
        assert secret not in repr(
            (
                chat.storage.writes,
                views,
                chat.reply.text,
                chat.buttons,
                caplog.text,
                request,
            )
        )
    assert data["token"] not in repr((views, chat.reply.text, caplog.text, request))


async def test_flags_and_photo_limits(chat: OwnerChat) -> None:
    await arm_patch(chat)
    first = await start(chat, "contact")
    await choose(chat, "mode", "IN_BOT_AND_DIRECT")
    assert (await snapshot(chat, "selecting_flags"))["token"] != first
    for bit in ("0", "1", "2", "1"):
        await choose(chat, "flag", bit)
    await choose(chat, "flag", "save")
    assert chat.port.edit_listing.await_args.args[2].contact_preferences == (
        dto.GatewayContactPreferences(
            dto.GatewayContactMode.IN_BOT_AND_DIRECT, True, False, True
        )
    )
    await start(chat, "photos")
    for index in [0, *range(11)]:
        await chat.photo(f"file-{index}")
    assert (await snapshot(chat, "waiting_photos"))["photos"] == [
        f"file-{i}" for i in range(10)
    ]
    await choose(chat, "photos", "save")
    assert chat.port.edit_listing.await_args.args[2].photos == tuple(
        f"file-{i}" for i in range(10)
    )


@pytest.mark.parametrize("clear", [False, True])
async def test_clear_failure_aborts_patch(chat: OwnerChat, clear: bool) -> None:
    if clear:
        await open_edit(chat)
        raw = button(chat, "clr", "desc")
    else:
        await start(chat, "cat")
        raw = button(chat, "ec", "cat")
    with patch.object(
        type(chat.state), "clear", side_effect=RuntimeError("storage failure")
    ):
        with pytest.raises(RuntimeError, match="storage failure"):
            await chat.click(token=raw)
    chat.port.edit_listing.assert_not_awaited()


@pytest.mark.parametrize(
    "code",
    [
        Code.UNAVAILABLE,
        Code.INVALID_RESPONSE,
        Code.CONFLICT,
        Code.FORBIDDEN,
        Code.NOT_FOUND,
        Code.LEGAL_RECORDS_REQUIRED,
        Code.RATE_LIMITED,
        Code.UNAUTHORIZED_SERVICE,
        Code.ACTOR_MISMATCH,
        Code.UNREGISTERED,
    ],
)
async def test_noncorrectable_edit_ends_session(chat: OwnerChat, code: Code) -> None:
    await arm_patch(chat, code)
    await start(chat, "cat")
    raw = await choose(chat, "cat", "TOOLS")
    await assert_cleared(chat)
    assert ERROR_MESSAGES[code] in chat.reply.text
    calls, writes = list(chat.port.mock_calls), list(chat.storage.writes)
    assert await chat.click(token=raw) == STALE
    assert chat.port.mock_calls == calls and chat.storage.writes == writes


@pytest.mark.parametrize("same_listing", [False, True])
async def test_stale_buttons_preserve_new_interaction(
    chat: OwnerChat, same_listing: bool
) -> None:
    first = await open_edit(chat)
    await chat.click(token=button(chat, "ef", "cat"))
    cat = button(chat, "ec", "cat")
    key = LISTING if same_listing else UUID(int=456)
    chat.read.get_own_listing.return_value = replace(
        OWNER["editable"](), listing_id=key
    )
    await open_edit(chat, f"olst:edit:{key.hex}")
    for raw in (f"olst:ef:cat:{first['token']}", f"olst:clr:desc:{first['token']}"):
        writes, reads = list(chat.storage.writes), chat.read.get_own_listing.await_count
        assert await chat.click(token=raw) == STALE
        assert (
            chat.storage.writes == writes
            and chat.read.get_own_listing.await_count == reads
        )
        await chat.click(token=f"olst:edit:{key.hex}")
    await chat.click(token=button(chat, "ef", "cat"))
    data = await snapshot(chat, "selecting_category")
    writes, reads = list(chat.storage.writes), chat.read.get_own_listing.await_count
    assert await chat.click(token=cat) == STALE
    assert (
        chat.storage.writes == writes and chat.read.get_own_listing.await_count == reads
    )
    assert await chat.state.get_data() == data and not chat.port.mock_calls


@pytest.mark.parametrize(
    "raw",
    [
        "olst:edit:bad",
        "olst:edit:" + "🧰" * 20,
        "olst:ef:bogus:" + "a" * 16,
        "olst:clr:title:" + "a" * 16,
        "olst:ec:per:" + "a" * 16 + ":YEAR",
        "olst:ec:mode:" + "a" * 16 + ":IN_BOT_ONLY\n",
        "olst:ec:photos:" + "a" * 16 + ":clear",
    ],
)
async def test_malformed_callbacks(chat: OwnerChat, raw: str) -> None:
    await open_edit(chat)
    writes = list(chat.storage.writes)
    chat.read.reset_mock()
    assert await chat.click(token=raw) == UNAVAILABLE
    assert (
        chat.storage.writes == writes
        and not chat.read.mock_calls
        and not chat.port.mock_calls
    )


@pytest.mark.parametrize(
    "state",
    [
        "RegistrationStates:waiting_display_name",
        "ProfileStates:waiting_phone",
        "ListingModerationStates:waiting_reason_text",
        "DraftStates:waiting_text",
    ],
)
async def test_edit_callbacks_preserve_other_workflows(
    chat: OwnerChat, state: str
) -> None:
    await chat.state.set_state(state)
    await chat.state.set_data({"marker": "other workflow"})
    writes = list(chat.storage.writes)
    for raw in (
        EDIT,
        "olst:ef:cat:" + "a" * 16,
        "olst:clr:cat:" + "a" * 16,
        "olst:ec:cat:" + "a" * 16 + ":TOOLS",
    ):
        assert await chat.click(token=raw) in {UNAVAILABLE, STALE}
    assert chat.storage.writes == writes
    assert not chat.read.mock_calls and not chat.port.mock_calls


@pytest.mark.parametrize(
    "action",
    [
        "nav:my_listings",
        "drf:act:back_to_drafts",
        "olst:menu",
        OWNER["LIST"],
        OPEN,
        "/start",
    ],
)
async def test_owner_edit_navigation_clears_session(
    chat: OwnerChat, action: str
) -> None:
    await open_edit(chat)
    if action == "/start":
        await chat.feed(text=action)
    else:
        await chat.click(token=action)
    await assert_cleared(chat)


@pytest.mark.parametrize(
    "step,kind,extra",
    [
        ("choosing_field", "field", {"token": "invalid"}),
        ("choosing_field", "field", {"listing_id": "invalid"}),
        ("waiting_text", "message", {"field": "price"}),
        ("selecting_period", "per", {"currency": "BAD"}),
        ("waiting_price_amount", "message", {"currency": "RUB"}),
        ("waiting_location_coords", "cityonly", {"city_id": "invalid"}),
        ("selecting_flags", "flag", {"flags": True}),
        ("waiting_photos", "photos", {"photos": [None]}),
    ],
)
async def test_corrupted_session_expires_without_marketplace(
    chat: OwnerChat, step: str, kind: str, extra: dict[str, object]
) -> None:
    token = "a" * 16
    await chat.state.set_state(f"OwnerEditStates:{step}")
    await chat.state.set_data({"listing_id": LISTING.hex, "token": token} | extra)
    if kind == "message":
        await chat.feed(text="10")
    else:
        raw = {
            "field": f"olst:ef:desc:{token}",
            "per": f"olst:ec:per:{token}:DAY",
            "cityonly": f"olst:ec:cityonly:{token}",
            "flag": f"olst:ec:flag:{token}:0",
            "photos": f"olst:ec:photos:{token}:save",
        }[kind]
        await chat.click(token=raw)
    await assert_cleared(chat)
    assert "Сеанс редактирования истёк" in chat.reply.text
    assert "К списку объявлений" in chat.buttons
    assert not chat.read.mock_calls and not chat.port.mock_calls


@pytest.mark.parametrize("bot", [True, False])
async def test_trust_boundary_for_edit_callbacks_and_messages(
    chat: OwnerChat, bot: bool
) -> None:
    await start(chat, "title")
    writes = list(chat.storage.writes)
    chat.read.reset_mock()
    if bot:
        chat.sender["is_bot"] = True
    else:
        chat.chat["type"] = "group"
    for payload in ({"callback": EDIT}, {"text": "Новое название"}):
        await chat.feed(**payload)
        assert not chat.session.mock_calls
    assert (
        chat.storage.writes == writes
        and not chat.read.mock_calls
        and not chat.port.mock_calls
    )


@pytest.mark.parametrize(
    "key, text, step, field",
    [
        ("title", "   ", "waiting_text", "title"),
        ("price", "not a price", "waiting_price_amount", "price"),
    ],
)
async def test_local_input_correction_does_not_consume_session(
    chat: OwnerChat, key: str, text: str, step: str, field: str
) -> None:
    await start(chat, key)
    if key == "price":
        await choose(chat, "cur", "EUR")
        await choose(chat, "per", "WEEK")
    previous = await snapshot(chat, step)
    writes = list(chat.storage.writes)
    await chat.feed(text=text)
    assert CORRECTION_HINTS[field] in chat.reply.text
    assert await snapshot(chat, step) == previous
    assert chat.storage.writes == writes and not chat.port.mock_calls


@pytest.mark.parametrize("error", [None, Code.UNAVAILABLE])
async def test_city_query_recovery_stays_usable(
    chat: OwnerChat, error: Code | None
) -> None:
    catalog = chat.draft_port.list_cities
    catalog.return_value = ()
    await start(chat, "loc")
    if error is not None:
        catalog.side_effect = GatewayContractError(error)
    await chat.feed(text="Нет такого города")
    recovery = await snapshot(chat, "waiting_city_query")
    assert recovery["token"] in chat.buttons["Показать все города"]
    catalog.side_effect = None
    catalog.return_value = (CITY,)
    await choose(chat, "all")
    await snapshot(chat, "selecting_city")
    assert CITY.label in chat.buttons and not chat.port.mock_calls


@pytest.mark.parametrize(
    "field, step, action",
    [
        ("contact", "selecting_flags", "flag"),
        ("photos", "waiting_photos", "photos"),
    ],
)
async def test_forged_save_on_empty_collection_keeps_session(
    chat: OwnerChat, field: str, step: str, action: str
) -> None:
    await start(chat, field)
    if field == "contact":
        await choose(chat, "mode", "IN_BOT_AND_DIRECT")
    data = await snapshot(chat, step)
    writes = list(chat.storage.writes)
    await chat.click(token=f"olst:ec:{action}:{data['token']}:save")
    assert await snapshot(chat, step) == data
    assert chat.storage.writes == writes and not chat.port.mock_calls


async def test_unrelated_message_and_wrong_step_token_do_not_advance(
    chat: OwnerChat,
) -> None:
    token = await start(chat, "cat")
    writes = list(chat.storage.writes)
    chat.read.reset_mock()
    await chat.feed(text="Unexpected free text")
    assert not chat.session.mock_calls
    assert await chat.click(token=f"olst:ec:per:{token}:DAY") == STALE
    assert (
        chat.storage.writes == writes
        and not chat.read.mock_calls
        and not chat.port.mock_calls
    )


async def test_owner_action_replaces_edit_session(chat: OwnerChat) -> None:
    old = await open_edit(chat)
    await chat.click(token=f"olst:act:submit:{LISTING.hex}")
    assert await chat.state.get_state() == OWNER["CONFIRMING"]
    writes = list(chat.storage.writes)
    chat.read.reset_mock()
    assert await chat.click(token=f"olst:clr:desc:{old['token']}") == STALE
    assert (
        chat.storage.writes == writes
        and not chat.read.mock_calls
        and not chat.port.mock_calls
    )


async def test_clear_marketplace_validation_ends_single_use_session(
    chat: OwnerChat,
) -> None:
    await arm_patch(chat, Code.VALIDATION_ERROR)
    await open_edit(chat)
    raw = button(chat, "clr", "desc")
    await chat.click(token=raw)
    await assert_cleared(chat)
    assert CORRECTION_HINTS["description"] in chat.reply.text
    assert await chat.click(token=raw) == STALE
    chat.port.edit_listing.assert_awaited_once()


async def test_open_reports_read_error_after_retiring_edit_session(
    chat: OwnerChat,
) -> None:
    await open_edit(chat)
    chat.read.get_own_listing.side_effect = GatewayContractError(Code.FORBIDDEN)
    await chat.click(token=EDIT)
    await assert_cleared(chat)
    assert ERROR_MESSAGES[Code.FORBIDDEN] in chat.reply.text
    assert not chat.port.mock_calls
