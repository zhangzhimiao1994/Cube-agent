"""Caller/ledger model only. No Root, PG, native quiet proof or authority."""
from __future__ import annotations

import asyncio
import copy
import json
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from types import ModuleType, SimpleNamespace
from typing import Any, Self, cast
from uuid import UUID

import pytest

from agent_hub.qualification import issuance, requalify_service
from agent_hub.qualification import postgres_ex as pgmod
from agent_hub.qualification.issuance import IssuanceLedger
from agent_hub.qualification.lifecycle import (
    QualificationUnavailable,
    _canonical,
    _object,
    _timestamp,
    parse_manifest,
    sha256,
)
from agent_hub.qualification.provenance import VerifiedAncestry
from agent_hub.qualification.store import (
    InstallationPolicy,
    parse_policy,
    policy_document,
)

from .test_postgres_finite import PipeModel, ProcessModel, SessionModel
from .test_requalification import fixture
from .test_requalify_service import MemoryIO


@pytest.fixture
def api() -> ModuleType:
    return requalify_service


class Namespace:
    def __init__(self, rows: dict[str, bytes]) -> None:
        self.rows = rows

    def read(self, name: str, *, maximum: int, expected_sha256: str | None = None) -> bytes:
        raw = self.rows[name]
        assert len(raw) <= maximum
        assert expected_sha256 is None or sha256(raw) == expected_sha256
        return raw


class World:
    def __init__(self, q: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
        self.q = q
        self.base, self.catalog, self.settings, self.old_evidence, self.live = fixture()
        raw = _canonical(policy_document(self.base))
        self.base_sha = sha256(raw)
        self.live['current_effective_policy'] = self.base
        self.live['current_policy_sha256'] = self.base_sha
        self.live['control']['policy_sha256'] = self.base_sha
        self.control = copy.deepcopy(self.live['control'])
        self.live['system_settings']['log_level'] = 'error'
        expiry = _timestamp(_object(self.old_evidence, 131072)['valid_until'])
        current = _canonical({'version': 1, 'generation': 1, 'previous_sha256': None,
            'policy_sha256': self.base_sha, 'state': 'ACTIVE', 'evidence_sha256': sha256(self.old_evidence),
            'issued_at': (expiry-timedelta(hours=6)).isoformat(), 'valid_until': expiry.isoformat(),
            'identity': asdict(self.base.identity)})
        self.io = MemoryIO(current, self.old_evidence)
        self.identity = _canonical({'version': 1, 'epoch': 6, 'policy_sha256': self.base_sha, 'state': 'ACTIVE'})
        self.original_identity = self.identity
        self.policy_rows = {'review-qualification-policy-'+self.base_sha+'.json': raw}
        self.events: list[str] = []
        self.ex_held = False
        self.sh_held = False
        self.readonly_quiet = False
        self.crash_before_readonly_quiet = False
        self.spawns = 0
        self.renders: list[str] = []
        self.pg: Any = None
        self.saved_cleanup: dict[str, object] | None = None
        self.fail_negative = False
        self.unknown = False
        self.fail_marker = False
        self.crash_after_commit = False
        self.crash_after_active = False
        self.finalizer_unknown = False
        world = self

        class ControlNamespace:
            def read(self, name: str, *, maximum: int) -> bytes:
                assert name == 'identity.json'
                return world.identity

            @contextmanager
            def held(self) -> Iterator[int]:
                yield 902

            @contextmanager
            def leaf(self, name: str, *, maximum: int) -> Iterator[int]:
                assert name == 'identity.json' and maximum == 16384
                yield 901

        class Store:
            control = ControlNamespace()
            evidence = Namespace(self.policy_rows)

            def installation(self) -> tuple[InstallationPolicy, str]:
                return world.base, world.base_sha

            def effective_installation(self) -> tuple[InstallationPolicy, str]:
                digest = parse_manifest(world.io.current()).policy_sha256
                return parse_policy(world.policy_rows['review-qualification-policy-'+digest+'.json']), digest

            def read_evidence(self, digest: str) -> bytes:
                return world.io.evidence(digest)

        self.store = Store()

        class Backend:
            def _snapshot(self) -> SimpleNamespace:
                return SimpleNamespace(**_object(world.identity, 16384))

            @asynccontextmanager
            async def exclusive(self) -> AsyncIterator[SimpleNamespace]:
                assert not world.ex_held
                world.ex_held = True
                try:
                    yield self._snapshot()
                finally:
                    world.ex_held = False

        class Writer:
            operation_id: str | None = None

            def require(self) -> None:
                assert world.ex_held

            def put(self, namespace: object, name: str, value: bytes, *, replace: bool = False) -> None:
                self.require()
                if name != 'identity.json':
                    previous = world.policy_rows.get(name)
                    assert previous is None or previous == value
                    world.policy_rows[name] = value
                    return
                body = _object(value, 16384)
                if body['state'] == 'REQUALIFICATION_REQUIRED':
                    if world.fail_negative:
                        raise OSError('model negative write failed')
                    before = _object(world.identity, 16384)
                    assert {k:v for k,v in body.items() if k!='state'} == {k:v for k,v in before.items() if k!='state'}
                    world.events.append('durable-negative')
                elif body['state'] == 'ACTIVE':
                    assert world.pg.cleanup_quiet_confirmed and world.readonly_quiet and not world.sh_held
                    world.events.append('fs-active')
                else:
                    assert body['state'] == 'HELD_UNKNOWN'
                world.identity = value
                if body['state'] == 'ACTIVE' and world.crash_after_active:
                    world.crash_after_active = False
                    raise Crash('model crash after FS CAS')

        class PG:
            def __init__(self, *, database: str, application_role: str, owner_role: str,
                         tenant_id: UUID, unix_socket: str | None, port: int,
                         on_cleanup_unknown: Callable[[], None], **kwargs: object) -> None:
                self.database, self.application_role, self.owner_role = database, application_role, owner_role
                self.unix_socket, self.port, self.tenant_id = unix_socket, port, tenant_id
                self.callback = on_cleanup_unknown
                self.committed = False
                self.cleanup_unknown = False
                self.cleanup_marker_confirmed = False
                self.cleanup_quiet_confirmed = False
                self.deadline = asyncio.get_running_loop().time()+40
                self.live: dict[str, Any] | None = None

            async def __aenter__(self) -> Self:
                assert _object(world.identity, 16384)['state'] == 'REQUALIFICATION_REQUIRED', 'writable spawn must see durable REQUAL'
                world.spawns += 1
                world.events.append('writable-spawn')
                self.live = {**world.live, 'control': copy.deepcopy(world.control)}
                world.pg = self
                return self

            def export_cleanup_identity(self) -> dict[str, object]:
                result: dict[str, object] = {'schema': 'root-pg-cleanup-identity-v1',
                    'root_pid': 100, 'process_group': 200+world.spawns, 'process_start_ticks': 300,
                    'application_name': 'agent-hub-qualification-requal-100', 'backend_pid': 400,
                    'transaction_id': 500+world.spawns}
                world.saved_cleanup = result
                return result

            async def probe(self) -> None:
                assert world.ex_held

            async def commit(self, *, new_policy_sha256: str,
                             new_protected_secret_ids: tuple[UUID, ...]) -> dict[str, object]:
                assert _object(world.identity, 16384)['state'] == 'REQUALIFICATION_REQUIRED'
                assert self.live is not None
                assert IssuanceLedger(world.io, max_lifetime_seconds=21600)._head()[0]['phase'] == 'PREPARED'
                world.events.append('pg-commit')
                world.control = {**self.live['control'], 'state': 'ACTIVE', 'policy_sha256': new_policy_sha256,
                    'protected_secret_ids': sorted(str(v) for v in new_protected_secret_ids)}
                self.committed = True
                return {'control': copy.deepcopy(world.control)}

            async def __aexit__(self, *exc: object) -> None:
                assert world.ex_held
                if world.unknown:
                    self.cleanup_unknown = True
                    try:
                        self.callback()
                        self.cleanup_marker_confirmed = True
                    except OSError:
                        pass
                    world.events.append('mutating-unknown')
                else:
                    self.cleanup_quiet_confirmed = True
                    world.events.append('mutating-quiet')
                if world.crash_after_commit and self.committed:
                    world.crash_after_commit = False
                    raise Crash('model crash after commit and cleanup')

        class Finalizer:
            def __init__(self, pending: Any, predecessor: Any) -> None:
                self.pending = pending
                self.predecessor = predecessor
                self.cleanup_unknown = False
                self.cleanup_marker_confirmed = False
                self.cleanup_quiet_confirmed = False
                self.live: dict[str, object] | None = None

            async def verify_saved_cleanup(self) -> None:
                assert self.pending.context['cleanup_identity'] == world.saved_cleanup
                world.events.append('original-quiet-verified')

            async def __aenter__(self) -> Self:
                await self.verify_saved_cleanup()
                assert self.pending.expected_active_control == world.control
                assert self.predecessor is None or self.predecessor.cleanup_quiet_confirmed
                world.sh_held = True
                self.live = {'control': copy.deepcopy(world.control)}
                world.events.append('readonly-sh')
                return self

            async def probe(self) -> None:
                assert world.sh_held and self.pending.expected_active_control == world.control

            async def __aexit__(self, *exc: object) -> None:
                world.sh_held = False
                self.cleanup_unknown = world.finalizer_unknown
                if world.crash_before_readonly_quiet:
                    world.crash_before_readonly_quiet = False
                    raise Crash('model crash before readonly quiet')
                self.cleanup_quiet_confirmed = not world.finalizer_unknown
                world.readonly_quiet = self.cleanup_quiet_confirmed
                world.events.append('readonly-close')

        normal = ModuleType('model_normal_issuer')
        source = {'revision': self.base.revision}
        proofs = {'native': {'verified': True}}
        normal.__dict__.update(chain=lambda request, original: (source, {}, proofs),
                               mapping=lambda verified: {'checks': list(verified)})
        self.ancestry = VerifiedAncestry(
            {'revision': self.base.revision, 'valid_until': expiry.isoformat(),
             'artifacts': {'a' * 64: 'model receipt'}},
            source, proofs, {}, normal, ModuleType('model_original_issuer'),
        )

        class Verifier:
            def __init__(self, *args: object) -> None:
                pass

            def verify_installed(self) -> VerifiedAncestry:
                return world.ancestry

        def render(ancestry: object, policy: InstallationPolicy, claim: Any,
                   live: object, package_sha: str, **kwargs: object) -> dict[str, object]:
            assert IssuanceLedger(world.io, max_lifetime_seconds=21600)._head()[0]['phase'] == 'CLAIMED'
            world.renders.append(claim.operation_id)
            old = _object(world.io.evidence(parse_manifest(claim.expected_manifest).evidence_sha256), 131072)
            records = {**old, 'valid_until': claim.valid_until.isoformat()}
            return {'status':'EVIDENCE_RENDERED_NOT_INSTALLED','blockers':[],
                    'records':{'provider_record':{},'native_record':{},'evidence':records}}

        def derive(store: object, expected: bytes, live: dict[str, object]) -> object:
            from agent_hub.qualification.requalification import plan_requalification
            before = parse_manifest(expected)
            previous = parse_policy(world.policy_rows['review-qualification-policy-'+before.policy_sha256+'.json'])
            return plan_requalification(world.base, world.catalog, world.settings,
                {**live,'current_effective_policy':previous,'current_policy_sha256':before.policy_sha256},
                world.io.evidence(before.evidence_sha256))

        async def read_control(pg: object) -> dict[str, object]:
            world.events.append('readonly-precheck')
            return copy.deepcopy(world.control)

        def marker() -> None:
            assert world.ex_held
            if world.fail_marker:
                raise OSError('model marker failure')
            body = _object(world.identity, 16384)
            world.identity = _canonical({**body,'state':'HELD_UNKNOWN'})

        monkeypatch.setattr(q, 'RootIdentityBackend', Backend)
        monkeypatch.setattr(q, 'RootFileStore', Store)
        monkeypatch.setattr(q, 'RootPostgresEX', PG)
        monkeypatch.setattr(q, '_control_read', read_control)
        monkeypatch.setattr(q, '_writer', lambda io: Writer())
        monkeypatch.setattr(q, '_confirm_negative_durable', lambda store, expected: None, raising=False)
        monkeypatch.setattr(q, '_derive', derive)
        monkeypatch.setattr(q, '_static', lambda policy: policy.identity.resources)
        monkeypatch.setattr(q, 'OriginalChainVerifier', Verifier)
        monkeypatch.setattr(q, 'RootProofRepository', lambda policy: object())
        monkeypatch.setattr(q, '_render', render)
        monkeypatch.setattr(q, '_native_finalizer', lambda io, pg, pending, *, predecessor, deadline: Finalizer(pending, predecessor), raising=False)
        monkeypatch.setattr(world.io, 'mark_cleanup_unknown', marker)

    async def run(self, *, recover_only: bool = False, deadline: float | None = None) -> str:
        return cast(str, await self.q.requalify_held(self.io, database='fixture', application_role='app',
                                                   owner_role='owner', recover_only=recover_only, deadline=deadline))


class Crash(BaseException):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize('fail_parent', [False, True])
async def test_existing_negative_requires_file_and_directory_durability_before_spawn(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch, fail_parent: bool,
) -> None:
    confirm = api._confirm_negative_durable
    world = World(api, monkeypatch)
    world.identity = _canonical({**_object(world.identity, 16384), 'state': 'REQUALIFICATION_REQUIRED'})
    before = world.identity
    calls: list[int] = []

    def fsync(fd: int) -> None:
        assert world.spawns == 0
        calls.append(fd)
        if fd == 902 and fail_parent:
            raise OSError('model directory durability failure')

    monkeypatch.setattr(api, '_confirm_negative_durable', confirm)
    monkeypatch.setattr(os, 'fsync', fsync)
    async with api.RootIdentityBackend().exclusive():
        if fail_parent:
            with pytest.raises(OSError, match='directory durability'):
                api._persist_requal(world.io, world.store)
        else:
            assert api._persist_requal(world.io, world.store) == before
    assert calls == [901, 902] and world.spawns == 0 and world.identity == before


@pytest.mark.asyncio
async def test_negative_precedes_writable_spawn_active_waits_for_both_sessions_quiet(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)
    assert await world.run() == 'COMMITTED'
    assert world.events.index('durable-negative') < world.events.index('writable-spawn')
    assert world.events.index('pg-commit') < world.events.index('mutating-quiet') < world.events.index('readonly-sh') < world.events.index('readonly-close') < world.events.index('fs-active')
    assert len(world.renders) == 1 and world.spawns == 1
    assert IssuanceLedger(world.io, max_lifetime_seconds=21600)._head()[0]['phase'] == 'COMPLETED'


@pytest.mark.asyncio
async def test_negative_failure_stops_first_writable_spawn(api: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(api, monkeypatch)
    world.fail_negative = True
    with pytest.raises(OSError):
        await world.run()
    assert world.spawns == 0 and world.renders == []


@pytest.mark.asyncio
@pytest.mark.parametrize('marker_fails', [False, True])
async def test_mutating_unknown_never_activates_and_distinguishes_durable_marker(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch, marker_fails: bool,
) -> None:
    world = World(api, monkeypatch)
    world.unknown, world.fail_marker = True, marker_fails
    if marker_fails:
        with pytest.raises(QualificationUnavailable, match='cleanup_unconfirmed'):
            await world.run()
        assert _object(world.identity, 16384)['state'] == 'REQUALIFICATION_REQUIRED'
    else:
        assert await world.run() == 'HELD_UNKNOWN'
        assert _object(world.identity, 16384)['state'] == 'HELD_UNKNOWN'
    assert 'fs-active' not in world.events and len(world.renders) == 1
    if marker_fails:
        with pytest.raises(QualificationUnavailable, match='cleanup_unconfirmed'):
            await world.run()
    else:
        assert await world.run() == 'HELD_UNKNOWN'
    assert len(world.renders) == 1 and world.spawns == 1


@pytest.mark.asyncio
async def test_commit_crash_recovers_only_original_operation_readonly(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)
    world.crash_after_commit = True
    with pytest.raises(Crash):
        await world.run()
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    head, claim = ledger._head()
    assert head['phase'] == 'PREPARED' and _object(world.identity, 16384)['state'] == 'REQUALIFICATION_REQUIRED'
    saved = world.io.read_result(claim.operation_id)
    assert await world.run(recover_only=True) == 'COMMITTED'
    assert ledger._head()[1] == claim and ledger._head()[0]['phase'] == 'COMPLETED'
    assert world.io.read_result(claim.operation_id) == saved
    assert world.renders == [claim.operation_id] and world.spawns == 1


@pytest.mark.asyncio
async def test_crash_after_ledger_complete_before_readonly_quiet_recovers_original(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)
    world.crash_before_readonly_quiet = True
    with pytest.raises(Crash, match='before readonly quiet'):
        await world.run()
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    head, claim = ledger._head()
    saved = world.io.read_result(claim.operation_id)
    assert head['phase'] == 'COMPLETED'
    assert not world.readonly_quiet and 'fs-active' not in world.events
    assert _object(world.identity, 16384)['state'] == 'REQUALIFICATION_REQUIRED'

    assert await world.run(recover_only=True) == 'COMMITTED'
    assert ledger._head()[1] == claim and world.io.read_result(claim.operation_id) == saved
    assert world.spawns == 1 and world.renders == [claim.operation_id]
    assert world.events.index('readonly-close') < world.events.index('fs-active')


@pytest.mark.asyncio
@pytest.mark.parametrize('interrupt_after_audit', [False, True])
async def test_expired_after_known_quiet_stays_negative_on_wall_clock_rollback(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch, interrupt_after_audit: bool,
) -> None:
    world = World(api, monkeypatch)
    observation_time = start = datetime.now(UTC)
    clock = SimpleNamespace(now=lambda _tz: observation_time)
    monkeypatch.setattr(api, 'datetime', clock)
    monkeypatch.setattr(issuance, 'datetime', clock)
    finish = IssuanceLedger.complete

    def expire(ledger: IssuanceLedger) -> None:
        nonlocal observation_time
        finish(ledger)
        _, claim = ledger._head()
        observation_time = claim.valid_until

    monkeypatch.setattr(IssuanceLedger, 'complete', expire)
    if interrupt_after_audit:
        write = world.io.write_issuance

        def crash_after_expiry_audit(raw: bytes) -> None:
            if _object(raw, 65536)['reason'] == 'finalization_window_expired':
                world.io.issuance_audit.append(raw)
                raise Crash('after expiry audit')
            write(raw)

        with monkeypatch.context() as scoped:
            scoped.setattr(world.io, 'write_issuance', crash_after_expiry_audit)
            with pytest.raises(Crash, match='after expiry audit'):
                await world.run()
    else:
        assert await world.run() == 'FINALIZATION_EXPIRED'
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    head, claim = ledger._head()
    assert head['phase'] == 'COMPLETED'
    assert head['reason'] == (None if interrupt_after_audit else 'finalization_window_expired')
    assert world.readonly_quiet and 'fs-active' not in world.events
    assert _object(world.identity, 16384)['state'] == 'REQUALIFICATION_REQUIRED'
    saved = world.io.read_result(claim.operation_id)

    monkeypatch.setattr(IssuanceLedger, 'complete', finish)
    observation_time = start + timedelta(seconds=1)
    assert await world.run(recover_only=True) == 'FINALIZATION_EXPIRED'
    assert ledger._head() == ({**head, 'reason': 'finalization_window_expired'}, claim)
    assert world.io.read_result(claim.operation_id) == saved
    assert world.renders == [claim.operation_id] and world.spawns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(('changed', 'aborted'), [(False, False), (True, False), (False, True), (True, True)])
async def test_online_tick_with_model_reader_checks_control_without_identity_upgrade(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch, changed: bool, aborted: bool,
) -> None:
    world = World(api, monkeypatch)
    world.control.update(state='ACTIVE', epoch=7 if changed and not aborted else 6)
    if aborted:
        claim = SimpleNamespace(expected_manifest=b'stale' if changed else world.io.current())
        monkeypatch.setattr(world.io, 'issuance', lambda: b'present')
        monkeypatch.setattr(api.IssuanceLedger, '_head', lambda self: ({'phase': 'ABORTED'}, claim))
    backend = api.RootIdentityBackend
    locks: list[str] = []

    class BusyIdentity(backend):  # type: ignore[misc,valid-type]
        @asynccontextmanager
        async def shared(self) -> AsyncIterator[SimpleNamespace]:
            locks.append('shared')
            yield self._snapshot()
            locks.append('released')

        def exclusive(self) -> None:
            pytest.fail('a live model reader prevents acquiring identity EX')

    @asynccontextmanager
    async def issuer() -> AsyncIterator[object]:
        yield world.io

    monkeypatch.setattr(api, 'RootIdentityBackend', BusyIdentity)
    monkeypatch.setattr(api, 'RootPublicationIO', issuer)
    tick = api.requalify(database='fixture', application_role='app', owner_role='owner')
    if changed:
        with pytest.raises(QualificationUnavailable, match='issuance_current_changed' if aborted
                           else 'active_identity_changed'):
            await tick
    else:
        assert await tick == 'NOT_REQUIRED'
        assert locks == ['shared', 'released']
    assert world.events.count('readonly-precheck') == (0 if changed and aborted else 1)
    assert world.identity == world.original_identity and world.spawns == 0 and world.renders == []


@pytest.mark.asyncio
async def test_online_tick_releases_shared_before_rechecking_negative(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)
    locks: list[str] = []
    backend = api.RootIdentityBackend

    class TrackingIdentity(backend):  # type: ignore[misc,valid-type]
        @asynccontextmanager
        async def shared(self) -> AsyncIterator[SimpleNamespace]:
            locks.append('shared')
            try:
                yield self._snapshot()
            finally:
                locks.append('released')

    @asynccontextmanager
    async def issuer() -> AsyncIterator[object]:
        yield world.io

    async def transition(io: object, **kwargs: object) -> str:
        assert io is world.io and locks == ['shared', 'released']
        assert kwargs['recover_only'] is False
        locks.append('transition')
        return 'RECHECK'

    monkeypatch.setattr(api, 'RootIdentityBackend', TrackingIdentity)
    monkeypatch.setattr(api, 'RootPublicationIO', issuer)
    monkeypatch.setattr(api, 'requalify_held', transition)
    assert await api.requalify(database='fixture', application_role='app', owner_role='owner') == 'RECHECK'
    assert locks[-1] == 'transition'
    assert world.control['state'] == 'REQUALIFICATION_REQUIRED'


@pytest.mark.asyncio
async def test_shared_control_read_does_not_authorize_pg_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pgmod, 'harden_root_process', lambda: None)
    monkeypatch.setattr(pgmod, 'require_native_shared', lambda: None)
    monkeypatch.setattr(pgmod, '_held', SimpleNamespace(get=lambda: SimpleNamespace(exclusive=False)))
    pg = pgmod.RootPostgresEX(database='fixture', application_role='app', owner_role='owner',
                             tenant_id=UUID(int=1))
    pg.require_control_reader()
    with pytest.raises(QualificationUnavailable, match='identity_ex_required'):
        await pg.__aenter__()


@pytest.mark.asyncio
async def test_active_noop_keeps_identity_bytes_and_never_opens_mutating_session(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)
    world.control['state'] = 'ACTIVE'
    world.control['epoch'] = 6
    assert await world.run() == 'NOT_REQUIRED'
    assert world.identity == world.original_identity and world.spawns == 0
    assert 'durable-negative' not in world.events and world.renders == []


@pytest.mark.asyncio
async def test_readonly_tail_unknown_is_unconfirmed_and_does_not_revive_operation(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)
    world.finalizer_unknown = True
    with pytest.raises(QualificationUnavailable, match='cleanup_unconfirmed'):
        await world.run()
    assert _object(world.identity, 16384)['state'] == 'REQUALIFICATION_REQUIRED'
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    assert ledger._head()[0]['phase'] == 'HELD_UNKNOWN'
    with pytest.raises(QualificationUnavailable, match='cleanup_unconfirmed'):
        await world.run()
    assert len(world.renders) == 1 and world.spawns == 1


@pytest.mark.asyncio
async def test_crash_at_final_fs_cas_leaves_completed_operation_without_replay(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)
    world.crash_after_active = True
    with pytest.raises(Crash):
        await world.run()
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    head, claim = ledger._head()
    saved = world.io.read_result(claim.operation_id)
    assert head['phase'] == 'COMPLETED' and _object(world.identity, 16384)['state'] == 'ACTIVE'
    assert await world.run(recover_only=True) == 'NOT_REQUIRED'
    assert ledger._head()[1] == claim and world.io.read_result(claim.operation_id) == saved
    assert world.renders == [claim.operation_id] and world.spawns == 1


@pytest.mark.asyncio
async def test_new_mutation_after_target_fs_cas_uses_exact_target_negative_binding(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)
    now = datetime.now(UTC)

    class Clock:
        @staticmethod
        def now(tz: tzinfo) -> datetime:
            return now.astimezone(tz)

    monkeypatch.setattr(api, 'datetime', Clock)
    monkeypatch.setattr(issuance, 'datetime', Clock)
    world.crash_after_active = True
    with pytest.raises(Crash):
        await world.run()
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    _, previous = ledger._head()
    previous_saved = world.io.read_result(previous.operation_id)
    world.control = {**world.control, 'epoch': previous.epoch+1, 'state':'REQUALIFICATION_REQUIRED'}
    world.live['system_settings']['channel_entry'] = 'new-channel'
    now += timedelta(seconds=1)
    assert await world.run() == 'COMMITTED'
    head, following = ledger._head()
    assert head['phase'] == 'COMPLETED' and following.epoch == previous.epoch+1
    assert following.operation_id != previous.operation_id
    assert world.io.read_result(previous.operation_id) == previous_saved
    assert world.renders == [previous.operation_id, following.operation_id]


@pytest.mark.asyncio
@pytest.mark.parametrize('late_at', ['none', 'result', 'prepare'])
async def test_requalification_verifies_renderer_chain_before_claim(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch, late_at: str,
) -> None:
    original_render = api._render
    world = World(api, monkeypatch)

    @dataclass(frozen=True)
    class ModeEvidence:
        mode: str

    proof_inputs = cast(dict[str, Any], world.ancestry.proofs)
    proof_inputs['native']['mode_evidence'] = ModeEvidence('direct')
    proof_inputs['additional'] = {'verified': True}
    world.live['system_settings'] = copy.deepcopy(world.settings)
    world.live['catalog_version'] += 1
    world.live['catalog_document']['models']['deepseek']['deployments'][0]['max_output_tokens'] -= 1
    model_render = api._render
    monkeypatch.setattr(api, '_render', original_render)
    now = datetime.now(UTC)
    clock = SimpleNamespace(now=lambda _tz: now)
    monkeypatch.setattr(api, 'datetime', clock)
    monkeypatch.setattr(issuance, 'datetime', clock)
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    normal = world.ancestry.normal
    original_chain = normal.chain
    publication = api._publication
    write, save = world.io.write_issuance, world.io.save_result
    chain_head: list[bool] = []

    def slow_chain(request: dict[str, Any], original: ModuleType) -> object:
        nonlocal now
        assert world.ex_held and world.pg.live is not None and not world.pg.cleanup_quiet_confirmed
        chain_head.append(world.io.issuance() is not None)
        now += timedelta(seconds=4)
        return original_chain(request, original)

    def timed_write(raw: bytes) -> None:
        nonlocal now
        write(raw)
        if _object(raw, 65536)['phase'] == 'CLAIMED':
            now += timedelta(seconds=21)

    def timed_save(operation_id: str, raw: bytes) -> None:
        nonlocal now
        save(operation_id, raw)
        now += timedelta(seconds=10 if late_at == 'result' else 8)

    def timed_publication(*args: Any, **kwargs: Any) -> object:
        nonlocal now
        plan = publication(*args, **kwargs)
        if late_at == 'prepare':
            now += timedelta(seconds=2)
        return plan

    def render_records(original: ModuleType, namespace: dict[str, Any], request: dict[str, Any],
                       observation: dict[str, Any], source: dict[str, Any],
                       artifacts: dict[str, str]) -> object:
        _, claim = ledger._head()
        assert original is world.ancestry.original
        proofs = namespace['_issuance_proofs']
        verified = copy.deepcopy(world.ancestry.proofs)
        returned = proofs(request, source, artifacts)
        assert returned == verified
        assert type(returned['native']['mode_evidence']) is ModeEvidence
        assert list(returned) == list(verified)
        returned['native']['verified'] = False
        assert proofs(request, source, artifacts) == world.ancestry.proofs == verified
        changed: tuple[tuple[dict[str, Any], dict[str, Any], dict[str, str]], ...] = (
            ({**request, 'issuer': 'other'}, source, artifacts),
            ({**request, 'valid_until': claim.issued_at.isoformat()}, source, artifacts),
            ({**request, 'coverage': {}}, source, artifacts),
            ({**request, 'artifacts': {}}, source, artifacts),
            (request, {'revision': 'different'}, artifacts),
            (request, source, {}),
        )
        for args in changed:
            with pytest.raises(QualificationUnavailable, match='requalification_native_changed'):
                proofs(*args)
        assert request['valid_until'] == claim.valid_until.isoformat()
        assert observation['observed_at'] == claim.issued_at.isoformat()
        records = model_render(world.ancestry, world.base, claim, world.pg.live, '')['records']
        evidence = records['evidence']
        catalog_sha = observation['sections']['catalog']['metadata']['catalog_after_sha256']
        evidence['billing_contracts'] = [{**row, 'catalog_sha256': catalog_sha}
                                         for row in evidence['billing_contracts']]
        return records

    monkeypatch.setattr(normal, 'chain', slow_chain)
    monkeypatch.setattr(world.io, 'write_issuance', timed_write)
    monkeypatch.setattr(world.io, 'save_result', timed_save)
    monkeypatch.setattr(api, '_render_first_records', render_records)
    monkeypatch.setattr(api, '_publication', timed_publication)
    stale = late_at != 'none'
    assert await world.run() == ('ABORTED_STALE_NO_REISSUE' if stale else 'COMMITTED')
    head, claim = ledger._head()
    assert chain_head == [False] and world.renders == [claim.operation_id]
    assert head['result_sha256'] == sha256(world.io.results[claim.operation_id])
    assert head['phase'] == ('ABORTED' if stale else 'COMPLETED')
    if stale:
        assert head['reason'] == 'result_stale' and world.io.current() == claim.expected_manifest
        assert 'pg-commit' not in world.events


@pytest.mark.asyncio
async def test_renderer_preflight_failure_is_sanitized_before_issuance(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)

    def fail_chain(*_args: object) -> None:
        raise ValueError('private renderer detail')

    monkeypatch.setattr(world.ancestry.normal, 'chain', fail_chain)
    before = world.io.issuance()
    results = world.io.results.copy()
    with pytest.raises(QualificationUnavailable, match='requalification_render_preflight_failed') as error:
        await world.run()
    assert error.value.__cause__ is None and error.value.__suppress_context__
    assert world.io.issuance() == before and world.io.results == results
    assert not world.renders and 'pg-commit' not in world.events


@pytest.mark.asyncio
@pytest.mark.parametrize("result_age", [24, 31, 21600, -1])
async def test_fresh_requalification_publishes_directly_and_expired_result_stays_negative(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch, result_age: int,
) -> None:
    world = World(api, monkeypatch)
    now = datetime.now(UTC)
    clock = SimpleNamespace(now=lambda _tz: now)
    monkeypatch.setattr(api, "datetime", clock)
    monkeypatch.setattr(issuance, "datetime", clock)
    save = world.io.save_result
    write = world.io.write_issuance

    def timed_save(operation_id: str, raw: bytes) -> None:
        nonlocal now
        save(operation_id, raw)
        now += timedelta(seconds=result_age)

    def timed_write(raw: bytes) -> None:
        nonlocal now
        write(raw)
        if _object(raw, 65536)["phase"] == "RESULT_SAVED":
            now += timedelta(seconds=12)

    monkeypatch.setattr(world.io, "save_result", timed_save)
    monkeypatch.setattr(world.io, "write_issuance", timed_write)
    expected = world.io.current()
    outcome = await world.run()
    phases = [_object(raw, 65536)["phase"] for raw in world.io.issuance_audit]
    assert len(world.renders) == 1
    if 0 <= result_age <= 30:
        assert outcome == "COMMITTED" and phases == ["CLAIMED", "PREPARED", "COMPLETED"]
        assert world.io.current() != expected and "pg-commit" in world.events
    else:
        assert outcome == "ABORTED_STALE_NO_REISSUE" and phases == ["CLAIMED", "ABORTED"]
        ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
        head, claim = ledger._head()
        assert head["result_sha256"] == sha256(world.io.results[claim.operation_id])
        assert _object(world.io.issuance_audit[-1], 65536) == head
        assert world.io.current() == expected and "pg-commit" not in world.events
        assert world.control["state"] == "REQUALIFICATION_REQUIRED"
        assert _object(world.identity, 16384)["state"] == "REQUALIFICATION_REQUIRED"


@pytest.mark.asyncio
async def test_requalification_replays_abort_audit_before_considering_saved_result(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(api, monkeypatch)
    now = datetime.now(UTC)
    clock = SimpleNamespace(now=lambda _tz: now)
    monkeypatch.setattr(api, "datetime", clock)
    monkeypatch.setattr(issuance, "datetime", clock)
    save = world.io.save_result

    def slow_save(operation_id: str, raw: bytes) -> None:
        nonlocal now
        save(operation_id, raw)
        now += timedelta(seconds=31)

    write = world.io.write_issuance

    def crash_after_abort_audit(raw: bytes) -> None:
        if _object(raw, 65536)["phase"] == "ABORTED":
            world.io.issuance_audit.append(raw)
            raise Crash("before aborted head replacement")
        write(raw)

    with monkeypatch.context() as crash:
        crash.setattr(world.io, "save_result", slow_save)
        crash.setattr(world.io, "write_issuance", crash_after_abort_audit)
        with pytest.raises(Crash, match="aborted head"):
            await world.run()

    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    head, claim = ledger._head()
    assert head["phase"] == "CLAIMED"
    now -= timedelta(seconds=15)
    assert await world.run(recover_only=True) == "ABORTED_STALE_NO_REISSUE"
    assert ledger._head()[0]["phase"] == "ABORTED" and ledger._head()[1] == claim
    assert world.io.current() == claim.expected_manifest
    assert world.renders == [claim.operation_id] and "pg-commit" not in world.events


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['CLAIMED', 'PREPARED'])
async def test_saved_result_with_requal_db_rejects_new_session_without_reactivation(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    world = World(api, monkeypatch)
    original_publication = api._publication
    original_commit = api.RootPostgresEX.commit

    def stop_publication(*args: object, **kwargs: object) -> object:
        raise Crash('before publication')

    async def stop_commit(self: Any, **kwargs: object) -> object:
        raise Crash('before activation')

    if phase == 'CLAIMED':
        monkeypatch.setattr(api, '_publication', stop_publication)
    else:
        monkeypatch.setattr(api.RootPostgresEX, 'commit', stop_commit)
    with pytest.raises(Crash):
        await world.run()
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    head, claim = ledger._head()
    assert head['phase'] == phase and claim is not None
    result = world.io.read_result(claim.operation_id)
    assert result is not None
    monkeypatch.setattr(api, '_publication', original_publication)
    monkeypatch.setattr(api.RootPostgresEX, 'commit', original_commit)
    with pytest.raises(QualificationUnavailable, match='saved_context_changed'):
        await world.run(recover_only=True)
    assert ledger._head()[1] == claim and world.io.read_result(claim.operation_id) == result
    assert len(world.renders) == 1 and world.spawns == 2
    assert 'pg-commit' not in world.events and 'fs-active' not in world.events
    assert world.control['state'] == 'REQUALIFICATION_REQUIRED'


@pytest.mark.asyncio
@pytest.mark.parametrize('remaining_service_seconds, claim_limited', [
    (90.0, False), (45.0, False), (90.0, True),
])
async def test_actual_caller_finishes_sameop_after_native_busy_quiet_and_readonly_tail(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch, remaining_service_seconds: float, claim_limited: bool,
) -> None:
    """Real caller/ledger and native cleanup classes; pipes/Root/SQL are models."""
    native_factory = api._native_finalizer
    world = World(api, monkeypatch)
    model_commit = api.RootPostgresEX.commit
    static = api._static
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    filesystem_seconds = 0.0
    owner = asyncio.current_task()

    def slow_final_static(policy: InstallationPolicy) -> str:
        nonlocal filesystem_seconds
        result = cast(str, static(policy))
        if world.sh_held:
            filesystem_seconds = 15.557  # Duration observed in the installed service.
        return result

    complete = IssuanceLedger.complete
    finish_pending = api._finish_pending

    async def near_expiry(*args: object, **kwargs: object) -> str:
        _, claim = IssuanceLedger(world.io, max_lifetime_seconds=21600)._head()
        observation_time = claim.valid_until - timedelta(seconds=45)

        class WallClock:
            @staticmethod
            def now(tz: tzinfo | None = None) -> datetime:
                return observation_time

        with monkeypatch.context() as scoped:
            scoped.setattr(api, 'datetime', WallClock)
            return cast(str, await finish_pending(*args, **kwargs))

    if claim_limited:
        monkeypatch.setattr(api, '_finish_pending', near_expiry)

    def slow_complete(ledger: IssuanceLedger) -> None:
        nonlocal filesystem_seconds
        complete(ledger)
        assert world.sh_held
        filesystem_seconds = 48.651  # Observed commit to durable completion.

    monkeypatch.setattr(IssuanceLedger, 'complete', slow_complete)
    monkeypatch.setattr(api, '_static', slow_final_static)
    monkeypatch.setattr(loop, 'time', lambda: monotonic() + filesystem_seconds)
    original: pgmod.RootPostgresEX | None = None
    final: pgmod.RootPostgresFinalizer | None = None
    observed: list[bytes] = []
    outputs = iter((b'busy', b'quiet', b'quiet'))
    writes: list[bytes] = []
    native_enter = pgmod.RootPostgresEX.__aenter__
    native_exit = pgmod.RootPostgresEX.__aexit__
    final_enter = pgmod.RootPostgresFinalizer.__aenter__
    final_exit = pgmod.RootPostgresFinalizer.__aexit__

    def require(self: pgmod.RootPostgresEX) -> None:
        assert asyncio.current_task() is owner and world.ex_held

    async def enter(self: pgmod.RootPostgresEX) -> pgmod.RootPostgresEX:
        nonlocal original
        if type(self) is not pgmod.RootPostgresEX:
            return await native_enter(self)
        assert _object(world.identity, 16384)['state'] == 'REQUALIFICATION_REQUIRED'
        original = self
        world.pg = self
        world.spawns += 1
        world.events.append('writable-spawn')
        self._group, self._process_start_ticks = 200, 300
        self.process = cast(asyncio.subprocess.Process, ProcessModel())
        self.live = {**world.live, 'control': copy.deepcopy(world.control),
                     'backend_pid': 400, 'transaction_id': 500}
        world.saved_cleanup = self.export_cleanup_identity()
        return self

    async def probe(self: pgmod.RootPostgresEX) -> None:
        require(self)

    async def commit(self: pgmod.RootPostgresEX, *, new_policy_sha256: str,
                     new_protected_secret_ids: tuple[UUID, ...]) -> dict[str, object]:
        self.arm_activation_deadline()
        return cast(dict[str, object], await model_commit(self,
            new_policy_sha256=new_policy_sha256, new_protected_secret_ids=new_protected_secret_ids))

    async def close(self: pgmod.RootPostgresEX, *exc: object) -> None:
        await native_exit(self, *exc)
        if type(self) is pgmod.RootPostgresEX:
            assert self.cleanup_quiet_confirmed and self._budget.remaining == 0
            world.events.append('mutating-quiet')

    async def enter_final(self: pgmod.RootPostgresFinalizer) -> pgmod.RootPostgresFinalizer:
        nonlocal final
        final = self
        await final_enter(self)
        world.sh_held = True
        world.events.append('readonly-sh')
        return self

    async def close_final(self: pgmod.RootPostgresFinalizer, *exc: object) -> None:
        try:
            await final_exit(self, *exc)
            world.readonly_quiet = self.cleanup_quiet_confirmed
        finally:
            world.sh_held = False

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        if '--command' in args:
            output = next(outputs)
            observed.append(output)
            return cast(asyncio.subprocess.Process, ProcessModel(output))
        rows = [json.dumps({'schema': schema, 'transaction_id': 123, 'backend_pid': 456,
                            'control': world.control}).encode()+b'\n'
                for schema in ['root-finalization-live-v1']+['root-finalization-probe-v1']*5]
        return cast(asyncio.subprocess.Process, SessionModel(PipeModel(writes, rows)))

    monkeypatch.setattr(api, 'RootPostgresEX', pgmod.RootPostgresEX)
    monkeypatch.setattr(pgmod.RootPostgresEX, '__aenter__', enter)
    monkeypatch.setattr(pgmod.RootPostgresEX, '__aexit__', close)
    monkeypatch.setattr(pgmod.RootPostgresEX, 'probe', probe)
    monkeypatch.setattr(pgmod.RootPostgresEX, 'commit', commit)
    monkeypatch.setattr(pgmod.RootPostgresEX, '_require', require)
    monkeypatch.setattr(pgmod.RootPostgresEX, '_group_alive', lambda self: False)
    monkeypatch.setattr(pgmod.RootPostgresEX, '_group_exists', staticmethod(lambda group: False))
    monkeypatch.setattr(pgmod.RootPostgresEX, '_start_ticks', staticmethod(lambda pid: 300))
    monkeypatch.setattr(pgmod.RootPostgresFinalizer, '__aenter__', enter_final)
    monkeypatch.setattr(pgmod.RootPostgresFinalizer, '__aexit__', close_final)
    monkeypatch.setattr(api, '_native_finalizer', native_factory)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    deadline = monotonic() + remaining_service_seconds
    result = await world.run(deadline=deadline)
    head, claim = IssuanceLedger(world.io, max_lifetime_seconds=21600)._head()
    assert claim is not None and world.renders == [claim.operation_id] and world.spawns == 1
    assert original is not None and final is not None
    assert original.cleanup_quiet_confirmed and original._budget.remaining == 0
    assert final.deadline <= deadline - 20.0
    if claim_limited:
        assert final.deadline < deadline - 20.0
    else:
        assert final.deadline == deadline - 20.0
    assert writes[0].startswith(b'BEGIN READ ONLY;') and not any(b'UPDATE ' in raw for raw in writes)
    if remaining_service_seconds == 45.0 or claim_limited:
        assert result == 'HELD_UNKNOWN' and head['phase'] == 'HELD_UNKNOWN'
        assert final.cleanup_marker_confirmed and not final.cleanup_quiet_confirmed
        assert _object(world.identity, 16384)['state'] == 'HELD_UNKNOWN'
        assert observed == [b'busy', b'quiet']
    else:
        assert result == 'COMMITTED' and head['phase'] == 'COMPLETED'
        assert final.cleanup_quiet_confirmed and final._budget.remaining == 0
        assert _object(world.identity, 16384)['state'] == 'ACTIVE'
        assert observed == [b'busy', b'quiet', b'quiet']


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['mutating', 'readonly'])
async def test_cancelled_unknown_cleanup_with_failed_marker_restores_negative_and_latches_operation(
    api: ModuleType, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    world = World(api, monkeypatch)
    world.fail_marker = True
    if stage == 'mutating':
        world.unknown = True
        frame_type = api.RootPostgresEX
    else:
        world.finalizer_unknown = True
        factory = api._native_finalizer
        frame_type = type(factory(world.io, None, None, predecessor=None, deadline=0.0))
    original_exit = frame_type.__aexit__

    async def cancelled_exit(self: Any, *exc: object) -> None:
        await original_exit(self, *exc)
        assert self.cleanup_unknown and not getattr(self, 'cleanup_marker_confirmed', False)
        raise asyncio.CancelledError

    monkeypatch.setattr(frame_type, '__aexit__', cancelled_exit)
    with pytest.raises(QualificationUnavailable, match='cleanup_unconfirmed'):
        await world.run()
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    head, claim = ledger._head()
    assert claim is not None and head['phase'] == 'HELD_UNKNOWN'
    assert _object(world.identity, 16384)['state'] == 'REQUALIFICATION_REQUIRED'
    assert not world.ex_held and not world.sh_held and world.renders == [claim.operation_id]
    with pytest.raises(QualificationUnavailable, match='cleanup_unconfirmed'):
        await world.run(recover_only=True)
    assert world.spawns == 1 and ledger._head()[1] == claim
