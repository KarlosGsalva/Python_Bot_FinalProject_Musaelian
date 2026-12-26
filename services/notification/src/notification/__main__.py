"""Runnable CLI entrypoint for the Notification consumer and delivery worker."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from typing import Protocol, TextIO

from notification.delivery.infrastructure.consumer_types import (
    TRANSIENT_STORAGE_FAILURE,
    ConsumerBackoffPolicy,
    wait_or_stop,
)
from notification.delivery.infrastructure.runner import is_transient_storage_error
from notification.runtime import (
    NotificationDeliveryRuntime,
    NotificationRuntimeSettings,
)

_STARTUP_FAILED = "NOTIFICATION_STARTUP_FAILED"
_RUNTIME_FAILED = "NOTIFICATION_RUNTIME_FAILED"
_LOGGER_NAME = "notification.runtime"
_BATCH_LIMIT = 20
_THIRD_PARTY_LOGGERS = "aio_pika aiormq pamqp httpx httpcore sqlalchemy psycopg".split()

type _SleepFn = Callable[[float, asyncio.Event], Awaitable[None]]


class _WorkerRuntime(Protocol):
    async def __aenter__(self) -> object: ...
    async def __aexit__(
        self, exc_type: object, exc: object, tb: object, /
    ) -> object: ...
    async def check_dependencies(self) -> None: ...
    async def run_consumer_until_stopped(
        self, *, stop_event: asyncio.Event
    ) -> None: ...
    async def recover_interrupted(self, *, limit: int = 20) -> tuple[object, ...]: ...
    async def run_delivery_batch(self, *, limit: int = 20) -> tuple[object, ...]: ...


type _RuntimeFactory = Callable[[NotificationRuntimeSettings, TextIO], _WorkerRuntime]


def _silence_third_party_last_resort() -> None:
    for name in _THIRD_PARTY_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(h, logging.NullHandler) for h in logger.handlers):
            logger.addHandler(logging.NullHandler())


def _log_runtime(level: int, code: str) -> None:
    with suppress(Exception):
        logging.getLogger(_LOGGER_NAME).log(
            level, "outcome_code=%s", code, extra={"outcome_code": code}
        )


def _report_runtime_failure(err_stream: TextIO) -> int:
    _log_runtime(logging.ERROR, _RUNTIME_FAILED)
    print(_RUNTIME_FAILED, file=err_stream)
    return 1


async def _await_task_shielded(task: asyncio.Task[object]) -> tuple[bool, bool]:
    current = asyncio.current_task()
    base = current.cancelling() if current is not None else 0
    outer_cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done() or (current is not None and current.cancelling() > base):
                outer_cancelled = True
        except BaseException:
            break
    return (not task.cancelled()) and (task.exception() is not None), outer_cancelled


async def _cancel_and_drain(
    tasks: tuple[asyncio.Task[object], ...],
) -> tuple[bool, bool]:
    for task in tasks:
        if not task.done():
            task.cancel()
    any_error = outer_cancelled = False
    for task in tasks:
        err, cancelled = await _await_task_shielded(task)
        any_error = any_error or err
        outer_cancelled = outer_cancelled or cancelled
    return any_error, outer_cancelled


async def _run_delivery_worker_loop(
    runtime: _WorkerRuntime,
    *,
    stop_event: asyncio.Event,
    backoff: ConsumerBackoffPolicy,
    sleep_fn: _SleepFn,
) -> None:
    failures = 0
    while not stop_event.is_set():
        try:
            recovered = await runtime.recover_interrupted(limit=_BATCH_LIMIT)
            if stop_event.is_set():
                break
            processed = await runtime.run_delivery_batch(limit=_BATCH_LIMIT)
        except Exception as exc:
            if not is_transient_storage_error(exc):
                raise
            failures += 1
            _log_runtime(logging.WARNING, TRANSIENT_STORAGE_FAILURE)
            if stop_event.is_set():
                break
            await sleep_fn(backoff.delay_for_failure(failures), stop_event)
            continue
        failures = 0
        if not recovered and not processed:
            await sleep_fn(backoff.idle_poll_seconds, stop_event)


async def _supervise_loops(
    runtime: _WorkerRuntime,
    *,
    stop_event: asyncio.Event,
    backoff: ConsumerBackoffPolicy,
    sleep_fn: _SleepFn,
) -> bool:
    consumer = asyncio.create_task(
        runtime.run_consumer_until_stopped(stop_event=stop_event),
        name="notification-consumer",
    )
    worker = asyncio.create_task(
        _run_delivery_worker_loop(
            runtime, stop_event=stop_event, backoff=backoff, sleep_fn=sleep_fn
        ),
        name="notification-worker",
    )
    stop: asyncio.Task[object] = asyncio.create_task(
        stop_event.wait(), name="notification-stop"
    )
    premature_exit = outer_cancelled = False
    try:
        done, _ = await asyncio.wait(
            {consumer, worker, stop}, return_when=asyncio.FIRST_COMPLETED
        )
        premature_exit = (not stop_event.is_set()) and (
            consumer in done or worker in done
        )
    except asyncio.CancelledError:
        outer_cancelled = True
    stop_event.set()
    loop_error, drain_cancelled = await _cancel_and_drain((consumer, worker, stop))
    failed = premature_exit or loop_error
    if (outer_cancelled or drain_cancelled) and not failed:
        raise asyncio.CancelledError
    return failed


@contextmanager
def _signal_handlers(stop_event: asyncio.Event, *, enabled: bool) -> Generator[None]:
    if not enabled:
        yield
        return
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop_event.set)
            installed.append(sig)
    try:
        yield
    finally:
        for sig in installed:
            with suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)


async def run_notification_worker(
    runtime: _WorkerRuntime,
    *,
    stop_event: asyncio.Event | None = None,
    backoff: ConsumerBackoffPolicy | None = None,
    sleep_fn: _SleepFn = wait_or_stop,
    err_stream: TextIO | None = None,
    install_signals: bool = True,
) -> int:
    resolved_stop = asyncio.Event() if stop_event is None else stop_event
    resolved_backoff = ConsumerBackoffPolicy() if backoff is None else backoff
    resolved_err = sys.stderr if err_stream is None else err_stream
    started = False
    with _signal_handlers(resolved_stop, enabled=install_signals):
        try:
            async with runtime:
                await runtime.check_dependencies()
                started = True
                failed = await _supervise_loops(
                    runtime,
                    stop_event=resolved_stop,
                    backoff=resolved_backoff,
                    sleep_fn=sleep_fn,
                )
        except Exception:
            if started:
                return _report_runtime_failure(resolved_err)
            print(_STARTUP_FAILED, file=resolved_err)
            return 1
    return _report_runtime_failure(resolved_err) if failed else 0


def _default_runtime(
    settings: NotificationRuntimeSettings, log_stream: TextIO
) -> NotificationDeliveryRuntime:
    return NotificationDeliveryRuntime(
        settings,
        open_consumer_on_enter=True,
        configure_logging=True,
        log_stream=log_stream,
    )


def main(
    *,
    environ: Mapping[str, str] | None = None,
    log_stream: TextIO | None = None,
    err_stream: TextIO | None = None,
    runtime_factory: _RuntimeFactory | None = None,
) -> int:
    resolved_env = os.environ if environ is None else environ
    resolved_out = sys.stdout if log_stream is None else log_stream
    resolved_err = sys.stderr if err_stream is None else err_stream
    try:
        settings = NotificationRuntimeSettings.from_env(resolved_env)
    except ValueError as error:
        print(error, file=resolved_err)
        return 1
    _silence_third_party_last_resort()
    factory = _default_runtime if runtime_factory is None else runtime_factory
    try:
        runtime = factory(settings, resolved_out)
    except Exception:
        print(_STARTUP_FAILED, file=resolved_err)
        return 1
    try:
        return asyncio.run(run_notification_worker(runtime, err_stream=resolved_err))
    except KeyboardInterrupt, asyncio.CancelledError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
