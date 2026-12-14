"""A frozen check is a tool rejection, not an implementation edit or a lost run."""
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_hub.capabilities.runtime import RuntimeCapabilityError
from agent_hub.harness.types import HarnessToolCallResult
from agent_hub.models.gateway import GatewayCompletion
from agent_hub.models.types import ModelRequest, ToolCall
from agent_hub.runtime.autogen.adapter import AutoGenDiscussionRuntime
from agent_hub.runtime.contracts import EventKind
from tests.unit.runtime.autogen.test_engineering_actions import action_context, inspection
from tests.unit.runtime.autogen.test_engineering_completion import Capabilities, plan
from tests.unit.runtime.autogen.test_native_action_runtime import ScopedModel
from tests.unit.runtime.crew.test_execution_diagnostic_continuation import ProcessBackend


class FrozenChecks(Capabilities):
    def is_replay_safe(self, name: str) -> bool:
        return name == 'workspace.write_text'

    async def execute(self, *, name: str, arguments: Mapping[str, Any], **kwargs: Any) -> Any:
        if name == 'workspace.write_text' and arguments.get('path') != 'main.py':
            self.calls.append('blocked')
            raise RuntimeCapabilityError('original project checks are protected from modification')
        self.calls.append(name)
        if name in ('workspace.write_text', 'project.verify'):
            await self.process.execute(name=name, arguments=arguments)
        return self.results[name]

    process: ProcessBackend


class CorrectingModel(ScopedModel):
    edits = 0
    repeat = False

    async def complete_with_context(self, request: ModelRequest) -> GatewayCompletion:
        answer = await super().complete_with_context(request)
        if request.logical_model != 'selector' and request.required_tool is None and self.edits < 2:
            if self.edits:
                assert any('editable_paths' in str(msg.content) for msg in request.messages)
            self.edits += 1
            reject = self.edits == 1 or self.repeat
            call = ToolCall(id=f'edit_{self.edits}', name='workspace_write_text',
                            arguments={'path': 'checks.py' if reject else 'main.py',
                                       'content': "print('verified')"})
            return replace(answer, response=replace(answer.response, text=None, tool_calls=(call,)))
        return answer


@pytest.mark.parametrize(('repeat', 'approval'), [(False, False), (True, False), (False, True)])
async def test_real_discussion_corrects_without_mutating_checks(
    tmp_path: Path, repeat: bool, approval: bool,
) -> None:
    ctx, configured = action_context(), plan()
    owner, reviewer = configured.participants
    configured = replace(configured, selector_model="selector", max_turns=14, participants=(
        replace(owner, allowed_tools=(*owner.allowed_tools, "project.inspect")), reviewer))
    backend, model = FrozenChecks(), CorrectingModel()
    backend.results['project.inspect'] = inspection(ctx)
    backend.process = ProcessBackend(tmp_path)
    model.repeat = repeat
    runner = AutoGenDiscussionRuntime(model, configured, capability_gateway=backend)
    if approval:
        gate = runner._tool_gateway

        class Pause:
            async def invoke(self, tenant_id: Any, request: Any, **kwargs: Any) -> HarnessToolCallResult:
                if request.tool_name == 'project.verify':
                    return HarnessToolCallResult(call_id=request.call_id, tool_name=request.tool_name,
                        status='failed', failure_reason='capability requires approval',
                        payload={'approval_id': 'approval_check'})
                assert gate is not None
                return await gate.invoke(tenant_id, request, **kwargs)

        runner._tool_gateway = Pause()
        _ = [event async for event in runner.run(ctx)]
        paused = await runner.save_checkpoint()
        assert backend.calls == ['project.inspect']
        model = CorrectingModel()
        runner = AutoGenDiscussionRuntime(model, configured, capability_gateway=backend,
                                          artifact_repository=runner._repository)
        await runner.restore_checkpoint(paused)
        ctx = ctx.model_copy(update={'checkpoint': paused})
    events = [event async for event in runner.run(ctx)]
    if approval:
        assert model.requests, (backend.calls, [(event.kind, event.reason) for event in events[-3:]])
        writer = next(r for r in model.requests if r.logical_model != 'selector')
        assert any('FIXTURE_FAILURE' in str(m.content) and m.role == 'user' for m in writer.messages)
    assert backend.calls[:3] == ['project.inspect', 'project.verify', 'blocked']
    if repeat:
        assert events[-1].kind is EventKind.RUNTIME_FAILED
        assert backend.calls[3:] == ['blocked']
        return
    assert events[-1].kind is EventKind.RUNTIME_COMPLETED, (events[-1].reason, backend.calls)
    assert backend.calls[3:] == ['workspace.write_text', 'project.verify', 'workspace.bundle']
    assert [check.exit_code for check in backend.process.results] == [3, 0]
    assert sum(event.kind is EventKind.TOOL_FAILED for event in events) == 2
    saved = await runner.save_checkpoint()
    unused = ScopedModel()
    resumed = AutoGenDiscussionRuntime(unused, configured, capability_gateway=backend,
                                       artifact_repository=runner._repository)
    await resumed.restore_checkpoint(saved)
    replay = [event async for event in resumed.run(ctx.model_copy(update={'checkpoint': saved}))]
    assert replay[-1].kind is EventKind.RUNTIME_COMPLETED
    assert not unused.requests and len(backend.calls) == 6


@pytest.mark.parametrize("defect", ["none", "stale", "success", "unknown", "other_writer", "binding"])
def test_generated_failure_keeps_one_writer_without_granting_progress(defect: str) -> None:
    from agent_hub.capabilities.execution_diagnostics import ExecutionDiagnostic
    from agent_hub.runtime.autogen.engineering_continuation import writer_can_continue
    from agent_hub.runtime.autogen.engineering_delivery import (
        engineering_progress,
        engineering_work_progress,
        rejected_edit_for_prefix,
    )
    from agent_hub.runtime.contracts import Artifact, JsonValue
    from agent_hub.runtime.execution_failure import execution_failure_result
    from agent_hub.skills.sandbox.base import SkillResult
    from tests.unit.runtime.autogen.test_engineering_delivery import TOOLS, append_result

    ctx = action_context()
    ctx = ctx.model_copy(update={'routing_decision': {**ctx.routing_decision,
        'engineering_writer_continuation_version': 1, 'generated_project_contract_version': 1}})
    rows: list[dict[str, JsonValue]] = []
    artifacts: list[Artifact] = []
    checks: list[JsonValue] = []
    for phase in ('install', 'build', 'test'):
        failed = phase == 'test'
        diagnostic = ExecutionDiagnostic(backend='systemd', result=SkillResult(
            exit_code=int(failed), stdout='', stderr='wrong total' if failed else '', timed_out=False)).to_payload()
        checks.append({'phase': phase, 'status': 'failed' if failed else 'passed',
            'execution_diagnostic': {k: v for k, v in diagnostic.items() if k not in ('stdout', 'stderr')}})
    result = execution_failure_result({'execution_diagnostic': diagnostic, 'verification_failure': {
        'schema_version': 1, 'status': 'failed', 'source_sha256': 'b' * 64, 'checks': checks,
        'runtime': {'node': 'v20.0.0', 'npm': '10.0.0'}}}, tool_name='project.verify')
    assert result is not None
    append_result(rows, artifacts, 'project.verify', result, status='failed')
    row: dict[str, JsonValue] = {'name': 'workspace.write_text', 'arguments_hash': 'c' * 64,
                                 'replay_safe': True, 'actor': 'engineer'}
    rejected = rejected_edit_for_prefix(ctx, row, rows, {str(a.id): a for a in artifacts})
    assert rejected is not None
    if defect == 'stale':
        rejected = {**rejected, 'protected_write_rejection': 'wrong-id'}
    if defect == 'binding':
        rejected = {**rejected, 'run_id': 'another-run'}
    if defect == 'other_writer':
        rejected = {**rejected, 'actor': 'reviewer'}
    append_result(rows, artifacts, 'workspace.write_text', rejected, status={
        'success': 'succeeded', 'unknown': 'running'}.get(defect, 'failed'))
    rows[-1]['replay_safe'] = True
    progress = engineering_progress(ctx, tool_entries=rows, artifacts=artifacts, allowed_tools=TOOLS)
    if defect != 'none':
        assert progress.uncertain
        return
    assert progress.verification_failed_current and not progress.uncertain and not progress.has_writes
    assert writer_can_continue(ctx, 'engineer', rows, artifacts, TOOLS)
    assert not engineering_work_progress(ctx, tool_entries=rows, artifacts=artifacts, allowed_tools=TOOLS)
    assert rejected_edit_for_prefix(ctx, row, rows, {str(a.id): a for a in artifacts}) is None
    from agent_hub.runtime.autogen.project_repair_phase import source_failure_feedback

    repair = ctx.model_copy(update={'routing_decision': {**ctx.routing_decision,
        'engineering_auto_repair_version': 1, 'source': 'self_repair', 'self_repair_accepted': True}})
    source_phase: dict[str, JsonValue] = {'source_tool_count': 2, 'failure_tool_position': 1,
        'failure_artifact_id': rows[1]['artifact_id'], 'failure_artifact_sha256': rows[1]['artifact_sha256']}
    diagnosis = source_failure_feedback(repair, phase=source_phase, tools=rows, artifacts=artifacts, allowed_tools=TOOLS)
    assert diagnosis is not None and diagnosis[0].id == artifacts[0].id
    append_result(rows, artifacts, 'workspace.write_text', {
        'path': 'src/ledger.cjs', 'size_bytes': 22, 'sha256': 'e' * 64})
    assert writer_can_continue(ctx, 'engineer', rows, artifacts, TOOLS)
