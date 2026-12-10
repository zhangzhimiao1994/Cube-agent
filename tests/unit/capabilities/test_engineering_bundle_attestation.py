"""Bundle attestation comes from checked ZIP bytes, never model parameters."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from zipfile import ZipFile

import pytest

from agent_hub.capabilities.runtime import RuntimeCapabilityError
from tests.unit.capabilities.test_project_verification import Executor, gateway, verify
from tests.unit.capabilities.test_scoped_read import RUN, TENANT, project_path, write_file


async def test_real_verified_bundle_attests_exact_receipt_and_source(tmp_path: Path) -> None:
    backend = gateway(tmp_path, Executor())
    write_file(tmp_path / "projects", f"{project_path()}/protected.test.js", "original test")
    verified = await verify(backend)
    receipt = verified["verification"]
    assert isinstance(receipt, Mapping)
    bundle = await backend.execute(tenant_id=TENANT, run_id=RUN, actor="engineer", name="workspace.bundle",
                                   arguments={}, idempotency_key="attested-bundle")
    assert bundle["verification_source_sha256"] == receipt["source_sha256"]
    assert bundle["verification_receipt_sha256"] == hashlib.sha256(json.dumps(
        receipt, default=dict, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")).hexdigest()
    assert (tmp_path / "projects" / project_path() / "protected.test.js").read_text() == "original test"


async def test_failure_invalidates_old_attestation(tmp_path: Path) -> None:
    executor = Executor()
    backend = gateway(tmp_path, executor)
    await verify(backend)
    executor.failed = True
    with pytest.raises(RuntimeCapabilityError):
        await verify(backend)
    with pytest.raises(RuntimeCapabilityError, match="verification required"):
        await backend.execute(tenant_id=TENANT, run_id=RUN, actor="engineer", name="workspace.bundle",
                              arguments={}, idempotency_key="failed-attestation")


async def test_selected_bundle_binds_subset_and_keeps_full_verification(tmp_path: Path) -> None:
    backend = gateway(tmp_path, Executor())
    root = tmp_path / "projects"
    write_file(root, f"{project_path()}/old_business.txt", "private old file")
    receipt = (await verify(backend))["verification"]
    assert isinstance(receipt, Mapping)
    delivered = await backend.execute(tenant_id=TENANT, run_id=RUN, actor="engineer",
                                      name="workspace.bundle", arguments={"archive_paths": ("package.json",)},
                                      idempotency_key="only-package")
    assert delivered["verification_source_sha256"] == receipt["source_sha256"]
    assert delivered["verification_receipt_sha256"] == hashlib.sha256(json.dumps(
        receipt, default=dict, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")).hexdigest()
    (path,) = (tmp_path / "artifacts" / str(TENANT) / str(RUN)).glob("*/*.zip")
    with ZipFile(path) as archive:
        (entry,) = archive.infolist()
        assert entry.filename == "package.json"
        prefix = b"x\0" if (entry.external_attr >> 16) & 0o111 else b"f\0"
        member_hash = hashlib.sha256(prefix + archive.read(entry)).hexdigest()
    subset = hashlib.sha256(json.dumps(
        {"package.json": member_hash}, separators=(",", ":"),
    ).encode("ascii")).hexdigest()
    assert delivered["archive_source_sha256"] == subset != receipt["source_sha256"]
    artifact, inventory, files = delivered["file"], delivered["archive_inventory"], delivered["workspace_files"]
    assert isinstance(artifact, Mapping) and delivered["bundle_download_url"] == artifact["download_url"]
    assert isinstance(inventory, Mapping) and inventory["member_count"] == 1
    assert isinstance(files, tuple) and len(files) == 1
    assert isinstance(files[0], Mapping) and files[0]["path"] == "package.json"
    assert (root / project_path() / "old_business.txt").read_text() == "private old file"

    # Even mutation of an excluded file invalidates the whole-workspace receipt.
    write_file(root, f"{project_path()}/old_business.txt", "changed after verify")
    with pytest.raises(RuntimeCapabilityError):
        await backend.execute(tenant_id=TENANT, run_id=RUN, actor="engineer", name="workspace.bundle",
                              arguments={"archive_paths": ("package.json",)}, idempotency_key="stale-subset")
    assert list((tmp_path / "artifacts" / str(TENANT) / str(RUN)).glob("*/*.zip")) == [path]


@pytest.mark.parametrize("paths", [[], ["package.json", "package.json"], ["missing.txt"], ["../old_business.txt"]])
async def test_invalid_archive_paths_do_not_publish(tmp_path: Path, paths: list[str]) -> None:
    backend = gateway(tmp_path, Executor())
    await verify(backend)
    with pytest.raises(RuntimeCapabilityError):
        await backend.execute(tenant_id=TENANT, run_id=RUN, actor="engineer", name="workspace.bundle",
                              arguments={"archive_paths": tuple(paths)}, idempotency_key="invalid-paths")
    assert not list((tmp_path / "artifacts").rglob("*.zip"))
