"""Application service for authorized non-coordinate saved-search creation."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from types import TracebackType
from typing import NoReturn

from marketplace.discovery.application.saved_search_boundary_checks import (
    validate_access_decision,
    validate_active_cities,
    validate_city_disambiguation,
    validate_city_lookup_response,
    validate_identity_lookup_response,
    validate_required_legal_versions,
    validate_trusted_actor,
)
from marketplace.discovery.application.saved_search_ports import (
    ConcurrentSavedSearchUpdateError,
    SavedSearchAccessDeniedError,
    SavedSearchLegalRecordsRequiredError,
    SavedSearchUnitOfWork,
    SavedSearchUnitOfWorkFactory,
    SavedSearchView,
    raise_sanitized,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_owner_records,
    validate_saved_search_id,
    validate_search_criteria_input,
    validate_stored_record,
    validate_utc_timestamp,
)
from marketplace.discovery.domain.criteria import SearchCriteria
from marketplace.discovery.domain.location import (
    CityId,
    CityStatus,
    InactiveCityError,
    UnknownCityError,
)
from marketplace.discovery.domain.saved_search import (
    DuplicateSavedSearchError,
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchQuotaExceededError,
    SavedSearchRadiusNotAuthorizedError,
    SavedSearchValidationError,
    SavedSearchValidity,
    check_owner_creation_invariants,
    normalize_saved_search_name,
)
from marketplace.identity.application.ports import UnregisteredUserError
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.user import RegistrationState
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId

type SavedSearchExit = Callable[
    [type[BaseException] | None, BaseException | None, TracebackType | None],
    Awaitable[None],
]
_ACTIVE_UOW_ATTRS = (
    "identity_lookup",
    "access_policy",
    "city_catalog",
    "saved_searches",
    "commit",
    "rollback",
)


def _require_callable[T](value: T, label: str) -> T:
    if not callable(value):
        raise SavedSearchValidationError(f"{label} must be callable")
    return value


def _validate_pre_uow_legal_versions(value: object) -> RequiredLegalVersions:
    try:
        return validate_required_legal_versions(value)
    except SavedSearchValidationError as exc:
        raise_sanitized(SavedSearchValidationError(str(exc)))


def _validate_pre_uow_actor(actor: object) -> TrustedTelegramIdentity:
    try:
        return validate_trusted_actor(actor)
    except SavedSearchValidationError as exc:
        raise_sanitized(SavedSearchValidationError(str(exc)))


def _verify_active_uow(candidate: object) -> None:
    try:
        for attr in _ACTIVE_UOW_ATTRS:
            getattr(candidate, attr)
    except Exception:
        raise_sanitized()


def _validate_candidate_inputs(
    criteria: object, name: object
) -> tuple[SavedSearchCriteria, str | None]:
    try:
        saved_criteria = validate_search_criteria_input(criteria)
    except SavedSearchRadiusNotAuthorizedError:
        raise_sanitized(
            SavedSearchRadiusNotAuthorizedError(
                "Saving radius search coordinates is not authorized"
            )
        )
    except SavedSearchValidationError as exc:
        raise_sanitized(SavedSearchValidationError(str(exc)))
    if name is not None and type(name) is not str:
        raise_sanitized(
            SavedSearchValidationError("Saved search name must be an exact string")
        )
    try:
        normalized_name = normalize_saved_search_name(name)
    except SavedSearchValidationError as exc:
        raise_sanitized(SavedSearchValidationError(str(exc)))
    return saved_criteria, normalized_name


async def _resolve_active_city_label(
    uow: SavedSearchUnitOfWork, city_id: CityId | None
) -> str | None:
    if city_id is None:
        return None
    try:
        raw_city = await uow.city_catalog.get_by_id(city_id)
        city_entry = validate_city_lookup_response(city_id, raw_city)
        raw_active = await uow.city_catalog.list_active()
        active_cities = validate_active_cities(raw_active)
    except Exception:
        raise_sanitized()
    if city_entry is None:
        if any(item.city_id.value == city_id.value for item in active_cities):
            raise_sanitized()
        raise_sanitized(UnknownCityError("City is missing from the catalog"))
    try:
        disambiguation = validate_city_disambiguation(city_entry, active_cities)
    except Exception:
        raise_sanitized()
    if city_entry.status is not CityStatus.ACTIVE:
        raise_sanitized(InactiveCityError("City is unavailable for selection"))
    return city_entry.disambiguated_label(
        duplicate_name=disambiguation.has_other_active_homonym
    )


def _raise_sanitized_write_error(error: Exception) -> NoReturn:
    if isinstance(error, DuplicateSavedSearchError):
        raise_sanitized(
            DuplicateSavedSearchError("An equivalent saved search already exists")
        )
    if isinstance(error, SavedSearchQuotaExceededError):
        raise_sanitized(
            SavedSearchQuotaExceededError(
                "Maximum number of active saved searches reached"
            )
        )
    if isinstance(error, ConcurrentSavedSearchUpdateError):
        raise_sanitized(
            ConcurrentSavedSearchUpdateError(
                "Saved search creation conflicted with a concurrent update"
            )
        )
    raise_sanitized()


async def enter_saved_search_uow(
    factory: SavedSearchUnitOfWorkFactory,
) -> tuple[SavedSearchExit, SavedSearchUnitOfWork]:
    """Acquire the context and retain its validated exit callable before entry."""
    try:
        uow = factory()
        enter = uow.__aenter__
        exit_uow = uow.__aexit__
        if not callable(enter) or not callable(exit_uow):
            raise_sanitized()
        entered = await enter()
    except Exception:
        raise_sanitized()
    return exit_uow, entered


async def registered_owner(
    uow: SavedSearchUnitOfWork,
    actor: TrustedTelegramIdentity,
    required_versions: RequiredLegalVersions,
) -> UserId:
    try:
        raw_user = await uow.identity_lookup.get_by_telegram_user_id(
            actor.telegram_user_id
        )
        outcome = validate_identity_lookup_response(actor, raw_user, required_versions)
    except Exception:
        raise_sanitized()
    if outcome.state is RegistrationState.UNREGISTERED:
        raise_sanitized(UnregisteredUserError("Actor is not registered"))
    if outcome.state is RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS:
        raise_sanitized(
            SavedSearchLegalRecordsRequiredError(
                "Current required legal records are required"
            )
        )
    owner_user_id = outcome.user_id
    if owner_user_id is None:
        raise_sanitized()
    return owner_user_id


class SavedSearchService:
    """Coordinate authorized, atomic non-coordinate saved-search creation."""

    def __init__(
        self,
        uow_factory: SavedSearchUnitOfWorkFactory,
        *,
        required_legal_versions: RequiredLegalVersions,
        clock: Callable[[], datetime],
        id_generator: Callable[[], SavedSearchId],
    ) -> None:
        self._uow_factory = _require_callable(uow_factory, "Unit of work factory")
        self._required_legal_versions = _validate_pre_uow_legal_versions(
            required_legal_versions
        )
        self._clock = _require_callable(clock, "Clock")
        self._id_generator = _require_callable(id_generator, "ID generator")

    async def create_saved_search(
        self,
        *,
        actor: TrustedTelegramIdentity,
        criteria: SearchCriteria,
        name: str | None = None,
    ) -> SavedSearchView:
        """Create a non-coordinate saved search inside an atomic unit of work."""
        valid_actor = _validate_pre_uow_actor(actor)
        required_versions = _validate_pre_uow_legal_versions(
            self._required_legal_versions
        )
        exit_uow, active_uow = await enter_saved_search_uow(self._uow_factory)
        try:
            _verify_active_uow(active_uow)
            owner_user_id = await self._authorize_actor(
                active_uow, valid_actor, required_versions
            )
            saved_criteria, normalized_name = _validate_candidate_inputs(criteria, name)
            city_label = await _resolve_active_city_label(
                active_uow, saved_criteria.city_id
            )
            candidate = self._build_candidate(
                owner_user_id=owner_user_id,
                criteria=saved_criteria,
                name=normalized_name,
            )
            view = await self._persist_candidate(
                active_uow,
                owner_user_id=owner_user_id,
                candidate=candidate,
                city_label=city_label,
            )
        except BaseException as primary:
            try:
                await exit_uow(type(primary), primary, primary.__traceback__)
            except Exception:
                # Preserve the original sanitized application error or cancellation
                # without leaking raw cleanup exceptions.
                pass
            except BaseException:
                # Cleanup cancellation supersedes an ordinary error, while an
                # already-active cancellation retains its original identity.
                if isinstance(primary, Exception):
                    raise
            raise
        try:
            await exit_uow(None, None, None)
        except Exception:
            raise_sanitized()
        return view

    async def _authorize_actor(
        self,
        uow: SavedSearchUnitOfWork,
        actor: TrustedTelegramIdentity,
        required_versions: RequiredLegalVersions,
    ) -> UserId:
        owner_user_id = await registered_owner(uow, actor, required_versions)
        try:
            raw_allowed = await uow.access_policy.can_create_saved_search(owner_user_id)
            allowed = validate_access_decision(raw_allowed)
        except Exception:
            raise_sanitized()
        if not allowed:
            raise_sanitized(
                SavedSearchAccessDeniedError("Saved search creation is denied")
            )
        return owner_user_id

    def _build_candidate(
        self,
        *,
        owner_user_id: UserId,
        criteria: SavedSearchCriteria,
        name: str | None,
    ) -> SavedSearch:
        try:
            saved_search_id = validate_saved_search_id(self._id_generator())
            created_at = validate_utc_timestamp(self._clock(), "Created timestamp")
            candidate = SavedSearch.create(
                saved_search_id=saved_search_id,
                owner_user_id=owner_user_id,
                criteria=criteria,
                created_at=created_at,
                name=name,
            )
            return validate_stored_record(candidate)
        except Exception:
            raise_sanitized()

    async def _persist_candidate(
        self,
        uow: SavedSearchUnitOfWork,
        *,
        owner_user_id: UserId,
        candidate: SavedSearch,
        city_label: str | None,
    ) -> SavedSearchView:
        try:
            raw_records = await uow.saved_searches.list_active_by_owner(owner_user_id)
            active_records = validate_owner_records(owner_user_id, raw_records)
        except Exception:
            raise_sanitized()
        try:
            check_owner_creation_invariants(owner_user_id, active_records, candidate)
        except Exception as exc:
            _raise_sanitized_write_error(exc)
        try:
            add_ack: object = await uow.saved_searches.add(candidate)
        except Exception as exc:
            _raise_sanitized_write_error(exc)
        if add_ack is not None:
            raise_sanitized()
        try:
            view = SavedSearchView.from_saved_search(
                candidate,
                validity=SavedSearchValidity.VALID,
                city_label=city_label,
            )
        except Exception:
            raise_sanitized()
        try:
            commit_ack: object = await uow.commit()
        except Exception as exc:
            _raise_sanitized_write_error(exc)
        if commit_ack is not None:
            raise_sanitized()
        return view
