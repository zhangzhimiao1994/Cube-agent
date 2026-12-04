from __future__ import annotations

import io
import json
import tarfile
import threading
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_hub.api.routers.runs import SubmittedRunResponse
from agent_hub.app import create_app
from agent_hub.auth.models import AuthenticatedPrincipal, InvalidCredentials, Role
from agent_hub.domain.runs import ConversationQueueStatus, RunStatus, TaskMode
from agent_hub.files.workspace_import import UploadedSourceZip, WorkspaceBusy, read_owned_upload
from agent_hub.runs.conversation_queue import ConversationQueueConflict, ConversationQueueItem
from agent_hub.runs.conversations import ConversationArchived
from agent_hub.runs.repository import CapabilityApprovalSnapshot, RunNotFound
from agent_hub.runs.service import RunSummary, SubmittedRun, VibeCodingUnavailable


class StubAuthService:
    def __init__(self, principal: AuthenticatedPrincipal) -> None:
        self.principal = principal

    def authenticate_token(self, token: str) -> AuthenticatedPrincipal:
        if token != "valid-token":
            raise InvalidCredentials("bad token")
        return self.principal

    async def validate_principal(self, principal: AuthenticatedPrincipal) -> AuthenticatedPrincipal:
        assert principal == self.principal
        return self.principal


@dataclass(slots=True)
class StubPreviewManager:
    calls: list[tuple[UUID, str, int]] = field(default_factory=list)
    fail: bool = False

    def stop_conversation(self, tenant_id: UUID, conversation_id: str) -> None:
        self.calls.append((tenant_id, conversation_id, threading.get_ident()))
        if self.fail:
            raise RuntimeError("preview stop failed")


@dataclass(slots=True)
class StubSettingsService:
    vibe_coding_enabled: bool = False
    default_execution_backend: str = "systemd"
    audit_events: list[dict[str, object]] = field(default_factory=list)
    download_path: Path | None = None
    download_filename: str = "artifact.zip"
    download_mime_type: str = "application/zip"

    async def get_settings(self) -> object:
        return type(
            "Settings",
            (),
            {
                "vibe_coding_enabled": self.vibe_coding_enabled,
                "default_execution_backend": self.default_execution_backend,
            },
        )()

    async def record_audit_event(
        self,
        *,
        actor: str,
        action: str,
        resource: str,
        details: dict[str, object],
        tenant_id: UUID | None = None,
    ) -> object:
        del tenant_id
        self.audit_events.append({"actor": actor, "action": action, "resource": resource, "details": details})
        return object()

    async def download_run_artifact(
        self, run_id: UUID, artifact_id: UUID, *, tenant_id: UUID | None = None
    ) -> object:
        del run_id, artifact_id
        if tenant_id is None:
            raise KeyError("tenant required")
        self.audit_events.append(
            {
                "actor": "download-service",
                "action": "download_run_artifact",
                "resource": str(tenant_id),
                "details": {},
            }
        )
        if self.download_path is None:
            raise KeyError("download not configured")
        return type(
            "Download",
            (),
            {
                "path": self.download_path,
                "filename": self.download_filename,
                "mime_type": self.download_mime_type,
            },
        )()


@dataclass(slots=True)
class StubRunService:
    submitted: list[
        tuple[
            UUID,
            UUID,
            str,
            TaskMode,
            tuple[str, ...],
            str | None,
            bool,
            str | None,
            str | None,
            tuple[str, ...],
            bool,
        ]
    ]
    enqueue_count: int = 0
    direct_models: list[str | None] | None = None
    allowed_model_selections: list[tuple[str, ...]] = field(default_factory=list)
    queued_submit_options: list[dict[str, object]] = field(default_factory=list)
    vibe_coding_flags: list[bool] | None = None
    actor_roles: list[Role | None] = field(default_factory=list)
    reference_workflow_ids: list[str | None] = field(default_factory=list)
    workspace_contexts: list[dict[str, object]] = field(default_factory=list)
    runtime_timeouts: list[float | None] = field(default_factory=list)
    paused: list[tuple[UUID, UUID]] = field(default_factory=list)
    resumed: list[tuple[UUID, UUID]] = field(default_factory=list)
    cancelled: list[tuple[UUID, UUID]] = field(default_factory=list)
    archived_conversation_ids: set[str] = field(default_factory=set)
    queued_items: list[ConversationQueueItem] = field(default_factory=list)
    conversation_active: bool = True
    summary_status: RunStatus = RunStatus.RUNNING
    summary_decision_token: str | None = None
    summary_clarification_reason: str | None = None
    summary_approval_id: str | None = None
    summary_requested_mode: TaskMode | None = TaskMode.DIRECT
    summary_effective_mode: TaskMode | None = TaskMode.HYBRID
    summary_effective_scale: str | None = "large"
    summary_route_reason: str | None = "project_scale_mode_upgrade"
    summary_mode_source: str | None = "project_scale_assessment"
    summary_execution_quiescent: bool = False
    summary_execution_lease_expires_at: datetime | None = None

    async def submit(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        actor_role: Role | None = None,
        message: str,
        mode: TaskMode,
        agent_ids: tuple[str, ...] = (),
        workflow_id: str | None = None,
        reference_workflow_id: str | None = None,
        allow_workflow_adjustment: bool = False,
        allow_scale_mode_upgrade: bool = True,
        replace_workspace_files: bool = False,
        conversation_id: str | None = None,
        reference_conversation_id: str | None = None,
        attachment_ids: tuple[str, ...] = (),
        direct_model: str | None = None,
        allowed_models: tuple[str, ...] = (),
        vibe_coding: bool = False,
        skip_evolution_proposal: bool = False,
        project_id: str | None = None,
        project_label: str | None = None,
        workspace_session_id: str | None = None,
        sandbox_profile: str | None = None,
        execution_backend: str = "systemd",
        requested_permissions: tuple[str, ...] = (),
        runtime_timeout_seconds: float | None = None,
        idempotency_key: str | None = None,
        authenticated_input: object | None = None,
    ) -> SubmittedRun:
        del idempotency_key
        del allow_scale_mode_upgrade
        del replace_workspace_files
        if conversation_id in self.archived_conversation_ids:
            raise ConversationArchived("archived conversation cannot accept new runs")
        if vibe_coding and "no capable harness" in message:
            raise VibeCodingUnavailable(
                "Vibe Coding requires a harness-capable model deployment with text, "
                "tool calling, reasoning, parallel tool calls, sandbox, and long-running "
                "task support."
            )
        self.actor_roles.append(actor_role)
        self.allowed_model_selections.append(allowed_models)
        self.reference_workflow_ids.append(reference_workflow_id)
        if self.direct_models is not None:
            self.direct_models.append(direct_model)
        if self.vibe_coding_flags is not None:
            self.vibe_coding_flags.append(vibe_coding)
        self.runtime_timeouts.append(runtime_timeout_seconds)
        self.workspace_contexts.append(
            {
                "project_id": project_id,
                "project_label": project_label,
                "workspace_session_id": workspace_session_id,
                "sandbox_profile": sandbox_profile,
                "execution_backend": execution_backend,
                "requested_permissions": requested_permissions,
            }
        )
        self.submitted.append(
            (
                tenant_id,
                actor_id,
                message,
                mode,
                agent_ids,
                workflow_id,
                allow_workflow_adjustment,
                conversation_id,
                reference_conversation_id,
                attachment_ids,
                skip_evolution_proposal,
            )
        )
        if not skip_evolution_proposal and "进化 darwin-skill" in message:
            return SubmittedRun(
                id=uuid4(),
                tenant_id=tenant_id,
                status=RunStatus.WAITING_APPROVAL,
                mode=TaskMode.HYBRID,
                decision_token="safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
                version=1,
                clarification_reason="evolution_requires_user_confirmation",
                conversation_id=conversation_id or "conv-test",
                reference_conversation_id=reference_conversation_id,
                project_id=project_id,
                project_label=project_label,
                workspace_session_id=workspace_session_id,
                sandbox_profile=sandbox_profile,
                execution_backend=execution_backend,
                requested_permissions=requested_permissions,
                evolution_proposal={
                    "kind": "skill_optimization",
                    "title": "Skill 进化任务",
                    "objective": message,
                    "mode": "hybrid",
                    "source_skill_ids": ["darwin-skill"],
                    "source_conversation_id": conversation_id or "conv-test",
                    "source_run_id": None,
                    "target_artifact_type": "skill",
                    "baseline_agent_id": "main-agent",
                    "candidate_agent_ids": ["worker-agent", "reviewer-agent"],
                    "evaluator_agent_id": "evaluator-agent",
                    "approval_policy": "ask",
                    "iteration_policy": "score_gated",
                    "memory_policy": "summarize_between_rounds",
                    "max_rounds": 5,
                    "min_delta": 2.0,
                    "budget_tokens": 200000,
                    "budget_minutes": 120,
                    "rubric": ["实测表现", "反例覆盖", "人工验收"],
                    "summary": "主 Agent 判断这条消息适合进入进化任务。",
                    "metadata": {
                        "source": "chat_evolution_proposal",
                        "requires_user_confirmation": "true",
                    },
                },
            )
        if not skip_evolution_proposal and "生成一个相关的 skill" in message:
            return SubmittedRun(
                id=uuid4(),
                tenant_id=tenant_id,
                status=RunStatus.WAITING_APPROVAL,
                mode=TaskMode.HYBRID,
                decision_token="safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
                version=1,
                clarification_reason="evolution_requires_user_confirmation",
                conversation_id=conversation_id or "conv-test",
                reference_conversation_id=reference_conversation_id,
                project_id=project_id,
                project_label=project_label,
                workspace_session_id=workspace_session_id,
                sandbox_profile=sandbox_profile,
                execution_backend=execution_backend,
                requested_permissions=requested_permissions,
                evolution_proposal={
                    "kind": "skill_distillation",
                    "title": "Skill 创建任务",
                    "objective": message,
                    "mode": "hybrid",
                    "source_skill_ids": [],
                    "source_conversation_id": conversation_id or "conv-test",
                    "source_run_id": None,
                    "target_artifact_type": "skill",
                    "baseline_agent_id": "main-agent",
                    "candidate_agent_ids": ["worker-agent", "reviewer-agent"],
                    "evaluator_agent_id": "evaluator-agent",
                    "approval_policy": "ask",
                    "iteration_policy": "score_gated",
                    "memory_policy": "summarize_between_rounds",
                    "max_rounds": 5,
                    "min_delta": 2.0,
                    "budget_tokens": 200000,
                    "budget_minutes": 120,
                    "rubric": ["实测表现", "反例覆盖", "人工验收"],
                    "summary": "主 Agent 判断这条消息是在创建可沉淀的 Skill：先收敛目标和输入资料，再生成 SKILL.md、references/scripts/assets，并用真实任务验收。",
                    "metadata": {
                        "source": "chat_evolution_proposal",
                        "requires_user_confirmation": "true",
                    },
                },
            )
        if "OpenClaw" in message and "execute date" in message:
            return SubmittedRun(
                id=uuid4(),
                tenant_id=tenant_id,
                status=RunStatus.WAITING_APPROVAL,
                mode=TaskMode.DISPATCH,
                decision_token="safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
                version=1,
                clarification_reason="openclaw_requires_user_confirmation",
                conversation_id=conversation_id or "conv-test",
                reference_conversation_id=reference_conversation_id,
                project_id=project_id,
                project_label=project_label,
                workspace_session_id=workspace_session_id,
                sandbox_profile=sandbox_profile,
                execution_backend=execution_backend,
                requested_permissions=requested_permissions,
                openclaw_proposal={
                    "kind": "server_command",
                    "platform": "linux",
                    "target_type": "server",
                    "target": "linux-server",
                    "operation_text": message,
                    "source_conversation_id": conversation_id or "conv-test",
                    "summary": "User confirmation is required before creating an OpenClaw operation.",
                    "metadata": {
                        "source": "chat_openclaw_proposal",
                        "requires_user_confirmation": "true",
                    },
                },
            )
        status = RunStatus.WAITING_USER_MODE if mode is TaskMode.AUTO else RunStatus.QUEUED
        if status is RunStatus.QUEUED:
            self.enqueue_count += 1
        return SubmittedRun(
            id=uuid4(),
            tenant_id=tenant_id,
            status=status,
            mode=None if status is RunStatus.WAITING_USER_MODE else mode,
            decision_token="safe-decision-token-abcdefghijklmnopqrstuvwxyz1234"
            if status is RunStatus.WAITING_USER_MODE
            else None,
            version=1,
            clarification_reason="routing_requires_user_choice"
            if status is RunStatus.WAITING_USER_MODE
            else None,
            conversation_id=conversation_id or "conv-test",
            reference_conversation_id=reference_conversation_id,
            project_id=project_id,
            project_label=project_label,
            workspace_session_id=workspace_session_id,
            sandbox_profile=sandbox_profile,
            execution_backend=execution_backend,
            requested_permissions=requested_permissions,
        )

    async def choose_mode(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        mode: TaskMode,
        decision_token: str,
        version: int,
        operator_note: str | None = None,
    ) -> SubmittedRun:
        del actor_id, decision_token, version, operator_note
        return SubmittedRun(
            id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.QUEUED,
            mode=mode,
            decision_token=None,
            version=2,
            clarification_reason=None,
        )

    async def approve_temporary_agent(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        decision_token: str,
        version: int,
    ) -> SubmittedRun:
        del actor_id, decision_token, version
        return SubmittedRun(
            id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.QUEUED,
            mode=TaskMode.DISPATCH,
            decision_token=None,
            version=2,
            clarification_reason=None,
            temporary_agent_proposal=None,
        )

    async def revise_temporary_agent(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        decision_token: str,
        version: int,
        feedback: str,
    ) -> SubmittedRun:
        del actor_id, decision_token, version, feedback
        return SubmittedRun(
            id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.QUEUED,
            mode=TaskMode.DISPATCH,
            decision_token=None,
            version=2,
            clarification_reason=None,
            temporary_agent_proposal=None,
        )

    async def accept_self_repair(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        decision_token: str,
        version: int,
    ) -> SubmittedRun:
        del actor_id, decision_token, version
        return SubmittedRun(
            id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.QUEUED,
            mode=TaskMode.DISPATCH,
            decision_token=None,
            version=2,
            clarification_reason=None,
            repair_proposal={
                "kind": "self_repair",
                "repair_action": "draft_repair_proposal",
                "failure_kind": "runtime_failure",
                "recovery_strategy": "switch_to_available_model_and_retry",
                "orchestration_recovery_hint": "retry_blocked_contract_chain",
                "automatic_execution": False,
            },
        )

    async def approve_capability(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        approval_id: str,
        version: int,
    ) -> SubmittedRun:
        del actor_id, approval_id, version
        return SubmittedRun(
            id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.QUEUED,
            mode=TaskMode.DISPATCH,
            decision_token=None,
            version=2,
            clarification_reason=None,
        )

    async def reject_capability(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        approval_id: str,
        version: int,
    ) -> SubmittedRun:
        del actor_id, approval_id, version
        return SubmittedRun(
            id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.CANCELLED,
            mode=TaskMode.DISPATCH,
            decision_token=None,
            version=2,
            clarification_reason=None,
        )

    async def get(
        self, tenant_id: UUID, run_id: UUID, *, actor_id: UUID | None = None,
    ) -> RunSummary:
        return RunSummary(
            id=run_id,
            tenant_id=tenant_id,
            status=self.summary_status,
            mode=TaskMode.DISPATCH,
            version=7,
            request="safe request",
            completed_step_ids=("research",),
            artifact_ids=(uuid4(),),
            usage_cost_usd=Decimal("0.00"),
            conversation_id="conv-preview",
            decision_token=self.summary_decision_token,
            clarification_reason=self.summary_clarification_reason,
            approval_id=self.summary_approval_id,
            requested_mode=self.summary_requested_mode,
            effective_mode=self.summary_effective_mode,
            effective_scale=self.summary_effective_scale,
            route_reason=self.summary_route_reason,
            mode_source=self.summary_mode_source,
            execution_quiescent=self.summary_execution_quiescent,
            execution_lease_expires_at=self.summary_execution_lease_expires_at,
        )

    async def events(
        self, tenant_id: UUID, run_id: UUID, *, actor_id: UUID | None = None,
    ) -> tuple[dict[str, object], ...]:
        del tenant_id
        return (
            {"sequence": 1, "run_id": str(run_id), "kind": "step.started", "payload": {"ok": True}},
            {
                "sequence": 2,
                "run_id": str(run_id),
                "kind": "custom.progress",
                "payload": {"provider_model": "openai/gpt-4o-mini"},
            },
        )

    async def pause(self, tenant_id: UUID, run_id: UUID) -> RunSummary:
        self.paused.append((tenant_id, run_id))
        summary = await self.get(tenant_id, run_id)
        return RunSummary(
            id=summary.id,
            tenant_id=summary.tenant_id,
            status=RunStatus.PAUSED,
            mode=summary.mode,
            version=summary.version,
            request=summary.request,
            completed_step_ids=summary.completed_step_ids,
            artifact_ids=summary.artifact_ids,
            usage_cost_usd=summary.usage_cost_usd,
        )

    async def resume(self, tenant_id: UUID, run_id: UUID) -> RunSummary:
        self.resumed.append((tenant_id, run_id))
        summary = await self.get(tenant_id, run_id)
        return RunSummary(
            id=summary.id,
            tenant_id=summary.tenant_id,
            status=RunStatus.QUEUED,
            mode=summary.mode,
            version=summary.version,
            request=summary.request,
            completed_step_ids=summary.completed_step_ids,
            artifact_ids=summary.artifact_ids,
            usage_cost_usd=summary.usage_cost_usd,
        )

    async def cancel(self, tenant_id: UUID, run_id: UUID) -> RunSummary:
        self.cancelled.append((tenant_id, run_id))
        summary = await self.get(tenant_id, run_id)
        return RunSummary(
            id=summary.id,
            tenant_id=summary.tenant_id,
            status=RunStatus.CANCELLED,
            mode=summary.mode,
            version=summary.version,
            request=summary.request,
            completed_step_ids=summary.completed_step_ids,
            artifact_ids=summary.artifact_ids,
            usage_cost_usd=summary.usage_cost_usd,
        )

    async def queue_message(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        actor_role: Role | None,
        conversation_id: str,
        message: str,
        mode: TaskMode,
        attachment_ids: tuple[str, ...] = (),
        reference_conversation_id: str | None = None,
        idempotency_key: str,
        **submit_options: object,
    ) -> ConversationQueueItem:
        self.queued_submit_options.append(
            {"actor_id": actor_id, "actor_role": actor_role, "mode": mode, **submit_options}
        )
        if not self.conversation_active:
            raise ConversationQueueConflict("conversation has no active run")
        now = datetime.now(UTC)
        item = ConversationQueueItem(
            id=uuid4(),
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            predecessor_run_id=uuid4(),
            successor_run_id=uuid4(),
            message=message,
            attachments=tuple({"id": item} for item in attachment_ids),
            references={"reference_conversation_id": reference_conversation_id}
            if reference_conversation_id
            else {},
            position=len(self.queued_items) + 1,
            idempotency_key=idempotency_key,
            status=ConversationQueueStatus.QUEUED,
            version=1,
            failure_detail=None,
            created_at=now,
            updated_at=now,
        )
        self.queued_items.append(item)
        return item

    async def conversation_queue(
        self, tenant_id: UUID, conversation_id: str
    ) -> tuple[ConversationQueueItem, ...]:
        return tuple(
            item
            for item in self.queued_items
            if item.tenant_id == tenant_id and item.conversation_id == conversation_id
        )

    async def conversation_queue_item(
        self, tenant_id: UUID, item_id: UUID
    ) -> ConversationQueueItem:
        return next(
            item
            for item in self.queued_items
            if item.tenant_id == tenant_id and item.id == item_id
        )

    async def queued_authenticated_input(self, tenant_id: UUID, item_id: UUID) -> None:
        return None

    async def edit_queued_message(
        self, tenant_id: UUID, item_id: UUID, *, version: int, message: str,
        authenticated_input: object | None = None,
    ) -> ConversationQueueItem:
        item = self._queue_item(tenant_id, item_id, version)
        updated = self._replace_queue_item(item, message=message, version=item.version + 1)
        return updated

    async def cancel_queued_message(
        self, tenant_id: UUID, item_id: UUID, *, version: int
    ) -> ConversationQueueItem:
        item = self._queue_item(tenant_id, item_id, version)
        return self._replace_queue_item(
            item,
            status=ConversationQueueStatus.CANCELLED,
            version=item.version + 1,
        )

    async def redirect_to_queued_message(
        self, tenant_id: UUID, item_id: UUID, *, version: int
    ) -> ConversationQueueItem:
        item = self._queue_item(tenant_id, item_id, version)
        return self._replace_queue_item(
            item,
            status=ConversationQueueStatus.REDIRECTING,
            version=item.version + 1,
        )

    def _queue_item(self, tenant_id: UUID, item_id: UUID, version: int) -> ConversationQueueItem:
        item = next(
            item
            for item in self.queued_items
            if item.tenant_id == tenant_id and item.id == item_id
        )
        if item.version != version:
            raise ConversationQueueConflict("queue item version is stale")
        return item

    def _replace_queue_item(
        self,
        item: ConversationQueueItem,
        *,
        message: str | None = None,
        status: ConversationQueueStatus | None = None,
        version: int,
    ) -> ConversationQueueItem:
        updated = ConversationQueueItem(
            id=item.id,
            tenant_id=item.tenant_id,
            conversation_id=item.conversation_id,
            predecessor_run_id=item.predecessor_run_id,
            successor_run_id=item.successor_run_id,
            message=item.message if message is None else message,
            attachments=item.attachments,
            references=item.references,
            position=item.position,
            idempotency_key=item.idempotency_key,
            status=item.status if status is None else status,
            version=version,
            failure_detail=item.failure_detail,
            created_at=item.created_at,
            updated_at=datetime.now(UTC),
        )
        self.queued_items[self.queued_items.index(item)] = updated
        return updated


def _client(
    role: Role = Role.OPERATOR,
    *,
    attachment_store_dir: Path | None = None,
    settings_service: StubSettingsService | None = None,
    preview_manager: StubPreviewManager | None = None,
) -> tuple[TestClient, StubRunService, AuthenticatedPrincipal]:
    principal = AuthenticatedPrincipal(uuid4(), uuid4(), role)
    service = StubRunService([])
    app = create_app(
        auth_service=StubAuthService(principal),
        rate_limiter=object(),
        config_service=object(),
        admin_resource_service=settings_service,
        run_service=service,
    )
    if attachment_store_dir is not None:
        app.state.attachment_store_dir = attachment_store_dir
    if preview_manager is not None:
        app.state.preview_manager = preview_manager
    return TestClient(app), service, principal


def bearer() -> dict[str, str]:
    return {"Authorization": "Bearer valid-token"}


@pytest.mark.parametrize("ready", [False, True])
def test_capability_approval_readiness_is_actor_scoped(
    monkeypatch: pytest.MonkeyPatch, ready: bool,
) -> None:
    client, service, principal = _client()
    run_id = uuid4()
    calls: list[tuple[UUID, UUID, UUID]] = []

    async def snapshot(
        self: StubRunService, tenant_id: UUID, requested_run: UUID, *, actor_id: UUID,
    ) -> CapabilityApprovalSnapshot:
        assert self is service
        assert (tenant_id, requested_run, actor_id) == (
            principal.tenant_id, run_id, principal.user_id,
        )
        calls.append((tenant_id, requested_run, actor_id))
        return CapabilityApprovalSnapshot(
            items=(), ready=ready, conversation_approval_available=ready,
            conversation_approval_id="current-approval" if ready else None,
            conversation_approval_version=7 if ready else None,
        )

    monkeypatch.setattr(StubRunService, "capability_approval_snapshot", snapshot, raising=False)
    response = client.get(f"/api/v1/runs/{run_id}/capability-approvals", headers=bearer())
    assert response.status_code == 200
    assert response.json() == {
        "items": [], "ready": ready, "conversation_approval_available": ready,
        "conversation_approval_id": "current-approval" if ready else None,
        "conversation_approval_version": 7 if ready else None,
    }
    assert calls == [(principal.tenant_id, run_id, principal.user_id)]


def test_capability_approval_snapshot_not_found_does_not_expose_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, service, principal = _client()
    run_id = uuid4()
    calls: list[tuple[UUID, UUID, UUID]] = []

    async def snapshot(
        self: StubRunService, tenant_id: UUID, requested_run: UUID, *, actor_id: UUID,
    ) -> CapabilityApprovalSnapshot:
        assert self is service
        assert (tenant_id, requested_run, actor_id) == (
            principal.tenant_id, run_id, principal.user_id,
        )
        calls.append((tenant_id, requested_run, actor_id))
        raise RunNotFound("run was not found")

    monkeypatch.setattr(StubRunService, "capability_approval_snapshot", snapshot, raising=False)
    response = client.get(f"/api/v1/runs/{run_id}/capability-approvals", headers=bearer())

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "run_not_found"
    assert "conversation_approval_id" not in response.json()
    assert calls == [(principal.tenant_id, run_id, principal.user_id)]


def test_conversation_queue_supports_list_edit_redirect_and_cancel() -> None:
    client, service, _ = _client()

    queued = client.post(
        "/api/v1/admin/conversations/conv-queue/queue",
        headers={**bearer(), "Idempotency-Key": "queue-api-1"},
        json={"message": "先执行这个", "mode": "auto"},
    )

    assert queued.status_code == 202
    item = queued.json()
    assert item["message"] == "先执行这个"
    assert item["status"] == "queued"
    listed = client.get("/api/v1/admin/conversations/conv-queue/queue", headers=bearer())
    assert [entry["id"] for entry in listed.json()] == [item["id"]]

    edited = client.patch(
        f"/api/v1/admin/conversation-queue/{item['id']}",
        headers=bearer(),
        json={"version": 1, "message": "修改后的排队信息"},
    )
    assert edited.status_code == 200
    assert edited.json()["message"] == "修改后的排队信息"
    assert edited.json()["version"] == 2

    redirected = client.post(
        f"/api/v1/admin/conversation-queue/{item['id']}/redirect",
        headers=bearer(),
        json={"version": 2},
    )
    assert redirected.status_code == 200
    assert redirected.json()["status"] == "redirecting"

    service.queued_items.clear()
    replacement = client.post(
        "/api/v1/admin/conversations/conv-queue/queue",
        headers={**bearer(), "Idempotency-Key": "queue-api-2"},
        json={"message": "取消我", "mode": "auto"},
    ).json()
    cancelled = client.request(
        "DELETE",
        f"/api/v1/admin/conversation-queue/{replacement['id']}",
        headers=bearer(),
        json={"version": 1},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"


def test_conversation_queue_stops_preview_for_enqueue_and_redirect_only() -> None:
    preview_manager = StubPreviewManager()
    client, _, principal = _client(preview_manager=preview_manager)

    queued = client.post(
        "/api/v1/admin/conversations/conv-preview/queue",
        headers={**bearer(), "Idempotency-Key": "queue-preview-1"},
        json={"message": "排队执行", "mode": "auto"},
    )
    item = queued.json()

    assert queued.status_code == 202
    assert [(tenant_id, conversation_id) for tenant_id, conversation_id, _ in preview_manager.calls] == [
        (principal.tenant_id, "conv-preview")
    ]

    edited = client.patch(
        f"/api/v1/admin/conversation-queue/{item['id']}",
        headers=bearer(),
        json={"version": 1, "message": "编辑后排队执行"},
    )
    assert edited.status_code == 200
    assert len(preview_manager.calls) == 1

    redirected = client.post(
        f"/api/v1/admin/conversation-queue/{item['id']}/redirect",
        headers=bearer(),
        json={"version": 2},
    )
    assert redirected.status_code == 200
    assert [(tenant_id, conversation_id) for tenant_id, conversation_id, _ in preview_manager.calls] == [
        (principal.tenant_id, "conv-preview"),
        (principal.tenant_id, "conv-preview"),
    ]

    replacement = client.post(
        "/api/v1/admin/conversations/conv-preview/queue",
        headers={**bearer(), "Idempotency-Key": "queue-preview-2"},
        json={"message": "稍后取消", "mode": "auto"},
    ).json()
    assert len(preview_manager.calls) == 3
    cancelled = client.request(
        "DELETE",
        f"/api/v1/admin/conversation-queue/{replacement['id']}",
        headers=bearer(),
        json={"version": 1},
    )
    assert cancelled.status_code == 200
    assert len(preview_manager.calls) == 3


def test_conversation_queue_redirect_fails_closed_before_state_mutation() -> None:
    preview_manager = StubPreviewManager()
    client, service, _ = _client(preview_manager=preview_manager)
    item = client.post(
        "/api/v1/admin/conversations/conv-redirect/queue",
        headers={**bearer(), "Idempotency-Key": "queue-preview-fail-1"},
        json={"message": "排队执行", "mode": "auto"},
    ).json()
    preview_manager.fail = True

    response = client.post(
        f"/api/v1/admin/conversation-queue/{item['id']}/redirect",
        headers=bearer(),
        json={"version": 1},
    )

    assert response.status_code == 503
    current = next(entry for entry in service.queued_items if str(entry.id) == item["id"])
    assert current.status is ConversationQueueStatus.QUEUED
    assert current.version == 1


def test_run_submission_fails_closed_when_conversation_preview_cannot_stop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    preview_manager = StubPreviewManager(fail=True)
    client, service, principal = _client(preview_manager=preview_manager)

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={"message": "继续执行", "mode": "hybrid", "conversation_id": "conv-preview"},
    )

    assert response.status_code == 503
    assert service.enqueue_count == 0
    assert [(tenant_id, conversation_id) for tenant_id, conversation_id, _ in preview_manager.calls] == [
        (principal.tenant_id, "conv-preview")
    ]
    assert "failed to stop conversation preview" in caplog.text


def test_run_submission_closes_preview_before_rejection_can_leave_it_exposed() -> None:
    preview_manager = StubPreviewManager()
    client, service, principal = _client(preview_manager=preview_manager)
    service.archived_conversation_ids.add("conv-archived")

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={"message": "继续执行", "mode": "hybrid", "conversation_id": "conv-archived"},
    )

    assert response.status_code == 409
    assert [(tenant_id, conversation_id) for tenant_id, conversation_id, _ in preview_manager.calls] == [
        (principal.tenant_id, "conv-archived")
    ]


def test_mode_selection_and_resume_stop_preview_before_execution_continues() -> None:
    preview_manager = StubPreviewManager()
    client, service, principal = _client(preview_manager=preview_manager)
    created = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={"message": "继续执行", "mode": "auto", "conversation_id": "conv-preview"},
    ).json()
    preview_manager.calls.clear()

    chosen = client.post(
        f"/api/v1/runs/{created['id']}/choose-mode",
        headers=bearer(),
        json={
            "mode": "hybrid",
            "decision_token": created["decision_token"],
            "version": created["version"],
        },
    )
    resumed = client.post(f"/api/v1/runs/{created['id']}/resume", headers=bearer())

    assert chosen.status_code == 202
    assert resumed.status_code == 200
    assert service.resumed == [(principal.tenant_id, UUID(created["id"]))]
    assert [(tenant_id, conversation_id) for tenant_id, conversation_id, _ in preview_manager.calls] == [
        (principal.tenant_id, "conv-preview"),
        (principal.tenant_id, "conv-preview"),
    ]


def test_conversation_queue_reports_when_active_run_finished_before_enqueue() -> None:
    client, service, _ = _client()
    service.conversation_active = False

    response = client.post(
        "/api/v1/admin/conversations/conv-queue/queue",
        headers={**bearer(), "Idempotency-Key": "queue-race"},
        json={"message": "不要丢失", "mode": "auto"},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conversation_not_active"


def test_low_confidence_submission_returns_202_waiting_user_mode_and_does_not_enqueue_runtime() -> (
    None
):
    client, service, principal = _client()

    response = client.post(
        "/api/v1/runs",
        headers={**bearer(), "Idempotency-Key": "request-1"},
        json={"message": "ambiguous task", "mode": "auto"},
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "waiting_user_mode"
    assert body["mode"] is None
    assert body["decision_token"] is not None
    assert service.submitted == [
        (
            principal.tenant_id,
            principal.user_id,
            "ambiguous task",
            TaskMode.AUTO,
            (),
            None,
            False,
            None,
            None,
            (),
            False,
        )
    ]
    assert service.enqueue_count == 0


def test_run_submission_rejects_unsafe_idempotency_key_before_service_call() -> None:
    client, service, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers={**bearer(), "Idempotency-Key": "x" * 91},
        json={"message": "safe task", "mode": "direct"},
    )

    assert response.status_code == 422
    assert service.submitted == []


def test_run_submission_forwards_reference_workflow_as_advisory_context() -> None:
    client, service, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "参考方案继续执行",
            "mode": "direct",
            "reference_workflow_id": "short-video-dispatch",
        },
    )

    assert response.status_code == 202
    assert service.reference_workflow_ids[-1] == "short-video-dispatch"


def test_run_submission_records_user_conversation_audit_event() -> None:
    settings_service = StubSettingsService()
    client, service, principal = _client(settings_service=settings_service)

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "请分析这个产品方案并给出下一步。",
            "mode": "hybrid",
            "agent_ids": ["researcher"],
            "workflow_id": "market-review",
            "conversation_id": "conv-audit-1",
            "reference_conversation_id": "conv-previous",
            "vibe_coding": False,
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert len(settings_service.audit_events) == 1
    event = settings_service.audit_events[0]
    assert event["actor"] == str(principal.user_id)
    assert event["action"] == "run.submit"
    assert event["resource"] == body["id"]
    details = cast(dict[str, object], event["details"])
    assert details["user_id"] == str(principal.user_id)
    assert details["user_role"] == principal.role.value
    assert details["run_id"] == body["id"]
    assert details["conversation_id"] == "conv-audit-1"
    assert details["reference_conversation_id"] == "conv-previous"
    assert details["mode"] == "hybrid"
    assert details["accepted_mode"] == "hybrid"
    assert details["status"] == "queued"
    assert details["agent_ids"] == ["researcher"]
    assert details["workflow_id"] == "market-review"
    assert details["attachment_count"] == 0
    assert details["message_preview"] == "请分析这个产品方案并给出下一步。"
    assert isinstance(details["message_sha256"], str)
    assert service.enqueue_count == 1
    assert service.actor_roles == [principal.role]


def test_run_submission_rejects_archived_conversation_with_conflict() -> None:
    client, service, _ = _client()
    service.archived_conversation_ids.add("conv-archived")

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "继续处理归档会话",
            "mode": "auto",
            "conversation_id": "conv-archived",
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conversation_archived"
    assert service.submitted == []


def test_run_submission_reports_pending_workspace_import(monkeypatch: pytest.MonkeyPatch) -> None:
    client, service, _ = _client()

    async def reject_pending_import(_service: StubRunService, **_options: object) -> None:
        raise WorkspaceBusy("workspace source import is pending")

    monkeypatch.setattr(type(service), "submit", reject_pending_import)
    response = client.post("/api/v1/runs", headers=bearer(), json={"message": "continue"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "workspace_import_pending"


def test_run_recovery_reports_pending_workspace_import(monkeypatch: pytest.MonkeyPatch) -> None:
    client, service, _ = _client()

    async def reject_pending_import(_service: StubRunService, **_options: object) -> None:
        raise WorkspaceBusy("workspace source import is pending")

    monkeypatch.setattr(type(service), "retry_recovery", reject_pending_import, raising=False)
    response = client.post(f"/api/v1/runs/{uuid4()}/retry-recovery", headers=bearer(), json={"version": 1})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "workspace_import_pending"


def test_direct_submission_forwards_selected_model_without_agent_ids() -> None:
    client, service, principal = _client()
    service.direct_models = []

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={"message": "answer directly", "mode": "direct", "direct_model": "coder"},
    )

    assert response.status_code == 202
    assert service.direct_models == ["coder"]
    assert service.submitted == [
        (
            principal.tenant_id,
            principal.user_id,
            "answer directly",
            TaskMode.DIRECT,
            (),
            None,
            False,
            None,
            None,
            (),
            False,
        )
    ]


@pytest.mark.parametrize("mode", ["auto", "direct", "dispatch", "hybrid"])
def test_run_submission_forwards_and_audits_allowed_models(mode: str) -> None:
    settings = StubSettingsService()
    client, service, principal = _client(settings_service=settings)
    service.direct_models = []

    response = client.post(
        "/api/v1/runs",
        headers={**bearer(), "Idempotency-Key": "allowed-model-submit"},
        json={
            "message": "answer directly",
            "mode": mode,
            "direct_model": "deepseek",
            "allowed_models": ["deepseek", "backup_model-2"],
        },
    )

    assert response.status_code == 202
    assert service.allowed_model_selections == [("deepseek", "backup_model-2")]
    assert service.direct_models == ["deepseek"]
    assert service.actor_roles == [principal.role]
    assert service.submitted[0][3].value == mode
    details = cast(dict[str, object], settings.audit_events[-1]["details"])
    assert details["allowed_models"] == ["deepseek", "backup_model-2"]
    assert details["direct_model"] == "deepseek"


@pytest.mark.parametrize(
    "allowed_models",
    [
        ["DeepSeek"],
        [""],
        ["deepseek/chat"],
        [" deepseek"],
        ["deepseek\n"],
        ["a" * 129],
        ["deepseek", "deepseek"],
        [f"model-{i}" for i in range(65)],
        [1],
        None,
    ],
)
def test_run_submission_rejects_invalid_allowed_models(allowed_models: object) -> None:
    client, service, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={"message": "answer directly", "allowed_models": allowed_models},
    )

    assert response.status_code == 422
    assert service.submitted == []


def test_conversation_queue_forwards_allowed_models_and_actor() -> None:
    client, service, principal = _client()

    response = client.post(
        "/api/v1/admin/conversations/conv-models/queue",
        headers={**bearer(), "Idempotency-Key": "allowed-model-queue"},
        json={
            "message": "continue",
            "mode": "hybrid",
            "direct_model": "deepseek",
            "allowed_models": ["deepseek"],
        },
    )

    assert response.status_code == 202
    options = service.queued_submit_options[-1]
    assert options["allowed_models"] == ("deepseek",)
    assert options["direct_model"] == "deepseek"
    assert options["actor_id"] == principal.user_id
    assert options["actor_role"] == principal.role
    assert options["mode"] is TaskMode.HYBRID
    assert service.queued_items[-1].idempotency_key == "allowed-model-queue"
    item = response.json()
    redirected = client.post(
        f"/api/v1/admin/conversation-queue/{item['id']}/redirect",
        headers=bearer(),
        json={"version": item["version"]},
    )
    assert redirected.status_code == 200
    assert redirected.json()["successor_run_id"] == item["successor_run_id"]
    assert len(service.queued_submit_options) == 1


def test_run_submission_forwards_workspace_and_sandbox_context() -> None:
    settings = StubSettingsService()
    client, service, _ = _client(settings_service=settings)

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "请在项目工作区里生成一个 zip 包",
            "mode": "dispatch",
            "conversation_id": "conv-workspace-api",
            "project_id": "Mofang Agent",
            "project_label": "魔方 Agent",
            "workspace_session_id": "Conv Workspace 01",
            "sandbox_profile": "workspace_write",
            "requested_permissions": ["workspace.read", "workspace.write"],
        },
    )

    assert response.status_code == 202
    payload = response.json()
    assert payload["project_id"] == "Mofang Agent"
    assert payload["project_label"] == "魔方 Agent"
    assert payload["workspace_session_id"] == "Conv Workspace 01"
    assert payload["sandbox_profile"] == "workspace_write"
    assert payload["execution_backend"] == "systemd"
    assert payload["requested_permissions"] == ["workspace.read", "workspace.write"]
    assert service.workspace_contexts[-1] == {
        "project_id": "Mofang Agent",
        "project_label": "魔方 Agent",
        "workspace_session_id": "Conv Workspace 01",
        "sandbox_profile": "workspace_write",
        "execution_backend": "systemd",
        "requested_permissions": ("workspace.read", "workspace.write"),
    }
    details = cast(dict[str, object], settings.audit_events[-1]["details"])
    assert details["project_id"] == "Mofang Agent"
    assert details["workspace_session_id"] == "Conv Workspace 01"
    assert details["sandbox_profile"] == "workspace_write"
    assert details["execution_backend"] == "systemd"
    assert details["requested_permissions"] == ["workspace.read", "workspace.write"]


def test_run_submission_persists_selected_execution_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_hub.api.routers.runs.execution_backend_unavailable_reason",
        lambda backend, sandbox_profile=None: None,
    )
    settings = StubSettingsService()
    client, service, _ = _client(settings_service=settings)

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "在容器隔离中运行已安装技能",
            "mode": "dispatch",
            "execution_backend": "docker",
        },
    )

    assert response.status_code == 202
    assert response.json()["execution_backend"] == "docker"
    assert service.workspace_contexts[-1]["execution_backend"] == "docker"
    details = cast(dict[str, object], settings.audit_events[-1]["details"])
    assert details["execution_backend"] == "docker"


def test_run_submission_uses_tenant_default_execution_backend_when_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_hub.api.routers.runs.execution_backend_unavailable_reason",
        lambda backend, sandbox_profile=None: None,
    )
    settings = StubSettingsService(default_execution_backend="docker")
    client, service, _ = _client(settings_service=settings)

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={"message": "使用租户默认执行器", "mode": "dispatch"},
    )

    assert response.status_code == 202
    assert response.json()["execution_backend"] == "docker"
    assert service.workspace_contexts[-1]["execution_backend"] == "docker"


def test_run_submission_rejects_unavailable_execution_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_hub.api.routers.runs.execution_backend_unavailable_reason",
        lambda backend, sandbox_profile=None: (
            "docker_runner_image_not_found" if backend == "docker" else None
        ),
        raising=False,
    )
    client, service, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "尝试在未安装运行镜像的后端执行",
            "mode": "dispatch",
            "execution_backend": "docker",
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "execution_backend_unavailable"
    assert service.workspace_contexts == []


def test_run_submission_rejects_backend_sandbox_profile_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_hub.api.routers.runs.execution_backend_unavailable_reason",
        lambda backend, sandbox_profile=None: (
            "sandbox_profile_not_supported" if sandbox_profile == "none" else None
        ),
    )
    client, service, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "使用不兼容权限配置",
            "mode": "dispatch",
            "execution_backend": "systemd",
            "sandbox_profile": "none",
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["details"]["reason"] == "sandbox_profile_not_supported"
    assert service.workspace_contexts == []


def test_run_submission_forwards_explicit_runtime_timeout() -> None:
    client, service, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "请构建一个项目并完成验收验证",
            "mode": "hybrid",
            "runtime_timeout_seconds": 900,
        },
    )

    assert response.status_code == 202
    assert service.runtime_timeouts[-1] == 900


def test_run_submission_defaults_to_workspace_write_without_network() -> None:
    settings = StubSettingsService()
    client, service, _ = _client(settings_service=settings)

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "请在项目工作区里修改代码",
            "mode": "dispatch",
            "conversation_id": "conv-workspace-default",
        },
    )

    assert response.status_code == 202
    payload = response.json()
    assert payload["sandbox_profile"] == "workspace_write"
    assert payload["requested_permissions"] == ["workspace.read", "workspace.write", "command.run"]
    assert service.workspace_contexts[-1]["sandbox_profile"] == "workspace_write"
    assert service.workspace_contexts[-1]["requested_permissions"] == ("workspace.read", "workspace.write", "command.run")
    details = cast(dict[str, object], settings.audit_events[-1]["details"])
    assert details["sandbox_profile"] == "workspace_write"
    assert details["requested_permissions"] == ["workspace.read", "workspace.write", "command.run"]


def test_run_submission_rejects_permissions_outside_sandbox_profile() -> None:
    client, service, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "只读工作区里尝试写文件",
            "mode": "dispatch",
            "sandbox_profile": "read_only",
            "requested_permissions": ["workspace.write"],
        },
    )

    assert response.status_code == 422
    assert service.submitted == []


def test_run_submission_forwards_skip_evolution_proposal_flag() -> None:
    client, service, principal = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "请进化 darwin-skill，做多轮迭代",
            "mode": "auto",
            "skip_evolution_proposal": True,
        },
    )

    assert response.status_code == 202
    assert response.json()["status"] == "waiting_user_mode"
    assert response.json().get("evolution_proposal") is None
    assert service.submitted == [
        (
            principal.tenant_id,
            principal.user_id,
            "请进化 darwin-skill，做多轮迭代",
            TaskMode.AUTO,
            (),
            None,
            False,
            None,
            None,
            (),
            True,
        )
    ]


def test_vibe_coding_submission_is_rejected_when_system_switch_is_disabled() -> None:
    client, service, _ = _client(settings_service=StubSettingsService(vibe_coding_enabled=False))
    service.vibe_coding_flags = []

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={"message": "review this repo", "mode": "hybrid", "vibe_coding": True},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "vibe_coding_disabled"
    assert service.vibe_coding_flags == []


def test_vibe_coding_submission_is_forwarded_when_system_switch_is_enabled() -> None:
    client, service, principal = _client(settings_service=StubSettingsService(vibe_coding_enabled=True))
    service.vibe_coding_flags = []

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "review this repo",
            "mode": "hybrid",
            "conversation_id": "conv-vibe-coding",
            "vibe_coding": True,
        },
    )

    assert response.status_code == 202
    assert response.json()["conversation_id"] == "conv-vibe-coding"
    assert service.vibe_coding_flags == [True]
    assert service.submitted == [
        (
            principal.tenant_id,
            principal.user_id,
            "review this repo",
            TaskMode.HYBRID,
            (),
            None,
            False,
            "conv-vibe-coding",
            None,
            (),
            False,
        )
    ]


def test_vibe_coding_submission_reports_unavailable_harness_clearly() -> None:
    client, service, _ = _client(settings_service=StubSettingsService(vibe_coding_enabled=True))
    service.vibe_coding_flags = []

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "no capable harness",
            "mode": "hybrid",
            "conversation_id": "conv-vibe-coding",
            "vibe_coding": True,
        },
    )

    assert response.status_code == 409
    payload = response.json()
    assert payload["error"]["code"] == "vibe_coding_unavailable"
    assert "harness-capable model deployment" in payload["error"]["message"]
    assert service.vibe_coding_flags == []


def test_evolution_proposal_is_returned_from_run_submission() -> None:
    client, _, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "请进化 darwin-skill，做多轮迭代",
            "mode": "auto",
            "conversation_id": "conv-evolution-api",
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "waiting_approval"
    assert body["clarification_reason"] == "evolution_requires_user_confirmation"
    assert body["evolution_proposal"]["kind"] == "skill_optimization"
    assert body["evolution_proposal"]["source_skill_ids"] == ["darwin-skill"]
    assert body["evolution_proposal"]["baseline_agent_id"] == "main-agent"
    assert body["evolution_proposal"]["source_conversation_id"] == "conv-evolution-api"


def test_normal_iterative_plan_submission_does_not_return_evolution_proposal() -> None:
    client, _, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "这个 AI 科研项目需要长期迭代，先帮我给出研究方案和资料检索计划",
            "mode": "auto",
            "conversation_id": "conv-normal-plan-api",
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert body["clarification_reason"] != "evolution_requires_user_confirmation"
    assert body["evolution_proposal"] is None


def test_skill_creation_submission_returns_grounded_evolution_proposal() -> None:
    client, _, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "我想进行 AI 方面的科研，给我生成一个相关的 skill，并用真实资料和测试任务验收",
            "mode": "auto",
            "conversation_id": "conv-skill-create-api",
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "waiting_approval"
    assert body["clarification_reason"] == "evolution_requires_user_confirmation"
    assert body["evolution_proposal"]["kind"] == "skill_distillation"
    assert body["evolution_proposal"]["title"] == "Skill 创建任务"
    assert body["evolution_proposal"]["target_artifact_type"] == "skill"
    assert "真实任务验收" in body["evolution_proposal"]["summary"]


def test_openclaw_proposal_is_returned_from_run_submission() -> None:
    client, _, _ = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "Use OpenClaw to execute date on the Linux server after approval.",
            "mode": "auto",
            "conversation_id": "conv-openclaw-api",
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "waiting_approval"
    assert body["clarification_reason"] == "openclaw_requires_user_confirmation"
    assert body["openclaw_proposal"]["kind"] == "server_command"
    assert body["openclaw_proposal"]["platform"] == "linux"
    assert body["openclaw_proposal"]["target_type"] == "server"
    assert body["openclaw_proposal"]["source_conversation_id"] == "conv-openclaw-api"


def test_submission_forwards_selected_workflow_and_agents() -> None:
    client, service, principal = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "make a short video script",
            "mode": "dispatch",
            "workflow_id": "short-video-dispatch",
            "allow_workflow_adjustment": True,
            "conversation_id": "conv-short-video",
            "reference_conversation_id": "conv-previous",
            "agent_ids": ["director", "copywriter", "editor"],
        },
    )

    assert response.status_code == 202
    assert response.json()["conversation_id"] == "conv-short-video"
    assert response.json()["reference_conversation_id"] == "conv-previous"
    assert service.submitted == [
        (
            principal.tenant_id,
            principal.user_id,
            "make a short video script",
            TaskMode.DISPATCH,
            ("director", "copywriter", "editor"),
            "short-video-dispatch",
            True,
            "conv-short-video",
            "conv-previous",
            (),
            False,
        )
    ]


def test_attachment_upload_stores_image_without_exposing_server_path(tmp_path: Path) -> None:
    client, _, _ = _client(attachment_store_dir=tmp_path)

    response = client.post(
        "/api/v1/runs/attachments/upload",
        headers={
            **bearer(),
            "X-Agent-Hub-Filename": "screen.png",
            "Content-Type": "image/png",
        },
        content=b"\x89PNG\r\n\x1a\nimage-bytes",
    )

    assert response.status_code == 200
    body = response.json()
    assert body["filename"] == "screen.png"
    assert body["kind"] == "image"
    assert body["content_type"] == "image/png"
    assert body["size_bytes"] == len(b"\x89PNG\r\n\x1a\nimage-bytes")
    assert body["sha256"]
    assert "path" not in body
    assert list(tmp_path.rglob("*.bin"))


def test_attachment_upload_decodes_percent_encoded_filename_header(tmp_path: Path) -> None:
    client, _, _ = _client(attachment_store_dir=tmp_path)
    filename = "截图 方案.png"

    response = client.post(
        "/api/v1/runs/attachments/upload",
        headers={
            **bearer(),
            "X-Agent-Hub-Filename": quote(filename, safe=""),
            "X-Agent-Hub-Filename-Encoding": "percent",
            "Content-Type": "image/png",
        },
        content=b"image-bytes",
    )

    assert response.status_code == 200
    assert response.json()["filename"] == filename
    assert response.json()["kind"] == "image"


def test_conversation_zip_upload_records_authenticated_scope(tmp_path: Path) -> None:
    client, _, principal = _client(attachment_store_dir=tmp_path)
    conversation_id = "conv-import"

    async def find(tenant_id: UUID, requested_id: str) -> object:
        assert (tenant_id, requested_id) == (principal.tenant_id, conversation_id)
        return SimpleNamespace(conversation_id=conversation_id, archived_at=None)

    assert isinstance(client.app, FastAPI)
    client.app.state.conversation_repository = SimpleNamespace(find=find)
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("src/main.js", "export const ready = true;\n")

    response = client.post(
        "/api/v1/runs/attachments/upload",
        params={"conversation_id": conversation_id},
        headers={
            **bearer(),
            "X-Agent-Hub-Filename": "source.zip",
            "Content-Type": "application/zip",
        },
        content=archive_buffer.getvalue(),
    )

    assert response.status_code == 200
    attachment_id = response.json()["id"]
    metadata = json.loads(
        (tmp_path / str(principal.tenant_id) / f"{attachment_id}.json").read_text(encoding="utf-8")
    )
    assert metadata["owner_actor_id"] == str(principal.user_id)
    assert metadata["conversation_id"] == conversation_id
    source = UploadedSourceZip(kind="upload", attachment_id=attachment_id, sha256=response.json()["sha256"])
    assert read_owned_upload(
        tmp_path, principal.tenant_id, principal.user_id, source, conversation_id=conversation_id,
    ) == archive_buffer.getvalue()


def test_attachment_upload_extracts_common_archive_manifest_safely(tmp_path: Path) -> None:
    client, _, _ = _client(attachment_store_dir=tmp_path)
    archive_buffer = io.BytesIO()
    with tarfile.open(fileobj=archive_buffer, mode="w:gz") as archive:
        for name, content in {
            "src/main.py": b"print('hello')\n",
            "README.md": b"# demo\n",
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(content))

    response = client.post(
        "/api/v1/runs/attachments/upload",
        headers={
            **bearer(),
            "X-Agent-Hub-Filename": "source-package.tar.gz",
            "Content-Type": "application/gzip",
        },
        content=archive_buffer.getvalue(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["filename"] == "source-package.tar.gz"
    assert body["kind"] == "archive"
    assert body["content_type"] == "application/gzip"
    assert "path" not in body
    manifest_path = next(tmp_path.rglob(f"{body['id']}.manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["archive"]["extracted"] is True
    assert [item["path"] for item in manifest["files"]] == ["src/main.py", "README.md"]
    assert (manifest_path.parent / body["id"] / "src" / "main.py").is_file()


def test_attachment_management_lists_uploaded_metadata(tmp_path: Path) -> None:
    client, _, _ = _client(attachment_store_dir=tmp_path)

    uploaded = client.post(
        "/api/v1/runs/attachments/upload",
        headers={
            **bearer(),
            "X-Agent-Hub-Filename": "notes.txt",
            "Content-Type": "text/plain",
        },
        content=b"hello",
    )
    listed = client.get("/api/v1/runs/attachments", headers=bearer())

    assert uploaded.status_code == 200
    assert listed.status_code == 200
    assert listed.json()["items"] == [uploaded.json()]


def test_attachment_management_deletes_data_metadata_manifest_and_extract_dir(tmp_path: Path) -> None:
    client, _, _ = _client(attachment_store_dir=tmp_path)
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("src/main.py", "print('hello')\n")

    uploaded = client.post(
        "/api/v1/runs/attachments/upload",
        headers={
            **bearer(),
            "X-Agent-Hub-Filename": "source.zip",
            "Content-Type": "application/zip",
        },
        content=archive_buffer.getvalue(),
    )
    attachment_id = uploaded.json()["id"]
    tenant_dir = next(tmp_path.iterdir())
    assert (tenant_dir / f"{attachment_id}.bin").is_file()
    assert (tenant_dir / f"{attachment_id}.json").is_file()
    assert (tenant_dir / f"{attachment_id}.manifest.json").is_file()
    assert (tenant_dir / attachment_id / "src" / "main.py").is_file()

    deleted = client.delete(f"/api/v1/runs/attachments/{attachment_id}", headers=bearer())
    listed = client.get("/api/v1/runs/attachments", headers=bearer())

    assert deleted.status_code == 200
    assert deleted.json() == {"id": attachment_id, "deleted": True}
    assert listed.json()["items"] == []
    assert not (tenant_dir / f"{attachment_id}.bin").exists()
    assert not (tenant_dir / f"{attachment_id}.json").exists()
    assert not (tenant_dir / f"{attachment_id}.manifest.json").exists()
    assert not (tenant_dir / attachment_id).exists()


def test_attachment_management_bulk_deletes_uploaded_attachments(tmp_path: Path) -> None:
    client, _, _ = _client(attachment_store_dir=tmp_path)
    first = client.post(
        "/api/v1/runs/attachments/upload",
        headers={
            **bearer(),
            "X-Agent-Hub-Filename": "first.txt",
            "Content-Type": "text/plain",
        },
        content=b"first",
    ).json()
    second = client.post(
        "/api/v1/runs/attachments/upload",
        headers={
            **bearer(),
            "X-Agent-Hub-Filename": "second.txt",
            "Content-Type": "text/plain",
        },
        content=b"second",
    ).json()

    deleted = client.post(
        "/api/v1/runs/attachments/bulk-delete",
        headers=bearer(),
        json={"ids": [first["id"], second["id"], "att_deadbeefdeadbeefdeadbeefdeadbeef"]},
    )
    listed = client.get("/api/v1/runs/attachments", headers=bearer())

    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == [first["id"], second["id"]]
    assert deleted.json()["failed"] == [
        {
            "id": "att_deadbeefdeadbeefdeadbeefdeadbeef",
            "code": "attachment_not_found",
            "message": "attachment was not found",
        }
    ]
    assert listed.json()["items"] == []


def test_attachment_management_bulk_delete_accepts_large_selection(tmp_path: Path) -> None:
    client, _, _ = _client(attachment_store_dir=tmp_path)
    ids = [f"att_{index:032x}" for index in range(201)]

    response = client.post(
        "/api/v1/runs/attachments/bulk-delete",
        headers=bearer(),
        json={"ids": ids},
    )

    assert response.status_code == 200
    assert response.json()["deleted"] == []
    assert [item["id"] for item in response.json()["failed"]] == ids
    assert {item["code"] for item in response.json()["failed"]} == {"attachment_not_found"}


def test_submission_forwards_attachment_ids() -> None:
    client, service, principal = _client()

    response = client.post(
        "/api/v1/runs",
        headers=bearer(),
        json={
            "message": "review this code package",
            "mode": "dispatch",
            "attachment_ids": ["att_0123456789abcdef0123456789abcdef"],
        },
    )

    assert response.status_code == 202
    assert service.submitted == [
        (
            principal.tenant_id,
            principal.user_id,
            "review this code package",
            TaskMode.DISPATCH,
            (),
            None,
            False,
            None,
            None,
            ("att_0123456789abcdef0123456789abcdef",),
            False,
        )
    ]


def test_choose_mode_enqueues_waiting_run_safely() -> None:
    client, _, _ = _client()
    run_id = uuid4()

    response = client.post(
        f"/api/v1/runs/{run_id}/choose-mode",
        headers=bearer(),
        json={
            "mode": "dispatch",
            "decision_token": "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
            "version": 1,
        },
    )

    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert response.json()["mode"] == "dispatch"


def test_approve_temporary_agent_queues_confirmed_run_safely() -> None:
    client, _, _ = _client()
    run_id = uuid4()

    response = client.post(
        f"/api/v1/runs/{run_id}/approve-temporary-agent",
        headers=bearer(),
        json={
            "decision_token": "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
            "version": 1,
        },
    )

    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert response.json()["mode"] == "dispatch"


def test_revise_temporary_agent_accepts_user_feedback_and_queues_run() -> None:
    client, _, _ = _client()
    run_id = uuid4()

    response = client.post(
        f"/api/v1/runs/{run_id}/revise-temporary-agent",
        headers=bearer(),
        json={
            "decision_token": "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
            "version": 1,
            "feedback": "不要加工程师，先让产品经理重新拆任务。",
        },
    )

    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert response.json()["mode"] == "dispatch"


def test_accept_self_repair_queues_failed_run_safely() -> None:
    client, _, _ = _client()
    run_id = uuid4()

    response = client.post(
        f"/api/v1/runs/{run_id}/accept-repair",
        headers=bearer(),
        json={
            "decision_token": "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
            "version": 4,
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    assert body["mode"] == "dispatch"
    assert body["repair_proposal"]["kind"] == "self_repair"
    assert body["repair_proposal"]["automatic_execution"] is False
    assert body["repair_proposal"]["recovery_strategy"] == "switch_to_available_model_and_retry"
    assert body["repair_proposal"]["orchestration_recovery_hint"] == "retry_blocked_contract_chain"


def test_approve_capability_queues_waiting_run_safely() -> None:
    client, _, _ = _client()
    run_id = uuid4()

    response = client.post(
        f"/api/v1/runs/{run_id}/approve-capability",
        headers=bearer(),
        json={
            "approval_id": "capability_approval_1",
            "version": 3,
        },
    )

    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert response.json()["mode"] == "dispatch"


def test_capability_approval_does_not_enqueue_when_preview_stop_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, service, _ = _client(preview_manager=StubPreviewManager(fail=True))
    calls: list[object] = []

    async def approve(**kwargs: object) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(type(service), "approve_capability", lambda self, **kwargs: approve(**kwargs))
    response = client.post(
        f"/api/v1/runs/{uuid4()}/approve-capability", headers=bearer(),
        json={"approval_id": "capability_approval_1", "version": 3},
    )
    assert response.status_code == 503
    assert calls == []


def test_reject_capability_cancels_waiting_run_safely() -> None:
    client, _, _ = _client()
    run_id = uuid4()

    response = client.post(
        f"/api/v1/runs/{run_id}/reject-capability",
        headers=bearer(),
        json={
            "approval_id": "capability_approval_1",
            "version": 3,
        },
    )

    assert response.status_code == 202
    assert response.json()["status"] == "cancelled"
    assert response.json()["mode"] == "dispatch"


def test_user_run_download_path_returns_generated_artifact(tmp_path: Path) -> None:
    artifact_path = tmp_path / "hello-world.zip"
    artifact_path.write_bytes(b"zip-bytes")
    settings = StubSettingsService(download_path=artifact_path, download_filename="hello-world.zip")
    client, _, principal = _client(settings_service=settings)
    run_id = uuid4()
    artifact_id = uuid4()

    response = client.get(
        f"/api/v1/runs/{run_id}/artifacts/{artifact_id}/download",
        headers=bearer(),
    )

    assert response.status_code == 200
    assert response.content == b"zip-bytes"
    assert response.headers["content-type"].startswith("application/zip")
    assert "hello-world.zip" in response.headers["content-disposition"]
    assert settings.audit_events[-1]["resource"] == str(principal.tenant_id)


def test_submitted_run_response_includes_safe_self_repair_proposal() -> None:
    run_id = uuid4()
    tenant_id = uuid4()

    response = SubmittedRunResponse.from_submitted(
        SubmittedRun(
            id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.FAILED,
            mode=TaskMode.DISPATCH,
            decision_token="safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
            version=5,
            repair_proposal={
                "kind": "self_repair",
                "title": "受控自修复建议",
                "summary": "运行失败已分类，可在审批后创建一次受控修复重试。",
                "repair_action": "draft_repair_proposal",
                "failure_kind": "runtime_failure",
                "source_run_id": str(run_id),
                "source_event_sequence": 2,
                "attempt": 1,
                "max_attempts": 1,
                "instruction": "只执行一次受控修复。",
                "recovery_strategy": "switch_to_available_model_and_retry",
                "orchestration_recovery_hint": "retry_blocked_contract_chain",
                "error_code": "plugin.adapter_unavailable",
                "suggested_action": "检查插件适配器后重试。",
                "requires_approval": True,
                "replay_safe": False,
                "automatic_execution": False,
                "fingerprint": "a" * 64,
                "command": "cat private-token.txt",
                "stdout": "private output",
            },
        )
    )

    payload = response.model_dump(mode="json")
    assert payload["repair_proposal"]["fingerprint"] == "a" * 64
    assert payload["repair_proposal"]["attempt"] == 1
    assert payload["repair_proposal"]["max_attempts"] == 1
    assert payload["repair_proposal"]["instruction"] == "只执行一次受控修复。"
    assert payload["repair_proposal"]["recovery_strategy"] == "switch_to_available_model_and_retry"
    assert payload["repair_proposal"]["orchestration_recovery_hint"] == "retry_blocked_contract_chain"
    assert payload["repair_proposal"]["error_code"] == "plugin.adapter_unavailable"
    assert payload["repair_proposal"]["suggested_action"] == "检查插件适配器后重试。"
    assert "command" not in payload["repair_proposal"]
    assert "stdout" not in payload["repair_proposal"]
    assert "private-token" not in json.dumps(payload, ensure_ascii=False)
    assert "private output" not in json.dumps(payload, ensure_ascii=False)


def test_submitted_run_response_drops_unknown_self_repair_recovery_metadata() -> None:
    run_id = uuid4()
    tenant_id = uuid4()

    response = SubmittedRunResponse.from_submitted(
        SubmittedRun(
            id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.FAILED,
            mode=TaskMode.DISPATCH,
            decision_token="safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
            version=5,
            repair_proposal={
                "kind": "self_repair",
                "title": "受控自修复建议",
                "summary": "运行失败已分类，可在审批后创建一次受控修复重试。",
                "repair_action": "draft_repair_proposal",
                "failure_kind": "runtime_failure",
                "source_run_id": str(run_id),
                "source_event_sequence": 2,
                "attempt": 1,
                "max_attempts": 1,
                "instruction": "只执行一次受控修复。",
                "recovery_strategy": "secret://model-provider-token",
                "orchestration_recovery_hint": "dump_private_context",
                "requires_approval": True,
                "replay_safe": False,
                "automatic_execution": False,
                "fingerprint": "a" * 64,
            },
        )
    )

    payload = response.model_dump(mode="json")
    assert "recovery_strategy" not in payload["repair_proposal"]
    assert "orchestration_recovery_hint" not in payload["repair_proposal"]
    assert "secret://model-provider-token" not in json.dumps(payload, ensure_ascii=False)
    assert "dump_private_context" not in json.dumps(payload, ensure_ascii=False)


def test_submitted_run_response_bounds_self_repair_proposal_text_fields() -> None:
    run_id = uuid4()
    tenant_id = uuid4()

    response = SubmittedRunResponse.from_submitted(
        SubmittedRun(
            id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.FAILED,
            mode=TaskMode.DISPATCH,
            decision_token="safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
            version=5,
            repair_proposal={
                "kind": "self_repair",
                "title": "x" * 300,
                "summary": "Authorization: Bearer sk-secret " + ("y" * 300),
                "repair_action": "draft_repair_proposal",
                "failure_kind": "dump_private_context",
                "source_run_id": "run-" + ("z" * 200),
                "source_event_sequence": 999999,
                "attempt": 99,
                "max_attempts": 99,
                "instruction": "read secret://model-provider-token " + ("i" * 400),
                "error_code": "secret://model-provider-token",
                "suggested_action": "Authorization: Bearer sk-secret " + ("s" * 300),
                "requires_approval": True,
                "replay_safe": False,
                "automatic_execution": True,
                "fingerprint": "f" * 300,
            },
        )
    )

    proposal = response.model_dump(mode="json")["repair_proposal"]

    assert proposal["failure_kind"] == "runtime_failure"
    assert proposal["attempt"] == 3
    assert proposal["max_attempts"] == 3
    assert proposal["automatic_execution"] is False
    assert "error_code" not in proposal
    assert "[redacted]" in proposal["suggested_action"]
    assert len(proposal["title"]) <= 96
    assert len(proposal["summary"]) <= 160
    assert len(proposal["source_run_id"]) <= 96
    assert len(proposal["instruction"]) <= 240
    assert len(proposal["fingerprint"]) <= 96
    assert "sk-secret" not in json.dumps(proposal, ensure_ascii=False)
    assert "secret://model-provider-token" not in json.dumps(proposal, ensure_ascii=False)
    assert "dump_private_context" not in json.dumps(proposal, ensure_ascii=False)


def test_viewer_can_read_but_cannot_create_or_control_runs() -> None:
    client, _, _ = _client(Role.VIEWER)
    run_id = uuid4()

    create = client.post(
        "/api/v1/runs", headers=bearer(), json={"message": "safe task", "mode": "direct"}
    )
    read = client.get(f"/api/v1/runs/{run_id}", headers=bearer())
    cancel = client.post(f"/api/v1/runs/{run_id}/cancel", headers=bearer())

    assert create.status_code == 403
    assert read.status_code == 200
    assert read.json()["version"] == 7
    assert cancel.status_code == 403


def test_repeated_resume_run_returns_queued_state() -> None:
    client, service, principal = _client()
    run_id = uuid4()

    first = client.post(f"/api/v1/runs/{run_id}/resume", headers=bearer())
    second = client.post(f"/api/v1/runs/{run_id}/resume", headers=bearer())

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["status"] == "queued"
    assert second.json()["status"] == "queued"
    assert service.resumed == [(principal.tenant_id, run_id), (principal.tenant_id, run_id)]


def test_repeated_pause_run_returns_paused_state() -> None:
    client, service, principal = _client()
    run_id = uuid4()

    first = client.post(f"/api/v1/runs/{run_id}/pause", headers=bearer())
    second = client.post(f"/api/v1/runs/{run_id}/pause", headers=bearer())

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["status"] == "paused"
    assert second.json()["status"] == "paused"
    assert service.paused == [(principal.tenant_id, run_id), (principal.tenant_id, run_id)]


def test_repeated_cancel_run_returns_cancelled_state() -> None:
    client, service, principal = _client()
    run_id = uuid4()

    first = client.post(f"/api/v1/runs/{run_id}/cancel", headers=bearer())
    second = client.post(f"/api/v1/runs/{run_id}/cancel", headers=bearer())

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["status"] == "cancelled"
    assert second.json()["status"] == "cancelled"
    assert service.cancelled == [(principal.tenant_id, run_id), (principal.tenant_id, run_id)]


def test_run_details_include_version_for_capability_approval() -> None:
    client, _, _ = _client()
    run_id = uuid4()

    summary = client.get(f"/api/v1/runs/{run_id}", headers=bearer())
    details = client.get(f"/api/v1/runs/{run_id}/details", headers=bearer())

    assert summary.status_code == 200
    assert details.status_code == 200
    assert summary.json()["version"] == 7
    assert details.json()["version"] == 7


def test_run_details_expose_execution_quiescence_without_worker_identity() -> None:
    client, service, _ = _client()
    run_id = uuid4()
    service.summary_status = RunStatus.CANCELLED
    service.summary_execution_quiescent = False
    service.summary_execution_lease_expires_at = datetime(
        2026, 10, 2, 12, 0, tzinfo=UTC
    )

    details = client.get(f"/api/v1/runs/{run_id}/details", headers=bearer())

    assert details.status_code == 200
    assert details.json()["execution_quiescent"] is False
    assert details.json()["execution_lease_expires_at"] == "2026-10-02T12:00:00Z"
    assert "worker_id" not in details.json()
    assert "worker_lease_token" not in details.json()


def test_run_details_expose_persisted_server_routing_decision() -> None:
    client, _, _ = _client()
    run_id = uuid4()

    summary = client.get(f"/api/v1/runs/{run_id}", headers=bearer())
    details = client.get(f"/api/v1/runs/{run_id}/details", headers=bearer())

    expected = {
        "requested_mode": "direct",
        "effective_mode": "hybrid",
        "effective_scale": "large",
        "route_reason": "project_scale_mode_upgrade",
        "mode_source": "project_scale_assessment",
    }
    assert summary.status_code == 200
    assert details.status_code == 200
    assert summary.json().items() >= expected.items()
    assert details.json().items() >= expected.items()


def test_run_details_expose_actionable_mode_decision_after_reconnect() -> None:
    client, service, _ = _client()
    run_id = uuid4()
    service.summary_status = RunStatus.WAITING_USER_MODE
    service.summary_decision_token = "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234"
    service.summary_clarification_reason = "routing_requires_user_choice"

    details = client.get(f"/api/v1/runs/{run_id}/details", headers=bearer())

    assert details.status_code == 200
    assert details.json()["decision_token"] == service.summary_decision_token
    assert details.json()["clarification_reason"] == "routing_requires_user_choice"


def test_run_details_expose_actionable_capability_approval_after_reconnect() -> None:
    client, service, _ = _client()
    run_id = uuid4()
    service.summary_status = RunStatus.WAITING_APPROVAL
    service.summary_approval_id = "capability_approval_public_1"
    service.summary_clarification_reason = "capability requires approval"

    details = client.get(f"/api/v1/runs/{run_id}/details", headers=bearer())

    assert details.status_code == 200
    assert details.json()["approval_id"] == "capability_approval_public_1"
    assert details.json()["version"] == 7


def test_run_events_and_details_never_expose_credentials_or_hidden_reasoning() -> None:
    client, _, _ = _client()
    run_id = uuid4()

    events = client.get(f"/api/v1/runs/{run_id}/events", headers=bearer())
    details = client.get(f"/api/v1/runs/{run_id}/details", headers=bearer())

    assert events.status_code == 200
    assert details.status_code == 200
    schema = client.get("/openapi.json").json()
    # This public duration schema contains no header or credential. Keep the
    # full denylist on response bodies and on every other OpenAPI field.
    horizon = schema["components"]["schemas"]["CreateRunRequest"]["properties"].pop(
        "runtime_authorization_seconds"
    )
    assert horizon == {
        "anyOf": [{"type": "number", "exclusiveMinimum": 0.0}, {"type": "null"}],
        "title": "Runtime Authorization Seconds",
    }
    serialized = events.text + details.text + json.dumps(schema)
    for forbidden in (
        "api_key",
        "secret_ref",
        "authorization",
        "hidden_reasoning",
        "chain_of_thought",
    ):
        assert forbidden not in serialized.lower()
