"""Product adapter recovery contracts; modeled disk/Root fences, no Root grant."""
from __future__ import annotations

from typing import Any

import pytest

from agent_hub.qualification import bootstrap, replacement_io
from agent_hub.qualification.lifecycle import QualificationUnavailable
from agent_hub.qualification.replacement import ReplacementIntent, make_intent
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

        def list_records(self) -> tuple[str, ...]:
            return tuple(records)

        def read_record(self, name: str) -> bytes | None:
            return records.get(name)

        def create_record(self, name: str, raw: bytes) -> None:
            records[name] = raw

        def read_target(self, name: str) -> bytes | None:
            return targets[self.namespace].get(name)

        def read_temporary(self, name: str) -> bytes | None:
            return temps[self.namespace].get(name)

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


def adapter(monkeypatch: pytest.MonkeyPatch) -> tuple[RootReplacementIO, ReplacementIntent, list[tuple[str, str]]]:
    intent = make_intent('b' * 32, 'evidence:review-qualification-installation.json', b'old', b'new')
    io = RootReplacementIO('evidence', lambda: None, lambda owned: None)
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(io, 'require_held', lambda: None)
    monkeypatch.setattr(io, 'list_records', lambda: (intent.name,))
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
