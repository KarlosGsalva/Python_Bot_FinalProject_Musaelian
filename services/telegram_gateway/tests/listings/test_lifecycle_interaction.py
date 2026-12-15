"""LST-19a2 behavior at the trusted actor and Marketplace port boundaries."""

import ast
import asyncio
import inspect
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest

from telegram_gateway.identity.contract import GatewayContractError as ContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.profile_contract import GatewayUnset
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import lifecycle_contract as dto
from telegram_gateway.listings import lifecycle_labels as labels
from telegram_gateway.listings.application import lifecycle
from telegram_gateway.listings.domain import lifecycle_navigation as nav
from telegram_gateway.listings.domain.draft_navigation import DraftField
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationListingState as State,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationSubmission as Submission,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationSubmissionStatus as SubmissionStatus,
)
from telegram_gateway.listings.moderation_responses import (
    GatewaySubmittedContent as Content,
)

Action = nav.LifecycleAction
Screen = nav.LifecycleScreen
Operation = dto.LifecycleOperation
Unpublish = dto.GatewayUnpublishListingRequest
Restriction = dto.GatewayListingRestrictionRequest
Availability = dto.GatewayAvailabilityChangeResult
EditResult = dto.GatewayListingEditResult
Withdrawal = dto.GatewaySubmissionWithdrawalResult
Service = lifecycle.ListingLifecycleInteractionService

LISTING, OWNER, CITY, SUBMISSION, AUDIT, OTHER = (UUID(int=n) for n in range(901, 907))
NOW = datetime(2026, 12, 15, tzinfo=UTC)
ACTOR = Actor(123, "owner")
CORRELATION = "lifecycle.123"
REASON = "private-reason-marker"
LATITUDE, LONGITUDE = "44.542967", "26.838563"
PUBLIC = "доступно для публичного показа"
EDIT = draft.GatewayEditDraftRequest(
    location=draft.GatewayLocationInput(
        CITY, draft.GatewayCoordinates(LATITUDE, LONGITUDE)
    )
)
ADMIN_REQUEST = Unpublish(LISTING, REASON)
RESTRICTION_REQUEST = Restriction(LISTING, REASON)
DRAFT = State(LISTING, OWNER, Status.DRAFT, 1, None, False, False, False, None, NOW)
APPROVED = replace(DRAFT, status=Status.APPROVED, approved_content_version=1)
ACTIVE = replace(APPROVED, is_active=True, is_public_eligible=True)
HIDDEN = replace(ACTIVE, is_restricted=True, is_public_eligible=False)
CONTENT = Content(
    "Drill",
    "Cordless",
    "Return charged",
    draft.GatewayListingCategory.TOOLS,
    draft.GatewayPrice(
        "10", draft.GatewayCurrency.RUB, draft.GatewayRentalPeriodUnit.DAY
    ),
    draft.GatewayDraftLocation(CITY, True),
    draft.GatewayContactPreferences(),
    (),
)
SUBMITTED = Submission(
    SUBMISSION,
    LISTING,
    OWNER,
    1,
    SubmissionStatus.WITHDRAWN,
    False,
    NOW - timedelta(seconds=1),
    CONTENT,
)
EXECUTION = dict(
    zip(
        Operation,
        (
            "edit_listing",
            "withdraw_submission",
            "unpublish_as_owner",
            "unpublish_as_admin",
            "republish_listing",
            "restrict_listing",
            "unrestrict_listing",
        ),
        strict=True,
    )
)
PREPARATION = {
    Operation.WITHDRAW: "prepare_withdrawal",
    Operation.OWNER_UNPUBLISH: "prepare_owner_unpublish",
    Operation.ADMIN_UNPUBLISH: "prepare_admin_unpublish",
    Operation.REPUBLISH: "prepare_republish",
    Operation.RESTRICT: "prepare_restrict",
    Operation.UNRESTRICT: "prepare_unrestrict",
}
REQUIRES_REASON = {Operation.ADMIN_UNPUBLISH, Operation.RESTRICT, Operation.UNRESTRICT}
AVAILABILITY = {
    Operation.OWNER_UNPUBLISH: APPROVED,
    Operation.ADMIN_UNPUBLISH: APPROVED,
    Operation.REPUBLISH: ACTIVE,
    Operation.RESTRICT: HIDDEN,
    Operation.UNRESTRICT: ACTIVE,
}


def editable(
    state: State = DRAFT, *, complete: bool = True
) -> dto.GatewayEditableListing:
    return dto.GatewayEditableListing(
        state.listing_id,
        OWNER,
        state.status,
        state.content_version,
        state.approved_content_version,
        state.is_active,
        state.is_restricted,
        state.is_public_eligible,
        state.active_submission_id,
        state.updated_at,
        complete,
        () if complete else ("description",),
        CONTENT.title,
        CONTENT.description if complete else None,
        CONTENT.rental_terms,
        CONTENT.category,
        CONTENT.price,
        CONTENT.location,
        CONTENT.contact_preferences,
        CONTENT.photos,
        NOW,
    )


class FakePort:
    def __init__(
        self, result: object = None, *, error: ErrorCode | None = None
    ) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, Actor, tuple[object, ...], str | None]] = []

    async def record(
        self,
        method: str,
        actor: Actor,
        *args: object,
        correlation_id: str | None,
    ) -> object:
        self.calls.append((method, actor, args, correlation_id))
        if self.error is not None:
            raise ContractError(self.error, REASON)
        return self.result

    async def edit_listing(
        self,
        actor: Actor,
        listing_id: UUID,
        request: draft.GatewayEditDraftRequest,
        *,
        correlation_id: str | None = None,
    ) -> EditResult:
        return cast(
            "EditResult",
            await self.record(
                "edit_listing",
                actor,
                listing_id,
                request,
                correlation_id=correlation_id,
            ),
        )

    async def withdraw_submission(
        self,
        actor: Actor,
        listing_id: UUID,
        *,
        correlation_id: str | None = None,
    ) -> Withdrawal:
        return cast(
            "Withdrawal",
            await self.record(
                "withdraw_submission",
                actor,
                listing_id,
                correlation_id=correlation_id,
            ),
        )

    async def unpublish_listing(
        self,
        actor: Actor,
        request: Unpublish,
        *,
        correlation_id: str | None = None,
    ) -> Availability:
        return cast(
            "Availability",
            await self.record(
                "unpublish_listing",
                actor,
                request,
                correlation_id=correlation_id,
            ),
        )

    async def republish_listing(
        self,
        actor: Actor,
        listing_id: UUID,
        *,
        correlation_id: str | None = None,
    ) -> Availability:
        return cast(
            "Availability",
            await self.record(
                "republish_listing",
                actor,
                listing_id,
                correlation_id=correlation_id,
            ),
        )

    async def restrict_listing(
        self,
        actor: Actor,
        request: Restriction,
        *,
        correlation_id: str | None = None,
    ) -> Availability:
        return cast(
            "Availability",
            await self.record(
                "restrict_listing",
                actor,
                request,
                correlation_id=correlation_id,
            ),
        )

    async def unrestrict_listing(
        self,
        actor: Actor,
        request: Restriction,
        *,
        correlation_id: str | None = None,
    ) -> Availability:
        return cast(
            "Availability",
            await self.record(
                "unrestrict_listing",
                actor,
                request,
                correlation_id=correlation_id,
            ),
        )


def invoke(
    port: FakePort,
    operation: Operation,
    *,
    actor: Actor = ACTOR,
    listing_id: UUID | str = str(LISTING),
    request: object = EDIT,
    field: DraftField | None = None,
) -> nav.LifecycleView:
    mutation = getattr(Service(port), EXECUTION[operation])
    if operation is Operation.EDIT:
        return asyncio.run(
            mutation(
                actor, listing_id, request, field=field, correlation_id=CORRELATION
            )
        )
    if operation is Operation.ADMIN_UNPUBLISH:
        listing_id = cast("UUID", request if request is not EDIT else ADMIN_REQUEST)
    if operation in (Operation.RESTRICT, Operation.UNRESTRICT):
        listing_id = cast(
            "UUID", request if request is not EDIT else RESTRICTION_REQUEST
        )
    return asyncio.run(mutation(actor, listing_id, correlation_id=CORRELATION))


def assert_one_call(port: FakePort, operation: Operation) -> None:
    request = {
        Operation.EDIT: (LISTING, EDIT),
        Operation.OWNER_UNPUBLISH: (Unpublish(LISTING),),
        Operation.ADMIN_UNPUBLISH: (ADMIN_REQUEST,),
        Operation.RESTRICT: (RESTRICTION_REQUEST,),
        Operation.UNRESTRICT: (RESTRICTION_REQUEST,),
    }.get(operation, (LISTING,))
    method = (
        "unpublish_listing"
        if operation in (Operation.OWNER_UNPUBLISH, Operation.ADMIN_UNPUBLISH)
        else EXECUTION[operation]
    )
    assert port.calls == [(method, ACTOR, request, CORRELATION)]


def assert_safe(view: nav.LifecycleView) -> None:
    assert not any(action.name == "RETRY" for action in view.options)
    for value in (REASON, LATITUDE, LONGITUDE):
        assert value not in view.message and value not in repr(view)
    assert not any(
        word in view.message.lower() for word in ("telegram", "канал", "синхрон")
    )


def assert_failed(view: nav.LifecycleView, code: ErrorCode) -> None:
    assert view.screen is Screen.ERROR
    assert view.error_code is code
    assert view.editable_listing is view.listing_state is None
    assert (
        view.edit_result is view.availability_result is view.withdrawal_result is None
    )
    assert_safe(view)


def test_stdlib_isolation_and_async_execution_methods() -> None:
    modules = (labels, nav, lifecycle)
    src = Path(dto.__file__).resolve().parents[2]
    allowed = sys.stdlib_module_names | {"telegram_gateway"}
    for module in modules:
        tree = ast.parse(Path(module.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] in allowed for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] in allowed
    script = "import sys; sys.path.insert(0, sys.argv[1]); " + "; ".join(
        f"import {module.__name__}" for module in modules
    )
    subprocess.run(
        [sys.executable, "-E", "-B", "-S", "-c", script, str(src)], check=True
    )
    assert all(
        inspect.iscoroutinefunction(getattr(Service, method))
        for method in EXECUTION.values()
    )


def test_selection_is_pure_and_requires_ownership_for_admin() -> None:
    port = FakePort()
    service = Service(port)
    listing = editable(ACTIVE)
    assert service.select_owner_actions(listing) == nav.owner_actions_view(listing)
    assert service.select_owner_actions(editable()).options[0] is Action.EDIT
    assert_failed(
        service.select_owner_actions(object.__new__(dto.GatewayEditableListing)),
        ErrorCode.INVALID_RESPONSE,
    )
    with pytest.raises(TypeError):
        service.select_admin_actions(
            ACTIVE, can_moderate_listings=True, can_handle_safety_reports=False
        )  # ty: ignore[missing-argument]
    for snapshot in (ACTIVE, listing):
        for moderate, safety, own in (
            (True, False, False),
            (False, True, False),
            (True, True, True),
        ):
            flags = dict(
                can_moderate_listings=moderate,
                can_handle_safety_reports=safety,
                is_own_listing=own,
            )
            assert service.select_admin_actions(
                snapshot, **flags
            ) == nav.admin_actions_view(snapshot, **flags)
        assert_failed(
            service.select_admin_actions(
                snapshot,
                can_moderate_listings=False,
                can_handle_safety_reports=False,
                is_own_listing=False,
            ),
            ErrorCode.FORBIDDEN,
        )
    assert port.calls == []


@pytest.mark.parametrize("operation", tuple(PREPARATION))
def test_confirmation_and_id_correction_are_pure(operation: Operation) -> None:
    port = FakePort()
    prepare = getattr(Service(port), PREPARATION[operation])
    kwargs = {"reason": f" {REASON} "} if operation in REQUIRES_REASON else {}
    view = prepare(str(LISTING), **kwargs)
    assert view.screen is Screen.CONFIRM_ACTION
    assert view.options == (Action.CONFIRM_ACTION, Action.CANCEL)
    assert view.operation is operation
    assert view.selected_listing_id == LISTING
    assert view.pending_unpublish == {
        Operation.OWNER_UNPUBLISH: Unpublish(LISTING),
        Operation.ADMIN_UNPUBLISH: ADMIN_REQUEST,
    }.get(operation)
    assert view.pending_restriction == (
        RESTRICTION_REQUEST
        if operation in (Operation.RESTRICT, Operation.UNRESTRICT)
        else None
    )
    if operation is Operation.WITHDRAW:
        for phrase in (
            "текущую активную заявку на модерацию",
            "черновик",
            "недоступ",
            "редактирован",
        ):
            assert phrase in view.message
    assert_safe(view)
    invalid = prepare(REASON, **kwargs)
    assert invalid.screen is Screen.INPUT_CORRECTION
    assert invalid.invalid_field == "listing_id"
    assert invalid.selected_listing_id is None
    assert_safe(invalid)
    assert port.calls == []


@pytest.mark.parametrize(
    "operation", sorted(REQUIRES_REASON, key=lambda operation: operation.name)
)
@pytest.mark.parametrize(
    "reason", [None, "", " ", REASON + "\nextra", REASON * 30, object()]
)
def test_confirmation_rejects_invalid_reason(
    operation: Operation, reason: object
) -> None:
    port = FakePort()
    view = getattr(Service(port), PREPARATION[operation])(LISTING, reason=reason)
    assert view.screen is Screen.INPUT_CORRECTION
    assert view.invalid_field == "reason"
    assert view.selected_listing_id == LISTING
    assert "500" in view.message and "строк" in view.message
    assert view.pending_unpublish is view.pending_restriction is None
    assert_safe(view)
    assert port.calls == []


@pytest.mark.parametrize("operation,state", AVAILABILITY.items())
@pytest.mark.parametrize("changed", [True, False])
def test_availability_reports_change_and_orthogonal_state(
    operation: Operation,
    state: State,
    changed: bool,
) -> None:
    audited = changed and operation in REQUIRES_REASON
    result = Availability(state, changed, AUDIT if audited else None)
    port = FakePort(result)
    view = invoke(port, operation)
    assert view.screen is Screen.AVAILABILITY_RESULT
    assert view.operation is operation
    assert view.availability_result is result
    assert view.availability_result.listing is state
    assert ("уже" in view.message) is (not changed)
    assert (
        "Объявление активно." if state.is_active else "Объявление неактивно."
    ) in view.message
    assert (
        "Ограничение действует." if state.is_restricted else "Ограничение отсутствует."
    ) in view.message
    assert (PUBLIC in view.message.lower()) is state.is_public_eligible
    assert_safe(view)
    assert_one_call(port, operation)


@pytest.mark.parametrize(
    "state,prerequisite", [(DRAFT, "одобрение"), (APPROVED, "активация")]
)
@pytest.mark.parametrize("changed", [True, False])
def test_unrestriction_can_leave_a_listing_nonpublic(
    state: State,
    prerequisite: str,
    changed: bool,
) -> None:
    port = FakePort(Availability(state, changed, AUDIT if changed else None))
    view = invoke(port, Operation.UNRESTRICT)
    assert view.screen is Screen.AVAILABILITY_RESULT
    assert "недоступно" in view.message and prerequisite in view.message
    assert PUBLIC not in view.message
    assert_safe(view)
    assert_one_call(port, Operation.UNRESTRICT)


@pytest.mark.parametrize(
    "state,material,invalidated,complete,copy",
    [
        (DRAFT, True, True, True, "повторная модерация"),
        (DRAFT, True, False, True, "готов к отправке на модерацию"),
        (DRAFT, True, False, False, "описание"),
        (ACTIVE, False, False, True, PUBLIC),
        (HIDDEN, False, False, True, "Ограничение действует"),
        (APPROVED, False, False, True, "Объявление неактивно"),
        (replace(DRAFT, status=Status.REJECTED), False, False, True, "Отклонено"),
    ],
)
def test_edit_reports_authoritative_outcome(
    state: State,
    material: bool,
    invalidated: bool,
    complete: bool,
    copy: str,
) -> None:
    listing = editable(state, complete=complete)
    result = EditResult(listing, material, invalidated)
    port = FakePort(result)
    view = invoke(port, Operation.EDIT)
    assert view.screen is Screen.EDIT_RESULT
    assert view.edit_result is result and view.edit_result.listing is listing
    assert copy in view.message
    assert (PUBLIC in view.message.lower()) is state.is_public_eligible
    assert_safe(view)
    assert_one_call(port, Operation.EDIT)


def test_withdrawal_reports_return_to_private_draft() -> None:
    result = Withdrawal(DRAFT, SUBMITTED)
    port = FakePort(result)
    view = invoke(port, Operation.WITHDRAW)
    assert view.screen is Screen.WITHDRAWAL_RESULT
    assert view.withdrawal_result is result and view.withdrawal_result.listing is DRAFT
    for phrase in (
        "активная заявка отозвана",
        "черновик",
        "недоступен",
        "редактир",
    ):
        assert phrase in view.message.lower()
    assert_safe(view)
    assert_one_call(port, Operation.WITHDRAW)


@pytest.mark.parametrize("operation", tuple(Operation))
@pytest.mark.parametrize("code", tuple(ErrorCode))
def test_mutation_errors_are_safe_and_never_replay(
    operation: Operation, code: ErrorCode
) -> None:
    port = FakePort(error=code)
    view = invoke(port, operation)
    assert_failed(view, code)
    assert view.operation is operation
    assert view.selected_listing_id == LISTING
    assert any("а" <= c <= "я" for c in view.message.lower())
    assert "Вы уже зарегистрированы" not in view.message
    if code in (ErrorCode.UNAVAILABLE, ErrorCode.INVALID_RESPONSE):
        assert "Не удалось подтвердить результат действия" in view.message
        assert "состояние объявления могло измениться" in view.message.lower()
        assert "проверьте" in view.message.lower()
        assert "не повторяйте" in view.message.lower()
    assert_one_call(port, operation)


@pytest.mark.parametrize("operation", tuple(Operation))
def test_actor_guard_preempts_mutations(operation: Operation) -> None:
    mutated = Actor(123)
    object.__setattr__(mutated, "telegram_user_id", 0)
    port = FakePort()
    for bad in (mutated, object.__new__(Actor)):
        assert_failed(invoke(port, operation, actor=bad), ErrorCode.ACTOR_MISMATCH)
    assert port.calls == []


@pytest.mark.parametrize(
    "operation",
    [
        Operation.EDIT,
        Operation.WITHDRAW,
        Operation.OWNER_UNPUBLISH,
        Operation.REPUBLISH,
    ],
)
def test_id_guard_preempts_mutations(operation: Operation) -> None:
    port = FakePort()
    for invalid_id in (REASON, object.__new__(UUID)):
        view = invoke(port, operation, listing_id=invalid_id)
        assert view.screen is Screen.INPUT_CORRECTION
        assert view.invalid_field == "listing_id"
        assert_safe(view)
    assert port.calls == []


@pytest.mark.parametrize(
    "operation", sorted(REQUIRES_REASON, key=lambda operation: operation.name)
)
def test_request_guard_preempts_administrative_mutations(operation: Operation) -> None:
    port = FakePort()
    bad_unpublish = Unpublish(LISTING)
    bad_restriction = Restriction(LISTING, REASON)
    object.__setattr__(bad_restriction, "reason", REASON + "\nextra")
    requests = (
        (bad_unpublish, object.__new__(Unpublish))
        if operation is Operation.ADMIN_UNPUBLISH
        else (bad_restriction, object.__new__(Restriction))
    )
    for request in requests:
        assert_failed(
            invoke(port, operation, request=request), ErrorCode.VALIDATION_ERROR
        )
    assert port.calls == []


@pytest.mark.parametrize("field", [None, "location", "private_field"])
def test_edit_rejects_forged_nested_values(field: DraftField | None) -> None:
    forged = draft.GatewayEditDraftRequest(title="Drill")
    object.__setattr__(forged, "description", object.__new__(GatewayUnset))
    coordinates = draft.GatewayLocationInput(
        CITY, object.__new__(draft.GatewayCoordinates)
    )
    port = FakePort()
    for request in (forged, draft.GatewayEditDraftRequest(location=coordinates)):
        view = invoke(port, Operation.EDIT, request=request, field=field)
        if field == "location":
            assert view.screen is Screen.INPUT_CORRECTION
            assert view.invalid_field == field
        else:
            assert_failed(view, ErrorCode.VALIDATION_ERROR)
        assert view.selected_listing_id == LISTING
        assert_safe(view)
    assert port.calls == []


def test_edit_port_validation_error_reuses_draft_field_hint() -> None:
    port = FakePort(error=ErrorCode.VALIDATION_ERROR)
    view = invoke(port, Operation.EDIT, field="location")
    assert view == nav.correction_view("location", LISTING)
    assert view.screen is Screen.INPUT_CORRECTION and "координаты" in view.message
    assert_safe(view)
    assert_one_call(port, Operation.EDIT)


def test_other_edit_port_error_remains_an_error_even_with_field_hint() -> None:
    port = FakePort(error=ErrorCode.CONFLICT)
    assert_failed(invoke(port, Operation.EDIT, field="title"), ErrorCode.CONFLICT)
    assert_one_call(port, Operation.EDIT)


@pytest.mark.parametrize("operation", tuple(Operation))
def test_malformed_and_contradictory_responses_fail_safely(
    operation: Operation,
) -> None:
    wrong_id = replace(DRAFT, listing_id=OTHER)
    contradictory = {
        Operation.EDIT: EditResult(editable(wrong_id), True, False),
        Operation.WITHDRAW: Withdrawal(DRAFT, replace(SUBMITTED, listing_id=OTHER)),
        Operation.OWNER_UNPUBLISH: Availability(ACTIVE, True, None),
        Operation.ADMIN_UNPUBLISH: Availability(APPROVED, False, AUDIT),
        Operation.REPUBLISH: Availability(HIDDEN, True, None),
        Operation.RESTRICT: Availability(ACTIVE, True, AUDIT),
        Operation.UNRESTRICT: Availability(HIDDEN, True, AUDIT),
    }[operation]
    for response in (REASON, contradictory):
        port = FakePort(response)
        assert_failed(invoke(port, operation), ErrorCode.INVALID_RESPONSE)
        assert_one_call(port, operation)


def test_admin_unpublish_rejects_own_listing_marketplace_response() -> None:
    port = FakePort(Availability(APPROVED, True, None))
    view = invoke(port, Operation.ADMIN_UNPUBLISH)
    assert_failed(view, ErrorCode.INVALID_RESPONSE)
    assert_one_call(port, Operation.ADMIN_UNPUBLISH)
