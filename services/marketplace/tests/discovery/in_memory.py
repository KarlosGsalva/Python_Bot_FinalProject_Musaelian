"""In-memory discovery and transactional saved-search test support.

Single-event-loop transactional helpers verify application orchestration,
snapshot isolation, and commit-time conflict semantics; they do not establish
PostgreSQL concurrency or durability guarantees.
"""

from collections.abc import Awaitable, Callable, Mapping
from enum import Enum
from types import TracebackType
from typing import Protocol

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.discovery.application.saved_search_boundary_checks import (
    validate_identity_lookup_response,
)
from marketplace.discovery.application.saved_search_ports import (
    ConcurrentSavedSearchUpdateError,
    SavedSearchAccessPolicy,
    SavedSearchCityNames,
    SavedSearchRemovalCommitAck,
    SavedSearchRemovalStageAck,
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
        removal_access_by_user: dict[UserId, bool] | None = None,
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
        self.removal_access_by_user = dict(removal_access_by_user or {})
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


class _RemovalSnapshotSource(Protocol):
    @property
    def required_legal_versions(self) -> RequiredLegalVersions | None: ...

    @property
    def users(self) -> Mapping[TelegramUserId, RegisteredUser]: ...

    @property
    def removal_access_by_user(self) -> Mapping[UserId, bool]: ...

    @property
    def saved_searches(self) -> Mapping[SavedSearchId, SavedSearch]: ...


class InMemorySavedSearchRemovalUnitOfWork:
    """Independent removal session over a coherent synthetic snapshot."""

    def __init__(self, source: _RemovalSnapshotSource) -> None:
        self._source = source
        self._active = False
        self._committed = False
        self._ambiguous = False
        self._commit_failed = False
        self._rolled_back = False
        self._closed = False
        self._private_stage: tuple[SavedSearch, SavedSearch] | None = None
        self.rollbacks = 0
        self._required_versions: RequiredLegalVersions | None = None
        self._users: dict[TelegramUserId, RegisteredUser] = {}
        self._removal_access: dict[UserId, bool] = {}
        self._records: dict[SavedSearchId, SavedSearch] = {}
        self._observed_versions: RequiredLegalVersions | None = None
        self._observed_users: dict[TelegramUserId, RegisteredUser | None] = {}
        self._observed_removal_access: dict[UserId, bool] = {}
        self._observed_records: dict[SavedSearchId, SavedSearch | None] = {}

    async def __aenter__(self) -> InMemorySavedSearchRemovalUnitOfWork:
        if self._active:
            raise RuntimeError("Removal snapshot is already active")
        if self._closed:
            raise RuntimeError("Removal snapshot is closed")
        if self._rolled_back:
            raise RuntimeError("Removal snapshot has been rolled back")
        if self._committed:
            raise RuntimeError("Removal snapshot has been committed")
        if self._ambiguous:
            raise RuntimeError("Removal snapshot has an ambiguous outcome")
        required_versions = self._source.required_legal_versions
        users = dict(self._source.users)
        removal_access = dict(self._source.removal_access_by_user)
        records = dict(self._source.saved_searches)
        self._required_versions = required_versions
        self._users = users
        self._removal_access = removal_access
        self._records = records
        self._observed_versions = None
        self._observed_users.clear()
        self._observed_removal_access.clear()
        self._observed_records.clear()
        self._active = True
        return self

    async def __aexit__(self, *_: object) -> None:
        self._closed = True
        try:
            if self._active and self._private_stage is not None:
                await self.rollback()
        finally:
            self._private_stage = None
            self._active = False
            self._required_versions = None
            self._users.clear()
            self._removal_access.clear()
            self._records.clear()
            self._observed_versions = None
            self._observed_users.clear()
            self._observed_removal_access.clear()
            self._observed_records.clear()

    def _require_active(self) -> None:
        if not self._active:
            raise RuntimeError("Removal snapshot is not active")

    @property
    def required_legal_versions(self) -> RequiredLegalVersions:
        self._require_active()
        if self._required_versions is None:
            raise RuntimeError("Required legal versions are unavailable")
        self._observed_versions = self._required_versions
        return self._required_versions

    @property
    def identity_lookup(self) -> InMemorySavedSearchRemovalUnitOfWork:
        return self

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId, /
    ) -> RegisteredUser | None:
        from marketplace.discovery.application.saved_search_boundary_checks import (
            validate_telegram_user_id,
        )
        from marketplace.discovery.application.saved_search_ports import (
            SavedSearchAccessDeniedError,
            raise_sanitized,
        )
        from marketplace.discovery.domain.saved_search import SavedSearchValidationError

        self._require_active()
        try:
            lookup_id = validate_telegram_user_id(telegram_user_id)
        except SavedSearchValidationError:
            raise_sanitized(
                SavedSearchAccessDeniedError("Identity observation is invalid")
            )
        user = self._users.get(lookup_id)
        self._observed_users[lookup_id] = user
        return user

    @property
    def removal_access_policy(self) -> InMemorySavedSearchRemovalUnitOfWork:
        return self

    async def can_remove_saved_searches(self, user_id: UserId) -> bool:
        from marketplace.discovery.application.saved_search_ports import (
            SavedSearchAccessDeniedError,
            raise_sanitized,
        )
        from marketplace.discovery.application.saved_search_validation import (
            validate_user_id,
        )
        from marketplace.discovery.domain.saved_search import SavedSearchValidationError

        self._require_active()
        try:
            owner_id = validate_user_id(user_id)
        except SavedSearchValidationError:
            raise_sanitized(
                SavedSearchAccessDeniedError(
                    "Removal permission observation is invalid"
                )
            )
        allowed = self._removal_access.get(owner_id, False)
        self._observed_removal_access[owner_id] = allowed
        return allowed

    @property
    def saved_searches(self) -> InMemorySavedSearchRemovalUnitOfWork:
        return self

    async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch | None:
        from marketplace.discovery.application.saved_search_ports import raise_sanitized
        from marketplace.discovery.application.saved_search_validation import (
            validate_saved_search_id,
        )
        from marketplace.discovery.domain.saved_search import SavedSearchValidationError

        self._require_active()
        try:
            target_id = validate_saved_search_id(saved_search_id)
        except SavedSearchValidationError:
            raise_sanitized(SavedSearchValidationError("Target observation is invalid"))
        record = self._records.get(target_id)
        self._observed_records[target_id] = record
        return record

    async def stage_removal(
        self, expected: SavedSearch, replacement: SavedSearch
    ) -> SavedSearchRemovalStageAck:
        """Accept one validated pair in private state, without publication."""
        self._require_active()
        if self._private_stage is not None:
            raise RuntimeError("Private removal stage is already occupied")
        self._validate_stage_observations(expected, replacement)
        self._private_stage = (expected, replacement)
        return SavedSearchRemovalStageAck.STAGED

    async def rollback(self) -> None:
        """Discard the private stage once without publication."""
        self._require_active()
        self._private_stage = None
        self.rollbacks += 1
        self._active = False
        self._rolled_back = True

    async def commit(self) -> SavedSearchRemovalCommitAck:
        """Validate and replace just one key in the shared synthetic store."""
        from marketplace.discovery.application.saved_search_ports import raise_sanitized

        try:
            current = self._observe_current_authority()
            self._validate_current_authority(current)
            if not isinstance(self._source, InMemorySavedSearchStore):
                raise_sanitized()
            assert self._private_stage is not None
            expected, replacement = self._private_stage
        except BaseException:
            # Any failed prepublication attempt revokes publication capability.
            # Preserve terminal states, the original fault and a private stage
            # solely for exactly-once rollback/exit cleanup.
            if not (
                self._committed or self._ambiguous or self._closed or self._rolled_back
            ):
                self._commit_failed = True
            raise
        # The complete recheck and single-key transition share this synchronous
        # event-loop turn; immutable observation-only sources cannot publish.
        try:
            self._source.saved_searches[expected.saved_search_id] = replacement
        except BaseException as error:
            # The mutation may have happened. Do not retry, claim rollback,
            # or report a confirmed commit when the actual write raised.
            self._ambiguous = True
            self._private_stage = None
            self._active = False
            if isinstance(error, ConcurrentSavedSearchUpdateError):
                # Only a validated pre-write conflict is definitive.
                raise_sanitized()
            raise
        self._committed = True
        self._private_stage = None
        self._active = False
        return SavedSearchRemovalCommitAck.COMMITTED

    def _validate_commit_lifecycle(self) -> None:
        """Check commit lifecycle without any publication capability."""
        if not self._active or self._closed or self._rolled_back or self._commit_failed:
            raise RuntimeError("Removal snapshot is not active for commit validation")
        if self._private_stage is None:
            raise RuntimeError("Private removal stage is missing")

    def _observe_current_authority(
        self,
    ) -> tuple[
        RequiredLegalVersions | None,
        RegisteredUser | None,
        bool | None,
        SavedSearch | None,
    ]:
        """Observe current authoritative state without publication."""
        self._validate_commit_lifecycle()
        assert self._private_stage is not None
        expected, _ = self._private_stage
        (lookup_id,) = self._observed_users
        return (
            self._source.required_legal_versions,
            self._source.users.get(lookup_id),
            self._source.removal_access_by_user.get(expected.owner_user_id),
            self._source.saved_searches.get(expected.saved_search_id),
        )

    def _validate_current_authority(
        self,
        current: tuple[
            RequiredLegalVersions | None,
            RegisteredUser | None,
            bool | None,
            SavedSearch | None,
        ],
    ) -> None:
        """Validate current authoritative observations without publication."""
        from marketplace.discovery.application.saved_search_ports import (
            ConcurrentSavedSearchUpdateError,
            raise_sanitized,
        )

        self._validate_commit_lifecycle()
        assert self._private_stage is not None
        expected, replacement = self._private_stage
        versions, user, permission, target = current
        (observed_user,) = self._observed_users.values()
        try:
            if observed_user is None or user is None:
                raise ValueError("Current registration is missing")
            outcome = validate_identity_lookup_response(
                observed_user.telegram_identity, user, versions
            )
            if (
                versions != self._observed_versions
                or outcome.state is not RegistrationState.REGISTERED_CURRENT
                or _current_owner_changed(outcome.user_id, expected.owner_user_id)
                or user.terms_acceptance != observed_user.terms_acceptance
                or user.privacy_notice_acknowledgment
                != observed_user.privacy_notice_acknowledgment
                or permission is not True
            ):
                raise ValueError("Current authority changed")
        except Exception:
            raise_sanitized(
                ConcurrentSavedSearchUpdateError("Saved search authority changed")
            )

        from marketplace.discovery.application.saved_search_validation import (
            read_slot,
            validate_record_identity_and_owner,
            validate_stored_record,
        )

        try:
            if target is None:
                raise ValueError("Current target is missing")
            if _current_owner_changed(
                validate_record_identity_and_owner(target, expected.saved_search_id),
                expected.owner_user_id,
            ):
                raise ValueError("Current target ownership changed")
            target_record = validate_stored_record(target)
            expected_record = validate_stored_record(expected)
            if target_record != expected_record:
                raise ValueError("Current target changed")
        except Exception:
            raise_sanitized(
                ConcurrentSavedSearchUpdateError("Saved search target changed")
            )

        _validate_replacement_identity_binding(
            expected_record.saved_search_id,
            expected_record.owner_user_id,
            read_slot(replacement, "saved_search_id", "Replacement ID is missing"),
            read_slot(replacement, "owner_user_id", "Replacement owner is missing"),
        )
        _validate_canonical_removal_transition(expected_record, replacement)

    def _require_stage_observations(self) -> None:
        """Require every authoritative observation before validating the private pair."""
        from marketplace.discovery.application.saved_search_ports import (
            SavedSearchAccessDeniedError,
        )

        if self._observed_versions is None:
            raise SavedSearchAccessDeniedError("Required legal observation is missing")
        if not self._observed_users:
            raise SavedSearchAccessDeniedError(
                "Required identity observation is missing"
            )
        if not self._observed_removal_access:
            raise SavedSearchAccessDeniedError(
                "Required removal permission observation is missing"
            )
        if not self._observed_records:
            from marketplace.discovery.domain.saved_search import (
                SavedSearchValidationError,
            )

            raise SavedSearchValidationError("Required target observation is missing")

    def _validate_stage_observations(
        self, expected: SavedSearch, replacement: SavedSearch
    ) -> None:
        """Validate observations for a proposed private stage without staging anything."""
        self._require_stage_observations()
        from marketplace.discovery.application.saved_search_ports import (
            SavedSearchAccessDeniedError,
            raise_sanitized,
        )

        observed_owner: UserId | None = None
        for lookup_id, observed_user in self._observed_users.items():
            if observed_user is None:
                raise SavedSearchAccessDeniedError(
                    "Required legal records are not current"
                )
            try:
                identity = observed_user.telegram_identity
                outcome = validate_identity_lookup_response(
                    identity, observed_user, self._observed_versions
                )
            except Exception:
                raise_sanitized(
                    SavedSearchAccessDeniedError(
                        "Required legal records are not current"
                    )
                )
            if outcome.state is not RegistrationState.REGISTERED_CURRENT:
                raise SavedSearchAccessDeniedError(
                    "Required legal records are not current"
                )
            if _observed_lookup_matches(
                len(self._observed_users), identity.telegram_user_id, lookup_id
            ):
                observed_owner = outcome.user_id
        if any(
            decision is not True for decision in self._observed_removal_access.values()
        ):
            raise SavedSearchAccessDeniedError(
                "Required removal permission is not affirmative"
            )
        from marketplace.discovery.application.saved_search_validation import (
            read_slot,
            validate_record_identity_and_owner,
            validate_saved_search_id,
            validate_stored_record,
        )
        from marketplace.discovery.domain.saved_search import SavedSearchValidationError

        target_id = validate_saved_search_id(
            read_slot(expected, "saved_search_id", "Expected ID is missing")
        )
        expected_owner = validate_record_identity_and_owner(expected, target_id)
        observed_record = self._observed_records.get(target_id)
        if observed_record is None:
            raise SavedSearchValidationError(
                "Expected record does not match the observed record"
            )
        target_owner = validate_record_identity_and_owner(observed_record, target_id)
        observed_owner = _stage_observed_owner(
            expected_owner, target_owner, observed_owner
        )
        _validate_observed_owner_binding(
            expected_owner,
            observed_owner,
            self._observed_removal_access.get(expected_owner),
        )
        _validate_replacement_identity_binding(
            target_id,
            expected_owner,
            read_slot(replacement, "saved_search_id", "Replacement ID is missing"),
            read_slot(replacement, "owner_user_id", "Replacement owner is missing"),
        )
        expected_record = validate_stored_record(expected)
        if validate_stored_record(observed_record) != expected_record:
            raise SavedSearchValidationError(
                "Expected record does not match the observed record"
            )
        _validate_canonical_removal_transition(expected_record, replacement)


def _validate_observed_owner_binding(
    expected_owner: UserId,
    observed_owner: UserId | None,
    owner_permission: bool | None,
) -> None:
    """Validate required observed owner and permission metadata without resource access."""
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
        raise_sanitized,
    )
    from marketplace.discovery.application.saved_search_validation import (
        validate_user_id,
    )

    if observed_owner is None or owner_permission is not True:
        raise SavedSearchAccessDeniedError(
            "Required owner binding is absent or not affirmative"
        )
    try:
        matches = validate_user_id(expected_owner) == validate_user_id(observed_owner)
    except Exception:
        raise_sanitized(
            SavedSearchAccessDeniedError("Required owner binding is invalid")
        )
    if not matches:
        raise SavedSearchAccessDeniedError("Required owner binding does not match")


def _observed_lookup_matches(
    observed_count: int,
    returned_telegram_id: TelegramUserId,
    lookup_id: TelegramUserId,
) -> bool:
    """Require one structurally valid matching identity observation."""
    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_telegram_user_id,
    )
    from marketplace.discovery.domain.saved_search import SavedSearchValidationError

    if observed_count != 1:
        return False
    try:
        return validate_telegram_user_id(
            returned_telegram_id
        ) == validate_telegram_user_id(lookup_id)
    except SavedSearchValidationError:
        return False


def _stage_observed_owner(
    expected_owner: UserId,
    target_owner: UserId,
    observed_owner: UserId | None,
) -> UserId | None:
    """Apply the existing target-owner check before observed binding validation."""
    if target_owner != expected_owner:
        return None
    return observed_owner


def _current_owner_changed(
    observed_owner: UserId | None, expected_owner: UserId
) -> bool:
    """Compare already validated current and expected owner metadata."""
    return observed_owner != expected_owner


def _validate_replacement_identity_binding(
    expected_id: object,
    expected_owner: object,
    replacement_id: object,
    replacement_owner: object,
) -> None:
    """Validate detached expected and replacement identity and owner metadata."""
    from marketplace.discovery.application.saved_search_validation import (
        validate_saved_search_id,
        validate_user_id,
    )
    from marketplace.discovery.domain.saved_search import SavedSearchValidationError

    if validate_saved_search_id(expected_id) != validate_saved_search_id(
        replacement_id
    ):
        raise SavedSearchValidationError("Replacement saved search ID does not match")
    if validate_user_id(expected_owner) != validate_user_id(replacement_owner):
        raise SavedSearchValidationError(
            "Replacement saved search owner does not match"
        )


def _validate_canonical_removal_transition(
    expected_record: SavedSearch, replacement: object
) -> None:
    """Reconstruct and compare the entire validated private removal transition."""
    from marketplace.discovery.application.saved_search_validation import (
        validate_stored_record,
    )
    from marketplace.discovery.domain.saved_search import SavedSearchValidationError

    replacement_record = validate_stored_record(replacement)
    removal_time = replacement_record.removed_at
    if removal_time is None or replacement_record.updated_at != removal_time:
        raise SavedSearchValidationError(
            "Replacement removal timestamps are not canonical"
        )
    canonical = expected_record.remove(
        owner_user_id=expected_record.owner_user_id, removed_at=removal_time
    )
    if replacement_record != canonical:
        raise SavedSearchValidationError(
            "Replacement is not the canonical removal transition"
        )
