from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from agent_hub.runtime import review_assembly as assembly


def test_original_validator_has_bytes_entry_no_unanchored_reopen() -> None:
    assert hasattr(assembly,'_parse_verified_server_review_evidence'), 'anchored bytes validator missing'
    with pytest.raises(ValueError):
        assembly._parse_verified_server_review_evidence(b'{}', Path('/etc/agent-hub/fixture.json'),
            expected_sha256='a'*64,valid_at=datetime.now(UTC))


def test_broker_uses_root_installation_not_ambient_evidence_env(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        from agent_hub.qualification import installed
    except ImportError:
        pytest.fail('root installation broker factory is missing')
    source=object()
    monkeypatch.setattr(installed,'installed_source',lambda:source)
    monkeypatch.setenv('AGENT_HUB_REVIEW_EVIDENCE_FILE','/tmp/untrusted-proof')
    monkeypatch.setenv('AGENT_HUB_REVIEW_EVIDENCE_SHA256','f'*64)
    async def getter(tenant: object) -> Any:raise AssertionError('no query during construction')
    unavailable=cast(Any,object())  # Deliberate no-I/O construction boundary.
    broker=assembly.build_review_broker(config_service=unavailable,config_getter=getter,
        run_repository=unavailable,session_factory=unavailable,secret_service=unavailable,redis_client=unavailable)
    assert broker._evidence_source is source
    assert broker._evidence_loader is None
