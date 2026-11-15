"""Identity mutation fence without importing runtime assembly during config bootstrap."""
from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import wraps

from .locking import RootIdentityBackend
from .store import RootFileStore


def installation_required() -> bool:
    """Read reserved root namespace, never an application/tenant boolean."""
    if sys.platform != "linux":
        return False  # No Linux root trust emulation; broker qualification stays unavailable.
    import os
    from pathlib import Path

    from .store import RootNamespace, check_directory
    with RootNamespace(Path("/etc")).held() as parent:
        try:
            directory = os.stat("agent-hub", dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return False
        check_directory(directory)
    store = RootFileStore()
    with store.evidence.held() as parent:
        found = False
        for name in ("review-qualification-installation.json", "review-qualification-required"):
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
                found = True
            except FileNotFoundError:
                pass
        return found


@asynccontextmanager
async def identity_change_guard() -> AsyncIterator[None]:
    if not installation_required():
        yield
        return
    # Missing/corrupt installation or control is not a legacy escape hatch.
    RootFileStore().installation()
    async with RootIdentityBackend().exclusive():
        yield



def identity_mutation[**P, R](function: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    @wraps(function)
    async def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
        async with identity_change_guard():
            return await function(*args, **kwargs)
    return guarded


def identity_admin_mutation[**P, R](function: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Only semantic system-settings writes, never ordinary audit/log records."""
    import inspect
    signature = inspect.signature(function)
    @wraps(function)
    async def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
        bound = signature.bind(*args, **kwargs).arguments
        target = bound.get("kind") == "setting" and bound.get("resource_id") == "system"
        for field in ("upserts", "deletes"):
            for item in bound.get(field, ()):
                target = target or item[0:2] == ("setting", "system")
        if target:
            async with identity_change_guard():
                return await function(*args, **kwargs)
        return await function(*args, **kwargs)
    return guarded
