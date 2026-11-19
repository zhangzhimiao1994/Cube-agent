from __future__ import annotations

import copy
import importlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from uuid import UUID

import pytest

pytestmark = pytest.mark.integration

from agent_hub.qualification.issuance import Claim
from agent_hub.qualification.lifecycle import (
    Identity,
    QualificationUnavailable,
    _canonical,
    parse_manifest,
    sha256,
)
from agent_hub.qualification.maintenance import MaintenanceService
from agent_hub.qualification.provenance import OriginalChainVerifier, VerifiedAncestry
from agent_hub.qualification.store import InstallationPolicy

from .archive_fixture import ARCHIVE


class Archive:
    """Read actual historical bytes, not a Linux/root or fresh-observation proof."""

    def __init__(self) -> None:
        path = ARCHIVE / "fresh-materials-de9f08de4962437bb15dfd8baf84f8d0/issuer-request.json"
        self.request_raw = path.read_bytes()
        self.request = cast(dict[str, Any], json.loads(self.request_raw))
        self.artifacts = dict(self.request["artifacts"])
        self.artifacts[sha256(self.request_raw)] = str(path)
        self.codes = {p.name: p for p in (ARCHIVE / "issuer").glob("*.py")}

    def code(self, name: str) -> bytes:
        return self.codes[name].read_bytes()

    def blob(self, digest: str) -> bytes:
        raw = Path(self.artifacts[digest]).read_bytes()
        assert sha256(raw) == digest
        return raw


@pytest.fixture(scope="module")
def archived() -> tuple[VerifiedAncestry, InstallationPolicy, bytes]:
    repo = Archive()
    request = repo.request
    source = json.loads(repo.blob(request["source_index"]["sha256"]))
    observation = json.loads(repo.blob(request["observation"]["sha256"]))
    catalog = observation["sections"]["catalog"]["metadata"]
    identity = Identity(
        source="a" * 64, runtime=source["runtime_source_sha256"], resources="b" * 64,
        dependencies="c" * 64, configuration="d" * 64,
        catalog=catalog["catalog_after_sha256"], settings="e" * 64,
        provider_contracts="f" * 64, provenance="1" * 64,
    )
    pins = {name: request[key]["sha256"] for key, name in (
        ("source_index", "source-index.json"), ("review_index", "review-index.json"),
        ("native_index", "native-index.json"),
    )}
    pins["issuer-request.json"] = sha256(repo.request_raw)
    policy = InstallationPolicy(
        revision=request["revision"], tree="2" * 40,
        release_stamp=Path(observation["plan_candidate"]["release_path"]).name,
        identity=identity, tenant_id=UUID(observation["plan_candidate"]["tenant_id"]),
        catalog_version=1, approval_review_sha256="3" * 64,
        secret_fingerprints={"fixture": "4" * 64}, max_lifetime_seconds=3600,
        observation_max_age_seconds=30, renew_before_seconds=600,
        source_files={"fixture.py": "5" * 64}, resource_files={"fixture.js": "6" * 64},
        dependency_files={"fixture.lock": "7" * 64}, configuration_files={"fixture": "8" * 64},
        provenance_files=pins,
        issuer_code={name: sha256(path.read_bytes()) for name, path in repo.codes.items()},
    )
    ancestry = OriginalChainVerifier(repo, policy).verify()
    old = (ARCHIVE / "baseline-review-evidence.json").read_bytes()
    return ancestry, policy, old


def api() -> ModuleType:
    try:
        return importlib.import_module("agent_hub.qualification.issuer")
    except ModuleNotFoundError:
        pytest.fail("actual online issuer missing")


def inputs(
    ancestry: VerifiedAncestry, policy: InstallationPolicy, old: bytes,
) -> tuple[Claim, dict[str, object]]:
    now = datetime.now(UTC)
    manifest = _canonical({
        "version": 1, "generation": 1, "previous_sha256": None,
        "policy_sha256": "9" * 64, "state": "ACTIVE", "evidence_sha256": sha256(old),
        "issued_at": (now - timedelta(days=1)).isoformat(),
        "valid_until": json.loads(old)["valid_until"], "identity": asdict(policy.identity),
    })
    claim = Claim("a" * 32, manifest, "9" * 64, 7, now, now + timedelta(seconds=3600))
    observation: dict[str, object] = {
        "schema": "review-activation-observation-v1", "origin": "linux_readonly", "frozen": False,
        "observed_at": now.isoformat(), "epoch": 7, "policy_sha256": claim.policy_sha256,
        "manifest_sha256": claim.expected_manifest_sha256, "identity": asdict(policy.identity),
        "plan_candidate": copy.deepcopy(ancestry.observation["plan_candidate"]),
        "sections": {"catalog": copy.deepcopy(ancestry.observation["sections"]["catalog"])},
    }
    return claim, observation


def test_original_renderer_keeps_native_checks_and_only_renews_expiry(
    archived: tuple[VerifiedAncestry, InstallationPolicy, bytes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    ancestry, policy, old = archived
    claim, observation = inputs(ancestry, policy, old)
    monkeypatch.setattr(q, "_root_context", lambda p, c: old)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("old operational idle entry must not run online")

    monkeypatch.setattr(ancestry.normal, "field_blockers", forbidden)
    monkeypatch.setattr(ancestry.normal, "render_records", forbidden)
    monkeypatch.setattr(ancestry.normal, "assemble", forbidden)
    original_code = ancestry.original.render_records.__code__
    result = q.OnlineIssuer(ancestry, policy).issue(claim, observation)
    assert result["status"] == "EVIDENCE_RENDERED_NOT_INSTALLED"
    assert result["blockers"] == []
    assert result["records"]["evidence"] == {
        **json.loads(old), "valid_until": claim.valid_until.isoformat(),
    }
    assert result["records"]["native_record"]["checks"] == sorted(ancestry.original.CHECKS)
    assert ancestry.original.render_records.__code__ is original_code
    assert "database" not in cast(dict[str, object], observation["sections"])


def test_boolean_fence_is_not_root_authority(
    archived: tuple[VerifiedAncestry, InstallationPolicy, bytes],
) -> None:
    q = api()
    ancestry, policy, old = archived
    claim, observation = inputs(ancestry, policy, old)
    observation["fenced"] = True
    with pytest.raises(QualificationUnavailable):
        q.OnlineIssuer(ancestry, policy).issue(claim, observation)


@pytest.mark.parametrize("change", ["stale", "future", "identity", "epoch", "catalog"])
def test_online_observation_cannot_substitute_stale_or_changed_identity(
    archived: tuple[VerifiedAncestry, InstallationPolicy, bytes],
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    q = api()
    ancestry, policy, old = archived
    claim, observation = inputs(ancestry, policy, old)
    monkeypatch.setattr(q, "_root_context", lambda p, c: old)
    if change in {"stale", "future"}:
        seconds = -31 if change == "stale" else 60
        observation["observed_at"] = (claim.issued_at + timedelta(seconds=seconds)).isoformat()
    elif change == "identity":
        observation["identity"] = {**asdict(policy.identity), "runtime": "0" * 64}
    elif change == "epoch":
        observation["epoch"] = True
    else:
        sections = copy.deepcopy(cast(dict[str, Any], observation["sections"]))
        sections["catalog"]["metadata"]["catalog_after_sha256"] = "0" * 64
        observation["sections"] = sections
    with pytest.raises(QualificationUnavailable):
        q.OnlineIssuer(ancestry, policy).issue(claim, observation)


def test_live_issue_rechecks_actual_native_ancestry(
    archived: tuple[VerifiedAncestry, InstallationPolicy, bytes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    ancestry, policy, old = archived
    claim, observation = inputs(ancestry, policy, old)
    monkeypatch.setattr(q, "_root_context", lambda p, c: old)

    def failed(*args: object) -> None:
        raise RuntimeError("private-provider-secret")

    monkeypatch.setattr(ancestry.normal, "chain", failed)
    with pytest.raises(QualificationUnavailable, match="^online_issuance_rejected$"):
        q.OnlineIssuer(ancestry, policy).issue(claim, observation)


class CycleIO:
    """Local service boundary only; does not emulate root ownership or PG locks."""

    def __init__(self, current: bytes, evidence: bytes) -> None:
        self.current_raw = current
        self.head: bytes | None = None
        self.pub: bytes | None = None
        self.evidence_files = {sha256(evidence): evidence}
        self.results: dict[str, bytes] = {}
        self.audit: list[bytes] = []
        self.in_frame = False
        self.fail_before_journal = False

    def current(self) -> bytes:
        assert self.in_frame
        return self.current_raw

    def issuance(self) -> bytes | None:
        assert self.in_frame
        return self.head

    def write_issuance(self, raw: bytes) -> None:
        assert self.in_frame
        self.audit.append(raw)
        self.head = raw

    def has_issuance_audit(self, raw: bytes) -> bool:
        assert self.in_frame
        return raw in self.audit

    def save_result(self, operation_id: str, raw: bytes) -> None:
        assert self.in_frame and operation_id not in self.results
        self.results[operation_id] = raw

    def read_result(self, operation_id: str) -> bytes | None:
        assert self.in_frame
        return self.results.get(operation_id)

    def journal(self) -> bytes | None:
        assert self.in_frame
        return self.pub

    def write_journal(self, raw: bytes) -> None:
        assert self.in_frame
        if self.fail_before_journal and json.loads(raw)["phase"] == "PREPARED":
            raise OSError("private-journal-write-fault")
        self.pub = raw

    def publish_evidence(self, digest: str, raw: bytes) -> None:
        assert self.in_frame and digest not in self.evidence_files
        self.evidence_files[digest] = raw

    def evidence(self, digest: str) -> bytes:
        assert self.in_frame
        return self.evidence_files[digest]

    def replace_current(self, expected: bytes, new: bytes) -> None:
        assert self.in_frame and self.current_raw == expected
        self.current_raw = new


class LocalFrame:
    epoch = 7
    policy_sha256 = "9" * 64


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_lifetime", [3600, 21600], ids=["ttl3600", "ttl21600"])
@pytest.mark.parametrize("crash_before_journal", [False, True], ids=["generations", "prejournal-same-operation"])
async def test_actual_service_and_original_issuer_renew_second_and_third_generations(
    archived: tuple[VerifiedAncestry, InstallationPolicy, bytes], monkeypatch: pytest.MonkeyPatch,
    crash_before_journal: bool,
    policy_lifetime: int,
) -> None:
    """Mock only clock/root/frame I/O, run real service/ledger/issuer/publisher."""
    q = api()
    maintenance = importlib.import_module("agent_hub.qualification.maintenance")
    ancestry, policy, old = archived
    policy = replace(policy, max_lifetime_seconds=policy_lifetime)
    initial, template = inputs(ancestry, policy, old)
    io = CycleIO(initial.expected_manifest, old)
    now = [initial.issued_at]

    class Clock:
        @staticmethod
        def now(zone: object) -> datetime:
            assert zone is UTC
            return now[0]

    monkeypatch.setattr(maintenance, "datetime", Clock)
    monkeypatch.setattr(q, "datetime", Clock)

    @asynccontextmanager
    async def frame() -> AsyncIterator[LocalFrame]:
        assert not io.in_frame
        io.in_frame = True
        try:
            yield LocalFrame()
        finally:
            io.in_frame = False

    def root_read(actual_policy: InstallationPolicy, claim: Claim) -> bytes:
        assert actual_policy == policy and io.in_frame
        assert io.head is not None
        head = json.loads(io.head)
        assert head["phase"] == "CLAIMED" and head["claim"] == claim.document()
        assert claim.expected_manifest == io.current()
        return io.evidence(parse_manifest(io.current()).evidence_sha256)

    monkeypatch.setattr(q, "_root_context", root_read)

    class Collector:
        async def collect(self, held: object) -> dict[str, object]:
            assert isinstance(held, LocalFrame) and io.in_frame
            observation = copy.deepcopy(template)
            observation["manifest_sha256"] = sha256(io.current())
            observation["observed_at"] = now[0].isoformat()
            return observation

    class CountingIssuer:
        def __init__(self) -> None:
            self.operations: list[str] = []

        def issue(self, claim: Claim, observation: dict[str, object]) -> dict[str, object]:
            self.operations.append(claim.operation_id)
            return cast(dict[str, object], q.OnlineIssuer(ancestry, policy).issue(claim, observation))

    issuer = CountingIssuer()
    service = MaintenanceService(io, policy, "9" * 64, frame, Collector(), issuer)
    for generation in (2, 3, 4):
        previous = io.current_raw
        if crash_before_journal and generation == 3:
            io.fail_before_journal = True
            with pytest.raises(QualificationUnavailable, match="publication_unknown"):
                await service.run()
            assert io.current_raw == previous and io.head is not None
            pending = json.loads(io.head)
            assert pending["phase"] == "PREPARED"
            assert pending["claim"]["operation_id"] == issuer.operations[-1]
            assert len(issuer.operations) == generation - 1
            io.fail_before_journal = False
        assert await service.run() == "COMMITTED"
        current = parse_manifest(io.current_raw)
        assert current.generation == generation and current.previous_sha256 == sha256(previous)
        assert current.policy_sha256 == "9" * 64 and current.identity == policy.identity
        assert (current.valid_until - current.issued_at).total_seconds() == policy_lifetime
        assert io.head is not None and io.pub is not None
        head, publication = json.loads(io.head), json.loads(io.pub)
        assert head["phase"] == "COMPLETED"
        assert head["claim"]["operation_id"] == publication["operation_id"] == issuer.operations[-1]
        assert len(issuer.operations) == len(set(issuer.operations)) == generation - 1
        assert await service.run() == "NOT_DUE"
        assert len(issuer.operations) == generation - 1 and not io.in_frame
        now[0] += timedelta(seconds=policy.max_lifetime_seconds - policy.renew_before_seconds + 1)
    assert len(io.results) == 3  # Each original immutable result remains retained.
