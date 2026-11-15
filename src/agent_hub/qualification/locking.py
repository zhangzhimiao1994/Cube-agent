"""Native cross-process locks; production fds come only from the root namespace."""

from __future__ import annotations

import asyncio
import ctypes
import math
import os
import time
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol, cast

from .barrier import BarrierSnapshot
from .lifecycle import _digest, _need, _object
from .store import RootFileStore


class _WindowsFunction(Protocol):
    argtypes: list[object]
    restype: object

    def __call__(self, *args: object) -> int: ...


class _WindowsKernel(Protocol):
    LockFileEx: _WindowsFunction
    UnlockFileEx: _WindowsFunction


class _WindowsCtypes(Protocol):
    def WinDLL(self, name: str, *, use_last_error: bool) -> _WindowsKernel: ...
    def get_last_error(self) -> int: ...


class _WindowsCRT(Protocol):
    def get_osfhandle(self, fd: int) -> int: ...


class _FlockModule(Protocol):
    LOCK_EX: int
    LOCK_SH: int
    LOCK_NB: int
    LOCK_UN: int

    def flock(self, fd: int, operation: int) -> None: ...


class KernelLease:
    """Lock an already-open descriptor. This is not an authorization token.

    Windows LockFileEx is used for native local contract tests; production root
    namespace authentication remains Linux-only and has no Windows UID emulation.
    """

    def __init__(self, fd: int, *, exclusive: bool, timeout_seconds: float) -> None:
        _need(
            type(timeout_seconds) in (int, float)
            and math.isfinite(timeout_seconds)
            and 0 < timeout_seconds <= 30
            and type(exclusive) is bool,
            "identity_lock_timeout",
        )
        self.fd, self.exclusive, self.timeout = fd, exclusive, timeout_seconds
        self.held = False
        self._win_state: tuple[_WindowsKernel, ctypes.Structure, int] | None = None

    def _try(self) -> bool:
        if os.name == "nt":
            import msvcrt
            from ctypes import wintypes

            class Overlapped(ctypes.Structure):
                _fields_ = [
                    ("Internal", ctypes.c_size_t),
                    ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE),
                ]

            if self._win_state is None:
                kernel = cast(_WindowsCtypes, ctypes).WinDLL(
                    "kernel32", use_last_error=True
                )
                kernel.LockFileEx.argtypes = [
                    wintypes.HANDLE,
                    wintypes.DWORD,
                    wintypes.DWORD,
                    wintypes.DWORD,
                    wintypes.DWORD,
                    ctypes.POINTER(Overlapped),
                ]
                kernel.LockFileEx.restype = wintypes.BOOL
                kernel.UnlockFileEx.argtypes = [
                    wintypes.HANDLE,
                    wintypes.DWORD,
                    wintypes.DWORD,
                    wintypes.DWORD,
                    ctypes.POINTER(Overlapped),
                ]
                kernel.UnlockFileEx.restype = wintypes.BOOL
                self._win_state = (
                    kernel,
                    Overlapped(),
                    cast(_WindowsCRT, msvcrt).get_osfhandle(self.fd),
                )
            kernel, overlapped, handle = self._win_state
            flags = 1 | (2 if self.exclusive else 0)
            if kernel.LockFileEx(
                handle, flags, 0, 0xFFFFFFFF, 0xFFFFFFFF, ctypes.byref(overlapped)
            ):
                return True
            _need(
                cast(_WindowsCtypes, ctypes).get_last_error() in {32, 33},
                "identity_lock_failed",
            )
            return False
        import fcntl

        posix = cast(_FlockModule, fcntl)
        try:
            posix.flock(
                self.fd,
                (posix.LOCK_EX if self.exclusive else posix.LOCK_SH) | posix.LOCK_NB,
            )
            return True
        except BlockingIOError:
            return False

    def acquire(self) -> None:
        _need(not self.held, "identity_lock_reentered")
        end = time.monotonic() + self.timeout
        while True:
            if self._try():
                self.held = True
                return
            _need(time.monotonic() < end, "identity_lock_timeout")
            time.sleep(0.005)

    def release(self) -> None:
        if not self.held:
            return
        if os.name == "nt":
            assert self._win_state is not None
            kernel, overlapped, handle = self._win_state
            _need(
                bool(
                    kernel.UnlockFileEx(
                        handle, 0, 0xFFFFFFFF, 0xFFFFFFFF, ctypes.byref(overlapped)
                    )
                ),
                "identity_unlock_failed",
            )
        else:
            import fcntl

            posix = cast(_FlockModule, fcntl)
            posix.flock(self.fd, posix.LOCK_UN)
        self.held = False


@dataclass(frozen=True, slots=True)
class _Held:
    pid: int
    task: object
    exclusive: bool
    lease: KernelLease


_held: ContextVar[_Held | None] = ContextVar("root_identity_kernel_fence", default=None)


class RootIdentityBackend:
    """Same-host cross-process fence authenticated by a fixed root-owned inode."""

    def __init__(self) -> None:
        self._store = RootFileStore()

    def _snapshot(self) -> BarrierSnapshot:
        value = _object(
            self._store.control.read("identity.json", maximum=16_384), 16_384
        )
        _need(
            set(value) == {"version", "epoch", "policy_sha256", "state"}
            and type(value["version"]) is int
            and value["version"] == 1,
            "identity_control",
        )
        return BarrierSnapshot(
            cast(int, value["epoch"]),
            _digest(value["policy_sha256"]),
            cast(str, value["state"]),
        )

    @asynccontextmanager
    async def _guard(self, exclusive: bool) -> AsyncIterator[BarrierSnapshot]:
        task = asyncio.current_task()
        parent = _held.get()
        if (
            parent is not None
            and parent.pid == os.getpid()
            and parent.task is task
            and parent.lease.held
        ):
            _need(not exclusive or parent.exclusive, "identity_lock_upgrade")
            yield self._snapshot()
            return
        with self._store.control.leaf("identity.lock", maximum=128) as fd:
            lease = KernelLease(fd, exclusive=exclusive, timeout_seconds=5)
            acquiring = asyncio.create_task(asyncio.to_thread(lease.acquire))
            try:
                await asyncio.shield(acquiring)
            except asyncio.CancelledError:
                try:
                    await acquiring
                finally:
                    lease.release()
                raise
            token = _held.set(_Held(os.getpid(), task, exclusive, lease))
            try:
                yield self._snapshot()
            finally:
                _held.reset(token)
                lease.release()

    def shared(self) -> AbstractAsyncContextManager[BarrierSnapshot]:
        return self._guard(False)

    def exclusive(self) -> AbstractAsyncContextManager[BarrierSnapshot]:
        return self._guard(True)
