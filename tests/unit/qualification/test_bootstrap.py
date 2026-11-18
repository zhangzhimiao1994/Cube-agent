from __future__ import annotations

import stat
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_hub.qualification import bootstrap
from agent_hub.qualification.lifecycle import QualificationUnavailable


@pytest.mark.parametrize("name", ["code", "proofs"])
def test_bootstrap_repository_directory_has_exact_mode_under_private_umask(
    monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    gid = 10001
    parent_fd, child_fd = 10, 11
    mode = group = 0

    def mkdir(leaf: str, requested_mode: int, *, dir_fd: int) -> None:
        nonlocal mode
        assert (leaf, dir_fd) == (name, parent_fd)
        mode = requested_mode & ~0o077

    def chown(_target: object, uid: int, new_gid: int, **_kwargs: object) -> None:
        nonlocal group
        assert uid == 0
        group = new_gid

    def chmod(fd: int, new_mode: int) -> None:
        nonlocal mode
        assert fd == child_fd
        mode = new_mode

    def info(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(st_mode=stat.S_IFDIR | mode, st_uid=0, st_gid=group,
                               st_ino=23, st_dev=1, st_nlink=2, st_size=0,
                               st_mtime_ns=42, st_ctime_ns=42)

    synced: list[int] = []
    fd_ops = SimpleNamespace(O_DIRECTORY=16, O_NOFOLLOW=32, O_CLOEXEC=64,
                             chown=chown, fchown=chown, fchmod=chmod)
    monkeypatch.setitem(sys.modules, "grp", SimpleNamespace(getgrnam=lambda _name: SimpleNamespace(gr_gid=gid)))
    monkeypatch.setattr(bootstrap._Writer, "require", lambda _self: None)
    monkeypatch.setattr(bootstrap, "RootNamespace", lambda path: SimpleNamespace(
        path=path, held=lambda: nullcontext(parent_fd),
    ))
    monkeypatch.setattr(bootstrap, "_posix", fd_ops)
    monkeypatch.setattr(bootstrap, "os", SimpleNamespace(
        O_RDONLY=0, mkdir=mkdir, stat=info, fstat=info, fsync=synced.append,
        open=lambda _name, _flags, *, dir_fd: child_fd if dir_fd == parent_fd else -1,
        close=lambda _fd: None,
    ))

    writer = bootstrap._Writer(0, 1, None)
    directory = writer.directory(name)

    assert (mode, group) == (0o750, gid)
    assert synced == [child_fd, parent_fd]
    assert directory.path.as_posix() in writer.changes


def test_bootstrap_requires_actual_parent_kernel_fds_before_any_packet_or_secret_read() -> None:
    from agent_hub.qualification.bootstrap import install_qualification
    with pytest.raises(QualificationUnavailable):
        install_qualification(b'not even parsed', issuer_fd=-1, identity_fd=-1)


def test_kernel_fence_is_not_a_json_boolean_or_descriptor_number() -> None:
    from agent_hub.qualification.bootstrap import require_parent_deployment_fds
    with pytest.raises(QualificationUnavailable):
        require_parent_deployment_fds(-1, -1)
