"""Seal private, quiescent SelectorGroupChat state for exact turn reconstruction."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from agent_hub.runtime.contracts import (
    JsonValue,
    _canonical_json_bytes,
    _contains_sensitive_key,
    _freeze_object,
    _mutable_json,
)

_SCHEMA_VERSION = 1
_NATIVE_STATE_VERSION = "1.0.0"
_MANAGER = "SelectorGroupChatManager"
_SHA256 = re.compile(r"[a-f0-9]{64}")
_ROLE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){2}")


@dataclass(frozen=True, slots=True)
class DiscussionTurnBinding:
    """Expected scope and ledger cursors at the start of the turn."""

    tenant_id: UUID
    run_id: UUID
    plan_sha256: str
    task_input_sha256: str
    framework_version: str
    participants: tuple[str, ...]
    model_cursor: int
    tool_cursor: int

    def __post_init__(self) -> None:
        if (not isinstance(self.tenant_id, UUID) or not isinstance(self.run_id, UUID)
                or any(not isinstance(value, str) or _SHA256.fullmatch(value) is None
                       for value in (self.plan_sha256, self.task_input_sha256))
                or not isinstance(self.framework_version, str)
                or _VERSION.fullmatch(self.framework_version) is None
                or type(self.participants) is not tuple or not self.participants
                or any(not isinstance(role, str) or _ROLE.fullmatch(role) is None for role in self.participants)
                or len(set(self.participants)) != len(self.participants)
                or any(type(cursor) is not int or cursor < 0 for cursor in (self.model_cursor, self.tool_cursor))):
            raise ValueError("discussion turn binding is invalid")

    def to_payload(self) -> Mapping[str, JsonValue]:
        return {
            "tenant_id": str(self.tenant_id), "run_id": str(self.run_id),
            "plan_sha256": self.plan_sha256, "task_input_sha256": self.task_input_sha256,
            "framework_version": self.framework_version, "participants": self.participants,
            "model_cursor": self.model_cursor, "tool_cursor": self.tool_cursor,
        }


def discussion_turn_is_settled(
    team_state: Mapping[str, object], *, participants: tuple[str, ...],
    manager_thread: Sequence[Mapping[str, object]], broadcasts: Sequence[Mapping[str, object]],
) -> bool:
    """Check native fan-out at a selector gate before the next speaker is released.

    Broadcasts are the original task and each participant's final chat message.
    AutoGen clears the sender's buffer before publishing its response. Other
    participants keep each published message until their own next response.
    """
    state = _freeze_object(team_state, name="discussion turn framework state")
    thread = _freeze_object({"messages": tuple(manager_thread)}, name="discussion turn manager thread")["messages"]
    frames = cast(tuple[JsonValue, ...], _freeze_object(
        {"messages": tuple(broadcasts)}, name="discussion turn broadcasts",
    )["messages"])
    agents = _state_frame(state, "TeamState", {"agent_states"})["agent_states"]
    if not isinstance(agents, Mapping) or set(agents) != {*participants, _MANAGER}:
        raise ValueError("discussion turn participants do not match")
    manager = _state_frame(agents[_MANAGER], "SelectorManagerState", {
        "message_thread", "current_turn", "previous_speaker",
    })
    if manager["message_thread"] != thread:
        return False

    expected: dict[str, list[JsonValue]] = {role: [] for role in participants}
    sources = {"user", *participants}
    for message in frames:
        source = message.get("source") if isinstance(message, Mapping) else None
        if not isinstance(source, str) or source not in sources:
            raise ValueError("discussion turn broadcast source is invalid")
        for role, buffer in expected.items():
            if role == source:
                buffer.clear()
            else:
                buffer.append(message)
    return all(_state_frame(agents[role], "ChatAgentContainerState", {
        "agent_state", "message_buffer",
    })["message_buffer"] == tuple(buffer) for role, buffer in expected.items())


def seal_discussion_turn_base(
    *, binding: DiscussionTurnBinding, owned_task: str, team_state: Mapping[str, object],
) -> tuple[Mapping[str, JsonValue], str]:
    """Return immutable private payload and its checkpoint-owned digest."""
    payload = _freeze_object({
        "schema_version": _SCHEMA_VERSION, "binding": binding.to_payload(),
        "owned_task": owned_task, "team_state": team_state,
    }, name="discussion turn base")
    _validate_parts(payload, binding)
    return payload, hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def open_discussion_turn_base(
    value: object, *, expected_binding: DiscussionTurnBinding, expected_sha256: str,
) -> tuple[str, dict[str, object]]:
    """Use the trusted checkpoint digest and independently established turn binding."""
    if not isinstance(expected_sha256, str) or _SHA256.fullmatch(expected_sha256) is None:
        raise ValueError("discussion turn base digest is invalid")
    payload = _freeze_object(value, name="discussion turn base")
    if hashlib.sha256(_canonical_json_bytes(payload)).hexdigest() != expected_sha256:
        raise ValueError("discussion turn base digest does not match")
    owned_task, team_state = _validate_parts(payload, expected_binding)
    return owned_task, cast(dict[str, object], _mutable_json(team_state))


def _validate_parts(
    payload: Mapping[str, JsonValue], binding: DiscussionTurnBinding,
) -> tuple[str, Mapping[str, JsonValue]]:
    recorded_binding = payload.get("binding")
    task, state = payload.get("owned_task"), payload.get("team_state")
    if (set(payload) != {"schema_version", "binding", "owned_task", "team_state"}
            or type(payload.get("schema_version")) is not int
            or payload["schema_version"] != _SCHEMA_VERSION
            or not isinstance(recorded_binding, Mapping)
            or _canonical_json_bytes(recorded_binding) != _canonical_json_bytes(binding.to_payload())
            or not isinstance(task, str) or not task.strip()
            or not isinstance(state, Mapping) or _contains_sensitive_key(payload)):
        raise ValueError("discussion turn base is invalid")

    agents = _state_frame(state, "TeamState", {"agent_states"})["agent_states"]
    if not isinstance(agents, Mapping) or set(agents) != {*binding.participants, _MANAGER}:
        raise ValueError("discussion turn participants do not match")

    manager = _state_frame(agents[_MANAGER], "SelectorManagerState", {
        "message_thread", "current_turn", "previous_speaker",
    })
    turn, speaker = manager["current_turn"], manager["previous_speaker"]
    if (not _message_sequence(manager["message_thread"]) or type(turn) is not int or turn < 0
            or (speaker is not None and speaker not in binding.participants)):
        raise ValueError("discussion turn selector state is invalid")

    for role in binding.participants:
        agent = _state_frame(agents[role], "ChatAgentContainerState", {"agent_state", "message_buffer"})
        assistant = _state_frame(agent["agent_state"], "AssistantAgentState", {"llm_context"})
        context = assistant["llm_context"]
        if (not _message_sequence(agent["message_buffer"]) or not isinstance(context, Mapping)
                or set(context) != {"messages"} or not _message_sequence(context["messages"])):
            raise ValueError("discussion turn participant state is invalid")
    return task, state


def _state_frame(value: JsonValue, name: str, fields: set[str]) -> Mapping[str, JsonValue]:
    if (not isinstance(value, Mapping) or set(value) != fields | {"type", "version"}
            or value["type"] != name or value["version"] != _NATIVE_STATE_VERSION):
        raise ValueError("discussion turn framework state is invalid")
    return value


def _message_sequence(value: JsonValue) -> bool:
    return isinstance(value, tuple) and all(isinstance(message, Mapping) for message in value)
