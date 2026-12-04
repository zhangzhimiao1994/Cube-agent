"""Validate an exact source ZIP and publish an empty-session import in one rename."""

from __future__ import annotations

import errno
import io
import json
import os
import shutil
import stat
import unicodedata
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal
from uuid import UUID, uuid4
from zlib import error as CompressionError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from agent_hub.files.workspace import (
    _EXCLUDED_WORKSPACE_DIRECTORIES,
    WORKSPACE_IMPORT_MARKER,
    _safe_workspace_path,
    _safe_workspace_segment,
    project_private_entry,
)

MAX_SOURCE_ZIP_BYTES = 25 * 1024**2
WORKSPACE_IMPORT_PENDING_SQLSTATE = "PZ001"
WORKSPACE_IMPORT_PENDING_ACTOR_CONSTRAINT = "fk_agent_hub_workspace_import_pending_actor"
_SAFE_EXTRA_FIELDS = {0x000A, 0x5455, 0x7875}  # NTFS timestamps, UT timestamps, Unix uid/gid.


class WorkspaceImportConflict(ValueError):
    """The session already contains entries or the bound path was replaced."""


class WorkspaceImportUnavailable(RuntimeError):
    """The platform or filesystem cannot confirm atomic publication."""


class WorkspaceBusy(RuntimeError):
    """A run or another transaction holds this physical workspace."""


class WorkspaceImportKeyConflict(ValueError):
    """The key is already bound to different input."""


class UploadedSourceZip(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["upload"]
    attachment_id: str = Field(pattern=r"^att_[a-f0-9]{32}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class GeneratedSourceZip(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["generated"]
    run_id: UUID
    artifact_id: UUID
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class WorkspaceImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    workspace_session_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    source: Annotated[UploadedSourceZip | GeneratedSourceZip, Field(discriminator="kind")]


class PendingWorkspaceImport(BaseModel):
    idempotency_key: str
    body: WorkspaceImportRequest


def read_owned_upload(
    root: Path, tenant_id: UUID, actor_id: UUID, source: UploadedSourceZip, *, conversation_id: str,
) -> bytes:
    from agent_hub.capabilities.scoped_read import _read_no_links

    source = UploadedSourceZip.model_validate(source.model_dump())
    tenant = str(tenant_id)
    metadata = json.loads(_read_no_links(root, (tenant, source.attachment_id + ".json"), max_bytes=8192))
    if not isinstance(metadata, dict):
        raise KeyError(source.attachment_id)
    size = metadata.get("size_bytes")
    filename = metadata.get("filename")
    if (metadata.get("id") != source.attachment_id or metadata.get("owner_actor_id") != str(actor_id)
            or metadata.get("conversation_id") != conversation_id
            or metadata.get("sha256") != source.sha256 or metadata.get("source") != "web"
            or metadata.get("kind") != "archive" or type(size) is not int or not 0 < size <= MAX_SOURCE_ZIP_BYTES
            or not isinstance(filename, str) or not filename.casefold().endswith(".zip")
            or TypeAdapter(AwareDatetime).validate_python(metadata.get("expires_at")) <= datetime.now(UTC)):
        raise KeyError(source.attachment_id)
    body = _read_no_links(root, (tenant, source.attachment_id + ".bin"), max_bytes=size)
    if len(body) != size or sha256(body).hexdigest() != source.sha256:
        raise KeyError(source.attachment_id)
    return body


@dataclass(frozen=True, slots=True)
class SourceZipFile:
    path: str
    content: bytes
    executable: bool


@dataclass(frozen=True, slots=True)
class WorkspaceImportResult:
    file_count: int
    size_bytes: int


@dataclass(frozen=True, slots=True)
class WorkspaceImportReceipt(WorkspaceImportResult):
    import_id: UUID


def source_manifest_sha256(files: tuple[SourceZipFile, ...]) -> str:
    inventory = [(item.path, sha256(item.content).hexdigest(), item.executable)
                 for item in sorted(files, key=lambda item: item.path)]
    return sha256(json.dumps(inventory, separators=(",", ":")).encode()).hexdigest()


def _member_name(info: zipfile.ZipInfo) -> str:
    name = info.filename[:-1] if info.is_dir() else info.filename
    if (info.orig_filename != info.filename or _safe_workspace_path(name) != name
            or unicodedata.normalize("NFC", name) != name):
        raise ValueError("ZIP contains a noncanonical path")
    parts = name.split("/")
    if len(parts) > 32 or any(
        part.endswith((".", " ")) or len(part.encode("utf-8")) > 255
        or any(char in part for char in '<>:"|?*') or PureWindowsPath(part).is_reserved()
        or project_private_entry(part) or part.casefold() in _EXCLUDED_WORKSPACE_DIRECTORIES
        for part in parts
    ):
        raise ValueError("ZIP contains an unsupported workspace path")
    return name


def _require_regular_metadata(info: zipfile.ZipInfo) -> None:
    mode = stat.S_IFMT(info.external_attr >> 16)
    if (mode not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)
            or info.external_attr & 0x400 or info.flag_bits & 1
            or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
        raise ValueError("ZIP member must be an unencrypted directory or regular file")
    extra = info.extra
    while extra:
        if len(extra) < 4:
            raise ValueError("ZIP extra field is malformed")
        field = int.from_bytes(extra[:2], "little")
        length = int.from_bytes(extra[2:4], "little")
        if field not in _SAFE_EXTRA_FIELDS or length > len(extra) - 4:
            raise ValueError("ZIP contains unsupported link or extension metadata")
        extra = extra[4 + length:]


def read_source_zip(
    blob: bytes, *, max_files: int, max_file_bytes: int, max_total_bytes: int,
) -> tuple[SourceZipFile, ...]:
    if not blob or len(blob) > MAX_SOURCE_ZIP_BYTES:
        raise ValueError("source ZIP size is outside import limits")
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            infos = archive.infolist()
            if len(infos) > max_files * 2:
                raise ValueError("ZIP contains too many entries")
            directory_paths: set[str] = set()
            aliases: dict[str, str] = {}
            entries: set[str] = set()
            file_entries: dict[str, zipfile.ZipInfo] = {}
            total = 0
            for info in infos:
                _require_regular_metadata(info)
                name = _member_name(info)
                if name in entries:
                    raise ValueError("ZIP contains duplicate paths")
                entries.add(name)
                parts = name.split("/")
                for depth in range(1, len(parts) + 1):
                    prefix = "/".join(parts[:depth])
                    if aliases.setdefault(prefix.casefold(), prefix) != prefix:
                        raise ValueError("ZIP contains aliased paths")
                    if depth < len(parts) or info.is_dir():
                        directory_paths.add(prefix)
                if info.is_dir():
                    if info.file_size != 0:
                        raise ValueError("ZIP directory contains data")
                    continue
                total += info.file_size
                if info.file_size > max_file_bytes or total > max_total_bytes or len(file_entries) >= max_files:
                    raise ValueError("ZIP exceeds workspace import limits")
                file_entries[name] = info
            if not file_entries or directory_paths.intersection(file_entries):
                raise ValueError("ZIP has no regular files or contains conflicting paths")
            result = []
            for path, info in file_entries.items():
                with archive.open(info) as stream:
                    content = stream.read(info.file_size + 1)
                if len(content) != info.file_size:
                    raise ValueError("ZIP member size does not match its inventory")
                result.append(SourceZipFile(path, content, bool((info.external_attr >> 16) & 0o111)))
            return tuple(result)
    except (zipfile.BadZipFile, EOFError, NotImplementedError, RuntimeError, CompressionError):
        raise ValueError("source ZIP could not be validated") from None


def _directory(stack: ExitStack, parent: int, name: str, *, create: bool) -> int:
    if create:
        try:
            os.mkdir(name, mode=0o750, dir_fd=parent)
        except FileExistsError:
            pass
        else:
            os.fsync(parent)
    descriptor = os.open(name, _directory_flags(), dir_fd=parent)
    stack.callback(os.close, descriptor)
    return descriptor


def _required_os_flag(name: str) -> int:
    value = getattr(os, name, None)
    if not isinstance(value, int):
        raise WorkspaceImportUnavailable("workspace source import requires POSIX directory descriptors")
    return value


def _directory_flags() -> int:
    return os.O_RDONLY | _required_os_flag("O_DIRECTORY") | _required_os_flag("O_NOFOLLOW")


def _open_directory_chain(stack: ExitStack, path: Path, *, create: bool) -> list[int]:
    path = path.absolute()
    anchor = os.open(path.anchor, _directory_flags())
    stack.callback(os.close, anchor)
    directories = [anchor]
    for part in path.parts[1:]:
        parent = directories[-1]
        try:
            directory = _directory(stack, parent, part, create=False)
        except FileNotFoundError:
            if not create:
                raise
            directory = _directory(stack, parent, part, create=True)
        directories.append(directory)
    return directories


def _publication_scope(tenant_id: UUID, project_id: str, session_id: str) -> tuple[str, ...]:
    if (os.name != "posix" or os.rename not in os.supports_dir_fd or not shutil.rmtree.avoids_symlink_attacks):
        raise WorkspaceImportUnavailable("atomic workspace import is unavailable on this platform")
    if _safe_workspace_segment(project_id) != project_id or _safe_workspace_segment(session_id) != session_id:
        raise ValueError("workspace scope must use exact project and session identifiers")
    return str(tenant_id), "projects", project_id, "sessions"


def _write_private_file(directory: int, name: str, content: bytes, mode: int) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _required_os_flag("O_NOFOLLOW")
    descriptor = os.open(name, flags, mode, dir_fd=directory)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(directory)


def confirm_published_session(
    root: Path, tenant_id: UUID, project_id: str, session_id: str, marker: bytes,
) -> bool:
    scope = _publication_scope(tenant_id, project_id, session_id)
    with ExitStack() as stack:
        try:
            directories = _open_directory_chain(stack, root.joinpath(*scope, session_id), create=False)
            flags = os.O_RDONLY | _required_os_flag("O_NOFOLLOW") | _required_os_flag("O_NONBLOCK")
            descriptor = os.open(WORKSPACE_IMPORT_MARKER, flags, dir_fd=directories[-1])
        except FileNotFoundError:
            return False
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stream.read(len(marker) + 1) != marker:
                raise WorkspaceImportConflict("workspace import marker does not match this operation")
        # A previous attempt may have renamed the session without syncing all ancestor entries.
        for directory in reversed(directories):
            os.fsync(directory)
        return True


def require_empty_session(root: Path, tenant_id: UUID, project_id: str, session_id: str) -> None:
    scope = _publication_scope(tenant_id, project_id, session_id)
    with ExitStack() as stack:
        try:
            directory = _open_directory_chain(stack, root.joinpath(*scope, session_id), create=False)[-1]
        except FileNotFoundError:
            return
        if os.listdir(directory):
            raise WorkspaceImportConflict("workspace must be empty to import source")


def publish_empty_session(
    root: Path, tenant_id: UUID, project_id: str, session_id: str, files: tuple[SourceZipFile, ...],
    *, marker: bytes | None = None,
) -> WorkspaceImportResult:
    scope = _publication_scope(tenant_id, project_id, session_id)
    parent_path = root.joinpath(*scope)
    with ExitStack() as stack:
        parent_chain = _open_directory_chain(stack, parent_path, create=True)
        parent = parent_chain[-1]
        stage = ".workspace-import-" + uuid4().hex
        os.mkdir(stage, mode=0o700, dir_fd=parent)
        published = False
        try:
            stage_fd = _directory(stack, parent, stage, create=False)
            for item in files:
                *directories, leaf = item.path.split("/")
                with ExitStack() as file_stack:
                    directory = stage_fd
                    for part in directories:
                        directory = _directory(file_stack, directory, part, create=True)
                    _write_private_file(directory, leaf, item.content, 0o700 if item.executable else 0o600)
            if marker is not None:
                _write_private_file(stage_fd, WORKSPACE_IMPORT_MARKER, marker, 0o600)
            # Confirm the anchored parent is still the visible scope before publishing.
            visible_parent = _open_directory_chain(stack, parent_path, create=False)[-1]
            if (not os.path.samestat(os.fstat(parent), os.fstat(visible_parent))
                    or not os.path.samestat(os.fstat(stage_fd), os.stat(stage, dir_fd=parent, follow_symlinks=False))):
                raise WorkspaceImportConflict("workspace scope changed during import")
            try:
                # POSIX replaces only an empty directory. Existing entries are never removed.
                os.rename(stage, session_id, src_dir_fd=parent, dst_dir_fd=parent)
            except OSError as error:
                if error.errno in {errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR, errno.EBUSY}:
                    raise WorkspaceImportConflict("workspace must be empty to import source") from None
                raise
            published = True
            os.fsync(stage_fd)
            # Sync directory entries bottom-up, including ancestors another attempt may have created.
            for directory in reversed(parent_chain):
                os.fsync(directory)
        finally:
            if not published:
                shutil.rmtree(stage, dir_fd=parent)
    return WorkspaceImportResult(len(files), sum(len(item.content) for item in files))
