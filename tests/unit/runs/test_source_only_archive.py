import json
from pathlib import Path
from typing import cast
from uuid import uuid4
from zipfile import ZipFile

import pytest

from agent_hub.capabilities.runtime import RuntimeCapabilityGateway
from agent_hub.domain.runs import TaskMode
from agent_hub.files.workspace import ProjectWorkspaceStore
from agent_hub.models.types import ModelResponse, TokenUsage
from agent_hub.runs.service import _project_delivery_assessment
from agent_hub.runtime.contracts import EventKind, JsonValue, TaskContext
from agent_hub.runtime.direct import DirectRuntime
from tests.contracts.test_runtime_contract import FakeGateway
from tests.unit.capabilities.test_scoped_read import FakeRunRepository, stored_run
from tests.unit.runtime.test_direct_project_verification import Model, batch, context, runner


@pytest.mark.parametrize(("instruction", "source_only"), [
    ("ZIP 里只放这几个文件。", True),
    ("请把这五个文件单独打包。", True),
    ("Zip only the listed files.", True),
    ("The ZIP should contain only the listed files.", True),
    ("Only zip the specified files.", True),
    ("Include only these files in the output archive.", True),
    ("交付 ZIP，只收录清单中的文件。", True),
    ("输入 ZIP 里只放这几个文件。请打包整个工作区。", False),
    ("请把这五个文件单独测试，再打包整个项目。", False),
    ("Do not zip only the listed files.", False),
    ("The input archive should contain only the listed files. Build the whole project.", False),
    ("Read only the listed files and zip the entire project.", False),
    ("输出格式只要 ZIP，保留所有内容。", False),
    ("输入材料仅含上述五个文件，交付可下载 ZIP。", False),
    ("交付仅含上述五个文件的 ZIP，其中包括 DELIVERY_MANIFEST.json。", False),
    ("交付可下载 ZIP，不含其他文件。", True),
    ("不要交付仅含上述五个文件的 ZIP。", False),
    ('输入示例：“交付仅含上述五个文件的 ZIP。”', False),
])
def test_archive_scope(instruction: str, source_only: bool) -> None:
    route = _project_delivery_assessment("请构建采购 CLI 项目。" + instruction)
    assert route is not None
    assert route.get("source_only_archive", False) is source_only


@pytest.mark.parametrize("instruction", [
    "ZIP 里只放 `README.md`、src/Main.cjs。",
    "Zip only README.md and src/Main.cjs.",
    "交付文件清单：\n- README.md\n- src/Main.cjs\n请单独打包，不含其他文件。",
])
def test_named_archive_list_preserves_paths(instruction: str) -> None:
    route = _project_delivery_assessment("请构建项目。" + instruction)
    assert route and route["archive_paths"] == ("README.md", "src/Main.cjs")


@pytest.mark.parametrize(("source_only", "has_original_map"), [
    (True, True), (True, False), (False, False),
], ids=["explicit-original-files", "run-written-files", "default-manifest"])
async def test_delivery_zip_members(tmp_path: Path, source_only: bool, has_original_map: bool) -> None:
    instruction = "请构建采购 CLI 项目。通过后使用 workspace.bundle "
    instruction += "交付仅含上述五个文件的可下载 ZIP。" if source_only else "交付可下载 ZIP。"
    tenant, run = uuid4(), uuid4()
    files = {name: name for name in (
        "ACCEPTANCE.json", "README.md", "package.json", "src/ledger.cjs", "tests/ledger.test.cjs",
    )}
    manifest = "DELIVERY_MANIFEST.json"
    workspace = tmp_path / "workspaces"
    # Resuming an existing workspace can leave a manifest from a previous delivery.
    ProjectWorkspaceStore(workspace).write_bytes(
        tenant, "purchase", "main", manifest, b"{}", "application/json",
    )
    old = ProjectWorkspaceStore(workspace).write_bytes(
        tenant, "purchase", "main", "old_business.txt", b"still here", "text/plain",
    )
    model_files = files.copy()
    if has_original_map:
        instruction += "\n" + json.dumps(files)
        preserved = model_files.pop("README.md")
        ProjectWorkspaceStore(workspace).write_bytes(
            tenant, "purchase", "main", "README.md", preserved.encode(), "text/plain",
        )
        model_files["scratch.txt"] = "intermediate"
    route = _project_delivery_assessment(instruction)
    assert route is not None
    generated = tmp_path / "generated"
    capabilities = RuntimeCapabilityGateway(
        skill_store_dir=tmp_path / "skills", project_workspace_dir=workspace,
        generated_artifact_dir=generated, run_repository=FakeRunRepository(
            stored_run(tenant=tenant, run=run, project_id="purchase", session="main"),
        ),
    )
    # This archive fixture uses synthetic source text and has no executor receipt.
    capabilities._project_executor_configured = False
    model = FakeGateway(ModelResponse(
        text=json.dumps({"workspace_bundle": {"files": model_files}}), usage=TokenUsage(100, 80, 180),
    ))
    runtime = DirectRuntime(model, logical_model="main", capability_gateway=capabilities)
    task = TaskContext(
        tenant_id=tenant, run_id=run, mode=TaskMode.DIRECT, request=instruction,
        timeout_seconds=60, token_budget=50_000, routing_decision=cast(dict[str, JsonValue], route),
    )
    assert EventKind.RUNTIME_COMPLETED in [event.kind async for event in runtime.run(task)]
    (bundle,) = (generated / str(tenant) / str(run)).glob("*/*.zip")
    with ZipFile(bundle) as archive:
        expected = list(files) if source_only else [*files, manifest, old.path]
        assert sorted(archive.namelist()) == sorted(expected)
        for path, content in files.items():
            assert archive.read(path) == content.encode()
        if not source_only:
            assert json.loads(archive.read(manifest))["run_id"] == str(run)
    assert (workspace / str(tenant) / "projects/purchase/sessions/main" / old.path).read_bytes() == b"still here"


@pytest.mark.parametrize("selection", ["named-files", "intentional-batches", "baseline-plus-new"])
async def test_test_first_archive_keeps_intended_outputs(tmp_path: Path, selection: str) -> None:
    original = {
        "main.py": "import runpy\nfrom pathlib import Path\nrunpy.run_path(str(Path(__file__).parent / 'tests/test_value.py'))\n",
        "value.py": "value = 1\n",
        "tests/test_value.py": "from value import value\n",
    }
    checks = original["tests/test_value.py"] + "assert value == 2, 'baseline value differs'\n"
    request = "构建项目，先写测试，保留原实现，依据失败修复。新增 notes.txt。"
    expected = {*original, "notes.txt"}
    if selection == "named-files":
        request += "仅打包 main.py、value.py、tests/test_value.py、notes.txt。"
    else:
        request += "交付可下载 ZIP，不含其他文件。"
    if selection == "baseline-plus-new":
        request += "\n" + json.dumps(original)
    route = _project_delivery_assessment(request)
    assert route and route["source_only_archive"] is True
    ctx = context(request=request, routing_decision={**context().routing_decision, **route})
    repair = {"value.py": "value = 2\n", "notes.txt": "new output\n"}
    if selection == "intentional-batches":
        repair["main.py"] = original["main.py"]  # an explicitly returned, unchanged attachment
    model = Model(batch({"tests/test_value.py": checks}), batch(repair))
    runtime, backend, _, _ = runner(tmp_path, ctx, model)
    preset = {"old_business.txt": "still here", "DELIVERY_MANIFEST.json": "{}"}
    if selection != "baseline-plus-new":
        preset.update(original)
    for name, content in preset.items():
        target = backend.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode())
    events = [event async for event in runtime.run(ctx)]
    assert events[-1].kind is EventKind.RUNTIME_COMPLETED
    assert [result.exit_code for result in backend.process_results] == [1, 0]
    (bundle,) = (tmp_path / "generated" / str(ctx.tenant_id) / str(ctx.run_id)).glob("*/*.zip")
    with ZipFile(bundle) as archive:
        assert sorted(archive.namelist()) == sorted(expected)
        assert archive.read("notes.txt") == repair["notes.txt"].encode()
    assert (backend.root / "old_business.txt").read_text() == "still here"


async def test_named_archive_preserves_old_workspace_under_replace_policy(tmp_path: Path) -> None:
    request = "构建项目。仅打包 README.md、src/main.js。"
    route = _project_delivery_assessment(request)
    assert route is not None
    ctx = context(request=request, routing_decision={**route, "replace_workspace_files": True})
    # This complete batch normally enables workspace.prune for a replacement run.
    outputs = {path: path for path in ("package.json", "README.md", "IMPLEMENTATION_PLAN.md",
                                        "VERIFICATION.md", "src/main.js", "tests/main.test.js")}
    runtime, backend, _, _ = runner(tmp_path, ctx, Model(batch(outputs)))
    backend.availability = False
    backend.require_verified_bundle = False
    backend._project_executor_configured = False
    backend.root.mkdir(parents=True)
    old = backend.root / "old_business.txt"
    old.write_bytes(b"retain")
    events = [event async for event in runtime.run(ctx)]
    assert events[-1].kind is EventKind.RUNTIME_COMPLETED
    (bundle,) = (tmp_path / "generated" / str(ctx.tenant_id) / str(ctx.run_id)).glob("*/*.zip")
    with ZipFile(bundle) as archive:
        assert sorted(archive.namelist()) == ["README.md", "src/main.js"]
    assert "workspace.prune" not in backend.calls
    assert old.read_bytes() == b"retain"
