"""Real original renderer with modeled Root/PG boundaries; external integration."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration
from agent_hub.qualification import bootstrap
from agent_hub.qualification.lifecycle import _canonical, sha256
from agent_hub.qualification.store import CONTROL_DIRECTORY

from .test_bootstrap_pipeline import harness


def test_bootstrap_saves_original_receipt_but_leaves_parent_negative_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    packet, state, _snapshot, ns = harness(tmp_path, monkeypatch)
    policy_raw = base64.b64decode(packet['policy_base64'])
    negative = _canonical({'version': 1, 'policy_sha256': sha256(policy_raw),
        'epoch': packet['epoch'], 'state': 'REQUALIFICATION_REQUIRED'})
    control = ns(CONTROL_DIRECTORY).disk
    (control / 'identity.json').write_bytes(negative)  # Actual parent seed is separately exercised.
    receipt = bootstrap.install_qualification(_canonical(packet), issuer_fd=10, identity_fd=11)
    assert (control / 'identity.json').read_bytes() == negative
    result = json.loads((control / 'installation-result.json').read_bytes())
    assert result['receipt'] == receipt and state['renders'] == state['activations'] == 1
    assert json.loads((control / 'installation.json').read_bytes())['phase'] == 'COMMITTED'
    assert sha256((control / 'current.json').read_bytes()) == receipt['manifest_sha256']
