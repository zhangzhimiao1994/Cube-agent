"""One fsync-failure scenario for both fixed negative marker entry points."""
from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_hub.qualification import bootstrap, deployment, locking, publication
from agent_hub.qualification.lifecycle import _canonical
from agent_hub.qualification.store import CONTROL_DIRECTORY


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['parent', 'service'])
async def test_identical_hold_cannot_confirm_after_parent_fsync_failure(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _canonical({'version': 1, 'epoch': 1, 'policy_sha256': 'a' * 64, 'state': 'HELD_UNKNOWN'})
    fsyncs: list[int] = []
    stream = {'read': False}
    fault = {'pending': True}

    @contextmanager
    def held() -> Iterator[int]:
        yield 18

    @contextmanager
    def leaf(name: str, *, maximum: int) -> Iterator[int]:
        assert name == 'identity.json' and maximum == 16384
        stream['read'] = False
        yield 17

    original_read, original_fsync = os.read, os.fsync

    def read(fd: int, count: int) -> bytes:
        if fd != 17:
            return original_read(fd, count)
        if stream['read']:
            return b''
        stream['read'] = True
        return raw

    def fsync(fd: int) -> None:
        if fd not in {17, 18}:
            original_fsync(fd)
            return
        fsyncs.append(fd)
        if fd == 18 and fault['pending']:
            fault['pending'] = False
            raise OSError('modeled parent fsync failure')

    control = SimpleNamespace(path=CONTROL_DIRECTORY, read=lambda *a, **kw: raw, held=held, leaf=leaf)
    monkeypatch.setattr(os, 'read', read)
    monkeypatch.setattr(os, 'fsync', fsync)
    monkeypatch.setattr(publication, 'harden_root_process', lambda: None)
    monkeypatch.setattr(deployment, 'RootFileStore', lambda: SimpleNamespace(control=control))
    lease = deployment.DeploymentLease(os.getpid(), 1, cast(Any, object()), cast(Any, object()))
    monkeypatch.setattr(deployment, 'require_deployment_lease', lambda: lease)
    io = publication.RootPublicationIO()
    monkeypatch.setattr(io, '_store', SimpleNamespace(control=control))
    monkeypatch.setattr(io, '_require_issuer', lambda: None)
    monkeypatch.setattr(io, '_issuer_lease', SimpleNamespace(fd=10))
    monkeypatch.setattr(bootstrap, '_Writer', lambda *a: SimpleNamespace(require=lambda: None))
    identity = cast(Any, SimpleNamespace(fd=11, held=True, exclusive=True))
    token = locking._held.set(locking._Held(os.getpid(), asyncio.current_task(), True, identity))
    marker = lease.mark_unknown if kind == 'parent' else io.mark_cleanup_unknown
    try:
        with pytest.raises(OSError, match='modeled parent fsync failure'):
            marker()
        assert fsyncs == [17, 18]
        marker()
        assert fsyncs == [17, 18, 17, 18]
    finally:
        locking._held.reset(token)
