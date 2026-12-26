"""Composed Notification delivery runtime wiring DB, RabbitMQ, revalidation, Telegram."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Self, TextIO
from uuid import uuid4

import aio_pika
import httpx

from notification import logging as ntf_logging
from notification import runtime_lifecycle as rl
from notification.db import engine as db
from notification.delivery.application import acceptance as acc_mod
from notification.delivery.application.worker_outcomes import ProcessDeliveryResult
from notification.delivery.domain import values as v
from notification.delivery.infrastructure import (
    claims,
    consumer,
    revalidation_client,
    runner,
    uow,
)
from notification.delivery.infrastructure import telegram_transport as tt
from notification.delivery.infrastructure.consumer_types import ConsumeMessageResult
from notification.delivery.infrastructure.telegram_pacing import LocalTelegramPacer
from notification.rabbitmq.protocols import ConnectFn
from notification.runtime_settings import NotificationRuntimeSettings

__all__ = ["NotificationDeliveryRuntime", "NotificationRuntimeSettings"]


class NotificationDeliveryRuntime:
    """Lifecycle-managed composition of Notification consumer and delivery worker."""

    def __init__(
        self,
        settings: NotificationRuntimeSettings,
        *,
        clock: Callable[[], datetime] | None = None,
        pacer: LocalTelegramPacer | None = None,
        revalidation_transport: httpx.AsyncBaseTransport | None = None,
        telegram_transport: httpx.AsyncBaseTransport | None = None,
        rabbitmq_connect_fn: ConnectFn = aio_pika.connect,
        open_consumer_on_enter: bool = False,
        configure_logging: bool = False,
        log_stream: TextIO | None = None,
    ) -> None:
        v.require_type(settings, NotificationRuntimeSettings)
        clk = clock or (lambda: datetime.now(UTC))
        v.require(callable(clk))
        resolved = pacer or LocalTelegramPacer.from_settings(settings.telegram)
        v.require_type(resolved, LocalTelegramPacer)
        if configure_logging:
            ntf_logging.configure_notification_logging(
                level=settings.telegram.log_level, stream=log_stream
            )
        self._settings, self._clock, self._pacer = settings, clk, resolved
        self._state = rl.RuntimeState.IDLE
        self._close_task: asyncio.Task[Exception | None] | None = None
        self._open_consumer = open_consumer_on_enter
        self._init_adapters(
            revalidation_transport, telegram_transport, rabbitmq_connect_fn
        )

    def _init_adapters(
        self,
        reval_tr: httpx.AsyncBaseTransport | None,
        tg_tr: httpx.AsyncBaseTransport | None,
        connect_fn: ConnectFn,
    ) -> None:
        s, clk = self._settings, self._clock
        self._engine = db.create_notification_database_engine(s.database)
        self._sessions = db.create_notification_session_factory(self._engine)
        uows = partial(uow.PostgresNotificationDeliveryUnitOfWork, self._sessions)
        acceptance = acc_mod.NotificationDeliveryAcceptanceService(
            uows, clock=clk, job_id_factory=lambda: v.NotificationJobId(uuid4())
        )
        self._revalidator = revalidation_client.HttpMarketplaceRevalidationClient(
            s.marketplace, clock=clk, transport=reval_tr
        )
        self._telegram = tt.HttpTelegramDeliveryTransport(
            s.telegram, pacer=self._pacer, clock=clk, transport=tg_tr
        )
        self._consumer = consumer.RabbitMQNotificationConsumer(
            s.rabbitmq, acceptance, uows, clock=clk, connect_fn=connect_fn
        )
        self._claim_store = claims.PostgresDeliveryClaimStore(self._sessions)
        self._raw_tr = (reval_tr, tg_tr)
        self._runner = self.create_worker_runner(s.worker_id)

    def __repr__(self) -> str:
        return "NotificationDeliveryRuntime(<redacted>)"

    @property
    def pacer(self) -> LocalTelegramPacer:
        return self._pacer

    @property
    def telegram_transport(self) -> tt.HttpTelegramDeliveryTransport:
        return self._telegram

    def _require_open(self) -> None:
        if self._state not in {rl.RuntimeState.IDLE, rl.RuntimeState.OPEN}:
            raise RuntimeError("Notification delivery runtime is not open")

    def create_worker_runner(
        self, worker_id: str
    ) -> runner.PostgresDeliveryWorkerRunner:
        self._require_open()
        return runner.PostgresDeliveryWorkerRunner(
            store=self._claim_store,
            revalidator=self._revalidator,
            transport=self._telegram,
            worker_id=worker_id,
            clock=self._clock,
            attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
            lease_duration=self._settings.lease_duration,
            attempt_lease_duration=self._settings.attempt_lease_duration,
        )

    async def _enter_steps(self, late: list[rl.AsyncCloser]) -> None:
        err = "Notification delivery runtime closed during startup"
        steps = [
            (self._revalidator.__aenter__, self._revalidator.aclose, self._raw_tr[0]),
            (self._telegram.__aenter__, self._telegram.aclose, self._raw_tr[1]),
        ]
        if self._open_consumer:
            steps.append((self._consumer.open, self._consumer.aclose, None))
        for opener, closer, raw in steps:
            if self._state is not rl.RuntimeState.ENTERING:
                raise RuntimeError(err)
            try:
                await opener()
            finally:
                if self._state is not rl.RuntimeState.ENTERING:
                    late.extend((closer, raw.aclose) if raw is not None else (closer,))
        if self._state is not rl.RuntimeState.ENTERING:
            raise RuntimeError(err)

    async def __aenter__(self) -> Self:
        if self._state is not rl.RuntimeState.IDLE:
            raise RuntimeError("Notification delivery runtime cannot be entered")
        self._state = rl.RuntimeState.ENTERING
        late: list[rl.AsyncCloser] = []
        try:
            await self._enter_steps(late)
        except BaseException:
            await rl.abort_startup(
                lambda: self._close(suppress_error=True), tuple(reversed(late))
            )
            raise
        self._state = rl.RuntimeState.OPEN
        return self

    async def __aexit__(self, exc_type: object, *_args: object) -> None:
        await self._close(suppress_error=exc_type is not None)

    async def aclose(self) -> None:
        await self._close(suppress_error=False)

    async def _close(self, *, suppress_error: bool) -> None:
        if self._state is rl.RuntimeState.CLOSED:
            return
        self._state = rl.RuntimeState.CLOSING
        if self._close_task is None:
            closers = (
                self._consumer.aclose,
                self._telegram.aclose,
                self._revalidator.aclose,
                self._engine.dispose,
            )
            self._close_task = asyncio.create_task(
                rl.run_all_closers(
                    closers, lambda: setattr(self, "_state", rl.RuntimeState.CLOSED)
                )
            )
        cancelled, error = await rl.await_shielded_close(self._close_task)
        if cancelled is not None:
            raise cancelled
        if error is not None and not suppress_error:
            raise error

    async def check_dependencies(self) -> None:
        self._require_open()
        await db.check_notification_database_connection(self._engine)
        await self._consumer.open()

    async def run_consumer_until_stopped(self, *, stop_event: asyncio.Event) -> None:
        self._require_open()
        if not isinstance(stop_event, asyncio.Event):
            raise TypeError("Expected asyncio.Event")
        await self._consumer.run_until_stopped(stop_event=stop_event)

    async def consume_once(self) -> ConsumeMessageResult:
        self._require_open()
        return await self._consumer.consume_once()

    async def run_delivery_batch(
        self, *, limit: int = 20
    ) -> tuple[ProcessDeliveryResult, ...]:
        self._require_open()
        return await self._runner.run_batch(limit=limit)

    async def recover_interrupted(
        self, *, limit: int = 20
    ) -> tuple[ProcessDeliveryResult, ...]:
        self._require_open()
        return await self._runner.recover_interrupted(limit=limit)
