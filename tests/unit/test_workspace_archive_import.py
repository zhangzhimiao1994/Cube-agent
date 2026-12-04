import io
import json
import os
import shutil
import stat
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_hub.api.routers.admin import PersistentAdminResourceService
from agent_hub.domain.runs import RunStatus
from agent_hub.files import workspace_import
from agent_hub.files.generated import GeneratedFileStore
from agent_hub.files.workspace import WORKSPACE_IMPORT_MARKER, ProjectWorkspaceStore
from agent_hub.files.workspace_import import (
    GeneratedSourceZip,
    UploadedSourceZip,
    WorkspaceImportConflict,
    WorkspaceImportReceipt,
    WorkspaceImportRequest,
    read_owned_upload,
    read_source_zip,
)
from agent_hub.runs.conversations import ConversationNotFound, ConversationRepository
from agent_hub.runs.repository import RunRecord, RunRepository


def source_zip(*members: tuple[str | zipfile.ZipInfo, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in members:
            if isinstance(name, str):
                info = zipfile.ZipInfo(name)
                # Keep fixture entry names literal across ZIP writers on Windows and POSIX.
                info.filename = name
                archive.writestr(info, content, compress_type=archive.compression)
            else:
                archive.writestr(name, content)
    return buffer.getvalue()


def test_source_zip_preserves_exact_regular_files() -> None:
    body = source_zip(("src/", b""), ("src/index.js", b"export const n = 42;\n"), (".gitignore", b"node_modules\n"))
    files = read_source_zip(body, max_files=10, max_file_bytes=128, max_total_bytes=128)
    assert {item.path: item.content for item in files} == {
        "src/index.js": b"export const n = 42;\n", ".gitignore": b"node_modules\n",
    }


@pytest.mark.parametrize("entry", [
    "../outside.txt", "/absolute.txt", "C:drive.txt", "nested//alias.txt", "nested/./alias.txt",
    "nested\\alias.txt", ".env", "nested/secret.pem", "out/CON", "nested/name.",
])
def test_source_zip_rejects_unsafe_entries(entry: str) -> None:
    with pytest.raises(ValueError):
        read_source_zip(source_zip(("valid.js", b"ok"), (entry, b"fixture")), max_files=10,
                        max_file_bytes=128, max_total_bytes=128)


@pytest.mark.parametrize("defect", ["symbolic", "link_metadata", "directory_alias", "size"])
def test_source_zip_rejects_links_aliases_and_overlimit_archives(defect: str) -> None:
    info = zipfile.ZipInfo("src/item.js")
    info.create_system = 3
    entries: tuple[tuple[str | zipfile.ZipInfo, bytes], ...] = (("src/first.js", b"first"), (info, b"bytes"))
    if defect == "symbolic":
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
    elif defect == "link_metadata":
        info.extra = b"\x0d\x00\x00\x00"
    elif defect == "directory_alias":
        entries = (("src/first.js", b"first"), ("Src/second.js", b"bytes"))
    elif defect == "size":
        entries = (("src/first.js", b"first"), ("src/item.js", b"b" * 129))
    with pytest.raises(ValueError):
        read_source_zip(source_zip(*entries), max_files=10, max_file_bytes=128, max_total_bytes=128)


def test_upload_readback_requires_recorded_actor_and_exact_bytes(tmp_path: Path) -> None:
    tenant, owner = uuid4(), uuid4()
    conversation_id = "conv-owned"
    directory = tmp_path / str(tenant)
    directory.mkdir()
    payload = source_zip(("src.js", b"fixture"))
    source = UploadedSourceZip(kind="upload", attachment_id="att_" + "1" * 32, sha256=sha256(payload).hexdigest())
    metadata = {
        "id": source.attachment_id, "filename": "source.zip", "kind": "archive", "source": "web",
        "sha256": source.sha256, "size_bytes": len(payload), "conversation_id": conversation_id,
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    manifest = directory / (source.attachment_id + ".json")
    blob = directory / (source.attachment_id + ".bin")
    blob.write_bytes(payload)
    manifest.write_text(json.dumps(metadata))
    with pytest.raises(KeyError):
        read_owned_upload(tmp_path, tenant, owner, source, conversation_id=conversation_id)
    manifest.write_text(json.dumps({**metadata, "owner_actor_id": str(owner)}))
    with pytest.raises(KeyError):
        read_owned_upload(tmp_path, tenant, uuid4(), source, conversation_id=conversation_id)
    assert read_owned_upload(tmp_path, tenant, owner, source, conversation_id=conversation_id) == payload
    blob.write_bytes(payload[:-1])
    with pytest.raises(KeyError):
        read_owned_upload(tmp_path, tenant, owner, source, conversation_id=conversation_id)


async def test_generated_import_checks_target_and_owner_before_locked_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant, actor, run_id, artifact_id = uuid4(), uuid4(), uuid4(), uuid4()
    payload = source_zip(("src.js", b"fixture"))
    generated = GeneratedFileStore(tmp_path)
    metadata = generated.store_bytes(tenant, run_id, artifact_id, "source.zip", "application/zip", payload)
    artifact: dict[str, object] = {"id": str(artifact_id), "content": {
        "artifact_id": str(artifact_id), "file": metadata.to_public_dict(), "metadata": metadata.to_content_file(),
    }}
    record = RunRecord(
        id=run_id, tenant_id=tenant, actor_id=actor, request="Generate source ZIP", mode=None,
        status=RunStatus.COMPLETED, version=1, created_at=datetime.now(UTC),
        routing_decision={"conversation_id": "conv-bound", "project_id": "demo", "workspace_session_id": "main"},
    )
    calls: list[str] = []
    locked = False
    sessions = async_sessionmaker()
    import_session = sessions()

    @asynccontextmanager
    async def bind(
        tenant_id: UUID, conversation_id: str, project_id: str, session_id: str,
    ) -> AsyncIterator[AsyncSession]:
        nonlocal locked
        if (tenant_id, conversation_id, project_id, session_id) != (tenant, "conv-bound", "demo", "main"):
            raise ConversationNotFound(conversation_id)
        locked = True
        try:
            yield import_session
        finally:
            locked = False

    async def get(
        tenant_id: UUID, requested_run: UUID, *, actor_id: UUID | None = None,
        session: AsyncSession | None = None,
    ) -> RunRecord:
        assert (tenant_id, requested_run, actor_id) == (tenant, run_id, actor)
        assert locked and session is import_session
        return record

    async def read_artifacts(
        _tenant_id: UUID, _run_id: UUID, *, session: AsyncSession | None = None,
    ) -> tuple[dict[str, object], ...]:
        assert locked and session is import_session
        calls.append("read")
        return (artifact,)

    async def import_source(
        conversations: ConversationRepository, store: ProjectWorkspaceStore, tenant_id: UUID,
        actor_id: UUID, conversation_id: str, body: WorkspaceImportRequest, key: str,
        load: Callable[[AsyncSession], Awaitable[bytes]],
    ) -> WorkspaceImportReceipt:
        assert actor_id == actor and key == "test-import"
        async with conversations.lock_import_target(tenant_id, conversation_id, body.project_id, body.workspace_session_id) as session:
            assert locked and await load(session) == payload
            calls.append("write")
            return WorkspaceImportReceipt(1, len(b"fixture"), uuid4())

    monkeypatch.setattr("agent_hub.api.routers.admin.import_workspace_source", import_source)
    service = PersistentAdminResourceService.__new__(PersistentAdminResourceService)
    service._tenant_id, service._actor_id = tenant, actor
    conversations = ConversationRepository(sessions)
    runs = RunRepository(sessions)
    monkeypatch.setattr(conversations, "lock_import_target", bind)
    monkeypatch.setattr(runs, "get", get)
    monkeypatch.setattr(runs, "raw_artifacts", read_artifacts)
    service._conversation_repository = conversations
    service._run_repository = runs
    service._generated_artifact_dir, service._generated_file_store = tmp_path, generated
    body = WorkspaceImportRequest(
        project_id="demo", workspace_session_id="main",
        source=GeneratedSourceZip(kind="generated", run_id=run_id, artifact_id=artifact_id, sha256=metadata.sha256),
    )
    store = ProjectWorkspaceStore(tmp_path)

    async def import_zip(conversation_id: str) -> WorkspaceImportReceipt:
        return await service.import_conversation_source_zip(
            conversation_id, body, store=store, upload_root=tmp_path, idempotency_key="test-import",
        )

    with pytest.raises(ConversationNotFound):
        await import_zip("different")
    record = replace(record, actor_id=uuid4())
    with pytest.raises(KeyError):
        await import_zip("conv-bound")
    assert not calls
    record = replace(record, actor_id=actor)
    result = await import_zip("conv-bound")
    assert result.file_count == 1 and not locked
    assert calls == ["read", "write"]


@pytest.mark.skipif(os.name != "posix", reason="directory-fd atomic publication requires POSIX")
def test_first_source_zip_import_creates_workspace_root(tmp_path: Path) -> None:
    root = tmp_path / "fresh-state" / "workspaces"
    store = ProjectWorkspaceStore(root)
    tenant = uuid4()
    payload = source_zip(("src/main.js", b"export const ready = true;\n"))
    workspace = store.session_root(tenant, "example", "main")

    assert store.import_source_zip(tenant, "example", "main", payload).file_count == 1
    assert (workspace / "src/main.js").read_bytes() == b"export const ready = true;\n"


@pytest.mark.skipif(os.name != "posix", reason="directory-fd atomic publication requires POSIX")
def test_import_publishes_empty_session_once_and_preserves_existing_bytes(tmp_path: Path) -> None:
    store = ProjectWorkspaceStore(tmp_path)
    tenant = uuid4()
    workspace = store.session_root(tenant, "example", "main")
    workspace.mkdir(parents=True)
    payload = source_zip(("src/main.js", b"original"), ("README.md", b"readme"))
    assert store.import_source_zip(tenant, "example", "main", payload).file_count == 2
    with pytest.raises(WorkspaceImportConflict):
        store.import_source_zip(tenant, "example", "main", source_zip(("src/main.js", b"replacement")))
    assert (workspace / "src/main.js").read_bytes() == b"original"
    assert (workspace / "README.md").read_bytes() == b"readme"
    assert list(workspace.parent.iterdir()) == [workspace]


@pytest.mark.parametrize("recover", [False, True], ids=["publish", "recover"])
def test_first_import_syncs_directory_chain_after_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recover: bool,
) -> None:
    store = ProjectWorkspaceStore(tmp_path / "fresh-state" / "workspaces")
    tenant = uuid4()
    workspace = store.session_root(tenant, "example", "main")
    content = b"export const ready = true;\n"
    marker = b"first workspace import receipt"
    files = store.prepare_source_zip(source_zip(("src/main.js", content)))
    dir_flag, no_follow = 1 << 24, 1 << 25
    directories: dict[int, Path] = {}
    synced: list[Path] = []
    renamed: list[Path] = []
    interrupted = False

    def path_at(path: str | Path, dir_fd: int | None) -> Path:
        return Path(path) if dir_fd is None else directories[dir_fd] / path

    def open_at(path: str | Path, flags: int, mode: int = 0o600, *, dir_fd: int | None = None) -> int:
        assert flags & no_follow
        target = path_at(path, dir_fd)
        if flags & dir_flag:
            if not target.is_dir():
                raise FileNotFoundError(target)
            descriptor = max(directories, default=1000) + 1
            directories[descriptor] = target
            return descriptor
        return os.open(target, (flags & ~no_follow) | getattr(os, "O_BINARY", 0), mode)

    def sync(descriptor: int) -> None:
        nonlocal interrupted
        if not renamed or descriptor not in directories:
            return
        path = directories[descriptor]
        if recover and path == workspace.parent and not interrupted:
            interrupted = True
            raise OSError("directory sync interrupted after rename")
        synced.append(path)

    def rename_at(source: str, destination: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        assert src_dir_fd == dst_dir_fd
        staged = path_at(source, src_dir_fd)
        assert not workspace.exists()
        assert (staged / "src/main.js").read_bytes() == content
        assert (staged / WORKSPACE_IMPORT_MARKER).read_bytes() == marker
        staged.rename(path_at(destination, dst_dir_fd))
        for descriptor, path in directories.items():
            if path == staged:
                directories[descriptor] = workspace
        renamed.append(workspace)

    # Windows can exercise the real publication logic with instrumented directory descriptors.
    monkeypatch.setattr(workspace_import, "os", SimpleNamespace(
        name="posix", supports_dir_fd={rename_at}, O_RDONLY=os.O_RDONLY,
        O_WRONLY=os.O_WRONLY, O_CREAT=os.O_CREAT, O_EXCL=os.O_EXCL,
        O_DIRECTORY=dir_flag, O_NOFOLLOW=no_follow, O_NONBLOCK=0,
        open=open_at, close=directories.pop, fdopen=os.fdopen, fsync=sync,
        mkdir=lambda path, mode, *, dir_fd: path_at(path, dir_fd).mkdir(mode=mode),
        stat=lambda path, *, dir_fd, follow_symlinks: path_at(path, dir_fd).stat(
            follow_symlinks=follow_symlinks,
        ),
        fstat=lambda descriptor: (
            directories[descriptor].stat() if descriptor in directories else os.fstat(descriptor)
        ),
        path=os.path, rename=rename_at,
    ))

    def remove_stage(path: str, *, dir_fd: int) -> None:
        shutil.rmtree(path_at(path, dir_fd))

    monkeypatch.setattr(remove_stage, "avoids_symlink_attacks", True, raising=False)
    monkeypatch.setattr(workspace_import, "shutil", SimpleNamespace(rmtree=remove_stage))

    if recover:
        with pytest.raises(OSError, match="directory sync interrupted after rename"):
            store.publish_source_zip(tenant, "example", "main", files, marker=marker)
        synced.clear()
        assert store.confirm_source_zip(tenant, "example", "main", marker)
    else:
        assert store.publish_source_zip(tenant, "example", "main", files, marker=marker).file_count == 1

    assert renamed == [workspace]
    assert not directories
    assert (workspace / "src/main.js").read_bytes() == content
    expected = [path for path in (workspace, *workspace.parents) if path.is_relative_to(tmp_path)]
    assert [path for path in synced if path.is_relative_to(tmp_path)] == expected
