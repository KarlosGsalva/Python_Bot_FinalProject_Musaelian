"""Owner-only, snapshot-consistent management reads for non-coordinate saved searches."""

from asyncio import CancelledError
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import NoReturn

from marketplace.discovery.application.saved_search_boundary_checks import (
    validate_access_decision,
    validate_required_legal_versions,
    validate_trusted_actor,
)
from marketplace.discovery.application.saved_search_ports import (
    SavedSearchAccessDeniedError,
    SavedSearchNotFoundError,
    SavedSearchUnitOfWork,
    SavedSearchUnitOfWorkFactory,
    SavedSearchView,
    raise_sanitized,
)
from marketplace.discovery.application.saved_search_read_catalog import (
    resolve_read_cities,
)
from marketplace.discovery.application.saved_search_service import (
    SavedSearchExit,
    enter_saved_search_uow,
    registered_owner,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_owner_records,
    validate_record_identity_and_owner,
    validate_saved_search_id,
    validate_stored_record,
)
from marketplace.discovery.domain.saved_search import (
    SavedSearch,
    SavedSearchId,
    SavedSearchValidationError,
    SavedSearchValidity,
)
from marketplace.identity.domain.permissions import is_resource_owner
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId


def _raise_clean_cancellation(error: CancelledError) -> NoReturn:
    """Preserve cancellation identity, but discard untrusted diagnostic payloads."""
    # Do not stringify or otherwise inspect dependency-provided args or notes.
    error.args = ()
    error.__dict__.pop("__notes__", None)
    try:
        raise error from None
    except CancelledError as caught:
        caught.__context__ = None
        raise


async def _exit_failed_snapshot(
    exit_uow: SavedSearchExit, primary: BaseException
) -> None:
    # Save the safe application outcome before giving cleanup the exception.
    safe = type(primary)(*primary.args) if isinstance(primary, Exception) else None
    original_traceback = primary.__traceback__
    try:
        await exit_uow(type(primary), primary, primary.__traceback__)
    except Exception:
        pass  # An ordinary cleanup failure may not mask the primary outcome.
    except BaseException as cleanup:
        if isinstance(primary, Exception):
            if isinstance(cleanup, CancelledError):
                _raise_clean_cancellation(cleanup)
            raise
    if safe is not None:
        raise_sanitized(safe)
    if isinstance(primary, CancelledError):
        primary.__traceback__ = original_traceback
        _raise_clean_cancellation(primary)


@asynccontextmanager
async def _snapshot(
    factory: SavedSearchUnitOfWorkFactory,
) -> AsyncGenerator[SavedSearchUnitOfWork]:
    try:
        exit_uow, active = await enter_saved_search_uow(factory)
    except CancelledError as acquisition:
        _raise_clean_cancellation(acquisition)
    try:
        yield active
    except BaseException as primary:
        await _exit_failed_snapshot(exit_uow, primary)
        raise
    try:
        ack: object = await exit_uow(None, None, None)
    except CancelledError as cleanup:
        _raise_clean_cancellation(cleanup)
    except Exception:
        raise_sanitized()
    if ack is not None:
        raise_sanitized()


async def _authorize(
    uow: SavedSearchUnitOfWork, actor: TrustedTelegramIdentity
) -> UserId:
    try:
        versions = validate_required_legal_versions(uow.required_legal_versions)
    except Exception:
        raise_sanitized()
    owner = await registered_owner(uow, actor, versions)
    try:
        allowed = validate_access_decision(
            await uow.access_policy.can_read_saved_searches(owner)
        )
    except Exception:
        raise_sanitized()
    if not allowed:
        raise_sanitized(SavedSearchAccessDeniedError("Saved search reading is denied"))
    return owner


def _validated_actor(actor: object) -> TrustedTelegramIdentity:
    try:
        return validate_trusted_actor(actor)
    except Exception:
        raise_sanitized(SavedSearchValidationError("Invalid trusted actor"))


async def _owned_record(
    uow: SavedSearchUnitOfWork, owner: UserId, sid: SavedSearchId
) -> SavedSearch:
    try:
        raw = await uow.saved_searches.get_by_id(sid)
        if raw is not None:
            record_owner = validate_record_identity_and_owner(raw, sid)
            if is_resource_owner(owner, record_owner):
                record = validate_stored_record(raw)
                if not record.is_removed:
                    return record
    except Exception:
        raise_sanitized()
    raise_sanitized(SavedSearchNotFoundError("Saved search not found"))


async def _views(
    uow: SavedSearchUnitOfWork, records: tuple[SavedSearch, ...]
) -> tuple[SavedSearchView, ...]:
    try:
        ids = {r.criteria.city_id for r in records if r.criteria.city_id is not None}
        projections = await resolve_read_cities(uow, ids)
        result: list[SavedSearchView] = []
        for record in records:
            city_id = record.criteria.city_id
            validity, label = (
                projections[city_id]
                if city_id is not None
                else (SavedSearchValidity.VALID, None)
            )
            result.append(
                SavedSearchView.from_saved_search(
                    record, validity=validity, city_label=label
                )
            )
        return tuple(result)
    except Exception:
        raise_sanitized()


class SavedSearchReadService:
    """Authorize each operation against its own committed read snapshot."""

    def __init__(self, uow_factory: SavedSearchUnitOfWorkFactory) -> None:
        if not callable(uow_factory):
            raise_sanitized(
                SavedSearchValidationError("Unit of work factory must be callable")
            )
        self._factory = uow_factory

    async def get_saved_search(
        self, *, actor: TrustedTelegramIdentity, saved_search_id: SavedSearchId
    ) -> SavedSearchView:
        valid_actor = _validated_actor(actor)
        try:
            sid = validate_saved_search_id(saved_search_id)
        except Exception:
            raise_sanitized(SavedSearchValidationError("Invalid saved search ID"))
        async with _snapshot(self._factory) as uow:
            owner = await _authorize(uow, valid_actor)
            record = await _owned_record(uow, owner, sid)
            (view,) = await _views(uow, (record,))
        return view

    async def list_saved_searches(
        self, *, actor: TrustedTelegramIdentity
    ) -> tuple[SavedSearchView, ...]:
        valid_actor = _validated_actor(actor)
        async with _snapshot(self._factory) as uow:
            owner = await _authorize(uow, valid_actor)
            try:
                raw = await uow.saved_searches.list_active_by_owner(owner)
                records = validate_owner_records(owner, raw)
                ordered = sorted(
                    records,
                    key=lambda r: (r.created_at, r.saved_search_id.value),
                    reverse=True,
                )
            except Exception:
                raise_sanitized()
            views = await _views(uow, tuple(ordered))
        return views
