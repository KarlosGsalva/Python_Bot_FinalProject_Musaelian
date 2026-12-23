"""Single-flight shielded async resource cleanup for Notification runtime."""

import asyncio
from collections.abc import Awaitable, Callable
from enum import StrEnum

type AsyncCloser = Callable[[], Awaitable[object]]


class RuntimeState(StrEnum):
    IDLE = "idle"
    ENTERING = "entering"
    OPEN = "open"
    CLOSING = "closing"
    CLOSED = "closed"


async def run_all_closers(
    closers: tuple[AsyncCloser, ...], on_done: Callable[[], None]
) -> Exception | None:
    """Attempt every closer in order, recording the first failure."""
    first_error: Exception | None = None
    try:
        for closer in closers:
            try:
                await closer()
            except asyncio.CancelledError:
                first_error = first_error or RuntimeError("Runtime cleanup cancelled")
            except Exception as exc:
                first_error = first_error or exc
    finally:
        on_done()
    return first_error


async def await_shielded_close(
    task: asyncio.Task[Exception | None],
) -> tuple[asyncio.CancelledError | None, Exception | None]:
    """Await shared cleanup to completion while preserving caller cancellation."""
    current = asyncio.current_task()
    base = current.cancelling() if current is not None else 0
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if not task.done() or (current is not None and current.cancelling() > base):
                cancelled = cancelled or exc
            else:
                break
    if task.cancelled():
        return cancelled, RuntimeError("Runtime cleanup cancelled unexpectedly")
    return cancelled, task.result()


async def abort_startup(
    close_fn: AsyncCloser, late_closers: tuple[AsyncCloser, ...]
) -> None:
    """Await runtime close and shield-clean resources acquired after shutdown began."""
    cancel: asyncio.CancelledError | None = None
    try:
        await close_fn()
    except asyncio.CancelledError as exc:
        cancel = exc
    if late_closers:
        task = asyncio.create_task(run_all_closers(late_closers, lambda: None))
        c2, _ = await await_shielded_close(task)
        cancel = cancel or c2
    if cancel is not None:
        raise cancel
