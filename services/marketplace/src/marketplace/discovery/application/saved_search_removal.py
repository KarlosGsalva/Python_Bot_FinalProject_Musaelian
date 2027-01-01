"""Application boundary for logically removing a saved search."""

from asyncio import CancelledError
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal, NoReturn

from marketplace.discovery.application.saved_search_boundary_checks import (
    validate_access_decision,
    validate_identity_lookup_response,
    validate_required_legal_versions,
    validate_trusted_actor,
)
from marketplace.discovery.application.saved_search_ports import (
    ConcurrentSavedSearchUpdateError,
    SavedSearchAccessDeniedError,
    SavedSearchLegalRecordsRequiredError,
    SavedSearchNotFoundError,
    SavedSearchRemovalCommitAck,
    SavedSearchRemovalFactory,
    SavedSearchRemovalSession,
    SavedSearchRemovalStageAck,
    raise_sanitized,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_record_identity_and_owner,
    validate_saved_search_id,
    validate_stored_record,
    validate_utc_timestamp,
)
from marketplace.discovery.domain.saved_search import (
    SavedSearchId,
    SavedSearchValidationError,
)
from marketplace.identity.application.ports import UnregisteredUserError
from marketplace.identity.domain.permissions import is_resource_owner
from marketplace.identity.domain.user import RegistrationState
from marketplace.identity.domain.values import TrustedTelegramIdentity, UserId


def _require_removal_owner(actor_user_id: UserId, record_owner_id: UserId) -> None:
    """Require the already validated owner metadata to match the actor."""
    if not is_resource_owner(actor_user_id, record_owner_id):
        raise_sanitized(SavedSearchNotFoundError("Saved search not found"))


def _validate_removal_chronology(removed_at: datetime, updated_at: datetime) -> None:
    """Validate the removal time relative to the owned record's update time."""
    if removed_at < updated_at:
        raise SavedSearchValidationError(
            "Removal timestamp cannot precede updated timestamp"
        )


def _validate_stage_ack(ack: object) -> None:
    """Validate a local stage acknowledgment by identity."""
    if ack is not SavedSearchRemovalStageAck.STAGED:
        raise_sanitized()


def _validate_commit_ack(ack: object) -> None:
    """Validate a local commit acknowledgment by identity."""
    if ack is not SavedSearchRemovalCommitAck.COMMITTED:
        raise_sanitized()


def _validate_exit_ack(ack: object) -> None:
    """Validate a local cleanup acknowledgment by identity."""
    if ack is not None:
        raise_sanitized()


def _raise_clean_cancellation(error: CancelledError) -> NoReturn:
    """Preserve cancellation identity without untrusted diagnostics."""
    error.args = ()
    error.__dict__.pop("__notes__", None)
    try:
        raise error from None
    except CancelledError as caught:
        caught.__context__ = None
        raise


@asynccontextmanager
async def _removal_snapshot(
    factory: SavedSearchRemovalFactory,
) -> AsyncGenerator[SavedSearchRemovalSession]:
    """Capture a validated exit callable before entering the removal session."""
    try:
        manager = factory()
        enter = manager.__aenter__
        exit_uow = manager.__aexit__
        if not callable(enter) or not callable(exit_uow):
            raise_sanitized()
        session = await enter()
    except CancelledError as acquisition:
        _raise_clean_cancellation(acquisition)
    try:
        yield session
    except BaseException as error:
        # Preserve the existing context-manager semantics until separately gated.
        try:
            await exit_uow(type(error), error, error.__traceback__)
        except CancelledError as cleanup:
            if isinstance(error, CancelledError):
                _raise_clean_cancellation(error)
            if isinstance(error, Exception):
                _raise_clean_cancellation(cleanup)
            raise
        except Exception:
            if isinstance(error, CancelledError):
                _raise_clean_cancellation(error)
            if isinstance(error, Exception):
                # The outer boundary reissues only its trusted sanitized outcome.
                raise error from None
            raise
        if isinstance(error, Exception):
            raise
        if isinstance(error, CancelledError):
            _raise_clean_cancellation(error)
        raise
    else:
        try:
            exit_ack = await exit_uow(None, None, None)
        except CancelledError as cleanup:
            _raise_clean_cancellation(cleanup)
        _validate_exit_ack(exit_ack)


class SavedSearchRemovalService:
    def __init__(
        self,
        uow_factory: SavedSearchRemovalFactory,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._factory = uow_factory
        self._clock = clock

    async def remove_saved_search(
        self, *, actor: TrustedTelegramIdentity, saved_search_id: SavedSearchId
    ) -> Literal[True]:
        """Remove an owned saved search after validation and authorization."""
        try:
            validate_trusted_actor(actor)
        except Exception:
            raise_sanitized(SavedSearchValidationError("Invalid trusted actor"))
        try:
            sid = validate_saved_search_id(saved_search_id)
        except Exception:
            raise_sanitized(SavedSearchValidationError("Invalid saved search ID"))
        unregistered = False
        legal_records_required = False
        removal_denied = False
        missing_target = False
        transaction_conflicted = False
        try:
            async with _removal_snapshot(self._factory) as session:
                versions = validate_required_legal_versions(
                    session.required_legal_versions
                )
                user = await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                outcome = validate_identity_lookup_response(actor, user, versions)
                if outcome.state is RegistrationState.UNREGISTERED:
                    unregistered = True
                    raise_sanitized(UnregisteredUserError("Actor is not registered"))
                if outcome.state is RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS:
                    legal_records_required = True
                    raise_sanitized(
                        SavedSearchLegalRecordsRequiredError(
                            "Current required legal records are required"
                        )
                    )
                if (
                    outcome.state is not RegistrationState.REGISTERED_CURRENT
                    or outcome.user_id is None
                ):
                    raise_sanitized()
                allowed = validate_access_decision(
                    await session.removal_access_policy.can_remove_saved_searches(
                        outcome.user_id
                    )
                )
                if not allowed:
                    removal_denied = True
                    raise_sanitized(
                        SavedSearchAccessDeniedError("Saved search removal is denied")
                    )
                raw_record = await session.saved_searches.get_by_id(sid)
                if raw_record is None:
                    missing_target = True
                    raise_sanitized(SavedSearchNotFoundError("Saved search not found"))
                record_owner = validate_record_identity_and_owner(raw_record, sid)
                try:
                    _require_removal_owner(outcome.user_id, record_owner)
                except SavedSearchNotFoundError:
                    missing_target = True
                    raise
                record = validate_stored_record(raw_record)
                if record.is_removed:
                    missing_target = True
                    raise_sanitized(SavedSearchNotFoundError("Saved search not found"))
                if self._clock is not None:
                    removed_at = validate_utc_timestamp(
                        self._clock(), "Removed timestamp"
                    )
                    _validate_removal_chronology(removed_at, record.updated_at)
                    candidate = record.remove(
                        owner_user_id=outcome.user_id, removed_at=removed_at
                    )
                    candidate = validate_stored_record(candidate)
                    stage_ack = await session.stage_removal(record, candidate)
                    _validate_stage_ack(stage_ack)
                    try:
                        commit_ack = await session.commit()
                    except ConcurrentSavedSearchUpdateError:
                        transaction_conflicted = True
                        raise
                    _validate_commit_ack(commit_ack)
                else:
                    raise_sanitized()
        except UnregisteredUserError:
            if unregistered:
                raise_sanitized(UnregisteredUserError("Actor is not registered"))
            raise_sanitized()
        except SavedSearchLegalRecordsRequiredError:
            if legal_records_required:
                raise_sanitized(
                    SavedSearchLegalRecordsRequiredError(
                        "Current required legal records are required"
                    )
                )
            raise_sanitized()
        except SavedSearchAccessDeniedError:
            if removal_denied:
                raise_sanitized(
                    SavedSearchAccessDeniedError("Saved search removal is denied")
                )
            raise_sanitized()
        except SavedSearchNotFoundError:
            if missing_target:
                raise_sanitized(SavedSearchNotFoundError("Saved search not found"))
            raise_sanitized()
        except ConcurrentSavedSearchUpdateError:
            if transaction_conflicted:
                raise_sanitized(
                    ConcurrentSavedSearchUpdateError(
                        "Saved search removal conflicted with a concurrent update"
                    )
                )
            raise_sanitized()
        except Exception:
            raise_sanitized()
        return True
