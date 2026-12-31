"""In-memory discovery and transactional saved-search test support.

Single-event-loop transactional helpers verify application orchestration,
snapshot isolation, and commit-time conflict semantics; they do not establish
PostgreSQL concurrency or durability guarantees.
"""

from collections.abc import Awaitable, Callable
from enum import Enum
from types import TracebackType

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.discovery.application.saved_search_boundary_checks import (
    validate_identity_lookup_response,
)
from marketplace.discovery.application.saved_search_ports import (
    ConcurrentSavedSearchUpdateError,
    SavedSearchAccessPolicy,
    SavedSearchCityNames,
    SavedSearchRepository,
    SavedSearchUnitOfWork,
)
from marketplace.discovery.domain.location import CityCatalogEntry, CityId, CityStatus
from marketplace.discovery.domain.saved_search import (
    SavedSearch,
    SavedSearchId,
    check_owner_creation_invariants,
)
from marketplace.identity.application.ports import IdentityLookup
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.user import RegisteredUser, RegistrationState
from marketplace.identity.domain.values import TelegramUserId, UserId


class InMemoryCityCatalog:
    def __init__(self, entries: tuple[CityCatalogEntry, ...]) -> None:
        self._entries = {entry.city_id: entry for entry in entries}

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        return self._entries.get(city_id)

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        return tuple(
            entry
            for entry in self._entries.values()
            if entry.status is CityStatus.ACTIVE
            and (country_code is None or entry.country_code == country_code)
            and (query is None or query.casefold() in entry.name_ru.casefold())
        )


class _TxState(Enum):
    INACTIVE = "INACTIVE"
    ACTIVE = "ACTIVE"
    COMMITTED = "COMMITTED"
    ROLLED_BACK = "ROLLED_BACK"
    AMBIGUOUS = "AMBIGUOUS"


class InMemorySavedSearchStore:
    """Shared committed state across independent in-memory saved-search UoWs."""

    def __init__(
        self,
        *,
        users: dict[TelegramUserId, RegisteredUser] | None = None,
        access_by_user: dict[UserId, bool] | None = None,
        read_access_by_user: dict[UserId, bool] | None = None,
        cities: dict[CityId, CityCatalogEntry] | None = None,
        saved_searches: dict[SavedSearchId, SavedSearch] | None = None,
        required_legal_versions: RequiredLegalVersions | None = None,
    ) -> None:
        self.users: dict[TelegramUserId, RegisteredUser] = (
            dict(users) if users is not None else {}
        )
        self.access_by_user: dict[UserId, bool] = (
            dict(access_by_user) if access_by_user is not None else {}
        )
        self.read_access_by_user = dict(read_access_by_user or {})
        self.cities: dict[CityId, CityCatalogEntry] = (
            dict(cities) if cities is not None else {}
        )
        self.saved_searches: dict[SavedSearchId, SavedSearch] = (
            dict(saved_searches) if saved_searches is not None else {}
        )
        self.required_legal_versions = required_legal_versions


class _TxIdentityLookup(IdentityLookup):
    def __init__(self, uow: InMemorySavedSearchUnitOfWork) -> None:
        self._uow = uow

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId, /
    ) -> RegisteredUser | None:
        self._uow._require_active()
        user = self._uow._users_snapshot.get(telegram_user_id)
        self._uow._observed_users.setdefault(telegram_user_id, user)
        return user


class _TxAccessPolicy(SavedSearchAccessPolicy):
    def __init__(self, uow: InMemorySavedSearchUnitOfWork) -> None:
        self._uow = uow

    async def can_create_saved_search(self, user_id: UserId) -> bool:
        self._uow._require_active()
        decision = self._uow._access_snapshot.get(user_id, False)
        self._uow._observed_access.setdefault(user_id, decision)
        return decision

    async def can_read_saved_searches(self, user_id: UserId) -> bool:
        self._uow._require_active()
        return self._uow._read_access_snapshot.get(user_id, False)


class _TxCityCatalog(CityCatalogPort, SavedSearchCityNames):
    def __init__(self, uow: InMemorySavedSearchUnitOfWork) -> None:
        self._uow = uow

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        self._uow._require_active()
        entry = self._uow._cities_snapshot.get(city_id)
        self._uow._observed_cities.setdefault(city_id, entry)
        return entry

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        self._uow._require_active()
        return tuple(
            entry
            for entry in self._uow._cities_snapshot.values()
            if entry.status is CityStatus.ACTIVE
            and (country_code is None or entry.country_code == country_code)
            and (query is None or query.casefold() in entry.name_ru.casefold())
        )

    async def list_by_exact_name(self, name_ru: str) -> tuple[CityCatalogEntry, ...]:
        self._uow._require_active()
        return tuple(
            entry
            for entry in self._uow._cities_snapshot.values()
            if entry.name_ru == name_ru
        )


class _TxSavedSearchRepository(SavedSearchRepository):
    def __init__(self, uow: InMemorySavedSearchUnitOfWork) -> None:
        self._uow = uow

    async def list_active_by_owner(
        self, owner_user_id: UserId
    ) -> tuple[SavedSearch, ...]:
        self._uow._require_active()
        merged = self._uow._saved_searches_snapshot | self._uow._staged
        return tuple(
            record
            for record in merged.values()
            if record.owner_user_id == owner_user_id and not record.is_removed
        )

    async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch | None:
        self._uow._require_active()
        return self._uow._saved_searches_snapshot.get(saved_search_id)

    async def add(self, saved_search: SavedSearch) -> None:
        self._uow._require_active()
        if self._uow._before_add is not None:
            await self._uow._before_add()
        if self._uow._fail_on_add is not None:
            raise self._uow._fail_on_add
        sid = saved_search.saved_search_id
        if sid in self._uow._saved_searches_snapshot or sid in self._uow._staged:
            raise ConcurrentSavedSearchUpdateError("Saved search ID is already in use")
        self._uow._staged[sid] = saved_search


class InMemorySavedSearchUnitOfWork(SavedSearchUnitOfWork):
    """Per-operation async UoW over InMemorySavedSearchStore with atomic commit."""

    def __init__(
        self,
        store: InMemorySavedSearchStore,
        *,
        before_add: Callable[[], Awaitable[None]] | None = None,
        before_commit: Callable[[], Awaitable[None]] | None = None,
        fail_on_enter: BaseException | None = None,
        fail_on_add: BaseException | None = None,
        fail_on_commit: BaseException | None = None,
        ambiguous_commit_error: BaseException | None = None,
        ambiguous_commit_persists: bool = False,
        fail_on_rollback: BaseException | None = None,
        fail_on_exit: BaseException | None = None,
    ) -> None:
        self._store = store
        self._before_add = before_add
        self._before_commit = before_commit
        self._fail_on_enter = fail_on_enter
        self._fail_on_add = fail_on_add
        self._fail_on_commit = fail_on_commit
        self._ambiguous_commit_error = ambiguous_commit_error
        self._ambiguous_commit_persists = ambiguous_commit_persists
        self._fail_on_rollback = fail_on_rollback
        self._fail_on_exit = fail_on_exit
        self.commits = 0
        self.rollbacks = 0
        self.active = False
        self.partial_init_cleaned = False
        self._state = _TxState.INACTIVE
        self._users_snapshot: dict[TelegramUserId, RegisteredUser] = {}
        self._read_access_snapshot: dict[UserId, bool] = {}
        self._access_snapshot: dict[UserId, bool] = {}
        self._cities_snapshot: dict[CityId, CityCatalogEntry] = {}
        self._saved_searches_snapshot: dict[SavedSearchId, SavedSearch] = {}
        self._required_legal_versions_snapshot: RequiredLegalVersions | None = None
        self._observed_users: dict[TelegramUserId, RegisteredUser | None] = {}
        self._observed_access: dict[UserId, bool] = {}
        self._observed_cities: dict[CityId, CityCatalogEntry | None] = {}
        self._staged: dict[SavedSearchId, SavedSearch] = {}
        self._identity_lookup = _TxIdentityLookup(self)
        self._access_policy = _TxAccessPolicy(self)
        self._city_catalog = _TxCityCatalog(self)
        self._saved_searches = _TxSavedSearchRepository(self)

    @property
    def identity_lookup(self) -> IdentityLookup:
        return self._identity_lookup

    @property
    def access_policy(self) -> SavedSearchAccessPolicy:
        return self._access_policy

    @property
    def city_catalog(self) -> CityCatalogPort:
        return self._city_catalog

    @property
    def city_names(self) -> SavedSearchCityNames:
        self._require_active()
        return self._city_catalog

    @property
    def required_legal_versions(self) -> RequiredLegalVersions:
        self._require_active()
        if self._required_legal_versions_snapshot is None:
            raise RuntimeError("Required legal versions are unavailable")
        return self._required_legal_versions_snapshot

    @property
    def saved_searches(self) -> SavedSearchRepository:
        return self._saved_searches

    async def __aenter__(self) -> InMemorySavedSearchUnitOfWork:
        if self.active:
            raise RuntimeError("Saved search unit of work is already active")
        self._users_snapshot = dict(self._store.users)
        self._read_access_snapshot = dict(self._store.read_access_by_user)
        self._access_snapshot = dict(self._store.access_by_user)
        self._cities_snapshot = dict(self._store.cities)
        self._saved_searches_snapshot = dict(self._store.saved_searches)
        self._required_legal_versions_snapshot = self._store.required_legal_versions
        self._clear_buffers()
        if self._fail_on_enter is not None:
            self._clear_snapshots()
            self.active = False
            self._state = _TxState.INACTIVE
            self.partial_init_cleaned = True
            raise self._fail_on_enter
        self.active = True
        self._state = _TxState.ACTIVE
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            if self.active and self._state is _TxState.ACTIVE:
                await self.rollback()
        finally:
            self._clear_buffers()
            self._clear_snapshots()
            self.active = False
        if self._fail_on_exit is not None:
            raise self._fail_on_exit

    async def commit(self) -> None:
        self._require_active()
        if self._state is not _TxState.ACTIVE:
            raise RuntimeError("Saved search unit of work is not uncommitted")
        if self._before_commit is not None:
            await self._before_commit()
        if self._fail_on_commit is not None:
            raise self._fail_on_commit
        if self._ambiguous_commit_error is not None:
            if self._ambiguous_commit_persists:
                self._validate_and_merge_staged()
            self._clear_buffers()
            self._state = _TxState.AMBIGUOUS
            raise self._ambiguous_commit_error
        self._validate_and_merge_staged()
        self._clear_buffers()
        self._state = _TxState.COMMITTED
        self.commits += 1

    async def rollback(self) -> None:
        self._require_active()
        if self._state is not _TxState.ACTIVE:
            return
        self._clear_buffers()
        self._state = _TxState.ROLLED_BACK
        self.rollbacks += 1
        if self._fail_on_rollback is not None:
            raise self._fail_on_rollback

    def _require_active(self) -> None:
        if not self.active:
            raise RuntimeError("Saved search unit of work must be active")

    def _clear_buffers(self) -> None:
        self._observed_users.clear()
        self._observed_access.clear()
        self._observed_cities.clear()
        self._staged.clear()

    def _clear_snapshots(self) -> None:
        self._users_snapshot.clear()
        self._read_access_snapshot.clear()
        self._access_snapshot.clear()
        self._cities_snapshot.clear()
        self._saved_searches_snapshot.clear()
        self._required_legal_versions_snapshot = None

    def _validate_and_merge_staged(self) -> None:
        self._recheck_staged_owner_authorization()
        self._recheck_observed_users()
        self._recheck_observed_access()
        self._recheck_selected_cities()
        self._recheck_saved_search_invariants()
        self._store.saved_searches.update(self._staged)

    def _recheck_staged_owner_authorization(self) -> None:
        if not self._staged:
            return
        required_versions = self._store.required_legal_versions
        if (
            required_versions is None
            or required_versions != self._required_legal_versions_snapshot
        ):
            raise ConcurrentSavedSearchUpdateError(
                "Authoritative legal versions are missing or changed before commit"
            )
        observed_by_owner = {
            observed.user_id: (telegram_user_id, observed)
            for telegram_user_id, observed in self._observed_users.items()
            if observed is not None
        }
        for owner_user_id in {rec.owner_user_id for rec in self._staged.values()}:
            self._recheck_staged_owner(
                owner_user_id, observed_by_owner, required_versions
            )

    def _recheck_staged_owner(
        self,
        owner_user_id: UserId,
        observed_by_owner: dict[UserId, tuple[TelegramUserId, RegisteredUser]],
        required_versions: RequiredLegalVersions,
    ) -> None:
        binding = observed_by_owner.get(owner_user_id)
        if binding is None:
            raise ConcurrentSavedSearchUpdateError(
                "Authoritative owner identity was not observed before commit"
            )
        telegram_user_id, observed = binding
        current = self._store.users.get(telegram_user_id)
        if current is None or not self._user_binding_and_legal_match(
            telegram_user_id, observed, current
        ):
            raise ConcurrentSavedSearchUpdateError(
                "Actor identity or legal state changed before commit"
            )
        outcome = validate_identity_lookup_response(
            current.telegram_identity, current, required_versions
        )
        if outcome.state is not RegistrationState.REGISTERED_CURRENT:
            raise ConcurrentSavedSearchUpdateError(
                "Actor legal eligibility is not current before commit"
            )
        if (
            self._observed_access.get(owner_user_id) is not True
            or self._store.access_by_user.get(owner_user_id, False) is not True
        ):
            raise ConcurrentSavedSearchUpdateError(
                "Affirmative feature access is required before commit"
            )

    def _recheck_observed_users(self) -> None:
        required_versions = self._store.required_legal_versions
        for telegram_user_id, observed in self._observed_users.items():
            current = self._store.users.get(telegram_user_id)
            if observed is None:
                if current is not None:
                    raise ConcurrentSavedSearchUpdateError(
                        "Actor registration changed before commit"
                    )
                continue
            if not self._user_binding_and_legal_match(
                telegram_user_id, observed, current
            ):
                raise ConcurrentSavedSearchUpdateError(
                    "Actor identity or legal state changed before commit"
                )
            if required_versions is not None and current is not None:
                outcome = validate_identity_lookup_response(
                    current.telegram_identity, current, required_versions
                )
                if outcome.state is not RegistrationState.REGISTERED_CURRENT:
                    raise ConcurrentSavedSearchUpdateError(
                        "Actor legal eligibility changed before commit"
                    )

    @staticmethod
    def _user_binding_and_legal_match(
        telegram_user_id: TelegramUserId,
        observed: RegisteredUser,
        current: RegisteredUser | None,
    ) -> bool:
        if current is None:
            return False
        return (
            current.user_id == observed.user_id
            and current.telegram_identity.telegram_user_id == telegram_user_id
            and current.terms_acceptance == observed.terms_acceptance
            and current.privacy_notice_acknowledgment
            == observed.privacy_notice_acknowledgment
        )

    def _recheck_observed_access(self) -> None:
        for user_id, observed_allowed in self._observed_access.items():
            if self._store.access_by_user.get(user_id, False) is not observed_allowed:
                raise ConcurrentSavedSearchUpdateError(
                    "Feature access changed before commit"
                )

    def _recheck_selected_cities(self) -> None:
        staged_city_ids: set[CityId] = set()
        for record in self._staged.values():
            city_id = record.criteria.city_id
            if city_id is not None:
                staged_city_ids.add(city_id)
        for city_id in set(self._observed_cities) | staged_city_ids:
            current = self._store.cities.get(city_id)
            if (
                city_id in self._observed_cities
                and current != self._observed_cities[city_id]
            ):
                raise ConcurrentSavedSearchUpdateError(
                    "City catalog entry changed before commit"
                )
            if city_id in staged_city_ids and (
                current is None or current.status is not CityStatus.ACTIVE
            ):
                raise ConcurrentSavedSearchUpdateError(
                    "Selected city is no longer active"
                )

    def _recheck_saved_search_invariants(self) -> None:
        pending_by_owner: dict[UserId, list[SavedSearch]] = {}
        for candidate in self._staged.values():
            if candidate.saved_search_id in self._store.saved_searches:
                raise ConcurrentSavedSearchUpdateError(
                    "Saved search ID is already in use"
                )
            owner = candidate.owner_user_id
            current_active = [
                record
                for record in self._store.saved_searches.values()
                if record.owner_user_id == owner and not record.is_removed
            ]
            current_active.extend(pending_by_owner.get(owner, ()))
            check_owner_creation_invariants(owner, current_active, candidate)
            pending_by_owner.setdefault(owner, []).append(candidate)
