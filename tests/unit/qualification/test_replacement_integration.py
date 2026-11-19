"""Product adapter recovery contracts; modeled disk/Root fences, no Root grant."""
from __future__ import annotations

import stat
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from agent_hub.qualification import bootstrap, publication, replacement_io, store
from agent_hub.qualification.configuration import ConfigurationNode, ConfigurationSnapshot
from agent_hub.qualification.lifecycle import QualificationUnavailable
from agent_hub.qualification.replacement import (
    DurableReplacement,
    ReplacementIntent,
    ReplacementRejected,
    make_intent,
)
from agent_hub.qualification.replacement_io import RootReplacementIO


def test_bootstrap_recovery_census_merges_both_namespace_owned_temps(monkeypatch: pytest.MonkeyPatch) -> None:
    intent = make_intent('a' * 64, 'evidence:review-qualification-installation.json', b'old', b'new')
    records = {intent.name: intent.raw}
    targets: dict[str, dict[str, bytes | None]] = {'control': {}, 'evidence': {intent.target_leaf: intent.expected}}
    temps: dict[str, dict[str, bytes]] = {'control': {}, 'evidence': {intent.temporary: intent.new}}
    census_calls: list[tuple[ReplacementIntent, ...]] = []

    class Disk:
        def __init__(self, namespace: str, require: Any, census: Any) -> None:
            self.namespace, self.require_held, self.validate_inventory = namespace, require, census

        def read_records(self) -> tuple[tuple[str, bytes], ...]:
            return tuple(records.items())

        def read_record(self, name: str) -> bytes | None:
            return records.get(name)

        def create_record(self, name: str, raw: bytes) -> None:
            records[name] = raw

        def read_target(self, name: str) -> bytes | None:
            return targets[self.namespace].get(name)

        def read_temporary(self, name: str) -> bytes | None:
            return temps[self.namespace].get(name)

        def has_temporary(self, leaves: tuple[str, ...]) -> bool:
            return any(name in temps[self.namespace] for name in leaves)

        def create_temporary(self, name: str, raw: bytes) -> None:
            temps[self.namespace][name] = raw

        def commit_temporary(self, name: str, target: str, expected: bytes | None) -> None:
            assert self.read_target(target) == expected
            targets[self.namespace][target] = temps[self.namespace].pop(name)

    def census(owned: tuple[ReplacementIntent, ...]) -> None:
        census_calls.append(owned)
        expected = (intent,) if intent.temporary in temps['evidence'] else ()
        assert owned == expected

    monkeypatch.setattr(replacement_io, 'RootReplacementIO', Disk)
    writer = bootstrap._Writer(1, 2, None)
    monkeypatch.setattr(writer, 'require', lambda: None)
    writer.operation_id, writer.census = intent.operation_id, census
    writer.recover()
    assert census_calls and census_calls[0] == (intent,)
    assert targets['evidence'][intent.target_leaf] == intent.new
    assert records[intent.completion_name] == intent.completion_raw


@pytest.mark.parametrize(
    ('namespace', 'local_pending', 'completed_sibling'),
    [('control', False, False), ('evidence', True, False), ('control', False, True)],
)
def test_publication_census_lists_each_namespace_once(
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    local_pending: bool,
    completed_sibling: bool,
) -> None:
    control = make_intent('c' * 32, 'control:issuance.json', b'old', b'new')
    evidence = make_intent('e' * 32, 'evidence:review-qualification-installation.json', b'old', b'new')
    intents = (control, evidence) if local_pending else (evidence,)
    records = {intent.name: intent.raw for intent in intents}
    if completed_sibling:
        records[evidence.completion_name] = evidence.completion_raw
    temporaries = {(intent.namespace, intent.temporary): intent.new for intent in intents}
    enumerated: list[str] = []
    snapshots: list[tuple[object, ...]] = []

    def read_records(adapter: RootReplacementIO) -> tuple[tuple[str, bytes], ...]:
        enumerated.append(adapter.namespace)
        return tuple(sorted(records.items()))

    monkeypatch.setattr(publication, 'harden_root_process', lambda: None)
    monkeypatch.setattr(replacement_io, 'harden_root_process', lambda: None)
    monkeypatch.setattr(RootReplacementIO, 'read_records', read_records)
    monkeypatch.setattr(
        RootReplacementIO, 'read_temporary', lambda self, name: temporaries.get((self.namespace, name))
    )
    monkeypatch.setattr(RootReplacementIO, 'has_temporary',
                        lambda self, leaves: any((self.namespace, name) in temporaries for name in leaves))
    io = publication.RootPublicationIO()
    monkeypatch.setattr(io, '_require_issuer', lambda: None)
    monkeypatch.setattr(io, '_configuration_snapshot', lambda: snapshots.append(io._replacement_owned))
    engine = io._replacement_engine(namespace)
    assert isinstance(engine, DurableReplacement)

    if completed_sibling:
        with pytest.raises(ReplacementRejected, match='replacement_completed_temporary'):
            engine._inventory()
        assert snapshots == []
    else:
        engine._inventory()
        assert snapshots == [intents]
        assert io._replacement_owned == ()

    sibling = 'evidence' if namespace == 'control' else 'control'
    assert enumerated == [namespace, sibling]


@pytest.mark.parametrize("target", ["issuance.json", "transaction.json"])
@pytest.mark.parametrize("drift", [False, True])
def test_audit_postcheck_is_the_adjacent_head_replacement_comparison_baseline(
    monkeypatch: pytest.MonkeyPatch, target: str, drift: bool,
) -> None:
    operation = "a" * 32
    raw = b'{"claim":{"operation_id":"' + operation.encode() + b'"}}'
    previous = ConfigurationSnapshot({}, {}, {})
    live = ConfigurationSnapshot({}, {}, {})
    after = object()
    intent = make_intent(operation, "control:" + target, None, raw)
    snapshots: list[object] = []
    deltas: list[tuple[object, object, ReplacementIntent]] = []
    records: dict[str, bytes] = {}
    monkeypatch.setattr(publication, "harden_root_process", lambda: None)
    io = publication.RootPublicationIO()
    monkeypatch.setattr(io, "_require_issuer", lambda: None)
    monkeypatch.setattr(io, "issuance", lambda: None)
    monkeypatch.setattr(io, "journal", lambda: None)
    monkeypatch.setattr(publication, "_journal", lambda _raw: {"operation_id": operation})
    monkeypatch.setattr(io, "_write_once", lambda *args, **kwargs: previous)

    def publication_snapshot() -> object:
        snapshots.append(after)
        return after

    monkeypatch.setattr(io, "_configuration_snapshot", publication_snapshot)

    if drift:
        sibling = (io._store.control.path / ("issuance-audit-" + "b" * 64 + ".json")).as_posix()
        live = ConfigurationSnapshot({}, {sibling: ConfigurationNode("regular", 0o640, 0, 10001, "b" * 64)}, {})
    disk = RootReplacementIO("control", lambda: None, lambda _owned: live)
    monkeypatch.setattr(replacement_io, "harden_root_process", lambda: None)
    monkeypatch.setattr(disk, "read_records", lambda: tuple(records.items()))
    monkeypatch.setattr(disk, "read_record", records.get)
    monkeypatch.setattr(disk, "has_temporary", lambda _leaves: False)
    monkeypatch.setattr(disk, "create_record", records.__setitem__)
    monkeypatch.setattr(disk, "read_temporary", lambda _name: None)
    monkeypatch.setattr(disk, "read_target", lambda _name: None)
    engine = DurableReplacement(disk)
    monkeypatch.setattr(engine, "recover_same_op", lambda saved, _op: None)
    monkeypatch.setattr(io, "_replacement_engine", lambda _namespace: engine)
    monkeypatch.setattr(replacement_io, "assert_replacement_delta", lambda *args: deltas.append(args))
    write = io.write_issuance if target == "issuance.json" else io.write_journal

    if drift:
        with pytest.raises(QualificationUnavailable, match="replacement_publication_baseline_changed"):
            write(raw)
        assert records == {}
        assert snapshots == []
        assert deltas == []
        return

    write(raw)
    assert records == {intent.name: intent.raw}
    assert snapshots == [after]
    assert len(deltas) == 1
    assert deltas[0][0] is live
    assert deltas[0][1:] == (after, intent)


def adapter(monkeypatch: pytest.MonkeyPatch) -> tuple[RootReplacementIO, ReplacementIntent, list[tuple[str, str]]]:
    intent = make_intent('b' * 32, 'evidence:review-qualification-installation.json', b'old', b'new')
    io = RootReplacementIO('evidence', lambda: None, lambda owned: None)
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(io, 'require_held', lambda: None)
    monkeypatch.setattr(io, 'read_records', lambda: ((intent.name, intent.raw),))
    monkeypatch.setattr(io, 'read_record', lambda name: intent.raw if name == intent.name else None)
    monkeypatch.setattr(io, 'read_target', lambda name: intent.new)
    monkeypatch.setattr(io, 'read_temporary', lambda name: None)
    monkeypatch.setattr(io, '_durable_leaf', lambda root, name, raw, maximum: events.append(('durable', name)))
    monkeypatch.setattr(io, '_create', lambda root, name, raw, **kw: events.append(('create', name)))
    monkeypatch.setattr(io, '_audit', lambda: None)
    return io, intent, events


def test_restart_visible_owner_is_durable_before_creating_temp(monkeypatch: pytest.MonkeyPatch) -> None:
    io, intent, events = adapter(monkeypatch)
    io.create_temporary(intent.temporary, intent.new)
    assert events == [('durable', intent.name), ('create', intent.temporary)]


def test_restart_visible_owner_and_actual_target_are_durable_before_done(monkeypatch: pytest.MonkeyPatch) -> None:
    io, intent, events = adapter(monkeypatch)
    io.create_record(intent.completion_name, intent.completion_raw)
    assert events == [('durable', intent.name), ('durable', intent.target_leaf), ('create', intent.completion_name)]


def test_wrong_completion_does_not_make_any_file_durable_or_write(monkeypatch: pytest.MonkeyPatch) -> None:
    io, intent, events = adapter(monkeypatch)
    with pytest.raises(QualificationUnavailable, match='replacement_completion_digest'):
        io.create_record(intent.completion_name, b'{}')
    assert events == []


@pytest.mark.parametrize("case", ["present", "missing", "disappeared", "replaced"])
def test_optional_record_read_pins_one_directory_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    io = RootReplacementIO("control", lambda: None, lambda _owned: None)
    name = "replacement-" + "a" * 64 + ".json"
    entries: list[int] = []
    stats: list[int] = []
    payload = b"exact-record"
    parts = iter((payload, b""))
    metadata = {
        "st_dev": 1, "st_ino": 2, "st_mode": stat.S_IFREG | 0o640, "st_uid": 0,
        "st_gid": 10001, "st_nlink": 1, "st_size": len(payload), "st_mtime_ns": 10,
        "st_ctime_ns": 10,
    }

    @contextmanager
    def held() -> Iterator[int]:
        entries.append(19)
        yield 19

    def stat_name(leaf: str, *, dir_fd: int, follow_symlinks: bool) -> SimpleNamespace:
        assert leaf == name and dir_fd == 19 and not follow_symlinks
        stats.append(dir_fd)
        if case == "missing":
            raise FileNotFoundError
        if case == "replaced" and len(stats) == 2:
            return SimpleNamespace(**(metadata | {"st_ino": 3}))
        return SimpleNamespace(**metadata)

    def open_name(leaf: str, flags: int, *, dir_fd: int) -> int:
        assert leaf == name and dir_fd == 19 and flags & 1
        if case == "disappeared":
            raise FileNotFoundError
        return 20

    posix = SimpleNamespace(O_RDONLY=0, O_NOFOLLOW=1, O_NONBLOCK=2, O_CLOEXEC=4,
                           open=open_name, stat=stat_name, fstat=lambda _fd: SimpleNamespace(**metadata),
                           read=lambda _fd, _size: next(parts), close=lambda _fd: None)
    monkeypatch.setattr(io.store.control, "held", held)
    monkeypatch.setattr(io, "require_held", lambda: None)
    monkeypatch.setattr(store, "os", posix)
    monkeypatch.setattr(replacement_io, "os", posix)
    if case in {"disappeared", "replaced"}:
        code = "root_leaf_unavailable" if case == "disappeared" else "root_leaf_replaced"
        with pytest.raises(QualificationUnavailable, match=code):
            io.read_record(name)
    else:
        assert io.read_record(name) == (None if case == "missing" else payload)
    assert entries == [19]


@pytest.mark.parametrize(
    ("drift", "reason"),
    [
        ("none", None),
        ("configuration_bytes", "publication_full_configuration_changed"),
        ("configuration_metadata", "configuration_metadata"),
        ("unit_bytes", "publication_full_configuration_changed"),
        ("control_temporary", "configuration_control_inventory"),
        ("evidence_temporary", "publication_full_configuration_changed"),
        ("completion", "configuration_replacement_completion"),
    ],
)
def test_idle_replacement_recovery_rechecks_live_state_between_pg_probes(
    monkeypatch: pytest.MonkeyPatch, drift: str, reason: str | None,
) -> None:
    from agent_hub.qualification import collector, configuration
    from agent_hub.qualification.lifecycle import sha256

    intent = make_intent("b" * 32, "control:issuance.json", b"old", b"new")
    records = {intent.name: intent.raw, intent.completion_name: intent.completion_raw}
    root = store.CONTROL_DIRECTORY
    directory = ConfigurationNode("directory", 0o755, 0, 0, sha256(b""))
    config = {path.as_posix(): directory for path in configuration.CONFIGURATION_ROOTS}
    control = {root.as_posix(): directory}
    contents = {}
    for name, raw in records.items():
        path = (root / name).as_posix()
        control[path] = ConfigurationNode("regular", 0o640, 0, 10001, sha256(raw))
        contents[path] = raw
    leaf = (configuration.CONFIGURATION_ROOTS[0] / "ordinary.conf").as_posix()
    config[leaf] = ConfigurationNode("regular", 0o640, 0, 10001, sha256(b"old"))
    units = {
        "unit:" + name: ConfigurationNode("unit", 0, 0, 0, sha256(b"unit"))
        for name in configuration.UNIT_NAMES
    }
    first = ConfigurationSnapshot(dict(config), dict(control), dict(contents), dict(units), 10001)
    if drift == "configuration_bytes":
        config[leaf] = ConfigurationNode("regular", 0o640, 0, 10001, sha256(b"new"))
    elif drift == "configuration_metadata":
        config[leaf] = ConfigurationNode("regular", 0o666, 0, 10001, sha256(b"old"))
    elif drift == "unit_bytes":
        name = "unit:" + configuration.UNIT_NAMES[0]
        units[name] = ConfigurationNode("unit", 0, 0, 0, sha256(b"changed"))
    elif drift == "control_temporary":
        path = (root / intent.temporary).as_posix()
        contents[path] = intent.new
        control[path] = ConfigurationNode("regular", 0o640, 0, 10001, sha256(intent.new))
    elif drift == "evidence_temporary":
        path = (store.EVIDENCE_DIRECTORY / intent.temporary).as_posix()
        config[path] = ConfigurationNode("regular", 0o640, 0, 10001, sha256(intent.new))
    elif drift == "completion":
        path = (root / intent.completion_name).as_posix()
        contents[path] = b"invalid completion"
        control[path] = ConfigurationNode("regular", 0o640, 0, 10001, sha256(contents[path]))
    second = ConfigurationSnapshot(config, control, contents, units, 10001)

    events: list[str] = []

    class Frame:
        async def assert_live(self) -> None:
            events.append("pg")

    snapshots = iter((first, second))

    def census() -> ConfigurationSnapshot:
        events.append("filesystem")
        return next(snapshots)

    monkeypatch.setattr(collector, "PGIdentityFrame", Frame)
    monkeypatch.setattr(publication, "harden_root_process", lambda: None)
    monkeypatch.setattr(replacement_io, "harden_root_process", lambda: None)
    monkeypatch.setattr(RootReplacementIO, "read_records", lambda _io: tuple(records.items()))
    monkeypatch.setattr(RootReplacementIO, "read_temporary", lambda _io, _name: None)
    monkeypatch.setattr(RootReplacementIO, "has_temporary", lambda _io, _leaves: False)
    monkeypatch.setattr(configuration, "full_configuration_snapshot", census)
    io = publication.RootPublicationIO()
    monkeypatch.setattr(io, "_require_issuer", lambda: events.append("issuer"))
    policy = SimpleNamespace(configuration_files=configuration.project_stable(first))
    monkeypatch.setattr(io._store, "installation", lambda: (policy, "a" * 64))

    # Both awaitable probes complete synchronously in this model.
    recovery = io.recover_replacements(Frame())
    if reason is None:
        with pytest.raises(StopIteration):
            recovery.send(None)
        expected = ["issuer", "pg", "filesystem", "filesystem", "pg"]
    else:
        with pytest.raises(QualificationUnavailable, match=reason):
            recovery.send(None)
        expected = ["issuer", "pg", "filesystem", "filesystem"]
    assert events[0] == "issuer"
    assert [events[0], *(event for event in events if event != "issuer")] == expected
