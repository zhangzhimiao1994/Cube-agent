"""Journaled CAS installation, recovery classification, and fixed Linux root writer.

JournaledPublisher is a filesystem transaction engine, NOT an issuer. Its caller
must hold the root issuer lock and shared live-identity fence, and obtain a plan
from the fully verified online issuer. No arbitrary CLI/HTTP publishing endpoint.
"""

from __future__ import annotations

import asyncio
import base64
import os
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager
from types import TracebackType
from typing import Protocol, Self, cast
from uuid import uuid4

from .lifecycle import (
    PublicationPlan,
    QualificationUnavailable,
    _canonical,
    _digest,
    _need,
    _object,
    sha256,
)
from .locking import KernelLease
from .store import CONTROL_DIRECTORY, RootFileStore, RootNamespace, _linux, _name, check_leaf, stamp

MAX_JOURNAL = 65536


def _confirm_identity_durable(namespace: RootNamespace, expected: bytes) -> None:
    """Re-establish identical negative bytes' file AND directory durability."""
    harden_root_process()
    _need(namespace.path==CONTROL_DIRECTORY,'cleanup_identity_namespace')
    with namespace.held() as parent, namespace.leaf('identity.json',maximum=16384) as fd:
        chunks=[]
        remaining=16385
        while remaining:
            part=os.read(fd,remaining)
            if not part: break
            chunks.append(part)
            remaining-=len(part)
        _need(b''.join(chunks)==expected,'cleanup_identity_durable_binding')
        os.fsync(fd)
        os.fsync(parent)
        _need(namespace.read('identity.json',maximum=16384)==expected,'cleanup_identity_durable_readback')


class _Group(Protocol):
    gr_gid: int


class _PosixPublication(Protocol):
    O_NOFOLLOW: int
    O_CLOEXEC: int

    def getuid(self) -> int: ...
    def geteuid(self) -> int: ...
    def fchown(self, fd: int, uid: int, gid: int) -> None: ...
    def fchmod(self, fd: int, mode: int) -> None: ...


class _ResourceLimits(Protocol):
    RLIMIT_CORE: int

    def setrlimit(self, resource: int, limits: tuple[int, int]) -> None: ...


class _Groups(Protocol):
    def getgrnam(self, name: str) -> _Group: ...


def _publish_exclusive(
    parent: int, name: str, raw: bytes, *, require_held: Callable[[], None], short_write: str
) -> bool:
    """Return False only for a contended link. The caller syncs the held directory."""
    import grp

    tmpfile = getattr(os, "O_TMPFILE", 0)
    _need(tmpfile > 0, "publication_tmpfile_unavailable")
    posix = cast(_PosixPublication, os)
    gid = cast(_Groups, grp).getgrnam("agent-hub").gr_gid
    # O_EXCL would make an O_TMPFILE inode impossible to link.
    flags = os.O_WRONLY | tmpfile | posix.O_NOFOLLOW | posix.O_CLOEXEC
    fd = os.open(".", flags, 0o600, dir_fd=parent)
    try:
        posix.fchown(fd, 0, gid)
        posix.fchmod(fd, 0o640)
        remaining = memoryview(raw)
        while remaining:
            count = os.write(fd, remaining)
            _need(0 < count <= len(remaining), short_write)
            remaining = remaining[count:]
        os.fsync(fd)
        info = os.fstat(fd)
        _need(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 0 and info.st_size == len(raw)
            and info.st_uid == 0 and info.st_gid == gid and stat.S_IMODE(info.st_mode) == 0o640,
            "publication_tmpfile_identity",
        )
        require_held()
        try:
            # Linux linkat follows only our open source fd. No named staging
            # file, no destination lookup before creation, no fallback.
            os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=parent, follow_symlinks=True)
        except FileExistsError:
            return False
        linked = os.fstat(fd)
        check_leaf(linked, maximum=len(raw))
        _need(
            stamp(linked) == stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)),
            "publication_leaf_replaced",
        )
        return True
    finally:
        os.close(fd)


class PublicationIO(Protocol):
    def current(self) -> bytes: ...
    def journal(self) -> bytes | None: ...
    def write_journal(self, raw: bytes) -> None: ...
    def publish_evidence(self, digest: str, raw: bytes) -> None: ...
    def evidence(self, digest: str) -> bytes: ...
    def replace_current(self, expected: bytes, new: bytes) -> None: ...


def _encoded(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _decode(value: object) -> bytes:
    _need(type(value) is str and len(value) <= 22000, "journal_encoding")
    try:
        result = base64.b64decode(cast(str, value), validate=True)
    except (ValueError, TypeError):
        raise QualificationUnavailable("journal_encoding") from None
    _need(0 < len(result) <= 16384, "journal_size")
    return result


def _journal(raw: bytes) -> dict[str, object]:
    value = _object(raw, MAX_JOURNAL)
    _need(
        set(value)
        == {"version", "operation_id", "phase", "expected", "next", "evidence_sha256"}
        and type(value["version"]) is int
        and value["version"] == 1
        and value["phase"] in {"PREPARED", "COMMITTED", "ABORTED"},
        "journal_shape",
    )
    _need(
        type(value["operation_id"]) is str
        and len(value["operation_id"]) == 32
        and all(c in "0123456789abcdef" for c in value["operation_id"]),
        "journal_operation",
    )
    _decode(value["expected"])
    _decode(value["next"])
    _digest(value["evidence_sha256"])
    return value


class JournaledPublisher:
    def __init__(self, io: PublicationIO) -> None:
        self.io = io

    def commit(self, plan: PublicationPlan, *, operation_id: str | None = None) -> str:
        _need(
            sha256(plan.expected_manifest) == plan.expected_manifest_sha256,
            "publication_plan_digest",
        )
        prior = self.io.journal()
        if prior is not None:
            _need(
                _journal(prior)["phase"] in {"COMMITTED", "ABORTED"},
                "publication_recovery_required",
            )
        _need(self.io.current() == plan.expected_manifest, "publication_cas")
        record = {
            "version": 1,
            "operation_id": operation_id or uuid4().hex,
            "phase": "PREPARED",
            "expected": _encoded(plan.expected_manifest),
            "next": _encoded(plan.next_manifest),
            "evidence_sha256": sha256(plan.evidence),
        }
        _journal(_canonical(record))
        try:
            self.io.write_journal(_canonical(record))
            self.io.publish_evidence(sha256(plan.evidence), plan.evidence)
            self.io.replace_current(plan.expected_manifest, plan.next_manifest)
            _need(
                self.io.current() == plan.next_manifest
                and self.io.evidence(sha256(plan.evidence)) == plan.evidence,
                "publication_readback",
            )
            self.io.write_journal(_canonical({**record, "phase": "COMMITTED"}))
            return "COMMITTED"
        except Exception:  # noqa: BLE001 - do not undo an ambiguous commit or expose error bodies.
            raise QualificationUnavailable(
                "publication_unknown_recovery_required"
            ) from None

    def recover(self) -> str:
        raw = self.io.journal()
        if raw is None:
            return "NO_PENDING_TRANSACTION"
        value = _journal(raw)
        current = self.io.current()
        expected, following = _decode(value["expected"]), _decode(value["next"])
        if value["phase"] == "ABORTED":
            _need(current == expected, "aborted_current_changed")
            return "ABORTED_NOT_INSTALLED"
        if current == following:
            _need(
                sha256(self.io.evidence(cast(str, value["evidence_sha256"])))
                == value["evidence_sha256"],
                "recovery_evidence",
            )
            if value["phase"] == "COMMITTED":
                return "ALREADY_COMMITTED"
            self.io.write_journal(_canonical({**value, "phase": "COMMITTED"}))
            return "RECOVERED_COMMITTED"
        _need(
            value["phase"] == "PREPARED" and current == expected,
            "recovery_held_unknown",
        )
        # CAS never installed this candidate. Preserve any orphan file and every
        # journal revision; record the known result without reissuing any proof.
        self.io.write_journal(_canonical({**value, "phase": "ABORTED"}))
        return "ABORTED_NOT_INSTALLED"


def harden_root_process() -> None:
    _linux()
    posix = cast(_PosixPublication, os)
    _need(posix.getuid() == posix.geteuid() == 0, "root_required")
    import ctypes
    import resource

    libc = ctypes.CDLL(None, use_errno=True)
    _need(
        libc.prctl(4, 0, 0, 0, 0) == 0 and libc.prctl(3, 0, 0, 0, 0) == 0,
        "root_nondump_required",
    )
    limits = cast(_ResourceLimits, resource)
    limits.setrlimit(limits.RLIMIT_CORE, (0, 0))
    os.umask(0o077)


class RootPublicationIO:
    """Only fixed product directories; actual host writes require Linux root."""

    def __init__(self) -> None:
        harden_root_process()  # Before reading policy, evidence, or any secret.
        self._store = RootFileStore()
        self._issuer_lease: KernelLease | None = None
        self._issuer_pid: int | None = None
        self._issuer_task: object | None = None
        self._issuer_context: AbstractContextManager[int] | None = None
        self._pending_temporary: dict[str, bytes] = {}
        self._replacement_owned: tuple[object,...] = ()
        self._replacement_engines: dict[str,object] = {}

    def _configuration_snapshot(self) -> object:
        # Lazy import: deployment's pinned six-module loader only calls
        # harden_root_process, never the installed Root publication adapter.
        from .configuration import (
            ConfigurationSnapshot,
            full_configuration_snapshot,
            project_stable,
        )
        from .replacement import ReplacementIntent
        from .replacement_io import owned_replacement_view
        actual = full_configuration_snapshot()
        projected = owned_replacement_view(actual,cast(tuple[ReplacementIntent,...],self._replacement_owned))
        assert isinstance(projected,ConfigurationSnapshot)
        control, contents = dict(projected.control), dict(projected.managed_contents)
        for path, raw in self._pending_temporary.items():
            if path not in control:
                continue
            node = control[path]
            _need(node.kind == 'regular' and node.mode == 0o640 and node.uid == 0
                  and node.gid == actual.managed_gid and node.sha256 == sha256(raw)
                  and contents.get(path) == raw, 'publication_temporary_binding')
            control.pop(path)
            contents.pop(path, None)
        view = ConfigurationSnapshot(projected.configuration, control, contents, projected.units, projected.managed_gid)
        policy, _digest = self._store.installation()
        _need(project_stable(view) == policy.configuration_files, 'publication_full_configuration_changed')
        return actual

    def _replacement_census(
        self, owned: tuple[object, ...], *, source_namespace: str | None = None
    ) -> object:
        from .replacement import DurableReplacement

        # A bound engine just validated its own temporaries. The bootstrap
        # writer also calls this without a source, so discover both there.
        combined: list[object] = []
        for namespace in ('control', 'evidence'):
            if namespace == source_namespace:
                combined.extend(owned)
                continue
            engine = self._replacement_engine(namespace)
            assert isinstance(engine, DurableReplacement)
            combined.extend(engine.owned_temporaries())
        previous = self._replacement_owned
        self._replacement_owned = tuple(combined)
        try:
            return self._configuration_snapshot()
        finally:
            self._replacement_owned = previous

    def _replacement_engine(self, namespace: str) -> object:
        from .replacement import DurableReplacement
        from .replacement_io import RootReplacementIO
        if namespace not in self._replacement_engines:
            self._replacement_engines[namespace] = DurableReplacement(
                RootReplacementIO(
                    namespace,
                    self._require_issuer,
                    lambda owned: self._replacement_census(owned, source_namespace=namespace),
                )
            )
        return self._replacement_engines[namespace]

    def _configuration_delta(self, before: object, namespace: RootNamespace, name: str, raw: bytes) -> object:
        from .configuration import ConfigurationNode, ConfigurationSnapshot, assert_exact_delta
        _need(isinstance(before, ConfigurationSnapshot), 'publication_configuration_snapshot')
        assert isinstance(before, ConfigurationSnapshot)
        after = self._configuration_snapshot()
        assert isinstance(after, ConfigurationSnapshot)
        path = (namespace.path/name).as_posix()
        old = {**before.configuration, **before.control, **before.units}.get(path)
        expected = ConfigurationNode('regular',0o640,0,after.managed_gid,sha256(raw))
        assert_exact_delta(before, after, changes={path:(None if old is None else old.digest,expected.digest)})
        return after

    async def __aenter__(self) -> Self:
        _need(self._issuer_lease is None, "issuer_lock_reentered")
        context = self._store.control.leaf("issuer.lock", maximum=128)
        fd = context.__enter__()
        lease = KernelLease(fd, exclusive=True, timeout_seconds=5)
        acquiring = asyncio.create_task(asyncio.to_thread(lease.acquire))
        try:
            await asyncio.shield(acquiring)
        except BaseException:
            try:
                await acquiring
            finally:
                lease.release()
                context.__exit__(None, None, None)
            raise
        self._issuer_lease, self._issuer_context, self._issuer_pid = (
            lease,
            context,
            os.getpid(),
        )
        self._issuer_task = asyncio.current_task()
        return self

    async def recover_replacements(self, frame: object) -> None:
        """Never mutate before actual identity AND database fences are held."""
        from .collector import PGIdentityFrame
        from .postgres_ex import RootPostgresEX
        from .replacement import DurableReplacement
        self._require_issuer()
        if isinstance(frame,PGIdentityFrame):
            await frame.assert_live()
        elif isinstance(frame,RootPostgresEX):
            await frame.probe()
        else:
            raise QualificationUnavailable('publication_database_frame_required')
        engines=[self._replacement_engine(namespace) for namespace in ('control','evidence')]
        # Recover real pending namespace first; census merges validated owned
        # descriptors from both namespaces, never a glob or unknown-file ignore.
        engines.sort(key=lambda engine:not bool(cast(DurableReplacement,engine).list_pending()))
        for engine in engines:
            assert isinstance(engine,DurableReplacement)
            engine.recover_all_owned()
        if isinstance(frame,PGIdentityFrame): await frame.assert_live()
        else: await frame.probe()

    def mark_cleanup_unknown(self) -> None:
        """Owner-task negative CAS, available before any issuer claim exists.

        The deterministic replacement identity belongs only to this exact Root
        identity transition. It is not an issuance operation or business nonce.
        The original kernel FDs remain required; no path/trust override exists.
        """
        from .bootstrap import _Writer
        from .deployment import held_unknown_control
        from .locking import _held
        self._require_issuer()
        identity=_held.get()
        _need(identity is not None and identity.pid==os.getpid()
              and identity.task is asyncio.current_task() and identity.exclusive
              and identity.lease.exclusive and identity.lease.held,'cleanup_identity_ex_required')
        assert identity is not None and self._issuer_lease is not None
        writer=_Writer(self._issuer_lease.fd,identity.lease.fd,None)
        writer.require()  # Original Root PID, fixed inodes and actual EX fdinfo.
        before=self._store.control.read('identity.json',maximum=16384)
        after=held_unknown_control(before)
        if after==before:
            _confirm_identity_durable(self._store.control,before)
            return
        writer.operation_id=sha256(b'qualification-cleanup-negative-v1\0'+before)
        writer.census=self._replacement_census
        writer.put(self._store.control,'identity.json',after,replace=True)
        _need(self._store.control.read('identity.json',maximum=16384)==after,'cleanup_identity_readback')

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        _need(self._issuer_task is asyncio.current_task(), "issuer_lock_owner")
        lease, context = self._issuer_lease, self._issuer_context
        try:
            if lease is not None:
                lease.release()
        finally:
            self._issuer_lease = self._issuer_context = self._issuer_pid = (
                self._issuer_task
            ) = None
            if context is not None:
                context.__exit__(kind, value, traceback)

    def _require_issuer(self) -> None:
        lease = getattr(self, "_issuer_lease", None)
        _need(
            lease is not None
            and lease.held
            and lease.exclusive
            and self._issuer_pid == os.getpid(),
            "issuer_lock_required",
        )
        _need(
            getattr(self, "_issuer_task", None) is asyncio.current_task(),
            "issuer_lock_owner",
        )
        with self._store.control.held() as parent:
            current = os.stat("issuer.lock", dir_fd=parent, follow_symlinks=False)
            opened = os.fstat(cast(KernelLease, lease).fd)
            _need(stamp(current) == stamp(opened), "issuer_lock_inode_changed")

    def _write_once(
        self, namespace: RootNamespace, name: str, raw: bytes, *, audit: bool = False
    ) -> object:
        self._require_issuer()
        _name(name)
        _need(0 < len(raw) <= 131072, "publication_size")
        configuration_before = self._configuration_snapshot()

        with namespace.held() as parent:
            if not _publish_exclusive(
                parent, name, raw, require_held=self._require_issuer, short_write="publication_short_write"
            ):
                _need(
                    audit and namespace.read(name, maximum=MAX_JOURNAL) == raw,
                    "publication_destination_exists",
                )
            os.fsync(parent)
        return self._configuration_delta(configuration_before, namespace, name, raw)

    def _replace(
        self, namespace: RootNamespace, name: str, raw: bytes, *,
        expected: bytes | None, after_audit: object | None = None,
    ) -> None:
        self._require_issuer()
        configuration_before = (
            self._configuration_snapshot() if after_audit is None else after_audit
        )

        def verify_audit_continuity(live: object) -> None:
            # Reuse the engine's pre-mutation census as the final delta baseline
            # only after it agrees with the adjacent audit write's postcheck.
            nonlocal configuration_before
            _need(live == after_audit, 'replacement_publication_baseline_changed')
            configuration_before = live

        from .replacement import DurableReplacement
        from .replacement_io import assert_replacement_delta
        _need(namespace.path==self._store.control.path,'publication_replace_namespace')
        if name=='transaction.json':
            operation=cast(str,_journal(raw)['operation_id'])
        elif name=='issuance.json':
            claim=_object(raw,MAX_JOURNAL)['claim']
            _need(type(claim) is dict,'publication_claim')
            operation=cast(str,cast(dict[str,object],claim)['operation_id'])
        else:
            journal=self.journal()
            _need(journal is not None,'publication_operation_missing')
            operation=cast(str,_journal(cast(bytes,journal))['operation_id'])
        engine=self._replacement_engine('control')
        assert isinstance(engine,DurableReplacement)
        intent=engine.replace(
            operation,'control:'+name,expected,raw,
            verify_before=verify_audit_continuity if after_audit is not None else None,
        )
        after=self._configuration_snapshot()
        assert_replacement_delta(configuration_before,after,intent)

    def current(self) -> bytes:
        self._require_issuer()
        return self._store.read_manifest()

    def journal(self) -> bytes | None:
        return self._optional_control("transaction.json", maximum=MAX_JOURNAL)

    def write_journal(self, raw: bytes) -> None:
        self._require_issuer()
        _journal(raw)
        # Preserve every phase as immutable content-addressed audit, before the
        # mutable head. Recovery never erases or renames a failed observation.
        after_audit = self._write_once(
            self._store.control, "journal-" + sha256(raw) + ".json", raw, audit=True
        )
        previous = self.journal()
        self._replace(
            self._store.control, "transaction.json", raw,
            expected=previous, after_audit=after_audit,
        )

    def publish_evidence(self, digest: str, raw: bytes) -> None:
        self._require_issuer()
        _need(sha256(raw) == _digest(digest), "publication_evidence_digest")
        self._write_once(
            self._store.evidence, "review-evidence-" + digest + ".json", raw
        )

    def evidence(self, digest: str) -> bytes:
        self._require_issuer()
        return self._store.read_evidence(digest)

    def replace_current(self, expected: bytes, new: bytes) -> None:
        self._require_issuer()
        self._replace(self._store.control, "current.json", new, expected=expected)

    def _optional_control(self, name: str, *, maximum: int = 131072) -> bytes | None:
        self._require_issuer()
        return self._store.control.read_optional(name, maximum=maximum)

    def issuance(self) -> bytes | None:
        return self._optional_control("issuance.json")

    def has_issuance_audit(self, raw: bytes) -> bool:
        saved = self._optional_control("issuance-audit-" + sha256(raw) + ".json")
        _need(saved is None or saved == raw, "issuance_audit_digest")
        return saved is not None

    def write_issuance(self, raw: bytes) -> None:
        self._require_issuer()
        _object(raw, MAX_JOURNAL)
        after_audit = self._write_once(
            self._store.control,
            "issuance-audit-" + sha256(raw) + ".json",
            raw,
            audit=True,
        )
        self._replace(
            self._store.control, "issuance.json", raw,
            expected=self.issuance(), after_audit=after_audit,
        )

    def save_result(self, operation_id: str, raw: bytes) -> None:
        self._require_issuer()
        _need(
            type(operation_id) is str
            and len(operation_id) == 32
            and all(c in "0123456789abcdef" for c in operation_id),
            "issuance_operation",
        )
        _object(raw, 131072)
        self._write_once(
            self._store.control, "issuer-result-" + operation_id + ".json", raw
        )

    def read_result(self, operation_id: str) -> bytes | None:
        self._require_issuer()
        _need(
            type(operation_id) is str
            and len(operation_id) == 32
            and all(c in "0123456789abcdef" for c in operation_id),
            "issuance_operation",
        )
        return self._optional_control("issuer-result-" + operation_id + ".json")
