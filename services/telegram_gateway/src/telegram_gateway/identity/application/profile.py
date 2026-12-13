"""Profile interactions through the authenticated Gateway port."""

from collections.abc import Callable
from functools import partial

from telegram_gateway.identity import profile_contract as contract
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.domain import profile_navigation as nav

Edit = contract.GatewayProfileUpdateRequest
Disclosure = contract.GatewayDisclosureRequest
Legal = contract.GatewayLegalRecordsUpdateRequest
type Change = Edit | Legal | Disclosure


class ProfileInteractionService:
    def __init__(
        self, port: contract.ProfileGatewayPort, *, required_disclosure_version: str
    ) -> None:
        self._port = port
        self._version = contract.normalize_single_line(required_disclosure_version)

    async def _run(
        self,
        actor: Actor,
        cid: str | None,
        change: Callable[[], Change] | None = None,
        field: nav.ProfileField | None = None,
    ) -> nav.ProfileView:
        if not isinstance(actor, Actor):
            return nav.build_profile_error_view(ErrorCode.ACTOR_MISMATCH)
        try:
            request = change() if change else None
            if field and request == Edit():
                raise ValueError("A field edit cannot omit its value")
        except ValueError:
            if field:
                return nav.build_field_correction_view(field)
            return nav.build_profile_error_view(ErrorCode.VALIDATION_ERROR)
        try:
            profile = await self._send(actor, request, cid)
        except GatewayContractError as error:
            return nav.build_profile_error_view(error.code)
        notice = "Изменения сохранены." if request else None
        return nav.build_profile_view(
            profile, notice=notice, required_disclosure_version=self._version
        )

    async def _send(
        self, actor: Actor, request: Change | None, cid: str | None
    ) -> contract.GatewayProfile:
        if request is None:
            return await self._port.get_profile(actor, correlation_id=cid)
        if isinstance(request, Edit):
            return await self._port.update_profile(actor, request, correlation_id=cid)
        if isinstance(request, Legal):
            return await self._port.update_legal_records(
                actor, request, correlation_id=cid
            )
        return await self._port.record_direct_contact_disclosure(
            actor, request, correlation_id=cid
        )

    async def open_profile(
        self, actor: Actor, *, correlation_id: str | None = None
    ) -> nav.ProfileView:
        return await self._run(actor, correlation_id)

    async def update_display_name(
        self, actor: Actor, display_name: str, *, correlation_id: str | None = None
    ) -> nav.ProfileView:
        change = partial(Edit, display_name)
        return await self._run(actor, correlation_id, change, "display_name")

    async def update_phone(
        self, actor: Actor, phone: str | None, *, correlation_id: str | None = None
    ) -> nav.ProfileView:
        change = partial(Edit, phone=phone)
        return await self._run(actor, correlation_id, change, "phone")

    async def update_email(
        self, actor: Actor, email: str | None, *, correlation_id: str | None = None
    ) -> nav.ProfileView:
        change = partial(Edit, email=email)
        return await self._run(actor, correlation_id, change, "email")

    async def renew_legal_records(
        self,
        actor: Actor,
        *,
        accepted_terms_version: str,
        acknowledged_privacy_notice_version: str,
        correlation_id: str | None = None,
    ) -> nav.ProfileView:
        terms, privacy = accepted_terms_version, acknowledged_privacy_notice_version
        if not isinstance(terms, str) or not isinstance(privacy, str):
            return nav.build_profile_error_view(ErrorCode.VALIDATION_ERROR)
        return await self._run(actor, correlation_id, partial(Legal, terms, privacy))

    async def withdraw_legal_records(
        self,
        actor: Actor,
        *,
        withdraw_terms: bool = False,
        withdraw_privacy: bool = False,
        correlation_id: str | None = None,
    ) -> nav.ProfileView:
        if type(withdraw_terms) is not bool or type(withdraw_privacy) is not bool:
            return nav.build_profile_error_view(ErrorCode.VALIDATION_ERROR)
        terms = None if withdraw_terms else contract.GATEWAY_UNSET
        privacy = None if withdraw_privacy else contract.GATEWAY_UNSET
        return await self._run(actor, correlation_id, partial(Legal, terms, privacy))

    async def set_direct_contact_disclosure(
        self,
        actor: Actor,
        *,
        grant: bool,
        version: str | None = None,
        correlation_id: str | None = None,
    ) -> nav.ProfileView:
        if type(grant) is not bool:
            return nav.build_profile_error_view(ErrorCode.VALIDATION_ERROR)
        actions = contract.GatewayDisclosureAction
        action = actions.GRANTED if grant else actions.WITHDRAWN
        policy = self._version if version is None else version
        change = partial(Disclosure, action, policy)
        return await self._run(actor, correlation_id, change)
