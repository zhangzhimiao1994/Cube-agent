from __future__ import annotations

import stat
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_hub.qualification import deployment
from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical, _object


def test_prepare_lock_layout_sets_mode_under_private_umask(monkeypatch: pytest.MonkeyPatch) -> None:
    gid = 10001
    parent_fd, directory_fd = 10, 11
    directory_name = deployment.CONTROL_DIRECTORY.name
    directory_mode: int | None = None
    directory_gid = 0
    lock_fds = {"issuer.lock": 12, "identity.lock": 13}
    locks: dict[int, bytes] = {}
    synced: list[int] = []

    def mkdir(name: str, mode: int, *, dir_fd: int) -> None:
        nonlocal directory_mode
        assert (name, dir_fd) == (directory_name, parent_fd)
        if directory_mode is not None:
            raise FileExistsError(name)
        directory_mode = mode & ~0o077

    def fstat(fd: int) -> SimpleNamespace:
        assert fd == directory_fd and directory_mode is not None
        return SimpleNamespace(
            st_mode=stat.S_IFDIR | directory_mode, st_uid=0, st_gid=directory_gid,
            st_dev=1, st_ino=23, st_nlink=2, st_size=0, st_mtime_ns=42, st_ctime_ns=42,
        )

    def lstat(name: str, *, dir_fd: int, follow_symlinks: bool) -> SimpleNamespace:
        assert (name, dir_fd, follow_symlinks) == (directory_name, parent_fd, False)
        return fstat(directory_fd)

    def chown(name: str, uid: int, group: int, *, dir_fd: int, follow_symlinks: bool) -> None:
        lstat(name, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        fchown(directory_fd, uid, group)

    def fchown(fd: int, uid: int, group: int) -> None:
        nonlocal directory_gid
        assert uid == 0
        if fd == directory_fd:
            directory_gid = group

    def fchmod(fd: int, mode: int) -> None:
        nonlocal directory_mode
        if fd == directory_fd:
            directory_mode = mode

    def open_fd(name: str, flags: int, mode: int = 0, *, dir_fd: int) -> int:
        if name == directory_name:
            assert dir_fd == parent_fd and flags & 0x70 == 0x70
            return directory_fd
        assert dir_fd == directory_fd and mode == 0o640
        fd = lock_fds[name]
        if fd in locks:
            raise FileExistsError(name)
        return fd

    def write(fd: int, raw: bytes) -> int:
        locks[fd] = raw
        return len(raw)

    def namespace(path: object) -> SimpleNamespace:
        return SimpleNamespace(
            held=lambda: nullcontext(directory_fd if path == deployment.CONTROL_DIRECTORY else parent_fd),
            read=lambda name, *, maximum: locks[lock_fds[name]],
        )

    monkeypatch.setitem(sys.modules, "grp", SimpleNamespace(getgrnam=lambda _: SimpleNamespace(gr_gid=gid)))
    monkeypatch.setattr(deployment, "harden_root_process", lambda: None)
    monkeypatch.setattr(deployment, "RootNamespace", namespace)
    monkeypatch.setattr(deployment, "_posix", SimpleNamespace(
        O_DIRECTORY=0x10, O_NOFOLLOW=0x20, O_CLOEXEC=0x40,
        chown=chown, fchown=fchown, fchmod=fchmod,
    ))
    monkeypatch.setattr(deployment, "os", SimpleNamespace(
        O_RDONLY=0, O_WRONLY=1, O_CREAT=2, O_EXCL=4, mkdir=mkdir, stat=lstat,
        fstat=fstat, open=open_fd, close=lambda _: None, fsync=synced.append, write=write,
    ))

    deployment.prepare_lock_layout()

    assert (directory_mode, directory_gid) == (0o750, gid)
    assert synced[:2] == [directory_fd, parent_fd]
    assert locks == {fd: b"qualification-kernel-lock-v1\n" for fd in lock_fds.values()}

    directory_mode, directory_gid = 0o700, 10002
    synced.clear()
    deployment.prepare_lock_layout()

    assert (directory_mode, directory_gid) == (0o700, 10002)
    assert synced == [directory_fd]
    assert locks == {fd: b"qualification-kernel-lock-v1\n" for fd in lock_fds.values()}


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
