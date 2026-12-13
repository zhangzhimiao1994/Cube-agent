"""A fixed, read-only list after inspection requires no model-generated arguments."""
from collections.abc import Mapping
from uuid import UUID

import pytest

from agent_hub.auth.models import Role
from agent_hub.harness.types import HarnessToolCallRequest, HarnessToolCallResult
from agent_hub.runs.approval_checkpoint import checkpoint_waits_for_approval
from agent_hub.runtime.contracts import RuntimeCheckpoint
from tests.unit.runtime.autogen.test_soft_model_admission import Journey, run_to_write


@pytest.mark.parametrize("enabled", [True, False])
async def test_inventory_keeps_real_tool_boundary_without_extra_model(enabled: bool) -> None:
    case = Journey(soft_seconds=1.0, absolute_seconds=4.0)
    if enabled:
        case.context = case.context.model_copy(update={"routing_decision": {
            **case.context.routing_decision, "engineering_inventory_version": 1,
        }})
    _, checkpoint = await run_to_write(case)
    assert checkpoint is not None
    assert [call.tool_name for call in case.calls] == [
        "project.inspect", "workspace.list", "workspace.write_text",
    ]
    inventory = case.calls[1]
    assert inventory.actor == "implementer" and not inventory.arguments
    rows = checkpoint.state["tool_ledger"]
    assert isinstance(rows, tuple) and isinstance(rows[1], Mapping)
    assert rows[1]["name"] == "workspace.list" and rows[1]["status"] == "succeeded"
    assert rows[1]["artifact_sha256"]
    required = [r.required_tool for r in case.requests if r.required_tool]
    assert required == (["project_inspect", "workspace_write_text"] if enabled else
                        ["project_inspect", "workspace_list", "workspace_write_text"])
    case.runner._validate_checkpoint(checkpoint, case.context)


async def test_inventory_approval_resumes_via_same_gateway_and_cursor() -> None:
    class Paused(Journey):
        first: HarnessToolCallRequest | None = None

        async def invoke(self, tenant_id: UUID, request: HarnessToolCallRequest, *,
                         user_id: UUID | None = None, role: Role | None = None) -> HarnessToolCallResult:
            if request.tool_name == "workspace.list" and self.first is None:
                self.first = request
                return HarnessToolCallResult(
                    call_id=request.call_id, tool_name=request.tool_name, status="failed",
                    failure_reason="capability requires approval", payload={"approval_id": "approval_inventory"},
                )
            return await super().invoke(tenant_id, request, user_id=user_id, role=role)

    case = Paused(soft_seconds=1.0, absolute_seconds=5.0)
    case.context = case.context.model_copy(update={"routing_decision": {
        **case.context.routing_decision, "engineering_inventory_version": 1,
    }})
    pending: RuntimeCheckpoint | None = None
    async for event in case.runner.run(case.context):
        if event.checkpoint and event.checkpoint.state.get("approval_batch"):
            pending = event.checkpoint
    assert pending is not None and case.first is not None
    assert checkpoint_waits_for_approval(pending, "approval_inventory")
    assert not checkpoint_waits_for_approval(pending, "approval_unrelated")
    assert [call.tool_name for call in case.calls] == ["project.inspect"]
    case.context = case.context.model_copy(update={"checkpoint": pending})
    await case.runner.restore_checkpoint(pending)
    _, saved = await run_to_write(case)
    assert saved is not None
    assert case.calls[1].call_id == case.first.call_id
    assert [call.tool_name for call in case.calls] == ["project.inspect", "workspace.list", "workspace.write_text"]
    assert not any(request.required_tool == "workspace_list" for request in case.requests)
