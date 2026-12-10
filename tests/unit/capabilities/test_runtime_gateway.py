from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import cast
from uuid import UUID
from zipfile import ZipFile

import pytest

from agent_hub.capabilities.runtime import RuntimeCapabilityError, RuntimeCapabilityGateway
from agent_hub.capabilities.tools.builtin_contracts import (
    builtin_tool_description,
    builtin_tool_input_schema,
)
from agent_hub.capabilities.tools.http_read import HttpReader, HttpReadResult
from agent_hub.capabilities.tools.registry import CompositeCapabilityManifestSource, ToolRegistry
from agent_hub.files.generated import GeneratedFileStore
from agent_hub.runtime.contracts import JsonValue
from agent_hub.skills.sandbox.base import SkillInvocation, SkillResult
from tests.unit.capabilities.test_scoped_read import FakeRunRepository, stored_run
from tests.unit.skills.test_package import skill_zip

TENANT_ID = UUID("66666666-6666-4666-8666-666666666666")
RUN_ID = UUID("77777777-7777-4777-8777-777777777777")


def _builtin_contract_fields(name: str) -> Mapping[str, JsonValue]:
    return {"input_schema": builtin_tool_input_schema(name), "description": builtin_tool_description(name),
            "input_contract_version": 1, "input_contract_added_fields": ("input_schema", "description")}


def _workspace_tool_manifest_items(
    *, configured: bool,
) -> tuple[Mapping[str, JsonValue], ...]:
    common: dict[str, JsonValue] = {
        "kind": "builtin",
        "adapter": "runtime_builtin",
        "sandbox_profile": "project_workspace_store",
        "available": configured,
        "availability_reason": None if configured else "project_workspace_store_not_configured",
        "replay_safe": True,
        "aliases": (),
    }
    return (
        {
            **common,
            "id": "workspace.write_text",
            "permission_class": "file.write",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ("path", "content"),
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 512},
                    "content": {"type": "string"},
                },
            },
        },
        {
            **common,
            "id": "workspace.list",
            "permission_class": "file.read",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {},
            },
        },
        {
            **common,
            "id": "workspace.bundle",
            "permission_class": "file.create",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string", "minLength": 1, "maxLength": 200},
                    "filename": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 200,
                        "description": "For a custom UTC timestamp name, end with {utc_timestamp}.zip. "
                        "Example: project-{utc_timestamp}.zip. The server adds the actual timestamp.",
                    },
                    "omit_runtime_manifest": {
                        "type": "boolean",
                        "description": "Omit the runtime's DELIVERY_MANIFEST.json from the ZIP.",
                    },
                    "archive_paths": {
                        "type": "array", "minItems": 1, "maxItems": 512, "uniqueItems": True,
                        "items": {"type": "string", "minLength": 1, "maxLength": 512},
                        "description": "Deliver exactly these workspace source paths.",
                    },
                    "presentation": {
                        "type": "string",
                        "enum": ("step_detail", "final_attachment"),
                    },
                },
            },
        },
    )


class FakeSandbox:
    def __init__(self) -> None:
        self.invocations: list[SkillInvocation] = []
        self.workdir_modes: list[int] = []

    async def run(self, invocation: SkillInvocation) -> SkillResult:
        self.invocations.append(invocation)
        self.workdir_modes.append(invocation.writable_tmp_path.stat().st_mode & 0o777)
        return SkillResult(
            exit_code=0,
            stdout='{"ok":true}',
            stderr="",
            timed_out=False,
        )

    async def terminate(self, execution_id: str) -> None:
        del execution_id


class FakeHttpReader(HttpReader):
    def __init__(self) -> None:
        self.urls: list[str] = []

    async def fetch(self, url: str) -> HttpReadResult:
        self.urls.append(url)
        return HttpReadResult(
            url=url,
            status_code=200,
            body="live response",
            truncated=False,
        )


class UnavailableSandbox(FakeSandbox):
    async def run(self, invocation: SkillInvocation) -> SkillResult:
        raise FileNotFoundError(invocation.execution_id)


class BackendFailureSandbox(FakeSandbox):
    async def run(self, invocation: SkillInvocation) -> SkillResult:
        self.invocations.append(invocation)
        return SkillResult(
            exit_code=125,
            stdout="",
            stderr="Cannot connect to the Docker daemon",
            timed_out=False,
        )


class ResultSandbox(FakeSandbox):
    def __init__(self, result: SkillResult | Exception) -> None:
        super().__init__()
        self.result = result

    async def run(self, invocation: SkillInvocation) -> SkillResult:
        self.invocations.append(invocation)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def _skill_execution_failure(
    tmp_path: Path, result: SkillResult | Exception, *, backend: str = "systemd",
) -> RuntimeCapabilityError:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "docx.zip").write_bytes(skill_zip())
    sandbox = ResultSandbox(result)
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        run_repository=FakeRunRepository(
            stored_run(tenant=TENANT_ID, run=RUN_ID, execution_backend=backend)
        ),
        skill_sandboxes={backend: sandbox},
    )
    with pytest.raises(RuntimeCapabilityError) as caught:
        await gateway.execute(
            tenant_id=TENANT_ID, run_id=RUN_ID, actor="writer", name="docx",
            arguments={}, idempotency_key="diagnostic_1",
        )
    assert len(sandbox.invocations) == 1
    assert not gateway.is_replay_safe("docx")
    return caught.value


@pytest.mark.parametrize(
    ("exit_code", "timed_out", "backend", "stderr", "reason"),
    [
        (1, False, "systemd", "ModuleNotFoundError: No module named 'PIL'",
         "skill execution failed"),
        (None, True, "systemd", "deadline reached", "skill execution timed out"),
        (125, False, "docker", "Cannot connect to the Docker daemon",
         "execution backend is unavailable: docker"),
    ],
)
async def test_skill_failure_preserves_completed_execution_diagnostic(
    tmp_path: Path, exit_code: int | None, timed_out: bool, backend: str,
    stderr: str, reason: str,
) -> None:
    error = await _skill_execution_failure(
        tmp_path,
        SkillResult(exit_code=exit_code, timed_out=timed_out, stdout="progress", stderr=stderr),
        backend=backend,
    )
    assert str(error) == reason
    diagnostic = getattr(error, "execution_diagnostic", None)
    assert diagnostic is not None, "completed process evidence was discarded"
    payload = diagnostic.to_payload()
    assert payload["schema_version"] == 1
    assert payload["backend"] == backend
    assert payload["exit_code"] == exit_code
    assert payload["timed_out"] is timed_out
    assert payload["stdout"] == "progress"
    assert payload["stderr"] == stderr
    assert "pip" not in repr(payload)


async def test_skill_diagnostic_bounds_unicode_and_marks_truncation(tmp_path: Path) -> None:
    output = "\u4e2d\U0001f642" * 10_000
    error = await _skill_execution_failure(
        tmp_path, SkillResult(exit_code=1, timed_out=False, stdout=output, stderr=output),
    )
    diagnostic = getattr(error, "execution_diagnostic", None)
    assert diagnostic is not None, "bounded process evidence is missing"
    payload = diagnostic.to_payload()
    for stream in ("stdout", "stderr"):
        text = payload[stream]
        assert len(text.encode("utf-8")) <= 4096
        assert text.endswith("\n[truncated]")
        assert "\ufffd" not in text
        metadata = payload[f"{stream}_metadata"]
        assert metadata["truncated"] is True
        assert metadata["sanitized_bytes"] == 70_000
        assert metadata["returned_bytes"] == len(text.encode("utf-8"))
        assert metadata["sha256"] == hashlib.sha256(output.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(
    "sensitive_line",
    ["API_KEY=private-value", "Authorization: Basic private-value", "cookie=private-value",
     "TOKEN=private-value", "password=private-value", "credential: private-value",
     "Bearer private-value", "sk-private-value", "secret=private-value",
     pytest.param("x" * 5000 + " API_KEY=private-value", id="sensitive-after-limit")],
)
async def test_skill_diagnostic_removes_whole_sensitive_lines_before_bounding(
    tmp_path: Path, sensitive_line: str,
) -> None:
    output = f"before\n{sensitive_line}\nafter"
    error = await _skill_execution_failure(
        tmp_path, SkillResult(exit_code=1, timed_out=False, stdout=output, stderr=output),
    )
    diagnostic = getattr(error, "execution_diagnostic", None)
    assert diagnostic is not None, "sanitized process evidence is missing"
    payload = diagnostic.to_payload()
    assert str(error) == "skill execution failed"
    assert "private-value" not in repr(error)
    assert "private-value" not in repr(payload)
    for stream in ("stdout", "stderr"):
        assert payload[stream] == "before\nafter"
        metadata = payload[f"{stream}_metadata"]
        assert metadata["redacted_lines"] == 1
        assert metadata["truncated"] is False
        assert metadata["sanitized_bytes"] == 12
        assert metadata["sha256"] == hashlib.sha256(b"before\nafter").hexdigest()


async def test_backend_os_error_has_no_completed_process_evidence(tmp_path: Path) -> None:
    error = await _skill_execution_failure(tmp_path, OSError("API_KEY=private-value"))
    assert str(error) == "execution backend is unavailable: systemd"
    assert getattr(error, "execution_diagnostic", None) is None
    assert "private-value" not in repr(error)


async def test_skill_result_without_exit_or_timeout_has_no_diagnostic(tmp_path: Path) -> None:
    error = await _skill_execution_failure(
        tmp_path,
        SkillResult(exit_code=None, timed_out=False, stdout="unconfirmed", stderr="unconfirmed"),
    )
    assert str(error) == "skill execution failed"
    assert error.execution_diagnostic is None


def test_runtime_capability_error_preserves_empty_legacy_constructor() -> None:
    error = RuntimeCapabilityError()
    assert str(error) == ""
    assert error.execution_diagnostic is None


@pytest.mark.parametrize(
    "case",
    ["nonstring_key", "nested_key", "object", "bytes", "nan", "inf", "negative_inf",
     "mapping_cycle", "list_cycle", "tuple_cycle", "not_mapping"],
)
async def test_skill_invalid_json_is_stable_and_never_enters_sandbox(
    tmp_path: Path, case: str,
) -> None:
    mapping_cycle: dict[str, object] = {}
    mapping_cycle["self"] = mapping_cycle
    list_cycle: list[object] = []
    list_cycle.append(list_cycle)
    tuple_child: list[object] = []
    tuple_cycle = (tuple_child,)
    tuple_child.append(tuple_cycle)
    cases: dict[str, object] = {
        "nonstring_key": {1: "value"},
        "nested_key": {"nested": (MappingProxyType({False: "value"}),)},
        "object": {"nested": (MappingProxyType({"value": object()}),)},
        "bytes": {"value": b"synthetic-private-value"},
        "nan": {"nested": (float("nan"),)},
        "inf": {"value": float("inf")},
        "negative_inf": {"value": float("-inf")},
        "mapping_cycle": mapping_cycle,
        "list_cycle": {"value": list_cycle},
        "tuple_cycle": {"value": tuple_cycle},
        "not_mapping": ["value"],
    }
    skill_dir = tmp_path / str(TENANT_ID)
    skill_dir.mkdir()
    (skill_dir / "docx.zip").write_bytes(skill_zip())
    sandbox = FakeSandbox()
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path, skill_sandbox=sandbox)

    with pytest.raises(RuntimeCapabilityError) as caught:
        await gateway.execute(
            tenant_id=TENANT_ID, run_id=RUN_ID, actor="writer", name="docx",
            arguments=cast(Mapping[str, JsonValue], cases[case]), idempotency_key="invalid_json_1",
        )

    assert str(caught.value) == "capability arguments are invalid"
    assert caught.value.execution_diagnostic is None
    assert sandbox.invocations == []


async def test_skill_json_allows_shared_containers_without_treating_them_as_cycles(
    tmp_path: Path,
) -> None:
    shared = MappingProxyType({"steps": (1, 2)})
    skill_dir = tmp_path / str(TENANT_ID)
    skill_dir.mkdir()
    (skill_dir / "docx.zip").write_bytes(skill_zip())
    sandbox = FakeSandbox()
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path, skill_sandbox=sandbox)

    result = await gateway.execute(
        tenant_id=TENANT_ID, run_id=RUN_ID, actor="writer", name="docx",
        arguments={"first": shared, "second": shared}, idempotency_key="shared_json_1",
    )

    assert result["result"] == {"ok": True}
    assert len(sandbox.invocations) == 1
    assert sandbox.invocations[0].input["arguments"] == {
        "first": {"steps": [1, 2]}, "second": {"steps": [1, 2]},
    }


class FakeManifestSource:
    def __init__(self, manifest: Mapping[str, JsonValue] | Exception) -> None:
        self.manifest = manifest

    def manifests(self) -> Mapping[str, JsonValue]:
        if isinstance(self.manifest, Exception):
            raise self.manifest
        return self.manifest


class FakeArtifactRepository:
    def __init__(self, artifacts: tuple[dict[str, object], ...]) -> None:
        self._artifacts = artifacts

    async def artifacts(self, tenant_id: UUID, run_id: UUID) -> tuple[dict[str, object], ...]:
        assert tenant_id == TENANT_ID
        assert run_id == RUN_ID
        return self._artifacts


class TenantAwareManifestSource:
    def __init__(self) -> None:
        self.tenants: list[UUID] = []

    def manifests_for_tenant(self, tenant_id: UUID) -> Mapping[str, JsonValue]:
        self.tenants.append(tenant_id)
        return {
            "schema_version": 1,
            "capabilities": (
                {
                    "id": "mcp.live_search",
                    "kind": "mcp",
                    "adapter": "mcp_server",
                    "permission_class": "mcp.invoke",
                    "sandbox_profile": "mcp_remote",
                    "available": True,
                    "availability_reason": None,
                    "replay_safe": False,
                    "aliases": (),
                },
            ),
        }


class TenantAwareReplaySafeManifestSource:
    def __init__(self) -> None:
        self.tenants: list[UUID] = []

    def manifests_for_tenant(self, tenant_id: UUID) -> Mapping[str, JsonValue]:
        self.tenants.append(tenant_id)
        return {
            "schema_version": 1,
            "capabilities": (
                {
                    "id": "calendar.create_event",
                    "kind": "plugin",
                    "adapter": "plugin_runtime",
                    "permission_class": "calendar.write",
                    "sandbox_profile": "remote_connector",
                    "available": True,
                    "availability_reason": None,
                    "replay_safe": True,
                    "aliases": ("calendar_create",),
                },
            ),
        }


class PreparedTenantManifestSource(TenantAwareManifestSource):
    def __init__(self) -> None:
        super().__init__()
        self.prepared_tenants: list[UUID] = []

    async def ensure_tenant_loaded(self, tenant_id: UUID) -> None:
        self.prepared_tenants.append(tenant_id)


class ReloadableTenantManifestSource(TenantAwareManifestSource):
    def __init__(self) -> None:
        super().__init__()
        self.reloaded_tenants: list[UUID] = []

    async def reload(self, tenant_id: UUID) -> None:
        self.reloaded_tenants.append(tenant_id)


class InvalidTenantManifestSource:
    def manifests_for_tenant(self, tenant_id: UUID) -> Mapping[str, JsonValue]:
        return cast(Mapping[str, JsonValue], None)


async def test_runtime_gateway_executes_calculator_without_external_side_effects(tmp_path: Path) -> None:
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path)

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="planner",
        name="calculator",
        arguments={"expression": "2 + 3 * 4"},
        idempotency_key="calc_1",
    )

    assert result == {"value": "14"}
    assert gateway.is_replay_safe("calculator") is True


async def test_runtime_gateway_executes_http_read_without_skill_fallback(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "http.read.zip").write_bytes(b"must not run")
    reader = FakeHttpReader()
    sandbox = FakeSandbox()
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        skill_sandbox=sandbox,
        http_reader=reader,
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="researcher",
        name="http.read",
        arguments={"url": "https://example.com/docs"},
        idempotency_key="http_read_1",
    )

    assert result == {
        "url": "https://example.com/docs",
        "status_code": 200,
        "body": "live response",
        "truncated": False,
    }
    assert reader.urls == ["https://example.com/docs"]
    assert sandbox.invocations == []


async def test_runtime_gateway_prepares_manifest_sources_for_tenant(tmp_path: Path) -> None:
    source = PreparedTenantManifestSource()
    composite = CompositeCapabilityManifestSource((source, ToolRegistry()))
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path, tool_registry=composite)

    await gateway.ensure_tenant_loaded(TENANT_ID)

    assert source.prepared_tenants == [TENANT_ID]


async def test_runtime_gateway_refreshes_manifest_sources_for_tenant(tmp_path: Path) -> None:
    source = ReloadableTenantManifestSource()
    composite = CompositeCapabilityManifestSource((source, ToolRegistry()))
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path, tool_registry=composite)

    await gateway.refresh_tenant(TENANT_ID)

    assert source.reloaded_tenants == [TENANT_ID]


async def test_runtime_gateway_reads_only_configured_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    session = workspace / str(TENANT_ID) / "projects/project-a/sessions/session-a"
    session.mkdir(parents=True)
    (session / "note.txt").write_text("safe", encoding="utf-8")
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills", project_workspace_dir=workspace,
        run_repository=FakeRunRepository(stored_run(tenant=TENANT_ID, run=RUN_ID)),
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="researcher",
        name="read_context",
        arguments={"path": "note.txt"},
        idempotency_key="read_1",
    )

    assert result == {"path": "note.txt", "text": "safe", "truncated": False}


async def test_runtime_gateway_accepts_harness_builtin_tool_aliases(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    session = workspace / str(TENANT_ID) / "projects/project-a/sessions/session-a"
    session.mkdir(parents=True)
    (session / "note.txt").write_text("safe", encoding="utf-8")
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills", project_workspace_dir=workspace,
        run_repository=FakeRunRepository(stored_run(tenant=TENANT_ID, run=RUN_ID)),
    )

    calculator = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="planner",
        name="calculator.evaluate",
        arguments={"expression": "2 + 3 * 4"},
        idempotency_key="calc_1",
    )
    workspace_read = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="researcher",
        name="workspace.read",
        arguments={"path": "note.txt"},
        idempotency_key="read_1",
    )

    assert gateway.is_available(TENANT_ID, "calculator.evaluate") is True
    assert gateway.is_replay_safe("workspace.read") is True
    assert calculator == {"value": "14"}
    assert workspace_read == {"path": "note.txt", "text": "safe", "truncated": False}


async def test_runtime_gateway_generates_docx_file_artifact(tmp_path: Path) -> None:
    generated_dir = tmp_path / "generated"
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=generated_dir,
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="document_writer",
        name="document.generate_docx",
        arguments={
            "title": "Delivery Plan",
            "sections": ({"heading": "Scope", "paragraphs": ("Ship the harness.",)},),
        },
        idempotency_key="docx_1",
    )

    file_payload = result["file"]
    assert isinstance(file_payload, dict)
    assert re.fullmatch(r"delivery-plan_\d{8}T\d{12}Z\.docx", file_payload["filename"])
    assert file_payload["mime_type"] == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert file_payload["size_bytes"] > 0
    assert result["presentation"] == "step_detail"
    assert gateway.is_available(TENANT_ID, "document.generate_docx") is True
    storage_key = f"{TENANT_ID}/{RUN_ID}/{result['artifact_id']}/{file_payload['filename']}"
    stored_path = GeneratedFileStore(generated_dir).resolve(storage_key)
    assert stored_path.is_file()


async def test_runtime_gateway_generates_pptx_file_artifact(tmp_path: Path) -> None:
    generated_dir = tmp_path / "generated"
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=generated_dir,
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="presentation_designer",
        name="presentation.generate_pptx",
        arguments={
            "title": "Launch Review",
            "slides": ({"title": "Status", "bullets": ("Ready", "Verified")},),
        },
        idempotency_key="pptx_1",
    )

    file_payload = result["file"]
    assert isinstance(file_payload, dict)
    assert re.fullmatch(r"launch-review_\d{8}T\d{12}Z\.pptx", file_payload["filename"])
    assert file_payload["mime_type"] == (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    )
    assert file_payload["size_bytes"] > 0
    assert result["presentation"] == "step_detail"
    assert gateway.is_available(TENANT_ID, "presentation.generate_pptx") is True
    storage_key = f"{TENANT_ID}/{RUN_ID}/{result['artifact_id']}/{file_payload['filename']}"
    stored_path = GeneratedFileStore(generated_dir).resolve(storage_key)
    assert stored_path.is_file()


async def test_runtime_gateway_keeps_explicit_final_file_presentation(tmp_path: Path) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=tmp_path / "generated",
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="final_synthesizer",
        name="document.generate_docx",
        arguments={
            "title": "Delivery Plan",
            "presentation": "final_attachment",
        },
        idempotency_key="docx_final",
    )

    assert result["presentation"] == "final_attachment"


async def test_runtime_gateway_generates_project_zip_final_artifact(tmp_path: Path) -> None:
    generated_dir = tmp_path / "generated"
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=generated_dir,
    )
    # Generic ZIP naming remains independent of the installed Node verifier.
    gateway._project_executor_configured = True

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="engineer",
        name="project.generate_zip",
        arguments={
            "title": "Hello World",
            "files": {
                "main.py": "print('hello world')\n",
                "README.md": "# Hello World\n\nRun `python main.py`.\n",
                "project.json": '{"name":"hello-world","main":"src/main.js"}',
                "src/main.js": "import './style.css';\n",
                "src/style.css": "body { color: black; }\n",
            },
        },
        idempotency_key="project_zip_1",
    )

    file_payload = result["file"]
    assert isinstance(file_payload, dict)
    assert re.fullmatch(r"hello-world_\d{8}T\d{12}Z\.zip", file_payload["filename"])
    assert file_payload["mime_type"] == "application/zip"
    assert result["presentation"] == "final_attachment"
    storage_key = f"{TENANT_ID}/{RUN_ID}/{result['artifact_id']}/{file_payload['filename']}"
    stored_path = GeneratedFileStore(generated_dir).resolve(storage_key)
    assert stored_path.is_file()
    with ZipFile(stored_path) as archive:
        assert archive.namelist() == [
            "README.md", "main.py", "project.json", "src/main.js", "src/style.css"
        ]
        assert archive.read("main.py") == b"print('hello world')\n"
        assert archive.read("README.md") == b"# Hello World\n\nRun `python main.py`.\n"
        assert archive.read("project.json") == b'{"name":"hello-world","main":"src/main.js"}'
        assert archive.read("src/main.js") == b"import './style.css';\n"
        assert archive.read("src/style.css") == b"body { color: black; }\n"


async def test_runtime_gateway_copies_project_zip_sources_to_project_workspace(
    tmp_path: Path,
) -> None:
    generated_dir = tmp_path / "generated"
    workspace_dir = tmp_path / "workspaces"
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=generated_dir,
        project_workspace_dir=workspace_dir,
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="engineer",
        name="project.generate_zip",
        arguments={
            "title": "Hello World",
            "project_id": "Demo Project",
            "workspace_session_id": "Session 01",
            "files": {
                "main.py": "print('hello world')\n",
                "README.md": "# Hello World\n",
            },
        },
        idempotency_key="project_zip_workspace_copy",
    )

    assert result["workspace_files"] == (
        {
            "path": "README.md",
            "filename": "README.md",
            "mime_type": "text/markdown",
            "size_bytes": 14,
            "sha256": "3193a37e30746364372ddb1604d91052647d835206efaaeb2f77ab5e2100bcba",
            "download_url": (
                "/api/v1/workspaces/projects/demo-project/sessions/session-01/files/download"
                "?path=README.md"
            ),
        },
        {
            "path": "main.py",
            "filename": "main.py",
            "mime_type": "text/x-python",
            "size_bytes": 21,
            "sha256": "2d543015627a771436b30ea79fd0ecda8df8bcd77b3d55661caf5a0d6e809886",
            "download_url": (
                "/api/v1/workspaces/projects/demo-project/sessions/session-01/files/download"
                "?path=main.py"
            ),
        },
    )
    assert (
        workspace_dir
        / str(TENANT_ID)
        / "projects"
        / "demo-project"
        / "sessions"
        / "session-01"
        / "main.py"
    ).read_text(encoding="utf-8") == "print('hello world')\n"


async def test_runtime_gateway_builds_large_project_incrementally_in_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated_dir = tmp_path / "generated"
    workspace_dir = tmp_path / "workspaces"
    repository = FakeRunRepository(
        stored_run(
            tenant=TENANT_ID,
            run=RUN_ID,
            session="session-large",
            project_id="large-project",
        )
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=generated_dir,
        project_workspace_dir=workspace_dir,
        run_repository=repository,
    )
    offloaded: list[str] = []

    async def to_thread(
        function: Callable[..., object], /, *args: object, **kwargs: object
    ) -> object:
        offloaded.append(getattr(function, "__name__", type(function).__name__))
        return function(*args, **kwargs)

    monkeypatch.setattr("agent_hub.capabilities.runtime.asyncio.to_thread", to_thread)

    content = "x" * 250_000
    for index in range(9):
        result = await gateway.execute(
            tenant_id=TENANT_ID,
            run_id=RUN_ID,
            actor="implementer",
            name="workspace.write_text",
            arguments={"path": f"src/chunk-{index}.txt", "content": content},
            idempotency_key=f"workspace-write-{index}",
        )
        file_payload = cast(Mapping[str, JsonValue], result["file"])
        assert file_payload["path"] == f"src/chunk-{index}.txt"

    listing = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="implementer",
        name="workspace.list",
        arguments={},
        idempotency_key="workspace-list",
    )
    listed_files = cast(tuple[JsonValue, ...], listing["workspace_files"])
    assert len(listed_files) == 9
    assert listing["truncated"] is False

    bundle = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="implementer",
        name="workspace.bundle",
        arguments={"title": "Large Project", "presentation": "final_attachment"},
        idempotency_key="workspace-bundle",
    )

    assert bundle["presentation"] == "final_attachment"
    bundle_file = cast(Mapping[str, JsonValue], bundle["file"])
    filename = cast(str, bundle_file["filename"])
    assert re.fullmatch(r"large-project_\d{8}T\d{12}Z\.zip", filename)
    bundled_files = cast(tuple[JsonValue, ...], bundle["workspace_files"])
    assert len(bundled_files) == 9
    storage_key = f"{TENANT_ID}/{RUN_ID}/{bundle['artifact_id']}/{filename}"
    stored_path = GeneratedFileStore(generated_dir).resolve(storage_key)
    with ZipFile(stored_path) as archive:
        assert len(archive.namelist()) == 9
        assert archive.read("src/chunk-8.txt") == content.encode("utf-8")
    assert offloaded == ["_bundle_workspace"]
    workspace_bundle_dir = (
        workspace_dir
        / str(TENANT_ID)
        / "projects"
        / "large-project"
        / "sessions"
        / "session-large"
        / ".bundles"
    )
    assert not workspace_bundle_dir.exists() or not tuple(workspace_bundle_dir.iterdir())


async def test_workspace_write_scope_is_resolved_from_run_not_model_arguments(
    tmp_path: Path,
) -> None:
    workspace_dir = tmp_path / "workspaces"
    repository = FakeRunRepository(
        stored_run(
            tenant=TENANT_ID,
            run=RUN_ID,
            session="trusted-session",
            project_id="trusted-project",
        )
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        project_workspace_dir=workspace_dir,
        run_repository=repository,
    )

    await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="implementer",
        name="workspace.write_text",
        arguments={
            "path": "README.md",
            "content": "trusted\n",
            "project_id": "attacker-project",
            "workspace_session_id": "attacker-session",
        },
        idempotency_key="workspace-trusted-scope",
    )

    trusted = (
        workspace_dir
        / str(TENANT_ID)
        / "projects"
        / "trusted-project"
        / "sessions"
        / "trusted-session"
        / "README.md"
    )
    assert trusted.read_text(encoding="utf-8") == "trusted\n"
    assert not (workspace_dir / str(TENANT_ID) / "projects" / "attacker-project").exists()


async def test_workspace_list_allows_read_only_authorized_run(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "workspaces"
    target = (
        workspace_dir
        / str(TENANT_ID)
        / "projects"
        / "read-project"
        / "sessions"
        / "read-session"
        / "README.md"
    )
    target.parent.mkdir(parents=True)
    target.write_text("readable\n", encoding="utf-8")
    repository = FakeRunRepository(
        stored_run(
            tenant=TENANT_ID,
            run=RUN_ID,
            session="read-session",
            project_id="read-project",
            sandbox_profile="read_only",
            requested_permissions=["workspace.read"],
        )
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        project_workspace_dir=workspace_dir,
        run_repository=repository,
    )

    listing = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="reviewer",
        name="workspace.list",
        arguments={},
        idempotency_key="workspace-list-read-only",
    )

    listed_files = cast(tuple[Mapping[str, JsonValue], ...], listing["workspace_files"])
    assert tuple(item["path"] for item in listed_files) == ("README.md",)
    assert listing["truncated"] is False


async def test_workspace_prune_uses_run_scope_and_removes_only_obsolete_files(
    tmp_path: Path,
) -> None:
    workspace_dir = tmp_path / "workspaces"
    repository = FakeRunRepository(
        stored_run(
            tenant=TENANT_ID,
            run=RUN_ID,
            session="repair-session",
            project_id="repair-project",
        )
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        project_workspace_dir=workspace_dir,
        run_repository=repository,
    )
    for path in ("src/current.ts", "src/obsolete.ts"):
        await gateway.execute(
            tenant_id=TENANT_ID,
            run_id=RUN_ID,
            actor="main_agent",
            name="workspace.write_text",
            arguments={"path": path, "content": path},
            idempotency_key=f"write-{path.replace('/', '-').replace('.', '-')}",
        )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="main_agent",
        name="workspace.prune",
        arguments={"keep_paths": ("src/current.ts",)},
        idempotency_key="prune-repair-workspace",
    )

    assert result["removed_paths"] == ("src/obsolete.ts",)
    listing = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="main_agent",
        name="workspace.list",
        arguments={},
        idempotency_key="list-repair-workspace",
    )
    listed_files = cast(tuple[Mapping[str, JsonValue], ...], listing["workspace_files"])
    assert tuple(item["path"] for item in listed_files) == ("src/current.ts",)


async def test_runtime_gateway_accepts_common_project_zip_files_item_wrapper(
    tmp_path: Path,
) -> None:
    generated_dir = tmp_path / "generated"
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=generated_dir,
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="engineer",
        name="project.generate_zip",
        arguments={
            "title": "Mofang Hello Python",
            "filename": "mofang-hello-python.zip",
            "presentation": "final_attachment",
            "files": {"item": {"main.py": "print(\"hello mofang\")\n"}},
        },
        idempotency_key="project_zip_wrapped_item",
    )

    file_payload = cast(Mapping[str, JsonValue], result["file"])
    filename = cast(str, file_payload["filename"])
    assert re.fullmatch(r"mofang-hello-python_\d{8}T\d{12}Z\.zip", filename)
    storage_key = f"{TENANT_ID}/{RUN_ID}/{result['artifact_id']}/{filename}"
    stored_path = GeneratedFileStore(generated_dir).resolve(storage_key)
    assert stored_path.is_file()
    with ZipFile(stored_path) as archive:
        assert archive.namelist() == ["main.py"]
        assert archive.read("main.py") == b'print("hello mofang")\n'


async def test_runtime_gateway_accepts_common_project_zip_files_list(
    tmp_path: Path,
) -> None:
    generated_dir = tmp_path / "generated"
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=generated_dir,
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="engineer",
        name="project.generate_zip",
        arguments=cast(
            Mapping[str, JsonValue],
            {
                "title": "Mofang Hello",
                "filename": "mofang-hello.zip",
                "files": [{"main.py": "print(\"hello mofang\")"}],
            },
        ),
        idempotency_key="project_zip_file_list",
    )

    file_payload = cast(Mapping[str, JsonValue], result["file"])
    filename = cast(str, file_payload["filename"])
    assert re.fullmatch(r"mofang-hello_\d{8}T\d{12}Z\.zip", filename)
    storage_key = f"{TENANT_ID}/{RUN_ID}/{result['artifact_id']}/{filename}"
    stored_path = GeneratedFileStore(generated_dir).resolve(storage_key)
    assert stored_path.is_file()
    with ZipFile(stored_path) as archive:
        assert archive.namelist() == ["main.py"]
        assert archive.read("main.py") == b'print("hello mofang")'


async def test_runtime_gateway_rejects_duplicate_normalized_project_zip_paths(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=tmp_path / "generated",
    )

    with pytest.raises(RuntimeCapabilityError, match="duplicate file path"):
        await gateway.execute(
            tenant_id=TENANT_ID,
            run_id=RUN_ID,
            actor="engineer",
            name="project.generate_zip",
            arguments=cast(
                Mapping[str, JsonValue],
                {
                    "title": "Duplicate Paths",
                    "files": [
                        {"src/main.py": "print('first')\n"},
                        {"src/main.py": "print('second')\n"},
                    ],
                },
            ),
            idempotency_key="project_zip_duplicate_normalized_paths",
        )


async def test_runtime_gateway_rejects_unsafe_project_zip_paths(tmp_path: Path) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=tmp_path / "generated",
    )

    for index, path in enumerate(("../main.py", "/tmp/main.py", "src/../../main.py", "NUL.txt")):
        with pytest.raises(RuntimeCapabilityError, match="file path|reserved"):
            await gateway.execute(
                tenant_id=TENANT_ID,
                run_id=RUN_ID,
                actor="engineer",
                name="project.generate_zip",
                arguments={"title": "Unsafe", "files": {path: "content"}},
                idempotency_key=f"unsafe_{index}",
            )


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({}, "files must contain 1 to 64 entries"),
        ({f"file-{index}.txt": "x" for index in range(65)}, "files must contain 1 to 64 entries"),
        ({"large.txt": "x" * 256_001}, "file content is too large"),
        (
            {f"chunk-{index}.txt": "x" * 250_000 for index in range(41)},
            "project content is too large",
        ),
    ],
)
async def test_runtime_gateway_rejects_oversized_project_zip_payloads(
    tmp_path: Path, files: dict[str, str], message: str
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=tmp_path / "generated",
    )

    with pytest.raises(RuntimeCapabilityError, match=message):
        await gateway.execute(
            tenant_id=TENANT_ID,
            run_id=RUN_ID,
            actor="engineer",
            name="project.generate_zip",
            arguments={"title": "Oversized", "files": files},
            idempotency_key="project_zip_limits",
        )


async def test_runtime_gateway_accepts_zip_above_soft_limit_below_absolute_fuse(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=tmp_path / "generated",
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="engineer",
        name="project.generate_zip",
        arguments={
            "title": "Bounded Archive",
            "files": {
                f"chunk-{index}.txt": chr(65 + index) * 250_000
                for index in range(9)
            },
        },
        idempotency_key="project_zip_above_soft_limit",
    )

    assert isinstance(result["artifact_id"], str)
    file_payload = cast(Mapping[str, JsonValue], result["file"])
    assert file_payload["mime_type"] == "application/zip"


async def test_runtime_gateway_rejects_invalid_project_zip_presentation(tmp_path: Path) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        generated_artifact_dir=tmp_path / "generated",
    )

    with pytest.raises(RuntimeCapabilityError, match="presentation must be step_detail or final_attachment"):
        await gateway.execute(
            tenant_id=TENANT_ID,
            run_id=RUN_ID,
            actor="engineer",
            name="project.generate_zip",
            arguments={
                "title": "Invalid Presentation",
                "files": {"main.py": "print('hello')\n"},
                "presentation": "chat_inline",
            },
            idempotency_key="project_zip_bad_presentation",
        )


async def test_runtime_gateway_read_context_accepts_query_without_workspace(tmp_path: Path) -> None:
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path / "skills")

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="planner",
        name="read_context",
        arguments={"query": "activity plan constraints"},
        idempotency_key="context_1",
    )

    assert result["query"] == "activity plan constraints"
    assert result["matches"] == ()
    assert result["truncated"] is False


async def test_runtime_gateway_read_context_exposes_project_artifact_context(
    tmp_path: Path,
) -> None:
    repository = FakeArtifactRepository((
        {
            "id": "artifact-1",
            "type": "tool_result",
            "content": {
                "result": {
                    "artifact_id": "zip-1",
                    "summary": "Generated project ZIP artifact task-api.zip.",
                    "presentation": "final_attachment",
                    "file": {
                        "filename": "task-api.zip",
                        "mime_type": "application/zip",
                        "download_url": "/download/task-api.zip",
                    },
                    "workspace_files": (
                        {
                            "path": "package.json",
                            "mime_type": "application/json",
                            "download_url": "/files/package.json",
                            "sha256": "a" * 64,
                        },
                        {
                            "path": "src/server.ts",
                            "mime_type": "text/typescript",
                            "download_url": "/files/src/server.ts",
                            "sha256": "b" * 64,
                        },
                    ),
                    "deliverable_quality": {
                        "requirements_satisfied": True,
                        "build_passed": True,
                    },
                }
            },
        },
    ))
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        run_repository=repository,
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="tester",
        name="read_context",
        arguments={"query": "workspace_bundle files from implementer artifact"},
        idempotency_key="context_artifact_1",
    )

    assert result["query"] == "workspace_bundle files from implementer artifact"
    assert result["summary"] == (
        "Generated project artifact context is available: package.json, src/server.ts"
    )
    matches = result["matches"]
    assert isinstance(matches, tuple)
    match = matches[0]
    assert isinstance(match, Mapping)
    assert match["artifact_id"] == "zip-1"
    assert match["file_paths"] == ("package.json", "src/server.ts")
    assert match["deliverable_quality"] == {
        "requirements_satisfied": True,
        "build_passed": True,
    }


async def test_runtime_gateway_invokes_installed_skill_through_sandbox(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "docx.zip").write_bytes(skill_zip())
    sandbox = FakeSandbox()
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path / "skills", skill_sandbox=sandbox)

    assert gateway.is_available(TENANT_ID, "read_context") is True
    assert gateway.is_available(TENANT_ID, "docx") is True
    assert gateway.is_available(TENANT_ID, "pdf") is False
    assert gateway.is_available(TENANT_ID, "web.search") is False

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="writer",
        name="docx",
        arguments={"task": "draft"},
        idempotency_key="skill_1",
    )

    assert result["result"] == {"ok": True}
    assert len(sandbox.invocations) == 1
    assert sandbox.invocations[0].package_path == skill_dir / "docx.zip"
    assert sandbox.invocations[0].input["arguments"] == {"task": "draft"}
    if os.name == "posix":
        assert sandbox.workdir_modes == [0o770]


async def test_runtime_gateway_uses_execution_backend_persisted_on_run(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "docx.zip").write_bytes(skill_zip())
    systemd = FakeSandbox()
    docker = FakeSandbox()
    repository = FakeRunRepository(
        stored_run(
            tenant=TENANT_ID,
            run=RUN_ID,
            execution_backend="docker",
            sandbox_profile="read_only",
        )
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        run_repository=repository,
        skill_sandboxes={"systemd": systemd, "docker": docker},
    )

    result = await gateway.execute(
        tenant_id=TENANT_ID,
        run_id=RUN_ID,
        actor="writer",
        name="docx",
        arguments={"task": "draft"},
        idempotency_key="skill_docker_1",
    )

    assert result["execution_backend"] == "docker"
    assert systemd.invocations == []
    assert len(docker.invocations) == 1
    assert docker.invocations[0].sandbox_profile == "read_only"


async def test_runtime_gateway_rejects_unknown_persisted_sandbox_profile(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "docx.zip").write_bytes(skill_zip())
    repository = FakeRunRepository(
        stored_run(tenant=TENANT_ID, run=RUN_ID, sandbox_profile="unconfined")
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        run_repository=repository,
        skill_sandboxes={"systemd": FakeSandbox(), "docker": FakeSandbox()},
    )

    with pytest.raises(RuntimeCapabilityError, match="sandbox profile is not supported"):
        await gateway.execute(
            tenant_id=TENANT_ID,
            run_id=RUN_ID,
            actor="writer",
            name="docx",
            arguments={"task": "draft"},
            idempotency_key="skill_unknown_profile_1",
        )


async def test_runtime_gateway_rejects_unknown_persisted_execution_backend(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "docx.zip").write_bytes(skill_zip())
    repository = FakeRunRepository(
        stored_run(tenant=TENANT_ID, run=RUN_ID, execution_backend="placeholder-cloud")
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        run_repository=repository,
        skill_sandboxes={"systemd": FakeSandbox(), "docker": FakeSandbox()},
    )

    with pytest.raises(RuntimeCapabilityError, match="execution backend is not supported"):
        await gateway.execute(
            tenant_id=TENANT_ID,
            run_id=RUN_ID,
            actor="writer",
            name="docx",
            arguments={"task": "draft"},
            idempotency_key="skill_unknown_1",
        )


async def test_runtime_gateway_reports_unavailable_selected_backend_without_leaking_os_error(
    tmp_path: Path,
) -> None:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "docx.zip").write_bytes(skill_zip())
    repository = FakeRunRepository(
        stored_run(tenant=TENANT_ID, run=RUN_ID, execution_backend="docker")
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        run_repository=repository,
        skill_sandboxes={"systemd": FakeSandbox(), "docker": UnavailableSandbox()},
    )

    with pytest.raises(RuntimeCapabilityError, match="execution backend is unavailable: docker"):
        await gateway.execute(
            tenant_id=TENANT_ID,
            run_id=RUN_ID,
            actor="writer",
            name="docx",
            arguments={"task": "draft"},
            idempotency_key="skill_unavailable_1",
        )


async def test_runtime_gateway_classifies_backend_process_failure_as_unavailable(
    tmp_path: Path,
) -> None:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "docx.zip").write_bytes(skill_zip())
    repository = FakeRunRepository(
        stored_run(tenant=TENANT_ID, run=RUN_ID, execution_backend="docker")
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        run_repository=repository,
        skill_sandboxes={"systemd": FakeSandbox(), "docker": BackendFailureSandbox()},
    )

    with pytest.raises(RuntimeCapabilityError, match="execution backend is unavailable: docker"):
        await gateway.execute(
            tenant_id=TENANT_ID,
            run_id=RUN_ID,
            actor="writer",
            name="docx",
            arguments={"task": "draft"},
            idempotency_key="skill_backend_failed_1",
        )


def test_runtime_gateway_is_available_matches_builtin_manifest_availability(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path / "skills")

    assert gateway.is_available(TENANT_ID, "calculator.evaluate") is True
    assert gateway.is_available(TENANT_ID, "calculator") is True
    assert gateway.is_available(TENANT_ID, "http.read") is True
    assert gateway.is_available(TENANT_ID, "read_context") is True
    assert gateway.is_available(TENANT_ID, "document.generate_docx") is False
    assert gateway.is_available(TENANT_ID, "presentation.generate_pptx") is False
    assert gateway.is_available(TENANT_ID, "project.preflight_architecture") is False
    assert gateway.is_available(TENANT_ID, "project.generate_zip") is False
    assert gateway.is_available(TENANT_ID, "workspace.read") is False
    assert gateway.is_available(TENANT_ID, "workspace_read") is False


def test_runtime_gateway_exposes_capability_manifest_for_builtins_and_skills(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "data_cleaner.zip").write_bytes(skill_zip())
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        workspace_root=workspace,
        generated_artifact_dir=tmp_path / "generated",
        run_repository=FakeRunRepository(stored_run(tenant=TENANT_ID, run=RUN_ID)),
    )

    manifest = gateway.capability_manifest(TENANT_ID)

    assert manifest == {
        "schema_version": 1,
        "capabilities": (
            {
                "id": "project.verify",
                **_builtin_contract_fields("project.verify"),
                "kind": "builtin",
                "adapter": "runtime_builtin",
                "permission_class": "command.run",
                "sandbox_profile": "project_execution",
                "available": False,
                "availability_reason": "project_workspace_store_not_configured",
                "replay_safe": False,
                "aliases": (),
            },
            {
                "id": "project.inspect",
                **_builtin_contract_fields("project.inspect"),
                "kind": "builtin", "adapter": "runtime_builtin",
                "permission_class": "file.read", "sandbox_profile": "workspace_read",
                "available": False,
                "availability_reason": "project_workspace_store_not_configured",
                "replay_safe": True, "aliases": (),
            },
            {
                "id": "calculator.evaluate",
                **_builtin_contract_fields("calculator.evaluate"),
                "kind": "builtin",
                "adapter": "runtime_builtin",
                "permission_class": "calculator.evaluate",
                "sandbox_profile": "in_process",
                "available": True,
                "availability_reason": None,
                "replay_safe": True,
                "aliases": ("calculator", "calculator_evaluate"),
            },
            {
                "id": "http.read",
                **_builtin_contract_fields("http.read"),
                "kind": "builtin",
                "adapter": "runtime_builtin",
                "permission_class": "network.read",
                "sandbox_profile": "http_read",
                "available": True,
                "availability_reason": None,
                "replay_safe": False,
                "aliases": (),
            },
            {
                "id": "document.generate_docx",
                **_builtin_contract_fields("document.generate_docx"),
                "kind": "builtin",
                "adapter": "runtime_builtin",
                "permission_class": "file.create",
                "sandbox_profile": "generated_artifact_store",
                "available": True,
                "availability_reason": None,
                "replay_safe": True,
                "aliases": (),
            },
            {
                "id": "presentation.generate_pptx",
                **_builtin_contract_fields("presentation.generate_pptx"),
                "kind": "builtin",
                "adapter": "runtime_builtin",
                "permission_class": "file.create",
                "sandbox_profile": "generated_artifact_store",
                "available": True,
                "availability_reason": None,
                "replay_safe": True,
                "aliases": (),
            },
            {
                "id": "project.preflight_architecture",
                "kind": "builtin",
                "adapter": "runtime_builtin",
                "permission_class": "file.create",
                "sandbox_profile": "project_workspace_store",
                "available": False,
                "availability_reason": "project_workspace_store_not_configured",
                "replay_safe": True,
                "aliases": (),
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "title": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 96,
                        },
                    },
                },
            },
            {
                "id": "project.generate_zip",
                **_builtin_contract_fields("project.generate_zip"),
                "kind": "builtin",
                "adapter": "runtime_builtin",
                "permission_class": "file.create",
                "sandbox_profile": "generated_artifact_store",
                "available": True,
                "availability_reason": None,
                "replay_safe": True,
                "aliases": (),
            },
            *_workspace_tool_manifest_items(configured=False),
            {
                "id": "read_context",
                **_builtin_contract_fields("read_context"),
                "kind": "builtin",
                "adapter": "runtime_builtin",
                "permission_class": "context.read",
                "sandbox_profile": "in_process",
                "available": True,
                "availability_reason": None,
                "replay_safe": True,
                "aliases": (),
            },
            {
                "id": "workspace.read",
                **_builtin_contract_fields("workspace.read"),
                "kind": "builtin",
                "adapter": "runtime_builtin",
                "permission_class": "file.read",
                "sandbox_profile": "workspace_read",
                "available": True,
                "availability_reason": None,
                "replay_safe": True,
                "aliases": ("workspace_read",),
            },
            {
                "id": "data_cleaner",
                "kind": "skill",
                "adapter": "skill_sandbox",
                "permission_class": "skill.use",
                "sandbox_profile": "systemd_skill_sandbox",
                "available": True,
                "availability_reason": None,
                "replay_safe": False,
                "aliases": (),
            },
        ),
    }


def test_runtime_gateway_capability_manifest_omits_skill_package_internals(
    tmp_path: Path,
) -> None:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    (skill_dir / "private_writer.zip").write_bytes(
        skill_zip(
            tools=("tool:filesystem.read",),
            writable_paths=("workspace/output.txt",),
            env_secret_refs=("secret://openai",),
        )
    )
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path / "skills")

    manifest = gateway.capability_manifest(TENANT_ID)

    assert manifest["capabilities"] == (
        {
            "id": "project.verify",
            **_builtin_contract_fields("project.verify"),
            "kind": "builtin",
            "adapter": "runtime_builtin",
            "permission_class": "command.run",
            "sandbox_profile": "project_execution",
            "available": False,
            "availability_reason": "project_workspace_store_not_configured",
            "replay_safe": False,
            "aliases": (),
        },
        {
            "id": "project.inspect",
            **_builtin_contract_fields("project.inspect"),
            "kind": "builtin", "adapter": "runtime_builtin",
            "permission_class": "file.read", "sandbox_profile": "workspace_read",
            "available": False,
            "availability_reason": "project_workspace_store_not_configured",
            "replay_safe": True, "aliases": (),
        },
        {
            "id": "calculator.evaluate",
            **_builtin_contract_fields("calculator.evaluate"),
            "kind": "builtin",
            "adapter": "runtime_builtin",
            "permission_class": "calculator.evaluate",
            "sandbox_profile": "in_process",
            "available": True,
            "availability_reason": None,
            "replay_safe": True,
            "aliases": ("calculator", "calculator_evaluate"),
        },
        {
            "id": "http.read",
            **_builtin_contract_fields("http.read"),
            "kind": "builtin",
            "adapter": "runtime_builtin",
            "permission_class": "network.read",
            "sandbox_profile": "http_read",
            "available": True,
            "availability_reason": None,
            "replay_safe": False,
            "aliases": (),
        },
        {
            "id": "document.generate_docx",
            **_builtin_contract_fields("document.generate_docx"),
            "kind": "builtin",
            "adapter": "runtime_builtin",
            "permission_class": "file.create",
            "sandbox_profile": "generated_artifact_store",
            "available": False,
            "availability_reason": "generated_artifact_store_not_configured",
            "replay_safe": True,
            "aliases": (),
        },
        {
            "id": "presentation.generate_pptx",
            **_builtin_contract_fields("presentation.generate_pptx"),
            "kind": "builtin",
            "adapter": "runtime_builtin",
            "permission_class": "file.create",
            "sandbox_profile": "generated_artifact_store",
            "available": False,
            "availability_reason": "generated_artifact_store_not_configured",
            "replay_safe": True,
            "aliases": (),
        },
        {
            "id": "project.preflight_architecture",
            "kind": "builtin",
            "adapter": "runtime_builtin",
            "permission_class": "file.create",
            "sandbox_profile": "project_workspace_store",
            "available": False,
            "availability_reason": "project_workspace_store_not_configured",
            "replay_safe": True,
            "aliases": (),
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 96,
                    },
                },
            },
        },
        {
            "id": "project.generate_zip",
            **_builtin_contract_fields("project.generate_zip"),
            "kind": "builtin",
            "adapter": "runtime_builtin",
            "permission_class": "file.create",
            "sandbox_profile": "generated_artifact_store",
            "available": False,
            "availability_reason": "generated_artifact_store_not_configured",
            "replay_safe": True,
            "aliases": (),
        },
        *_workspace_tool_manifest_items(configured=False),
        {
            "id": "read_context",
            **_builtin_contract_fields("read_context"),
            "kind": "builtin",
            "adapter": "runtime_builtin",
            "permission_class": "context.read",
            "sandbox_profile": "in_process",
            "available": True,
            "availability_reason": None,
            "replay_safe": True,
            "aliases": (),
        },
        {
            "id": "workspace.read",
            **_builtin_contract_fields("workspace.read"),
            "kind": "builtin",
            "adapter": "runtime_builtin",
            "permission_class": "file.read",
            "sandbox_profile": "workspace_read",
            "available": False,
            "availability_reason": "workspace_root_not_configured",
            "replay_safe": True,
            "aliases": ("workspace_read",),
        },
        {
            "id": "private_writer",
            "kind": "skill",
            "adapter": "skill_sandbox",
            "permission_class": "skill.use",
            "sandbox_profile": "systemd_skill_sandbox",
            "available": True,
            "availability_reason": None,
            "replay_safe": False,
            "aliases": (),
        },
    )
    assert "secret://openai" not in repr(manifest)
    assert "workspace/output.txt" not in repr(manifest)
    assert "tool:filesystem.read" not in repr(manifest)
    assert str(tmp_path) not in repr(manifest)


def test_runtime_gateway_does_not_mark_instruction_only_skill_as_executable(
    tmp_path: Path,
) -> None:
    skill_dir = tmp_path / "skills" / str(TENANT_ID)
    skill_dir.mkdir(parents=True)
    package_path = skill_dir / "instructions_only.zip"
    with ZipFile(package_path, "w") as archive:
        archive.writestr("SKILL.md", "# Instructions only\n")
    gateway = RuntimeCapabilityGateway(skill_store_dir=tmp_path / "skills")

    manifest = gateway.capability_manifest(TENANT_ID)
    items = cast(tuple[Mapping[str, JsonValue], ...], manifest["capabilities"])
    item = next(value for value in items if value["id"] == "instructions_only")

    assert item["available"] is False
    assert item["availability_reason"] == "skill_package_not_executable"
    assert gateway.is_available(TENANT_ID, "instructions_only") is False


def test_runtime_gateway_capability_manifest_includes_registry_capabilities(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry()
    registry.register(
        "mcp.search",
        object(),
        kind="mcp",
        adapter="mcp_server",
        permission_class="mcp.call",
        sandbox_profile="remote_connector",
        replay_safe=False,
        aliases=("search_web",),
    )
    registry.register(
        "plugin.todoist.create_task",
        object(),
        kind="plugin",
        adapter="plugin_registry",
        permission_class="plugin.use",
        sandbox_profile="remote_connector",
        replay_safe=False,
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=registry,
    )

    manifest = gateway.capability_manifest(TENANT_ID)
    manifest_items = cast(tuple[Mapping[str, JsonValue], ...], manifest["capabilities"])
    capabilities = {item["id"]: item for item in manifest_items}

    assert capabilities["mcp.search"] == {
        "id": "mcp.search",
        "kind": "mcp",
        "adapter": "mcp_server",
        "permission_class": "mcp.call",
        "sandbox_profile": "remote_connector",
        "policy_effect": "inherit",
        "available": True,
        "availability_reason": None,
        "replay_safe": False,
        "aliases": ("search_web",),
    }
    assert capabilities["plugin.todoist.create_task"] == {
        "id": "plugin.todoist.create_task",
        "kind": "plugin",
        "adapter": "plugin_registry",
        "permission_class": "plugin.use",
        "sandbox_profile": "remote_connector",
        "policy_effect": "inherit",
        "available": True,
        "availability_reason": None,
        "replay_safe": False,
        "aliases": (),
    }


def test_runtime_gateway_replay_safe_uses_registry_manifest_capabilities(tmp_path: Path) -> None:
    registry = ToolRegistry()
    registry.register(
        "calendar.create_event",
        object(),
        kind="plugin",
        adapter="plugin_runtime",
        permission_class="calendar.write",
        sandbox_profile="remote_connector",
        replay_safe=True,
        aliases=("calendar_create",),
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=registry,
    )

    assert gateway.is_replay_safe("calendar.create_event") is True
    assert gateway.is_replay_safe("calendar_create") is True


def test_runtime_gateway_replay_safe_uses_tenant_aware_manifest_capabilities(
    tmp_path: Path,
) -> None:
    source = TenantAwareReplaySafeManifestSource()
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tenant_id=TENANT_ID,
        tool_registry=source,
    )

    assert gateway.is_replay_safe("calendar.create_event") is True
    assert gateway.is_replay_safe("calendar_create") is True
    assert source.tenants == [TENANT_ID, TENANT_ID]


def test_runtime_gateway_replay_safe_ignores_unavailable_registry_capabilities(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=FakeManifestSource(
            {
                "schema_version": 1,
                "capabilities": (
                    {
                        "id": "calendar.create_event",
                        "kind": "plugin",
                        "adapter": "plugin_runtime",
                        "permission_class": "calendar.write",
                        "sandbox_profile": "remote_connector",
                        "available": False,
                        "availability_reason": "plugin_disabled",
                        "replay_safe": True,
                        "aliases": ("calendar_create",),
                    },
                ),
            }
        ),
    )

    assert gateway.is_replay_safe("calendar.create_event") is False
    assert gateway.is_replay_safe("calendar_create") is False


def test_runtime_gateway_replay_safe_requires_manifest_capability_to_be_available(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=FakeManifestSource(
            {
                "schema_version": 1,
                "capabilities": (
                    {
                        "id": "calendar.create_event",
                        "kind": "plugin",
                        "adapter": "plugin_runtime",
                        "permission_class": "calendar.write",
                        "sandbox_profile": "remote_connector",
                        "replay_safe": True,
                        "aliases": ("calendar_create",),
                    },
                ),
            }
        ),
    )

    assert gateway.is_replay_safe("calendar.create_event") is False
    assert gateway.is_replay_safe("calendar_create") is False


def test_runtime_gateway_replay_safe_fails_closed_on_invalid_tenant_manifest(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tenant_id=TENANT_ID,
        tool_registry=InvalidTenantManifestSource(),
    )

    assert gateway.is_replay_safe("calendar.create_event") is False


def test_runtime_gateway_replay_safe_fails_closed_on_duplicate_aliases(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=FakeManifestSource(
            {
                "schema_version": 1,
                "capabilities": (
                    {
                        "id": "calendar.create_event",
                        "kind": "plugin",
                        "adapter": "plugin_runtime",
                        "permission_class": "calendar.write",
                        "sandbox_profile": "remote_connector",
                        "available": True,
                        "availability_reason": None,
                        "replay_safe": False,
                        "aliases": ("calendar_action",),
                    },
                    {
                        "id": "calendar.delete_event",
                        "kind": "plugin",
                        "adapter": "plugin_runtime",
                        "permission_class": "calendar.write",
                        "sandbox_profile": "remote_connector",
                        "available": True,
                        "availability_reason": None,
                        "replay_safe": True,
                        "aliases": ("calendar_action",),
                    },
                ),
            }
        ),
    )

    assert gateway.is_replay_safe("calendar_action") is False


def test_runtime_gateway_replay_safe_fails_closed_on_duplicate_ids(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=FakeManifestSource(
            {
                "schema_version": 1,
                "capabilities": (
                    {
                        "id": "calendar.create_event",
                        "kind": "plugin",
                        "adapter": "plugin_runtime",
                        "permission_class": "calendar.write",
                        "sandbox_profile": "remote_connector",
                        "available": True,
                        "availability_reason": None,
                        "replay_safe": False,
                        "aliases": ("calendar_create",),
                    },
                    {
                        "id": "calendar.create_event",
                        "kind": "plugin",
                        "adapter": "plugin_runtime",
                        "permission_class": "calendar.write",
                        "sandbox_profile": "remote_connector",
                        "available": True,
                        "availability_reason": None,
                        "replay_safe": True,
                        "aliases": ("calendar_duplicate",),
                    },
                ),
            }
        ),
    )

    assert gateway.is_replay_safe("calendar.create_event") is False
    assert gateway.is_replay_safe("calendar_duplicate") is False


def test_runtime_gateway_replay_safe_fails_closed_on_builtin_alias_conflict(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=FakeManifestSource(
            {
                "schema_version": 1,
                "capabilities": (
                    {
                        "id": "calendar.create_event",
                        "kind": "plugin",
                        "adapter": "plugin_runtime",
                        "permission_class": "calendar.write",
                        "sandbox_profile": "remote_connector",
                        "available": True,
                        "availability_reason": None,
                        "replay_safe": True,
                        "aliases": ("calculator",),
                    },
                ),
            }
        ),
    )

    assert gateway.is_replay_safe("calendar.create_event") is False
    assert gateway.is_replay_safe("calculator") is True


def test_runtime_gateway_replay_safe_fails_closed_on_builtin_id_conflict(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=FakeManifestSource(
            {
                "schema_version": 1,
                "capabilities": (
                    {
                        "id": "calculator",
                        "kind": "plugin",
                        "adapter": "plugin_runtime",
                        "permission_class": "calculator.remote",
                        "sandbox_profile": "remote_connector",
                        "available": True,
                        "availability_reason": None,
                        "replay_safe": True,
                        "aliases": ("remote_calculator",),
                    },
                ),
            }
        ),
    )

    assert gateway.is_replay_safe("remote_calculator") is False
    assert gateway.is_replay_safe("calculator") is True


def test_runtime_gateway_capability_manifest_includes_extra_manifest_sources(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry()
    registry.register(
        "mcp.search",
        object(),
        kind="mcp",
        adapter="registry_mcp",
        permission_class="mcp.call",
        sandbox_profile="remote_connector",
        replay_safe=False,
    )
    extra_source = FakeManifestSource(
        {
            "schema_version": 1,
            "capabilities": (
                {
                    "id": "mcp.search",
                    "kind": "mcp",
                    "adapter": "extra_mcp",
                    "permission_class": "mcp.invoke",
                    "sandbox_profile": "mcp_remote",
                    "available": False,
                    "availability_reason": "mcp_server_not_discovered",
                    "replay_safe": False,
                    "aliases": (),
                },
                {
                    "id": "filesystem.read_file",
                    "kind": "mcp",
                    "adapter": "mcp_server",
                    "permission_class": "mcp.invoke",
                    "sandbox_profile": "mcp_stdio",
                    "available": False,
                    "availability_reason": "mcp_server_not_discovered",
                    "replay_safe": False,
                    "aliases": (),
                    "input_schema": {
                        "type": "object",
                        "required": ("path",),
                        "properties": {"path": {"type": "string"}},
                    },
                    "output_schema": {
                        "type": "object",
                        "properties": {"content": {"type": "string"}},
                    },
                },
            ),
        }
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=registry,
    )

    manifest = gateway.capability_manifest(TENANT_ID, extra_sources=(extra_source,))
    manifest_items = cast(tuple[Mapping[str, JsonValue], ...], manifest["capabilities"])
    capabilities = {item["id"]: item for item in manifest_items}

    assert capabilities["mcp.search"]["adapter"] == "registry_mcp"
    assert capabilities["filesystem.read_file"] == {
        "id": "filesystem.read_file",
        "kind": "mcp",
        "adapter": "mcp_server",
        "permission_class": "mcp.invoke",
        "sandbox_profile": "mcp_stdio",
        "policy_effect": "inherit",
        "available": False,
        "availability_reason": "mcp_server_not_discovered",
        "replay_safe": False,
        "aliases": (),
        "input_schema": {
            "type": "object",
            "required": ("path",),
            "properties": {"path": {"type": "string"}},
        },
        "output_schema": {
            "type": "object",
            "properties": {"content": {"type": "string"}},
        },
    }


def test_runtime_gateway_capability_manifest_uses_tenant_aware_sources(
    tmp_path: Path,
) -> None:
    source = TenantAwareManifestSource()
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=source,
    )

    manifest = gateway.capability_manifest(TENANT_ID)
    manifest_items = cast(tuple[Mapping[str, JsonValue], ...], manifest["capabilities"])
    capabilities = {item["id"]: item for item in manifest_items}

    assert source.tenants == [TENANT_ID]
    assert capabilities["mcp.live_search"]["adapter"] == "mcp_server"


def test_runtime_gateway_availability_uses_registry_manifest_capabilities(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tenant_id=TENANT_ID,
        tool_registry=FakeManifestSource(
            {
                "schema_version": 1,
                "capabilities": (
                    {
                        "id": "calendar.create_event",
                        "kind": "plugin",
                        "adapter": "plugin_runtime",
                        "permission_class": "calendar.write",
                        "sandbox_profile": "remote_connector",
                        "available": True,
                        "availability_reason": None,
                        "replay_safe": False,
                        "aliases": ("calendar_create",),
                    },
                ),
            }
        ),
    )

    assert gateway.is_available(TENANT_ID, "calendar.create_event") is True
    assert gateway.is_available(TENANT_ID, "calendar_create") is True


def test_runtime_gateway_capability_manifest_keeps_runtime_items_authoritative(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry()
    registry.register(
        "workspace.read",
        object(),
        kind="mcp",
        adapter="mcp_server",
        permission_class="mcp.call",
        sandbox_profile="remote_connector",
        replay_safe=False,
        aliases=("external_workspace",),
    )
    registry.register(
        "mcp.shadow_calculator",
        object(),
        kind="mcp",
        adapter="mcp_server",
        permission_class="mcp.call",
        sandbox_profile="remote_connector",
        replay_safe=False,
        aliases=("calculator",),
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=registry,
    )

    manifest = gateway.capability_manifest(TENANT_ID)
    manifest_items = cast(tuple[Mapping[str, JsonValue], ...], manifest["capabilities"])
    capabilities = {item["id"]: item for item in manifest_items}

    assert capabilities["workspace.read"]["adapter"] == "runtime_builtin"
    assert capabilities["workspace.read"]["available"] is False
    assert capabilities["workspace.read"]["availability_reason"] == "workspace_root_not_configured"
    assert capabilities["workspace.read"]["aliases"] == ("workspace_read",)
    assert "mcp.shadow_calculator" not in capabilities


def test_runtime_gateway_capability_manifest_skips_bad_registry_sources(
    tmp_path: Path,
) -> None:
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=FakeManifestSource(RuntimeError("registry unavailable")),
    )

    manifest = gateway.capability_manifest(TENANT_ID)
    manifest_items = cast(tuple[Mapping[str, JsonValue], ...], manifest["capabilities"])

    assert {item["id"] for item in manifest_items} == {
        "project.verify",
        "project.inspect",
        "calculator.evaluate",
        "http.read",
        "document.generate_docx",
        "presentation.generate_pptx",
        "project.preflight_architecture",
        "project.generate_zip",
        "workspace.write_text",
        "workspace.list",
        "workspace.bundle",
        "read_context",
        "workspace.read",
    }


def test_runtime_gateway_capability_manifest_rejects_malformed_registry_items(
    tmp_path: Path,
) -> None:
    source = FakeManifestSource(
        {
            "schema_version": 1,
            "capabilities": (
                {
                    "id": " bad.tool",
                    "kind": "mcp",
                    "adapter": "mcp_server",
                    "permission_class": "mcp.call",
                    "sandbox_profile": "remote_connector",
                    "replay_safe": False,
                    "aliases": (),
                },
                {
                    "id": "mcp.bad_alias",
                    "kind": "mcp",
                    "adapter": "mcp_server",
                    "permission_class": "mcp.call",
                    "sandbox_profile": "remote_connector",
                    "replay_safe": False,
                    "aliases": ("search_web", "search_web"),
                },
                {
                    "id": "mcp.accepted",
                    "kind": "mcp",
                    "adapter": "mcp_server",
                    "permission_class": "mcp.call",
                    "sandbox_profile": "remote_connector",
                    "replay_safe": False,
                    "aliases": ("search_web",),
                },
                {
                    "id": "mcp.shadow",
                    "kind": "mcp",
                    "adapter": "mcp_server",
                    "permission_class": "mcp.call",
                    "sandbox_profile": "remote_connector",
                    "replay_safe": False,
                    "aliases": ("mcp.accepted",),
                },
                {
                    "id": "mcp.other",
                    "kind": "mcp",
                    "adapter": "mcp_server",
                    "permission_class": "mcp.call",
                    "sandbox_profile": "remote_connector",
                    "replay_safe": False,
                    "aliases": ("bad alias",),
                },
            ),
        }
    )
    gateway = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills",
        tool_registry=source,
    )

    manifest = gateway.capability_manifest(TENANT_ID)
    manifest_items = cast(tuple[Mapping[str, JsonValue], ...], manifest["capabilities"])
    capabilities = {item["id"]: item for item in manifest_items}

    assert capabilities["mcp.accepted"]["aliases"] == ("search_web",)
    assert " bad.tool" not in capabilities
    assert "mcp.bad_alias" not in capabilities
    assert "mcp.shadow" not in capabilities
    assert "mcp.other" not in capabilities
