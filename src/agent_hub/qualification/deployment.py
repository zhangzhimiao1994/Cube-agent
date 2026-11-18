"""Single actual Root installer fence: issuer EX then filesystem identity EX.

Call after original read-only preflight and before claim/owned pauses/migration,
keep through current/service/config writes, health and final readback. This does
not perform installation, choose a target, retry an old once, or migrate a DB.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import get_ident
from typing import cast
from uuid import uuid4

from .lifecycle import _canonical, _digest, _need, _object, sha256
from .locking import KernelLease
from .publication import _confirm_identity_durable, _Groups, _PosixPublication, harden_root_process
from .store import (
    CONTROL_DIRECTORY,
    RootFileStore,
    RootNamespace,
    _name,
    check_directory,
    stamp,
)


class _DeploymentPosix(_PosixPublication):
    O_DIRECTORY: int


_posix = cast(_DeploymentPosix, os)


@dataclass(frozen=True, slots=True)
class DeploymentLease:
    pid: int
    thread: int
    issuer: KernelLease
    identity: KernelLease

    def ensure_negative_identity(self, *, policy_sha256: str, epoch: int) -> None:
        """Seed only a missing first-install fence before privileged operations.

        The installer supplies these values from its same validated, SHA-pinned
        initial bundle. This creates no policy anchor or positive qualification.
        Only the same negative identity is accepted byte-for-byte, never rebound.
        """
        _need(require_deployment_lease() is self,'deployment_identity_fence_required')
        _digest(policy_sha256)
        _need(type(epoch) is int and 0<epoch<=2**63-1,'deployment_negative_identity_epoch')
        store=RootFileStore()
        with store.control.held() as parent:
            try:
                os.stat('identity.json',dir_fd=parent,follow_symlinks=False)
                missing=False
            except FileNotFoundError:
                missing=True
        if missing:
            raw=_canonical({'version':1,'epoch':epoch,'policy_sha256':policy_sha256,
                            'state':'REQUALIFICATION_REQUIRED'})
            write_deployment_file(store.control,'identity.json',raw,expected=None)
            _need(store.control.read('identity.json',maximum=16384)==raw,'deployment_negative_identity_readback')
        else:
            before=store.control.read('identity.json',maximum=16384)
            held_unknown_control(before)  # Validate the complete original shape.
            value=_object(before,16384)
            _need(value['state']=='REQUALIFICATION_REQUIRED','deployment_negative_identity_state')
            _need(value['policy_sha256']==policy_sha256 and value['epoch']==epoch,
                  'deployment_negative_identity_binding')

    def mark_unknown(self) -> None:
        """Fixed negative write while this original deployment EX is held."""
        _need(require_deployment_lease() is self,'deployment_identity_fence_required')
        store=RootFileStore()
        before=store.control.read('identity.json',maximum=16384)
        after=held_unknown_control(before)
        if before!=after:
            write_deployment_file(store.control,'identity.json',after,expected=before)
        else:
            _confirm_identity_durable(store.control,before)

    def finalize_identity(self, policy_sha256: str, epoch: int) -> None:
        """Final fixed CAS after caller's actual quiet and receipt verification.

        Only the original reviewed parent calls this, while its two EX leases
        remain held. It does not collect quiet, accept a boolean proof, render
        evidence, or reopen a HELD_UNKNOWN/replayed ACTIVE identity.
        """
        _need(require_deployment_lease() is self,'deployment_identity_fence_required')
        _digest(policy_sha256)
        _need(type(epoch) is int and 0<epoch<=2**63-1,'deployment_final_identity_epoch')
        store=RootFileStore()
        before=store.control.read('identity.json',maximum=16384)
        held_unknown_control(before)
        value=_object(before,16384)
        _need(value['state']=='REQUALIFICATION_REQUIRED','deployment_final_identity_state')
        _need(value['policy_sha256']==policy_sha256 and value['epoch']==epoch,
              'deployment_final_identity_binding')
        with store.control.held() as parent:
            names=set(os.listdir(parent))
        _need(len(names)<=100_000 and not any(name.startswith(('.qualification-','.deployment-')) for name in names),
              'deployment_pending_replacement')
        for name in sorted(names):
            if re.fullmatch(r'replacement-[a-f0-9]{64}\.json',name) is None:
                continue
            done=name.removesuffix('.json')+'.done.json'
            # Conservatively reject every unfinished replacement, including any
            # pending negative intent. Nothing is recovered or ignored here.
            _need(done in names,'deployment_pending_replacement')
            raw=store.control.read(name,maximum=360_448)
            record=_object(raw,360_448)
            _need(sha256(raw)==name.removeprefix('replacement-').removesuffix('.json')
                  and set(record)=={'version','operation_id','target','expected','new','temporary'}
                  and type(record['version']) is int and record['version']==1
                  and type(record['operation_id']) is str
                  and re.fullmatch(r'(?:[a-f0-9]{32}|[a-f0-9]{64})',record['operation_id']) is not None,
                  'deployment_replacement_record')
            completion=_canonical({'version':1,'intent_sha256':sha256(raw),'operation_id':record['operation_id']})
            _need(store.control.read(done,maximum=16384)==completion,'deployment_replacement_completion')
        after=_canonical({**value,'state':'ACTIVE'})
        write_deployment_file(store.control,'identity.json',after,expected=before)
        _need(store.control.read('identity.json',maximum=16384)==after,'deployment_final_identity_readback')


def held_unknown_control(raw: bytes) -> bytes:
    """Preserve original identity/epoch, adding no authority or time window."""
    value=_object(raw,16384)
    _need(set(value)=={'version','epoch','policy_sha256','state'}
          and type(value['version']) is int and value['version']==1
          and type(value['epoch']) is int and 0<value['epoch']<=2**63-1
          and type(value['state']) is str
          and value['state'] in {'ACTIVE','DRAINING','REQUALIFICATION_REQUIRED','HELD_UNKNOWN'},
          'cleanup_identity_control')
    _digest(value['policy_sha256'])
    return _canonical({**value,'state':'HELD_UNKNOWN'})


_deployment: ContextVar[DeploymentLease | None] = ContextVar(
    "root_deployment_identity_lease", default=None
)


def invalidated_control(raw: bytes) -> bytes:
    value = _object(raw, 16384)
    _need(value.get('state')!='HELD_UNKNOWN','deployment_control_unknown')
    _need(
        set(value) == {"version", "epoch", "policy_sha256", "state"}
        and type(value["version"]) is int
        and value["version"] == 1
        and type(value["epoch"]) is int
        and 0 < value["epoch"] < 2**63 - 1
        and value["state"]
        in {"ACTIVE", "DRAINING", "HELD_UNKNOWN", "REQUALIFICATION_REQUIRED"},
        "deployment_control",
    )
    _digest(value["policy_sha256"])
    return _canonical(
        {
            **value,
            "epoch": cast(int, value["epoch"]) + 1,
            "state": "REQUALIFICATION_REQUIRED",
        }
    )


def write_deployment_file(
    namespace: RootNamespace, name: str, raw: bytes, *, expected: bytes | None
) -> None:
    """Root EX-bound fsynced write/CAS. No generic runtime/API caller."""
    require_deployment_lease()
    _name(name)
    _need(0 < len(raw) <= 33_554_432, "deployment_file_size")
    import grp

    temporary = name if expected is None else ".deployment-" + uuid4().hex
    with namespace.held() as parent:
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _posix.O_NOFOLLOW | _posix.O_CLOEXEC,
            0o640,
            dir_fd=parent,
        )
        try:
            _posix.fchown(fd, 0, cast(_Groups, grp).getgrnam("agent-hub").gr_gid)
            _posix.fchmod(fd, 0o640)
            offset = 0
            while offset < len(raw):
                count = os.write(fd, raw[offset:])
                _need(count > 0, "deployment_short_write")
                offset += count
            os.fsync(fd)
        finally:
            os.close(fd)
        if expected is not None:
            _need(
                namespace.read(name, maximum=33_554_432) == expected,
                "deployment_file_cas",
            )
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    _need(namespace.read(name, maximum=33_554_432) == raw, "deployment_file_readback")


def invalidate_before_write() -> None:
    require_deployment_lease()
    store = RootFileStore()
    marker = "review-qualification-required"
    marker_raw = b"root-installed-qualification-required-v1\n"
    with store.evidence.held() as parent:
        exists = marker in os.listdir(parent)
    if exists:
        _need(
            store.evidence.read(marker, maximum=128) == marker_raw,
            "deployment_required_marker",
        )
    else:
        write_deployment_file(store.evidence, marker, marker_raw, expected=None)
    with store.control.held() as parent:
        exists = "identity.json" in os.listdir(parent)
    if exists:
        before = store.control.read("identity.json", maximum=16384)
        write_deployment_file(
            store.control, "identity.json", invalidated_control(before), expected=before
        )


def require_deployment_lease() -> DeploymentLease:
    value = _deployment.get()
    _need(
        value is not None
        and value.pid == os.getpid()
        and value.thread == get_ident()
        and value.issuer.held
        and value.identity.held
        and value.issuer.exclusive
        and value.identity.exclusive,
        "deployment_identity_fence_required",
    )
    assert value is not None
    with RootNamespace(CONTROL_DIRECTORY).held() as parent:
        for name, lease in (
            ("issuer.lock", value.issuer),
            ("identity.lock", value.identity),
        ):
            _need(
                stamp(os.stat(name, dir_fd=parent, follow_symlinks=False))
                == stamp(os.fstat(lease.fd)),
                "deployment_lock_inode_changed",
            )
    return value


def prepare_lock_layout() -> None:
    """Root creates only the reserved empty lock namespace, never qualification.

    The reviewed installer calls this only AFTER its normal read-only preflight.
    Existing lock inodes are never replaced, removed or treated as a new scope.
    """
    harden_root_process()
    import grp

    gid = cast(_Groups, grp).getgrnam("agent-hub").gr_gid
    name = CONTROL_DIRECTORY.name
    with RootNamespace(CONTROL_DIRECTORY.parent).held() as parent:
        try:
            os.mkdir(name, 0o750, dir_fd=parent)
        except FileExistsError:
            check_directory(os.stat(name, dir_fd=parent, follow_symlinks=False))
        else:
            created = os.stat(name, dir_fd=parent, follow_symlinks=False)
            fd = os.open(
                name,
                os.O_RDONLY | _posix.O_DIRECTORY | _posix.O_NOFOLLOW | _posix.O_CLOEXEC,
                dir_fd=parent,
            )
            try:
                opened = os.fstat(fd)
                check_directory(opened)
                _need(stamp(opened) == stamp(created), "deployment_lock_directory_identity")
                _posix.fchown(fd, 0, gid)
                _posix.fchmod(fd, 0o750)
                os.fsync(fd)
                os.fsync(parent)
                observed = os.fstat(fd)
                _need(
                    (observed.st_dev, observed.st_ino) == (opened.st_dev, opened.st_ino)
                    and stat.S_ISDIR(observed.st_mode)
                    and stat.S_IMODE(observed.st_mode) == 0o750
                    and observed.st_uid == 0
                    and observed.st_gid == gid
                    and stamp(observed) == stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)),
                    "deployment_lock_directory_readback",
                )
            finally:
                os.close(fd)
    namespace = RootNamespace(CONTROL_DIRECTORY)
    with namespace.held() as parent:
        for name in ("issuer.lock", "identity.lock"):
            fd = -1
            try:
                fd = os.open(
                    name,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | _posix.O_NOFOLLOW
                    | _posix.O_CLOEXEC,
                    0o640,
                    dir_fd=parent,
                )
                _posix.fchown(fd, 0, gid)
                _posix.fchmod(fd, 0o640)
                raw = b"qualification-kernel-lock-v1\n"
                _need(os.write(fd, raw) == len(raw), "deployment_lock_short_write")
                os.fsync(fd)
            except FileExistsError:
                _need(
                    namespace.read(name, maximum=128)
                    == b"qualification-kernel-lock-v1\n",
                    "deployment_lock_existing",
                )
            finally:
                if fd >= 0:
                    os.close(fd)
        os.fsync(parent)


@contextmanager
def deployment_identity_fence() -> Iterator[DeploymentLease]:
    harden_root_process()
    prepare_lock_layout()
    _need(_deployment.get() is None, "deployment_identity_reentry")
    with ExitStack() as stack:
        namespace = RootNamespace(CONTROL_DIRECTORY)
        issuer_fd = stack.enter_context(namespace.leaf("issuer.lock", maximum=128))
        issuer = KernelLease(issuer_fd, exclusive=True, timeout_seconds=5)
        issuer.acquire()
        stack.callback(issuer.release)
        identity_fd = stack.enter_context(namespace.leaf("identity.lock", maximum=128))
        identity = KernelLease(identity_fd, exclusive=True, timeout_seconds=5)
        identity.acquire()
        stack.callback(identity.release)
        lease = DeploymentLease(os.getpid(), get_ident(), issuer, identity)
        token = _deployment.set(lease)
        try:
            require_deployment_lease()
            invalidate_before_write()  # Durable before caller claim/live writes; never auto-restore.
            yield lease
            require_deployment_lease()
        finally:
            _deployment.reset(token)


def reject_unfenced_installer() -> None:
    """Supported raw installers call this before any live filesystem mutation."""
    require_deployment_lease()
