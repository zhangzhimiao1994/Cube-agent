"""Tenant-scoped durable run control endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import shutil
import tarfile
import zipfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Protocol, TypedDict, cast
from urllib.parse import unquote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.exc import SQLAlchemyError

from agent_hub.api.dependencies import require_permission
from agent_hub.api.errors import PublicAPIError, error_responses
from agent_hub.auth.models import AuthenticatedPrincipal, Role
from agent_hub.capabilities.project_contracts import EDITABLE_PATHS_MAX_COUNT, ManagedProjectInput
from agent_hub.capabilities.review_repository import (
    ModelReviewItem,
    ModelReviewPage,
    ModelReviewReasonCode,
    ModelReviewRisk,
    ModelReviewStatus,
)
from agent_hub.domain.runs import RunStatus, TaskMode
from agent_hub.execution_backends import execution_backend_unavailable_reason
from agent_hub.files.workspace_import import WorkspaceBusy
from agent_hub.runs.authorization import _AuthenticatedInput, _capture_authenticated_input
from agent_hub.runs.conversation_queue import (
    ConversationQueueConflict,
    ConversationQueueItem,
    ConversationQueueNotFound,
)
from agent_hub.runs.conversations import ConversationArchived, ConversationRepository
from agent_hub.runs.execution_activity import ExecutionActivity
from agent_hub.runs.repository import CapabilityApprovalSnapshot, RunConflict, RunNotFound
from agent_hub.runs.self_repair import repair_proposal_projection
from agent_hub.runs.service import RunSummary, SubmittedRun, VibeCodingUnavailable
from agent_hub.runs.workspace import (
    REQUESTED_PERMISSIONS,
    SANDBOX_PROFILES,
    PermissionMode,
    workspace_selection,
)

router = APIRouter(
    prefix="/api/v1/runs",
    tags=["runs"],
    responses=error_responses(401, 403, 404, 405, 409, 413, 422, 500, 503),
)
admin_queue_router = APIRouter(
    prefix="/api/v1/admin",
    tags=["conversation-queue"],
    responses=error_responses(401, 403, 404, 405, 409, 422, 500, 503),
)
_LOGGER = logging.getLogger(__name__)

ARCHIVE_EXTENSIONS = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar.zst",
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".tgz",
    ".tbz2",
    ".txz",
    ".gz",
    ".bz2",
    ".xz",
    ".zst",
    ".cab",
    ".iso",
    ".jar",
    ".war",
    ".ear",
    ".apk",
    ".ipa",
)
ARCHIVE_MANIFEST_MAX_FILES = 512


class _ExecutionClockSubmitOptions(TypedDict, total=False):
    execution_clock_version: Literal[2] | None
    runtime_authorization_seconds: float | None


def _execution_clock_options(body: CreateRunRequest) -> _ExecutionClockSubmitOptions:
    if body.execution_clock_version is None and body.runtime_authorization_seconds is None:
        return {}
    return {"execution_clock_version": body.execution_clock_version,
            "runtime_authorization_seconds": body.runtime_authorization_seconds}


class RunServiceProtocol(Protocol):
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
        project_input: ManagedProjectInput | None = None,
        sandbox_profile: str | None = None,
        execution_backend: str = "systemd",
        requested_permissions: tuple[str, ...] = (),
        runtime_timeout_seconds: float | None = None,
        execution_clock_version: Literal[2] | None = None,
        runtime_authorization_seconds: float | None = None,
        permission_mode: PermissionMode | None = None,
        idempotency_key: str | None = None,
        authenticated_input: _AuthenticatedInput | None = None,
    ) -> SubmittedRun: ...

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
    ) -> SubmittedRun: ...

    async def approve_temporary_agent(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        decision_token: str,
        version: int,
    ) -> SubmittedRun: ...

    async def revise_temporary_agent(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        decision_token: str,
        version: int,
        feedback: str,
    ) -> SubmittedRun: ...

    async def accept_self_repair(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        decision_token: str,
        version: int,
    ) -> SubmittedRun: ...

    async def retry_recovery(
        self, *, tenant_id: UUID, actor_id: UUID, run_id: UUID, version: int,
    ) -> SubmittedRun: ...

    async def approve_project_preflight(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        decision_token: str,
        version: int,
    ) -> SubmittedRun: ...

    async def approve_capability(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        approval_id: str,
        version: int,
        scope: Literal["once", "conversation"] = "once",
    ) -> SubmittedRun: ...

    async def reject_capability(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        run_id: UUID,
        approval_id: str,
        version: int,
    ) -> SubmittedRun: ...

    async def get(
        self, tenant_id: UUID, run_id: UUID, *, actor_id: UUID | None = None,
    ) -> RunSummary: ...

    async def events(
        self, tenant_id: UUID, run_id: UUID, *, actor_id: UUID | None = None,
    ) -> tuple[dict[str, object], ...]: ...

    async def model_reviews(
        self, tenant_id: UUID, run_id: UUID, *, actor_id: UUID,
        cursor: UUID | None = None, limit: int = 50,
    ) -> ModelReviewPage: ...

    async def capability_approval_events(
        self, tenant_id: UUID, run_id: UUID, *, actor_id: UUID,
    ) -> tuple[dict[str, object], ...]: ...

    async def capability_approval_ready(
        self, tenant_id: UUID, run_id: UUID, *, actor_id: UUID,
    ) -> bool: ...

    async def capability_approval_snapshot(
        self, tenant_id: UUID, run_id: UUID, *, actor_id: UUID,
    ) -> CapabilityApprovalSnapshot: ...

    async def pause(self, tenant_id: UUID, run_id: UUID) -> RunSummary: ...

    async def resume(self, tenant_id: UUID, run_id: UUID) -> RunSummary: ...

    async def cancel(self, tenant_id: UUID, run_id: UUID) -> RunSummary: ...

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
        authenticated_input: _AuthenticatedInput | None = None,
        **submit_options: object,
    ) -> ConversationQueueItem: ...

    async def queued_authenticated_input(
        self, tenant_id: UUID, item_id: UUID,
    ) -> _AuthenticatedInput | None: ...

    async def edit_queued_message(
        self, tenant_id: UUID, item_id: UUID, *, version: int, message: str,
        authenticated_input: _AuthenticatedInput | None = None,
    ) -> ConversationQueueItem: ...

    async def conversation_queue(
        self, tenant_id: UUID, conversation_id: str
    ) -> tuple[ConversationQueueItem, ...]: ...

    async def conversation_queue_item(
        self, tenant_id: UUID, item_id: UUID
    ) -> ConversationQueueItem: ...

    async def cancel_queued_message(
        self, tenant_id: UUID, item_id: UUID, *, version: int
    ) -> ConversationQueueItem: ...

    async def redirect_to_queued_message(
        self, tenant_id: UUID, item_id: UUID, *, version: int
    ) -> ConversationQueueItem: ...


class GeneratedArtifactDownloadProtocol(Protocol):
    @property
    def path(self) -> Path: ...

    @property
    def filename(self) -> str: ...

    @property
    def mime_type(self) -> str: ...


class RunArtifactDownloadServiceProtocol(Protocol):
    async def download_run_artifact(
        self,
        run_id: UUID,
        artifact_id: UUID,
        *,
        tenant_id: UUID | None = None,
    ) -> GeneratedArtifactDownloadProtocol: ...


class ManagedProjectInputRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)

    schema_version: Literal[1] = 1
    kind: Literal['managed_workspace'] = 'managed_workspace'
    editable_paths: tuple[str, ...] = Field(min_length=1, max_length=EDITABLE_PATHS_MAX_COUNT)

    @model_validator(mode='before')
    @classmethod
    def validate_domain(cls, value: object) -> object:
        domain = ManagedProjectInput.from_payload(value)
        return {'schema_version': domain.schema_version, 'kind': domain.kind,
                'editable_paths': domain.editable_paths}

    def to_domain(self) -> ManagedProjectInput:
        return ManagedProjectInput.from_payload(self.model_dump(mode='json'))


class _ProjectInputOptions(TypedDict, total=False):
    project_input: ManagedProjectInput


def _project_input_options(body: CreateRunRequest) -> _ProjectInputOptions:
    return {} if body.project_input is None else {'project_input': body.project_input.to_domain()}


class CreateRunRequest(BaseModel):
    message: str = Field(min_length=1, max_length=65_536)
    mode: TaskMode = TaskMode.AUTO
    agent_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=64)
    direct_model: str | None = Field(
        default=None,
        max_length=128,
        pattern=r"^[a-z0-9][a-z0-9_-]*$",
    )
    allowed_models: tuple[str, ...] = Field(default_factory=tuple, max_length=64)
    workflow_id: str | None = Field(default=None, max_length=128)
    reference_workflow_id: str | None = Field(
        default=None,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$",
    )
    allow_workflow_adjustment: bool = False
    allow_scale_mode_upgrade: bool = True
    replace_workspace_files: bool = False
    conversation_id: str | None = Field(default=None, min_length=4, max_length=128)
    reference_conversation_id: str | None = Field(default=None, min_length=4, max_length=128)
    attachment_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=16)
    vibe_coding: bool = False
    skip_evolution_proposal: bool = False
    project_id: str | None = Field(default=None, max_length=128)
    project_label: str | None = Field(default=None, max_length=80)
    workspace_session_id: str | None = Field(default=None, max_length=128)
    project_input: ManagedProjectInputRequest | None = None
    permission_mode: PermissionMode | None = None
    sandbox_profile: Literal["none", "read_only", "restricted", "workspace_write"] = (
        "workspace_write"
    )
    execution_backend: Literal["systemd", "docker", "ssh", "modal", "daytona", "vercel"] | None = (
        None
    )
    requested_permissions: tuple[str, ...] = Field(default_factory=tuple, max_length=16)
    runtime_timeout_seconds: float | None = Field(default=None, gt=0, le=3600)
    execution_clock_version: Literal[2] | None = None
    runtime_authorization_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @field_validator("attachment_ids", mode="before")
    @classmethod
    def coerce_attachment_ids(cls, value: object) -> object:
        if isinstance(value, list):
            return tuple(value)
        return value

    @field_validator("requested_permissions", mode="before")
    @classmethod
    def coerce_requested_permissions(cls, value: object) -> object:
        if isinstance(value, list):
            return tuple(value)
        return value

    @field_validator("attachment_ids")
    @classmethod
    def validate_attachment_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen: set[str] = set()
        for item in value:
            if item in seen or not re.fullmatch(r"att_[a-f0-9]{32}", item):
                raise ValueError("attachment_ids must be unique attachment identifiers")
            seen.add(item)
        return value

    @field_validator("allowed_models")
    @classmethod
    def validate_allowed_models(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen: set[str] = set()
        for item in value:
            if item in seen or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", item) is None:
                raise ValueError("allowed_models must be unique safe logical model identifiers")
            seen.add(item)
        return value

    @field_validator("project_id", "workspace_session_id")
    @classmethod
    def validate_workspace_identifier(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "/" in value or "\\" in value or ".." in value:
            raise ValueError("workspace identifiers must be single safe path segments")
        return value

    @field_validator("sandbox_profile")
    @classmethod
    def validate_sandbox_profile(cls, value: str) -> str:
        if value not in SANDBOX_PROFILES:
            raise ValueError("invalid sandbox_profile")
        return value

    @field_validator("requested_permissions")
    @classmethod
    def validate_requested_permissions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen: set[str] = set()
        for item in value:
            if item in seen or item not in REQUESTED_PERMISSIONS:
                raise ValueError("requested_permissions must be unique known permission ids")
            seen.add(item)
        return value

    @model_validator(mode="after")
    def default_requested_permissions_from_sandbox(self) -> CreateRunRequest:
        if self.permission_mode is not None and "sandbox_profile" not in self.model_fields_set:
            if self.permission_mode != "read_only":
                return self  # Resolve the configured profile at the authenticated API boundary.
            object.__setattr__(self, "sandbox_profile", "read_only")
        self.requested_permissions = workspace_selection(
            project_id=None,
            session_id=None,
            sandbox_profile=self.sandbox_profile,
            requested_permissions=self.requested_permissions,
            permission_mode=self.permission_mode,
        ).requested_permissions
        return self


class QueueItemMutationRequest(BaseModel):
    version: int = Field(ge=1)


class QueueItemEditRequest(QueueItemMutationRequest):
    message: str = Field(min_length=1, max_length=65_536)


class ConversationQueueItemResponse(BaseModel):
    id: UUID
    conversation_id: str
    predecessor_run_id: UUID
    successor_run_id: UUID
    message: str
    position: int
    status: str
    version: int
    attachment_count: int
    references: dict[str, object]
    failure_detail: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_item(cls, item: ConversationQueueItem) -> ConversationQueueItemResponse:
        return cls(
            id=item.id,
            conversation_id=item.conversation_id,
            predecessor_run_id=item.predecessor_run_id,
            successor_run_id=item.successor_run_id,
            message=item.message,
            position=item.position,
            status=item.status.value,
            version=item.version,
            attachment_count=len(item.attachments),
            references=item.references,
            failure_detail=item.failure_detail,
            created_at=item.created_at,
            updated_at=item.updated_at,
        )


class ChooseModeRequest(BaseModel):
    mode: TaskMode
    decision_token: str = Field(min_length=32, max_length=160)
    version: int = Field(ge=1)
    operator_note: str | None = Field(default=None, max_length=2000)


class ApproveTemporaryAgentRequest(BaseModel):
    decision_token: str = Field(min_length=32, max_length=160)
    version: int = Field(ge=1)


class ReviseTemporaryAgentRequest(BaseModel):
    decision_token: str = Field(min_length=32, max_length=160)
    version: int = Field(ge=1)
    feedback: str = Field(min_length=1, max_length=2000)


class AcceptSelfRepairRequest(BaseModel):
    decision_token: str = Field(min_length=32, max_length=160)
    version: int = Field(ge=1)


class RetryRecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1, strict=True)


class ProjectPreflightApprovalRequest(BaseModel):
    decision_token: str = Field(min_length=32, max_length=160)
    version: int = Field(ge=1)


class CapabilityApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=1)
    scope: Literal["once", "conversation"] = "once"


class SubmittedRunResponse(BaseModel):
    id: UUID
    tenant_id: UUID
    status: RunStatus
    mode: TaskMode | None
    decision_token: str | None = None
    version: int
    clarification_reason: str | None = None
    conversation_id: str | None = None
    reference_conversation_id: str | None = None
    project_id: str | None = None
    project_label: str | None = None
    workspace_session_id: str | None = None
    workspace_session_path: str | None = None
    workspace_artifacts_path: str | None = None
    sandbox_profile: str | None = None
    permission_mode: PermissionMode | None = None
    execution_backend: str = "systemd"
    requested_permissions: tuple[str, ...] = ()
    temporary_agent_proposal: dict[str, object] | None = None
    schedule_proposal: dict[str, object] | None = None
    evolution_proposal: dict[str, object] | None = None
    openclaw_proposal: dict[str, object] | None = None
    project_preflight_proposal: dict[str, object] | None = None
    repair_proposal: dict[str, object] | None = None
    requested_mode: TaskMode | None = None
    effective_mode: TaskMode | None = None
    effective_scale: str | None = None
    route_reason: str | None = None
    mode_source: str | None = None

    @classmethod
    def from_submitted(cls, run: SubmittedRun) -> SubmittedRunResponse:
        return cls(
            id=run.id,
            tenant_id=run.tenant_id,
            status=run.status,
            mode=run.mode,
            decision_token=run.decision_token,
            version=run.version,
            clarification_reason=run.clarification_reason,
            conversation_id=run.conversation_id,
            reference_conversation_id=run.reference_conversation_id,
            project_id=run.project_id,
            project_label=run.project_label,
            workspace_session_id=run.workspace_session_id,
            workspace_session_path=run.workspace_session_path,
            workspace_artifacts_path=run.workspace_artifacts_path,
            sandbox_profile=run.sandbox_profile,
            permission_mode=run.permission_mode,
            execution_backend=run.execution_backend,
            requested_permissions=run.requested_permissions,
            temporary_agent_proposal=run.temporary_agent_proposal,
            schedule_proposal=run.schedule_proposal,
            evolution_proposal=run.evolution_proposal,
            openclaw_proposal=run.openclaw_proposal,
            project_preflight_proposal=run.project_preflight_proposal,
            repair_proposal=_repair_proposal_response(run.repair_proposal),
            requested_mode=run.requested_mode,
            effective_mode=run.effective_mode,
            effective_scale=run.effective_scale,
            route_reason=run.route_reason,
            mode_source=run.mode_source,
        )


class RunSummaryResponse(BaseModel):
    id: UUID
    tenant_id: UUID
    status: RunStatus
    mode: TaskMode | None
    version: int
    request: str
    completed_step_ids: tuple[str, ...]
    artifact_ids: tuple[UUID, ...]
    usage_cost_usd: Decimal
    decision_token: str | None = None
    clarification_reason: str | None = None
    approval_id: str | None = None
    requested_mode: TaskMode | None = None
    effective_mode: TaskMode | None = None
    effective_scale: str | None = None
    route_reason: str | None = None
    mode_source: str | None = None
    execution_quiescent: bool = False
    execution_lease_expires_at: datetime | None = None
    approval_kind: str | None = None
    repair_proposal: dict[str, object] | None = None
    execution_activity: ExecutionActivity | None = None

    @classmethod
    def from_summary(cls, run: RunSummary) -> RunSummaryResponse:
        return cls(
            id=run.id,
            tenant_id=run.tenant_id,
            status=run.status,
            mode=run.mode,
            version=run.version,
            request=run.request,
            completed_step_ids=run.completed_step_ids,
            artifact_ids=run.artifact_ids,
            usage_cost_usd=run.usage_cost_usd,
            decision_token=run.decision_token,
            clarification_reason=run.clarification_reason,
            approval_id=run.approval_id,
            requested_mode=run.requested_mode,
            effective_mode=run.effective_mode,
            effective_scale=run.effective_scale,
            route_reason=run.route_reason,
            mode_source=run.mode_source,
            execution_quiescent=run.execution_quiescent,
            execution_lease_expires_at=run.execution_lease_expires_at,
            execution_activity=run.execution_activity,
            approval_kind=run.approval_kind,
            repair_proposal=_repair_proposal_response(run.repair_proposal),
        )


class RunEventsResponse(BaseModel):
    items: tuple[dict[str, object], ...]


class RunModelReviewItemResponse(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    id: str = Field(pattern=r'^model-review:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
    created_at: AwareDatetime
    status: ModelReviewStatus
    risk: ModelReviewRisk | None
    reason_code: ModelReviewReasonCode | None
    reviewer: Literal['independent_model']
    tool_name: Literal['workspace.write_text']

    @classmethod
    def from_record(cls, item: ModelReviewItem) -> RunModelReviewItemResponse:
        return cls(id=item.id, created_at=item.created_at, status=item.status, risk=item.risk,
            reason_code=item.reason_code, reviewer=item.reviewer, tool_name=item.tool_name)


class RunModelReviewsResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    items: tuple[RunModelReviewItemResponse, ...]
    next_cursor: UUID | None


class RunCapabilityApprovalsResponse(RunEventsResponse):
    conversation_approval_available: bool = False
    conversation_approval_id: str | None = Field(default=None, min_length=1)
    conversation_approval_version: int | None = Field(default=None, ge=1)
    ready: bool


def _repair_proposal_response(proposal: dict[str, object] | None) -> dict[str, object] | None:
    projected = repair_proposal_projection(proposal)
    return None if projected is None else dict(projected)


class AttachmentUploadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    filename: str
    kind: str
    content_type: str
    size_bytes: int
    sha256: str
    expires_at: datetime


class AttachmentListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AttachmentUploadResponse]


class AttachmentDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    deleted: bool


class AttachmentBulkDeleteFailure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    code: str
    message: str


class AttachmentBulkDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[str] = Field(min_length=1, max_length=1000)

    @field_validator("ids")
    @classmethod
    def validate_ids(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in value:
            if re.fullmatch(r"att_[a-f0-9]{32}", item) is None:
                raise ValueError("attachment ids must be safe attachment identifiers")
            if item not in seen:
                seen.add(item)
                result.append(item)
        return result


class AttachmentBulkDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deleted: list[str]
    failed: list[AttachmentBulkDeleteFailure]


def _run_service(request: Request) -> RunServiceProtocol:
    service = getattr(request.app.state, "run_service", None)
    if service is None:
        raise PublicAPIError(503, "service_unavailable", "service unavailable")
    return cast(RunServiceProtocol, service)


def _download_service(request: Request) -> RunArtifactDownloadServiceProtocol:
    service = getattr(request.app.state, "admin_resource_service", None)
    if service is None:
        raise PublicAPIError(503, "service_unavailable", "service unavailable")
    return cast(RunArtifactDownloadServiceProtocol, service)


async def _vibe_coding_enabled(request: Request) -> bool:
    service = getattr(request.app.state, "admin_resource_service", None)
    if service is None or not hasattr(service, "get_settings"):
        return False
    try:
        settings = await service.get_settings()
    except (AttributeError, RuntimeError, TypeError, ValueError, SQLAlchemyError):
        return False
    return getattr(settings, "vibe_coding_enabled", False) is True


async def _default_execution_backend(request: Request) -> str:
    service = getattr(request.app.state, "admin_resource_service", None)
    if service is None or not hasattr(service, "get_settings"):
        return "systemd"
    try:
        settings = await service.get_settings()
    except (AttributeError, RuntimeError, TypeError, ValueError, SQLAlchemyError):
        return "systemd"
    configured = getattr(settings, "default_execution_backend", "systemd")
    return configured if configured in {"systemd", "docker"} else "systemd"


class _PermissionModeOptions(TypedDict, total=False):
    permission_mode: PermissionMode


def _permission_mode_options(body: CreateRunRequest) -> _PermissionModeOptions:
    return {} if body.permission_mode is None else {"permission_mode": body.permission_mode}


async def _resolve_permission_selection(
    request: Request, principal: AuthenticatedPrincipal, body: CreateRunRequest,
) -> CreateRunRequest:
    if body.permission_mode is None:
        return body
    profile = body.sandbox_profile
    if "sandbox_profile" not in body.model_fields_set and body.permission_mode != "read_only":
        service = getattr(request.app.state, "admin_resource_service", None)
        if service is None:
            raise PublicAPIError(503, "service_unavailable", "permission settings unavailable")
        try:
            scope = getattr(service, "for_principal", None)
            if callable(scope):
                service = scope(principal.tenant_id, principal.user_id)
            settings = await service.get_settings()
            profile = settings.default_sandbox_profile
        except (AttributeError, RuntimeError, TypeError, ValueError, SQLAlchemyError):
            raise PublicAPIError(503, "service_unavailable", "permission settings unavailable") from None
    selection = workspace_selection(
        project_id=None, session_id=None, sandbox_profile=profile,
        requested_permissions=body.requested_permissions, permission_mode=body.permission_mode,
    )
    return body.model_copy(update={"sandbox_profile": selection.sandbox_profile,
                                  "requested_permissions": selection.requested_permissions})


async def _record_run_submit_audit(
    request: Request,
    principal: AuthenticatedPrincipal,
    body: CreateRunRequest,
    submitted: SubmittedRun,
) -> None:
    service = getattr(request.app.state, "admin_resource_service", None)
    recorder = getattr(service, "record_audit_event", None)
    if recorder is None:
        return
    preview = body.message.strip().replace("\r", " ").replace("\n", " ")[:120]
    details: dict[str, object] = {
        "user_id": str(principal.user_id),
        "user_role": principal.role.value,
        "run_id": str(submitted.id),
        "conversation_id": submitted.conversation_id,
        "reference_conversation_id": submitted.reference_conversation_id,
        "mode": body.mode.value,
        "accepted_mode": submitted.mode.value if submitted.mode is not None else None,
        "status": submitted.status.value,
        "agent_ids": list(body.agent_ids),
        "workflow_id": body.workflow_id,
        "direct_model": body.direct_model,
        "vibe_coding": body.vibe_coding,
        "project_id": submitted.project_id,
        "project_label": submitted.project_label,
        "workspace_session_id": submitted.workspace_session_id,
        "sandbox_profile": submitted.sandbox_profile,
        "execution_backend": submitted.execution_backend,
        "requested_permissions": list(submitted.requested_permissions),
        "attachment_count": len(body.attachment_ids),
        "message_preview": preview,
        "message_sha256": hashlib.sha256(body.message.encode("utf-8")).hexdigest(),
    }
    if body.allowed_models:
        details["allowed_models"] = list(body.allowed_models)
    await recorder(
        actor=str(principal.user_id),
        action="run.submit",
        resource=str(submitted.id),
        details=details,
    )


async def _record_queue_audit(
    request: Request,
    principal: AuthenticatedPrincipal,
    *,
    action: str,
    item: ConversationQueueItem,
) -> None:
    service = getattr(request.app.state, "admin_resource_service", None)
    recorder = getattr(service, "record_audit_event", None)
    if recorder is None:
        return
    await recorder(
        actor=str(principal.user_id),
        action=f"conversation_queue.{action}",
        resource=str(item.id),
        details={
            "user_id": str(principal.user_id),
            "user_role": principal.role.value,
            "conversation_id": item.conversation_id,
            "predecessor_run_id": str(item.predecessor_run_id),
            "successor_run_id": str(item.successor_run_id),
            "position": item.position,
            "status": item.status.value,
            "attachment_count": len(item.attachments),
            "message_sha256": hashlib.sha256(item.message.encode("utf-8")).hexdigest(),
        },
    )


def _attachment_store_dir(request: Request) -> Path:
    configured = getattr(request.app.state, "attachment_store_dir", None)
    if isinstance(configured, Path):
        return configured
    settings = getattr(request.app.state, "settings", None)
    if settings is not None and hasattr(settings, "attachment_store_dir"):
        return cast(Path, settings.attachment_store_dir)
    return Path("/var/lib/agent-hub/attachments")


def _tenant_attachment_dir(request: Request, principal: AuthenticatedPrincipal) -> Path:
    return (_attachment_store_dir(request) / str(principal.tenant_id)).resolve()


def _safe_attachment_id(value: str) -> str:
    if re.fullmatch(r"att_[a-f0-9]{32}", value) is None:
        raise PublicAPIError(422, "request_validation", "invalid attachment id")
    return value


def _attachment_limits(request: Request) -> tuple[int, int]:
    defaults = (25, 7)
    service = getattr(request.app.state, "admin_resource_service", None)
    if service is None:
        return defaults
    return defaults


async def _attachment_limits_from_settings(request: Request) -> tuple[int, int]:
    service = getattr(request.app.state, "admin_resource_service", None)
    if service is None:
        return _attachment_limits(request)
    try:
        settings = await service.get_settings()
    except (AttributeError, RuntimeError, TypeError, ValueError, SQLAlchemyError):
        return _attachment_limits(request)
    max_mb = getattr(settings, "attachment_max_mb", 25)
    retention_days = getattr(settings, "attachment_retention_days", 7)
    if type(max_mb) is not int or not 1 <= max_mb <= 200:
        max_mb = 25
    if type(retention_days) is not int or not 1 <= retention_days <= 365:
        retention_days = 7
    return max_mb, retention_days


def _decode_upload_filename_header(value: str | None, encoding: str | None) -> str | None:
    if value is None or encoding is None:
        return value
    if encoding.strip().lower() != "percent":
        raise PublicAPIError(422, "request_validation", "unsupported filename header encoding")
    try:
        return unquote(value, errors="strict")
    except UnicodeDecodeError:
        raise PublicAPIError(422, "request_validation", "invalid filename header encoding") from None


def _safe_attachment_filename(value: str | None) -> str:
    raw = (value or "attachment.bin").strip().replace("\\", "/").split("/")[-1]
    cleaned = "".join(
        "_" if character in '<>:"|?*' or ord(character) < 32 or ord(character) == 127 else character
        for character in raw
    )[:180].strip(" ._")
    return cleaned or "attachment.bin"


def _is_archive_filename(filename: str) -> bool:
    lowered = filename.lower()
    return any(lowered.endswith(extension) for extension in ARCHIVE_EXTENSIONS)


def _attachment_kind(filename: str, content_type: str) -> str:
    lowered = filename.lower()
    if content_type.startswith("image/"):
        return "image"
    if _is_archive_filename(lowered):
        return "archive"
    return "context"


def _safe_archive_member_path(name: str) -> str | None:
    normalized = name.replace("\\", "/").strip()
    if not normalized:
        return None
    path = PurePosixPath(normalized)
    if path.is_absolute():
        return None
    parts = tuple(part for part in path.parts if part not in ("", "."))
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _write_archive_member(root: Path, relative_path: str, content: bytes) -> Path:
    target = (root / Path(*relative_path.split("/"))).resolve()
    if not target.is_relative_to(root):
        raise ValueError("archive member escapes extraction root")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return target


def _archive_member_entry(relative_path: str, size: int, *, extracted: bool) -> dict[str, object]:
    return {"path": relative_path, "size_bytes": size, "extracted": extracted}


def _extract_zip_manifest(
    *,
    body: bytes,
    extract_dir: Path,
    max_bytes: int,
) -> tuple[list[dict[str, object]], bool]:
    files: list[dict[str, object]] = []
    total_bytes = 0
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            relative_path = _safe_archive_member_path(info.filename)
            if relative_path is None:
                continue
            total_bytes += max(0, info.file_size)
            if total_bytes > max_bytes or len(files) >= ARCHIVE_MANIFEST_MAX_FILES:
                files.append(_archive_member_entry(relative_path, info.file_size, extracted=False))
                return files, False
            content = archive.read(info)
            _write_archive_member(extract_dir, relative_path, content)
            files.append(_archive_member_entry(relative_path, len(content), extracted=True))
    return files, True


def _extract_tar_manifest(
    *,
    body: bytes,
    extract_dir: Path,
    max_bytes: int,
) -> tuple[list[dict[str, object]], bool]:
    files: list[dict[str, object]] = []
    total_bytes = 0
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            relative_path = _safe_archive_member_path(member.name)
            if relative_path is None:
                continue
            total_bytes += max(0, member.size)
            if total_bytes > max_bytes or len(files) >= ARCHIVE_MANIFEST_MAX_FILES:
                files.append(_archive_member_entry(relative_path, member.size, extracted=False))
                return files, False
            member_file = archive.extractfile(member)
            if member_file is None:
                files.append(_archive_member_entry(relative_path, member.size, extracted=False))
                continue
            content = member_file.read()
            _write_archive_member(extract_dir, relative_path, content)
            files.append(_archive_member_entry(relative_path, len(content), extracted=True))
    return files, True


def _write_archive_manifest(
    *,
    attachment_id: str,
    filename: str,
    body: bytes,
    tenant_dir: Path,
    max_bytes: int,
) -> None:
    if not _is_archive_filename(filename):
        return

    extract_dir = (tenant_dir / attachment_id).resolve()
    if not extract_dir.is_relative_to(tenant_dir):
        raise ValueError("archive extraction root escaped tenant directory")
    manifest: dict[str, object] = {
        "archive": {
            "filename": filename,
            "extracted": False,
            "format": "unsupported",
        },
        "files": [],
    }

    try:
        if zipfile.is_zipfile(io.BytesIO(body)):
            files, complete = _extract_zip_manifest(body=body, extract_dir=extract_dir, max_bytes=max_bytes)
            manifest["archive"] = {"filename": filename, "extracted": complete, "format": "zip"}
            manifest["files"] = files
        else:
            files, complete = _extract_tar_manifest(body=body, extract_dir=extract_dir, max_bytes=max_bytes)
            manifest["archive"] = {"filename": filename, "extracted": complete, "format": "tar"}
            manifest["files"] = files
    except (tarfile.TarError, zipfile.BadZipFile, RuntimeError, OSError, ValueError) as exc:
        manifest["archive"] = {
            "filename": filename,
            "extracted": False,
            "format": "unsupported",
            "error": str(exc),
        }

    (tenant_dir / f"{attachment_id}.manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


@router.post(
    "/attachments/upload",
    response_model=AttachmentUploadResponse,
    responses=error_responses(401, 403, 404, 413, 422, 500, 503),
)
async def upload_attachment(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
    filename_header: Annotated[str | None, Header(alias="X-Agent-Hub-Filename")] = None,
    filename_encoding_header: Annotated[str | None, Header(alias="X-Agent-Hub-Filename-Encoding")] = None,
    content_type: Annotated[str | None, Header(alias="Content-Type")] = None,
    conversation_id: Annotated[str | None, Query(min_length=4, max_length=128)] = None,
) -> AttachmentUploadResponse:
    if conversation_id is not None:
        repository = cast(
            ConversationRepository | None, getattr(request.app.state, "conversation_repository", None)
        )
        if repository is None:
            raise PublicAPIError(503, "service_unavailable", "conversation service unavailable")
        conversation = await repository.find(principal.tenant_id, conversation_id)
        if (
            conversation is None
            or conversation.conversation_id != conversation_id
            or conversation.archived_at is not None
        ):
            raise PublicAPIError(404, "conversation_not_found", "conversation was not found")
    filename = _safe_attachment_filename(_decode_upload_filename_header(filename_header, filename_encoding_header))
    media_type = (content_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    body = await request.body()
    max_mb, retention_days = await _attachment_limits_from_settings(request)
    max_bytes = max_mb * 1024 * 1024
    if not body:
        raise PublicAPIError(422, "empty_attachment", "attachment file is empty")
    if len(body) > max_bytes:
        raise PublicAPIError(
            413,
            "attachment_too_large",
            f"attachment exceeds configured limit of {max_mb} MB",
            details={"max_mb": str(max_mb), "size_bytes": str(len(body))},
        )

    attachment_id = f"att_{uuid4().hex}"
    digest = hashlib.sha256(body).hexdigest()
    expires_at = datetime.now(UTC) + timedelta(days=retention_days)
    tenant_dir = _tenant_attachment_dir(request, principal)
    tenant_dir.mkdir(parents=True, exist_ok=True)
    data_path = tenant_dir / f"{attachment_id}.bin"
    meta_path = tenant_dir / f"{attachment_id}.json"
    kind = _attachment_kind(filename, media_type)
    data_path.write_bytes(body)
    _write_archive_manifest(
        attachment_id=attachment_id,
        filename=filename,
        body=body,
        tenant_dir=tenant_dir,
        max_bytes=max_bytes,
    )
    meta_path.write_text(
        json.dumps(
            {
                "id": attachment_id,
                "filename": filename,
                "kind": kind,
                "content_type": media_type,
                "size_bytes": len(body),
                "sha256": digest,
                "expires_at": expires_at.isoformat(),
                "source": "web",
                "owner_actor_id": str(principal.user_id),
                "conversation_id": conversation_id,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return AttachmentUploadResponse(
        id=attachment_id,
        filename=filename,
        kind=kind,
        content_type=media_type,
        size_bytes=len(body),
        sha256=digest,
        expires_at=expires_at,
    )


def _read_attachment_metadata(path: Path) -> AttachmentUploadResponse | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = {key: raw[key] for key in AttachmentUploadResponse.model_fields if key in raw}
        return AttachmentUploadResponse.model_validate(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return None


@router.get(
    "/attachments",
    response_model=AttachmentListResponse,
    responses=error_responses(401, 403, 500),
)
async def list_attachments(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:read"))],
) -> AttachmentListResponse:
    tenant_dir = _tenant_attachment_dir(request, principal)
    if not tenant_dir.is_dir():
        return AttachmentListResponse(items=[])
    metadata: list[tuple[float, AttachmentUploadResponse]] = []
    for path in tenant_dir.glob("att_*.json"):
        if path.name.endswith(".manifest.json"):
            continue
        item = _read_attachment_metadata(path)
        if item is not None:
            metadata.append((path.stat().st_mtime, item))
    metadata.sort(key=lambda item: item[0], reverse=True)
    return AttachmentListResponse(items=[item for _, item in metadata])


def _delete_attachment_files(tenant_dir: Path, attachment_id: str) -> bool:
    deleted = False
    for path in (
        tenant_dir / f"{attachment_id}.bin",
        tenant_dir / f"{attachment_id}.json",
        tenant_dir / f"{attachment_id}.manifest.json",
    ):
        if path.exists():
            path.unlink()
            deleted = True
    extract_dir = tenant_dir / attachment_id
    if extract_dir.exists():
        if not extract_dir.is_dir():
            raise PublicAPIError(500, "attachment_store_error", "attachment store is inconsistent")
        shutil.rmtree(extract_dir)
        deleted = True
    return deleted


@router.post(
    "/attachments/bulk-delete",
    response_model=AttachmentBulkDeleteResponse,
    responses=error_responses(401, 403, 422, 500),
)
async def bulk_delete_attachments(
    body: AttachmentBulkDeleteRequest,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> AttachmentBulkDeleteResponse:
    tenant_dir = _tenant_attachment_dir(request, principal)
    deleted: list[str] = []
    failed: list[AttachmentBulkDeleteFailure] = []
    for attachment_id in body.ids:
        if _delete_attachment_files(tenant_dir, attachment_id):
            deleted.append(attachment_id)
        else:
            failed.append(
                AttachmentBulkDeleteFailure(
                    id=attachment_id,
                    code="attachment_not_found",
                    message="attachment was not found",
                )
            )
    return AttachmentBulkDeleteResponse(deleted=deleted, failed=failed)


@router.delete(
    "/attachments/{attachment_id}",
    response_model=AttachmentDeleteResponse,
    responses=error_responses(401, 403, 404, 422, 500),
)
async def delete_attachment(
    attachment_id: str,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> AttachmentDeleteResponse:
    safe_id = _safe_attachment_id(attachment_id)
    tenant_dir = _tenant_attachment_dir(request, principal)
    if not _delete_attachment_files(tenant_dir, safe_id):
        raise PublicAPIError(404, "attachment_not_found", "attachment was not found")
    return AttachmentDeleteResponse(id=safe_id, deleted=True)


def _run_not_found() -> PublicAPIError:
    return PublicAPIError(404, "run_not_found", "run was not found")


def _run_conflict(error: RunConflict) -> PublicAPIError:
    reason = str(error) or "run state conflict"
    return PublicAPIError(
        409,
        "run_conflict",
        reason,
        details={"reason": reason},
    )


def _queue_error(error: Exception) -> PublicAPIError:
    if isinstance(error, ConversationQueueNotFound):
        return PublicAPIError(404, "conversation_queue_not_found", "排队信息不存在")
    reason = str(error) or "排队信息状态冲突"
    code = (
        "conversation_not_active"
        if reason == "conversation has no active run"
        else "conversation_queue_conflict"
    )
    return PublicAPIError(409, code, reason, details={"reason": reason})


async def _stop_conversation_preview(
    request: Request,
    tenant_id: UUID,
    conversation_id: str | None,
) -> None:
    if not conversation_id:
        return
    manager = getattr(request.app.state, "preview_manager", None)
    stop_conversation = getattr(manager, "stop_conversation", None)
    if not callable(stop_conversation):
        return
    try:
        await asyncio.to_thread(stop_conversation, tenant_id, conversation_id)
    except Exception as error:
        _LOGGER.exception(
            "failed to stop conversation preview",
            extra={"tenant_id": str(tenant_id), "conversation_id": conversation_id},
        )
        raise PublicAPIError(
            503,
            "preview_stop_failed",
            "website preview could not be stopped safely",
        ) from error


async def _stop_run_preview(
    request: Request,
    service: RunServiceProtocol,
    tenant_id: UUID,
    run_id: UUID,
) -> None:
    try:
        summary = await service.get(tenant_id, run_id)
    except RunNotFound as error:
        raise _run_not_found() from error
    await _stop_conversation_preview(request, tenant_id, summary.conversation_id)


@router.post(
    "",
    response_model=SubmittedRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_run(
    body: CreateRunRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            min_length=1,
            max_length=90,
            pattern=r"^[A-Za-z0-9._:-]+$",
        ),
    ] = None,
) -> SubmittedRunResponse:
    if body.vibe_coding and not await _vibe_coding_enabled(request):
        raise PublicAPIError(
            409,
            "vibe_coding_disabled",
            "Vibe Coding is disabled in system settings",
        )
    await _stop_conversation_preview(request, principal.tenant_id, body.conversation_id)
    submitted_selection = body.model_dump(mode='json', exclude={'message'})
    try:
        body = await _resolve_permission_selection(request, principal, body)
        execution_backend = body.execution_backend or await _default_execution_backend(request)
        if body.execution_backend is not None:
            probe_options = (
                {} if body.runtime_timeout_seconds is None
                else {"timeout_seconds": body.runtime_timeout_seconds}
            )
            unavailable_reason = await asyncio.to_thread(
                execution_backend_unavailable_reason,
                execution_backend,
                body.sandbox_profile,
                **probe_options,
            )
            if unavailable_reason is not None:
                raise PublicAPIError(
                    409,
                    "execution_backend_unavailable",
                    "execution backend is unavailable",
                    details={
                        "backend": execution_backend,
                        "reason": unavailable_reason,
                    },
                )
        authenticated_input = _capture_authenticated_input(principal, body.message, {
            'schema_version': 1, 'evidence_kind': 'submitted_selection_not_grant',
            'operation': 'create_run', 'conversation_id': body.conversation_id,
            'selection': submitted_selection,
            'resolved_selection': {
                'sandbox_profile': body.sandbox_profile, 'permission_mode': body.permission_mode,
                'requested_permissions': list(body.requested_permissions),
                'execution_backend': execution_backend,
            },
        })
        submitted = await service.submit(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role,
            authenticated_input=authenticated_input,
            message=body.message,
            mode=body.mode,
            agent_ids=body.agent_ids,
            workflow_id=body.workflow_id,
            reference_workflow_id=body.reference_workflow_id,
            allow_workflow_adjustment=body.allow_workflow_adjustment,
            allow_scale_mode_upgrade=body.allow_scale_mode_upgrade,
            replace_workspace_files=body.replace_workspace_files,
            conversation_id=body.conversation_id,
            reference_conversation_id=body.reference_conversation_id,
            attachment_ids=body.attachment_ids,
            direct_model=body.direct_model,
            allowed_models=body.allowed_models,
            vibe_coding=body.vibe_coding,
            skip_evolution_proposal=body.skip_evolution_proposal,
            project_id=body.project_id,
            project_label=body.project_label,
            workspace_session_id=body.workspace_session_id,
            sandbox_profile=body.sandbox_profile,
            execution_backend=execution_backend,
            requested_permissions=body.requested_permissions,
            runtime_timeout_seconds=body.runtime_timeout_seconds,
            **_execution_clock_options(body),
            idempotency_key=idempotency_key,
            **_project_input_options(body),
            **_permission_mode_options(body),
        )
    except VibeCodingUnavailable as error:
        reason = str(error)
        raise PublicAPIError(
            409,
            "vibe_coding_unavailable",
            reason,
            details={"reason": reason},
        ) from error
    except WorkspaceBusy as error:
        raise PublicAPIError(409, "workspace_import_pending", str(error)) from error
    except ConversationArchived as error:
        reason = str(error)
        raise PublicAPIError(
            409,
            "conversation_archived",
            reason,
            details={"conversation_id": body.conversation_id or ""},
        ) from error
    except ValueError as error:
        reason = str(error)
        raise PublicAPIError(
            422,
            "request_validation",
            reason,
            details={"reason": reason},
        ) from error
    await _record_run_submit_audit(request, principal, body, submitted)
    return SubmittedRunResponse.from_submitted(submitted)


@admin_queue_router.post(
    "/conversations/{conversation_id}/queue",
    response_model=ConversationQueueItemResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def queue_conversation_message(
    conversation_id: str,
    body: CreateRunRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
    idempotency_key: Annotated[
        str,
        Header(
            alias="Idempotency-Key",
            min_length=1,
            max_length=90,
            pattern=r"^[A-Za-z0-9._:-]+$",
        ),
    ],
) -> ConversationQueueItemResponse:
    if body.conversation_id not in {None, conversation_id}:
        raise PublicAPIError(422, "request_validation", "conversation_id does not match path")
    await _stop_conversation_preview(request, principal.tenant_id, conversation_id)
    submitted_selection = body.model_dump(mode='json', exclude={'message'})
    try:
        body = await _resolve_permission_selection(request, principal, body)
        execution_backend = body.execution_backend or await _default_execution_backend(request)
        authenticated_input = _capture_authenticated_input(principal, body.message, {
            'schema_version': 1, 'evidence_kind': 'submitted_selection_not_grant',
            'operation': 'queue', 'conversation_id': conversation_id,
            'selection': submitted_selection,
            'resolved_selection': {
                'sandbox_profile': body.sandbox_profile, 'permission_mode': body.permission_mode,
                'requested_permissions': list(body.requested_permissions),
                'execution_backend': execution_backend,
            },
        })
        item = await service.queue_message(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role,
            authenticated_input=authenticated_input,
            conversation_id=conversation_id,
            message=body.message,
            mode=body.mode,
            attachment_ids=body.attachment_ids,
            reference_conversation_id=body.reference_conversation_id,
            idempotency_key=idempotency_key,
            agent_ids=body.agent_ids,
            workflow_id=body.workflow_id,
            reference_workflow_id=body.reference_workflow_id,
            allow_workflow_adjustment=body.allow_workflow_adjustment,
            allow_scale_mode_upgrade=body.allow_scale_mode_upgrade,
            replace_workspace_files=body.replace_workspace_files,
            direct_model=body.direct_model,
            allowed_models=body.allowed_models,
            vibe_coding=body.vibe_coding,
            skip_evolution_proposal=body.skip_evolution_proposal,
            project_id=body.project_id,
            project_label=body.project_label,
            workspace_session_id=body.workspace_session_id,
            sandbox_profile=body.sandbox_profile,
            execution_backend=execution_backend,
            requested_permissions=body.requested_permissions,
            runtime_timeout_seconds=body.runtime_timeout_seconds,
            **_project_input_options(body),
            **_permission_mode_options(body),
        )
    except (ConversationQueueConflict, ConversationQueueNotFound) as error:
        raise _queue_error(error) from error
    except WorkspaceBusy as error:
        raise PublicAPIError(409, "workspace_import_pending", str(error)) from error
    except ConversationArchived as error:
        raise PublicAPIError(409, "conversation_archived", str(error)) from error
    except VibeCodingUnavailable as error:
        raise PublicAPIError(409, "vibe_coding_unavailable", str(error), details={"reason": str(error)}) from error
    except ValueError as error:
        raise PublicAPIError(422, "request_validation", str(error)) from error
    await _record_queue_audit(request, principal, action="enqueue", item=item)
    return ConversationQueueItemResponse.from_item(item)


@admin_queue_router.get(
    "/conversations/{conversation_id}/queue",
    response_model=list[ConversationQueueItemResponse],
)
async def list_conversation_queue(
    conversation_id: str,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:read"))],
) -> list[ConversationQueueItemResponse]:
    return [
        ConversationQueueItemResponse.from_item(item)
        for item in await service.conversation_queue(principal.tenant_id, conversation_id)
    ]


@admin_queue_router.patch(
    "/conversation-queue/{queue_item_id}",
    response_model=ConversationQueueItemResponse,
)
async def edit_conversation_queue_item(
    queue_item_id: UUID,
    body: QueueItemEditRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> ConversationQueueItemResponse:
    try:
        original = await service.queued_authenticated_input(principal.tenant_id, queue_item_id)
        input_scope: dict[str, object] = {
            'schema_version': 1, 'evidence_kind': 'submitted_selection_not_grant',
            'operation': 'queue_edit', 'scope_kind': 'message_edit_only',
            'queue_item_id': str(queue_item_id), 'expected_version': body.version,
        }
        if original is not None and (
            original.tenant_id, original.actor_id, original.actor_role
        ) == (principal.tenant_id, principal.user_id, principal.role):
            # A message-only edit keeps the same run's submitted selection, never route metadata.
            prior_scope = json.loads(original.input_scope)
            if 'selection' in prior_scope:
                for key in ('selection', 'resolved_selection', 'conversation_id'):
                    if key in prior_scope:
                        input_scope[key] = prior_scope[key]
                input_scope['unchanged_selection_from_turn'] = str(original.turn_id)
                input_scope['scope_kind'] = 'message_edit_with_persisted_selection'
        item = await service.edit_queued_message(
            principal.tenant_id,
            queue_item_id,
            version=body.version,
            message=body.message,
            authenticated_input=_capture_authenticated_input(principal, body.message, input_scope),
        )
    except (ConversationQueueConflict, ConversationQueueNotFound) as error:
        raise _queue_error(error) from error
    await _record_queue_audit(request, principal, action="edit", item=item)
    return ConversationQueueItemResponse.from_item(item)


@admin_queue_router.post(
    "/conversation-queue/{queue_item_id}/redirect",
    response_model=ConversationQueueItemResponse,
)
async def redirect_conversation_queue_item(
    queue_item_id: UUID,
    body: QueueItemMutationRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:cancel"))],
) -> ConversationQueueItemResponse:
    try:
        current = await service.conversation_queue_item(principal.tenant_id, queue_item_id)
        await _stop_conversation_preview(
            request,
            principal.tenant_id,
            current.conversation_id,
        )
        item = await service.redirect_to_queued_message(
            principal.tenant_id,
            queue_item_id,
            version=body.version,
        )
    except (ConversationQueueConflict, ConversationQueueNotFound) as error:
        raise _queue_error(error) from error
    await _record_queue_audit(request, principal, action="redirect", item=item)
    return ConversationQueueItemResponse.from_item(item)


@admin_queue_router.delete(
    "/conversation-queue/{queue_item_id}",
    response_model=ConversationQueueItemResponse,
)
async def cancel_conversation_queue_item(
    queue_item_id: UUID,
    body: QueueItemMutationRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:cancel"))],
) -> ConversationQueueItemResponse:
    try:
        item = await service.cancel_queued_message(
            principal.tenant_id,
            queue_item_id,
            version=body.version,
        )
    except (ConversationQueueConflict, ConversationQueueNotFound) as error:
        raise _queue_error(error) from error
    await _record_queue_audit(request, principal, action="cancel", item=item)
    return ConversationQueueItemResponse.from_item(item)


@router.post(
    "/{run_id}/choose-mode",
    response_model=SubmittedRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def choose_mode(
    run_id: UUID,
    body: ChooseModeRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> SubmittedRunResponse:
    if body.mode is TaskMode.AUTO:
        raise PublicAPIError(422, "request_validation", "request validation failed")
    await _stop_run_preview(request, service, principal.tenant_id, run_id)
    try:
        submitted = await service.choose_mode(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            run_id=run_id,
            mode=body.mode,
            decision_token=body.decision_token,
            version=body.version,
            operator_note=body.operator_note,
        )
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    except ValueError as error:
        raise PublicAPIError(
            422,
            "request_validation",
            str(error),
            details={"reason": str(error)},
        ) from error
    return SubmittedRunResponse.from_submitted(submitted)


@router.post(
    "/{run_id}/approve-temporary-agent",
    response_model=SubmittedRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def approve_temporary_agent(
    run_id: UUID,
    body: ApproveTemporaryAgentRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> SubmittedRunResponse:
    await _stop_run_preview(request, service, principal.tenant_id, run_id)
    try:
        submitted = await service.approve_temporary_agent(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            run_id=run_id,
            decision_token=body.decision_token,
            version=body.version,
        )
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    except ValueError as error:
        raise PublicAPIError(
            422,
            "request_validation",
            str(error),
            details={"reason": str(error)},
        ) from error
    return SubmittedRunResponse.from_submitted(submitted)


@router.post(
    "/{run_id}/revise-temporary-agent",
    response_model=SubmittedRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def revise_temporary_agent(
    run_id: UUID,
    body: ReviseTemporaryAgentRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> SubmittedRunResponse:
    await _stop_run_preview(request, service, principal.tenant_id, run_id)
    try:
        submitted = await service.revise_temporary_agent(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            run_id=run_id,
            decision_token=body.decision_token,
            version=body.version,
            feedback=body.feedback,
        )
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    except ValueError as error:
        raise PublicAPIError(
            422,
            "request_validation",
            str(error),
            details={"reason": str(error)},
        ) from error
    return SubmittedRunResponse.from_submitted(submitted)


@router.post(
    "/{run_id}/accept-repair",
    response_model=SubmittedRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def accept_self_repair(
    run_id: UUID,
    body: AcceptSelfRepairRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> SubmittedRunResponse:
    await _stop_run_preview(request, service, principal.tenant_id, run_id)
    try:
        submitted = await service.accept_self_repair(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            run_id=run_id,
            decision_token=body.decision_token,
            version=body.version,
        )
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    except ValueError as error:
        raise PublicAPIError(
            422,
            "request_validation",
            str(error),
            details={"reason": str(error)},
        ) from error
    return SubmittedRunResponse.from_submitted(submitted)


@router.post(
    "/{run_id}/retry-recovery",
    response_model=SubmittedRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_recovery(
    run_id: UUID,
    body: RetryRecoveryRequest,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:resume"))],
) -> SubmittedRunResponse:
    try:
        submitted = await service.retry_recovery(
            tenant_id=principal.tenant_id, actor_id=principal.user_id,
            run_id=run_id, version=body.version,
        )
    except WorkspaceBusy as error:
        raise PublicAPIError(409, "workspace_import_pending", str(error)) from error
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    return SubmittedRunResponse.from_submitted(submitted)


@router.post(
    "/{run_id}/approve-project-preflight",
    response_model=SubmittedRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def approve_project_preflight(
    run_id: UUID,
    body: ProjectPreflightApprovalRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> SubmittedRunResponse:
    await _stop_run_preview(request, service, principal.tenant_id, run_id)
    try:
        submitted = await service.approve_project_preflight(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            run_id=run_id,
            decision_token=body.decision_token,
            version=body.version,
        )
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    except ValueError as error:
        raise PublicAPIError(
            422,
            "request_validation",
            str(error),
            details={"reason": str(error)},
        ) from error
    return SubmittedRunResponse.from_submitted(submitted)


@router.post(
    "/{run_id}/approve-capability",
    response_model=SubmittedRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def approve_capability(
    run_id: UUID,
    body: CapabilityApprovalRequest,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> SubmittedRunResponse:
    try:
        summary = await service.get(principal.tenant_id, run_id, actor_id=principal.user_id)
        await _stop_conversation_preview(request, principal.tenant_id, summary.conversation_id)
        submitted = await service.approve_capability(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            run_id=run_id,
            approval_id=body.approval_id,
            version=body.version,
            **({"scope": body.scope} if body.scope == "conversation" else {}),
        )
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    except ValueError as error:
        raise PublicAPIError(
            422,
            "request_validation",
            str(error),
            details={"reason": str(error)},
        ) from error
    return SubmittedRunResponse.from_submitted(submitted)


@router.post(
    "/{run_id}/reject-capability",
    response_model=SubmittedRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def reject_capability(
    run_id: UUID,
    body: CapabilityApprovalRequest,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:create"))],
) -> SubmittedRunResponse:
    try:
        submitted = await service.reject_capability(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            run_id=run_id,
            approval_id=body.approval_id,
            version=body.version,
        )
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    except ValueError as error:
        raise PublicAPIError(
            422,
            "request_validation",
            str(error),
            details={"reason": str(error)},
        ) from error
    return SubmittedRunResponse.from_submitted(submitted)


@router.get("/{run_id}", response_model=RunSummaryResponse)
async def get_run(
    run_id: UUID,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:read"))],
) -> RunSummaryResponse:
    try:
        summary = await service.get(principal.tenant_id, run_id, actor_id=principal.user_id)
    except RunNotFound as error:
        raise _run_not_found() from error
    return RunSummaryResponse.from_summary(summary)


@router.get("/{run_id}/events", response_model=RunEventsResponse)
async def run_events(
    run_id: UUID,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:read"))],
) -> RunEventsResponse:
    try:
        events = await service.events(principal.tenant_id, run_id, actor_id=principal.user_id)
    except RunNotFound as error:
        raise _run_not_found() from error
    return RunEventsResponse(items=events)


@router.get('/{run_id}/model-reviews', response_model=RunModelReviewsResponse)
async def run_model_reviews(
    run_id: UUID,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission('run:read'))],
    cursor: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> RunModelReviewsResponse:
    """Independent model verdict history only; allow does not prove execution."""
    try:
        page = await service.model_reviews(principal.tenant_id, run_id,
            actor_id=principal.user_id, cursor=cursor, limit=limit)
    except RunNotFound as error:
        raise _run_not_found() from error
    except ValueError:
        raise PublicAPIError(422, 'invalid_cursor', 'model review cursor is invalid') from None
    except RunConflict as error:
        raise _run_conflict(error) from error
    return RunModelReviewsResponse(
        items=tuple(RunModelReviewItemResponse.from_record(item) for item in page.items),
        next_cursor=page.next_cursor)


@router.get("/{run_id}/capability-approvals", response_model=RunCapabilityApprovalsResponse)
async def run_capability_approvals(
    run_id: UUID,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:read"))],
) -> RunCapabilityApprovalsResponse:
    """Trusted approval history with its own sequence, independent of runtime events/SSE."""
    try:
        snapshot = await service.capability_approval_snapshot(
            principal.tenant_id, run_id, actor_id=principal.user_id,
        )
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    return RunCapabilityApprovalsResponse(items=snapshot.items, ready=snapshot.ready,
        conversation_approval_available=snapshot.conversation_approval_available,
        conversation_approval_id=snapshot.conversation_approval_id,
        conversation_approval_version=snapshot.conversation_approval_version)


@router.get("/{run_id}/details", response_model=RunSummaryResponse)
async def run_details(
    run_id: UUID,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:read"))],
) -> RunSummaryResponse:
    try:
        summary = await service.get(principal.tenant_id, run_id, actor_id=principal.user_id)
    except RunNotFound as error:
        raise _run_not_found() from error
    return RunSummaryResponse.from_summary(summary)


@router.get(
    "/{run_id}/artifacts/{artifact_id}/download",
    response_class=FileResponse,
    responses=error_responses(401, 403, 404, 422),
)
async def download_run_artifact(
    run_id: UUID,
    artifact_id: UUID,
    service: Annotated[RunArtifactDownloadServiceProtocol, Depends(_download_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:read"))],
) -> FileResponse:
    try:
        download = await service.download_run_artifact(
            run_id,
            artifact_id,
            tenant_id=principal.tenant_id,
        )
    except (KeyError, FileNotFoundError, ValueError):
        raise PublicAPIError(404, "not_found", "not found") from None
    return FileResponse(
        download.path,
        media_type=download.mime_type,
        filename=download.filename,
    )


@router.post("/{run_id}/pause", response_model=RunSummaryResponse)
async def pause_run(
    run_id: UUID,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:pause"))],
) -> RunSummaryResponse:
    try:
        summary = await service.pause(principal.tenant_id, run_id)
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    return RunSummaryResponse.from_summary(summary)


@router.post("/{run_id}/resume", response_model=RunSummaryResponse)
async def resume_run(
    run_id: UUID,
    request: Request,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:resume"))],
) -> RunSummaryResponse:
    await _stop_run_preview(request, service, principal.tenant_id, run_id)
    try:
        summary = await service.resume(principal.tenant_id, run_id)
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    return RunSummaryResponse.from_summary(summary)


@router.post("/{run_id}/cancel", response_model=RunSummaryResponse)
async def cancel_run(
    run_id: UUID,
    service: Annotated[RunServiceProtocol, Depends(_run_service)],
    principal: Annotated[AuthenticatedPrincipal, Depends(require_permission("run:cancel"))],
) -> RunSummaryResponse:
    try:
        summary = await service.cancel(principal.tenant_id, run_id)
    except RunNotFound as error:
        raise _run_not_found() from error
    except RunConflict as error:
        raise _run_conflict(error) from error
    return RunSummaryResponse.from_summary(summary)
