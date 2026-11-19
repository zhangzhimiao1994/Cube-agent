"""Derived-catalog caller regression, not a Linux/PG qualification proof.

Only OS/DB IO is replaced. The real planner, collector catalog/settings/secret
checks and inventory comparisons run. Genesis ancestry deliberately stays old.
"""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agent_hub.config.schema import PlatformConfig
from agent_hub.qualification import collector, configuration
from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical, sha256
from agent_hub.qualification.provenance import VerifiedAncestry
from agent_hub.qualification.requalification import plan_requalification
from agent_hub.qualification.store import InstallationPolicy, parse_policy, policy_document
from agent_hub.runtime import review_assembly
from agent_hub.runtime.review_assembly import catalog_fingerprint

from .test_requalification import NEW_REF, fixture


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_base", "expected"),
    [
        ("https://api.deepseek.com", True),
        ("https://api.deepseek.com/v1", True),
        ("https://api.deepseek.com/v1/unexpected", False),
        ("https://unrelated.example/v1", False),
    ],
)
async def test_next_native_collector_consumes_derived_catalog_not_genesis_pin(
    monkeypatch: pytest.MonkeyPatch, api_base: str, expected: bool,
) -> None:
    base, catalog, settings, old_evidence, live = fixture()
    catalog["models"]["deepseek"]["deployments"][0]["api_base"] = api_base
    live["catalog_document"]["models"]["deepseek"]["deployments"][0]["api_base"] = api_base
    catalog_sha = catalog_fingerprint(PlatformConfig.model_validate(catalog))
    evidence = json.loads(old_evidence)
    evidence["billing_contracts"][0]["catalog_sha256"] = catalog_sha
    old_evidence = _canonical(evidence)
    resources = {"fixture.py": "4" * 64}
    dependencies = {root + "/x.py": "5" * 64 for root in (
        ".venv/lib/python3.12/site-packages", ".litellm-venv/lib/python3.12/site-packages")}
    base = replace(base, identity=replace(base.identity,
        catalog=catalog_sha, provider_contracts=sha256(_canonical(evidence["billing_contracts"])),
        source=sha256(_canonical(resources)), resources=sha256(_canonical(resources)),
        dependencies=sha256(_canonical(dependencies)),
        configuration=sha256(_canonical(dict(base.configuration_files)))),
        dependency_files=dependencies)
    live["current_effective_policy"] = base
    live["current_policy_sha256"] = sha256(_canonical(policy_document(base)))
    live["control"]["policy_sha256"] = live["current_policy_sha256"]
    live["catalog_version"] = 2
    live["catalog_document"]["models"]["deepseek"]["deployments"][0]["credential_ref"] = NEW_REF
    live["catalog_document"]["agents"][0]["prompt"] = "new approved prompt"
    live["secret_fingerprints"][NEW_REF] = "9" * 64
    plan = plan_requalification(base, catalog, settings, live, old_evidence)
    policy = parse_policy(plan.policy_raw)
    now = datetime.now(UTC)
    manifest = _canonical({"version": 1, "generation": 2, "previous_sha256": "a" * 64,
        "policy_sha256": plan.policy_sha256, "state": "ACTIVE", "evidence_sha256": "b" * 64,
        "issued_at": now.isoformat(), "valid_until": (now + timedelta(hours=6)).isoformat(),
        "identity": asdict(policy.identity)})

    class Store:
        def effective_installation(self) -> tuple[InstallationPolicy, str]:
            return policy, plan.policy_sha256

        def read_manifest(self) -> bytes:
            return manifest

    class Namespace:
        def __init__(self, path: Path) -> None:
            pass

        @contextmanager
        def held(self) -> Iterator[int]:
            yield 123  # Test-only descriptor; no real Root operation.

    class Result:
        def one(self) -> SimpleNamespace:
            return SimpleNamespace(version=2, document=live["catalog_document"])

        def scalar_one(self) -> object:
            return live["system_settings"]

    class Session:
        async def execute(self, statement: object) -> Result:
            return Result()

        async def scalar(self, statement: object) -> str:
            return "9" * 64

    observed_frames: list[str] = []

    async def assert_live(frame: collector.PGIdentityFrame) -> None:
        observed_frames.append(frame.policy_sha256)

    link = os.stat_result((stat.S_IFLNK | 0o777, 1, 1, 1, 0, 0, 0, 1, 1, 1))

    def link_stat(name: str, *, dir_fd: int, follow_symlinks: bool) -> os.stat_result:
        return link

    def readlink(name: str, *, dir_fd: int) -> str:
        return str(policy.release)

    def inventory(root: Path) -> dict[str, str]:
        return {"x.py": "5" * 64} if root.name == "site-packages" else resources

    monkeypatch.setattr(collector, "RootFileStore", Store)
    monkeypatch.setattr(collector, "RootNamespace", Namespace)
    monkeypatch.setattr(collector, "os", SimpleNamespace(stat=link_stat, readlink=readlink))
    monkeypatch.setattr(collector, "inventory", inventory)
    monkeypatch.setattr(collector.PGIdentityFrame, "assert_live", assert_live)
    monkeypatch.setattr(review_assembly, "runtime_source_fingerprint", lambda: policy.identity.runtime)
    monkeypatch.setattr(configuration, "full_configuration_snapshot", lambda: object())
    monkeypatch.setattr(configuration, "project_stable", lambda value: dict(policy.configuration_files))
    frame = collector.PGIdentityFrame(cast(AsyncSession, Session()), plan.epoch,
                                     plan.policy_sha256, 1, 1, object())
    metadata = {"official_endpoint": True, "metadata_patch_eligible": True,
                "catalog_after_sha256": base.identity.catalog, "deployment_after_sha256": "c" * 64}
    ancestry = cast(VerifiedAncestry, SimpleNamespace(observation={
        "sections": {"catalog": {"metadata": metadata}}}))
    live_collector = collector.NativeLiveCollector(policy, ancestry)
    if not expected:
        with pytest.raises(QualificationUnavailable, match="^collector_provider_changed$"):
            await live_collector.collect(frame)
        return
    result = await live_collector.collect(frame)
    sections = cast(dict[str, object], result["sections"])
    section = cast(dict[str, object], sections["catalog"])
    observed = cast(dict[str, object], section["metadata"])
    model = PlatformConfig.model_validate(live["catalog_document"])
    assert observed["catalog_after_sha256"] == policy.identity.catalog != base.identity.catalog
    assert observed["deployment_after_sha256"] == sha256(_canonical(
        model.models["deepseek"].deployments[0].model_dump(mode="json")))
    assert observed_frames == [plan.policy_sha256, plan.policy_sha256]
