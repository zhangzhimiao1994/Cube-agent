"""Ordinary Discuss can replay a checkpoint only with the original request identity."""

import asyncio
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from dataclasses import replace
from typing import cast
from uuid import UUID, uuid4

import pytest

from agent_hub.auth.models import Role
from agent_hub.harness.types import HarnessToolCallRequest, HarnessToolCallResult
from agent_hub.models.gateway import GatewayCompletion
from agent_hub.models.types import ModelRequest
from agent_hub.runs.approval_checkpoint import checkpoint_waits_for_approval
from agent_hub.runtime.artifacts import ArtifactReference
from agent_hub.runtime.autogen.adapter import (
    AutoGenDiscussionRuntime,
    _DiscussionControl,
    _DiscussionDurability,
)
from agent_hub.runtime.autogen.engineering_delivery import _json_footprint
from agent_hub.runtime.autogen.model_rejection import RejectedModelRecord
from agent_hub.runtime.autogen.termination import DiscussionUsage
from agent_hub.runtime.contracts import (
    Artifact,
    EventKind,
    JsonValue,
    RunEvent,
    RuntimeCheckpoint,
    _mutable_json,
)
from tests.unit.runtime.autogen.test_engineering_actions import action_context, inspection
from tests.unit.runtime.autogen.test_engineering_completion import Capabilities, plan
from tests.unit.runtime.autogen.test_engineering_delivery import append_result
from tests.unit.runtime.autogen.test_native_action_runtime import ScopedModel


@pytest.mark.parametrize(("tool_prefix", "model", "required_tool", "status", "next_tool", "legacy"), (
    pytest.param(0, "shared", "project_inspect", "running", None, False, id="first-inspect-unknown"),
    pytest.param(0, "shared", "project_inspect", "succeeded", "project.inspect", False, id="first-inspect-replay"),
    pytest.param(1, None, None, None, "project.verify", False, id="round-boundary"),
    pytest.param(1, "selector", None, "running", None, False, id="second-round-selector-unknown"),
    pytest.param(1, "shared", "project_verify", "running", None, False, id="second-round-verify-unknown"),
    pytest.param(1, "shared", "project_verify", "succeeded", "project.verify", False, id="second-round-verify-replay"),
    pytest.param(1, "shared", "project_verify", "succeeded", None, True, id="legacy-mid-turn-closes"),
))
async def test_cold_resume_keeps_exact_model_request_identity(
    monkeypatch: pytest.MonkeyPatch,
    tool_prefix: int,
    model: str | None,
    required_tool: str | None,
    status: str | None,
    next_tool: str | None,
    legacy: bool,
) -> None:
    context = action_context()
    context = context.model_copy(update={"routing_decision": {
        **context.routing_decision,
        "engineering_final_report_version": 1,
        "engineering_tool_correction_version": 1,
        "engineering_checkpoint_ack_version": 1,
        "engineering_progress_budget_version": 1,
    }})
    configured = plan()
    engineer = replace(configured.participants[0], allowed_tools=(
        *configured.participants[0].allowed_tools, "project.inspect",
    ))
    configured = replace(configured, participants=(engineer, *configured.participants[1:]))
    original_backend = Capabilities()
    original_backend.results["project.inspect"] = inspection(context)
    original = AutoGenDiscussionRuntime(ScopedModel(), configured, capability_gateway=original_backend)
    request_keys: dict[str, tuple[str, str | None]] = {}
    mismatches: list[tuple[int, str, str, str, str]] = []
    resuming = False
    before_model = _DiscussionDurability.before_model

    async def observe_request(
        self: _DiscussionDurability,
        request: ModelRequest,
        *,
        tool_names: Mapping[str, str] | None = None,
        bounded_no_tool: bool = False,
        report_binding: Mapping[str, JsonValue] | None = None,
        correction_for: int | None = None,
        actor: str | None = None,
    ) -> GatewayCompletion | RejectedModelRecord | None:
        digest = self.request_hash(request, tool_names=tool_names)
        if not resuming:
            request_keys[digest] = request.logical_model, request.required_tool
        elif self._model_cursor < len(self.model_entries):
            row = self.model_entries[self._model_cursor]
            expected = cast(str, row["request_hash"])
            if digest != expected:
                mismatches.append((self._model_cursor, request.logical_model, cast(str, row["status"]),
                                   expected, digest))
        return await before_model(
            self, request, tool_names=tool_names, bounded_no_tool=bounded_no_tool,
            report_binding=report_binding, correction_for=correction_for, actor=actor,
        )

    monkeypatch.setattr(_DiscussionDurability, "before_model", observe_request)
    checkpoint: RuntimeCheckpoint | None = None
    async with aclosing(cast(AsyncGenerator[RunEvent, None], original.run(context))) as stream:
        async with asyncio.timeout(8):
            async for event in stream:
                if checkpoint is not None:
                    break  # Advancing the event stream acknowledges the saved checkpoint.
                saved = event.checkpoint
                if saved is None or saved.state.get("engineering_tool_prefix") != tool_prefix:
                    continue
                tools = cast(tuple[JsonValue, ...], saved.state["tool_ledger"])
                if len(tools) != tool_prefix:
                    continue  # Capture before any tool from the selected model turn starts.
                rows = cast(tuple[Mapping[str, JsonValue], ...], saved.state["model_ledger"])
                if status is None:
                    if rows:
                        continue
                elif (not rows or rows[-1].get("status") != status
                      or request_keys[cast(str, rows[-1]["request_hash"])] != (model, required_tool)):
                    continue
                checkpoint = RuntimeCheckpoint.from_payload(saved.to_payload())
    assert checkpoint is not None
    if status is not None:
        base = checkpoint.state["discussion_turn_base"]
        registry = checkpoint.state["artifact_registry"]
        assert isinstance(base, Mapping) and base["schema_version"] == 1
        assert isinstance(registry, Mapping) and base["artifact_id"] in registry
        if legacy:
            state = dict(checkpoint.state)
            del state["discussion_turn_base"]
            state["artifact_registry"] = {key: value for key, value in registry.items() if key != base["artifact_id"]}
            checkpoint = RuntimeCheckpoint(
                id=checkpoint.id, runtime_type=checkpoint.runtime_type,
                runtime_version=checkpoint.runtime_version, run_id=checkpoint.run_id,
                tenant_id=checkpoint.tenant_id, mode=checkpoint.mode, state=state,
            )

    restored_model, restored_backend = ScopedModel(), Capabilities()
    restored_backend.results["project.inspect"] = inspection(context)
    restored = AutoGenDiscussionRuntime(
        restored_model, configured, capability_gateway=restored_backend,
        artifact_repository=original._repository,
    )
    await restored.restore_checkpoint(checkpoint)
    recovered_context = context.model_copy(update={"checkpoint": checkpoint})
    resuming = True
    terminal_failure: RunEvent | None = None
    async with aclosing(cast(AsyncGenerator[RunEvent, None], restored.run(recovered_context))) as stream:
        async with asyncio.timeout(8):
            async for event in stream:
                if event.kind is EventKind.RUNTIME_FAILED:
                    terminal_failure = event
                    break
                if restored_backend.calls:
                    break

    if status is not None:
        assert not restored_model.requests, "A saved model intent must never dispatch again"
    if status == "running" or legacy:
        assert not restored_backend.calls, "An unknown model result must never dispatch tools"
    assert not mismatches, f"Cold replay changed a saved model request: {mismatches}"
    if legacy:
        assert terminal_failure is not None
    elif status == "running":
        assert terminal_failure is not None and terminal_failure.reason == "model_outcome_uncertain"
    else:
        assert terminal_failure is None
        assert restored_backend.calls == [next_tool]


@pytest.mark.parametrize("saved_status", ["succeeded", "running"])
async def test_approved_verification_can_cold_resume_again_without_replaying_tools(saved_status: str) -> None:
    context = action_context()
    context = context.model_copy(update={"routing_decision": {
        **context.routing_decision,
        "engineering_final_report_version": 1,
        "engineering_tool_correction_version": 1,
        "engineering_checkpoint_ack_version": 1,
        "engineering_progress_budget_version": 1,
    }})
    configured = plan()
    engineer = replace(configured.participants[0], allowed_tools=(
        *configured.participants[0].allowed_tools, "project.inspect",
    ))
    configured = replace(configured, participants=(engineer, *configured.participants[1:]))
    approval_id = "approval_verified_action"

    class ApprovalBackend(Capabilities):
        approved = False
        verify_attempts: list[HarnessToolCallRequest]

        def __init__(self) -> None:
            super().__init__()
            self.verify_attempts = []

        async def invoke(
            self, tenant_id: UUID, request: HarnessToolCallRequest, *,
            user_id: UUID | None = None, role: Role | None = None,
        ) -> HarnessToolCallResult:
            assert (tenant_id, request.run_id, user_id, role) == (
                context.tenant_id, context.run_id, context.actor_id, context.actor_role,
            )
            if request.tool_name == "project.verify":
                self.verify_attempts.append(request)
                if not self.approved:
                    return HarnessToolCallResult(
                        call_id=request.call_id, tool_name=request.tool_name, status="failed",
                        failure_reason="capability requires approval", payload={"approval_id": approval_id},
                    )
            result = await self.execute(
                tenant_id=tenant_id, run_id=request.run_id, actor=request.actor, name=request.tool_name,
                arguments=request.arguments, idempotency_key=request.idempotency_key,
            )
            return HarnessToolCallResult(call_id=request.call_id, tool_name=request.tool_name,
                                         status="succeeded", payload=result)

    backend = ApprovalBackend()
    backend.results["project.inspect"] = inspection(context)
    initial = AutoGenDiscussionRuntime(ScopedModel(), configured, capability_gateway=backend,
                                       harness_tool_gateway=backend)
    async with asyncio.timeout(8):
        first_events = [event async for event in initial.run(context)]
    waiting = RuntimeCheckpoint.from_payload((await initial.save_checkpoint()).to_payload())
    assert checkpoint_waits_for_approval(waiting, approval_id), [event.reason for event in first_events]
    assert backend.calls == ["project.inspect"]

    backend.approved = True
    resumed = AutoGenDiscussionRuntime(ScopedModel(), configured, capability_gateway=backend,
                                       harness_tool_gateway=backend, artifact_repository=initial._repository)
    await resumed.restore_checkpoint(waiting)
    boundary: RuntimeCheckpoint | None = None
    resumed_context = context.model_copy(update={"checkpoint": waiting})
    async with aclosing(cast(AsyncGenerator[RunEvent, None], resumed.run(resumed_context))) as stream:
        async with asyncio.timeout(8):
            async for event in stream:
                if boundary is not None:
                    break  # Advance once to acknowledge the checkpoint selected for the second restore.
                checkpoint = event.checkpoint
                if checkpoint is None or "approval_batch" in checkpoint.state:
                    continue
                tools = cast(tuple[Mapping[str, JsonValue], ...], checkpoint.state["tool_ledger"])
                models = cast(tuple[Mapping[str, JsonValue], ...], checkpoint.state["model_ledger"])
                if (checkpoint.state.get("engineering_tool_prefix") == len(tools) == 2
                        and tools[-1].get("name") == "project.verify" and tools[-1].get("status") == "succeeded"
                        and models and models[-1].get("status") == saved_status):
                    boundary = RuntimeCheckpoint.from_payload(checkpoint.to_payload())
    assert boundary is not None
    assert backend.calls == ["project.inspect", "project.verify"]
    assert len(backend.verify_attempts) == 2
    denied, executed = backend.verify_attempts
    assert (executed.call_id, executed.actor, executed.idempotency_key, executed.arguments) == (
        denied.call_id, denied.actor, denied.idempotency_key, denied.arguments,
    )

    model = ScopedModel()
    restarted = AutoGenDiscussionRuntime(model, configured, capability_gateway=backend,
                                         harness_tool_gateway=backend, artifact_repository=initial._repository)
    await restarted.restore_checkpoint(boundary)
    terminal_failure: RunEvent | None = None
    cold_context = context.model_copy(update={"checkpoint": boundary})
    async with aclosing(cast(AsyncGenerator[RunEvent, None], restarted.run(cold_context))) as stream:
        async with asyncio.timeout(8):
            async for event in stream:
                if event.kind is EventKind.RUNTIME_FAILED:
                    terminal_failure = event
                    break
                if model.requests:
                    break

    assert backend.calls == ["project.inspect", "project.verify"]
    assert len(backend.verify_attempts) == 2
    if saved_status == "running":
        assert not model.requests
        assert terminal_failure is not None and terminal_failure.reason == "model_outcome_uncertain"
    else:
        assert terminal_failure is None, terminal_failure.reason if terminal_failure is not None else None
        assert model.requests and model.requests[0].logical_model != "selector"
    retained = await restarted._hydrate_checkpoint(boundary, context)
    anchor = next(item for item in retained if item.type == "discussion_turn_base")
    waiting_registry = cast(Mapping[str, JsonValue], waiting.state["artifact_registry"])
    assert anchor.source_ids
    assert set(anchor.source_ids) <= {str(item.id) for item in retained if item.type == "text"
                                     and waiting_registry.get(str(item.id)) == item.content_sha256}


@pytest.mark.parametrize("missing_text", [False, True], ids=["intact-transcript", "missing-transcript"])
async def test_cold_selector_can_compact_transcript_at_the_metadata_limit(missing_text: bool) -> None:
    context = action_context()
    context = context.model_copy(update={"token_budget": 4096, "timeout_seconds": 60.0, "routing_decision": {
        **context.routing_decision,
        "engineering_final_report_version": 1,
        "engineering_tool_correction_version": 1,
        "engineering_checkpoint_ack_version": 1,
        "engineering_progress_budget_version": 1,
    }})
    configured = plan()
    engineer = replace(configured.participants[0], allowed_tools=(
        *configured.participants[0].allowed_tools, "project.inspect",
    ))
    reviewer = configured.participants[1]
    configured = replace(configured, participants=(engineer, reviewer, replace(reviewer, id="tester")),
                         max_turns=120, token_budget=4096, wall_time_seconds=60)
    backend = Capabilities()
    initial = AutoGenDiscussionRuntime(ScopedModel(), configured, capability_gateway=backend)
    tools: list[dict[str, JsonValue]] = []
    artifacts: list[Artifact] = []
    append_result(tools, artifacts, "project.inspect", inspection(context))
    for number in range(184):
        append_result(tools, artifacts, "workspace.read", {
            "path": f"src/file{number}.ts", "text": "export {};", "truncated": False,
        })
    for row in tools:
        row["replay_safe"] = False
    texts = tuple(Artifact(id=uuid4(), type="text", producer="engineer", content={"text": f"Prior round {n}"})
                  for n in range(25))
    for item in artifacts:
        await initial._repository.put(context.tenant_id, context.run_id, item)
    text_writes = {item.id: uuid4() for item in texts}
    for item in texts:
        ref = ArtifactReference(item.id, item.content_sha256)
        await initial._repository.reserve_write(context.tenant_id, context.run_id, ref, write_id=text_writes[item.id])
        await initial._repository.put(context.tenant_id, context.run_id, item, write_id=text_writes[item.id])
    usage = DiscussionUsage()
    control = _DiscussionControl.from_legacy_transcript(configured, context, usage, texts)
    assert control.observe("reviewer", "Earlier review") is None
    assert control.observe("tester", "Earlier check") is None
    initial._discussion_control = control
    initial._wall_deadline = asyncio.get_running_loop().time() + context.timeout_seconds
    initial._handoff_context_version = 1

    def checkpoint(model_ledger: tuple[dict[str, JsonValue], ...] = ()) -> RuntimeCheckpoint:
        return initial._checkpoint(context, next_sequence=1, terminal=False, reason=None,
                                   artifacts=(*artifacts, *texts), usage=usage, model_ledger=model_ledger,
                                   tool_ledger=tuple(tools), engineering_tool_prefix=len(tools))

    metadata_headroom = 4096 - _json_footprint(_mutable_json(checkpoint().state))[0]
    for number in range(metadata_headroom):
        assert control.observe("engineer", f"Older settled round {number}") is None
    settled = RuntimeCheckpoint.from_payload(checkpoint().to_payload())
    assert _json_footprint(_mutable_json(settled.state))[0] == 4096
    assert len(cast(Mapping[str, JsonValue], settled.state["artifact_registry"])) == 210
    original_texts = tuple(item for item in await initial._hydrate_checkpoint(settled, context) if item.type == "text")
    assert len(original_texts) == 25
    legacy_intent = checkpoint(({"status": "running", "request_hash": "a" * 64},))
    assert len(cast(Mapping[str, JsonValue], legacy_intent.state["artifact_registry"])) == 207

    model = ScopedModel()
    runtime = AutoGenDiscussionRuntime(model, configured, capability_gateway=backend,
                                       artifact_repository=initial._repository)
    await runtime.restore_checkpoint(settled)
    saved: RuntimeCheckpoint | None = None
    failure: str | None = None
    restored_context = context.model_copy(update={"checkpoint": settled})
    async with aclosing(cast(AsyncGenerator[RunEvent, None], runtime.run(restored_context))) as stream:
        async with asyncio.timeout(8):
            async for event in stream:
                if saved is not None:
                    break  # Acknowledge the selector intent checkpoint before stopping the live stream.
                if event.kind is EventKind.RUNTIME_FAILED:
                    failure = event.reason
                    break
                current = event.checkpoint
                if current is not None and current.state.get("discussion_turn_base") is not None:
                    saved = RuntimeCheckpoint.from_payload(current.to_payload())
    assert saved is not None, failure
    registry = cast(Mapping[str, JsonValue], saved.state["artifact_registry"])
    recovered_artifacts = await runtime._hydrate_checkpoint(saved, context)
    anchor = next(item for item in recovered_artifacts if item.type == "discussion_turn_base")
    assert anchor.source_ids == tuple(str(item.id) for item in original_texts)
    assert anchor.content["transcript_digests"] == tuple(item.content_sha256 for item in original_texts)
    dropped = [item for item in original_texts if str(item.id) not in registry]
    assert dropped
    assert _json_footprint(_mutable_json(saved.state))[0] <= 4096
    if missing_text:
        item = dropped[0]
        assert await initial._repository.abort_write(context.tenant_id, context.run_id,
            ArtifactReference(item.id, item.content_sha256), write_id=text_writes[item.id])

    unused = ScopedModel()
    cold = AutoGenDiscussionRuntime(unused, configured, capability_gateway=backend,
                                    artifact_repository=initial._repository)
    await cold.restore_checkpoint(saved)
    async with asyncio.timeout(8):
        events = [event async for event in cold.run(context.model_copy(update={"checkpoint": saved}))]
    expected = "discussion turn base is invalid" if missing_text else "model_outcome_uncertain"
    assert events[-1].kind is EventKind.RUNTIME_FAILED and events[-1].reason == expected
    assert not unused.requests and not backend.calls
