"""A recovered negative intent must fence the same maintenance invocation."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_hub.qualification import requalify_service


@pytest.mark.asyncio
async def test_pending_negative_recovery_returns_before_any_positive_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    class IO:
        async def recover_replacements(self, pg: object) -> None:
            events.append('recover-negative')

    class Identity:
        def _snapshot(self) -> SimpleNamespace:
            assert events == ['recover-negative']
            events.append('read-identity')
            return SimpleNamespace(state='HELD_UNKNOWN')

    class Store:
        def installation(self) -> None:
            pytest.fail('recovered HELD_UNKNOWN must not start a positive qualification phase')

    monkeypatch.setattr(requalify_service, 'RootIdentityBackend', Identity)
    result = await requalify_service._transition(cast(Any, IO()), cast(Any, Store()),
        cast(Any, SimpleNamespace(live={})), recover_only=False)
    assert result == 'HELD_UNKNOWN' and events == ['recover-negative', 'read-identity']
