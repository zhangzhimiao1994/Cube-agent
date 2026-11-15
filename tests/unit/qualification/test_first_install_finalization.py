"""Parent-only final positive CAS; native quiet/receipt are caller obligations."""
from __future__ import annotations

import os
from typing import Any, cast

import pytest

from agent_hub.qualification import deployment
from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical, _object

from .test_first_install_negative_identity import setup


def census(monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...] = ()) -> None:
    original = os.listdir
    monkeypatch.setattr(os, 'listdir', lambda parent: list(names) if parent == 917 else original(parent))


def test_parent_finalizer_only_publishes_same_identity_after_negative_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    lease, state, writes = setup(monkeypatch, None)
    census(monkeypatch)
    lease.ensure_negative_identity(policy_sha256='a' * 64, epoch=1)
    lease.finalize_identity(policy_sha256='a' * 64, epoch=1)
    raw=state['raw']
    assert raw is not None
    assert _object(raw, 16384) == {
        'version': 1, 'policy_sha256': 'a' * 64, 'epoch': 1, 'state': 'ACTIVE'}
    assert len(writes) == 2


@pytest.mark.parametrize('state_name', ['HELD_UNKNOWN', 'ACTIVE'])
def test_parent_finalizer_never_reopens_unknown_or_replays_active(state_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _canonical({'version': 1, 'epoch': 1, 'policy_sha256': 'a' * 64, 'state': state_name})
    lease, state, writes = setup(monkeypatch, raw)
    census(monkeypatch)
    with pytest.raises(QualificationUnavailable, match='deployment_final_identity_state'):
        lease.finalize_identity(policy_sha256='a' * 64, epoch=1)
    assert state['raw'] == raw and not writes


def test_parent_finalizer_rejects_pending_negative_before_positive_write(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _canonical({'version': 1, 'epoch': 1, 'policy_sha256': 'a' * 64, 'state': 'REQUALIFICATION_REQUIRED'})
    lease, state, writes = setup(monkeypatch, raw)
    census(monkeypatch, ('replacement-' + 'b' * 64 + '.json',))
    with pytest.raises(QualificationUnavailable, match='deployment_pending_replacement'):
        lease.finalize_identity(policy_sha256='a' * 64, epoch=1)
    assert state['raw'] == raw and not writes


def test_parent_finalizer_rejects_foreign_policy_epoch(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _canonical({'version': 1, 'epoch': 7, 'policy_sha256': 'b' * 64, 'state': 'REQUALIFICATION_REQUIRED'})
    lease, state, writes = setup(monkeypatch, raw)
    census(monkeypatch)
    with pytest.raises(QualificationUnavailable, match='deployment_final_identity_binding'):
        lease.finalize_identity(policy_sha256='a' * 64, epoch=1)
    assert state['raw'] == raw and not writes


@pytest.mark.parametrize('valid_completion', [True, False])
def test_parent_finalizer_validates_actual_durable_completion_bytes(valid_completion: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_hub.qualification.replacement import make_intent
    raw = _canonical({'version': 1, 'epoch': 1, 'policy_sha256': 'a' * 64, 'state': 'REQUALIFICATION_REQUIRED'})
    lease, state, writes = setup(monkeypatch, raw)
    intent = make_intent('c' * 64, 'control:installation.json', b'CLAIMED', b'RESULT_SAVED')
    records = {intent.name: intent.raw, intent.completion_name: intent.completion_raw if valid_completion else b'{}'}
    census(monkeypatch, tuple(records))
    control = cast(Any, deployment).RootFileStore().control  # The modeled namespace installed by setup.
    read_identity = control.read
    monkeypatch.setattr(control, 'read', lambda name, **kwargs: records[name] if name in records else read_identity(name, **kwargs))
    if not valid_completion:
        with pytest.raises(QualificationUnavailable, match='deployment_replacement_completion'):
            lease.finalize_identity('a' * 64, 1)
        assert state['raw'] == raw and not writes
    else:
        lease.finalize_identity('a' * 64, 1)
        assert writes and state['raw'] != raw
