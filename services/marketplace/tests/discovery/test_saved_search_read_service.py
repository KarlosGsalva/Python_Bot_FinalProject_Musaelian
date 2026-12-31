"""Owner-read behavior, snapshot and failure contracts for saved searches."""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from traceback import format_exception
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from marketplace.discovery.application.saved_search_ports import (
    SavedSearchAccessDeniedError,
    SavedSearchLegalRecordsRequiredError,
    SavedSearchNotFoundError,
    SavedSearchUnavailableError,
    SavedSearchUnitOfWork,
    SavedSearchView,
)
from marketplace.discovery.application.saved_search_reads import SavedSearchReadService
from marketplace.discovery.domain.criteria import KeywordFilter, PriceFilter
from marketplace.discovery.domain.location import CityCatalogEntry, CityId, CityStatus
from marketplace.discovery.domain.saved_search import (
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchValidationError,
    SavedSearchValidity,
)
from marketplace.identity.application.ports import UnregisteredUserError
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTOR = TrustedTelegramIdentity(TelegramUserId(1234), None)
OWNER = UserId(UUID(int=999))
OTHER = UserId(UUID(int=998))
VERSIONS = RequiredLegalVersions("terms", "privacy")
USER = RegisteredUser(
    user_id=OWNER,
    telegram_identity=ACTOR,
    display_name="Private",
    terms_acceptance=TermsOfServiceAcceptance("terms", NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy", NOW),
)
FIX = run_path(str(Path(__file__).with_name("in_memory.py")))
PRIVATE = "private-content-sentinel"


DEFAULT_ID = SavedSearchId(UUID(int=1))


def make(
    n: int = 1,
    *,
    owner_user_id: UserId = OWNER,
    created_at: datetime = NOW,
    name: str | None = PRIVATE,
    criteria: SavedSearchCriteria | None = None,
) -> SavedSearch:
    return SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=n)),
        owner_user_id=owner_user_id,
        created_at=created_at,
        name=name,
        criteria=criteria
        if criteria is not None
        else SavedSearchCriteria(keyword=KeywordFilter(f"ключ {n}")),
    )


class Probe:
    """Descriptors record access even if a service catches their exceptions."""

    def __init__(self) -> None:
        self.accessed: list[str] = []
        self.ports: dict[str, Any] = {
            "required_legal_versions": VERSIONS,
            "identity_lookup": SimpleNamespace(
                get_by_telegram_user_id=AsyncMock(return_value=USER)
            ),
            "access_policy": SimpleNamespace(
                can_read_saved_searches=AsyncMock(return_value=True)
            ),
            "saved_searches": SimpleNamespace(
                get_by_id=AsyncMock(return_value=make()),
                list_active_by_owner=AsyncMock(return_value=(make(),)),
            ),
        }

    def __getattr__(self, key: str) -> object:
        self.accessed.append(key)
        value = self.ports[key]
        if isinstance(value, BaseException):
            raise value
        return value


class Context:
    def __init__(self, active: object) -> None:
        self.enter = AsyncMock(return_value=active)
        self.exit = AsyncMock(return_value=None)

    async def __aenter__(self) -> object:
        return await self.enter()

    async def __aexit__(self, *args: object) -> object:
        return await self.exit(*args)


async def read(
    which: str,
    factory: Callable[[], Any],
    actor: TrustedTelegramIdentity = ACTOR,
    sid: SavedSearchId = DEFAULT_ID,
) -> SavedSearchView | tuple[SavedSearchView, ...]:
    app = SavedSearchReadService(factory)
    if which == "get":
        return await app.get_saved_search(actor=actor, saved_search_id=sid)
    return await app.list_saved_searches(actor=actor)


def check_private(exc: BaseException) -> None:
    assert exc.__context__ is exc.__cause__ is None
    assert PRIVATE not in str(exc) and PRIVATE not in repr(exc)
    assert PRIVATE not in "".join(format_exception(exc))


@pytest.mark.parametrize("which", ["get", "list"])
@pytest.mark.parametrize(
    ("stage", "error"),
    [
        ("versions", SavedSearchUnavailableError),
        ("identity_mismatch", SavedSearchUnavailableError),
        ("unregistered", UnregisteredUserError),
        ("legal", SavedSearchLegalRecordsRequiredError),
        ("denied", SavedSearchAccessDeniedError),
        ("nonbool", SavedSearchUnavailableError),
        ("identity_fault", SavedSearchUnavailableError),
        ("permission_fault", SavedSearchUnavailableError),
    ],
)
def test_authorization_and_lazy_access(
    which: str, stage: str, error: type[Exception]
) -> None:
    p = Probe()
    lookup = p.ports["identity_lookup"].get_by_telegram_user_id
    permit = p.ports["access_policy"].can_read_saved_searches
    if stage == "versions":
        p.ports["required_legal_versions"] = object()
    lookup.return_value = {
        "identity_mismatch": replace(
            USER, telegram_identity=TrustedTelegramIdentity(TelegramUserId(900), None)
        ),
        "unregistered": None,
        "legal": replace(USER, privacy_notice_acknowledgment=None),
    }.get(stage, USER)
    permit.return_value = {"denied": False, "nonbool": 1}.get(stage, True)
    lookup.side_effect = (
        UnregisteredUserError(PRIVATE) if stage == "identity_fault" else None
    )
    permit.side_effect = (
        SavedSearchAccessDeniedError(PRIVATE) if stage == "permission_fault" else None
    )
    cm = Context(p)
    with pytest.raises(error) as e:
        asyncio.run(read(which, lambda: cm))
    check_private(e.value)
    permitted = ["required_legal_versions"]
    if stage != "versions":
        permitted.append("identity_lookup")
    if stage in {"denied", "nonbool", "permission_fault"}:
        permitted.append("access_policy")
        permit.assert_awaited_once_with(OWNER)
    assert p.accessed == permitted
    cm.exit.assert_awaited_once()


@pytest.mark.parametrize("which", ["get", "list", "id"])
def test_invalid_arguments_avoid_factory(which: str) -> None:
    factory = Mock(side_effect=AssertionError("not allowed"))
    with pytest.raises(SavedSearchValidationError) as e:
        if which == "id":
            asyncio.run(read("get", factory, sid=object.__new__(SavedSearchId)))
        else:
            asyncio.run(
                read(which, factory, actor=object.__new__(TrustedTelegramIdentity))
            )
    check_private(e.value)
    factory.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    [
        "missing",
        "foreign",
        "removed",
        "bad_owner",
        "bad_id",
        "bad_content",
        "repository_fault",
    ],
)
def test_get_validates_identity_before_content(kind: str) -> None:
    record = make(owner_user_id=OTHER if kind == "foreign" else OWNER)
    if kind in {"foreign", "bad_content"}:
        object.__setattr__(record, "name", object())
    if kind == "removed":
        record = replace(record, removed_at=NOW)
    if kind == "bad_owner":
        object.__setattr__(record, "owner_user_id", object())
    if kind == "bad_id":
        record = make(2)
    p = Probe()
    get = p.ports["saved_searches"].get_by_id
    get.return_value = None if kind == "missing" else record
    if kind == "repository_fault":
        get.side_effect = SavedSearchNotFoundError(PRIVATE)
    error = (
        SavedSearchNotFoundError
        if kind in {"missing", "foreign", "removed"}
        else SavedSearchUnavailableError
    )
    with pytest.raises(error) as e:
        asyncio.run(read("get", lambda: Context(p)))
    check_private(e.value)
    if error is SavedSearchNotFoundError:
        assert str(e.value) == "Saved search not found"
    assert p.accessed == [
        "required_legal_versions",
        "identity_lookup",
        "access_policy",
        "saved_searches",
    ]


@pytest.mark.parametrize(
    "kind",
    ["list", "duplicate_id", "duplicate_key", "foreign", "removed", "11", "invalid"],
)
def test_list_rejects_whole_collection_before_catalog(kind: str) -> None:
    city_record = make(1, criteria=SavedSearchCriteria(city_id=CityId(UUID(int=82))))
    values: dict[str, Any] = {
        "list": [city_record],
        "duplicate_id": (city_record, make(1)),
        "duplicate_key": (city_record, make(2, criteria=city_record.criteria)),
        "foreign": (city_record, make(2, owner_user_id=OTHER)),
        "removed": (city_record, replace(make(2), removed_at=NOW)),
        "11": tuple(make(i + 1) for i in range(11)),
        "invalid": (city_record, object()),
    }
    p = Probe()
    p.ports["saved_searches"].list_active_by_owner.return_value = values[kind]
    with pytest.raises(SavedSearchUnavailableError) as e:
        asyncio.run(read("list", lambda: Context(p)))
    check_private(e.value)
    assert "city_catalog" not in p.accessed and "city_names" not in p.accessed


@pytest.mark.parametrize("count", [0, 1, 10])
def test_sorted_read_views_preserve_owner_values(count: int) -> None:
    records = tuple(
        make(i + 1, created_at=NOW + timedelta(days=i % 2)) for i in range(count)
    )
    expect = sorted(
        records, key=lambda r: (r.created_at, r.saved_search_id.value), reverse=True
    )
    for items in (records, tuple(reversed(records))):
        p = Probe()
        p.ports["saved_searches"].list_active_by_owner.return_value = items
        cm = Context(p)
        views = asyncio.run(read("list", Mock(return_value=cm)))
        assert isinstance(views, tuple)
        assert [v.saved_search_id for v in views] == [r.saved_search_id for r in expect]
        for v, r in zip(views, expect, strict=True):
            assert (
                v.owner_user_id == OWNER
                and v.criteria == r.criteria
                and v.name == PRIVATE
            )
            assert v.alerts_enabled is False and v.validity is SavedSearchValidity.VALID
            assert PRIVATE not in repr(v)
        assert p.accessed == [
            "required_legal_versions",
            "identity_lookup",
            "access_policy",
            "saved_searches",
        ]
        cm.exit.assert_awaited_once_with(None, None, None)


async def _snapshot_outcome(
    app: SavedSearchReadService, which: str, sid: SavedSearchId
) -> object:
    try:
        if which == "get":
            views = (await app.get_saved_search(actor=ACTOR, saved_search_id=sid),)
        else:
            views = await app.list_saved_searches(actor=ACTOR)
    except (
        SavedSearchAccessDeniedError,
        SavedSearchLegalRecordsRequiredError,
        SavedSearchNotFoundError,
    ) as error:
        return type(error)
    return tuple((v.saved_search_id, v.city_label, v.validity) for v in views)


def _snapshot_expected(
    kind: str, after: bool, which: str, sid: SavedSearchId
) -> object:
    errors = {
        ("grant", False): SavedSearchAccessDeniedError,
        ("revoke", True): SavedSearchAccessDeniedError,
        ("identity", True): SavedSearchAccessDeniedError,
        ("legal", True): SavedSearchLegalRecordsRequiredError,
        ("versions", True): SavedSearchLegalRecordsRequiredError,
    }
    error = errors.get((kind, after))
    if error is not None:
        return error
    if (kind, after) in {("create", False), ("remove", True)}:
        return SavedSearchNotFoundError if which == "get" else ()
    label = {
        ("rename", True): "Новый",
        ("homonym_add", True): "Город, Первый",
        ("homonym_remove", False): "Город, Первый",
    }.get((kind, after), "Город")
    validity = (
        SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE
        if after and kind in {"retire", "merge"}
        else SavedSearchValidity.VALID
    )
    return ((sid, label, validity),)


@pytest.mark.parametrize(
    "kind",
    [
        "create",
        "remove",
        "identity",
        "legal",
        "versions",
        "grant",
        "revoke",
        "rename",
        "retire",
        "merge",
        "homonym_add",
        "homonym_remove",
    ],
)
@pytest.mark.parametrize("commit_first", [True, False])
@pytest.mark.parametrize("which", ["get", "list"])
def test_read_observes_one_snapshot_at_either_ordering(
    kind: str, commit_first: bool, which: str
) -> None:
    city = CityCatalogEntry(CityId(UUID(int=4)), "RU", "Город", "Первый")
    neighbor = replace(
        city,
        city_id=CityId(UUID(int=5)),
        region_name="Второй",
        status=CityStatus.RETIRED,
    )
    reference = make(criteria=SavedSearchCriteria(city_id=city.city_id), name=None)
    store = FIX["InMemorySavedSearchStore"](
        cities={city.city_id: city},
        users={ACTOR.telegram_user_id: USER},
        required_legal_versions=VERSIONS,
        read_access_by_user={OWNER: kind != "grant"},
        saved_searches={}
        if kind == "create"
        else {reference.saved_search_id: reference},
    )
    if kind == "homonym_remove":
        store.cities[neighbor.city_id] = neighbor

    # Committed replacements are frozen records, never in-place mutation.
    def change() -> None:
        operations = {
            "create": lambda: store.saved_searches.update(
                {reference.saved_search_id: reference}
            ),
            "remove": lambda: store.saved_searches.update(
                {reference.saved_search_id: replace(reference, removed_at=NOW)}
            ),
            "identity": lambda: store.users.update(
                {ACTOR.telegram_user_id: replace(USER, user_id=OTHER)}
            ),
            "legal": lambda: store.users.update(
                {ACTOR.telegram_user_id: replace(USER, terms_acceptance=None)}
            ),
            "versions": lambda: setattr(
                store,
                "required_legal_versions",
                RequiredLegalVersions("next", "privacy"),
            ),
            "grant": lambda: store.read_access_by_user.update({OWNER: True}),
            "revoke": lambda: store.read_access_by_user.update({OWNER: False}),
            "rename": lambda: store.cities.update(
                {city.city_id: replace(city, name_ru="Новый")}
            ),
            "retire": lambda: store.cities.update(
                {city.city_id: replace(city, status=CityStatus.RETIRED)}
            ),
            "merge": lambda: store.cities.update(
                {
                    city.city_id: replace(
                        city,
                        status=CityStatus.MERGED,
                        merged_into_city_id=neighbor.city_id,
                    )
                }
            ),
            "homonym_add": lambda: store.cities.update({neighbor.city_id: neighbor}),
            "homonym_remove": lambda: store.cities.pop(neighbor.city_id),
        }
        operations[kind]()

    async def scenario() -> None:
        captured = asyncio.Event()
        resume = asyncio.Event()
        snapshot = FIX["InMemorySavedSearchUnitOfWork"](store)

        class Gate:
            async def __aenter__(self) -> object:
                active = await snapshot.__aenter__()
                captured.set()
                await resume.wait()
                return active

            async def __aexit__(self, *args: object) -> object:
                return await snapshot.__aexit__(*args)

        # Reuse a single service; only the snapshot factory result changes.
        factory = Mock()
        # Construct the second snapshot at call time, not before the first read.
        factory.side_effect = lambda: (
            Gate()
            if factory.call_count == 1
            else FIX["InMemorySavedSearchUnitOfWork"](store)
        )
        app = SavedSearchReadService(factory)

        if commit_first:
            change()
        pending = asyncio.create_task(
            _snapshot_outcome(app, which, reference.saved_search_id)
        )
        await captured.wait()
        if not commit_first:
            change()
        resume.set()
        assert await pending == _snapshot_expected(
            kind, commit_first, which, reference.saved_search_id
        )
        assert not snapshot.active and snapshot.commits == 0 and snapshot.rollbacks == 1
        assert await _snapshot_outcome(
            app, which, reference.saved_search_id
        ) == _snapshot_expected(kind, True, which, reference.saved_search_id)
        assert factory.call_count == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("primary", "cleanup", "expected"),
    [
        ("deny", "ordinary", SavedSearchAccessDeniedError),
        ("deny", "cancel", asyncio.CancelledError),
        ("cancel", "ordinary", asyncio.CancelledError),
        ("cancel", "cancel", asyncio.CancelledError),
        ("deny", "suppress", SavedSearchAccessDeniedError),
        ("ok", "ordinary", SavedSearchUnavailableError),
        ("ok", "suppress", SavedSearchUnavailableError),
        ("ok", "cancel", asyncio.CancelledError),
    ],
)
def test_exit_precedence_and_no_false_success(
    primary: str, cleanup: str, expected: type[BaseException]
) -> None:
    p = Probe()
    first = asyncio.CancelledError("primary")
    last = asyncio.CancelledError("cleanup")
    if primary == "deny":
        p.ports["access_policy"].can_read_saved_searches.return_value = False
    if primary == "cancel":
        p.ports["saved_searches"].get_by_id.side_effect = first
    cm = Context(p)
    if cleanup == "ordinary":
        cm.exit.side_effect = ValueError(PRIVATE)
    if cleanup == "cancel":
        cm.exit.side_effect = last
    if cleanup == "suppress":
        cm.exit.return_value = True
    with pytest.raises(expected) as caught:
        asyncio.run(read("get", lambda: cm))
    if primary == "cancel":
        assert caught.value is first
    elif cleanup == "cancel":
        assert caught.value is last
    else:
        check_private(caught.value)
    cm.exit.assert_awaited_once()


class _PrivateDiagnosticArg:
    def __str__(self) -> str:
        return PRIVATE

    def __repr__(self) -> str:
        return PRIVATE


class _UnreadableDiagnosticArg:
    def __str__(self) -> str:
        raise RuntimeError(PRIVATE)

    def __repr__(self) -> str:
        raise RuntimeError(PRIVATE)


def _untrusted_cancel_args(kind: str) -> tuple[object, ...]:
    return {
        "benign": ("stopped",),
        "private": (PRIVATE,),
        "object": (_PrivateDiagnosticArg(), PRIVATE),
        "unreadable": (_UnreadableDiagnosticArg(),),
    }[kind]


@pytest.mark.parametrize(
    "stage",
    [
        "factory",
        "entry",
        "versions",
        "identity",
        "access",
        "get",
        "list",
        "active",
        "selected",
        "history",
        "view",
        "exit",
    ],
)
@pytest.mark.parametrize(
    "cancel_kind", [None, "benign", "private", "object", "unreadable"]
)
def test_failure_at_each_stage_and_recovery(
    stage: str, cancel_kind: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    city = CityCatalogEntry(CityId(UUID(int=8)), "RU", "Город", "Регион")
    record = make(criteria=SavedSearchCriteria(city_id=city.city_id))
    cancel = cancel_kind is not None
    error: BaseException = (
        asyncio.CancelledError(*_untrusted_cancel_args(cancel_kind))
        if cancel_kind is not None
        else SavedSearchAccessDeniedError(PRIVATE)
    )
    if cancel:
        error.add_note(PRIVATE)
        error.__cause__ = RuntimeError(PRIVATE)
        error.__context__ = RuntimeError(PRIVATE)
    p = Probe()
    p.ports["saved_searches"].get_by_id.return_value = record
    p.ports["saved_searches"].list_active_by_owner.return_value = (record,)
    p.ports["city_catalog"] = SimpleNamespace(
        list_active=AsyncMock(return_value=(city,)),
        get_by_id=AsyncMock(return_value=city),
    )
    p.ports["city_names"] = SimpleNamespace(
        list_by_exact_name=AsyncMock(return_value=(city,))
    )
    cm = Context(p)
    factory = Mock(return_value=cm)
    targets = {
        "factory": factory,
        "entry": cm.enter,
        "identity": p.ports["identity_lookup"].get_by_telegram_user_id,
        "access": p.ports["access_policy"].can_read_saved_searches,
        "get": p.ports["saved_searches"].get_by_id,
        "list": p.ports["saved_searches"].list_active_by_owner,
        "active": p.ports["city_catalog"].list_active,
        "selected": p.ports["city_catalog"].get_by_id,
        "history": p.ports["city_names"].list_by_exact_name,
        "exit": cm.exit,
    }
    if stage == "versions":
        p.ports["required_legal_versions"] = error
    elif stage == "view":
        monkeypatch.setattr(
            SavedSearchView, "from_saved_search", Mock(side_effect=error)
        )
    else:
        targets[stage].side_effect = error
    with pytest.raises(
        asyncio.CancelledError if cancel else SavedSearchUnavailableError
    ) as caught:
        asyncio.run(read("list" if stage == "list" else "get", factory))
    if cancel:
        assert caught.value is error
        assert not hasattr(caught.value, "__notes__")
    check_private(caught.value)
    if cancel:
        assert caught.value.args == ()
    if stage in {"factory", "entry"}:
        cm.exit.assert_not_awaited()
    else:
        cm.exit.assert_awaited_once()
    monkeypatch.undo()
    p2 = Probe()
    result = asyncio.run(read("get", lambda: Context(p2)))
    assert (
        isinstance(result, SavedSearchView)
        and result.saved_search_id == make().saved_search_id
    )


@pytest.mark.parametrize(
    "criteria",
    [
        SavedSearchCriteria(),
        SavedSearchCriteria(keyword=KeywordFilter("ТЕЛЕФОН   новый")),
        SavedSearchCriteria(price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY)),
        SavedSearchCriteria(
            price=PriceFilter(
                Currency.RUB, RentalPeriodUnit.DAY, Decimal("0.00"), Decimal("12.34")
            )
        ),
    ],
)
def test_get_list_preserve_exact_criteria(criteria: SavedSearchCriteria) -> None:
    record = replace(make(criteria=criteria), alerts_enabled=True)
    p = Probe()
    p.ports["saved_searches"].get_by_id.return_value = record
    p.ports["saved_searches"].list_active_by_owner.return_value = (record,)
    view = asyncio.run(read("get", lambda: Context(p)))
    assert isinstance(view, SavedSearchView)
    assert (
        view.criteria == criteria
        and view.alerts_enabled is True
        and view.created_at == view.updated_at == NOW
    )
    assert asyncio.run(read("list", lambda: Context(p))) == (view,)


@pytest.mark.parametrize("stage", ["precommit", "postcommit", "rollback"])
def test_only_committed_records_are_disclosed(stage: str) -> None:
    store = FIX["InMemorySavedSearchStore"](
        users={ACTOR.telegram_user_id: USER},
        required_legal_versions=VERSIONS,
        read_access_by_user={OWNER: True},
        access_by_user={OWNER: True},
    )

    def factory() -> SavedSearchUnitOfWork:
        return FIX["InMemorySavedSearchUnitOfWork"](store)

    async def scenario() -> None:
        record = make()
        async with factory() as writer:
            await writer.identity_lookup.get_by_telegram_user_id(ACTOR.telegram_user_id)
            await writer.access_policy.can_create_saved_search(OWNER)
            await writer.saved_searches.add(record)
            if stage == "postcommit":
                await writer.commit()
            if stage == "rollback":
                await writer.rollback()
            app = SavedSearchReadService(factory)
            views = await app.list_saved_searches(actor=ACTOR)
            assert tuple(v.saved_search_id for v in views) == (
                (record.saved_search_id,) if stage == "postcommit" else ()
            )
            if stage == "postcommit":
                assert (
                    await app.get_saved_search(
                        actor=ACTOR, saved_search_id=record.saved_search_id
                    )
                    == views[0]
                )
            else:
                with pytest.raises(SavedSearchNotFoundError):
                    await app.get_saved_search(
                        actor=ACTOR, saved_search_id=record.saved_search_id
                    )

    asyncio.run(scenario())


@pytest.mark.parametrize("status", list(CityStatus))
def test_get_list_share_current_historical_labels_and_recover_missing_city(
    status: CityStatus,
) -> None:
    a = CityCatalogEntry(
        CityId(UUID(int=4)),
        "RU",
        "Железногорск",
        "Красноярский край",
        status,
        CityId(UUID(int=8)) if status is CityStatus.MERGED else None,
    )
    b = replace(
        a,
        city_id=CityId(UUID(int=5)),
        region_name="Курская область",
        status=CityStatus.RETIRED,
        merged_into_city_id=None,
    )
    records = (
        replace(
            make(1, criteria=SavedSearchCriteria(city_id=a.city_id), name=None),
            alerts_enabled=True,
        ),
        make(
            2,
            criteria=SavedSearchCriteria(
                city_id=a.city_id, keyword=KeywordFilter("кран")
            ),
            name=None,
        ),
        make(3, criteria=SavedSearchCriteria(city_id=b.city_id), name=None),
    )
    store = FIX["InMemorySavedSearchStore"](
        users={ACTOR.telegram_user_id: USER},
        required_legal_versions=VERSIONS,
        read_access_by_user={OWNER: True},
        saved_searches={r.saved_search_id: r for r in records},
        cities={b.city_id: b},
    )
    original_records = dict(store.saved_searches)

    def factory() -> SavedSearchUnitOfWork:
        return FIX["InMemorySavedSearchUnitOfWork"](store)

    with pytest.raises(SavedSearchUnavailableError) as e:
        asyncio.run(read("list", factory))
    check_private(e.value)
    assert store.saved_searches == original_records
    store.cities[a.city_id] = a
    views = asyncio.run(read("list", factory))
    assert isinstance(views, tuple)
    for v in views:
        assert asyncio.run(read("get", factory, sid=v.saved_search_id)) == v
        assert v.city_label == (
            a if v.criteria.city_id == a.city_id else b
        ).disambiguated_label(duplicate_name=True)
    original = views[-1]
    assert original.alerts_enabled is True
    assert original.criteria.city_id == a.city_id
    assert original.display_title == "Железногорск, Красноярский край" + (
        "" if status is CityStatus.ACTIVE else " (недоступен)"
    )
    assert views[0].display_title == "Железногорск, Курская область (недоступен)"
    assert store.saved_searches == original_records


def test_repeated_references_fetch_ids_and_exact_names_once_per_call() -> None:
    a = CityCatalogEntry(CityId(UUID(int=4)), "RU", "Город", "Первый")
    b = replace(
        a, city_id=CityId(UUID(int=5)), region_name="Второй", status=CityStatus.RETIRED
    )
    p = Probe()
    p.ports["saved_searches"].list_active_by_owner.return_value = tuple(
        make(
            n,
            criteria=SavedSearchCriteria(
                city_id=c.city_id, keyword=KeywordFilter(f"ключ {n}")
            ),
        )
        for n, c in enumerate((a, b, a), 1)
    )
    by_id = {a.city_id: a, b.city_id: b}
    cat = SimpleNamespace(
        list_active=AsyncMock(return_value=(a,)),
        get_by_id=AsyncMock(side_effect=by_id.get),
    )
    names = SimpleNamespace(list_by_exact_name=AsyncMock(return_value=(a, b)))
    p.ports.update(city_catalog=cat, city_names=names)
    for _ in range(2):
        result = asyncio.run(read("list", lambda: Context(p)))
        assert isinstance(result, tuple) and len(result) == 3
    assert cat.list_active.await_count == 2
    assert sorted(
        call.args[0].value for call in cat.get_by_id.await_args_list
    ) == sorted([a.city_id.value, b.city_id.value] * 2)
    assert [call.args for call in names.list_by_exact_name.await_args_list] == [
        (a.name_ru,)
    ] * 2


@pytest.mark.parametrize("which", ["get", "list"])
@pytest.mark.parametrize(
    "field", ["created_at", "alerts_enabled", "removed_at", "name", "criteria", "price"]
)
def test_owned_corruption_is_never_disclosed(which: str, field: str) -> None:
    record = make(
        criteria=SavedSearchCriteria(
            price=PriceFilter(Currency.EUR, RentalPeriodUnit.DAY, Decimal("1.11"))
        )
    )
    if field == "price":
        object.__setattr__(record.criteria.price, "min_amount", Decimal("NaN"))
    else:
        object.__setattr__(record, field, object())
    p = Probe()
    p.ports["saved_searches"].get_by_id.return_value = record
    p.ports["saved_searches"].list_active_by_owner.return_value = (record,)
    with pytest.raises(SavedSearchUnavailableError) as e:
        asyncio.run(read(which, lambda: Context(p)))
    check_private(e.value)
    assert "city_catalog" not in p.accessed


def test_invalid_factory_and_entered_object() -> None:
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnitOfWorkFactory,
    )
    from marketplace.discovery.application.saved_search_reads import (
        SavedSearchReadService,
    )

    with pytest.raises(SavedSearchValidationError):
        SavedSearchReadService(cast(SavedSearchUnitOfWorkFactory, object()))
    cm = Context(object())
    with pytest.raises(SavedSearchUnavailableError) as e:
        asyncio.run(read("get", lambda: cm))
    check_private(e.value)
    cm.exit.assert_awaited_once()


@pytest.mark.parametrize(
    "kind",
    ["actor_subclass", "id_subclass", "uuid_subclass", "missing_uuid", "bad_telegram"],
)
def test_malformed_nested_caller_ids_never_acquire_snapshot(kind: str) -> None:
    class ActorSubclass(TrustedTelegramIdentity):
        pass

    class IdSubclass(SavedSearchId):
        pass

    class UuidSubclass(UUID):
        pass

    actor = TrustedTelegramIdentity(ACTOR.telegram_user_id, None)
    sid = SavedSearchId(UUID(int=4))
    if kind == "actor_subclass":
        actor = object.__new__(ActorSubclass)
    elif kind == "id_subclass":
        sid = object.__new__(IdSubclass)
    elif kind == "uuid_subclass":
        object.__setattr__(sid, "value", UuidSubclass(int=4))
    elif kind == "missing_uuid":
        object.__setattr__(sid, "value", object.__new__(UUID))
    else:
        object.__setattr__(actor, "telegram_user_id", object.__new__(TelegramUserId))
    factory = Mock(side_effect=RuntimeError(PRIVATE))
    with pytest.raises(SavedSearchValidationError) as error:
        asyncio.run(read("get", factory, actor=actor, sid=sid))
    check_private(error.value)
    factory.assert_not_called()


@pytest.mark.parametrize("chain", ["cause", "context", "args"])
def test_cleanup_cannot_contaminate_sanitized_error(chain: str) -> None:
    p = Probe()
    p.ports["access_policy"].can_read_saved_searches.return_value = False
    cm = Context(p)

    async def contaminate(
        exc_type: object, primary: Exception, traceback: object
    ) -> None:
        if chain == "args":
            primary.args = (PRIVATE,)
        try:
            raise RuntimeError(PRIVATE)
        except RuntimeError as leak:
            if chain == "cause":
                raise primary from leak
            raise primary  # noqa: B904 - deliberately inject a private implicit context.

    cm.exit.side_effect = contaminate
    with pytest.raises(SavedSearchAccessDeniedError) as caught:
        asyncio.run(read("get", lambda: cm))
    check_private(caught.value)
    assert str(caught.value) == "Saved search reading is denied"
    cm.exit.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["success", "denied", "cancel"])
@pytest.mark.parametrize("creation", [True, False])
def test_exit_descriptor_captured_once_before_entry(
    outcome: str, creation: bool
) -> None:
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnitOfWorkFactory,
    )
    from marketplace.discovery.application.saved_search_service import (
        SavedSearchService,
    )
    from marketplace.discovery.domain.criteria import SearchCriteria

    p = Probe()
    cancellation = asyncio.CancelledError("cancelled")
    enter = AsyncMock(return_value=p)
    exit_call = AsyncMock(return_value=None)
    reads = 0

    class StatefulManager:
        async def __aenter__(self) -> object:
            return await enter()

        @property
        def __aexit__(self) -> AsyncMock:
            nonlocal reads
            reads += 1
            if reads > 1:
                raise RuntimeError(PRIVATE)
            return exit_call

    if creation:
        p.ports.update(city_catalog=object(), commit=AsyncMock(), rollback=AsyncMock())
        p.ports["commit"].return_value = None
        p.ports["access_policy"].can_create_saved_search = AsyncMock(
            return_value=outcome != "denied"
        )
        p.ports["saved_searches"].list_active_by_owner.return_value = ()
        p.ports["saved_searches"].add = AsyncMock(return_value=None)
    else:
        p.ports["access_policy"].can_read_saved_searches.return_value = (
            outcome != "denied"
        )
    if outcome == "cancel":
        p.ports["identity_lookup"].get_by_telegram_user_id.side_effect = cancellation

    manager = StatefulManager()

    async def scenario() -> SavedSearchView | tuple[SavedSearchView, ...]:
        if not creation:
            return await read("get", lambda: manager)
        creator = SavedSearchService(
            cast(SavedSearchUnitOfWorkFactory, lambda: manager),
            required_legal_versions=VERSIONS,
            clock=lambda: NOW,
            id_generator=lambda: DEFAULT_ID,
        )
        return await creator.create_saved_search(actor=ACTOR, criteria=SearchCriteria())

    if outcome == "success":
        result = asyncio.run(scenario())
        assert isinstance(result, SavedSearchView)
    elif outcome == "denied":
        with pytest.raises(SavedSearchAccessDeniedError):
            asyncio.run(scenario())
    else:
        with pytest.raises(asyncio.CancelledError) as caught:
            asyncio.run(scenario())
        assert caught.value is cancellation
    assert reads == 1
    enter.assert_awaited_once()
    exit_call.assert_awaited_once()


def _contaminate_cancelled(
    primary: BaseException, chain: str, cleanup_outcome: str
) -> None:
    if chain == "args":
        primary.args = (PRIVATE,)
    elif chain == "cause":
        primary.__cause__ = RuntimeError(PRIVATE)
    else:
        primary.__context__ = RuntimeError(PRIVATE)
    primary.add_note(PRIVATE)
    if cleanup_outcome == "reraise":
        if chain == "cause":
            raise primary from RuntimeError(PRIVATE)
        if chain == "context":
            try:
                raise RuntimeError(PRIVATE)
            except RuntimeError:
                raise primary  # noqa: B904 - deliberately inject the private context.
        raise primary
    if cleanup_outcome == "ordinary":
        raise RuntimeError(PRIVATE)
    if cleanup_outcome == "cancel":
        raise asyncio.CancelledError("second")


@pytest.mark.parametrize("chain", ["cause", "context", "args"])
@pytest.mark.parametrize(
    "cleanup_outcome", ["reraise", "ordinary", "cancel", "success"]
)
@pytest.mark.parametrize("original_note", [None, "safe note", PRIVATE])
def test_primary_cancellation_survives_cleanup_contamination(
    chain: str, cleanup_outcome: str, original_note: str | None
) -> None:
    p = Probe()
    cancelled = asyncio.CancelledError("cancelled")
    if original_note is not None:
        cancelled.add_note(original_note)
    p.ports["saved_searches"].get_by_id.side_effect = cancelled
    cm = Context(p)

    async def contaminate(
        exc_type: object, primary: BaseException, traceback: object
    ) -> None:
        assert primary is cancelled
        _contaminate_cancelled(primary, chain, cleanup_outcome)

    cm.exit.side_effect = contaminate
    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(read("get", lambda: cm))
    assert caught.value is cancelled
    assert caught.value.args == ()
    check_private(caught.value)
    # Arbitrary dependency diagnostics cannot be classified as safe.
    assert not hasattr(caught.value, "__notes__")
    cm.exit.assert_awaited_once()


@pytest.mark.parametrize("primary_failure", [True, False])
@pytest.mark.parametrize("chain", ["cause", "context"])
@pytest.mark.parametrize("malformed_notes", [False, True])
@pytest.mark.parametrize("cancel_kind", ["benign", "private", "object", "unreadable"])
def test_cleanup_cancellation_propagates_without_private_chain(
    primary_failure: bool, chain: str, malformed_notes: bool, cancel_kind: str
) -> None:
    p = Probe()
    p.ports["access_policy"].can_read_saved_searches.return_value = not primary_failure
    cancelled = asyncio.CancelledError(*_untrusted_cancel_args(cancel_kind))
    cm = Context(p)

    async def cancel_cleanup(
        exc_type: object, primary: BaseException | None, traceback: object
    ) -> None:
        if primary is not None:
            primary.args = (PRIVATE,)
        try:
            raise RuntimeError(PRIVATE)
        except RuntimeError as leak:
            if malformed_notes:
                cancelled.__dict__["__notes__"] = _UnreadableNotes()
            else:
                cancelled.add_note(str(leak))
            if chain == "cause":
                raise cancelled from leak
            raise cancelled  # noqa: B904 - deliberately inject a private implicit context.

    cm.exit.side_effect = cancel_cleanup
    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(read("get", lambda: cm))
    assert caught.value is cancelled
    assert caught.value.args == ()
    check_private(caught.value)
    cm.exit.assert_awaited_once()

    assert not hasattr(caught.value, "__notes__")


class _UnreadableNotes:
    def __iter__(self) -> object:
        raise RuntimeError(PRIVATE)


@pytest.mark.parametrize("notes", [17, object(), _UnreadableNotes(), [object()]])
@pytest.mark.parametrize("cleanup", ["ok", "ordinary", "cancel"])
def test_malformed_cancellation_notes_cannot_prevent_cleanup(
    notes: object, cleanup: str
) -> None:
    p = Probe()
    cancelled = asyncio.CancelledError("cancelled")
    cancelled.__dict__["__notes__"] = notes
    p.ports["saved_searches"].get_by_id.side_effect = cancelled
    cm = Context(p)
    if cleanup == "ordinary":
        cm.exit.side_effect = RuntimeError(PRIVATE)
    elif cleanup == "cancel":
        cm.exit.side_effect = asyncio.CancelledError("second")
    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(read("get", lambda: cm))
    assert caught.value is cancelled
    assert caught.value.args == ()
    check_private(caught.value)
    assert not hasattr(caught.value, "__notes__")
    cm.exit.assert_awaited_once()


@pytest.mark.parametrize("attribute", ["__aenter__", "__aexit__"])
@pytest.mark.parametrize("malformed_notes", [False, True])
def test_acquisition_descriptor_cancellation_is_sanitized(
    attribute: str, malformed_notes: bool
) -> None:
    cancelled = asyncio.CancelledError("acquiring")
    enter = AsyncMock(return_value=Probe())
    exit_call = AsyncMock(return_value=None)

    class Manager:
        def __getattribute__(self, attr: str) -> object:
            if attr == attribute:
                if malformed_notes:
                    cancelled.__dict__["__notes__"] = _UnreadableNotes()
                else:
                    cancelled.add_note(PRIVATE)
                raise cancelled from RuntimeError(PRIVATE)
            if attr == "__aenter__":
                return enter
            if attr == "__aexit__":
                return exit_call
            return object.__getattribute__(self, attr)

    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(read("get", Manager))
    assert caught.value is cancelled
    assert caught.value.args == ()
    check_private(caught.value)
    assert not hasattr(caught.value, "__notes__")
    enter.assert_not_awaited()
    exit_call.assert_not_awaited()


@pytest.mark.parametrize("primary_kind", ["private", "object", "unreadable"])
def test_primary_cancellation_private_arguments_not_replaced_by_cleanup_cancellation(
    primary_kind: str,
) -> None:
    p = Probe()
    primary = asyncio.CancelledError(*_untrusted_cancel_args(primary_kind))
    secondary = asyncio.CancelledError(PRIVATE)
    p.ports["saved_searches"].get_by_id.side_effect = primary
    cm = Context(p)
    cm.exit.side_effect = secondary
    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(read("get", lambda: cm))
    assert caught.value is primary
    check_private(caught.value)
    assert caught.value.args == ()
    assert not hasattr(caught.value, "__notes__")
    cm.exit.assert_awaited_once()
