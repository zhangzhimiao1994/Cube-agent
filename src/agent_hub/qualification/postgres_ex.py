"""Root OS-authenticated PostgreSQL EX transaction, held across issuer/CAS.

Only fixed local psql/runuser executables. No password, arbitrary SQL endpoint,
remote host, caller's `fenced` flag, or transaction release after collection.
"""
from __future__ import annotations

import asyncio
import math
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol, Self, TypeVar, cast
from uuid import UUID

from .collector import require_native_shared
from .lifecycle import QualificationUnavailable, _need, _object
from .locking import _held
from .publication import harden_root_process
from .store import RootNamespace

MAX_RESPONSE_BYTES = 16_777_216
_COMMITTED = b'QUALIFICATION_REQUALIFICATION_COMMITTED_V1'
_T = TypeVar('_T')


@dataclass
class _ProbeBudget:
    remaining: int = 2


def _cleanup_identity(value: Mapping[str, object]) -> dict[str, object]:
    fields = {'schema', 'root_pid', 'process_group', 'process_start_ticks',
              'application_name', 'backend_pid', 'transaction_id'}
    _need(isinstance(value, Mapping) and set(value) == fields
          and type(value['schema']) is str and value['schema'] == 'root-pg-cleanup-identity-v1',
          'requalification_cleanup_identity')
    for key in ('root_pid', 'process_group', 'backend_pid', 'transaction_id', 'process_start_ticks'):
        limit = 2**63 - 1 if key in {'transaction_id', 'process_start_ticks'} else 2**31 - 1
        _need(type(value[key]) is int and 0 < cast(int, value[key]) <= limit,
              'requalification_cleanup_identity')
    _need(type(value['application_name']) is str
          and value['application_name'] == 'agent-hub-qualification-requal-' + str(value['root_pid']),
          'requalification_cleanup_identity')
    return {key: value[key] for key in fields}


class _ProcessGroups(Protocol):
    O_NOFOLLOW: int
    O_CLOEXEC: int

    def killpg(self, pgid: int, signal: int) -> None: ...


_groups=cast(_ProcessGroups,os)


class RootPostgresEX:
    def __init__(self, *, database: str, application_role: str, owner_role: str, tenant_id: UUID,
                 unix_socket: str | None = None, port: int = 5432,
                 on_cleanup_unknown: Callable[[], None] | None = None,
                 deadline: float | None = None) -> None:
        for value in (database, application_role, owner_role):
            _need(re.fullmatch('[A-Za-z_][A-Za-z0-9_]{0,62}',value) is not None, 'requalification_database_identifier')
        _need(type(port) is int and 0 < port < 65536, 'requalification_database_port')
        if unix_socket is not None:
            path = PurePosixPath(unix_socket)
            _need(path.is_absolute() and '..' not in path.parts and path.as_posix()==unix_socket,
                  'requalification_database_socket')
        self.database,self.application_role,self.owner_role,self.tenant_id = database,application_role,owner_role,tenant_id
        self.unix_socket,self.port = unix_socket,port
        self.process: asyncio.subprocess.Process | None = None
        self.live: dict[str,object] | None = None
        self._task: object | None = None
        self._pid = os.getpid()
        self.committed = False
        self._group: int | None = None
        _need(deadline is None or (type(deadline) is float and math.isfinite(deadline)),
              'requalification_deadline')
        self._deadline = deadline
        self._deadline_locked = deadline is not None
        self._stage_deadline: float | None = None
        self._budget = _ProbeBudget()
        self.on_cleanup_unknown = on_cleanup_unknown
        self._cleanup_unknown = False
        self._cleanup_quiet_confirmed = False
        self._cleanup_marker_confirmed = False
        self._marker_attempted = False
        self._spawn: asyncio.Task[asyncio.subprocess.Process] | None = None
        self._observer_spawn: asyncio.Task[asyncio.subprocess.Process] | None = None
        self._observer: asyncio.subprocess.Process | None = None
        self._process_start_ticks: int | None = None
        self.application_name='agent-hub-qualification-requal-'+str(os.getpid())

    def _start_deadline(self) -> None:
        now = asyncio.get_running_loop().time()
        self._deadline = min(now + 40.0, self._deadline) if self._deadline is not None else now + 40.0

    @property
    def deadline(self) -> float:
        _need(self._deadline is not None, 'requalification_deadline_missing')
        assert self._deadline is not None
        return self._deadline

    def arm_activation_deadline(self) -> float:
        """Arm once at activation, excluding prior synchronous preparation."""
        self._require()
        if not self._deadline_locked:
            self._deadline = asyncio.get_running_loop().time() + 40.0
            self._deadline_locked = True
        return self.deadline

    @property
    def cleanup_unknown(self) -> bool:
        return self._cleanup_unknown

    @property
    def cleanup_quiet_confirmed(self) -> bool:
        return self._cleanup_quiet_confirmed

    @property
    def cleanup_marker_confirmed(self) -> bool:
        return self._cleanup_marker_confirmed

    def _remaining(self) -> float:
        end = min(self.deadline, self._stage_deadline) if self._stage_deadline is not None else self.deadline
        return max(0.0, end - asyncio.get_running_loop().time())

    async def _bounded(self, operation: Awaitable[_T], seconds: float, *, retain: bool = False) -> _T:
        future = asyncio.ensure_future(operation)
        try:
            done, _ = await asyncio.wait({future}, timeout=min(seconds, self._remaining()))
            _need(bool(done), 'requalification_deadline_or_io_unknown')
            return future.result()
        except BaseException:
            if not retain:
                future.cancel()
            raise

    def _notify_owner(self) -> None:
        if self._marker_attempted:
            return
        self._marker_attempted = True
        try:
            self._require()
            if self.on_cleanup_unknown is not None:
                self.on_cleanup_unknown()
                self._cleanup_marker_confirmed = True
        except Exception:  # noqa: BLE001 - A failed marker never confirms durable HOLD or quiet.
            # Marker failure is not durable success and is never positive authority.
            return

    def _begin_sql(self) -> bytes:
        from .requalification_sql import begin_requalification_sql
        return begin_requalification_sql(tenant_id=self.tenant_id,
            application_role=self.application_role, owner_role=self.owner_role)

    def _snapshot_schema(self) -> str:
        return 'root-requalification-live-v1'

    @staticmethod
    def _start_ticks(pid: int) -> int:
        with RootNamespace(Path('/proc') / str(pid)).held() as parent:
            fd = os.open('stat', os.O_RDONLY | _groups.O_NOFOLLOW | _groups.O_CLOEXEC, dir_fd=parent)
            try:
                raw = os.read(fd, 4096)
            finally:
                os.close(fd)
        fields = raw.rsplit(b') ', 1)[-1].split()
        _need(len(fields) > 19 and fields[19].isdigit(), 'requalification_child_starttime')
        return int(fields[19])

    def _adopt(self) -> None:
        if self.process is None and self._spawn is not None and self._spawn.done():
            self.process = self._spawn.result()
            self._group = self.process.pid

    def export_cleanup_identity(self) -> dict[str, object]:
        self._require()
        _need(self.live is not None and self._group is not None and self._process_start_ticks is not None,
              'requalification_cleanup_identity_missing')
        assert self.live is not None
        return _cleanup_identity({'schema': 'root-pg-cleanup-identity-v1', 'root_pid': self._pid,
            'process_group': self._group, 'process_start_ticks': self._process_start_ticks,
            'application_name': self.application_name, 'backend_pid': self.live['backend_pid'],
            'transaction_id': self.live['transaction_id']})

    def require_control_reader(self) -> None:
        """Only the fixed, read-only control query can use a shared lease."""
        harden_root_process()
        require_native_shared()
        _need(self._pid == os.getpid() and (self._task is None or self._task is asyncio.current_task()),
              'requalification_transaction_owner')

    def _require(self) -> None:
        self.require_control_reader()
        held = _held.get()
        _need(held is not None and held.exclusive and held.lease.exclusive,
              'requalification_identity_ex_required')

    async def __aenter__(self) -> Self:
        self._require()
        self._task = asyncio.current_task()
        self._start_deadline()
        _need(self._remaining() > 0, 'requalification_deadline')
        argv = ['/usr/sbin/runuser','-u','postgres','--','/usr/bin/psql','-X','-qAt','-v','ON_ERROR_STOP=1',
                '--username','postgres','--dbname',self.database,'--port',str(self.port)]
        if self.unix_socket is not None:
            argv.extend(('--host',self.unix_socket))
        self._spawn = asyncio.create_task(asyncio.create_subprocess_exec(*argv,stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,limit=MAX_RESPONSE_BYTES+1,
            start_new_session=True,
            env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','HOME':'/var/lib/postgresql','LANG':'C.UTF-8','LC_ALL':'C.UTF-8',
                 'PGAPPNAME':self.application_name,'PGCONNECT_TIMEOUT':'3'}))
        try:
            await self._bounded(self._spawn, 1.0, retain=True)
            self._adopt()
            assert self.process is not None
            _need(self._remaining() > 0, 'requalification_deadline_or_io_unknown')
            self._process_start_ticks = self._start_ticks(self.process.pid)
            self.live = await self._exchange(self._begin_sql())
            _need(self.live.get('schema')==self._snapshot_schema(), 'requalification_snapshot_schema')
            return self
        except BaseException:
            await self._close_shielded()
            raise

    async def _line(self) -> bytes:
        self._require()
        _need(self.process is not None and self.process.stdout is not None,'requalification_transaction_closed')
        assert self.process is not None and self.process.stdout is not None
        try:
            for _ in range(16):
                raw = await self._bounded(self.process.stdout.readline(), 15.0)
                _need(bool(raw) and len(raw)<=MAX_RESPONSE_BYTES, 'requalification_response_size')
                if raw.strip():
                    return raw.strip()
        except QualificationUnavailable:
            raise
        except Exception:  # noqa: BLE001 - pipe/query errors may contain private metadata.
            raise QualificationUnavailable('requalification_database_response_unknown') from None
        raise QualificationUnavailable('requalification_database_response_unknown')

    async def _exchange(self, sql: bytes) -> dict[str,object]:
        self._require()
        _need(self.process is not None and self.process.stdin is not None and self.process.returncode is None,
              'requalification_transaction_closed')
        assert self.process is not None and self.process.stdin is not None
        self.process.stdin.write(sql)
        await self._bounded(self.process.stdin.drain(), 5.0)
        raw = await self._line()
        return _object(raw,MAX_RESPONSE_BYTES)

    async def probe(self) -> None:
        from .requalification_sql import probe_requalification_sql
        self._require()
        if not self._deadline_locked:
            # Bounded pre-activation I/O; elapsed renderer/static work must not
            # consume the later activation/cleanup/finalizer deadline.
            self._deadline = asyncio.get_running_loop().time() + 40.0
        _need(self.live is not None,'requalification_snapshot_missing')
        assert self.live is not None
        answer = await self._exchange(probe_requalification_sql(transaction_id=cast(int,self.live['transaction_id']),
            backend_pid=cast(int,self.live['backend_pid']),expected_control=cast(Mapping[str,object],self.live['control'])))
        _need(answer.get('transaction_id')==self.live['transaction_id']
              and answer.get('backend_pid')==self.live['backend_pid']
              and answer.get('control')==self.live['control'], 'requalification_transaction_changed')

    async def commit(self, *, new_policy_sha256: str, new_protected_secret_ids: tuple[UUID,...]) -> dict[str,object]:
        self.arm_activation_deadline()
        self._stage_deadline = min(self.deadline, asyncio.get_running_loop().time() + 8.0)
        try:
            return await self._commit(new_policy_sha256=new_policy_sha256,
                                      new_protected_secret_ids=new_protected_secret_ids)
        finally:
            self._stage_deadline = None

    async def _commit(self, *, new_policy_sha256: str, new_protected_secret_ids: tuple[UUID,...]) -> dict[str,object]:
        from .requalification_sql import commit_requalification_sql
        await self.probe()
        assert self.live is not None
        sql = commit_requalification_sql(transaction_id=cast(int,self.live['transaction_id']),backend_pid=cast(int,self.live['backend_pid']),
            expected_control=cast(Mapping[str,object],self.live['control']),new_policy_sha256=new_policy_sha256,
            new_protected_secret_ids=new_protected_secret_ids)
        answer = await self._exchange(sql+b'\n\\echo '+_COMMITTED+b'\n')
        _need(await self._line()==_COMMITTED,'requalification_commit_unknown')
        assert self.process is not None and self.process.stdin is not None
        self.process.stdin.write(b'\\q\n')
        await self._bounded(self.process.stdin.drain(), 2.0)
        _need(await self._bounded(self.process.wait(), 5.0)==0,'requalification_commit_unknown')
        self.committed=True
        return answer

    def _signal_group(self, number: int) -> None:
        process=self.process
        _need(process is not None and self._group==process.pid and self._group>0,'requalification_child_group')
        try:
            _groups.killpg(cast(int,self._group),number)
        except ProcessLookupError:
            pass

    def _group_alive(self) -> bool:
        if self._group is None:
            return False
        try:
            _groups.killpg(self._group,0)
            return True
        except ProcessLookupError:
            return False

    async def _backend_quiet(self) -> None:
        backend = None if self.live is None else cast(int, self.live['backend_pid'])
        await self._observe(self.application_name, backend)

    @staticmethod
    def _group_exists(pgid: int) -> bool:
        try:
            _groups.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False

    async def _observe(self, application: str, backend: int | None, *, budget: _ProbeBudget | None = None) -> None:
        # Independent bounded read-only OS-auth connection; no backend is killed.
        # Application name is fixed by this Root object, never from settings.
        _need(re.fullmatch(r'agent-hub-qualification-(?:requal|final)-[0-9]+',application) is not None,'requalification_cleanup_identity')
        selected_budget = self._budget if budget is None else budget
        _need(selected_budget.remaining > 0 and self._remaining() > 0, 'requalification_probe_budget')
        if self._observer_spawn is not None:
            _need(self._observer_spawn.done(), 'requalification_probe_still_owned')
            self._observer = self._observer_spawn.result()
            _need(self._observer.returncode is not None and not self._group_exists(self._observer.pid),
                  'requalification_probe_still_owned')
            self._observer = None
            self._observer_spawn = None
        selected_budget.remaining -= 1
        selector = "a.application_name='" + application + "'"
        if backend is not None:
            _need(type(backend) is int and 0 < backend <= 2**31 - 1, 'requalification_backend_pid')
            selector += ' OR a.pid=' + str(backend)
        sql=("SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM pg_catalog.pg_stat_activity a "
             "WHERE ("+selector+") AND (a.xact_start IS NOT NULL OR EXISTS("
             "SELECT 1 FROM pg_catalog.pg_locks l WHERE l.pid=a.pid AND l.locktype='advisory' AND l.granted))) "
             "THEN 'quiet' ELSE 'busy' END;")
        argv=['/usr/sbin/runuser','-u','postgres','--','/usr/bin/psql','-X','-qAt','-v','ON_ERROR_STOP=1',
              '--username','postgres','--dbname',self.database,'--port',str(self.port),'--command',sql]
        if self.unix_socket is not None:
            argv.extend(('--host',self.unix_socket))
        self._observer_spawn=asyncio.create_task(asyncio.create_subprocess_exec(*argv,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C.UTF-8','LC_ALL':'C.UTF-8',
                'HOME':'/var/lib/postgresql','PGAPPNAME':'agent-hub-qualification-cleanup','PGCONNECT_TIMEOUT':'3'}))
        try:
            probe = await self._bounded(self._observer_spawn, 1.0, retain=True)
            self._observer = probe
            _need(self._remaining() > 0, 'requalification_deadline_or_io_unknown')
            output,_=await self._bounded(probe.communicate(), 4.0)
            _need(probe.returncode==0 and output.strip()==b'quiet','requalification_backend_cleanup_unknown')
        finally:
            if self._observer is not None:
                probe = self._observer
                if self._group_exists(probe.pid):
                    try:
                        _groups.killpg(probe.pid,9)
                    except ProcessLookupError:
                        pass
                await self._bounded(probe.wait(), 2.0)
                _need(not self._group_exists(probe.pid), 'requalification_probe_cleanup_unknown')
                self._observer = None
                self._observer_spawn = None

    async def _stop_owned(self) -> None:
        process = self.process
        if process is None:
            return
        try:
            if process.returncode is None and process.stdin is not None:
                process.stdin.write(b'\\q\n' if self.committed else b'ROLLBACK;\n\\q\n')
                await self._bounded(process.stdin.drain(), 2.0)
                await self._bounded(process.wait(), 3.0)
        except (OSError, RuntimeError, QualificationUnavailable):
            pass
        if self._group_alive():
            self._signal_group(15)
        try:
            await self._bounded(process.wait(), 1.0)
        except QualificationUnavailable:
            pass
        if self._group_alive():
            self._signal_group(9)
            await self._bounded(process.wait(), 1.0)
        for _ in range(20):
            if not self._group_alive():
                break
            await self._bounded(asyncio.sleep(0.05), 0.1)
        _need(process.returncode is not None and not self._group_alive(),
              'requalification_child_group_cleanup_unknown')

    async def _close(self) -> None:
        try:
            if self.process is None and self._spawn is not None:
                await self._bounded(self._spawn, 1.0, retain=True)
                self._adopt()
            if self.process is None:
                self._cleanup_quiet_confirmed = self._spawn is None
                return
            self._stage_deadline = min(self.deadline, asyncio.get_running_loop().time() + 10.0)
            try:
                await self._stop_owned()
            finally:
                self._stage_deadline = None
            for attempt in range(2):
                try:
                    await self._backend_quiet()
                    self._cleanup_quiet_confirmed = True
                    self.process = None
                    return
                except (OSError, RuntimeError, QualificationUnavailable):
                    if attempt == 1 or self._budget.remaining == 0:
                        break
                    await self._bounded(asyncio.sleep(1.0), 1.1)
        except (OSError, RuntimeError, QualificationUnavailable):
            pass
        self._cleanup_unknown = True

    async def _close_shielded(self) -> None:
        if not self._deadline_locked:
            # Before activation, failure/cancellation gets its own finite
            # cleanup window. After activation or an explicit supplied deadline
            # the original absolute boundary is never refreshed.
            self._deadline = asyncio.get_running_loop().time() + 40.0
            self._deadline_locked = True
        cleanup = asyncio.create_task(self._close())
        cancelled = False
        # Cancellation never resets this absolute deadline or cancels cleanup
        # before the finite budget expires. No indefinite HOLD/wait is used.
        while not cleanup.done() and self._remaining() > 0:
            try:
                await asyncio.wait({cleanup}, timeout=self._remaining())
            except asyncio.CancelledError:
                cancelled = True
        if not cleanup.done():
            cleanup.cancel()
            self._cleanup_unknown = True
        else:
            try:
                cleanup.result()
            except (OSError, RuntimeError, QualificationUnavailable, asyncio.CancelledError):
                self._cleanup_unknown = True
        if not self._cleanup_quiet_confirmed:
            self._cleanup_unknown = True
        if self._cleanup_unknown:
            try:
                self._notify_owner()
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        _need(self._cleanup_quiet_confirmed, 'requalification_cleanup_unknown')

    async def __aexit__(self, *exc: object) -> None:
        await self._close_shielded()


class RootPostgresFinalizer(RootPostgresEX):
    """Fixed readonly SH frame; cannot activate PG or accept arbitrary states."""

    def __init__(self, *, database: str, application_role: str, owner_role: str, tenant_id: UUID,
                 expected_active_control: Mapping[str, object], saved_cleanup_identity: Mapping[str, object],
                 deadline: float, predecessor: RootPostgresEX | None = None,
                 unix_socket: str | None = None, port: int = 5432,
                 on_cleanup_unknown: Callable[[], None] | None = None) -> None:
        from .requalification_sql import active_control
        super().__init__(database=database, application_role=application_role, owner_role=owner_role,
            tenant_id=tenant_id, unix_socket=unix_socket, port=port,
            on_cleanup_unknown=on_cleanup_unknown, deadline=deadline)
        self._expected_active_control = active_control(expected_active_control, tenant_id)
        self._saved_cleanup_identity = _cleanup_identity(saved_cleanup_identity)
        self._predecessor = predecessor
        self._exclusive = predecessor is None
        # Synchronous filesystem validation holds the same SH frame and counts
        # against the supplied wall deadline. Only native waits spend these
        # five seconds, shared by startup, probes, and verified cleanup.
        self._io_seconds_remaining = 5.0
        # The original mutating tag is limited to two observations. The
        # read-only session has one separate tail observation.
        self._saved_budget = _ProbeBudget()
        self._budget = _ProbeBudget(1)
        if predecessor is not None:
            _need(type(predecessor) is RootPostgresEX,
                  'finalization_predecessor_changed')
            self._saved_budget = predecessor._budget
        self.application_name = 'agent-hub-qualification-final-' + str(os.getpid())

    def _start_deadline(self) -> None:
        # The caller has already pinned the service and original-claim limit.
        # The writer's activation window only controls the mutating session.
        _need(self._remaining() > 0, 'requalification_deadline')

    def _remaining(self) -> float:
        return min(super()._remaining(), self._io_seconds_remaining)

    async def _bounded(self, operation: Awaitable[_T], seconds: float, *, retain: bool = False) -> _T:
        clock = asyncio.get_running_loop().time
        started = clock()
        try:
            result = await super()._bounded(operation, seconds, retain=retain)
        finally:
            self._io_seconds_remaining = max(0.0, self._io_seconds_remaining - (clock() - started))
        # A completed spawn must return its handle for adoption and cleanup.
        # Spawn callers check the deadline before using the adopted process.
        if not retain:
            _need(self._remaining() > 0, 'requalification_deadline_or_io_unknown')
        return result

    async def __aenter__(self) -> Self:
        await self.verify_saved_cleanup()
        return await super().__aenter__()

    async def verify_saved_cleanup(self) -> None:
        """Only the saved original group/tag; no ACTIVE frame or DB write."""
        self._require()
        self._start_deadline()
        if self._predecessor is not None:
            self._predecessor._require()
            _need(self._predecessor.committed and self._predecessor.cleanup_quiet_confirmed
                  and self._predecessor.export_cleanup_identity() == self._saved_cleanup_identity,
                  'finalization_predecessor_not_quiet')
        else:
            _need(not self._group_exists(cast(int, self._saved_cleanup_identity['process_group'])),
                  'finalization_saved_group_unknown')
            await self._observe(cast(str, self._saved_cleanup_identity['application_name']),
                                cast(int, self._saved_cleanup_identity['backend_pid']), budget=self._saved_budget)

    def _begin_sql(self) -> bytes:
        from .requalification_sql import begin_finalization_sql
        return begin_finalization_sql(tenant_id=self.tenant_id, application_role=self.application_role,
            owner_role=self.owner_role, expected_active_control=self._expected_active_control,
            exclusive=self._exclusive)

    def _snapshot_schema(self) -> str:
        return 'root-finalization-live-v1'

    async def probe(self) -> None:
        from .requalification_sql import probe_finalization_sql
        self._require()
        _need(self.live is not None, 'requalification_snapshot_missing')
        assert self.live is not None
        answer = await self._exchange(probe_finalization_sql(tenant_id=self.tenant_id,
            application_role=self.application_role, owner_role=self.owner_role,
            expected_active_control=self._expected_active_control,
            transaction_id=cast(int, self.live['transaction_id']), backend_pid=cast(int, self.live['backend_pid']),
            exclusive=self._exclusive))
        _need(answer.get('transaction_id') == self.live['transaction_id']
              and answer.get('backend_pid') == self.live['backend_pid']
              and answer.get('control') == self._expected_active_control, 'finalization_frame_changed')

    async def commit(self, *, new_policy_sha256: str, new_protected_secret_ids: tuple[UUID, ...]) -> dict[str, object]:
        raise QualificationUnavailable('finalization_readonly_no_activation')
