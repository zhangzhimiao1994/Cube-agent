"""Standard library only. Run directly after applying, or against read-only sources:

python3.12 -ISB tests/unit/qualification/test_atomic_publication.py --upstream /path/to/repo

On Linux, set TMPDIR to test a particular filesystem. Missing O_TMPFILE or
procfs link support must fail the Linux tests, not silently skip them.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

if __name__ == "__main__":
    source = Path(__file__).resolve().parents[3] / "src"
    if sys.argv[1:2] == ["--upstream"]:
        sys.path.insert(0, str(Path(sys.argv[2]).resolve() / "src"))
        del sys.argv[1:3]
        import agent_hub.qualification as package

        package.__path__.insert(0, str(source / "agent_hub" / "qualification"))
    else:
        sys.path.insert(0, str(source))

from agent_hub.qualification import publication, replacement_io
from agent_hub.qualification.lifecycle import QualificationUnavailable

DATA = b'{"version":1,"value":"complete"}'
RECORD = "replacement-" + "a" * 64 + ".json"
JOURNAL = "journal-" + "b" * 64 + ".json"
NAMES = (RECORD, JOURNAL)


def write(fs: Disk | LinuxDisk, name: str, *, replay: bool = True) -> object:
    """Exercise both adapters without accessing real locks or product directories."""
    namespace: Any = SimpleNamespace(held=lambda: nullcontext(fs.parent), read=fs.read)
    groups = SimpleNamespace(getgrnam={"agent-hub": SimpleNamespace(gr_gid=fs.gid)}.__getitem__)
    with (
        patch.dict(sys.modules, grp=groups),
        patch.object(publication, "os", fs),
        patch.object(replacement_io, "os", fs),
    ):
        if name == RECORD:
            adapter = object.__new__(replacement_io.RootReplacementIO)
            with patch.object(adapter, "require_held", fs.require):
                adapter._create(namespace, name, DATA, identical=replay)
            return None
        publisher = object.__new__(publication.RootPublicationIO)
        with (
            patch.object(publisher, "_require_issuer", fs.require),
            patch.object(publisher, "_configuration_snapshot", object),
            patch.object(publisher, "_configuration_delta", return_value=fs.delta),
        ):
            return publisher._write_once(namespace, name, DATA, audit=replay)


class Disk:
    """Model directory visibility separately from bytes on an open inode."""

    O_CREAT, O_EXCL, O_WRONLY = os.O_CREAT, os.O_EXCL, os.O_WRONLY
    O_NOFOLLOW, O_CLOEXEC, O_TMPFILE = 1 << 24, 1 << 25, 1 << 26
    parent, fd, gid = 71, 72, 412
    delta = object()

    def __init__(self, fault: str | None = None) -> None:
        self.fault = fault
        self.files: dict[str, bytes] = {}
        self.data = b""
        self.synced = False
        self.dir_synced = False
        self.opened = False
        self.name: str | None = None

    def require(self) -> None:
        if self.fault == "lost_lock" and self.synced:
            raise QualificationUnavailable("lock_lost")

    def open(self, name: str, flags: int, mode: int, *, dir_fd: int) -> int:
        assert dir_fd == self.parent and mode == 0o600
        if flags & self.O_TMPFILE:
            assert name == "." and not flags & (self.O_CREAT | self.O_EXCL)
            assert flags & self.O_NOFOLLOW and flags & self.O_CLOEXEC
            if self.fault == "unsupported":
                raise OSError(errno.EOPNOTSUPP, "tmpfile")
        else:
            if name in self.files:
                raise FileExistsError
            self.name = name
            self.files[name] = b""
        self.opened = True
        return self.fd

    def fchown(self, fd: int, uid: int, gid: int) -> None:
        if self.fault == "owner":
            raise PermissionError
        self.uid, self.group = uid, gid

    def fchmod(self, fd: int, mode: int) -> None:
        self.mode = 0o600 if self.fault == "wrong_mode" else mode

    def write(self, fd: int, data: bytes | memoryview) -> int:
        if self.fault == "before" or (self.fault == "partial" and self.data):
            raise InterruptedError
        if self.fault == "zero":
            return 0
        if self.fault == "false_count":
            return len(data)
        chunk = data[:3]
        self.data += chunk
        if self.name is not None:
            self.files[self.name] = self.data
        return len(chunk)

    def fsync(self, fd: int) -> None:
        if fd == self.parent:
            assert self.files and all(value == DATA for value in self.files.values())
            if self.fault == "directory":
                raise OSError(errno.EIO, "directory")
            self.dir_synced = True
        else:
            if self.fault == "sync":
                raise OSError(errno.EIO, "inode")
            if self.fault == "spurious_exists":
                raise FileExistsError
            self.synced = True

    def fstat(self, fd: int) -> SimpleNamespace:
        return SimpleNamespace(
            st_mode=stat.S_IFREG | self.mode, st_uid=self.uid, st_gid=self.group,
            st_nlink=int(self.name is not None), st_size=len(self.data),
            st_dev=1, st_ino=2, st_mtime_ns=3, st_ctime_ns=4,
        )

    def stat(self, name: str, *, dir_fd: int, follow_symlinks: bool) -> SimpleNamespace:
        assert name == self.name and dir_fd == self.parent and not follow_symlinks
        return self.fstat(self.fd)

    def link(self, source: str, name: str, *, dst_dir_fd: int, follow_symlinks: bool) -> None:
        assert source == f"/proc/self/fd/{self.fd}" and follow_symlinks
        assert dst_dir_fd == self.parent and self.opened and self.synced
        assert self.data == DATA and (self.uid, self.group, self.mode) == (0, self.gid, 0o640)
        if self.fault == "link":
            raise PermissionError
        if name in self.files:
            raise FileExistsError
        self.name = name
        self.files[name] = self.data

    def read(self, name: str, *, maximum: int) -> bytes:
        return self.files[name]

    def close(self, fd: int) -> None:
        assert fd == self.fd
        self.opened = False


class AtomicPublicationTests(unittest.TestCase):
    def test_prepublication_faults_leave_no_entry(self) -> None:
        for name in NAMES:
            for fault in (
                "owner", "wrong_mode", "before", "partial", "zero", "false_count",
                "sync", "lost_lock", "link", "unsupported",
            ):
                with self.subTest(name=name, fault=fault):
                    disk = Disk(fault)
                    with self.assertRaises((OSError, QualificationUnavailable)):
                        write(disk, name)
                    self.assertEqual(disk.files, {})
                    self.assertFalse(disk.opened)

    def test_short_writes_are_completed_before_link_and_directory_sync(self) -> None:
        for name in NAMES:
            with self.subTest(name=name):
                disk = Disk()
                result = write(disk, name)
                self.assertEqual(disk.files, {name: DATA})
                self.assertTrue(disk.dir_synced)
                self.assertFalse(disk.opened)
                if name == JOURNAL:
                    self.assertIs(result, disk.delta)

    def test_missing_tmpfile_flag_cannot_fall_back_to_a_named_create(self) -> None:
        for name in NAMES:
            with self.subTest(name=name), patch.object(Disk, "O_TMPFILE", 0):
                disk = Disk()
                with self.assertRaisesRegex(QualificationUnavailable, "publication_tmpfile_unavailable"):
                    write(disk, name)
                self.assertEqual(disk.files, {})
                self.assertFalse(disk.opened)

    def test_directory_sync_error_leaves_complete_record_for_retry(self) -> None:
        for name in NAMES:
            with self.subTest(name=name):
                disk = Disk("directory")
                with self.assertRaises(OSError):
                    write(disk, name)
                self.assertEqual(disk.files, {name: DATA})
                self.assertFalse(disk.opened)
                retry = Disk()
                retry.files = disk.files
                write(retry, name)
                self.assertTrue(retry.dir_synced)
                self.assertEqual(retry.files, {name: DATA})

    def test_conflicts_and_non_replayable_creates_never_overwrite(self) -> None:
        for name in NAMES:
            code = "replacement_record_conflict" if name == RECORD else "publication_destination_exists"
            for existing, replay in ((b"", True), (b"other", True), (DATA, False)):
                with self.subTest(name=name, existing=existing, replay=replay):
                    disk = Disk()
                    disk.files[name] = existing
                    with self.assertRaisesRegex(QualificationUnavailable, code):
                        write(disk, name, replay=replay)
                    self.assertEqual(disk.files, {name: existing})
                    self.assertFalse(disk.opened)

    def test_only_link_exists_can_authorize_replay(self) -> None:
        for name in NAMES:
            with self.subTest(name=name):
                disk = Disk("spurious_exists")
                disk.files[name] = DATA
                with self.assertRaises(FileExistsError):
                    write(disk, name)
                self.assertFalse(disk.dir_synced)
                self.assertFalse(disk.opened)


linux: Any = os  # Linux-only calls are absent from Windows os stubs.


class LinuxDisk:
    """Real kernel I/O. Map root to the invoking uid in an unprivileged test."""

    delta = object()

    def __init__(self, parent: int, stop: str | None = None) -> None:
        self.parent, self.stop = parent, stop
        self.gid = linux.getegid()

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def require(self) -> None:
        pass

    def fchown(self, fd: int, uid: int, gid: int) -> None:
        assert uid == 0
        linux.fchown(fd, linux.geteuid(), gid)

    @staticmethod
    def _info(info: os.stat_result) -> os.stat_result | SimpleNamespace:
        if linux.geteuid() == 0:
            return info
        assert info.st_uid == linux.geteuid()
        return SimpleNamespace(**{
            field: 0 if field == "st_uid" else getattr(info, field)
            for field in dir(info) if field.startswith("st_")
        })

    def fstat(self, fd: int) -> os.stat_result | SimpleNamespace:
        return self._info(os.fstat(fd))

    def stat(self, name: str, **kwargs: Any) -> os.stat_result | SimpleNamespace:
        return self._info(os.stat(name, **kwargs))

    def read(self, name: str, *, maximum: int) -> bytes:
        fd = os.open(name, os.O_RDONLY | linux.O_NOFOLLOW, dir_fd=self.parent)
        with os.fdopen(fd, "rb") as stream:
            return stream.read(maximum + 1)

    def write(self, fd: int, data: bytes | memoryview) -> int:
        if self.stop == "before":
            os._exit(42)
        count = os.write(fd, data[:3])
        if self.stop == "partial":
            os._exit(42)
        return count

    def fsync(self, fd: int) -> None:
        if fd == self.parent and self.stop == "linked":
            os._exit(42)
        os.fsync(fd)
        if fd != self.parent and self.stop == "synced":
            os._exit(42)


@unittest.skipUnless(sys.platform == "linux", "requires Linux O_TMPFILE and procfs")
class LinuxPublicationTests(unittest.TestCase):
    @contextmanager
    def directory(self) -> Iterator[tuple[Path, int]]:
        with tempfile.TemporaryDirectory() as directory:
            fd = os.open(directory, os.O_RDONLY | linux.O_DIRECTORY)
            try:
                yield Path(directory), fd
            finally:
                os.close(fd)

    def test_abrupt_exit_without_cleanup_then_retry(self) -> None:
        for name in NAMES:
            for stage in ("before", "partial", "synced", "linked"):
                with self.subTest(name=name, stage=stage), self.directory() as (path, fd):
                    pid = linux.fork()
                    if pid == 0:
                        try:
                            write(LinuxDisk(fd, stage), name)
                        finally:
                            os._exit(43)  # The requested cut point was never reached.
                    _, status = os.waitpid(pid, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 42)
                    if stage == "linked":
                        self.assertEqual((path / name).read_bytes(), DATA)
                    else:
                        self.assertEqual(os.listdir(fd), [])
                    write(LinuxDisk(fd), name)
                    self.assertEqual(os.listdir(fd), [name])
                    self.assertEqual((path / name).read_bytes(), DATA)
                    info = (path / name).lstat()
                    self.assertEqual((info.st_uid, info.st_gid), (linux.geteuid(), linux.getegid()))
                    self.assertEqual((info.st_nlink, stat.S_IMODE(info.st_mode)), (1, 0o640))

    def test_pinned_directory_and_exclusive_link(self) -> None:
        for name in NAMES:
            with self.subTest(name=name), self.directory() as (path, fd):
                disk = LinuxDisk(fd)
                leaf = path / name
                leaf.write_bytes(b"winner")
                original = leaf.lstat()
                with self.assertRaises(QualificationUnavailable):
                    write(disk, name)
                self.assertEqual(leaf.read_bytes(), b"winner")
                self.assertEqual(leaf.lstat().st_ino, original.st_ino)
                leaf.unlink()
                leaf.symlink_to("absent")
                with self.assertRaises(QualificationUnavailable):
                    write(disk, name, replay=False)
                self.assertTrue(leaf.is_symlink())
                self.assertEqual(os.listdir(fd), [name])


if __name__ == "__main__":
    unittest.main()
