"""Bounded Linux process-group supervision for offline verification commands."""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryFile
from types import FrameType, TracebackType
from typing import Self


class Failure(Exception):
    """Sanitized failure; do not expose raw child output."""


class Cancelled(Failure):
    def __init__(self, signum: int) -> None:
        super().__init__("verification cancelled")
        self.status = 128 + signum


class Supervisor:
    def __init__(self) -> None:
        self.signum = 0
        self.end = time.monotonic() + 90
        self.previous: dict[int, signal.Handlers | object] = {}
        self.prior_reaper = ctypes.c_int()

    def cancel(self, signum: int, _frame: FrameType | None) -> None:
        self.signum = self.signum or signum

    def check(self, deadline: float | None = None) -> None:
        if self.signum:
            raise Cancelled(self.signum)
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            raise Failure("command timed out")
        if now >= self.end:
            raise Failure("verification deadline expired")

    @contextmanager
    def reconcile_after(
        self, cleanup: Callable[[], None], message: str
    ) -> Generator[None]:
        """Retain the primary failure or cancellation, and report failed cleanup."""
        primary: BaseException | None = None
        try:
            yield
        except BaseException as error:
            primary = error
            raise
        finally:
            try:
                cleanup()
            except Exception:
                print(message)
                if primary is not None:
                    raise primary from None
                self.check()
                raise Failure(message) from None
            if primary is None:
                self.check()

    def __enter__(self) -> Self:
        if self._children():
            raise Failure("supervisor requires exclusive child ownership")
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(37, ctypes.byref(self.prior_reaper), 0, 0, 0) != 0:
            raise Failure("cannot inspect child subreaper")
        if libc.prctl(36, 1, 0, 0, 0) != 0:
            raise Failure("cannot supervise child processes")
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.previous[sig] = signal.signal(sig, self.cancel)
        return self

    def __exit__(
        self,
        exc: type[BaseException] | None,
        value: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        for sig, old in self.previous.items():
            signal.signal(sig, old)  # ty: ignore[invalid-argument-type]
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, self.prior_reaper.value, 0, 0, 0) != 0 and not exc:
            raise Failure("cannot restore child subreaper")
        if not exc:
            self.check()

    @staticmethod
    def _alive(group: int) -> bool:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return False
        return True

    @staticmethod
    def _children() -> set[int]:
        return set(
            map(
                int, Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()
            )
        )

    def _stop(self, proc: subprocess.Popen[bytes]) -> None:
        for sig, duration in ((signal.SIGTERM, 0.3), (signal.SIGKILL, 2.0)):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                pass
            until = time.monotonic() + duration
            while time.monotonic() < until:
                proc.poll()
                for pid in self._children() - {proc.pid}:
                    if not os.waitpid(pid, os.WNOHANG)[0]:
                        os.kill(pid, sig)
                if (
                    proc.returncode is not None
                    and not self._children()
                    and not self._alive(proc.pid)
                ):
                    return
                time.sleep(0.01)
        raise Failure("could not reconcile owned command descendants")

    def run(
        self,
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        data: bytes = b"",
        timeout: float = 25,
        expected_error: bytes | None = None,
    ) -> bytes:
        # The command timeout limits ordinary work; reserve three seconds of
        # the aggregate budget for the independently bounded 2.3s reconciliation.
        deadline = min(self.end - 3.0, time.monotonic() + timeout)
        self.check(deadline)
        files = ExitStack()
        with self.reconcile_after(files.close, "command temporary cleanup failed"):
            inp = files.enter_context(TemporaryFile(dir="/tmp"))
            out = files.enter_context(TemporaryFile(dir="/tmp"))
            err = files.enter_context(TemporaryFile(dir="/tmp"))
            inp.write(data)
            inp.seek(0)
            self.check(deadline)
            proc = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                stdin=inp,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
            with self.reconcile_after(
                lambda: self._stop(proc), "owned command reconciliation failed"
            ):
                while proc.poll() is None:
                    self.check(deadline)
                    time.sleep(0.01)
                self.check(deadline)
                if self._children() or self._alive(proc.pid):
                    raise Failure("command left descendants")
                if proc.returncode != 0 and expected_error is None:
                    raise Failure(f"command failed (status {proc.returncode})")
                if out.tell() + err.tell() > 32 * 1024 * 1024:
                    raise Failure("unexpected command output size")
                out.seek(0)
                err.seek(0)
                if expected_error is not None:
                    if proc.returncode != 1 or expected_error not in err.read():
                        raise Failure("missing expected configuration rejection")
                    return b""
                return out.read()
