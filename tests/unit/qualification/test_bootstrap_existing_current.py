"""Saved-result bootstrap recovery with a real non-empty manifest predecessor.

Root/PG boundaries are explicitly modeled by the pipeline fixture; the original
renderer, manifest hashing, complete configuration and recovery code are real.
"""
from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

from agent_hub.qualification import bootstrap as b
from agent_hub.qualification.lifecycle import _canonical, parse_manifest, sha256
from agent_hub.qualification.store import CONTROL_DIRECTORY, EVIDENCE_DIRECTORY, INSTALLATION_NAME

from .test_bootstrap_pipeline import Crash, harness

ACTUAL_WRITER = b._Writer


def seed_current(packet: dict[str, Any], ns: Any) -> bytes:
    policy_raw = base64.b64decode(packet['policy_base64'])
    policy = json.loads(policy_raw)
    anchor = _canonical({'version': 1, 'policy_sha256': sha256(policy_raw)})
    packet['expected_anchor_sha256'] = sha256(anchor)
    evidence_dir: Path = ns(EVIDENCE_DIRECTORY).disk
    (evidence_dir / INSTALLATION_NAME).write_bytes(anchor)
    (evidence_dir / ('review-qualification-policy-' + sha256(policy_raw) + '.json')).write_bytes(policy_raw)
    old_evidence = base64.b64decode(packet['old_evidence_base64'])
    now = datetime.now(UTC)
    manifest = _canonical({'version': 1, 'generation': 7, 'previous_sha256': '6' * 64,
        'policy_sha256': sha256(policy_raw), 'state': 'ACTIVE', 'evidence_sha256': sha256(old_evidence),
        'issued_at': (now-timedelta(hours=8)).isoformat(),
        'valid_until': (now-timedelta(hours=2)).isoformat(), 'identity': policy['identity']})
    (ns(CONTROL_DIRECTORY).disk / 'current.json').write_bytes(manifest)
    return manifest


@pytest.mark.parametrize('crash', ['installation-result.json', 'current.json'])
def test_nonempty_current_saved_result_and_post_cas_resume_original_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: str,
) -> None:
    packet, state, snapshot, ns = harness(tmp_path, monkeypatch, crash=crash)
    previous = seed_current(packet, ns)
    with pytest.raises(Crash):
        b.install_qualification(_canonical(packet), issuer_fd=10, identity_fd=11)
    control = ns(CONTROL_DIRECTORY).disk
    saved = (control / 'installation-result.json').read_bytes()
    original_receipt = json.loads(saved)['receipt']
    original_times = (original_receipt['issued_at'], original_receipt['valid_until'])
    receipt = b.install_qualification(_canonical(packet), issuer_fd=10, identity_fd=11)
    manifest_raw = (control / 'current.json').read_bytes()
    manifest = parse_manifest(manifest_raw)
    assert manifest.generation == 8 and manifest.previous_sha256 == sha256(previous)
    assert sha256(manifest_raw) == original_receipt['manifest_sha256']
    assert (receipt['issued_at'], receipt['valid_until']) == original_times
    assert (control / 'installation-result.json').read_bytes() == saved
    assert state['renders'] == state['activations'] == 1
    assert json.loads((control / 'installation.json').read_bytes())['phase'] == 'COMMITTED'
    assert b._stable_installation_view(snapshot(), policy_raw=base64.b64decode(packet['policy_base64']),
        request_sha=sha256(_canonical(packet['request'])),
        codes={name: base64.b64decode(raw) for name, raw in packet['issuer_code_base64'].items()},
        blobs={path.stem: path.read_bytes() for path in (control / 'proofs').glob('*.blob')})


@pytest.mark.parametrize('crash_after_commit', [False, True])
def test_committed_installation_never_regresses_with_real_writer_and_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash_after_commit: bool,
) -> None:
    from agent_hub.qualification import replacement_io
    packet, state, _snapshot, ns = harness(tmp_path, monkeypatch)
    fixture_writer = b._Writer
    control = ns(CONTROL_DIRECTORY).disk

    class Disk:
        def __init__(self, namespace: str, require: Any, census: Any) -> None:
            self.namespace, self.require_held, self.validate_inventory = namespace, require, census
            self.target = ns(CONTROL_DIRECTORY if namespace == 'control' else EVIDENCE_DIRECTORY).disk

        def read_records(self) -> tuple[tuple[str, bytes], ...]:
            return tuple((path.name, path.read_bytes())
                         for path in sorted(control.glob('replacement-*.json')))

        def read_record(self, name: str) -> bytes | None:
            path = control / name
            return path.read_bytes() if path.exists() else None

        def create_record(self, name: str, raw: bytes) -> None:
            path = control / name
            if path.exists():
                assert path.read_bytes() == raw
            else:
                path.write_bytes(raw)

        def read_target(self, name: str) -> bytes | None:
            path = self.target / name
            return path.read_bytes() if path.exists() else None

        read_temporary = read_target

        def has_temporary(self, leaves: tuple[str, ...]) -> bool:
            return any(self.read_temporary(name) is not None for name in leaves)

        def create_temporary(self, name: str, raw: bytes) -> None:
            with (self.target / name).open('xb') as target:
                target.write(raw)

        def commit_temporary(self, name: str, target: str, expected: bytes | None) -> None:
            assert self.read_target(target) == expected
            (self.target / name).replace(self.target / target)

    class Writer(ACTUAL_WRITER):
        def require(self) -> None:
            pass  # Only the native Root FD boundary is modeled here.

        def directory(self, name: str) -> Any:
            return fixture_writer.directory(self, name)

        def put(self, namespace: Any, name: str, raw: bytes, *, replace: bool = False) -> None:
            if not (namespace.disk / name).exists():
                fixture_writer.put(self, namespace, name, raw, replace=replace)
            else:
                super().put(namespace, name, raw, replace=replace)
            if crash_after_commit and not state['crashed'] and name == 'installation.json' and json.loads(raw)['phase'] == 'COMMITTED':
                state['crashed'] = True
                raise Crash('committed-before-activation')

    monkeypatch.setattr(replacement_io, 'RootReplacementIO', Disk)
    monkeypatch.setattr(b, '_Writer', Writer)
    seed_current(packet, ns)
    if crash_after_commit:
        with pytest.raises(Crash, match='committed-before-activation'):
            b.install_qualification(_canonical(packet), issuer_fd=10, identity_fd=11)
        assert state['activations'] == 0
    else:
        b.install_qualification(_canonical(packet), issuer_fd=10, identity_fd=11)
    assert json.loads((control / 'installation.json').read_bytes())['phase'] == 'COMMITTED'
    saved = (control / 'installation-result.json').read_bytes()
    receipt = b.install_qualification(_canonical(packet), issuer_fd=10, identity_fd=11)
    assert json.loads((control / 'installation.json').read_bytes())['phase'] == 'COMMITTED'
    assert (control / 'installation-result.json').read_bytes() == saved
    assert receipt == json.loads(saved)['receipt']
    assert state['renders'] == state['activations'] == 1
