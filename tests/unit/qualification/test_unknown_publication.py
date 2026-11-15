"""Negative-only cleanup publication; modeled native FD/disk boundaries."""
from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_hub.qualification import bootstrap, deployment, locking, publication
from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical, _object, sha256
from agent_hub.qualification.publication import RootPublicationIO
from agent_hub.qualification.store import CONTROL_DIRECTORY, RootNamespace

IDENTITY = {'version': 1, 'epoch': 9, 'policy_sha256': 'a' * 64, 'state': 'ACTIVE'}


def test_unknown_control_only_closes_same_epoch_and_cannot_be_deployed_over() -> None:
    raw = deployment.held_unknown_control(_canonical(IDENTITY))
    assert _object(raw, 16384) == {**IDENTITY, 'state': 'HELD_UNKNOWN'}
    assert deployment.held_unknown_control(raw) == raw
    with pytest.raises(QualificationUnavailable, match='deployment_control_unknown'):
        deployment.invalidated_control(raw)


def test_deployment_unknown_uses_original_lease_and_exact_identity_cas(monkeypatch: pytest.MonkeyPatch) -> None:
    lease = deployment.DeploymentLease(os.getpid(), 1, cast(Any, object()), cast(Any, object()))
    control = SimpleNamespace(read=lambda *a, **kw: _canonical(IDENTITY))
    calls: list[tuple[str, bytes, bytes | None]] = []
    monkeypatch.setattr(deployment, 'require_deployment_lease', lambda: lease)
    monkeypatch.setattr(deployment, 'RootFileStore', lambda: SimpleNamespace(control=control))
    monkeypatch.setattr(deployment, 'write_deployment_file',
        lambda ns, name, raw, *, expected: calls.append((name, raw, expected)))
    lease.mark_unknown()
    assert calls == [('identity.json', _canonical({**IDENTITY, 'state': 'HELD_UNKNOWN'}), _canonical(IDENTITY))]


@pytest.mark.asyncio
async def test_preclaim_cleanup_uses_fixed_negative_intent_and_original_owner_fds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publication, 'harden_root_process', lambda: None)
    current = {'raw': _canonical(IDENTITY)}
    writes: list[tuple[str, str, bytes, bool]] = []
    requires: list[object] = []
    fsyncs: list[int] = []
    stream_read = False

    @contextmanager
    def held() -> Iterator[int]:
        yield 90002

    @contextmanager
    def leaf(name: str, *, maximum: int) -> Iterator[int]:
        nonlocal stream_read
        assert name == 'identity.json' and maximum == 16384
        stream_read = False
        yield 90001

    original_read, original_fsync = os.read, os.fsync

    def read(fd: int, count: int) -> bytes:
        nonlocal stream_read
        if fd != 90001:
            return original_read(fd, count)
        if stream_read:
            return b''
        stream_read = True
        assert len(current['raw']) <= count
        return current['raw']

    def fsync(fd: int) -> None:
        if fd not in {90001, 90002}:
            original_fsync(fd)
            return
        fsyncs.append(fd)

    class Writer:
        def __init__(self, issuer_fd: int, identity_fd: int, parent_pid: int | None) -> None:
            assert (issuer_fd, identity_fd, parent_pid) == (11, 12, None)
            self.operation_id: str | None = None

        def require(self) -> None:
            requires.append(asyncio.current_task())

        def put(self, namespace: object, name: str, raw: bytes, *, replace: bool) -> None:
            assert self.operation_id is not None
            writes.append((self.operation_id, name, raw, replace))
            current['raw'] = raw

    io = RootPublicationIO()
    monkeypatch.setattr(io, '_require_issuer', lambda: requires.append(asyncio.current_task()))
    control = SimpleNamespace(path=CONTROL_DIRECTORY,
        read=lambda *a, **kw: current['raw'], held=held, leaf=leaf)
    monkeypatch.setattr(io, '_store', SimpleNamespace(control=control))
    monkeypatch.setattr(io, '_issuer_lease', SimpleNamespace(fd=11))
    monkeypatch.setattr(bootstrap, '_Writer', Writer)
    monkeypatch.setattr(os, 'read', read)
    monkeypatch.setattr(os, 'fsync', fsync)
    lease = cast(Any, SimpleNamespace(fd=12, exclusive=True, held=True))
    token = locking._held.set(locking._Held(os.getpid(), asyncio.current_task(), True, lease))
    try:
        io.mark_cleanup_unknown()
        io.mark_cleanup_unknown()
    finally:
        locking._held.reset(token)
    expected = _canonical({**IDENTITY, 'state': 'HELD_UNKNOWN'})
    operation = sha256(b'qualification-cleanup-negative-v1\0' + _canonical(IDENTITY))
    assert writes == [(operation, 'identity.json', expected, True)]
    assert requires and all(task is asyncio.current_task() for task in requires)
    assert fsyncs == [90001, 90002]


@pytest.mark.asyncio
async def test_cleanup_unknown_without_identity_ex_cannot_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publication, 'harden_root_process', lambda: None)
    io = RootPublicationIO()
    monkeypatch.setattr(io, '_require_issuer', lambda: None)
    with pytest.raises(QualificationUnavailable, match='cleanup_identity_ex_required'):
        io.mark_cleanup_unknown()


def test_late_bootstrap_writer_cannot_clear_persisted_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    original = _canonical({**IDENTITY, 'state': 'HELD_UNKNOWN'})
    writer = bootstrap._Writer(1, 2, None)
    monkeypatch.setattr(writer, 'require', lambda: None)  # Native FD boundary model.
    monkeypatch.setattr(bootstrap, '_optional', lambda *a: original)
    with pytest.raises(QualificationUnavailable, match='bootstrap_identity_held_unknown'):
        writer.put(cast(RootNamespace, SimpleNamespace(path=CONTROL_DIRECTORY)), 'identity.json',
                   _canonical(IDENTITY), replace=True)
    assert writer.changes == {} and writer._engines == {}
