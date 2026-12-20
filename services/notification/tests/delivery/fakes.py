"""Fake authoritative revalidation and outbound Telegram delivery ports."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import cast

from notification.delivery.application import worker_ports as wp

type RevalidateHandler = Callable[[wp.RevalidationRequest], Awaitable[object]]
type SendHandler = Callable[[wp.TelegramSendRequest], Awaitable[object]]


@dataclass
class FakeRevalidator:
    handler: RevalidateHandler
    requests: list[wp.RevalidationRequest] = field(default_factory=list)

    async def revalidate(
        self, request: wp.RevalidationRequest
    ) -> wp.RevalidationResult:
        self.requests.append(request)
        return cast(wp.RevalidationResult, await self.handler(request))


@dataclass
class FakeTelegramTransport:
    handler: SendHandler
    requests: list[wp.TelegramSendRequest] = field(default_factory=list)

    async def send(self, request: wp.TelegramSendRequest) -> wp.TelegramSendResult:
        self.requests.append(request)
        return cast(wp.TelegramSendResult, await self.handler(request))
