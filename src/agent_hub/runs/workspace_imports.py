"""Workspace admission and recoverable publication for explicit ZIP imports."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agent_hub.files.workspace import ProjectWorkspaceStore
from agent_hub.files.workspace_import import (
    PendingWorkspaceImport,
    SourceZipFile,
    WorkspaceBusy,
    WorkspaceImportConflict,
    WorkspaceImportKeyConflict,
    WorkspaceImportReceipt,
    WorkspaceImportRequest,
    WorkspaceImportUnavailable,
    source_manifest_sha256,
)
from agent_hub.runs.conversations import ConversationRepository
from agent_hub.skills.sandbox.project import _uninterrupted

_RECEIPT_SCOPE = """
    tenant_id = :tenant AND actor_id = :actor AND project_id = :project
    AND workspace_session_id = :workspace AND idempotency_key = :key
"""


@dataclass(frozen=True, slots=True)
class _Receipt:
    id: UUID
    request_sha256: str
    manifest_sha256: str
    file_count: int
    size_bytes: int
    committed: bool

    def marker(self) -> bytes:
        return json.dumps({
            "import_id": str(self.id),
            "request_sha256": self.request_sha256,
            "manifest_sha256": self.manifest_sha256,
            "file_count": self.file_count,
            "size_bytes": self.size_bytes,
        }, sort_keys=True, separators=(",", ":")).encode()


async def lock_workspace_for_import(
    session: AsyncSession, tenant_id: UUID, project_id: str, session_id: str,
) -> None:
    # The caller holds the conversation lock. Never wait for another scope holder here.
    acquired = await session.scalar(text("""
        SELECT pg_try_advisory_xact_lock(agent_hub_workspace_lock_key(:tenant, :project, :workspace))
    """), {"tenant": tenant_id, "project": project_id, "workspace": session_id})
    if acquired is not True:
        raise WorkspaceBusy("workspace is busy")


async def _require_workspace_idle(
    session: AsyncSession, tenant_id: UUID, project_id: str, session_id: str,
) -> None:
    # This is an MVCC read. Acquiring run-row locks here would invert admission's lock order.
    occupied = await session.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM agent_hub_runs AS run
            WHERE run.tenant_id = :tenant
            AND agent_hub_workspace_part(run.routing_decision ->> 'project_id') = :project
            AND agent_hub_workspace_part(run.routing_decision ->> 'workspace_session_id') = :workspace
            AND agent_hub_run_occupies_workspace(run)
        )
    """), {"tenant": tenant_id, "project": project_id, "workspace": session_id})
    if occupied is not False:
        raise WorkspaceBusy("workspace is in use by a run")


async def get_pending_workspace_import(
    conversations: ConversationRepository, tenant_id: UUID, actor_id: UUID,
    conversation_id: str, project_id: str, session_id: str,
) -> PendingWorkspaceImport | None:
    async with conversations.lock_import_target(tenant_id, conversation_id, project_id, session_id) as session:
        result = await session.execute(text("""
            SELECT idempotency_key, pending_source FROM agent_hub_workspace_imports
            WHERE tenant_id = :tenant AND actor_id = :actor AND conversation_id = :conversation
                AND project_id = :project AND workspace_session_id = :workspace AND NOT committed
        """), {"tenant": tenant_id, "actor": actor_id, "conversation": conversation_id,
               "project": project_id, "workspace": session_id})
        row = result.one_or_none()
    if row is None:
        return None
    return PendingWorkspaceImport(
        idempotency_key=row.idempotency_key,
        body=WorkspaceImportRequest.model_validate({
            "project_id": project_id, "workspace_session_id": session_id, "source": row.pending_source,
        }),
    )


async def import_workspace_source(
    conversations: ConversationRepository, store: ProjectWorkspaceStore, tenant_id: UUID,
    actor_id: UUID, conversation_id: str, body: WorkspaceImportRequest, key: str,
    load_source: Callable[[AsyncSession], Awaitable[bytes]],
) -> WorkspaceImportReceipt:
    project_id, session_id = body.project_id, body.workspace_session_id
    scope = tenant_id, project_id, session_id
    params = {"tenant": tenant_id, "actor": actor_id, "project": project_id,
              "workspace": session_id, "key": key}
    digest = sha256(json.dumps(
        {"conversation_id": conversation_id, **body.model_dump(mode="json")},
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()

    async def get_receipt(session: AsyncSession) -> _Receipt | None:
        result = await session.execute(text(f"""
            SELECT id, request_sha256, manifest_sha256, file_count, size_bytes, committed
            FROM agent_hub_workspace_imports WHERE {_RECEIPT_SCOPE}
        """), params)
        row = result.one_or_none()
        if row is None:
            return None
        receipt = _Receipt(*row)
        if receipt.request_sha256 != digest:
            raise WorkspaceImportKeyConflict("import key belongs to a different request")
        return receipt

    async def finish(
        session: AsyncSession, receipt: _Receipt, files: tuple[SourceZipFile, ...] | None = None,
    ) -> WorkspaceImportReceipt:
        if not receipt.committed:
            marker = receipt.marker()
            async def confirm() -> bool:
                try:
                    return await asyncio.to_thread(store.confirm_source_zip, *scope, marker)
                except WorkspaceImportConflict as error:
                    raise WorkspaceImportUnavailable("reserved workspace import could not be confirmed") from error

            published = await confirm()
            if not published:
                await _require_workspace_idle(session, *scope)
                if files is None:
                    raw = await session.scalar(
                        text("SELECT pending_zip FROM agent_hub_workspace_imports WHERE id = :id"),
                        {"id": receipt.id},
                    )
                    if not isinstance(raw, bytes):
                        raise WorkspaceImportConflict("reserved source is unavailable")
                    files = await asyncio.to_thread(store.prepare_source_zip, raw)
                if source_manifest_sha256(files) != receipt.manifest_sha256:
                    raise WorkspaceImportConflict("validated source does not match the reserved import")
                try:
                    await _uninterrupted(asyncio.to_thread(store.publish_source_zip, *scope, files, marker=marker))
                except WorkspaceImportConflict as error:
                    # A disconnected worker can win the atomic rename after our initial marker check.
                    if not await confirm():
                        raise WorkspaceImportUnavailable("reserved workspace import could not be confirmed") from error
            await session.execute(
                text("""
                    UPDATE agent_hub_workspace_imports
                    SET committed = true, pending_zip = NULL, pending_source = NULL, pending_actor_id = NULL
                    WHERE id = :id
                """),
                {"id": receipt.id},
            )
        return WorkspaceImportReceipt(receipt.file_count, receipt.size_bytes, receipt.id)

    async with conversations.lock_import_target(tenant_id, conversation_id, project_id, session_id) as session:
        await lock_workspace_for_import(session, *scope)
        receipt = await get_receipt(session)
        if receipt is not None:
            return await finish(session, receipt)
        await _require_workspace_idle(session, *scope)
        other_pending = await session.scalar(text("""
            SELECT EXISTS (
                SELECT FROM agent_hub_workspace_imports
                WHERE tenant_id = :tenant AND project_id = :project
                    AND workspace_session_id = :workspace AND NOT committed
            )
        """), params)
        if other_pending:
            raise WorkspaceBusy("another workspace source import is pending")
        await asyncio.to_thread(store.require_empty_import_target, *scope)
        raw = await load_source(session)
        files = await asyncio.to_thread(store.prepare_source_zip, raw)
        await session.execute(text("""
            INSERT INTO agent_hub_workspace_imports (
                id, tenant_id, actor_id, conversation_id, project_id, workspace_session_id, idempotency_key,
                request_sha256, manifest_sha256, file_count, size_bytes, pending_zip, pending_source, pending_actor_id
            )
            VALUES (:id, :tenant, :actor, :conversation, :project, :workspace, :key, :request, :manifest,
                    :count, :size, :raw, CAST(:source AS jsonb), :actor)
        """), {**params, "id": uuid4(), "conversation": conversation_id, "request": digest,
                "manifest": source_manifest_sha256(files), "count": len(files),
                "size": sum(len(item.content) for item in files), "raw": raw,
                "source": body.source.model_dump_json()})

    # Commit the reserved source and admission fence before starting the filesystem worker.
    async with conversations.lock_import_target(tenant_id, conversation_id, project_id, session_id) as session:
        await lock_workspace_for_import(session, *scope)
        receipt = await get_receipt(session)
        if receipt is None:
            raise WorkspaceImportConflict("workspace import reservation is unavailable")
        return await finish(session, receipt, files)
