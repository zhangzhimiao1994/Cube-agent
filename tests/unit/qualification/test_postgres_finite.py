"""Finite process/pipe models only; no Root, PostgreSQL or OS signaling."""
from __future__ import annotations

import asyncio
import json
import os
from typing import cast
from uuid import UUID

import pytest

from agent_hub.qualification import postgres_ex as pgmod
from agent_hub.qualification.lifecycle import QualificationUnavailable

TENANT = UUID('11111111-1111-4111-8111-111111111111')


class ProcessModel:
    pid = 1234
    returncode: int | None = 0
    stdin: PipeModel | None = None

    def __init__(self, output: bytes = b'quiet', blocked: asyncio.Event | None = None) -> None:
        self.output, self.blocked = output, blocked

    async def communicate(self) -> tuple[bytes, bytes]:
        if self.blocked is not None:
            await self.blocked.wait()
        return self.output, b''

    async def wait(self) -> int:
        return 0


class PipeModel:
    def __init__(self, writes: list[bytes], lines: list[bytes]) -> None:
        self.writes, self.lines = writes, lines

    def write(self, raw: bytes) -> None:
        self.writes.append(raw)

    async def drain(self) -> None:
        return None

    async def readline(self) -> bytes:
        return self.lines.pop(0)


class SessionModel(ProcessModel):
    def __init__(self, pipe: PipeModel) -> None:
        super().__init__()
        self.stdin = pipe
        self.stdout = pipe
        self.returncode = None

    async def wait(self) -> int:
        self.returncode = 0
        return 0


def active() -> dict[str, object]:
    return {'epoch': 7, 'policy_sha256': 'a' * 64, 'state': 'ACTIVE', 'tenant_id': str(TENANT),
            'protected_secret_ids': ['22222222-2222-4222-8222-222222222222']}


def saved() -> dict[str, object]:
    return {'schema': 'root-pg-cleanup-identity-v1', 'root_pid': 9001, 'process_group': 9002,
            'process_start_ticks': 123, 'application_name': 'agent-hub-qualification-requal-9001',
            'backend_pid': 9003, 'transaction_id': 9004}


def model(pg: pgmod.RootPostgresEX, monkeypatch: pytest.MonkeyPatch) -> None:
    pg.process = cast(asyncio.subprocess.Process, ProcessModel())
    monkeypatch.setattr(pg, '_require', lambda: None)  # Native authority boundary only.
    monkeypatch.setattr(pg, '_group_alive', lambda: False)
    monkeypatch.setattr(pg, '_group_exists', lambda group: False)


@pytest.mark.asyncio
async def test_busy_is_finite_two_spaced_probes_marker_failure_not_durable(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = asyncio.current_task()
    markers: list[str] = []
    starts: list[float] = []

    def marker() -> None:
        assert asyncio.current_task() is owner
        markers.append('negative_attempt')
        raise OSError('modeled disk failure')

    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard',
        tenant_id=TENANT, on_cleanup_unknown=marker)
    model(pg, monkeypatch)

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        starts.append(asyncio.get_running_loop().time())
        assert '--command' in args
        return cast(asyncio.subprocess.Process, ProcessModel(b'busy'))

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    with pytest.raises(QualificationUnavailable, match='requalification_cleanup_unknown'):
        await pg._close_shielded()
    assert len(starts) == 2 and starts[1] - starts[0] >= 1.0
    assert pg.cleanup_unknown and not pg.cleanup_quiet_confirmed and not pg.cleanup_marker_confirmed
    assert markers == ['negative_attempt'] and pg.process is not None


@pytest.mark.asyncio
async def test_quiet_requires_observer_reap_and_consumes_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard', tenant_id=TENANT)
    model(pg, monkeypatch)
    count = 0

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        nonlocal count
        count += 1
        return cast(asyncio.subprocess.Process, ProcessModel())

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    await pg._close_shielded()
    assert pg.cleanup_quiet_confirmed and not pg.cleanup_unknown and pg.process is None
    assert count == 1 and pg._budget.remaining == 1 and pg._observer_spawn is None


@pytest.mark.asyncio
async def test_cancelled_owner_keeps_absolute_deadline_and_never_spawns_second_live_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    started, blocked = asyncio.Event(), asyncio.Event()
    end = asyncio.get_running_loop().time() + 0.08
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard',
        tenant_id=TENANT, deadline=end)
    model(pg, monkeypatch)
    count = 0

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        nonlocal count
        count += 1
        started.set()
        return cast(asyncio.subprocess.Process, ProcessModel(blocked=blocked))

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    owner = asyncio.create_task(pg._close_shielded())
    await asyncio.wait_for(started.wait(), 1)
    owner.cancel()
    await asyncio.sleep(0)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(owner, 1)
    assert pg.deadline == end and count == 1 and pg.cleanup_unknown and not pg.cleanup_quiet_confirmed


@pytest.mark.asyncio
async def test_successful_marker_is_explicit_and_does_not_invent_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard',
        tenant_id=TENANT, on_cleanup_unknown=lambda: calls.append('negative'),
        deadline=asyncio.get_running_loop().time() - 1)
    model(pg, monkeypatch)
    with pytest.raises(QualificationUnavailable):
        await pg._close_shielded()
    assert calls == ['negative'] and pg.cleanup_marker_confirmed and not pg.cleanup_quiet_confirmed


@pytest.mark.asyncio
async def test_saved_quiet_uses_original_tag_and_backend_not_finalizer_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    kind = pgmod.RootPostgresFinalizer
    end = asyncio.get_running_loop().time() + 2
    frame = kind(database='db', application_role='app', owner_role='guard', tenant_id=TENANT,
        expected_active_control=active(), saved_cleanup_identity=saved(), deadline=end)
    calls: list[tuple[str, int | None]] = []

    async def observe(tag: str, backend: int | None, *, budget: object | None = None) -> None:
        calls.append((tag, backend))

    monkeypatch.setattr(frame, '_require', lambda: None)
    monkeypatch.setattr(frame, '_group_exists', lambda group: False)
    monkeypatch.setattr(frame, '_observe', observe)
    await frame.verify_saved_cleanup()
    assert calls == [('agent-hub-qualification-requal-9001', 9003)]
    assert frame.deadline == end and not frame.cleanup_quiet_confirmed
    with pytest.raises(QualificationUnavailable, match='readonly_no_activation'):
        await frame.commit(new_policy_sha256='a' * 64, new_protected_secret_ids=(UUID(int=1),))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('filesystem_seconds', 'second_wait_seconds', 'second_timeout'),
    [(15.557, 2.1, 2.0), (36.0, 1.1, 1.0)],
)
async def test_finalizer_enforces_cumulative_io_and_absolute_wall_deadlines(
    monkeypatch: pytest.MonkeyPatch,
    filesystem_seconds: float,
    second_wait_seconds: float,
    second_timeout: float,
) -> None:
    loop = asyncio.get_running_loop()
    now = 100.0
    frame = pgmod.RootPostgresFinalizer(database='db', application_role='app', owner_role='guard',
        tenant_id=TENANT, expected_active_control=active(), saved_cleanup_identity=saved(), deadline=140.0)
    native_waits = iter((3.0, second_wait_seconds))
    timeouts: list[float] = []

    async def wait(
        futures: set[asyncio.Future[str]], *, timeout: float,
    ) -> tuple[set[asyncio.Future[str]], set[asyncio.Future[str]]]:
        nonlocal now
        assert all(future.done() for future in futures)
        timeouts.append(timeout)
        now += next(native_waits)
        return futures, set()

    monkeypatch.setattr(loop, 'time', lambda: now)
    monkeypatch.setattr(asyncio, 'wait', wait)
    ready: asyncio.Future[str] = loop.create_future()
    ready.set_result('readback')

    assert await frame._bounded(ready, 10.0) == 'readback'
    now += filesystem_seconds
    with pytest.raises(QualificationUnavailable, match='requalification_deadline_or_io_unknown'):
        await frame._bounded(ready, 10.0)
    assert timeouts == [5.0, second_timeout]
    assert frame.deadline == 140.0


@pytest.mark.asyncio
@pytest.mark.parametrize('late_child', ['observer', 'session'])
async def test_finalizer_retains_ownership_when_spawn_finishes_at_deadline(
    monkeypatch: pytest.MonkeyPatch, late_child: str,
) -> None:
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    end = clock() + 5.0
    signals: list[tuple[int, int]] = []
    markers: list[str] = []
    writes: list[bytes] = []
    observer = ProcessModel()
    session = cast(asyncio.subprocess.Process, SessionModel(PipeModel(writes, [])))
    observer_live = False

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        nonlocal elapsed, observer_live
        if '--command' in args:
            if late_child == 'observer':
                observer_live = True
                elapsed = 5.1
            return cast(asyncio.subprocess.Process, observer)
        assert late_child == 'session'
        elapsed = 5.1
        return session

    def stop_observer(pid: int, sig: int) -> None:
        nonlocal observer_live
        signals.append((pid, sig))
        observer_live = False

    frame = pgmod.RootPostgresFinalizer(database='db', application_role='app', owner_role='guard',
        tenant_id=TENANT, expected_active_control=active(), saved_cleanup_identity=saved(), deadline=end,
        on_cleanup_unknown=lambda: markers.append('unconfirmed'))
    monkeypatch.setattr(loop, 'time', lambda: clock() + elapsed)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(frame, '_require', lambda: None)
    monkeypatch.setattr(frame, '_start_ticks', lambda pid: 123)
    monkeypatch.setattr(frame, '_group_exists', lambda pid: observer_live and pid == observer.pid)
    monkeypatch.setattr(pgmod._groups, 'killpg', stop_observer, raising=False)

    with pytest.raises(QualificationUnavailable):
        await frame.__aenter__()
    assert frame.deadline == end and not frame.cleanup_quiet_confirmed and not writes
    if late_child == 'observer':
        assert signals == [(observer.pid, 9)] and not observer_live
    else:
        assert frame.process is session
        assert frame.cleanup_unknown and frame.cleanup_marker_confirmed and markers == ['unconfirmed']


def test_saved_identity_rejects_unknown_fields_and_bool_pid() -> None:
    kind = pgmod.RootPostgresFinalizer
    for bad in ({**saved(), 'secret': 'never export'}, {**saved(), 'root_pid': True}):
        with pytest.raises(QualificationUnavailable):
            kind(database='db', application_role='app', owner_role='guard', tenant_id=TENANT,
                 expected_active_control=active(), saved_cleanup_identity=bad, deadline=1.0)


def test_export_projects_only_closed_safe_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard', tenant_id=TENANT)
    monkeypatch.setattr(pg, '_require', lambda: None)
    pg._group, pg._process_start_ticks = 12, 34
    pg.live = {'backend_pid': 56, 'transaction_id': 78, 'secret': 'never export'}
    facts = pg.export_cleanup_identity()
    assert facts == {'schema': 'root-pg-cleanup-identity-v1', 'root_pid': os.getpid(),
        'process_group': 12, 'process_start_ticks': 34, 'application_name': pg.application_name,
        'backend_pid': 56, 'transaction_id': 78}


@pytest.mark.asyncio
async def test_finalizer_holds_readonly_sh_across_caller_cas_and_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    writes: list[bytes] = []
    lines = [json.dumps({'schema': schema, 'transaction_id': 123, 'backend_pid': 456,
                        'control': active()}).encode() + b'\n'
             for schema in ('root-finalization-live-v1', 'root-finalization-probe-v1')]
    session = SessionModel(PipeModel(writes, lines))
    calls: list[str] = []
    owner = asyncio.current_task()
    frame = pgmod.RootPostgresFinalizer(database='db', application_role='app', owner_role='guard',
        tenant_id=TENANT, expected_active_control=active(), saved_cleanup_identity=saved(),
        deadline=asyncio.get_running_loop().time() + 3)

    def require() -> None:
        assert asyncio.current_task() is owner

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        if '--command' in args:
            calls.append('readonly_observer')
            return cast(asyncio.subprocess.Process, ProcessModel())
        calls.append('readonly_session')
        return cast(asyncio.subprocess.Process, session)

    monkeypatch.setattr(frame, '_require', require)
    monkeypatch.setattr(frame, '_start_ticks', lambda pid: 123)
    monkeypatch.setattr(frame, '_group_exists', lambda group: False)
    monkeypatch.setattr(frame, '_group_alive', lambda: False)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    async with frame:
        await frame.probe()
        assert session.returncode is None
        writes.append(b'CALLER_FS_CAS_AND_LEDGER')
    assert frame.cleanup_quiet_confirmed and calls.count('readonly_observer') == 2
    assert writes[0].startswith(b'BEGIN READ ONLY;')
    assert not any(b'UPDATE ' in raw for raw in writes)
    assert writes[-2:] == [b'CALLER_FS_CAS_AND_LEDGER', b'ROLLBACK;\n\\q\n']


@pytest.mark.asyncio
async def test_expired_entry_cannot_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard',
        tenant_id=TENANT, deadline=asyncio.get_running_loop().time() - 1)
    monkeypatch.setattr(pg, '_require', lambda: None)

    async def forbidden(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        pytest.fail('expired entry attempted spawn')

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', forbidden)
    with pytest.raises(QualificationUnavailable, match='deadline'):
        await pg.__aenter__()


@pytest.mark.asyncio
async def test_entry_cancellation_adopts_only_spawn_before_finite_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard',
        tenant_id=TENANT, deadline=asyncio.get_running_loop().time() + 3)
    session = SessionModel(PipeModel([], []))
    starts: list[str] = []

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        if '--command' in args:
            starts.append('observer')
            return cast(asyncio.subprocess.Process, ProcessModel())
        starts.append('owned')
        started.set()
        await release.wait()
        return cast(asyncio.subprocess.Process, session)

    monkeypatch.setattr(pg, '_require', lambda: None)
    monkeypatch.setattr(pg, '_group_exists', lambda group: False)
    monkeypatch.setattr(pg, '_group_alive', lambda: False)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    owner = asyncio.create_task(pg.__aenter__())
    await asyncio.wait_for(started.wait(), 1)
    owner.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(owner, 1)
    assert starts == ['owned', 'observer'] and pg.cleanup_quiet_confirmed and session.returncode == 0


@pytest.mark.asyncio
async def test_slow_preparation_does_not_consume_activation_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard', tenant_id=TENANT)
    monkeypatch.setattr(pg, '_require', lambda: None)
    # Model the elapsed entry/native-prepare phase, not a changed claim expiry.
    pg._deadline = asyncio.get_running_loop().time() - 200

    async def acknowledged(*, new_policy_sha256: str, new_protected_secret_ids: tuple[UUID, ...]) -> dict[str, object]:
        assert pg.deadline - asyncio.get_running_loop().time() > 39
        assert 0 < pg._remaining() <= 8
        return {'ack': True}

    monkeypatch.setattr(pg, '_commit', acknowledged)
    assert await pg.commit(new_policy_sha256='a' * 64, new_protected_secret_ids=(UUID(int=1),)) == {'ack': True}
    armed = pg.deadline
    assert pg.arm_activation_deadline() == armed


@pytest.mark.asyncio
async def test_pre_activation_failure_gets_finite_fresh_cleanup_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard', tenant_id=TENANT)
    model(pg, monkeypatch)
    pg._deadline = asyncio.get_running_loop().time() - 200

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        return cast(asyncio.subprocess.Process, ProcessModel())

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    await pg._close_shielded()
    assert pg.cleanup_quiet_confirmed and 0 < pg._remaining() <= 40


@pytest.mark.asyncio
async def test_explicit_deadline_never_extends_on_activation_or_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    end = asyncio.get_running_loop().time() - 1
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard', tenant_id=TENANT, deadline=end)
    model(pg, monkeypatch)
    assert pg.arm_activation_deadline() == end
    with pytest.raises(QualificationUnavailable):
        await pg._close_shielded()
    assert pg.deadline == end


@pytest.mark.asyncio
async def test_busy_then_quiet_predecessor_can_finish_same_operation_readonly_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = pgmod.RootPostgresEX(database='db', application_role='app', owner_role='guard', tenant_id=TENANT,
        deadline=asyncio.get_running_loop().time() + 4)
    model(pg, monkeypatch)
    pg._group, pg._process_start_ticks = 12, 34
    pg.live = {'backend_pid': 56, 'transaction_id': 78}
    original_identity = pg.export_cleanup_identity()
    pg.committed = True
    outputs = iter((b'busy', b'quiet', b'quiet'))
    observer_count = 0
    writes: list[bytes] = []
    rows = [json.dumps({'schema': schema, 'transaction_id': 123, 'backend_pid': 456,
                       'control': active()}).encode() + b'\n'
            for schema in ('root-finalization-live-v1', 'root-finalization-probe-v1')]
    session = SessionModel(PipeModel(writes, rows))

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        nonlocal observer_count
        if '--command' in args:
            observer_count += 1
            return cast(asyncio.subprocess.Process, ProcessModel(next(outputs)))
        return cast(asyncio.subprocess.Process, session)

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    await pg._close_shielded()
    assert pg.cleanup_quiet_confirmed and pg._budget.remaining == 0 and observer_count == 2
    end = pg.deadline
    frame = pgmod.RootPostgresFinalizer(database='db', application_role='app', owner_role='guard',
        tenant_id=TENANT, expected_active_control=active(), saved_cleanup_identity=original_identity,
        deadline=end, predecessor=pg)
    monkeypatch.setattr(frame, '_require', lambda: None)
    monkeypatch.setattr(frame, '_start_ticks', lambda pid: 123)
    monkeypatch.setattr(frame, '_group_exists', lambda group: False)
    monkeypatch.setattr(frame, '_group_alive', lambda: False)
    async with frame:
        await frame.probe()
        writes.append(b'SAME_OPERATION_FS_CAS_LEDGER_COMPLETE')
    assert frame.cleanup_quiet_confirmed and not frame.cleanup_unknown
    assert frame.deadline == end and pg.deadline == end and observer_count == 3
    assert frame._budget.remaining == 0 and pg._budget.remaining == 0
