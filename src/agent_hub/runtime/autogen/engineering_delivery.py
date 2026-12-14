"""Pure delivery proof for AutoGen's native write-ahead ledger and typed artifacts."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from agent_hub.capabilities.project_contracts import _editable
from agent_hub.capabilities.project_inspection import is_python_catalog_query_feedback
from agent_hub.domain.runs import TaskMode
from agent_hub.runtime.autogen.model_tool_correction import (
    TOOL_CORRECTION_POLICY,
    validate_rejected_model_rows,
)
from agent_hub.runtime.contracts import (
    _MAX_JSON_BYTES,
    _MAX_JSON_NODES,
    Artifact,
    JsonValue,
    TaskContext,
    _mutable_json,
    _preflight_checkpoint_payload,
)
from agent_hub.runtime.crew.engineering_delivery import _successful_source
from agent_hub.runtime.crew.workspace_maintenance_delivery import _file_metadata
from agent_hub.runtime.engineering_actions import EngineeringProgress
from agent_hub.runtime.execution_failure import execution_failure_result
from agent_hub.runtime.generated_draft_feedback import generated_draft_artifact_feedback
from agent_hub.runtime.generated_project_history import (
    generated_delivery_matches,
    generated_failure_current,
    generated_history_selected,
)
from agent_hub.runtime.original_project_progress import (
    original_contract_binding_matches,
    original_failure_observed,
    python_project_inspection_declared,
)
from agent_hub.runtime.python_project_history import (
    python_failure_current,
    python_history_selected,
    python_initial_files,
    python_productive_change,
)

_READ_ONLY = frozenset({"read_context", "project.inspect", "workspace.read", "workspace_read",
                        "workspace.list", "workspace.search"})


@dataclass(frozen=True, slots=True)
class EngineeringEvidenceLimits:
    initial_soft: int
    soft_limit: int
    hard_limit: int


def _json_footprint(value: object) -> tuple[int, int]:
    def nodes(item: object) -> int:
        if isinstance(item, Mapping):
            return 1 + sum(1 + nodes(child) for child in item.values())
        if isinstance(item, list | tuple):
            return 1 + sum(nodes(child) for child in item)
        return 1

    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False,
                         sort_keys=True, separators=(",", ":")).encode("utf-8")
    return nodes(value), len(encoded)


def engineering_evidence_limits(
    payload: Mapping[str, object], *, token_budget: int, used_tokens: int,
    timeout_seconds: float, remaining_seconds: float, max_turns: int, tool_fanout: int,
) -> EngineeringEvidenceLimits:
    """Derive a soft evidence window without raising any execution or JSON budget.

    Completed, hash-bound outcomes and validated rejection receipts are retention
    progress, not extra authority. Pending outcomes require remaining execution
    budget. Every extension is capped by the measured JSON
    metadata-node and complete-envelope-byte headroom, then checked by contracts.
    """
    if (any(type(value) is not int or value < 0 for value in (token_budget, used_tokens))
        or type(max_turns) is not int or max_turns < 1
        or type(tool_fanout) is not int or tool_fanout < 1
        or any(isinstance(value, bool) or not isinstance(value, int | float)
               or not math.isfinite(value) or value < 0
               for value in (timeout_seconds, remaining_seconds))):
        raise ValueError("engineering evidence budget is invalid")
    plain = _mutable_json(cast(JsonValue, payload))
    # Use exactly the contract's unchanged structural/byte checks, including the
    # metadata 4096-node fuse rather than the cumulative Crew ledger allowance.
    _preflight_checkpoint_payload(plain)
    assert isinstance(plain, dict) and isinstance(plain["state"], dict)
    state = plain["state"]
    rows = (*state["model_ledger"], *state["tool_ledger"])
    registry = state["artifact_registry"]
    if not isinstance(registry, dict) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("engineering evidence is invalid")
    completed = sum(
        row.get("status") in ("succeeded", "failed")
        and isinstance(row.get("artifact_id"), str)
        and isinstance(row.get("artifact_sha256"), str)
        and registry.get(row["artifact_id"]) == row["artifact_sha256"]
        for row in rows
    )
    repair_version = state.get(TOOL_CORRECTION_POLICY)
    if TOOL_CORRECTION_POLICY in state and (type(repair_version) is not int or repair_version != 1):
        raise ValueError("engineering tool correction policy is invalid")
    records = validate_rejected_model_rows(state["model_ledger"], run_id=UUID(plain["run_id"]),
        tenant_id=UUID(plain["tenant_id"]), repair_enabled=repair_version == 1)
    # This admits only stopped receipts, never another pending call.
    completed += len(records)
    state_nodes, _ = _json_footprint(state)
    _, envelope_bytes = _json_footprint(plain)
    # A future row and its content-addressed reference use the actual observed
    # record shape. With no observations, use the native prepared model shape.
    samples = rows or ({"status": "running", "request_hash": "0" * 64},)
    footprints = [_json_footprint(row) for row in samples]
    reference_nodes, reference_bytes = _json_footprint({str(UUID(int=0)): "0" * 64})
    unit_nodes = max(item[0] for item in footprints) + reference_nodes - 1
    unit_bytes = max(item[1] for item in footprints) + reference_bytes
    extra = min(max(0, _MAX_JSON_NODES - state_nodes) // unit_nodes,
                max(0, _MAX_JSON_BYTES - envelope_bytes) // unit_bytes)
    hard = len(rows) + extra
    # The same minimum two-token model turn and one-second pacing used by the
    # discussion controller; a response can expose at most tool_fanout calls.
    def turn_capacity(tokens: int, seconds: float) -> int:
        if tokens <= 0 or seconds <= 0:
            return 0
        return min(max_turns, max(1, tokens // 2), max(1, int(seconds)))

    initial_turns = turn_capacity(token_budget, timeout_seconds)
    available_turns = turn_capacity(max(0, token_budget - used_tokens),
                                    min(timeout_seconds, remaining_seconds))
    initial = min(hard, initial_turns * (tool_fanout + 1))
    extension = available_turns * (tool_fanout + 1)
    soft = min(hard, max(initial, completed + extension) if extension else completed)
    if len(rows) > soft:
        raise ValueError("engineering evidence budget is exhausted")
    return EngineeringEvidenceLimits(initial_soft=initial, soft_limit=soft, hard_limit=hard)


def engineering_delivery_required(
    context: TaskContext, allowed_tools: Mapping[str, Sequence[str]],
) -> bool:
    """Planning-only Hybrid discussion has no engineering writer and is unchanged."""
    version = context.routing_decision.get("engineering_delivery_contract_version")
    return (context.mode is TaskMode.DISCUSS and type(version) is int and version == 1
            and any("workspace.write_text" in tools for tools in allowed_tools.values()))


def protected_write_feedback(
    context: TaskContext | None, actor: str, arguments_hash: object, failure: Artifact | None,
) -> Mapping[str, JsonValue] | None:
    """Bind a rejected edit to the writer's actual failed check, never to a model assertion."""
    if context is None or context.mode is not TaskMode.DISCUSS:
        return None
    version = context.routing_decision.get("engineering_action_version")
    if (type(version) is not int or version != 1 or not isinstance(arguments_hash, str)
            or re.fullmatch("[a-f0-9]{64}", arguments_hash) is None
            or failure is None or failure.type != "tool_result" or failure.producer != actor
            or failure.content.get("tool_name") != "project.verify"
            or failure.content_sha256 != failure.recompute_content_sha256()):
        return None
    result = failure.content.get("result")
    if (not isinstance(result, Mapping) or "execution_diagnostic" not in result
            or execution_failure_result(result, tool_name="project.verify") != result
            or generated_history_selected(context) and not generated_failure_current(context, result)
            or python_history_selected(context) and not python_failure_current(context, result)):
        return None
    return {
        "protected_write_rejection": str(failure.id), "status": "failed",
        "run_id": str(context.run_id), "actor": actor, "arguments_sha256": arguments_hash,
        "message": "Write rejected before modification. Preserve the original tests, dependency controls "
                   "and acceptance manifest. Fix the failing check in implementation files under editable_paths "
                   "only. Do not retry the protected write. Run project.verify again before bundling.",
    }


def rejected_edit_for_prefix(
    context: TaskContext | None, row: Mapping[str, JsonValue],
    prefix: Sequence[Mapping[str, JsonValue]], by_id: Mapping[str, Artifact],
) -> Mapping[str, JsonValue] | None:
    """Allow one correction per observed failure. Reads do not reset this boundary."""
    actor = row.get("actor")
    if (row.get("name") != "workspace.write_text" or row.get("replay_safe") is not True
            or not isinstance(actor, str)):
        return None
    for previous in reversed(prefix):
        if previous.get("name") == "project.verify" and previous.get("status") == "failed":
            failure = by_id.get(str(previous.get("artifact_id")))
            if (failure is None or previous.get("actor") != actor
                    or previous.get("artifact_sha256") != failure.content_sha256):
                return None
            return protected_write_feedback(context, actor, row.get("arguments_hash"), failure)
        if (previous.get("status") != "succeeded"
                or previous.get("name") not in ("workspace.read", "workspace.list", "project.inspect")):
            break
    return None


def engineering_delivery_ready(
    *, run_id: UUID, tool_entries: Sequence[Mapping[str, JsonValue]],
    artifacts: Sequence[Artifact], allowed_tools: Mapping[str, Sequence[str]], require_write: bool = True,
    context: TaskContext | None = None,
) -> bool:
    """Inspect only persisted outcomes; no model, filesystem, tool or replay effects.

    AutoGen has no Crew source ids. Trust comes from its native ledger binding,
    artifact hashes, actor/tool authorization, and capability-issued attestation.
    """
    by_id = {str(artifact.id): artifact for artifact in artifacts}
    if len(by_id) != len(artifacts) or not tool_entries:
        return False
    writes: dict[str, tuple[str, str, int]] = {}
    verified: tuple[str, str] | None = None
    verified_result: Mapping[str, JsonValue] = {}
    node = _NodeRepair.from_context(context, original_failure_observed(context)) if context is not None else None
    ready = False
    used: set[str] = set()
    for position, row in enumerate(tool_entries):
        actor, name, args = row.get("actor"), row.get("name"), row.get("arguments_hash")
        status = row.get("status")
        if (type(row.get("position")) is not int or row.get("position") != position
            or not isinstance(actor, str) or not isinstance(name, str)
            or name not in allowed_tools.get(actor, ()) or not isinstance(args, str)
            or re.fullmatch("[a-f0-9]{64}", args) is None
            or row.get("idempotency_key") != hashlib.sha256(
                f"{run_id}:{actor}:{position}:{name}:{args}".encode()).hexdigest()
            or not isinstance(status, str) or status not in {"succeeded", "failed"}):
            return False
        artifact_id = row.get("artifact_id")
        artifact = by_id.get(artifact_id) if isinstance(artifact_id, str) else None
        if (artifact is None or artifact_id in used or artifact.type != "tool_result"
            or artifact.producer != actor or artifact.content.get("tool_name") != name
            or artifact.content.get("arguments_sha256") != args
            or artifact.content_sha256 != row.get("artifact_sha256")
            or artifact.content_sha256 != artifact.recompute_content_sha256()):
            return False
        assert isinstance(artifact_id, str)
        used.add(artifact_id)
        result = artifact.content.get("result")
        if not isinstance(result, Mapping):
            return False
        if "protected_write_rejection" in result:
            if status != "failed" or rejected_edit_for_prefix(context, row, tool_entries[:position], by_id) != result:
                return False
            continue
        if status == "failed":
            if node is not None and node.accept_lock_write_rejection(name, result):
                continue
            if (node is not None and node.cached is not None and result == node.cached.feedback()
                    and (name == "project.verify" or name == "workspace.bundle" and node.readme_pending())):
                continue
            # An observed failed check never becomes proof, but a later real
            # write/check/bundle can supersede it. Uncertain rows never get here.
            if name != "project.verify":
                return False
            verified, ready = None, False
            if node is not None:
                node.cached = None
            continue
        if name == "workspace.write_text":
            metadata = result.get("workspace_files")
            if isinstance(metadata, tuple | list):
                if len(metadata) != 1:
                    return False
                item = _file_metadata(metadata[0])
            else:
                item = _file_metadata(result)
            if item is None:
                return False
            writes[item[0]] = item
            if node is None or node.write(item[0], item[1]):
                verified, ready = None, False
        elif name == "project.verify":
            source = _successful_source(result, context=context)
            if source is not None and not original_contract_binding_matches(context, result, source):
                source = None
            receipt_sha = hashlib.sha256(json.dumps(
                result.get("verification"), default=dict, sort_keys=True,
                separators=(",", ":"), ensure_ascii=True,
            ).encode("ascii")).hexdigest()
            verified = (source, receipt_sha) if source is not None and (writes or not require_write) else None
            verified_result = result
            ready = False
            if node is not None:
                node.cached = (ManagedNodeVerification(actor, cast(str, row["idempotency_key"]), result, dict(node.files))
                               if verified else None)
        elif node is not None and name in {"workspace.read", "workspace_read", "read_context"}:
            node.read(result)
        elif name == "workspace.bundle":
            ready = False
            if (verified is None or (node is not None and node.readme_pending())
                or result.get("verification_source_sha256") != verified[0]
                or generated_history_selected(context) and (
                    context is None or not generated_delivery_matches(context, verified_result, result))
                or not original_contract_binding_matches(context, result, verified[0])
                or result.get("verification_receipt_sha256") != verified[1]
                or result.get("presentation") != "final_attachment"):
                continue
            delivered_id, file = result.get("artifact_id"), result.get("file")
            try:
                if not isinstance(delivered_id, str) or str(UUID(delivered_id)) != delivered_id:
                    continue
            except ValueError:
                continue
            if not isinstance(file, Mapping) or not isinstance(file.get("filename"), str):
                continue
            manifest = result.get("workspace_files")
            if not isinstance(manifest, tuple | list):
                continue
            actual: dict[str, tuple[str, str, int]] = {}
            for value in manifest:
                item = _file_metadata(value)
                if item is None or item[0] in actual:
                    break
                actual[item[0]] = item
            else:
                ready = (bool(writes) or not require_write) and bool(actual) and all(
                    actual.get(path) == item for path, item in writes.items()
                )
        elif name not in _READ_ONLY:
            verified, ready = None, False
            if node is not None:
                node.cached = None
    return ready


_VERIFY_DEFERRED = "managed_node_verification_deferred"
_README_UPDATE = re.compile(
    r"(?:^|[。！？；，,.!?:;\n])\s*(?:请\s*|please\s+)?"
    r"(?:更新|完善|补充|编写|修改|(?:update|revise|edit|write)\s+(?:the\s+)?)\s*[`'\x22]?README\.md\b",
    re.IGNORECASE,
)


def managed_node_verify_deferred(result: object) -> bool:
    return isinstance(result, Mapping) and result.get("kind") == _VERIFY_DEFERRED


def managed_node_lock_write_rejected(result: object) -> bool:
    return managed_node_verify_deferred(result) and isinstance(result, Mapping) and result.get("status") == "write_rejected"


def _managed_node_observation(context: TaskContext, original_failed: bool) -> Mapping[str, JsonValue] | None:
    if not original_failed or python_history_selected(context):
        return None
    preparation = cast(Mapping[str, JsonValue], context.routing_decision["project_input_preparation"])
    observation = cast(Mapping[str, JsonValue], preparation["observation"])
    verification = cast(Mapping[str, JsonValue], observation["verification"])
    runtime = verification.get("runtime")
    return observation if isinstance(runtime, Mapping) and set(runtime) == {"node", "npm"} else None


def managed_node_repair_selected(context: TaskContext) -> bool:
    return _managed_node_observation(context, original_failure_observed(context)) is not None


@dataclass(frozen=True, slots=True)
class ManagedNodeVerification:
    actor: str
    action_key: str
    result: Mapping[str, JsonValue]
    files: Mapping[str, str | None]

    def same_write(self, result: Mapping[str, JsonValue]) -> bool:
        files = result.get("workspace_files")
        item = _file_metadata(files[0]) if isinstance(files, tuple | list) and len(files) == 1 else None
        return item is not None and self.files.get(item[0]) == item[1]

    def feedback(self) -> Mapping[str, JsonValue]:
        receipt = cast(Mapping[str, JsonValue], self.result["verification"])
        return {
            "kind": _VERIFY_DEFERRED, "status": "reused", "execution_performed": False,
            "source_sha256": receipt["source_sha256"],
            "verification_receipt_sha256": hashlib.sha256(json.dumps(
                receipt, default=dict, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
            ).encode("ascii")).hexdigest(),
            "recorded_checks": ("install", "build", "test"),
            "message": ("The unchanged source already passed installation, build and tests. Continue with "
                        "the user's remaining repository work, including requested documentation and ZIP delivery. "
                        "Verify again after a real content change before bundling."),
        }


@dataclass(frozen=True, slots=True)
class ManagedNodeVerificationState:
    feedback: Mapping[str, JsonValue] | None = None
    cached: ManagedNodeVerification | None = None
    readme_pending: bool = False
    lock_write_rejected: bool = False

    def lock_write_feedback(self) -> Mapping[str, JsonValue] | None:
        if self.cached is None or self.readme_pending or self.lock_write_rejected:
            return None
        return {
            **self.cached.feedback(), "status": "write_rejected", "path": "package-lock.json",
            "message": ("package-lock.json is protected. This write did not run. Call workspace.bundle now. "
                        "The verifier supplies the trusted npm-generated lock when the project needs one."),
        }


@dataclass(slots=True)
class _NodeRepair:
    editable: tuple[str, ...]
    files: dict[str, str | None]
    checked: dict[str, str | None]
    failure: Mapping[str, JsonValue] | None
    complete_input: bool
    require_readme_update: bool
    original_readme: str | None
    wrote_readme: bool = False
    cached: ManagedNodeVerification | None = None
    lock_write_rejected: bool = False

    @classmethod
    def from_context(cls, context: TaskContext, original_failed: bool) -> _NodeRepair | None:
        observation = _managed_node_observation(context, original_failed)
        if observation is None:
            return None
        from agent_hub.runtime.crew.adapter import _authorized_original_project_observation

        managed = cast(Mapping[str, JsonValue], context.routing_decision["project_input"])
        editable = tuple(cast(Sequence[str], managed["editable_paths"]))
        artifact = _authorized_original_project_observation(context, context.artifacts)
        preview = cast(Mapping[str, JsonValue], artifact.content["source_context"]) if artifact else {}
        files: dict[str, str | None] = {
            row["path"]: hashlib.sha256(row["content"].encode("utf-8")).hexdigest()
            for row in cast(tuple[Mapping[str, str], ...], preview.get("files", ()))
            if _editable(row["path"], editable)
        }
        return cls(editable, files, dict(files), observation, preview.get("truncated") is False,
                   _editable("README.md", editable) and _README_UPDATE.search(context.request) is not None,
                   files.get("README.md"))

    def read(self, result: Mapping[str, JsonValue]) -> None:
        path, text = result.get("path"), result.get("text")
        if (isinstance(path, str) and _editable(path, self.editable) and path not in self.files
                and result.get("truncated") is False):
            if isinstance(text, str):
                self.files[path] = self.checked[path] = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if path == "README.md":
                    self.original_readme = self.files[path]
            elif result.get("status") == "not_found" and result.get("error_code") == "workspace.file_not_found":
                self.files[path] = self.checked[path] = None

    def write(self, path: str, digest: str) -> bool:
        if not _editable(path, self.editable):
            self.cached = None
            return True
        if self.files.get(path) == digest:
            return False
        if self.complete_input and path not in self.files:
            self.checked[path] = None
        self.files[path] = digest
        self.cached = None
        if path == "README.md":
            self.wrote_readme = True
        return True

    def readme_pending(self) -> bool:
        return self.require_readme_update and (
            not self.wrote_readme or self.files.get("README.md") == self.original_readme
        )

    def accept_lock_write_rejection(self, name: str, result: Mapping[str, JsonValue]) -> bool:
        if name != "workspace.write_text" or not managed_node_lock_write_rejected(result):
            return False
        state = ManagedNodeVerificationState(cached=self.cached, readme_pending=self.readme_pending(),
                                             lock_write_rejected=self.lock_write_rejected)
        if result != state.lock_write_feedback():
            return False
        self.lock_write_rejected = True
        return True

    def feedback(self) -> Mapping[str, JsonValue] | None:
        if self.cached is not None:
            return self.cached.feedback()
        # Reads seed both snapshots. A path known only to the current snapshot
        # has a successful write without a prior fingerprint to compare.
        if self.failure is None or self.files != self.checked:
            return None
        diagnostic = self.failure.get("execution_diagnostic")
        details: dict[str, JsonValue] = {}
        if isinstance(diagnostic, Mapping):
            for stream in ("stdout", "stderr"):
                text = diagnostic.get(stream)
                if isinstance(text, str):
                    details[stream] = text
        verification = self.failure.get("verification_failure", self.failure.get("verification"))
        if isinstance(verification, Mapping) and isinstance(checks := verification.get("checks"), tuple):
            details["checks"] = tuple({"phase": check.get("phase"), "status": check.get("status")}
                                      for check in checks if isinstance(check, Mapping))
        return {
            "kind": _VERIFY_DEFERRED, "execution_performed": False, "status": "deferred",
            "message": ("Use the recorded failure below. Read the relevant editable file if needed and "
                        "change its contents within the allowed paths before calling project.verify again."),
            "recorded_failure": details,
        }


def engineering_progress(
    context: TaskContext, *, tool_entries: Sequence[Mapping[str, JsonValue]],
    artifacts: Sequence[Artifact], allowed_tools: Mapping[str, Sequence[str]],
    completion_proposed: bool = False, recovering: bool = False,
) -> EngineeringProgress:
    return _engineering_progress(context, tool_entries=tool_entries, artifacts=artifacts,
        allowed_tools=allowed_tools, completion_proposed=completion_proposed, recovering=recovering)[0]


def managed_node_verification_state(
    context: TaskContext, *, tool_entries: Sequence[Mapping[str, JsonValue]],
    artifacts: Sequence[Artifact], allowed_tools: Mapping[str, Sequence[str]],
) -> ManagedNodeVerificationState:
    progress, state = _engineering_progress(
        context, tool_entries=tool_entries, artifacts=artifacts, allowed_tools=allowed_tools,
    )
    if progress.uncertain:
        raise ValueError("managed Node verification history is invalid")
    return state


def _engineering_progress(
    context: TaskContext, *, tool_entries: Sequence[Mapping[str, JsonValue]],
    artifacts: Sequence[Artifact], allowed_tools: Mapping[str, Sequence[str]],
    completion_proposed: bool = False, recovering: bool = False,
) -> tuple[EngineeringProgress, ManagedNodeVerificationState]:
    """Interpret scoped native outcomes only. A model's text is never evidence."""
    by_id = {str(item.id): item for item in artifacts}
    inspected = existing = has_writes = seen = current = failed_current = False
    seen = failed_current = original_failure_observed(context)
    node = _NodeRepair.from_context(context, failed_current)
    python = python_history_selected(context)
    known: dict[str, tuple[str, str, int]] = python_initial_files(context) if python else {}
    used: set[str] = set()
    uncertain = len(by_id) != len(artifacts)
    for position, row in enumerate(tool_entries):
        actor, name, args = row.get("actor"), row.get("name"), row.get("arguments_hash")
        artifact_id, status = row.get("artifact_id"), row.get("status")
        artifact = by_id.get(artifact_id) if isinstance(artifact_id, str) else None
        if (type(row.get("position")) is not int or row.get("position") != position
            or not isinstance(actor, str) or not isinstance(name, str)
            or name not in allowed_tools.get(actor, ()) or not isinstance(args, str)
            or re.fullmatch("[a-f0-9]{64}", args) is None
            or row.get("idempotency_key") != hashlib.sha256(
                f"{context.run_id}:{actor}:{position}:{name}:{args}".encode()).hexdigest()
            or status not in ("succeeded", "failed") or artifact is None or artifact_id in used
            or artifact.type != "tool_result" or artifact.producer != actor
            or artifact.content.get("tool_name") != name or artifact.content.get("arguments_sha256") != args
            or artifact.content_sha256 != row.get("artifact_sha256")
            or artifact.content_sha256 != artifact.recompute_content_sha256()):
            uncertain = True
            break
        assert isinstance(artifact_id, str)
        used.add(artifact_id)
        result = artifact.content.get("result")
        if not isinstance(result, Mapping):
            uncertain = True
            break
        if "protected_write_rejection" in result:
            if status != "failed" or rejected_edit_for_prefix(context, row, tool_entries[:position], by_id) != result:
                uncertain = True
                break
            continue
        if status == "failed":
            if node is not None and node.accept_lock_write_rejection(name, result):
                continue
            if managed_node_verify_deferred(result):
                if (node is None or result != node.feedback()
                        or not (name == "project.verify" or name == "workspace.bundle"
                                and node.cached is not None and node.readme_pending())):
                    uncertain = True
                    break
                continue
            if name != "project.verify":
                uncertain = True
                break
            if "generated_draft_rejection" in result:
                if generated_draft_artifact_feedback(artifact, context=context, actor=actor) != result:
                    uncertain = True
                    break
            elif (generated_history_selected(context) and not generated_failure_current(context, result)
                    or python and not python_failure_current(context, result)):
                uncertain = True
                break
            seen, current, failed_current = True, False, True
            if node is not None:
                node.failure, node.checked = result, dict(node.files)
                node.cached = None
            continue
        if name == "project.inspect":
            if is_python_catalog_query_feedback(result):
                continue
            scope = result.get("scope")
            if (type(result.get("schema_version")) is not int or result.get("schema_version") != 1
                or not isinstance(scope, Mapping)
                or scope.get("tenant_id") != str(context.tenant_id)
                or scope.get("run_id") != str(context.run_id)
                or any(not isinstance(context.routing_decision.get(key), str)
                       or scope.get(key) != context.routing_decision.get(key)
                       for key in ("project_id", "workspace_session_id"))):
                uncertain = True
                break
            inspected = True
            existing = False
            observed_package = False
            manifests, operations, issues = result.get("manifests"), result.get("operations"), result.get("issues")
            if isinstance(manifests, tuple | list):
                for manifest in manifests:
                    if isinstance(manifest, Mapping) and manifest.get("status") == "observed":
                        metadata = _file_metadata({"path": manifest.get("path"), "sha256": manifest.get("sha256"),
                                                   "size_bytes": manifest.get("observed_bytes")})
                        if metadata is not None:
                            known.setdefault(metadata[0], metadata)
                            observed_package = observed_package or metadata[0] == "package.json"
                existing = (isinstance(operations, Mapping)
                            and operations.get("build") == operations.get("test") == "declared"
                            and isinstance(issues, tuple | list) and not issues
                            and (observed_package or python_project_inspection_declared(result)))
        elif node is not None and name in {"workspace.read", "workspace_read", "read_context"}:
            node.read(result)
        elif name == "workspace.write_text":
            files = result.get("workspace_files")
            item = _file_metadata(files[0]) if isinstance(files, tuple | list) and len(files) == 1 else _file_metadata(result)
            if item is None:
                uncertain = True
                break
            has_writes = True
            if node is not None:
                if node.write(item[0], item[1]):
                    current = False
            else:
                current = False
                if python_productive_change(context, item, known) if python else known.get(item[0]) != item:
                    failed_current = False
            known[item[0]] = item
        elif name == "project.verify":
            seen = True
            source = _successful_source(result, context=context)
            current = source is not None and original_contract_binding_matches(context, result, source)
            failed_current = not current and not python and not generated_history_selected(context)
            if node is not None:
                node.cached = (ManagedNodeVerification(actor, cast(str, row["idempotency_key"]), result, dict(node.files))
                               if current else None)
                if current:
                    node.failure = None
            if (python or generated_history_selected(context)) and not current:
                uncertain = True
                break
        elif name not in _READ_ONLY | {"workspace.bundle"}:
            current = False
            if node is not None:
                node.cached = None
    bundle = not uncertain and engineering_delivery_ready(
        run_id=context.run_id, tool_entries=tool_entries, artifacts=artifacts,
        allowed_tools=allowed_tools, require_write=not existing, context=context,
    )
    deferred = node.feedback() if node is not None else None
    return EngineeringProgress(
        inspected=inspected, existing_project=existing, has_writes=has_writes,
        verification_seen=seen, verification_current=current,
        verification_failed_current=(deferred is not None and node.cached is None) if node is not None else failed_current,
        bundle_current=bundle, uncertain=uncertain,
        completion_proposed=completion_proposed, recovering=recovering,
    ), (ManagedNodeVerificationState(deferred, node.cached, node.readme_pending(), node.lock_write_rejected)
        if node is not None else ManagedNodeVerificationState())


def engineering_work_progress(
    context: TaskContext, *, tool_entries: Sequence[Mapping[str, JsonValue]],
    artifacts: Sequence[Artifact], allowed_tools: Mapping[str, Sequence[str]],
    include_draft_diagnoses: bool = False,
    include_bootstrap_observations: bool = False,
) -> frozenset[str]:
    """Derive replay-stable budget hints from completed causal prefixes, never authority."""
    by_id = {str(item.id): item for item in artifacts}
    credits: set[str] = set()
    # Trusted baseline bytes suppress no-op writes without earning work credit.
    seen_writes = {item[:2] for item in python_initial_files(context).values()}
    seen_diagnoses: set[str] = set()
    productive_since_diagnosis = False
    managed_node = managed_node_repair_selected(context)
    bootstrap_enabled = include_bootstrap_observations is True
    if bootstrap_enabled and "generated_project_preparation" in context.routing_decision:
        completed_end = next((index for index, row in enumerate(tool_entries)
                              if row.get("status") not in ("succeeded", "failed")), len(tool_entries))
        historical = engineering_progress(context, tool_entries=tool_entries[:completed_end],
            artifacts=artifacts, allowed_tools=allowed_tools)
        # Captured contexts may reconstruct an earlier draft, not start a new bootstrap.
        historical_keys = engineering_work_progress(context, tool_entries=tool_entries[:completed_end],
            artifacts=artifacts, allowed_tools=allowed_tools)
        bootstrap_enabled = not historical.uncertain and any(
            key.startswith("workspace.write_text:") for key in historical_keys)
    for position, row in enumerate(tool_entries):
        if row.get("status") not in ("succeeded", "failed"):
            break
        progress = engineering_progress(
            context, tool_entries=tool_entries[:position + 1], artifacts=artifacts,
            allowed_tools=allowed_tools,
        )
        if progress.uncertain:
            break
        artifact_id = row.get("artifact_id")
        assert isinstance(artifact_id, str)
        artifact = by_id[artifact_id]
        result = artifact.content["result"]
        assert isinstance(result, Mapping)
        name = row.get("name")
        if row.get("status") != "succeeded":
            feedback = (generated_draft_artifact_feedback(artifact, context=context, actor=artifact.producer)
                        if include_draft_diagnoses is True else None)
            if feedback is not None:
                rejection = feedback["generated_draft_rejection"]
                assert isinstance(rejection, Mapping)
                observation = cast(str, rejection["observation_sha256"])
                # Only v1 draft diagnoses earn runway. Dependency observations
                # consume the causal write without creating another budget window.
                if rejection["schema_version"] == 1:
                    if productive_since_diagnosis and observation not in seen_diagnoses:
                        credits.add(f"draft.diagnosis:{observation}")
                    seen_diagnoses.add(observation)
                productive_since_diagnosis = False
            continue
        semantic: object
        if name == "project.inspect":
            manifests = result.get("manifests")
            if isinstance(manifests, tuple | list):
                for manifest in manifests:
                    if isinstance(manifest, Mapping) and manifest.get("status") == "observed":
                        item = _file_metadata({"path": manifest.get("path"), "sha256": manifest.get("sha256"),
                                               "size_bytes": manifest.get("observed_bytes")})
                        if item is not None:
                            seen_writes.add(item[:2])
            if (bootstrap_enabled and not progress.has_writes
                    and not progress.existing_project and not progress.verification_seen
                    and result.get("dependencies_truncated") is False):
                credits.add("bootstrap.project.inspect")
            continue
        if name == "workspace.list":
            files = result.get("workspace_files")
            if (bootstrap_enabled and not progress.has_writes
                    and not progress.existing_project and not progress.verification_seen
                    and "bootstrap.project.inspect" in credits
                    and result.get("truncated") is False and isinstance(files, tuple | list)):
                metadata = [_file_metadata(item) for item in files]
                if (all(item is not None for item in metadata)
                        and len({item[0] for item in metadata if item is not None}) == len(metadata)):
                    credits.add("bootstrap.workspace.list")
            continue
        if name == "workspace.write_text":
            files = result.get("workspace_files")
            item = (_file_metadata(files[0]) if isinstance(files, tuple | list) and len(files) == 1
                    else _file_metadata(result))
            assert item is not None
            if item[:2] in seen_writes:
                continue
            seen_writes.add(item[:2])
            productive_since_diagnosis = True
            semantic = item[:2]
        elif name == "project.verify" and progress.verification_current:
            source = _successful_source(result, context=context)
            if source is None or not original_contract_binding_matches(context, result, source):
                continue
            receipt = result.get("verification")
            assert isinstance(receipt, Mapping)
            # Execution ids, log output and wall time describe attempts, not new work.
            semantic = source if managed_node else (source, {key: receipt[key] for key in (
                "schema_version", "kind", "status", "recipe_sha256",
                "environment_input_sha256", "environment_sha256", "runtime",
                "generated_acceptance_sha256", "test_count",
            ) if key in receipt})
        elif name == "workspace.bundle" and progress.verification_current and progress.bundle_current:
            files = result.get("workspace_files")
            assert isinstance(files, tuple | list)
            metadata = [_file_metadata(item) for item in files]
            assert all(item is not None for item in metadata)
            semantic = (result.get("verification_source_sha256"), sorted(
                item for item in metadata if item is not None))
        else:
            continue
        digest = hashlib.sha256(json.dumps(
            semantic, default=dict, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ).encode("ascii")).hexdigest()
        credits.add(f"{name}:{digest}")
    return frozenset(credits)
