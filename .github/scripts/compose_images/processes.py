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
        self.cancel_end = float("inf")
        self.cleaning = False
        self.reap_state = "IDLE"
        self.end = time.monotonic() + 90
        self.previous: dict[int, signal.Handlers | object] = {}
        self.prior_reaper = ctypes.c_int()

    def cancel(self, signum: int, _frame: FrameType | None) -> None:
        if not self.signum:
            self.signum = signum
            self.cancel_end = time.monotonic() + 7

    def check(self, deadline: float | None = None) -> None:
        if self.signum and (not self.cleaning or time.monotonic() >= self.cancel_end):
            raise Cancelled(self.signum)
        now = time.monotonic()
        if deadline is not None and now >= min(deadline, self.cancel_end - 2.3):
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

    @staticmethod
    def _exited(proc: subprocess.Popen[bytes]) -> bool:
        # Keep the leader waitable until all descendants are reconciled. Its PID
        # and process group cannot be recycled while it remains our zombie.
        return (
            os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            is not None
        )

    def _stop(self, proc: subprocess.Popen[bytes]) -> None:
        for sig, duration in ((signal.SIGTERM, 0.3), (signal.SIGKILL, 2.0)):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                pass
            until = min(self.cancel_end, time.monotonic() + duration)
            while time.monotonic() < until:
                for pid in self._children() - {proc.pid}:
                    if not os.waitpid(pid, os.WNOHANG)[0]:
                        os.kill(pid, sig)
                if self._exited(proc) and self._children() <= {proc.pid}:
                    proc.wait()
                    try:
                        os.waitpid(-1, os.WNOHANG)
                    except ChildProcessError:
                        return
                    raise Failure("unreconciled adopted child")
                time.sleep(0.01)
        raise Failure("could not reconcile owned command descendants")

    def _finish(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            self._stop(proc)
        except BaseException:
            self.reap_state = "REAP_FAILED"
            raise
        self.reap_state = "IDLE"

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
        if self.reap_state != "IDLE":
            raise Failure("command reconciliation incomplete")
        deadline = min(
            self.end - 3.0, self.cancel_end - 2.3, time.monotonic() + timeout
        )
        self.check(deadline)
        files = ExitStack()
        with self.reconcile_after(files.close, "command temporary cleanup failed"):
            inp = files.enter_context(TemporaryFile(dir="/tmp"))
            out = files.enter_context(TemporaryFile(dir="/tmp"))
            err = files.enter_context(TemporaryFile(dir="/tmp"))
            inp.write(data)
            inp.seek(0)
            self.check(deadline)
            self.reap_state = "ACTIVE"
            try:
                proc = subprocess.Popen(
                    args,
                    cwd=cwd,
                    env=env,
                    stdin=inp,
                    stdout=out,
                    stderr=err,
                    start_new_session=True,
                )
            except OSError:
                self.reap_state = "IDLE" if not self._children() else "REAP_FAILED"
                raise
            with self.reconcile_after(
                lambda: self._finish(proc), "owned command reconciliation failed"
            ):
                while not self._exited(proc):
                    self.check(deadline)
                    time.sleep(0.01)
                self.check(deadline)
                if self._children() - {proc.pid}:
                    raise Failure("command left descendants")
                status = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
                assert status is not None
                code = (
                    status.si_status
                    if status.si_code == os.CLD_EXITED
                    else -status.si_status
                )
                if code != 0 and expected_error is None:
                    raise Failure(f"command failed (status {code})")
                if out.tell() + err.tell() > 32 * 1024 * 1024:
                    raise Failure("unexpected command output size")
                out.seek(0)
                err.seek(0)
                if expected_error is not None:
                    if code != 1 or expected_error not in err.read():
                        raise Failure("missing expected configuration rejection")
                    return b""
                return out.read()
