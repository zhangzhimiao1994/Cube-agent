"""Real maintain dispatch and held-frame call order; modeled Root/SQL boundary."""
from __future__ import annotations

import ast
import asyncio
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Self

import pytest

from agent_hub.qualification import configuration, replacement, requalify_service, service, store


def test_installed_maintain_exposes_direct_requalification_to_rootfs_preflight() -> None:
    """The native layout verifier inspects maintain's AST without importing the service."""
    module = ast.parse(inspect.getsource(service))
    entry, = (node for node in module.body
              if isinstance(node, ast.AsyncFunctionDef) and node.name == 'maintain')
    assert any(
        isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name) and node.value.func.id == 'requalify'
        for node in ast.walk(entry)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['COMMITTED', 'NOT_REQUIRED'])
async def test_installed_timer_entry_consumes_requal_api_and_recovers_inside_actual_frame(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    events: list[str] = []
    arguments: list[dict[str, Any]] = []
    held = {'issuer': False, 'frame': False}
    policy, ancestry, frame = object(), object(), object()

    class Namespace:
        def __init__(self, path: object) -> None:
            pass

        def read(self, name: str, *, maximum: int) -> bytes:
            assert events == ['harden'] and name == 'secrets.env'
            events.append('secret-read')
            return b'AGENT_HUB_DATABASE_URL=postgresql+asyncpg://app:hidden@localhost/db?host=/var/run/postgresql'

    class Connection:
        async def scalar(self, query: object) -> str:
            events.append('real-owner-read')
            return 'guard_owner'

    class Engine:
        @asynccontextmanager
        async def connect(self) -> AsyncIterator[Connection]:
            yield Connection()

        async def dispose(self) -> None:
            events.append('engine-dispose')

    class IO:
        async def __aenter__(self) -> Self:
            held['issuer'] = True
            return self

        async def __aexit__(self, *args: object) -> None:
            assert not held['frame']
            held['issuer'] = False

        async def recover_replacements(self, actual_frame: object) -> None:
            assert held == {'issuer': True, 'frame': True} and actual_frame is frame
            events.append('recover-in-frame')

    class Store:
        def effective_installation(self) -> tuple[object, str]:
            events.append('effective-policy')
            return policy, 'a' * 64

    class Verifier:
        def __init__(self, *args: object) -> None:
            pass

        def verify_installed(self) -> object:
            events.append('installed-ancestry')
            return ancestry

    @asynccontextmanager
    async def identity_frame(store: object, sessions: object) -> AsyncIterator[object]:
        assert held['issuer']
        held['frame'] = True
        try:
            yield frame
        finally:
            held['frame'] = False

    class Maintenance:
        def __init__(self, io: object, actual_policy: object, digest: str, frame_factory: Any,
                     collector: object, issuer: object) -> None:
            assert actual_policy is policy
            self.frame_factory = frame_factory

        async def run(self, *, recover_only: bool) -> str:
            assert recover_only
            async with self.frame_factory() as actual:
                assert actual is frame and events[-1] == 'recover-in-frame'
                events.append('collect-and-issue-boundary')
            return 'RECOVERED'

    async def requalify(**kwargs: Any) -> str:
        events.append('requalify')
        arguments.append(kwargs)
        return outcome

    monkeypatch.setattr(service, 'harden_root_process', lambda: events.append('harden'))
    monkeypatch.setattr(service, 'RootNamespace', Namespace)
    monkeypatch.setattr(service, 'create_async_engine', lambda *a, **kw: Engine())
    monkeypatch.setattr(requalify_service, 'requalify', requalify)
    monkeypatch.setattr(service, 'RootPublicationIO', IO)
    monkeypatch.setattr(service, 'RootFileStore', Store)
    monkeypatch.setattr(service, 'OriginalChainVerifier', Verifier)
    monkeypatch.setattr(service, 'RootProofRepository', lambda value: SimpleNamespace(policy=value))
    monkeypatch.setattr(service, 'async_sessionmaker', lambda *a, **kw: object())
    monkeypatch.setattr(service, 'root_identity_frame', identity_frame)
    monkeypatch.setattr(service, 'NativeLiveCollector', lambda p, a: (p, a))
    monkeypatch.setattr(service, 'OnlineIssuer', lambda a, p: (a, p))
    monkeypatch.setattr(service, 'MaintenanceService', Maintenance)
    clock = asyncio.get_running_loop().time
    entered = clock()
    result = await service.maintain(recover_only=True)
    assert len(arguments) == 1
    deadline = arguments[0].pop('deadline')
    assert entered + service.MAINTENANCE_TIMEOUT_SECONDS <= deadline <= clock() + service.MAINTENANCE_TIMEOUT_SECONDS
    assert f'TimeoutStartSec={service.MAINTENANCE_TIMEOUT_SECONDS}\n' in service.SERVICE_UNIT
    assert arguments == [{'database': 'db', 'application_role': 'app', 'owner_role': 'guard_owner',
        'unix_socket': '/var/run/postgresql', 'port': 5432, 'recover_only': True}]
    assert result == ('COMMITTED' if outcome == 'COMMITTED' else 'RECOVERED')
    assert ('recover-in-frame' in events) is (outcome == 'NOT_REQUIRED')
    assert held == {'issuer': False, 'frame': False}


@pytest.mark.asyncio
async def test_direct_maintenance_reuses_parsing_only_until_call_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native crash probes enter maintain directly, without the CLI."""
    policies: list[bytes] = []
    intents: list[tuple[str, bytes]] = []

    def parse_policy(raw: bytes) -> object:
        policies.append(raw)
        return object()

    def parse_intent(name: str, raw: bytes) -> object:
        intents.append((name, raw))
        return object()

    class StopProbe(Exception):
        pass

    def read(self: object, name: str, *, maximum: int) -> bytes:
        for raw in (b'one', b'one', b'two'):
            store.parse_policy(raw)
            configuration._parse_projection_intent('record', raw)
        raise StopProbe

    monkeypatch.setattr(store, '_parse_policy', parse_policy)
    monkeypatch.setattr(replacement, 'parse_intent', parse_intent)
    monkeypatch.setattr(service, 'harden_root_process', lambda: None)
    monkeypatch.setattr(service.RootNamespace, 'read', read)
    for i, recover_only in enumerate((False, True), 1):
        with pytest.raises(StopProbe):
            await service.maintain(recover_only=recover_only)
        assert policies == [b'one', b'two'] * i
        assert intents == [('record', b'one'), ('record', b'two')] * i
        assert store._policy_parser.get() is None
        assert configuration._projection_intent_parser.get() is None
