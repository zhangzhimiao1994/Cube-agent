"""An unsolicited tool call is never an authorization to perform work."""

import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from agent_hub.models.gateway import (
    GatewayCompletion,
    ModelGateway,
    ScopeIncompletePhase,
    ScopeIncompleteReason,
    _GatewayFailureHistory,
)
from agent_hub.models.registry import ModelRegistry
from agent_hub.models.responses import ResponsesContractError, parse_response
from agent_hub.models.types import ModelCapability, ModelRequest
from agent_hub.runtime.artifacts import InMemoryArtifactRepository
from agent_hub.runtime.contracts import EventKind
from agent_hub.runtime.crew.adapter import (
    CrewDispatchRuntime,
    _agent_response_schema,
    _dispatch_list_text,
    _project_scale_rejected_structured_completion,
)
from agent_hub.runtime.role_planner import _DISPATCH_SCHEMA
from tests.contracts.test_responses_client import message, request, response, setup_client
from tests.unit.models.test_gateway import CapacityStub, SecretStub, deployment, lease
from tests.unit.runtime.crew.test_adapter_failure_reason import RecordingHarnessToolGateway
from tests.unit.runtime.crew.test_incremental_role_handoff_contract import completion
from tests.unit.runtime.crew.test_invalid_tool_correction import InvalidToolGateway
from tests.unit.runtime.crew.test_known_incomplete_recovery import collect, plan
from tests.unit.runtime.crew.test_structured_repair_output_budget import mapping
from tests.unit.runtime.crew.test_tool_incomplete_recovery import (
    ToolIncompleteGateway,
    draft_models,
    subject,
)


async def test_tool_free_step_can_correct_once_without_gaining_access() -> None:
    gateway = ToolIncompleteGateway("tool", "success", "final")
    tools = RecordingHarnessToolGateway()
    store = InMemoryArtifactRepository()
    runtime = subject(gateway, plan(), store, tools)
    events = await collect(runtime)
    assert events[-1].kind is EventKind.RUNTIME_COMPLETED
    first, correction, _ = gateway.requests
    assert first.tools == correction.tools == () and correction.required_tool is None
    assert first.logical_model == correction.logical_model and not correction.allow_fallback
    assert first.messages == correction.messages[:-1]
    assert all("fresh-approved" not in str(message.content) for message in correction.messages)
    assert not tools.calls
    checkpoint = await runtime.save_checkpoint()
    rejected, corrected = draft_models(checkpoint)
    assert rejected["failure_reason"] == "step requested a forbidden capability"
    assert corrected["status"] == "succeeded"
    replay = ToolIncompleteGateway()
    restored = subject(replay, plan(), store, tools)
    await restored.restore_checkpoint(checkpoint)
    await collect(restored, checkpoint=checkpoint)
    assert not replay.requests and not tools.calls


async def test_role_strings_are_preserved_as_single_items_without_a_second_model_call() -> None:
    raw = {"status": "blocked", "summary": "Need review", "evidence": "line one, line two",
           "risks": "untested", "artifacts": [], "verification": "not run"}

    class ScalarGateway(ToolIncompleteGateway):
        async def complete_with_context(self, request: ModelRequest) -> GatewayCompletion:
            result = await super().complete_with_context(request)
            if len(self.requests) == 1:
                return replace(result, response=replace(result.response, text=json.dumps(raw)))
            return result

    base = plan()
    writer = base.agents[0].model_copy(update={"output_schema": dict(_DISPATCH_SCHEMA)})
    dispatch = base.model_copy(update={"agents": (writer, *base.agents[1:])})
    gateway = ScalarGateway("success", "final")
    tools = RecordingHarnessToolGateway()
    runtime = subject(gateway, dispatch, InMemoryArtifactRepository(), tools)
    events = await collect(runtime)
    assert events[-1].kind is EventKind.RUNTIME_COMPLETED
    assert len(gateway.requests) == 2 and not tools.calls
    schema = gateway.requests[0].response_schema
    assert schema is not None
    normalized = _dispatch_list_text(schema, json.dumps(raw), 4096)
    assert normalized and json.loads(normalized) == {
        **raw, "evidence": ["line one, line two"], "risks": ["untested"], "verification": ["not run"],
    }
    checkpoint = await runtime.save_checkpoint()
    assert checkpoint.state["structured_repairs"] == {}


async def test_second_forbidden_call_does_not_create_another_slot() -> None:
    gateway = ToolIncompleteGateway("tool", "tool")
    tools = RecordingHarnessToolGateway()
    runtime = subject(gateway, plan(), InMemoryArtifactRepository(), tools)
    await collect(runtime, fail="structured output invalid")
    assert len(gateway.requests) == 2 and not tools.calls


@pytest.mark.parametrize("change", [
    '"artifacts":[],"extra":true,', '"artifacts":[],"status":"done",', '"artifacts":[],', '"artifacts":{},',
    '"artifacts":[5],', '"artifacts":"",', '',
])
def test_malformed_handoff_cannot_be_repaired_by_wrapping_strings(change: str) -> None:
    writer = plan().agents[0].model_copy(update={"output_schema": dict(_DISPATCH_SCHEMA)})
    schema = _agent_response_schema(writer)
    assert schema is not None
    raw = ('{' + change + '"status":"blocked","summary":"s","risks":"r",'
           '"evidence":"e","verification":"v"}')
    if change == '"artifacts":[],':
        raw = raw.replace('"blocked"', '"fake"')
    assert _dispatch_list_text(schema, raw, 4096) is None


async def test_estimated_usage_does_not_authorize_an_extra_call() -> None:
    class MissingUsage(ToolIncompleteGateway):
        async def complete_with_context(self, request: ModelRequest) -> GatewayCompletion:
            result = await super().complete_with_context(request)
            return replace(result, response=replace(result.response, usage=None))

    gateway = MissingUsage("tool")
    tools = RecordingHarnessToolGateway()
    runtime = subject(gateway, plan(), InMemoryArtifactRepository(), tools)
    await collect(runtime, fail="forbidden capability")
    assert len(gateway.requests) == 1 and not tools.calls


def _unsolicited_call() -> SimpleNamespace:
    return SimpleNamespace(type="function_call", status="completed", call_id="call-private",
                           name="web_search", arguments='{"query":"private argument"}')


async def test_direct_tool_reply_with_prior_transport_is_not_correction_authority() -> None:
    class PriorTransport(ToolIncompleteGateway):
        async def complete_with_context(self, request: ModelRequest) -> GatewayCompletion:
            result = await super().complete_with_context(request)
            history = _GatewayFailureHistory(entered_count=2)
            history.mark_incomplete(ScopeIncompletePhase.TRANSPORT, ScopeIncompleteReason.REJECTED_OUTPUT)
            return replace(result, scope_diagnostic=history.diagnostic())

    gateway = PriorTransport("tool", "success", "final")
    tools = RecordingHarnessToolGateway()
    runtime = subject(gateway, plan(), InMemoryArtifactRepository(), tools)
    await collect(runtime, fail="forbidden capability|dispatch usage unaccounted")
    assert len(gateway.requests) == 1 and not tools.calls
    assert (await runtime.save_checkpoint()).state["structured_repairs"] == {}


@pytest.mark.parametrize("phase", ["rejected", "prepared", "running", "succeeded"])
async def test_native_response_only_resumes_reserved_handoff(phase: str) -> None:
    client, _, native, chat, _ = setup_client()
    native.side_effect = [response(output=[_unsolicited_call()]),
                          response(output=[message('{"summary":"complete handoff"}')])]
    model = deployment(
        "primary", logical_model="general", provider_model="provider/original",
        request_model="original", structured_output_api="responses",
        api_base="https://provider.example/v1", input_per_million_usd=Decimal(1),
        output_per_million_usd=Decimal(2),
        capabilities=frozenset({ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT}),
    )
    capacity = CapacityStub([lease("primary") for _ in range(3)])
    await capacity.initialize()
    gateway = ModelGateway(ModelRegistry([model]), capacity, SecretStub([]), client)
    store, tools = InMemoryArtifactRepository(), RecordingHarnessToolGateway()
    runtime = subject(gateway, plan(), store, tools)
    events = await collect(runtime)
    assert events[-1].kind is EventKind.RUNTIME_COMPLETED
    assert native.await_count == 2 and chat.await_count == 1 and not tools.calls
    first, correction = (call.kwargs for call in native.await_args_list)
    assert not first.get("tools") and not correction.get("tools")
    assert first["text"] == correction["text"] and "private argument" not in str(correction)
    checkpoint = next(event.checkpoint for event in events if event.checkpoint is not None
                      and event.checkpoint.state["phase"] == "running"
                      and len(draft_models(event.checkpoint)) == (1 if phase == "rejected" else 2)
                      and draft_models(event.checkpoint)[-1]["status"] == phase)
    before = checkpoint.to_payload()
    receipt = mapping(next(iter(mapping(checkpoint.state["rejected_outputs"]).values())))
    assert (receipt["output_status"], receipt["reason"], receipt["usage_status"]) == (
        "completed", "invalid_tool", "known",
    )
    assert "private argument" not in str(before)
    replay = ToolIncompleteGateway(*(("final",) if phase == "succeeded" else ("success", "final")))
    restored = subject(replay, plan(), store, tools)
    await restored.restore_checkpoint(checkpoint)
    failure = {"rejected": "structured output invalid|forbidden capability",
               "running": "outcome requires confirmation"}.get(phase)
    await collect(restored, checkpoint=checkpoint, fail=failure)
    assert not tools.calls
    if failure:
        assert not replay.requests and (await restored.save_checkpoint()).to_payload() == before
    else:
        assert len(replay.requests) == (2 if phase == "prepared" else 1)
        if phase == "prepared":
            assert not replay.requests[0].tools and not replay.requests[0].allow_fallback


@pytest.mark.parametrize("change", ["unknown", "untrusted", "multi_transport", "missing",
                                    "invalid", "model", "fallback"])
async def test_unproven_native_rejection_never_buys_a_correction(change: str) -> None:
    gateway = InvalidToolGateway("invalid_tool")
    gateway.change = change
    tools = RecordingHarnessToolGateway()
    runtime = subject(gateway, plan(), InMemoryArtifactRepository(), tools)
    await collect(runtime, fail="structured output invalid|dispatch usage unaccounted")
    assert len(gateway.requests) == 1 and not tools.calls
    assert (await runtime.save_checkpoint()).state["structured_repairs"] == {}


@pytest.mark.parametrize("change", ["status", "arguments", "mixed", "duplicate", "error"])
def test_ambiguous_function_call_is_never_a_completed_rejection(change: str) -> None:
    call = _unsolicited_call()
    output = [call]
    if change == "status":
        call.status = None
    elif change == "arguments":
        call.arguments = "{"
    elif change == "mixed":
        output.append(message())
    elif change == "duplicate":
        output.append(call)
    else:
        output.append(SimpleNamespace(type="reasoning", error="failed"))
    with pytest.raises(ResponsesContractError) as caught:
        parse_response(response(output=output), request())
    assert caught.value.evidence is not None and caught.value.evidence.status == "unknown"


@pytest.mark.parametrize("shape", ["extended", "missing", "extra", "duplicate", "fenced", "plain", "scalar"])
def test_project_planning_never_promotes_a_structured_blocker_to_done(shape: str) -> None:
    writer = plan().agents[0].model_copy(update={
        "output_schema": {**_DISPATCH_SCHEMA, "interfaces": "string[]", "architecture": "string"},
    })
    schema = _agent_response_schema(writer)
    assert schema is not None
    step = plan().steps[0].model_copy(update={"task": "Project workspace delivery contract: plan"})
    raw = {"status": "blocked", "summary": "Need review", "evidence": "one, two",
           "risks": [], "artifacts": [], "verification": [], "interfaces": "API",
           "architecture": "preserve this"}
    text = json.dumps(raw)
    if shape == "missing":
        text = json.dumps({k: v for k, v in raw.items() if k != "architecture"})
    elif shape == "extra":
        text = json.dumps({**raw, "extra": True})
    elif shape == "duplicate":
        text = '{"status":"done",' + text[1:]
    elif shape == "fenced":
        text = '```json\n{"status":"blocked"}\n```'
    elif shape == "plain":
        text = "Plan the API before implementation."
    elif shape == "scalar":
        text = "null"
    req = request(response_schema=schema)
    rejected = CrewDispatchRuntime._reject_invalid_structured(req, completion(text))
    assert rejected is not None
    result = _project_scale_rejected_structured_completion(step, req, rejected)
    if shape == "extended":
        assert result and json.loads(result.response.text or "") == {
            **raw, "evidence": ["one, two"], "interfaces": ["API"],
        }
    elif shape == "plain":
        assert result and json.loads(result.response.text or "")["summary"] == text
    else:
        assert result is None
