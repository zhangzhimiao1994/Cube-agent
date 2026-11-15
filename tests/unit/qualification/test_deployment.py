from __future__ import annotations

import pytest

from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical, _object


def test_deployment_invalidates_before_write_and_never_restores_active() -> None:
    from agent_hub.qualification.deployment import invalidated_control
    original = {'version':1, 'epoch':9, 'policy_sha256':'a'*64, 'state':'ACTIVE'}
    result = _object(invalidated_control(_canonical(original)), 16384)
    assert result == {**original,'epoch':10,'state':'REQUALIFICATION_REQUIRED'}
    result2 = _object(invalidated_control(_canonical(result)),16384)
    assert result2['state'] == 'REQUALIFICATION_REQUIRED' and result2['epoch'] == 11


def test_deployment_support_loader_rejects_missing_or_unpinned_bytes() -> None:
    from agent_hub.qualification.support import load_deployment_fence
    with pytest.raises(ValueError, match='qualification_support_closure'):
        load_deployment_fence({}, {})
    with pytest.raises(ValueError, match='qualification_support_closure'):
        load_deployment_fence({'deployment.py':b'x'}, {'deployment.py':'a'*64})


def test_unfenced_raw_installer_cannot_claim_authorization() -> None:
    from agent_hub.qualification.deployment import reject_unfenced_installer
    with pytest.raises(QualificationUnavailable, match='deployment_identity_fence_required'):
        reject_unfenced_installer()
