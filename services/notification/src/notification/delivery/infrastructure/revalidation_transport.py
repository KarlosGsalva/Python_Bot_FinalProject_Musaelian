"""Bounded streaming reads and cancellation-safe response cleanup for HTTPX."""

import asyncio
from contextlib import suppress

import httpx

_PENDING_CLOSES: set[asyncio.Task[None]] = set()


def _detach_close(task: asyncio.Task[None]) -> None:
    _PENDING_CLOSES.add(task)

    def _done(done: asyncio.Task[None]) -> None:
        _PENDING_CLOSES.discard(done)
        if not done.cancelled():
            with suppress(BaseException):
                done.exception()

    task.add_done_callback(_done)
    task.cancel()


async def discard_redirect_target(response: httpx.Response) -> None:
    if response.is_redirect:
        response.headers.pop("location", None)


async def read_bounded_raw(response: httpx.Response, max_bytes: int) -> bytes | None:
    if response.is_stream_consumed:
        return response.content if len(response.content) <= max_bytes else None
    if not isinstance(response.stream, httpx.AsyncByteStream):
        raise RuntimeError("Expected async response stream")
    buf = bytearray()
    async for chunk in response.stream:
        if chunk:
            if len(buf) + len(chunk) > max_bytes:
                return None
            buf.extend(chunk)
    return bytes(buf)


class ShieldedResponseCloser:
    """Single-flight bounded response closer safe across explicit and auto-close."""

    def __init__(self, response: httpx.Response, timeout: float) -> None:
        self._orig_aclose = response.aclose
        self._timeout = timeout
        self._task: asyncio.Task[None] | None = None
        self._deadline = 0.0
        self._detached = False

    async def close(self) -> None:
        if self._detached:
            return
        loop = asyncio.get_running_loop()
        if self._task is None:
            self._task = asyncio.ensure_future(self._orig_aclose())
            self._deadline = loop.time() + self._timeout
        task = self._task
        cancelled = await self._await_task(task)
        if task.done() and not task.cancelled():
            with suppress(Exception):
                task.exception()
        if cancelled is not None:
            raise cancelled

    async def _await_task(
        self, task: asyncio.Task[None]
    ) -> asyncio.CancelledError | None:
        loop = asyncio.get_running_loop()
        current = asyncio.current_task()
        base = current.cancelling() if current is not None else 0
        cancelled: asyncio.CancelledError | None = None
        while not task.done():
            try:
                async with asyncio.timeout(max(0.0, self._deadline - loop.time())):
                    await asyncio.shield(task)
            except TimeoutError:
                self._detached = True
                _detach_close(task)
                break
            except asyncio.CancelledError as exc:
                if not task.done() or (
                    current is not None and current.cancelling() > base
                ):
                    cancelled = cancelled or exc
            except Exception:
                break
        return cancelled
