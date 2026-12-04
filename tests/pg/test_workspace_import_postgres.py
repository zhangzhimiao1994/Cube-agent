"""Exercise the actual workspace admission trigger and legal ZIP publication in local Postgres."""

from __future__ import annotations

import asyncio
import io
import os
import runpy
import zipfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent_hub.files.workspace import ProjectWorkspaceStore
from agent_hub.files.workspace_import import (
    SourceZipFile,
    UploadedSourceZip,
    WorkspaceBusy,
    WorkspaceImportConflict,
    WorkspaceImportKeyConflict,
    WorkspaceImportReceipt,
    WorkspaceImportRequest,
    WorkspaceImportResult,
)
from agent_hub.runs.conversations import ConversationRepository
from agent_hub.runs.workspace_imports import (
    get_pending_workspace_import,
    import_workspace_source,
    lock_workspace_for_import,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.name != "posix", reason="workspace publication requires POSIX"),
]

_MIGRATION = Path(__file__).resolve().parents[2] / "alembic/versions/0038_workspace_import.py"


@dataclass(frozen=True)
class Fixture:
    sessions: async_sessionmaker[AsyncSession]
    tenant: UUID
    actor: UUID
    store: ProjectWorkspaceStore


@pytest.fixture
async def workspace(tmp_path: Path) -> AsyncIterator[Fixture]:
    setting = os.environ.get("WORKSPACE_IMPORT_TEST_DB_URL")
    if not setting:
        pytest.skip("requires a disposable local workspace_import_test Postgres database")
    url = make_url(setting)
    assert url.drivername == "postgresql+asyncpg" and url.database == "workspace_import_test"
    assert url.host is None and str(url.query.get("host", "")).startswith("/")
    schema = "workspace_" + uuid4().hex
    admin = create_async_engine(url)
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    tenant = uuid4()
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE agent_hub_tenants (id uuid PRIMARY KEY)"))
            await conn.execute(text("CREATE TABLE agent_hub_users (id uuid PRIMARY KEY)"))
            await conn.execute(text("""
                CREATE TABLE agent_hub_runs (
                    id uuid PRIMARY KEY, tenant_id uuid NOT NULL, status text NOT NULL,
                    routing_decision jsonb, worker_id text, worker_lease_token uuid,
                    worker_lease_expires_at timestamptz, worker_heartbeat_at timestamptz
                )
            """))
            await conn.execute(text("""
                CREATE TABLE agent_hub_conversations (
                    id uuid PRIMARY KEY, tenant_id uuid NOT NULL, conversation_id text NOT NULL,
                    title text NOT NULL, project_id text NOT NULL, project_label text, workspace_path text NOT NULL,
                    archived_at timestamptz, created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now()
                )
            """))

            def migrate(sync: Connection) -> None:
                with Operations.context(MigrationContext.configure(sync)):
                    runpy.run_path(str(_MIGRATION))["upgrade"]()

            await conn.run_sync(migrate)
            await conn.execute(text("INSERT INTO agent_hub_tenants VALUES (:tenant)"), {"tenant": tenant})
            for name in ("conv-first", "conv-import"):
                await conn.execute(text("""
                    INSERT INTO agent_hub_conversations
                        (id, tenant_id, conversation_id, title, project_id, workspace_path)
                    VALUES (:id, :tenant, :name, :name, 'demo', 'main')
                """), {"id": uuid4(), "tenant": tenant, "name": name})
        actor = uuid4()
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO agent_hub_users (id) VALUES (:actor)"), {"actor": actor})
        yield Fixture(async_sessionmaker(engine, expire_on_commit=False), tenant, actor,
                      ProjectWorkspaceStore(tmp_path / "first" / "workspaces"))
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await admin.dispose()


def _legal_zip(source: bytes = b"export const ready = true;\n") -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("src/main.js", source)
    return stream.getvalue()


def _request(payload: bytes) -> WorkspaceImportRequest:
    return WorkspaceImportRequest(
        project_id="demo", workspace_session_id="main",
        source=UploadedSourceZip(kind="upload", attachment_id="att_" + "1" * 32,
                                 sha256=sha256(payload).hexdigest()),
    )


async def _import(
    fixture: Fixture, payload: bytes, *, key: str = "legal-import", available: bool = True,
) -> WorkspaceImportReceipt:
    async def read(_session: AsyncSession) -> bytes:
        assert available, "receipt replay must not need the original attachment"
        return payload

    return await import_workspace_source(
        ConversationRepository(fixture.sessions), fixture.store, fixture.tenant, fixture.actor,
        "conv-import", _request(payload), key, read,
    )


async def _admit(session: AsyncSession, fixture: Fixture, run_id: UUID) -> None:
    await session.execute(text("""
        INSERT INTO agent_hub_runs (id, tenant_id, status, routing_decision, worker_id)
        VALUES (:id, :tenant, 'running',
            '{"project_id":"demo","workspace_session_id":"main","conversation_id":"conv-first"}'::jsonb,
            'fixture-worker')
    """), {"id": run_id, "tenant": fixture.tenant})


async def test_shared_workspace_admission_and_worker_lease_block_import(workspace: Fixture) -> None:
    run_id = uuid4()
    payload = _legal_zip()
    async with workspace.sessions.begin() as session:
        await _admit(session, workspace, run_id)
        with pytest.raises(WorkspaceBusy):
            await asyncio.wait_for(_import(workspace, payload), timeout=3)
    with pytest.raises(WorkspaceBusy):
        await _import(workspace, payload)
    async with workspace.sessions.begin() as session:
        await session.execute(text("UPDATE agent_hub_runs SET status = 'completed' WHERE id = :id"),
                              {"id": run_id})
    with pytest.raises(WorkspaceBusy):
        await _import(workspace, payload)
    async with workspace.sessions.begin() as session:
        await session.execute(text("UPDATE agent_hub_runs SET worker_id = NULL WHERE id = :id"), {"id": run_id})

    conversations = ConversationRepository(workspace.sessions)
    async with conversations.lock_import_target(workspace.tenant, "conv-import", "demo", "main") as guard:
        await lock_workspace_for_import(guard, workspace.tenant, "demo", "main")
        with pytest.raises(DBAPIError) as blocked:
            async with workspace.sessions.begin() as session:
                await session.execute(text("SET LOCAL lock_timeout = '250ms'"))
                await session.execute(text("UPDATE agent_hub_runs SET status = 'queued' WHERE id = :id"),
                                      {"id": run_id})
        assert getattr(blocked.value.orig, "sqlstate", None) == "55P03"

    receipt = await _import(workspace, payload)
    assert receipt.file_count == 1
    assert await _import(workspace, payload, available=False) == receipt
    assert [item.path for item in workspace.store.list_files(workspace.tenant, "demo", "main")] == ["src/main.js"]


async def test_restart_recovers_rename_and_replays_same_receipt(
    workspace: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _legal_zip()
    publish = workspace.store.publish_source_zip

    def interrupted(
        tenant: UUID, project: str, session: str, files: tuple[SourceZipFile, ...],
        *, marker: bytes | None = None,
    ) -> WorkspaceImportResult:
        publish(tenant, project, session, files, marker=marker)
        raise OSError("fixture lost response after directory publication")

    monkeypatch.setattr(workspace.store, "publish_source_zip", interrupted)
    with pytest.raises(OSError, match="fixture lost response"):
        await _import(workspace, payload)
    async with workspace.sessions() as session:
        pending = (await session.execute(text("SELECT id, committed FROM agent_hub_workspace_imports"))).one()
    assert pending.committed is False

    receipt = await _import(workspace, payload, available=False)
    assert receipt.import_id == pending.id
    assert await _import(workspace, payload, available=False) == receipt
    with pytest.raises(WorkspaceImportKeyConflict):
        await _import(workspace, _legal_zip(b"export const next = true;\n"))
    root = workspace.store.session_root(workspace.tenant, "demo", "main")
    assert (root / "src/main.js").read_bytes() == b"export const ready = true;\n"


async def test_pending_import_blocks_admission_after_losing_transaction(
    workspace: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _legal_zip()
    publish = workspace.store.publish_source_zip

    def stopped_before_publish(*_args: object, **_kwargs: object) -> WorkspaceImportResult:
        raise OSError("fixture lost its publication transaction")

    monkeypatch.setattr(workspace.store, "publish_source_zip", stopped_before_publish)
    with pytest.raises(OSError, match="lost its publication transaction"):
        await _import(workspace, payload)

    # The importer no longer holds a database connection or advisory lock.
    run_id = uuid4()
    with pytest.raises(DBAPIError) as blocked:
        async with workspace.sessions.begin() as session:
            await _admit(session, workspace, run_id)
    assert getattr(blocked.value.orig, "sqlstate", None) == "PZ001"
    with pytest.raises(WorkspaceBusy):
        await _import(workspace, payload, key="another-import")
    with pytest.raises(DBAPIError) as actor_delete:
        async with workspace.sessions.begin() as session:
            await session.execute(text("DELETE FROM agent_hub_users WHERE id = :actor"), {"actor": workspace.actor})
    assert getattr(actor_delete.value.orig, "sqlstate", None) == "23503"
    conversations = ConversationRepository(workspace.sessions)
    pending = await get_pending_workspace_import(
        conversations, workspace.tenant, workspace.actor, "conv-import", "demo", "main",
    )
    assert pending is not None
    assert pending.idempotency_key == "legal-import"
    assert pending.body == _request(payload)
    assert await get_pending_workspace_import(
        conversations, workspace.tenant, uuid4(), "conv-import", "demo", "main",
    ) is None
    assert await get_pending_workspace_import(
        conversations, workspace.tenant, workspace.actor, "conv-first", "demo", "main",
    ) is None
    with pytest.raises(WorkspaceBusy):
        await conversations.update(tenant_id=workspace.tenant, conversation_id="conv-import", archived=True)
    with pytest.raises(WorkspaceBusy):
        await conversations.update(tenant_id=workspace.tenant, conversation_id="conv-import", workspace_path="elsewhere")
    untouched = await conversations.update(tenant_id=workspace.tenant, conversation_id="conv-first", archived=True)
    assert untouched.archived_at is not None

    monkeypatch.setattr(workspace.store, "publish_source_zip", publish)
    receipt = await _import(workspace, payload, available=False)
    assert receipt.file_count == 1
    with pytest.raises(WorkspaceImportConflict, match="workspace must be empty"):
        await _import(workspace, payload, key="new-import-to-populated-target")
    async with workspace.sessions.begin() as session:
        row = (await session.execute(text("""
            SELECT committed, pending_zip, pending_source FROM agent_hub_workspace_imports
        """))).one()
        assert row == (True, None, None)
        await _admit(session, workspace, run_id)
    archived = await conversations.update(tenant_id=workspace.tenant, conversation_id="conv-import", archived=True)
    assert archived.archived_at is not None
    async with workspace.sessions.begin() as session:
        await session.execute(text("DELETE FROM agent_hub_users WHERE id = :actor"), {"actor": workspace.actor})
        assert await session.scalar(text("SELECT committed FROM agent_hub_workspace_imports")) is True


async def test_pending_import_recovers_when_another_publisher_wins(
    workspace: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    publish = workspace.store.publish_source_zip

    def publish_then_report_conflict(
        tenant: UUID, project: str, session: str, files: tuple[SourceZipFile, ...],
        *, marker: bytes | None = None,
    ) -> WorkspaceImportResult:
        publish(tenant, project, session, files, marker=marker)
        raise WorkspaceImportConflict("concurrent publisher already finished")

    monkeypatch.setattr(workspace.store, "publish_source_zip", publish_then_report_conflict)
    payload = _legal_zip()
    imported = await _import(workspace, payload)
    assert await _import(workspace, payload, available=False) == imported
    async with workspace.sessions() as session:
        assert await session.scalar(text("SELECT committed FROM agent_hub_workspace_imports")) is True
