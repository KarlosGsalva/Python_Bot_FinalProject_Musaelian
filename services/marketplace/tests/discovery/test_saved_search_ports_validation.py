"""Focused TDD for SAV-02a2a1 saved-search validation and owner read model."""

import ast
import asyncio
import inspect
from collections.abc import Callable
from dataclasses import FrozenInstanceError, dataclass, fields
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Self, TypeAliasType, cast, get_args, get_origin, get_type_hints
from uuid import UUID

import pytest

from marketplace.discovery.application import saved_search_ports
from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.discovery.application.saved_search_ports import (
    ConcurrentSavedSearchUpdateError,
    SavedSearchAccessDeniedError,
    SavedSearchLegalRecordsRequiredError,
    SavedSearchNotFoundError,
    SavedSearchUnavailableError,
    SavedSearchView,
    raise_sanitized,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_city_id,
    validate_keyword_filter,
    validate_owner_records,
    validate_price_filter,
    validate_record_identity_and_owner,
    validate_saved_criteria,
    validate_saved_search_id,
    validate_search_criteria_input,
    validate_stored_record,
    validate_trimmed_single_line,
    validate_user_id,
    validate_utc_timestamp,
)
from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
)
from marketplace.discovery.domain.location import CityCatalogEntry, CityId, GeoPoint
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.domain.saved_search import (
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchRadiusNotAuthorizedError,
    SavedSearchValidationError,
    SavedSearchValidity,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityLookup,
)
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.money import (
    MAX_REPRESENTABLE_AMOUNT,
    Currency,
    RentalPeriodUnit,
)

OWNER_ID = UserId(UUID(int=1))
OTHER_OWNER_ID = UserId(UUID(int=2))
CITY_A = CityId(UUID(int=10))
CREATED_AT = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
LATER_AT = CREATED_AT + timedelta(minutes=20)
PRIVATE_LAT = "59.937512"
PRIVATE_LON = "30.308611"
PRIVATE_POINT = GeoPoint(Decimal(PRIVATE_LAT), Decimal(PRIVATE_LON))
APP_DIR = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "marketplace"
    / "discovery"
    / "application"
)


class _FakeCurrency(Enum):
    RUB = "RUB"


class _FakePeriodUnit(Enum):
    DAY = "DAY"


class _FakeValidity(Enum):
    VALID = "VALID"


class _Truthy:
    def __bool__(self) -> bool:
        return True


class _UuidSub(UUID):
    pass


class _DatetimeSub(datetime):
    pass


class _DecimalSub(Decimal):
    pass


class _StrSub(str):
    pass


class _IntSub(int):
    pass


class _TupleSub[T](tuple[T, ...]):
    pass


@dataclass(frozen=True)
class _BypassSavedSearchIdSub(SavedSearchId):
    def __post_init__(self) -> None:
        pass


@dataclass(frozen=True)
class _UserIdSub(UserId):
    pass


@dataclass(frozen=True)
class _CityIdSub(CityId):
    pass


@dataclass(frozen=True)
class _PriceFilterSub(PriceFilter):
    tag: str = "sub"


@dataclass(frozen=True, init=False)
class _KeywordFilterSub(KeywordFilter):
    pass


@dataclass(frozen=True)
class _BypassRadiusSavedCriteria(SavedSearchCriteria):
    radius: RadiusFilter | None = None

    def __post_init__(self) -> None:
        pass


@dataclass(frozen=True)
class _ExtraSearchCriteria(SearchCriteria):
    extra: str = "extra"


@dataclass(frozen=True)
class _BypassSavedSearchSub(SavedSearch):
    extra: str = "extra"

    def __post_init__(self) -> None:
        pass


@dataclass(frozen=True)
class _SavedSearchViewSub(SavedSearchView):
    pass


class _RaisingOffsetTzInfo(tzinfo):
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        raise self._error

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "BROKEN"


class _InvalidOffsetTypeTzInfo(tzinfo):
    def __init__(self, bad_offset: object) -> None:
        self._bad_offset = bad_offset

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return cast(timedelta | None, self._bad_offset)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "BADTYPE"


class _StatefulSecondCallTzInfo(tzinfo):
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.calls >= 2:
            raise self._error
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "STATEFUL2"


class _ChangingOffsetTzInfo(tzinfo):
    def __init__(self) -> None:
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.calls == 1:
            return timedelta(0)
        return timedelta(hours=1)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "DRIFT"


class _StatefulThirdCallTzInfo(tzinfo):
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.calls >= 3:
            raise self._error
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str | None:
        return "STATEFUL3"


class _BrokenRadiusObject:
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.calls = 0

    @property
    def radius(self) -> object:
        self.calls += 1
        raise self._error


class _BrokenRadiusSearchCriteria(SearchCriteria):
    def __init__(self, error: BaseException) -> None:
        object.__setattr__(self, "_error", error)

    @property
    def radius(self) -> RadiusFilter | None:
        raise cast(BaseException, object.__getattribute__(self, "_error"))


class _RaisingClassDescriptor:
    def __init__(self, error: BaseException) -> None:
        self._error = error

    @property
    def __class__(self) -> type[Self]:
        raise self._error


class _SpoofingSearchCriteriaClassDescriptor:
    def __init__(self, radius: RadiusFilter) -> None:
        self.radius = radius

    @property
    def __class__(self) -> type[Self]:
        return cast(type[Self], SearchCriteria)


class _SpoofingSavedCriteriaClassWithoutRadius:
    @property
    def __class__(self) -> type[Self]:
        return cast(type[Self], SavedSearchCriteria)


def _sid(number: int) -> SavedSearchId:
    return SavedSearchId(UUID(int=1000 + number))


def _make_saved(
    number: int,
    *,
    owner_user_id: UserId = OWNER_ID,
    criteria: SavedSearchCriteria | None = None,
    name: str | None = None,
    alerts_enabled: bool = False,
    removed_at: datetime | None = None,
) -> SavedSearch:
    selected = criteria if criteria is not None else SavedSearchCriteria()
    if not alerts_enabled and removed_at is None:
        return SavedSearch.create(
            saved_search_id=_sid(number),
            owner_user_id=owner_user_id,
            criteria=selected,
            created_at=CREATED_AT,
            name=name,
        )
    return SavedSearch.restore(
        saved_search_id=_sid(number),
        owner_user_id=owner_user_id,
        criteria=selected,
        name=name,
        alerts_enabled=alerts_enabled,
        created_at=CREATED_AT,
        updated_at=removed_at or LATER_AT,
        removed_at=removed_at,
    )


def _mutate_fresh[T](fresh_instance: T, **updates: object) -> T:
    """Mutate a freshly constructed local test double only."""
    for field_name, field_value in updates.items():
        object.__setattr__(fresh_instance, field_name, field_value)
    return fresh_instance


def _base_price() -> PriceFilter:
    return PriceFilter(
        Currency.RUB, RentalPeriodUnit.DAY, Decimal("10.00"), Decimal("20.00")
    )


def _make_bypass_saved_search_id() -> SavedSearchId:
    bypass = _BypassSavedSearchIdSub(_sid(1).value)
    assert type(bypass) is _BypassSavedSearchIdSub
    assert type(bypass.value) is UUID
    return bypass


def _make_search_criteria_missing_radius() -> SearchCriteria:
    missing = object.__new__(SearchCriteria)
    object.__setattr__(missing, "price", None)
    object.__setattr__(missing, "keyword", None)
    object.__setattr__(missing, "city_id", None)
    return missing


def _make_non_canonical_utc_record() -> SavedSearch:
    non_canonical_tz = timezone(timedelta(0), "test-zero")
    assert non_canonical_tz is not UTC
    assert non_canonical_tz.utcoffset(None) == timedelta(0)
    return _mutate_fresh(
        _make_saved(12),
        created_at=datetime(2026, 12, 29, 12, 0, tzinfo=non_canonical_tz),
    )


def _make_undeclared_enum[E: Enum](enum_cls: type[E]) -> E:
    undeclared = object.__new__(enum_cls)
    object.__setattr__(undeclared, "_name_", "UNDECLARED")
    object.__setattr__(undeclared, "_value_", "UNDECLARED")
    assert type(undeclared) is enum_cls
    assert all(undeclared is not member for member in enum_cls)
    return undeclared


def _make_uninitialized_enum[E: Enum](enum_cls: type[E]) -> E:
    undeclared = object.__new__(enum_cls)
    assert type(undeclared) is enum_cls
    assert all(undeclared is not member for member in enum_cls)
    return undeclared


def _make_uninitialized_uuid() -> UUID:
    raw = object.__new__(UUID)
    assert type(raw) is UUID
    assert not hasattr(raw, "int")
    return raw


def _make_malformed_int_uuid(bad_int: object) -> UUID:
    raw = object.__new__(UUID)
    object.__setattr__(raw, "int", bad_int)
    assert type(raw) is UUID
    assert object.__getattribute__(raw, "int") is bad_int
    return raw


def _build_view(**overrides: object) -> SavedSearchView:
    params: dict[str, object] = {
        "saved_search_id": _sid(10),
        "owner_user_id": OWNER_ID,
        "criteria": SavedSearchCriteria(city_id=CITY_A),
        "name": None,
        "display_title": "Москва",
        "alerts_enabled": False,
        "validity": SavedSearchValidity.VALID,
        "city_label": "Москва",
        "created_at": CREATED_AT,
        "updated_at": CREATED_AT,
        **overrides,
    }
    return SavedSearchView(
        saved_search_id=params["saved_search_id"],
        owner_user_id=params["owner_user_id"],
        criteria=params["criteria"],
        name=cast(str | None, params["name"]),
        display_title=cast(str, params["display_title"]),
        alerts_enabled=cast(bool, params["alerts_enabled"]),
        validity=cast(SavedSearchValidity, params["validity"]),
        city_label=cast(str | None, params["city_label"]),
        created_at=cast(datetime, params["created_at"]),
        updated_at=cast(datetime, params["updated_at"]),
    )


def _imported_module_targets(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module is not None:
                targets.add(node.module)
            for alias in node.names:
                targets.add(alias.name)
    return targets


def _assert_no_private_coordinates(*texts: str) -> None:
    for text in texts:
        assert PRIVATE_LAT not in text
        assert PRIVATE_LON not in text


# ---------------------------------------------------------------------------
# 1. Acyclic import DAG, error hierarchy & sanitization (R1, R2, R4)
# ---------------------------------------------------------------------------


def test_pure_validator_module_never_imports_ports_or_service() -> None:
    forbidden = {
        "saved_search_ports",
        "saved_searches",
        "saved_search_service",
        "saved_search_reads",
        "saved_search_read_catalog",
        "saved_search_boundary_checks",
    }
    targets = _imported_module_targets(APP_DIR / "saved_search_validation.py")
    for target in targets:
        assert not any(name in target for name in forbidden), (
            f"saved_search_validation.py must not import {target}"
        )


def test_read_catalog_never_imports_orchestration_or_adapters() -> None:
    forbidden = (
        "saved_search_service",
        "saved_search_reads",
        "infrastructure",
        "marketplace.http",
        "telegram_gateway",
        "notification",
    )
    targets = _imported_module_targets(APP_DIR / "saved_search_read_catalog.py")
    assert not any(part in target for target in targets for part in forbidden)


def test_ports_module_never_imports_service_or_infrastructure() -> None:
    forbidden = {
        "saved_search_service",
        "saved_search_reads",
        "saved_search_read_catalog",
        "saved_searches",
        "saved_search_boundary_checks",
        "marketplace.discovery.infrastructure",
        "marketplace.http",
    }
    targets = _imported_module_targets(APP_DIR / "saved_search_ports.py")
    for target in targets:
        assert not any(name in target for name in forbidden), (
            f"saved_search_ports.py must not import {target}"
        )
    assert not any("inmemory" in attr.lower() for attr in vars(saved_search_ports)), (
        "In-memory test doubles must live in tests/discovery/in_memory.py"
    )


def _require_protocol_class(name: str) -> type[object]:
    protocol_cls = getattr(saved_search_ports, name, None)
    assert isinstance(protocol_cls, type), f"saved_search_ports must define {name}"
    assert getattr(protocol_cls, "_is_protocol", False) is True, (
        f"{name} must be a typing.Protocol"
    )
    return protocol_cls


def _public_protocol_members(protocol_cls: type[object]) -> set[str]:
    return {name for name in protocol_cls.__dict__ if not name.startswith("_")}


def test_saved_search_access_policy_protocol_contract() -> None:
    policy_cls = _require_protocol_class("SavedSearchAccessPolicy")
    assert _public_protocol_members(policy_cls) == {
        "can_create_saved_search",
        "can_read_saved_searches",
    }
    method = policy_cls.__dict__["can_read_saved_searches"]
    assert inspect.iscoroutinefunction(method)
    assert list(inspect.signature(method).parameters) == ["self", "user_id"]
    assert get_type_hints(method) == {"user_id": UserId, "return": bool}

    method = policy_cls.__dict__["can_create_saved_search"]
    assert inspect.iscoroutinefunction(method)
    assert list(inspect.signature(method).parameters) == ["self", "user_id"]
    hints = get_type_hints(method, globalns=vars(saved_search_ports))
    assert hints == {"user_id": UserId, "return": bool}


def test_saved_search_repository_protocol_contract() -> None:
    repo_cls = _require_protocol_class("SavedSearchRepository")
    assert _public_protocol_members(repo_cls) == {
        "list_active_by_owner",
        "get_by_id",
        "add",
    }
    method = repo_cls.__dict__["get_by_id"]
    assert inspect.iscoroutinefunction(method)
    assert list(inspect.signature(method).parameters) == ["self", "saved_search_id"]
    assert get_type_hints(method) == {
        "saved_search_id": SavedSearchId,
        "return": SavedSearch | None,
    }

    list_method = repo_cls.__dict__["list_active_by_owner"]
    assert inspect.iscoroutinefunction(list_method)
    assert list(inspect.signature(list_method).parameters) == [
        "self",
        "owner_user_id",
    ]
    assert get_type_hints(list_method, globalns=vars(saved_search_ports)) == {
        "owner_user_id": UserId,
        "return": tuple[SavedSearch, ...],
    }

    add_method = repo_cls.__dict__["add"]
    assert inspect.iscoroutinefunction(add_method)
    assert list(inspect.signature(add_method).parameters) == ["self", "saved_search"]
    assert get_type_hints(add_method, globalns=vars(saved_search_ports)) == {
        "saved_search": SavedSearch,
        "return": type(None),
    }


def test_saved_search_unit_of_work_and_factory_protocol_contract() -> None:
    policy_cls = _require_protocol_class("SavedSearchAccessPolicy")
    repo_cls = _require_protocol_class("SavedSearchRepository")
    uow_cls = _require_protocol_class("SavedSearchUnitOfWork")
    names = _require_protocol_class("SavedSearchCityNames")
    assert _public_protocol_members(names) == {"list_by_exact_name"}
    method = names.__dict__["list_by_exact_name"]
    assert inspect.iscoroutinefunction(method)
    assert list(inspect.signature(method).parameters) == ["self", "name_ru"]
    assert get_type_hints(method) == {
        "name_ru": str,
        "return": tuple[CityCatalogEntry, ...],
    }
    assert _public_protocol_members(uow_cls) == {
        "city_names",
        "required_legal_versions",
        "identity_lookup",
        "access_policy",
        "city_catalog",
        "saved_searches",
        "commit",
        "rollback",
    }

    globalns = vars(saved_search_ports)
    expected_properties: dict[str, object] = {
        "identity_lookup": IdentityLookup,
        "access_policy": policy_cls,
        "city_catalog": CityCatalogPort,
        "city_names": names,
        "required_legal_versions": RequiredLegalVersions,
        "saved_searches": repo_cls,
    }
    for prop_name, expected_return in expected_properties.items():
        descriptor = inspect.getattr_static(uow_cls, prop_name)
        assert isinstance(descriptor, property), (
            f"SavedSearchUnitOfWork.{prop_name} must be a read-only property"
        )
        assert descriptor.fget is not None
        assert descriptor.fset is None
        assert get_type_hints(descriptor.fget, globalns=globalns) == {
            "return": expected_return
        }

    aenter = uow_cls.__dict__.get("__aenter__")
    assert aenter is not None
    assert inspect.iscoroutinefunction(aenter)
    assert list(inspect.signature(aenter).parameters) == ["self"]
    assert get_type_hints(aenter, globalns=globalns) == {"return": uow_cls}

    aexit = uow_cls.__dict__.get("__aexit__")
    assert aexit is not None
    assert inspect.iscoroutinefunction(aexit)
    assert list(inspect.signature(aexit).parameters) == [
        "self",
        "exc_type",
        "exc_value",
        "traceback",
    ]
    assert get_type_hints(aexit, globalns=globalns) == {
        "exc_type": type[BaseException] | None,
        "exc_value": BaseException | None,
        "traceback": TracebackType | None,
        "return": type(None),
    }

    for lifecycle_name in ("commit", "rollback"):
        lifecycle_method = uow_cls.__dict__[lifecycle_name]
        assert inspect.iscoroutinefunction(lifecycle_method)
        assert list(inspect.signature(lifecycle_method).parameters) == ["self"]
        assert get_type_hints(lifecycle_method, globalns=globalns) == {
            "return": type(None)
        }

    raw_factory = getattr(saved_search_ports, "SavedSearchUnitOfWorkFactory", None)
    assert raw_factory is not None, (
        "saved_search_ports must define SavedSearchUnitOfWorkFactory"
    )
    factory_type = (
        raw_factory.__value__ if isinstance(raw_factory, TypeAliasType) else raw_factory
    )
    assert get_origin(factory_type) is Callable
    assert get_args(factory_type) == ([], uow_cls)


def test_exception_hierarchy_and_sanitization_strip_chains() -> None:
    assert issubclass(SavedSearchLegalRecordsRequiredError, AuthorizationDeniedError)
    assert issubclass(SavedSearchAccessDeniedError, AuthorizationDeniedError)
    assert issubclass(SavedSearchNotFoundError, LookupError)
    assert issubclass(ConcurrentSavedSearchUpdateError, RuntimeError)
    assert issubclass(SavedSearchUnavailableError, RuntimeError)

    with pytest.raises(SavedSearchUnavailableError) as default_exc:
        try:
            raise RuntimeError("sensitive-sql-payload-12345")
        except RuntimeError:
            raise_sanitized()
    assert str(default_exc.value) == "Saved search operation unavailable"
    assert default_exc.value.__cause__ is None
    assert default_exc.value.__context__ is None
    assert "sensitive-sql-payload-12345" not in repr(default_exc.value)

    with pytest.raises(SavedSearchNotFoundError) as explicit_exc:
        try:
            raise RuntimeError("foreign-owner-secret")
        except RuntimeError:
            raise_sanitized(SavedSearchNotFoundError("Saved search not found"))
    assert str(explicit_exc.value) == "Saved search not found"
    assert explicit_exc.value.__cause__ is None
    assert explicit_exc.value.__context__ is None
    assert "foreign-owner-secret" not in repr(explicit_exc.value)


def test_error_classification_separates_caller_input_from_persisted_translation() -> (
    None
):
    radius_input = SearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5))
    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as input_radius_exc:
        validate_search_criteria_input(radius_input)
    assert not isinstance(input_radius_exc.value, SavedSearchUnavailableError)
    _assert_no_private_coordinates(
        str(input_radius_exc.value), repr(input_radius_exc.value)
    )

    corrupted_price = _mutate_fresh(
        PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, Decimal("10.00")),
        min_amount=Decimal("-1.00"),
    )
    bad_input = SearchCriteria(price=corrupted_price)
    with pytest.raises(SavedSearchValidationError) as input_val_exc:
        validate_search_criteria_input(bad_input)
    assert not isinstance(input_val_exc.value, SavedSearchUnavailableError)

    corrupted_record = _mutate_fresh(_make_saved(1), name="  необрезанное имя  ")
    with pytest.raises(SavedSearchValidationError) as stored_exc:
        validate_stored_record(corrupted_record)
    assert not isinstance(stored_exc.value, SavedSearchUnavailableError)

    with pytest.raises(SavedSearchUnavailableError) as translated_exc:
        try:
            validate_stored_record(corrupted_record)
        except SavedSearchValidationError:
            raise_sanitized()
    assert translated_exc.value.__cause__ is None
    assert translated_exc.value.__context__ is None


# ---------------------------------------------------------------------------
# 2. Exact IDs, timestamps, single-line text & nested filters (B1, B2, B3, B4)
# ---------------------------------------------------------------------------


def test_exact_id_validators_accept_valid_instances() -> None:
    valid_sid = _sid(1)
    assert validate_saved_search_id(valid_sid) is valid_sid
    assert validate_user_id(OWNER_ID) is OWNER_ID
    assert validate_city_id(CITY_A) is CITY_A


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: None, id="none"),
        pytest.param(lambda: _sid(1).value, id="raw_uuid"),
        pytest.param(lambda: "123", id="string"),
        pytest.param(_make_bypass_saved_search_id, id="bypass_subclass"),
        pytest.param(
            lambda: _mutate_fresh(_sid(2), value=_UuidSub(int=2)), id="uuid_subclass"
        ),
        pytest.param(
            lambda: _mutate_fresh(_sid(3), value="not-a-uuid"), id="bad_slot_type"
        ),
        pytest.param(lambda: object.__new__(SavedSearchId), id="missing_slot"),
    ],
)
def test_validate_saved_search_id_rejects_malformed(
    factory: Callable[[], object],
) -> None:
    bad_value = factory()
    with pytest.raises(SavedSearchValidationError):
        validate_saved_search_id(bad_value)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: None, id="none"),
        pytest.param(lambda: OWNER_ID.value, id="raw_uuid"),
        pytest.param(lambda: _UserIdSub(OWNER_ID.value), id="subclass"),
        pytest.param(
            lambda: _mutate_fresh(UserId(UUID(int=3)), value=_UuidSub(int=3)),
            id="uuid_subclass",
        ),
        pytest.param(
            lambda: _mutate_fresh(UserId(UUID(int=4)), value=123), id="bad_slot_type"
        ),
        pytest.param(lambda: object.__new__(UserId), id="missing_slot"),
    ],
)
def test_validate_user_id_rejects_malformed(factory: Callable[[], object]) -> None:
    bad_value = factory()
    with pytest.raises(SavedSearchValidationError):
        validate_user_id(bad_value)


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: None, id="none"),
        pytest.param(lambda: CITY_A.value, id="raw_uuid"),
        pytest.param(lambda: _CityIdSub(CITY_A.value), id="subclass"),
        pytest.param(
            lambda: _mutate_fresh(CityId(UUID(int=14)), value=_UuidSub(int=14)),
            id="uuid_subclass",
        ),
        pytest.param(
            lambda: _mutate_fresh(CityId(UUID(int=15)), value="bad"), id="bad_slot_type"
        ),
        pytest.param(lambda: object.__new__(CityId), id="missing_slot"),
    ],
)
def test_validate_city_id_rejects_malformed(factory: Callable[[], object]) -> None:
    bad_value = factory()
    with pytest.raises(SavedSearchValidationError):
        validate_city_id(bad_value)


def test_validate_utc_timestamp_accepts_zero_offset_and_normalizes_to_utc() -> None:
    zero_offset_tz = timezone(timedelta(0), "test-zero")
    assert zero_offset_tz is not UTC
    assert zero_offset_tz.utcoffset(None) == timedelta(0)
    zero_offset = datetime(2026, 12, 29, 12, 0, tzinfo=zero_offset_tz)
    normalized = validate_utc_timestamp(zero_offset, "Created timestamp")
    assert normalized == CREATED_AT
    assert normalized.tzinfo is UTC


@pytest.mark.parametrize(
    ("factory", "expected_message", "forbidden_secret"),
    [
        pytest.param(
            lambda: None, "Timestamp must be an exact UTC datetime", None, id="none"
        ),
        pytest.param(
            lambda: "2026-12-29T12:00:00Z",
            "Timestamp must be an exact UTC datetime",
            None,
            id="string",
        ),
        pytest.param(
            lambda: datetime(2026, 12, 29, 12, 0),
            "Timestamp must be an exact UTC datetime",
            None,
            id="naive",
        ),
        pytest.param(
            lambda: datetime(2026, 12, 29, 15, 0, tzinfo=timezone(timedelta(hours=3))),
            "Timestamp must be an exact UTC datetime",
            None,
            id="non_zero_offset",
        ),
        pytest.param(
            lambda: _DatetimeSub(2026, 12, 29, 12, 0, tzinfo=UTC),
            "Timestamp must be an exact UTC datetime",
            None,
            id="datetime_subclass",
        ),
        pytest.param(
            lambda: datetime(
                2026,
                12,
                29,
                12,
                0,
                tzinfo=_RaisingOffsetTzInfo(RuntimeError("tz-secret")),
            ),
            "Timestamp has an invalid UTC timezone",
            "tz-secret",
            id="raising_utcoffset",
        ),
        pytest.param(
            lambda: datetime(
                2026,
                12,
                29,
                12,
                0,
                tzinfo=_RaisingOffsetTzInfo(
                    SavedSearchValidationError("tz-val-impersonated")
                ),
            ),
            "Timestamp has an invalid UTC timezone",
            "tz-val-impersonated",
            id="impersonating_validation_utcoffset",
        ),
        pytest.param(
            lambda: datetime(
                2026,
                12,
                29,
                12,
                0,
                tzinfo=_RaisingOffsetTzInfo(
                    SavedSearchRadiusNotAuthorizedError("tz-radius-impersonated")
                ),
            ),
            "Timestamp has an invalid UTC timezone",
            "tz-radius-impersonated",
            id="impersonating_radius_utcoffset",
        ),
        pytest.param(
            lambda: datetime(2026, 12, 29, 12, 0, tzinfo=_InvalidOffsetTypeTzInfo("0")),
            "Timestamp has an invalid UTC timezone",
            None,
            id="invalid_offset_type",
        ),
        pytest.param(
            lambda: datetime(
                2026,
                12,
                29,
                12,
                0,
                tzinfo=_StatefulSecondCallTzInfo(RuntimeError("tz-second-secret")),
            ),
            "Timestamp has an invalid UTC timezone",
            "tz-second-secret",
            id="stateful_second_call_raising",
        ),
        pytest.param(
            lambda: datetime(
                2026,
                12,
                29,
                12,
                0,
                tzinfo=_StatefulSecondCallTzInfo(
                    SavedSearchRadiusNotAuthorizedError("tz-second-impersonated")
                ),
            ),
            "Timestamp has an invalid UTC timezone",
            "tz-second-impersonated",
            id="stateful_second_call_impersonating",
        ),
        pytest.param(
            lambda: datetime(2026, 12, 29, 12, 0, tzinfo=_ChangingOffsetTzInfo()),
            "Timestamp has an inconsistent UTC timezone",
            None,
            id="stateful_changing_offset",
        ),
    ],
)
def test_validate_utc_timestamp_rejects_malformed_and_stateful_tzinfo(
    factory: Callable[[], object],
    expected_message: str,
    forbidden_secret: str | None,
) -> None:
    bad_ts = factory()
    with pytest.raises(SavedSearchValidationError) as exc:
        validate_utc_timestamp(bad_ts, "Timestamp")
    assert type(exc.value) is SavedSearchValidationError
    assert str(exc.value) == expected_message
    assert exc.value.__cause__ is None
    if forbidden_secret is not None:
        assert forbidden_secret not in str(exc.value)
        assert forbidden_secret not in repr(exc.value)


@pytest.mark.parametrize(
    "tz_factory",
    [
        pytest.param(
            lambda: _RaisingOffsetTzInfo(asyncio.CancelledError()),
            id="first_call_cancel",
        ),
        pytest.param(
            lambda: _StatefulSecondCallTzInfo(asyncio.CancelledError()),
            id="second_call_cancel",
        ),
    ],
)
def test_validate_utc_timestamp_preserves_cancellation(
    tz_factory: Callable[[], tzinfo],
) -> None:
    dt = datetime(2026, 12, 29, 12, 0, tzinfo=tz_factory())
    with pytest.raises(asyncio.CancelledError):
        validate_utc_timestamp(dt, "Timestamp")


@pytest.mark.parametrize(
    "bad_text",
    [
        None,
        123,
        _StrSub("Казань"),
        "",
        "   ",
        " Казань",
        "Казань ",
        "Казань\n1",
        "Казань\t1",
        "Казань\u20281",
        "Казань\ud8001",
    ],
)
def test_validate_trimmed_single_line(bad_text: object) -> None:
    assert validate_trimmed_single_line("Казань", "City") == "Казань"
    with pytest.raises(SavedSearchValidationError):
        validate_trimmed_single_line(bad_text, "Text")


def test_validate_price_filter_accepts_valid_exact_bounds() -> None:
    for valid in (
        PriceFilter(Currency.RUB, RentalPeriodUnit.DAY),
        PriceFilter(
            Currency.RUB,
            RentalPeriodUnit.DAY,
            min_amount=Decimal("0"),
            max_amount=Decimal("0.00"),
        ),
        PriceFilter(
            Currency.EUR,
            RentalPeriodUnit.MONTH,
            min_amount=Decimal("10.5"),
            max_amount=MAX_REPRESENTABLE_AMOUNT,
        ),
    ):
        assert validate_price_filter(valid) == valid


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: None, id="none"),
        pytest.param(lambda: "10.00", id="string"),
        pytest.param(
            lambda: _PriceFilterSub(Currency.RUB, RentalPeriodUnit.DAY, Decimal("10")),
            id="subclass",
        ),
        pytest.param(lambda: object.__new__(PriceFilter), id="missing_slots"),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), currency="RUB"), id="raw_currency"
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), currency=_FakeCurrency.RUB),
            id="fake_currency_enum",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), period_unit="DAY"), id="raw_period"
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), period_unit=_FakePeriodUnit.DAY),
            id="fake_period_enum",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), min_amount=Decimal("-0.01")),
            id="negative_min",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), max_amount=Decimal("-1.00")),
            id="negative_max",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), min_amount=Decimal("NaN")), id="nan"
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), max_amount=Decimal("Infinity")),
            id="pos_inf",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), min_amount=Decimal("-Infinity")),
            id="neg_inf",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                _base_price(), max_amount=MAX_REPRESENTABLE_AMOUNT + Decimal("0.01")
            ),
            id="overflow",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), min_amount=Decimal("1.005")),
            id="too_many_decimals",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                _base_price(),
                min_amount=Decimal("30.00"),
                max_amount=Decimal("20.00"),
            ),
            id="reversed_bounds",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), min_amount=10), id="int_amount"
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), min_amount=10.0), id="float_amount"
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), min_amount=_DecimalSub("10.00")),
            id="decimal_subclass",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), min_amount=Decimal("10")),
            id="unnormalized_min",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), max_amount=Decimal("20.0")),
            id="unnormalized_max",
        ),
        pytest.param(
            lambda: _mutate_fresh(_base_price(), min_amount=Decimal("-0.00")),
            id="signed_zero",
        ),
    ],
)
def test_validate_price_filter_rejects_malformed(factory: Callable[[], object]) -> None:
    bad_price = factory()
    with pytest.raises(SavedSearchValidationError):
        validate_price_filter(bad_price)


@pytest.mark.parametrize(
    ("raw_input", "expected_tokens"),
    [
        pytest.param("а а", ("а",), id="single_char_dedup"),
        pytest.param("Е\u0308ж  камера 100%", ("еж", "камера", "100%"), id="nfc_case"),
        pytest.param("ё\u0306x", ("е\u0306x",), id="io_combining_breve"),
        pytest.param("ё\u0300x", ("е\u0300x",), id="io_combining_grave"),
        pytest.param("ё\u0308ж", ("е\u0308ж",), id="io_combining_diaeresis"),
        pytest.param("Ё\u0306X", ("е\u0306x",), id="upper_io_combining_breve"),
        pytest.param("ё\u0323\u0306x", None, id="io_lower_ccc_and_breve"),
        pytest.param("белка ё\u0306x елка", None, id="mixed_multi_ie_tokens"),
        pytest.param("ё\u0323\u0306е\u0301x", None, id="mixed_combining_classes"),
        pytest.param("ё\u0306еx", None, id="ccc_zero_boundary"),
    ],
)
def test_validate_keyword_filter_accepts_legitimate_normalized_tokens(
    raw_input: str, expected_tokens: tuple[str, ...] | None
) -> None:
    kw = KeywordFilter(raw_input)
    original_tokens = kw.tokens
    if expected_tokens is not None:
        assert original_tokens == expected_tokens
    assert validate_keyword_filter(kw) is kw
    assert kw.tokens == original_tokens
    assert SearchCriteria(keyword=kw).matches_keyword(
        title=f"объявление {raw_input}", description="Подробный отзыв про пункт"
    )


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: None, id="none"),
        pytest.param(lambda: "камера", id="string"),
        pytest.param(lambda: _KeywordFilterSub("камера"), id="subclass"),
        pytest.param(lambda: object.__new__(KeywordFilter), id="missing_slot"),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=()), id="empty_tuple"
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=["камера"]),
            id="list_tokens",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                KeywordFilter("камера"), tokens=_TupleSub(("камера",))
            ),
            id="tuple_subclass",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                KeywordFilter("камера"), tokens=tuple(f"t{i}" for i in range(9))
            ),
            id="nine_tokens",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("а" * 101,)),
            id="single_token_over_100",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("а" * 50, "б" * 50)),
            id="joined_over_100",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("Камера",)),
            id="uppercase",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("ёж",)),
            id="literal_io",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("Е\u0306x",)),
            id="uppercase_ie_combining",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("е\u0306\u0323x",)),
            id="bad_canonical_combining_order",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("и\u0306",)),
            id="unnormalized_cyrillic_nfd",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("e\u0301",)),
            id="unnormalized_latin_nfd",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("камера", "камера")),
            id="duplicate_tokens",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("две камеры",)),
            id="embedded_whitespace",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("",)),
            id="empty_token",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=("камера\n1",)),
            id="control_char",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=(123,)),
            id="non_str_token",
        ),
        pytest.param(
            lambda: _mutate_fresh(KeywordFilter("камера"), tokens=(_StrSub("камера"),)),
            id="str_subclass_token",
        ),
    ],
)
def test_validate_keyword_filter_rejects_malformed(
    factory: Callable[[], object],
) -> None:
    bad_kw = factory()
    with pytest.raises(SavedSearchValidationError):
        validate_keyword_filter(bad_kw)


def test_saved_and_input_criteria_accept_valid_non_coordinate_criteria() -> None:
    valid_input = SearchCriteria(
        keyword=KeywordFilter("велосипед"),
        city_id=CITY_A,
        price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, Decimal("0")),
    )
    converted = validate_search_criteria_input(valid_input)
    assert converted == SavedSearchCriteria.from_search_criteria(valid_input)
    assert validate_saved_criteria(converted) is converted


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: SearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5)),
            id="search_criteria",
        ),
        pytest.param(
            lambda: _ExtraSearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5)),
            id="search_criteria_sub",
        ),
        pytest.param(
            lambda: _BypassRadiusSavedCriteria(
                city_id=CITY_A, radius=RadiusFilter(PRIVATE_POINT, 5)
            ),
            id="bypass_saved_sub",
        ),
        pytest.param(
            lambda: SimpleNamespace(radius=RadiusFilter(PRIVATE_POINT, 5)),
            id="namespace_with_radius",
        ),
    ],
)
def test_validate_saved_criteria_rejects_radius_without_leaking_coordinates(
    factory: Callable[[], object],
) -> None:
    bad = factory()
    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as exc:
        validate_saved_criteria(bad)
    _assert_no_private_coordinates(str(exc.value), repr(exc.value))


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: SearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5)),
            id="exact_search_criteria",
        ),
        pytest.param(
            lambda: _ExtraSearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5)),
            id="search_criteria_subclass",
        ),
    ],
)
def test_validate_search_criteria_input_rejects_radius_without_leaking_coordinates(
    factory: Callable[[], object],
) -> None:
    bad = factory()
    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as exc:
        validate_search_criteria_input(bad)
    _assert_no_private_coordinates(str(exc.value), repr(exc.value))


@pytest.mark.parametrize(
    ("factory", "expected_message", "forbidden_secret"),
    [
        pytest.param(
            lambda: None,
            "Exact non-coordinate saved search criteria are required",
            None,
            id="none",
        ),
        pytest.param(
            lambda: SearchCriteria(),
            "Exact non-coordinate saved search criteria are required",
            None,
            id="plain_search_criteria",
        ),
        pytest.param(
            lambda: object.__new__(SavedSearchCriteria),
            "Saved criteria is missing price",
            None,
            id="no_slots",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                SavedSearchCriteria(),
                price=_mutate_fresh(
                    PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, Decimal("5.00")),
                    min_amount=Decimal("5"),
                ),
            ),
            "Price bound is not canonically normalized",
            None,
            id="bad_price",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                SavedSearchCriteria(),
                keyword=_mutate_fresh(KeywordFilter("камера"), tokens=("Камера",)),
            ),
            "Keyword token is not canonically normalized",
            None,
            id="bad_keyword",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                SavedSearchCriteria(),
                city_id=_mutate_fresh(CityId(UUID(int=20)), value=_UuidSub(int=20)),
            ),
            "CityId must contain an exact UUID",
            None,
            id="bad_city_id",
        ),
        pytest.param(
            lambda: _BrokenRadiusObject(RuntimeError("radius-secret")),
            "Criteria radius attribute could not be inspected",
            "radius-secret",
            id="broken_radius_descriptor",
        ),
        pytest.param(
            lambda: _BrokenRadiusObject(
                SavedSearchValidationError("radius-val-impersonated")
            ),
            "Criteria radius attribute could not be inspected",
            "radius-val-impersonated",
            id="impersonating_val_radius_descriptor",
        ),
        pytest.param(
            lambda: _BrokenRadiusObject(
                SavedSearchRadiusNotAuthorizedError("radius-impersonated")
            ),
            "Criteria radius attribute could not be inspected",
            "radius-impersonated",
            id="impersonating_radius_descriptor",
        ),
        pytest.param(
            lambda: _RaisingClassDescriptor(RuntimeError("class-secret")),
            "Exact non-coordinate saved search criteria are required",
            "class-secret",
            id="hostile_class_descriptor",
        ),
        pytest.param(
            lambda: _RaisingClassDescriptor(
                SavedSearchValidationError("class-val-impersonated")
            ),
            "Exact non-coordinate saved search criteria are required",
            "class-val-impersonated",
            id="impersonating_val_class_descriptor",
        ),
        pytest.param(
            lambda: _RaisingClassDescriptor(
                SavedSearchRadiusNotAuthorizedError("class-radius-impersonated")
            ),
            "Exact non-coordinate saved search criteria are required",
            "class-radius-impersonated",
            id="impersonating_radius_class_descriptor",
        ),
        pytest.param(
            lambda: _SpoofingSavedCriteriaClassWithoutRadius(),
            "Exact non-coordinate saved search criteria are required",
            None,
            id="spoofing_saved_criteria_class_without_radius",
        ),
    ],
)
def test_validate_saved_criteria_rejects_malformed_and_hostile_descriptors(
    factory: Callable[[], object],
    expected_message: str,
    forbidden_secret: str | None,
) -> None:
    bad = factory()
    with pytest.raises(SavedSearchValidationError) as exc:
        validate_saved_criteria(bad)
    assert type(exc.value) is SavedSearchValidationError
    assert str(exc.value) == expected_message
    assert exc.value.__cause__ is None
    if forbidden_secret is not None:
        assert forbidden_secret not in str(exc.value)
        assert forbidden_secret not in repr(exc.value)


def test_validate_saved_criteria_preserves_descriptor_cancellation() -> None:
    bad = _BrokenRadiusObject(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        validate_saved_criteria(bad)


@pytest.mark.parametrize(
    ("factory", "expected_message", "forbidden_secret"),
    [
        pytest.param(
            lambda: None,
            "Exact validated search criteria are required",
            None,
            id="none",
        ),
        pytest.param(
            lambda: SavedSearchCriteria(),
            "Exact validated search criteria are required",
            None,
            id="saved_criteria_type",
        ),
        pytest.param(
            lambda: _ExtraSearchCriteria(city_id=CITY_A),
            "Exact validated search criteria are required",
            None,
            id="extra_subclass",
        ),
        pytest.param(
            lambda: object.__new__(SearchCriteria),
            "Search criteria is missing radius",
            None,
            id="missing_slots",
        ),
        pytest.param(
            _make_search_criteria_missing_radius,
            "Search criteria is missing radius",
            None,
            id="missing_radius_slot_only",
        ),
        pytest.param(
            lambda: SearchCriteria(
                price=_mutate_fresh(
                    PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, Decimal("5.00")),
                    min_amount=Decimal("5"),
                )
            ),
            "Price bound is not canonically normalized",
            None,
            id="bad_price",
        ),
        pytest.param(
            lambda: SearchCriteria(
                keyword=_mutate_fresh(KeywordFilter("камера"), tokens=("Камера",))
            ),
            "Keyword token is not canonically normalized",
            None,
            id="bad_keyword",
        ),
        pytest.param(
            lambda: SearchCriteria(
                city_id=_mutate_fresh(CityId(UUID(int=20)), value=_UuidSub(int=20))
            ),
            "CityId must contain an exact UUID",
            None,
            id="bad_city_id",
        ),
        pytest.param(
            lambda: _BrokenRadiusSearchCriteria(RuntimeError("radius-sub-secret")),
            "Criteria radius attribute could not be inspected",
            "radius-sub-secret",
            id="broken_radius_subclass",
        ),
        pytest.param(
            lambda: _BrokenRadiusSearchCriteria(
                SavedSearchRadiusNotAuthorizedError("radius-sub-impersonated")
            ),
            "Criteria radius attribute could not be inspected",
            "radius-sub-impersonated",
            id="impersonating_radius_subclass",
        ),
        pytest.param(
            lambda: _RaisingClassDescriptor(RuntimeError("class-secret")),
            "Exact validated search criteria are required",
            "class-secret",
            id="raising_class_descriptor",
        ),
        pytest.param(
            lambda: _RaisingClassDescriptor(
                SavedSearchValidationError("class-val-impersonated")
            ),
            "Exact validated search criteria are required",
            "class-val-impersonated",
            id="impersonating_val_class_descriptor",
        ),
        pytest.param(
            lambda: _RaisingClassDescriptor(
                SavedSearchRadiusNotAuthorizedError("class-radius-impersonated")
            ),
            "Exact validated search criteria are required",
            "class-radius-impersonated",
            id="impersonating_radius_class_descriptor",
        ),
        pytest.param(
            lambda: _SpoofingSearchCriteriaClassDescriptor(
                RadiusFilter(PRIVATE_POINT, 5)
            ),
            "Exact validated search criteria are required",
            None,
            id="spoofing_search_criteria_class",
        ),
    ],
)
def test_validate_search_criteria_input_rejects_malformed_and_hostile_objects(
    factory: Callable[[], object],
    expected_message: str,
    forbidden_secret: str | None,
) -> None:
    bad = factory()
    if type(bad) is _BrokenRadiusSearchCriteria:
        assert issubclass(type(bad), SearchCriteria)
    with pytest.raises(SavedSearchValidationError) as exc:
        validate_search_criteria_input(bad)
    assert type(exc.value) is SavedSearchValidationError
    assert str(exc.value) == expected_message
    assert exc.value.__cause__ is None
    if forbidden_secret is not None:
        assert forbidden_secret not in str(exc.value)
        assert forbidden_secret not in repr(exc.value)


def test_validate_search_criteria_input_preserves_descriptor_cancellation() -> None:
    bad = _BrokenRadiusSearchCriteria(asyncio.CancelledError())
    assert issubclass(type(bad), SearchCriteria)
    with pytest.raises(asyncio.CancelledError):
        validate_search_criteria_input(bad)


# ---------------------------------------------------------------------------
# 3. Pre-ownership identity gate, stored records & owner collections (H2, H6)
# ---------------------------------------------------------------------------


def test_pre_ownership_identity_gate_ignores_corrupted_foreign_content() -> None:
    foreign = _mutate_fresh(
        _make_saved(1, owner_user_id=OTHER_OWNER_ID),
        criteria=SearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5)),
        name="  corrupted foreign name\n",
        alerts_enabled=cast(bool, "not-a-bool"),
    )
    assert validate_record_identity_and_owner(foreign, _sid(1)) == OTHER_OWNER_ID

    with pytest.raises(SavedSearchValidationError):
        validate_record_identity_and_owner(foreign, _sid(2))
    with pytest.raises(SavedSearchValidationError):
        validate_record_identity_and_owner(foreign, cast(SavedSearchId, _sid(1).value))


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: None, id="none"),
        pytest.param(lambda: object.__new__(SavedSearch), id="missing_slots"),
        pytest.param(
            lambda: _BypassSavedSearchSub(
                saved_search_id=_sid(1),
                owner_user_id=OWNER_ID,
                criteria=SavedSearchCriteria(),
                name=None,
                alerts_enabled=False,
                created_at=CREATED_AT,
                updated_at=CREATED_AT,
            ),
            id="subclass",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                _make_saved(1), saved_search_id=cast(SavedSearchId, "bad")
            ),
            id="bad_saved_search_id",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                _make_saved(1), owner_user_id=_UserIdSub(OWNER_ID.value)
            ),
            id="bad_owner_user_id",
        ),
    ],
)
def test_pre_ownership_identity_gate_rejects_malformed_records(
    factory: Callable[[], object],
) -> None:
    bad_rec = factory()
    with pytest.raises(SavedSearchValidationError):
        validate_record_identity_and_owner(bad_rec, _sid(1))


def test_validate_stored_record_accepts_valid_and_rejects_radius() -> None:
    active = _make_saved(1, name="Камера")
    opted_in = _make_saved(2, alerts_enabled=True)
    removed = _make_saved(3, removed_at=LATER_AT)
    assert validate_stored_record(active) is active
    assert validate_stored_record(opted_in) is opted_in
    assert validate_stored_record(removed) is removed

    radius_record = _mutate_fresh(
        _make_saved(4),
        criteria=SearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5)),
    )
    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as radius_exc:
        validate_stored_record(radius_record)
    _assert_no_private_coordinates(str(radius_exc.value), repr(radius_exc.value))


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: None, id="none"),
        pytest.param(lambda: object.__new__(SavedSearch), id="missing_slots"),
        pytest.param(
            lambda: _BypassSavedSearchSub(
                saved_search_id=_sid(5),
                owner_user_id=OWNER_ID,
                criteria=SavedSearchCriteria(),
                name=None,
                alerts_enabled=False,
                created_at=CREATED_AT,
                updated_at=CREATED_AT,
            ),
            id="subclass",
        ),
        pytest.param(
            lambda: _mutate_fresh(_make_saved(6), criteria=SearchCriteria()),
            id="plain_search_criteria",
        ),
        pytest.param(
            lambda: _mutate_fresh(_make_saved(7), name="  Камера  "),
            id="untrimmed_name",
        ),
        pytest.param(
            lambda: _mutate_fresh(_make_saved(8), name="Камера\n2"), id="newline_name"
        ),
        pytest.param(
            lambda: _mutate_fresh(_make_saved(9), alerts_enabled=1), id="int_alerts"
        ),
        pytest.param(
            lambda: _mutate_fresh(_make_saved(10), alerts_enabled=_Truthy()),
            id="truthy_alerts",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                _make_saved(11), created_at=datetime(2026, 12, 29, 12, 0)
            ),
            id="naive_created_at",
        ),
        pytest.param(_make_non_canonical_utc_record, id="non_canonical_utc_tzinfo"),
        pytest.param(
            lambda: _mutate_fresh(
                _make_saved(13), updated_at=CREATED_AT - timedelta(seconds=1)
            ),
            id="updated_before_created",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                _make_saved(14), removed_at=CREATED_AT - timedelta(seconds=1)
            ),
            id="removed_before_created",
        ),
        pytest.param(
            lambda: _mutate_fresh(
                _make_saved(15, alerts_enabled=True), removed_at=LATER_AT
            ),
            id="removed_with_alerts",
        ),
    ],
)
def test_validate_stored_record_rejects_malformed(
    factory: Callable[[], object],
) -> None:
    bad_rec = factory()
    with pytest.raises(SavedSearchValidationError):
        validate_stored_record(bad_rec)


def test_validate_stored_record_avoids_unguarded_third_tzinfo_callback() -> None:
    stateful_tz = _StatefulThirdCallTzInfo(RuntimeError("tz-third-secret"))
    tampered = _mutate_fresh(
        _make_saved(90),
        created_at=datetime(2026, 12, 29, 12, 0, tzinfo=stateful_tz),
    )
    with pytest.raises(SavedSearchValidationError) as exc:
        validate_stored_record(tampered)
    assert type(exc.value) is SavedSearchValidationError
    assert exc.value.__cause__ is None
    assert "tz-third-secret" not in str(exc.value)
    assert stateful_tz.calls <= 2


def test_validate_owner_records_accepts_empty_and_exact_ten() -> None:
    assert validate_owner_records(OWNER_ID, ()) == ()
    exact_ten = tuple(
        _make_saved(
            index,
            criteria=SavedSearchCriteria(keyword=KeywordFilter(f"предмет {index}")),
            alerts_enabled=(index % 2 == 0),
        )
        for index in range(1, 11)
    )
    assert validate_owner_records(OWNER_ID, exact_ten) == exact_ten


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: [_make_saved(1)], id="list_not_tuple"),
        pytest.param(lambda: _TupleSub((_make_saved(1),)), id="tuple_subclass"),
        pytest.param(
            lambda: tuple(
                _make_saved(
                    i,
                    criteria=SavedSearchCriteria(keyword=KeywordFilter(f"предмет {i}")),
                )
                for i in range(1, 12)
            ),
            id="eleven_records",
        ),
        pytest.param(
            lambda: (
                _make_saved(
                    20,
                    criteria=SavedSearchCriteria(
                        keyword=KeywordFilter("камера штатив")
                    ),
                ),
                _make_saved(
                    21,
                    criteria=SavedSearchCriteria(
                        keyword=KeywordFilter("штатив камера")
                    ),
                ),
            ),
            id="duplicate_canonical_key",
        ),
        pytest.param(
            lambda: (
                _make_saved(
                    30,
                    criteria=SavedSearchCriteria(keyword=KeywordFilter("товар один")),
                ),
                _make_saved(
                    30,
                    criteria=SavedSearchCriteria(keyword=KeywordFilter("товар два")),
                ),
            ),
            id="duplicate_saved_search_id",
        ),
        pytest.param(
            lambda: (_make_saved(40, owner_user_id=OTHER_OWNER_ID),), id="foreign_owner"
        ),
        pytest.param(
            lambda: (_make_saved(41, removed_at=LATER_AT),), id="removed_record"
        ),
        pytest.param(
            lambda: (_mutate_fresh(_make_saved(42), name="  пробел  "),),
            id="tampered_record",
        ),
    ],
)
def test_validate_owner_records_rejects_violations(
    factory: Callable[[], object],
) -> None:
    bad_collection = factory()
    with pytest.raises(SavedSearchValidationError):
        validate_owner_records(OWNER_ID, bad_collection)


def test_validate_owner_records_rejects_invalid_owner_id() -> None:
    with pytest.raises(SavedSearchValidationError):
        validate_owner_records(cast(UserId, OWNER_ID.value), ())


# ---------------------------------------------------------------------------
# 4. SavedSearchView & from_saved_search read-model contract (R2, R4, B4)
# ---------------------------------------------------------------------------


def test_saved_search_view_named_unnamed_unavailable_and_privacy_safe_repr() -> None:
    assert tuple(f.name for f in fields(SavedSearchView)) == (
        "saved_search_id",
        "owner_user_id",
        "criteria",
        "name",
        "display_title",
        "alerts_enabled",
        "validity",
        "city_label",
        "created_at",
        "updated_at",
    )

    named_record = _make_saved(
        1,
        criteria=SavedSearchCriteria(
            keyword=KeywordFilter("секретная камера"), city_id=CITY_A
        ),
        name="Мой поиск",
    )
    named_view = SavedSearchView.from_saved_search(
        named_record,
        validity=SavedSearchValidity.VALID,
        city_label="Железногорск, Курская область",
    )
    assert named_view.display_title == "Мой поиск"
    assert named_view.city_label == "Железногорск, Курская область"
    assert named_view.validity is SavedSearchValidity.VALID
    assert named_view.alerts_enabled is False
    assert not hasattr(named_view, "__dict__")

    for attr, replacement in (
        ("display_title", "Другое"),
        ("name", "Другое"),
        ("alerts_enabled", True),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(named_view, attr, replacement)

    serialized = repr(named_view)
    for private_fragment in (
        "Мой поиск",
        "секретная камера",
        "Железногорск",
        str(OWNER_ID.value),
        str(named_record.saved_search_id.value),
        PRIVATE_LAT,
        PRIVATE_LON,
    ):
        assert private_fragment not in serialized

    unfiltered_view = SavedSearchView.from_saved_search(
        _make_saved(2, criteria=SavedSearchCriteria()),
        validity=SavedSearchValidity.VALID,
        city_label=None,
    )
    assert unfiltered_view.display_title == "Все объявления"
    assert unfiltered_view.city_label is None

    long_record = _make_saved(
        3,
        criteria=SavedSearchCriteria(
            keyword=KeywordFilter("а" * 75),
            city_id=CITY_A,
            price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, Decimal("500.00")),
        ),
    )
    long_view = SavedSearchView.from_saved_search(
        long_record,
        validity=SavedSearchValidity.VALID,
        city_label="Железногорск, Курская область",
    )
    assert len(long_view.display_title) > 80
    assert "Железногорск, Курская область" in long_view.display_title

    city_record = _make_saved(4, criteria=SavedSearchCriteria(city_id=CITY_A))
    retired_view = SavedSearchView.from_saved_search(
        city_record,
        validity=SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE,
        city_label="Минск, Историческое название",
    )
    assert retired_view.display_title == "Минск, Историческое название (недоступен)"
    assert retired_view.city_label == "Минск, Историческое название"

    missing_city_view = SavedSearchView.from_saved_search(
        city_record,
        validity=SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE,
        city_label=None,
    )
    assert missing_city_view.display_title == "Недоступный город"
    assert missing_city_view.city_label is None


def test_saved_search_view_from_saved_search_rejects_removed_and_bad_validity() -> None:
    removed_record = _make_saved(1, removed_at=LATER_AT)
    with pytest.raises(SavedSearchValidationError):
        SavedSearchView.from_saved_search(
            removed_record, validity=SavedSearchValidity.VALID
        )

    valid_city_record = _make_saved(2, criteria=SavedSearchCriteria(city_id=CITY_A))
    for bad_validity in ("VALID", _FakeValidity.VALID, None):
        with pytest.raises(SavedSearchValidationError):
            SavedSearchView.from_saved_search(
                valid_city_record,
                validity=cast(SavedSearchValidity, bad_validity),
                city_label="Москва",
            )

    with pytest.raises(SavedSearchValidationError):
        SavedSearchView.from_saved_search(
            valid_city_record,
            validity=SavedSearchValidity.VALID,
            city_label=None,
        )


@pytest.mark.parametrize(
    "overrides_factory",
    [
        pytest.param(lambda: {"saved_search_id": _sid(10).value}, id="raw_sid"),
        pytest.param(
            lambda: {"owner_user_id": _UserIdSub(OWNER_ID.value)}, id="owner_sub"
        ),
        pytest.param(lambda: {"criteria": SearchCriteria()}, id="plain_criteria"),
        pytest.param(lambda: {"name": "  Москва  "}, id="untrimmed_name"),
        pytest.param(lambda: {"display_title": ""}, id="empty_title"),
        pytest.param(lambda: {"display_title": " Москва "}, id="untrimmed_title"),
        pytest.param(lambda: {"display_title": "Москва\n1"}, id="newline_title"),
        pytest.param(lambda: {"alerts_enabled": 1}, id="int_alerts"),
        pytest.param(lambda: {"validity": _FakeValidity.VALID}, id="fake_validity"),
        pytest.param(
            lambda: {"criteria": SavedSearchCriteria(), "city_label": "Москва"},
            id="non_city_with_label",
        ),
        pytest.param(
            lambda: {
                "criteria": SavedSearchCriteria(),
                "city_label": None,
                "validity": SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE,
            },
            id="non_city_invalidated",
        ),
        pytest.param(
            lambda: {"city_label": None, "validity": SavedSearchValidity.VALID},
            id="valid_city_without_label",
        ),
        pytest.param(lambda: {"city_label": " Москва "}, id="untrimmed_city_label"),
        pytest.param(
            lambda: {"created_at": datetime(2026, 12, 29, 12, 0)}, id="naive_created"
        ),
        pytest.param(
            lambda: {
                "created_at": datetime(
                    2026, 12, 29, 12, 0, tzinfo=_ChangingOffsetTzInfo()
                )
            },
            id="changing_offset_created",
        ),
        pytest.param(
            lambda: {"updated_at": CREATED_AT - timedelta(seconds=1)},
            id="updated_before_created",
        ),
    ],
)
def test_saved_search_view_rejects_inconsistent_fields(
    overrides_factory: Callable[[], dict[str, object]],
) -> None:
    overrides = overrides_factory()
    with pytest.raises(SavedSearchValidationError):
        _build_view(**overrides)


def test_saved_search_view_rejects_subclass() -> None:
    with pytest.raises(SavedSearchValidationError):
        _SavedSearchViewSub(
            saved_search_id=_sid(10),
            owner_user_id=OWNER_ID,
            criteria=SavedSearchCriteria(city_id=CITY_A),
            name=None,
            display_title="Москва",
            alerts_enabled=False,
            validity=SavedSearchValidity.VALID,
            city_label="Москва",
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
        )


# ---------------------------------------------------------------------------
# 5. H1 — Undeclared enum members on exact Enum types
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field_name", "enum_factory"),
    [
        pytest.param(
            "currency",
            lambda: _make_undeclared_enum(Currency),
            id="undeclared_currency",
        ),
        pytest.param(
            "currency",
            lambda: _make_uninitialized_enum(Currency),
            id="uninitialized_currency",
        ),
        pytest.param(
            "period_unit",
            lambda: _make_undeclared_enum(RentalPeriodUnit),
            id="undeclared_period_unit",
        ),
        pytest.param(
            "period_unit",
            lambda: _make_uninitialized_enum(RentalPeriodUnit),
            id="uninitialized_period_unit",
        ),
    ],
)
@pytest.mark.parametrize(
    "boundary",
    [
        "price_filter",
        "search_criteria_input",
        "saved_criteria",
        "stored_record",
        "owner_records",
        "view_from_saved_search",
        "view_constructor",
    ],
)
def test_undeclared_price_enum_members_rejected_across_boundaries(
    field_name: str, enum_factory: Callable[[], object], boundary: str
) -> None:
    bad_enum = enum_factory()
    bad_price = _mutate_fresh(_base_price(), **{field_name: bad_enum})
    bad_criteria = _mutate_fresh(SavedSearchCriteria(), price=bad_price)
    bad_record = _mutate_fresh(_make_saved(70), criteria=bad_criteria)
    invokers: dict[str, Callable[[], object]] = {
        "price_filter": lambda: validate_price_filter(bad_price),
        "search_criteria_input": lambda: validate_search_criteria_input(
            SearchCriteria(price=bad_price)
        ),
        "saved_criteria": lambda: validate_saved_criteria(bad_criteria),
        "stored_record": lambda: validate_stored_record(bad_record),
        "owner_records": lambda: validate_owner_records(OWNER_ID, (bad_record,)),
        "view_from_saved_search": lambda: SavedSearchView.from_saved_search(
            bad_record, validity=SavedSearchValidity.VALID
        ),
        "view_constructor": lambda: _build_view(criteria=bad_criteria, city_label=None),
    }

    with pytest.raises(SavedSearchValidationError) as exc:
        invokers[boundary]()
    assert type(exc.value) is SavedSearchValidationError


@pytest.mark.parametrize(
    "validity_factory",
    [
        pytest.param(
            lambda: _make_undeclared_enum(SavedSearchValidity),
            id="undeclared_validity",
        ),
        pytest.param(
            lambda: _make_uninitialized_enum(SavedSearchValidity),
            id="uninitialized_validity",
        ),
    ],
)
@pytest.mark.parametrize(
    "mode",
    [
        "direct_constructor",
        "from_saved_search_with_label",
        "from_saved_search_no_label",
    ],
)
def test_undeclared_validity_enum_member_rejected_in_view_and_conversion(
    validity_factory: Callable[[], SavedSearchValidity], mode: str
) -> None:
    undeclared = validity_factory()
    city_record = _make_saved(71, criteria=SavedSearchCriteria(city_id=CITY_A))
    invokers: dict[str, Callable[[], object]] = {
        "direct_constructor": lambda: _build_view(validity=undeclared),
        "from_saved_search_with_label": lambda: SavedSearchView.from_saved_search(
            city_record, validity=undeclared, city_label="Москва"
        ),
        "from_saved_search_no_label": lambda: SavedSearchView.from_saved_search(
            city_record, validity=undeclared, city_label=None
        ),
    }

    with pytest.raises(SavedSearchValidationError) as exc:
        invokers[mode]()
    assert type(exc.value) is SavedSearchValidationError


# ---------------------------------------------------------------------------
# 6. H2 — Uninitialized & malformed-int exact UUID values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("int_value", [0, (1 << 128) - 1], ids=["zero", "max_128bit"])
def test_valid_unsigned_128bit_uuid_boundaries_accepted(int_value: int) -> None:
    valid_uuid = UUID(int=int_value)
    sid = SavedSearchId(valid_uuid)
    uid = UserId(valid_uuid)
    cid = CityId(valid_uuid)
    assert validate_saved_search_id(sid) is sid
    assert validate_user_id(uid) is uid
    assert validate_city_id(cid) is cid


@pytest.mark.parametrize(
    "uuid_factory",
    [
        pytest.param(_make_uninitialized_uuid, id="uninitialized_uuid"),
        pytest.param(lambda: _make_malformed_int_uuid(-1), id="negative_int"),
        pytest.param(lambda: _make_malformed_int_uuid(1 << 128), id="overflow_128bit"),
        pytest.param(lambda: _make_malformed_int_uuid(True), id="bool_int"),
        pytest.param(lambda: _make_malformed_int_uuid("123"), id="str_int"),
        pytest.param(lambda: _make_malformed_int_uuid(_IntSub(1)), id="int_subclass"),
    ],
)
def test_malformed_exact_uuid_rejected_across_all_id_wrappers(
    uuid_factory: Callable[[], UUID],
) -> None:
    bad_sid = _mutate_fresh(_sid(50), value=uuid_factory())
    with pytest.raises(SavedSearchValidationError) as sid_exc:
        validate_saved_search_id(bad_sid)
    assert type(sid_exc.value) is SavedSearchValidationError

    bad_uid = _mutate_fresh(UserId(UUID(int=50)), value=uuid_factory())
    with pytest.raises(SavedSearchValidationError) as uid_exc:
        validate_user_id(bad_uid)
    assert type(uid_exc.value) is SavedSearchValidationError

    bad_cid = _mutate_fresh(CityId(UUID(int=50)), value=uuid_factory())
    with pytest.raises(SavedSearchValidationError) as cid_exc:
        validate_city_id(bad_cid)
    assert type(cid_exc.value) is SavedSearchValidationError


@pytest.mark.parametrize(
    "uuid_factory",
    [
        pytest.param(_make_uninitialized_uuid, id="uninitialized_uuid"),
        pytest.param(lambda: _make_malformed_int_uuid(-1), id="negative_int"),
        pytest.param(lambda: _make_malformed_int_uuid(1 << 128), id="overflow_128bit"),
    ],
)
def test_malformed_exact_uuid_rejected_downstream_in_identity_record_and_collection(
    uuid_factory: Callable[[], UUID],
) -> None:
    bad_sid = _mutate_fresh(_sid(80), value=uuid_factory())
    bad_uid = _mutate_fresh(UserId(UUID(int=80)), value=uuid_factory())
    bad_cid = _mutate_fresh(CityId(UUID(int=80)), value=uuid_factory())

    rec_bad_sid = _mutate_fresh(_make_saved(80), saved_search_id=bad_sid)
    rec_bad_owner = _mutate_fresh(_make_saved(80), owner_user_id=bad_uid)
    rec_bad_city = _mutate_fresh(
        _make_saved(80), criteria=_mutate_fresh(SavedSearchCriteria(), city_id=bad_cid)
    )

    for call in (
        lambda: validate_record_identity_and_owner(rec_bad_sid, _sid(80)),
        lambda: validate_record_identity_and_owner(rec_bad_owner, _sid(80)),
        lambda: validate_record_identity_and_owner(_make_saved(80), bad_sid),
        lambda: validate_stored_record(rec_bad_sid),
        lambda: validate_stored_record(rec_bad_owner),
        lambda: validate_stored_record(rec_bad_city),
        lambda: validate_owner_records(bad_uid, ()),
        lambda: validate_owner_records(OWNER_ID, (rec_bad_sid,)),
        lambda: validate_owner_records(OWNER_ID, (rec_bad_owner,)),
    ):
        with pytest.raises(SavedSearchValidationError) as exc:
            call()
        assert type(exc.value) is SavedSearchValidationError


# ---------------------------------------------------------------------------
# 7. H3 — Owner collection enforces ownership before inspecting foreign content
# ---------------------------------------------------------------------------


def test_validate_owner_records_rejects_foreign_radius_without_radius_error() -> None:
    foreign_radius = _mutate_fresh(
        _make_saved(60, owner_user_id=OTHER_OWNER_ID),
        criteria=SearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5)),
    )
    with pytest.raises(SavedSearchValidationError) as exc:
        validate_owner_records(OWNER_ID, (foreign_radius,))
    assert type(exc.value) is SavedSearchValidationError
    _assert_no_private_coordinates(str(exc.value), repr(exc.value))


def _build_uninspected_owner_record_case(
    case: str,
) -> tuple[
    tuple[SavedSearch, ...],
    _RaisingOffsetTzInfo | _BrokenRadiusObject,
    str | None,
]:
    if case == "foreign_raising_tz":
        tz = _RaisingOffsetTzInfo(RuntimeError("foreign-tz-secret"))
        rec = _mutate_fresh(
            _make_saved(61, owner_user_id=OTHER_OWNER_ID),
            created_at=datetime(2026, 12, 29, 12, 0, tzinfo=tz),
        )
        return (rec,), tz, "foreign-tz-secret"
    if case == "foreign_cancel_tz":
        tz = _RaisingOffsetTzInfo(asyncio.CancelledError())
        rec = _mutate_fresh(
            _make_saved(62, owner_user_id=OTHER_OWNER_ID),
            created_at=datetime(2026, 12, 29, 12, 0, tzinfo=tz),
        )
        return (rec,), tz, None
    if case == "foreign_broken_radius":
        broken = _BrokenRadiusObject(RuntimeError("foreign-radius-secret"))
        rec = _mutate_fresh(
            _make_saved(63, owner_user_id=OTHER_OWNER_ID), criteria=broken
        )
        return (rec,), broken, "foreign-radius-secret"
    if case == "valid_owned_then_foreign_tz":
        tz = _RaisingOffsetTzInfo(RuntimeError("second-foreign-tz-secret"))
        rec = _mutate_fresh(
            _make_saved(69, owner_user_id=OTHER_OWNER_ID),
            created_at=datetime(2026, 12, 29, 12, 0, tzinfo=tz),
        )
        owned = _make_saved(68, owner_user_id=OWNER_ID)
        return (owned, rec), tz, "second-foreign-tz-secret"
    if case == "malformed_owner_tz":
        tz = _RaisingOffsetTzInfo(RuntimeError("bad-owner-tz"))
        rec = _mutate_fresh(
            _make_saved(64),
            owner_user_id=_UserIdSub(OWNER_ID.value),
            created_at=datetime(2026, 12, 29, 12, 0, tzinfo=tz),
        )
        return (rec,), tz, "bad-owner-tz"
    tz = _RaisingOffsetTzInfo(RuntimeError("bad-sid-tz"))
    rec = _mutate_fresh(
        _make_saved(65),
        saved_search_id=_make_bypass_saved_search_id(),
        created_at=datetime(2026, 12, 29, 12, 0, tzinfo=tz),
    )
    return (rec,), tz, "bad-sid-tz"


@pytest.mark.parametrize(
    "case",
    [
        "foreign_raising_tz",
        "foreign_cancel_tz",
        "foreign_broken_radius",
        "valid_owned_then_foreign_tz",
        "malformed_owner_tz",
        "malformed_sid_tz",
    ],
)
def test_validate_owner_records_rejects_foreign_content_before_inspection(
    case: str,
) -> None:
    records, probe, forbidden_secret = _build_uninspected_owner_record_case(case)
    with pytest.raises(SavedSearchValidationError) as exc:
        validate_owner_records(OWNER_ID, records)
    assert type(exc.value) is SavedSearchValidationError
    if forbidden_secret is not None:
        assert forbidden_secret not in str(exc.value)
    assert probe.calls == 0


@pytest.mark.parametrize("case", ["owned_cancel_tz", "owned_cancel_radius"])
def test_validate_owner_records_preserves_cancellation_on_owned_records(
    case: str,
) -> None:
    if case == "owned_cancel_tz":
        owned_tz = _RaisingOffsetTzInfo(asyncio.CancelledError())
        record = _mutate_fresh(
            _make_saved(66, owner_user_id=OWNER_ID),
            created_at=datetime(2026, 12, 29, 12, 0, tzinfo=owned_tz),
        )
        with pytest.raises(asyncio.CancelledError):
            validate_owner_records(OWNER_ID, (record,))
        assert owned_tz.calls == 1
        return

    owned_broken = _BrokenRadiusObject(asyncio.CancelledError())
    record = _mutate_fresh(
        _make_saved(67, owner_user_id=OWNER_ID),
        criteria=owned_broken,
    )
    with pytest.raises(asyncio.CancelledError):
        validate_owner_records(OWNER_ID, (record,))
    assert owned_broken.calls == 1


# ---------------------------------------------------------------------------
# 8. Negative recomposed-token matching regression (B2 discrimination)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_input", "matching_title", "recomposed_title"),
    [
        pytest.param(
            "ё\u0306x",
            "объявление ё\u0306x",
            "объявление \u04d7x",
            id="io_breve_vs_recomposed_ie_breve",
        ),
        pytest.param(
            "ё\u0300x",
            "объявление ё\u0300x",
            "объявление \u0450x",
            id="io_grave_vs_recomposed_ie_grave",
        ),
        pytest.param(
            "ё\u0308ж",
            "объявление ё\u0308ж",
            "объявление еж",
            id="io_diaeresis_vs_collapsed_ie",
        ),
    ],
)
def test_non_idempotent_keyword_does_not_match_recomposed_character(
    raw_input: str, matching_title: str, recomposed_title: str
) -> None:
    kw = validate_keyword_filter(KeywordFilter(raw_input))
    criteria = SearchCriteria(keyword=kw)
    assert criteria.matches_keyword(
        title=matching_title, description="Подробный отзыв про пункт"
    )
    assert not criteria.matches_keyword(
        title=recomposed_title, description="Подробный отзыв про пункт"
    )
