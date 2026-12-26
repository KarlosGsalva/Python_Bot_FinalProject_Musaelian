"""Channel deep-link registration/legal continuation and fresh detail loading."""

from typing import Protocol
from uuid import UUID

from telegram_gateway.discovery.domain import detail as dom
from telegram_gateway.discovery.domain.criteria import single_line
from telegram_gateway.identity import contract as idc
from telegram_gateway.identity import profile_contract as prof
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.domain import navigation as nav
from telegram_gateway.listings.lifecycle_contract import is_canonical_uuid
from telegram_gateway.listings.lifecycle_response_fields import reject_malformed
from telegram_gateway.listings.lifecycle_validation import is_valid_actor

Actor = idc.GatewayTelegramActor
EntryView = nav.EntryNavigationView
ErrorCode = idc.GatewayContractErrorCode
LegalReq = prof.GatewayLegalRecordsUpdateRequest
NavScreen = nav.NavigationScreen
RegState = idc.GatewayRegistrationState
Screen = dom.ChannelDeepLinkScreen
State = dom.DeepLinkContinuationState
View = dom.ChannelDeepLinkView
_TERMINAL = frozenset({ErrorCode.ACTOR_MISMATCH, ErrorCode.FORBIDDEN})
_PREREQS = {
    NavScreen.REGISTRATION_REQUIRED: Screen.REGISTRATION_REQUIRED,
    NavScreen.LEGAL_UPDATE_REQUIRED: Screen.LEGAL_UPDATE_REQUIRED,
}


class LegalRecordsRenewalPort(Protocol):
    """Raise GatewayContractError for failed legal-record updates."""

    async def update_legal_records(
        self, actor: Actor, request: LegalReq, *, correlation_id: str | None = None
    ) -> prof.GatewayProfile: ...


class PublicListingDetailPort(Protocol):
    """Read current LST-005 public listing details with fresh authorization.

    Matches SRC-06 + HTTP outcomes: PublicListingDetail, None/NOT_FOUND uniformly
    for missing/ineligible listings, UNREGISTERED, collapsed FORBIDDEN (stale legal
    records, detail limits, or permission denial), and contract/availability errors.
    """

    async def get_public_listing_detail(
        self, actor: Actor, listing_id: UUID, *, correlation_id: str | None = None
    ) -> dom.PublicListingDetail | None: ...


def _err(
    code: object, state: State | None = None, entry: EntryView | None = None
) -> View:
    safe = code if type(code) is ErrorCode else ErrorCode.INVALID_RESPONSE
    return dom.error_view(safe, continuation=state, entry_view=entry)


def _guard_resumed(actor: object, state: object) -> View | None:
    if (
        type(actor) is not Actor
        or not is_valid_actor(actor)
        or type(state) is not State
    ):
        return _err(ErrorCode.ACTOR_MISMATCH)
    s_uid = getattr(state, "telegram_user_id", None)
    if not dom.valid_telegram_user_id(s_uid) or s_uid != actor.telegram_user_id:
        return _err(ErrorCode.ACTOR_MISMATCH)
    return None if dom.is_valid_continuation_state(state) else dom.unavailable_view()


@reject_malformed
def _valid_entry(view: object, expected_link: str) -> bool:
    if type(view) is not EntryView or not dom.is_valid_entry_header(view):
        return False
    if view.screen is NavScreen.MAIN_MENU:
        return (
            view.pending_deep_link is None
            and dom.matches_optional_link(view.resume_deep_link, expected_link)
            and view.error_code is None
            and nav.is_valid_user_summary(view.user)
        )
    return dom.is_valid_nested_entry_view(view, expected_link=expected_link)


@reject_malformed
def _matches_renewal(profile: prof.GatewayProfile, req: LegalReq) -> bool:
    if not (
        type(profile) is prof.GatewayProfile
        and is_canonical_uuid(profile.user_id)
        and single_line(profile.display_name)
        and bool(profile.display_name.strip())
        and len(profile.display_name) <= 100
    ):
        return False
    t = profile.accepted_terms_version
    p = profile.acknowledged_privacy_notice_version
    rt, rp = req.accepted_terms_version, req.acknowledged_privacy_notice_version
    if profile.registration_state is RegState.REGISTERED_CURRENT:
        return type(t) is str and t == rt and type(p) is str and p == rp
    if profile.registration_state is RegState.REGISTERED_REQUIRES_LEGAL_RECORDS:
        return all(v is None or (single_line(v) and bool(v.strip())) for v in (t, p))
    return False


def _renewal_request(terms: str, privacy: str) -> LegalReq | None:
    if not (single_line(terms) and single_line(privacy)):
        return None
    try:
        return LegalReq(terms, privacy)
    except ValueError:
        return None


def _prerequisite(reg_state: RegState, state: State) -> View:
    entry = nav.build_entry_view(
        idc.GatewayEntryResponse(reg_state, None),
        pending_deep_link=str(state.listing_id),
    )
    return View(
        _PREREQS[entry.screen], entry.message, entry_view=entry, continuation=state
    )


def _detail_error(code: ErrorCode, state: State) -> View:
    if code is ErrorCode.NOT_FOUND:
        return dom.unavailable_view()
    if code is ErrorCode.UNREGISTERED:
        return _prerequisite(RegState.UNREGISTERED, state)
    if code is ErrorCode.FORBIDDEN:
        return dom.detail_forbidden_view(state)
    return _err(code, None if code is ErrorCode.ACTOR_MISMATCH else state)


class ChannelDeepLinkContinuationService:
    """Coordinate entry, legal renewal, and fresh public listing-detail reads."""

    def __init__(
        self,
        *,
        entry: EntryInteractionService,
        legal_renewal: LegalRecordsRenewalPort,
        detail: PublicListingDetailPort,
    ) -> None:
        self._entry, self._legal, self._detail = entry, legal_renewal, detail

    async def open_listing_link(
        self, actor: Actor, listing_id: UUID, *, correlation_id: str | None = None
    ) -> View:
        if not is_valid_actor(actor):
            return _err(ErrorCode.ACTOR_MISMATCH)
        if not is_canonical_uuid(listing_id):
            return dom.unavailable_view()
        state = State(actor.telegram_user_id, listing_id)
        entry = await self._entry.handle_start(
            actor, pending_deep_link=str(listing_id), correlation_id=correlation_id
        )
        return await self._after_entry(actor, state, entry, True, correlation_id)

    async def complete_registration(
        self,
        actor: Actor,
        state: State,
        *,
        display_name: str,
        accepted_terms_version: str,
        acknowledged_privacy_notice_version: str,
        correlation_id: str | None = None,
    ) -> View:
        if (denied := _guard_resumed(actor, state)) is not None:
            return denied
        entry = await self._entry.submit_registration(
            actor,
            display_name=display_name,
            accepted_terms_version=accepted_terms_version,
            acknowledged_privacy_notice_version=acknowledged_privacy_notice_version,
            pending_deep_link=str(state.listing_id),
            correlation_id=correlation_id,
        )
        return await self._after_entry(actor, state, entry, False, correlation_id)

    async def complete_legal_renewal(
        self,
        actor: Actor,
        state: State,
        *,
        accepted_terms_version: str,
        acknowledged_privacy_notice_version: str,
        correlation_id: str | None = None,
    ) -> View:
        if (denied := _guard_resumed(actor, state)) is not None:
            return denied
        req = _renewal_request(
            accepted_terms_version, acknowledged_privacy_notice_version
        )
        if req is None:
            return _err(ErrorCode.VALIDATION_ERROR, state)
        try:
            profile = await self._legal.update_legal_records(
                actor, req, correlation_id=correlation_id
            )
        except idc.GatewayContractError as error:
            if error.code is ErrorCode.UNREGISTERED:
                return _prerequisite(RegState.UNREGISTERED, state)
            is_terminal = type(error.code) is ErrorCode and error.code in _TERMINAL
            return _err(error.code, None if is_terminal else state)
        if not _matches_renewal(profile, req):
            return _err(ErrorCode.INVALID_RESPONSE, state)
        if profile.registration_state is RegState.REGISTERED_REQUIRES_LEGAL_RECORDS:
            return _prerequisite(RegState.REGISTERED_REQUIRES_LEGAL_RECORDS, state)
        return await self._load_detail(actor, state, correlation_id)

    async def retry_continuation(
        self, actor: Actor, state: State, *, correlation_id: str | None = None
    ) -> View:
        if (denied := _guard_resumed(actor, state)) is not None:
            return denied
        return await self.open_listing_link(
            actor, state.listing_id, correlation_id=correlation_id
        )

    async def _after_entry(
        self,
        actor: Actor,
        state: State,
        entry: EntryView,
        prereqs: bool,
        cid: str | None,
    ) -> View:
        if not _valid_entry(entry, str(state.listing_id)):
            return _err(ErrorCode.INVALID_RESPONSE, state)
        if prereqs and entry.screen in _PREREQS:
            return View(
                _PREREQS[entry.screen],
                entry.message,
                entry_view=entry,
                continuation=state,
            )
        if entry.screen is NavScreen.MAIN_MENU:
            return await self._load_detail(actor, state, cid)
        if entry.screen is NavScreen.ERROR and type(entry.error_code) is ErrorCode:
            code = entry.error_code
            nested = None if code is ErrorCode.INVALID_RESPONSE else entry
            return _err(code, None if code in _TERMINAL else state, nested)
        return _err(ErrorCode.INVALID_RESPONSE, state)

    async def _load_detail(self, actor: Actor, state: State, cid: str | None) -> View:
        try:
            detail = await self._detail.get_public_listing_detail(
                actor, state.listing_id, correlation_id=cid
            )
        except idc.GatewayContractError as error:
            return _detail_error(error.code, state)
        if detail is None:
            return dom.unavailable_view()
        if type(detail) is not dom.PublicListingDetail or not detail.valid_for(
            state.listing_id
        ):
            return _err(ErrorCode.INVALID_RESPONSE, state)
        return View(
            Screen.LISTING_DETAIL, "Актуальная информация об объявлении.", detail=detail
        )
