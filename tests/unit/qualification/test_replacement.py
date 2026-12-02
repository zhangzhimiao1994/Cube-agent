"""Real local-disk crash tests; not Root, native-lock, or qualification evidence."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_hub.qualification.replacement as replacement_module
from agent_hub.qualification import replacement_io
from agent_hub.qualification.lifecycle import QualificationUnavailable
from agent_hub.qualification.replacement import (
    MAX_INTENT_BYTES,
    DurableReplacement,
    ReplacementIntent,
    ReplacementRejected,
    make_intent,
    parse_intent,
)

OP = "a" * 32
NEXT_OP = "b" * 64
OLD = b'{"issued_at":100,"valid_until":200,"generation":1}'
NEW = b'{"issued_at":100,"valid_until":200,"generation":2}'


@pytest.mark.parametrize("drift", ["none", "names", "leaf"])
def test_root_inventory_reads_all_records_under_one_directory(
    monkeypatch: pytest.MonkeyPatch, drift: str,
) -> None:
    adapter = replacement_io.RootReplacementIO("control", lambda: None, lambda _owned: None)
    intent = make_intent(OP, "control:current.json", OLD, NEW)
    records = {intent.name: intent.raw, intent.completion_name: intent.completion_raw}
    frames: list[int] = []
    reads: list[tuple[int, str, int]] = []
    names = iter([list(records), [*records, "replacement-" + "c" * 64 + ".json"]
                  if drift == "names" else list(reversed(records))])
    inodes = {name: index for index, name in enumerate(sorted(records))}

    @contextmanager
    def held() -> Iterator[int]:
        frames.append(19)
        yield 19

    @contextmanager
    def leaf(parent: int, name: str, maximum: int) -> Iterator[int]:
        reads.append((parent, name, maximum))
        yield len(reads) - 1

    def listdir(parent: int) -> list[str]:
        assert parent == 19
        return next(names)

    def stat_name(name: str, *, dir_fd: int, follow_symlinks: bool) -> int:
        assert dir_fd == 19 and not follow_symlinks
        return -1 if drift == "leaf" else inodes[name]

    monkeypatch.setattr(adapter, "require_held", lambda: None)
    monkeypatch.setattr(adapter.store.control, "held", held)
    monkeypatch.setattr(adapter.store.control, "_leaf_at", leaf)
    monkeypatch.setattr(adapter.store.control, "_read_bytes",
                        lambda fd, _limit: records[reads[fd][1]])
    monkeypatch.setattr(replacement_io, "stamp", lambda identity: identity)
    monkeypatch.setattr(replacement_io, "os",
                        SimpleNamespace(listdir=listdir, fstat=lambda fd: fd, stat=stat_name))

    if drift != "none":
        with pytest.raises(QualificationUnavailable, match="replacement_record_inventory_changed"):
            adapter.read_records()
    else:
        assert adapter.read_records() == tuple(sorted(records.items()))
    assert frames == [19]
    assert reads == [
        (19, name, MAX_INTENT_BYTES) for name in sorted(records)
    ]


@pytest.mark.parametrize("present", [False, True])
def test_root_completed_temporaries_are_checked_through_one_directory(
    monkeypatch: pytest.MonkeyPatch, present: bool,
) -> None:
    adapter = replacement_io.RootReplacementIO("evidence", lambda: None, lambda _owned: None)
    names = (".qualification-" + "a" * 32, ".qualification-" + "b" * 32)
    frames: list[int] = []
    checked: list[str] = []

    @contextmanager
    def held() -> Iterator[int]:
        frames.append(31)
        yield 31

    def stat_name(name: str, *, dir_fd: int, follow_symlinks: bool) -> object:
        assert dir_fd == 31 and not follow_symlinks
        checked.append(name)
        if present and name == names[1]:
            return object()
        raise FileNotFoundError

    monkeypatch.setattr(adapter, "require_held", lambda: None)
    monkeypatch.setattr(adapter.target, "held", held)
    monkeypatch.setattr(replacement_io, "os", SimpleNamespace(stat=stat_name))
    assert adapter.has_temporary(names) is present
    assert frames == [31]
    assert checked == list(names)


class Crash(RuntimeError):
    pass


class Disk:
    """Explicit test adapter. Production must use its existing Root fd/locks/CAS."""

    namespace = "control"

    def __init__(self, root: Path, crash: str = "") -> None:
        self.root = root
        self.crash = crash
        self.held = True
        self.commits = 0
        self.records = root / "records"
        self.records.mkdir(exist_ok=True)

    def require_held(self) -> None:
        if not self.held:
            raise ReplacementRejected("lock_not_held")

    def read_records(self) -> tuple[tuple[str, bytes], ...]:
        return tuple((p.name, p.read_bytes()) for p in sorted(self.records.iterdir()))

    def validate_inventory(self, owned: tuple[ReplacementIntent, ...]) -> None:
        allowed = {"records", "current.json", *(intent.temporary for intent in owned)}
        if any(p.name not in allowed for p in self.root.iterdir()):
            raise ReplacementRejected("unknown_root_file")

    def read_record(self, name: str) -> bytes | None:
        return self._read(self.records / name)

    def create_record(self, name: str, raw: bytes) -> None:
        path = self.records / name
        if path.exists():
            assert path.read_bytes() == raw
        else:
            self._create(path, raw)
        if self.crash == "intent" and not name.endswith(".done.json"):
            raise Crash("after durable intent, before temporary")

    @staticmethod
    def _read(path: Path) -> bytes | None:
        return path.read_bytes() if path.exists() else None

    @staticmethod
    def _create(path: Path, raw: bytes) -> None:
        with path.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # Windows does not support directory fsync here. Root adapter must fsync
        # its pinned directory fd; these tests prove the state machine only.

    def read_target(self, leaf: str) -> bytes | None:
        return self._read(self.root / leaf)

    def read_temporary(self, leaf: str) -> bytes | None:
        return self._read(self.root / leaf)

    def has_temporary(self, leaves: tuple[str, ...]) -> bool:
        return any(self.read_temporary(leaf) is not None for leaf in leaves)

    def create_temporary(self, leaf: str, raw: bytes) -> None:
        self._create(self.root / leaf, raw)
        if self.crash == "temporary":
            raise Crash("after file fsync, before rename")
        if self.crash == "lost_lock":
            self.held = False

    def commit_temporary(
        self, temporary: str, target: str, expected: bytes | None
    ) -> None:
        self.require_held()
        if self.read_target(target) != expected:
            raise ReplacementRejected("target_cas")
        os.replace(self.root / temporary, self.root / target)
        self.commits += 1
        if self.crash == "rename":
            raise Crash("after rename, before completion record")


@pytest.mark.parametrize("boundary", ["intent", "temporary", "rename"])
def test_restart_resumes_original_operation_and_bytes(
    tmp_path: Path, boundary: str
) -> None:
    (tmp_path / "current.json").write_bytes(OLD)
    disk = Disk(tmp_path, boundary)
    intent = make_intent(OP, "control:current.json", OLD, NEW)
    with pytest.raises(Crash):
        DurableReplacement(disk).replace(OP, intent.target, OLD, NEW)
    restored = Disk(tmp_path)
    core = DurableReplacement(restored)
    assert core.list_pending() == (intent,)
    core.recover_same_op(intent, OP)
    assert (tmp_path / "current.json").read_bytes() == NEW
    assert not (tmp_path / intent.temporary).exists()
    assert core.list_pending() == ()
    assert restored.commits == (0 if boundary == "rename" else 1)
    assert json.loads(NEW)["valid_until"] == json.loads(OLD)["valid_until"]
    assert restored.read_record(intent.name) == intent.raw


def test_history_does_not_block_a_later_generation(tmp_path: Path) -> None:
    (tmp_path / "current.json").write_bytes(OLD)
    core = DurableReplacement(Disk(tmp_path))
    first = core.replace(OP, "control:current.json", OLD, NEW)
    later = NEW.replace(b":2", b":3")
    second = core.replace(NEXT_OP, "control:current.json", NEW, later)
    assert first.operation_id == OP and second.operation_id == NEXT_OP
    assert DurableReplacement(Disk(tmp_path)).recover_all_owned() == ()
    assert (tmp_path / "current.json").read_bytes() == later


@pytest.mark.parametrize("corruption", ["target", "temporary", "operation", "intent"])
def test_recovery_rejects_mismatch_without_mutation(
    tmp_path: Path, corruption: str
) -> None:
    (tmp_path / "current.json").write_bytes(OLD)
    disk = Disk(tmp_path, "temporary")
    intent = make_intent(OP, "control:current.json", OLD, NEW)
    with pytest.raises(Crash):
        DurableReplacement(disk).replace(OP, intent.target, OLD, NEW)
    if corruption == "target":
        (tmp_path / "current.json").write_bytes(b"other-current")
    elif corruption == "temporary":
        (tmp_path / intent.temporary).write_bytes(b"other-temporary")
    elif corruption == "intent":
        (disk.records / intent.name).write_bytes(
            intent.raw.replace(b'"version":1', b'"version":2')
        )
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(ReplacementRejected):
        DurableReplacement(Disk(tmp_path)).recover_same_op(
            intent, NEXT_OP if corruption == "operation" else OP
        )
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("leaf", [".qualification-" + "f" * 32, "unknown-root.json"])
def test_unknown_root_file_is_rejected_not_owned_or_removed(
    tmp_path: Path, leaf: str
) -> None:
    unknown = tmp_path / leaf
    unknown.write_bytes(NEW)
    core = DurableReplacement(Disk(tmp_path))
    assert core.list_pending() == ()
    with pytest.raises(ReplacementRejected, match="unknown_root_file"):
        core.recover_all_owned()
    assert core.owned_temporaries() == ()
    assert unknown.read_bytes() == NEW  # Root census MUST still reject this leaf.
    intent = make_intent(OP, "control:current.json", None, NEW)
    with pytest.raises(ReplacementRejected):
        core.recover_same_op(intent, OP)  # caller data alone is never ownership
    assert unknown.read_bytes() == NEW


def test_durable_intent_with_exact_temp_is_the_only_census_exception(
    tmp_path: Path,
) -> None:
    disk = Disk(tmp_path, "temporary")
    intent = make_intent(OP, "control:current.json", None, NEW)
    with pytest.raises(Crash):
        DurableReplacement(disk).replace(OP, intent.target, None, NEW)
    core = DurableReplacement(Disk(tmp_path))
    assert core.owned_temporaries() == (intent,)
    unknown = tmp_path / (".qualification-" + "f" * 32)
    unknown.write_bytes(NEW)
    with pytest.raises(ReplacementRejected, match="unknown_root_file"):
        core.recover_same_op(intent, OP)
    assert not (tmp_path / "current.json").exists()
    assert (tmp_path / intent.temporary).read_bytes() == NEW
    assert unknown.read_bytes() == NEW


def test_foreign_deterministic_temp_is_not_adopted(tmp_path: Path) -> None:
    intent = make_intent(OP, "control:current.json", None, NEW)
    (tmp_path / intent.temporary).write_bytes(NEW)
    disk = Disk(tmp_path)
    with pytest.raises(ReplacementRejected):
        DurableReplacement(disk).replace(OP, intent.target, None, NEW)
    assert disk.read_records() == ()  # no ownership may be retroactively minted
    assert disk.commits == 0


def test_lost_lock_prevents_rename_and_is_recoverable(tmp_path: Path) -> None:
    disk = Disk(tmp_path, "lost_lock")
    with pytest.raises(ReplacementRejected, match="lock_not_held"):
        DurableReplacement(disk).replace(OP, "control:current.json", None, NEW)
    assert not (tmp_path / "current.json").exists()
    restored = DurableReplacement(Disk(tmp_path))
    assert len(restored.recover_all_owned()) == 1
    assert (tmp_path / "current.json").read_bytes() == NEW


@pytest.mark.parametrize(
    "target", ["control:../current.json", "control:identity.lock", "other:current.json"]
)
def test_target_is_closed_to_existing_mutable_heads(target: str) -> None:
    with pytest.raises(ReplacementRejected):
        make_intent(OP, target, None, NEW)


def test_intent_parser_pins_every_byte_and_rejects_extra_fields() -> None:
    intent = make_intent(OP, "control:current.json", OLD, NEW)
    assert parse_intent(intent.name, intent.raw) == intent
    with pytest.raises(ReplacementRejected):
        parse_intent(intent.name, intent.raw + b"\n")
    document = json.loads(intent.raw)
    document["ignored"] = True
    with pytest.raises(ReplacementRejected):
        parse_intent(intent.name, json.dumps(document).encode())


def test_completed_recovery_still_rejects_unknown_root_file(tmp_path: Path) -> None:
    core = DurableReplacement(Disk(tmp_path))
    intent = core.replace(OP, "control:current.json", None, NEW)
    unknown = tmp_path / "unknown-root.json"
    unknown.write_bytes(b"preserve")
    with pytest.raises(ReplacementRejected, match="unknown_root_file"):
        core.recover_same_op(intent, OP)
    assert unknown.read_bytes() == b"preserve"


def test_process_death_after_temp_fsync_before_rename(tmp_path: Path) -> None:
    """SIGKILL on POSIX / TerminateProcess on Windows; no exception unwinding."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "current.json").write_bytes(OLD)
    ready = tmp_path / "fsync-complete"
    child = r"""
import sys
import threading
from pathlib import Path
from test_replacement import Disk, DurableReplacement, OP, OLD, NEW

class KillPoint(Disk):
    def create_temporary(self, leaf, raw):
        super().create_temporary(leaf, raw)
        Path(sys.argv[2]).write_bytes(b"temp-file-fsync-complete-before-rename")
        threading.Event().wait(60)

DurableReplacement(KillPoint(Path(sys.argv[1]))).replace(
    OP, "control:current.json", OLD, NEW
)
raise AssertionError("parent did not kill child at rename boundary")
"""
    child = child.replace("from test_replacement import", "from " + __name__ + " import")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        (str(Path(replacement_module.__file__).resolve().parents[2]),
         str(Path(__file__).resolve().parents[len(__name__.split(".")) - 1]),
         env.get("PYTHONPATH", ""))
    )
    process = subprocess.Popen(
        [sys.executable, "-c", child, str(root), str(ready)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while (
            not ready.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert ready.exists(), "child did not reach the actual file-fsync boundary"
        assert (root / "current.json").read_bytes() == OLD
        intent = make_intent(OP, "control:current.json", OLD, NEW)
        assert (root / intent.temporary).read_bytes() == NEW
        assert (root / "records" / intent.name).read_bytes() == intent.raw
        process.kill()
        process.communicate(timeout=10)
        assert process.returncode != 0
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
    restored = DurableReplacement(Disk(root))
    assert restored.recover_all_owned() == (intent,)
    assert (root / "current.json").read_bytes() == NEW
    assert restored.list_pending() == ()
    assert not (root / intent.temporary).exists()
