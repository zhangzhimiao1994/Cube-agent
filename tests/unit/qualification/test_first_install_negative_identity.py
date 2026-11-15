"""First-install negative identity initialization, modeled Root IO only."""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_hub.qualification import deployment
from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical, _object


def setup(monkeypatch: pytest.MonkeyPatch, initial: bytes | None) -> tuple[deployment.DeploymentLease, dict[str, bytes | None], list[bytes]]:
    state = {'raw': initial}
    writes: list[bytes] = []
    lease = deployment.DeploymentLease(os.getpid(), 1, cast(Any, object()), cast(Any, object()))

    def read(name: str, *, maximum: int) -> bytes:
        assert name == 'identity.json' and maximum == 16384
        raw = state['raw']
        if raw is None:
            # Real RootNamespace.leaf translates missing open into this code.
            raise QualificationUnavailable('root_leaf_unavailable')
        return raw

    @contextmanager
    def held() -> Iterator[int]:
        yield 917  # Only the actual Root dirfd boundary is modeled.

    original_stat = os.stat

    def metadata(path: object, *args: Any, **kwargs: Any) -> Any:
        if path == 'identity.json' and kwargs.get('dir_fd') == 917:
            assert kwargs.get('follow_symlinks') is False
            if state['raw'] is None:
                raise FileNotFoundError
            return SimpleNamespace()
        return original_stat(cast(Any, path), *args, **kwargs)

    monkeypatch.setattr(os, 'stat', metadata)
    control = SimpleNamespace(read=read, held=held)

    def write(namespace: object, name: str, raw: bytes, *, expected: bytes | None) -> None:
        assert namespace is control and name == 'identity.json' and state['raw'] == expected
        writes.append(raw)
        state['raw'] = raw

    monkeypatch.setattr(deployment, 'require_deployment_lease', lambda: lease)
    monkeypatch.setattr(deployment, 'RootFileStore', lambda: SimpleNamespace(control=control))
    monkeypatch.setattr(deployment, 'write_deployment_file', write)
    return lease, state, writes


def test_real_first_install_absence_can_be_marked_unknown_before_any_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    lease, state, writes = setup(monkeypatch, None)
    lease.ensure_negative_identity(policy_sha256='a' * 64, epoch=1)
    assert _object(cast(bytes, state['raw']), 16384) == {
        'version': 1, 'epoch': 1, 'policy_sha256': 'a' * 64, 'state': 'REQUALIFICATION_REQUIRED'}
    lease.mark_unknown()
    assert _object(cast(bytes, state['raw']), 16384) == {
        'version': 1, 'epoch': 1, 'policy_sha256': 'a' * 64, 'state': 'HELD_UNKNOWN'}
    assert len(writes) == 2


@pytest.mark.parametrize('state_name', ['HELD_UNKNOWN', 'ACTIVE'])
def test_initialization_never_overwrites_existing_unknown_or_active(state_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _canonical({'version': 1, 'epoch': 7, 'policy_sha256': 'b' * 64, 'state': state_name})
    lease, state, writes = setup(monkeypatch, raw)
    with pytest.raises(QualificationUnavailable, match='deployment_negative_identity_state'):
        lease.ensure_negative_identity(policy_sha256='a' * 64, epoch=1)
    assert state['raw'] == raw and writes == []


def test_existing_negative_identity_is_preserved_without_policy_or_epoch_rewrite(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _canonical({'version': 1, 'epoch': 7, 'policy_sha256': 'b' * 64, 'state': 'REQUALIFICATION_REQUIRED'})
    lease, state, writes = setup(monkeypatch, raw)
    lease.ensure_negative_identity(policy_sha256='b' * 64, epoch=7)
    assert state['raw'] == raw and writes == []


def test_foreign_negative_identity_does_not_authorize_current_bundle_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _canonical({'version': 1, 'epoch': 7, 'policy_sha256': 'b' * 64, 'state': 'REQUALIFICATION_REQUIRED'})
    lease, state, writes = setup(monkeypatch, raw)
    with pytest.raises(QualificationUnavailable, match='deployment_negative_identity_binding'):
        lease.ensure_negative_identity(policy_sha256='a' * 64, epoch=1)
    assert state['raw'] == raw and writes == []
