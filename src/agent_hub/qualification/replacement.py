"""Durable, exact-byte replacement under the caller's existing Root locks/CAS.

This module grants no authority. ReplacementIO must pin the original Root
namespace, validate every leaf, and retain the original issuer/identity locks.
Records are immutable and fsynced before temporary creation. Recovery never
renders, signs, changes an operation/window, or deletes an unknown file.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, cast

MAX_VALUE_BYTES = 131_072
MAX_INTENT_BYTES = 360_448
_TARGETS = frozenset(
    {
        "control:current.json",
        "control:transaction.json",
        "control:issuance.json",
        "control:installation.json",
        "control:identity.json",
        "evidence:review-qualification-installation.json",
    }
)
_INTENT = re.compile(r"replacement-[a-f0-9]{64}\.json")
_DONE = re.compile(r"replacement-[a-f0-9]{64}\.done\.json")


class ReplacementRejected(ValueError):
    """Finite diagnostic only; adapters must not expose private IO exceptions."""


def _need(condition: bool, code: str) -> None:
    if not condition:
        raise ReplacementRejected(code)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _value(raw: bytes | None) -> dict[str, str] | None:
    if raw is None:
        return None
    _need(
        type(raw) is bytes and 0 < len(raw) <= MAX_VALUE_BYTES, "replacement_value_size"
    )
    return {"base64": base64.b64encode(raw).decode("ascii"), "sha256": _sha(raw)}


@dataclass(frozen=True)
class ReplacementIntent:
    operation_id: str
    target: str
    temporary: str
    expected: bytes | None
    new: bytes
    raw: bytes
    name: str

    @property
    def namespace(self) -> str:
        return self.target.split(":", 1)[0]

    @property
    def target_leaf(self) -> str:
        return self.target.split(":", 1)[1]

    @property
    def completion_name(self) -> str:
        return self.name.removesuffix(".json") + ".done.json"

    @property
    def completion_raw(self) -> bytes:
        return _canonical(
            {
                "version": 1,
                "intent_sha256": _sha(self.raw),
                "operation_id": self.operation_id,
            }
        )


def make_intent(
    operation_id: str, target: str, expected: bytes | None, new: bytes
) -> ReplacementIntent:
    _need(
        type(operation_id) is str
        and re.fullmatch(r"(?:[a-f0-9]{32}|[a-f0-9]{64})", operation_id) is not None,
        "replacement_operation",
    )
    _need(type(target) is str and target in _TARGETS, "replacement_target")
    _need(type(new) is bytes, "replacement_value_size")
    binding: dict[str, object] = {
        "version": 1,
        "operation_id": operation_id,
        "target": target,
        "expected": _value(expected),
        "new": _value(new),
    }
    temporary = ".qualification-" + _sha(_canonical(binding))[:32]
    raw = _canonical({**binding, "temporary": temporary})
    _need(len(raw) <= MAX_INTENT_BYTES, "replacement_intent_size")
    return ReplacementIntent(
        operation_id,
        target,
        temporary,
        expected,
        new,
        raw,
        "replacement-" + _sha(raw) + ".json",
    )


def parse_intent(name: str, raw: bytes) -> ReplacementIntent:
    _need(
        type(name) is str and _INTENT.fullmatch(name) is not None,
        "replacement_record_name",
    )
    _need(
        type(raw) is bytes and 0 < len(raw) <= MAX_INTENT_BYTES,
        "replacement_intent_size",
    )

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            _need(key not in result, "replacement_duplicate_key")
            result[key] = value
        return result

    def decode(value: object, *, optional: bool = False) -> bytes | None:
        if value is None and optional:
            return None
        _need(type(value) is dict, "replacement_value_schema")
        obj = cast(dict[str, object], value)
        _need(set(obj) == {"base64", "sha256"}, "replacement_value_schema")
        encoded = obj["base64"]
        _need(type(encoded) is str, "replacement_value_schema")
        try:
            decoded = base64.b64decode(cast(str, encoded), validate=True)
        except (ValueError, binascii.Error):
            raise ReplacementRejected("replacement_value_encoding") from None
        _need(obj == _value(decoded), "replacement_value_digest")
        return decoded

    try:
        document = json.loads(raw, object_pairs_hook=pairs)
    except (ValueError, UnicodeError, RecursionError):
        raise ReplacementRejected("replacement_intent_json") from None
    _need(type(document) is dict, "replacement_intent_schema")
    obj = cast(dict[str, object], document)
    _need(
        set(obj)
        == {"version", "operation_id", "target", "expected", "new", "temporary"}
        and type(obj["version"]) is int
        and obj["version"] == 1,
        "replacement_intent_schema",
    )
    _need(
        type(obj["operation_id"]) is str and type(obj["target"]) is str,
        "replacement_identity",
    )
    new = decode(obj["new"])
    _need(new is not None, "replacement_value_schema")
    intent = make_intent(
        cast(str, obj["operation_id"]),
        cast(str, obj["target"]),
        decode(obj["expected"], optional=True),
        cast(bytes, new),
    )
    _need(intent.name == name and intent.raw == raw, "replacement_intent_digest")
    return intent


class ReplacementIO(Protocol):
    """Production adapter obligations; local test IO is not Root authorization.

    Record enumeration is exact replacement records, not permission to ignore
    other Root leaves. All reads must reject symlinks/nonregular files and pin
    ownership/mode/link count. Every mutation must recheck held original locks.
    create_record/create_temporary use exclusive creation and file+parent fsync;
    existing records may only be accepted when byte identical. commit_temporary
    rechecks original target CAS (including None), verifies the owned temp, then
    uses pinned-dirfd rename+parent fsync. No general unlink API is provided.
    """

    namespace: str

    def require_held(self) -> None: ...
    def read_records(self) -> tuple[tuple[str, bytes], ...]: ...
    def validate_inventory(self, owned: tuple[ReplacementIntent, ...]) -> object:
        """Run original full census, projecting only exact owned pending temps.

        Validated intent/completion records must be accounted for explicitly;
        every other unknown leaf still fails the original inventory guard.
        """
        ...

    def read_record(self, name: str) -> bytes | None: ...
    def create_record(self, name: str, raw: bytes) -> None: ...
    def read_target(self, leaf: str) -> bytes | None: ...
    def read_temporary(self, leaf: str) -> bytes | None: ...
    def has_temporary(self, leaves: tuple[str, ...]) -> bool: ...
    def create_temporary(self, leaf: str, raw: bytes) -> None: ...
    def commit_temporary(
        self, temporary: str, target: str, expected: bytes | None
    ) -> None: ...


class DurableReplacement:
    def __init__(self, io: ReplacementIO) -> None:
        _need(io.namespace in {"control", "evidence"}, "replacement_namespace")
        self.io = io

    def _record(self, name: str) -> bytes | None:
        self.io.require_held()
        return self.io.read_record(name)

    def _target(self, intent: ReplacementIntent) -> bytes | None:
        self.io.require_held()
        return self.io.read_target(intent.target_leaf)

    def _temporary(self, intent: ReplacementIntent) -> bytes | None:
        self.io.require_held()
        return self.io.read_temporary(intent.temporary)

    def _create_record(self, name: str, raw: bytes) -> None:
        self.io.require_held()
        self.io.create_record(name, raw)
        _need(self._record(name) == raw, "replacement_record_write")

    def list_pending(self) -> tuple[ReplacementIntent, ...]:
        self.io.require_held()
        entries = self.io.read_records()
        _need(len({name for name, _ in entries}) == len(entries), "replacement_record_inventory")
        intents: dict[str, ReplacementIntent] = {}
        done: dict[str, bytes] = {}
        for name, raw in entries:
            if _INTENT.fullmatch(name):
                intents[name] = parse_intent(name, raw)
            elif _DONE.fullmatch(name):
                done[name.removesuffix(".done.json") + ".json"] = raw
            else:
                raise ReplacementRejected("replacement_record_inventory")
        _need(done.keys() <= intents.keys(), "replacement_unowned_completion")
        pending: list[ReplacementIntent] = []
        completed_temporaries: list[str] = []
        for name, intent in intents.items():
            if name in done:
                _need(
                    done[name] == intent.completion_raw,
                    "replacement_completion_digest",
                )
            if intent.namespace != self.io.namespace:
                continue
            if name in done:
                completed_temporaries.append(intent.temporary)
            else:
                pending.append(intent)
        _need(
            not completed_temporaries or not self.io.has_temporary(tuple(completed_temporaries)),
            "replacement_completed_temporary",
        )
        _need(len(pending) <= 1, "replacement_ambiguous_pending")
        return tuple(pending)

    def owned_temporaries(self) -> tuple[ReplacementIntent, ...]:
        """Exact pending descriptors for census; unknown files remain unknown."""
        owned: list[ReplacementIntent] = []
        for intent in self.list_pending():
            temporary = self._temporary(intent)
            if temporary is not None:
                _need(temporary == intent.new, "replacement_temporary_bytes")
                owned.append(intent)
        return tuple(owned)

    def _inventory(self) -> object:
        owned = self.owned_temporaries()
        self.io.require_held()
        return self.io.validate_inventory(owned)

    def replace(
        self, operation_id: str, target: str, expected: bytes | None, new: bytes,
        *, verify_before: Callable[[object], None] | None = None,
    ) -> ReplacementIntent:
        intent = make_intent(operation_id, target, expected, new)
        _need(intent.namespace == self.io.namespace, "replacement_namespace")
        pending = self.list_pending()
        _need(not pending or pending == (intent,), "replacement_other_pending")
        inventory = self._inventory()
        if verify_before is not None:
            verify_before(inventory)
        saved = self._record(intent.name)
        if saved is None:
            # Do not create an ownership record around an already existing temp.
            _need(self._temporary(intent) is None, "replacement_unowned_temporary")
            _need(self._target(intent) == expected, "replacement_target_cas")
            self._create_record(intent.name, intent.raw)
        else:
            _need(saved == intent.raw, "replacement_intent_digest")
        self.recover_same_op(intent, operation_id)
        return intent

    def recover_same_op(self, intent: ReplacementIntent, operation_id: str) -> None:
        # Re-parse even a constructed dataclass; caller data is not ownership.
        _need(
            parse_intent(intent.name, intent.raw) == intent, "replacement_intent_digest"
        )
        _need(operation_id == intent.operation_id, "replacement_operation_mismatch")
        _need(intent.namespace == self.io.namespace, "replacement_namespace")
        _need(self._record(intent.name) == intent.raw, "replacement_owner_missing")
        pending = self.list_pending()
        completion = self._record(intent.completion_name)
        temporary = self._temporary(intent)
        target = self._target(intent)
        self._inventory()
        if completion is not None:
            _need(completion == intent.completion_raw, "replacement_completion_digest")
            _need(
                temporary is None and target == intent.new,
                "replacement_completed_target",
            )
            return
        _need(pending == (intent,), "replacement_ambiguous_pending")
        _need(target in (intent.expected, intent.new), "replacement_target_cas")
        _need(
            temporary is None or temporary == intent.new, "replacement_temporary_bytes"
        )
        if target == intent.new:
            # Successful rename consumes the temp. Both present is not our
            # commit protocol and must not be repaired with a generic unlink.
            _need(temporary is None, "replacement_unexpected_temporary")
        else:
            if temporary is None:
                self.io.require_held()
                self.io.create_temporary(intent.temporary, intent.new)
            _need(self._temporary(intent) == intent.new, "replacement_temporary_bytes")
            _need(self._target(intent) == intent.expected, "replacement_target_cas")
            self.io.require_held()
            self.io.commit_temporary(
                intent.temporary, intent.target_leaf, intent.expected
            )
            _need(
                self._target(intent) == intent.new and self._temporary(intent) is None,
                "replacement_commit_result",
            )
        self._create_record(intent.completion_name, intent.completion_raw)

    def recover_all_owned(self) -> tuple[ReplacementIntent, ...]:
        """Restore durable pending original ops, never mint a replacement op."""
        pending = self.list_pending()
        self._inventory()
        for intent in pending:
            self.recover_same_op(intent, intent.operation_id)
        return pending
