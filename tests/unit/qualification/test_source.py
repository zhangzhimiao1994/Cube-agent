from __future__ import annotations

import hashlib
import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agent_hub.runtime import review_assembly as original


def api() -> Any:
    try:
        return importlib.import_module("agent_hub.qualification.source")
    except ModuleNotFoundError:
        pytest.fail("original-validator read-only broker consumer is missing")


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def wire(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


class Store:
    """Local fixture store; it is intentionally NOT proof of root ownership."""

    def __init__(self, directory: Path) -> None:
        self.evidence_directory = directory
        self.manifest = b""

    def evidence_path(self, digest: str) -> Path:
        return self.evidence_directory / f"review-evidence-{digest}.json"

    def read_manifest(self) -> bytes:
        return self.manifest

    def read_evidence(self, digest: str) -> bytes:
        return self.evidence_path(digest).read_bytes()


def fixture(directory: Path) -> tuple[Any, Store, dict[str, Any], dict[str, object]]:
    q = api()
    store = Store(directory)
    now = datetime.now(UTC)
    payload = {
        "schema_version": 1,
        "valid_until": (now + timedelta(seconds=7200)).isoformat(),
        "billing_contracts": [
            {
                "tenant_id": "00000000-0000-4000-8000-000000000001",
                "catalog_sha256": "a" * 64,
                "deployment_id": "test_1",
                "evidence_reference": "unit-fixture-not-issued",
                "contract": "single_physical_all_billed_tokens_v1",
            }
        ],
        "worker_verification": {
            "profile_version": 1,
            "source_sha256": original.runtime_source_fingerprint(),
            "modes": sorted(mode.value for mode in original._MODES),
            "checks": sorted(original.REQUIRED_VERIFICATION_CHECKS),
            "evidence_reference": "unit-fixture-not-issued",
        },
    }
    raw = wire(payload)
    store.evidence_path(sha(raw)).write_bytes(raw)
    # Compute the actual original validator's billing digest, not a client guess.
    validated = original._load_verified_server_review_evidence(
        store.evidence_path(sha(raw)), expected_sha256=sha(raw), valid_at=now
    )
    identity = {
        name: "a" * 64
        for name in [
            "source",
            "runtime",
            "resources",
            "dependencies",
            "configuration",
            "catalog",
            "settings",
            "provider_contracts",
            "provenance",
        ]
    }
    identity.update(
        runtime=validated.source_sha256, provider_contracts=validated.contracts_sha256
    )
    manifest = {
        "version": 1,
        "generation": 1,
        "previous_sha256": None,
        "policy_sha256": "b" * 64,
        "state": "ACTIVE",
        "evidence_sha256": sha(raw),
        "issued_at": (now - timedelta(seconds=30)).isoformat(),
        "valid_until": payload["valid_until"],
        "identity": identity,
    }
    store.manifest = wire(manifest)
    return (
        q.BrokerEvidenceSource(
            store,
            policy_sha256="b" * 64,
            identity=q.Identity(**identity),
            max_lifetime_seconds=10800,
        ),
        store,
        payload,
        manifest,
    )


def test_real_original_parser_consumes_reload_without_restart(tmp_path: Path) -> None:
    consumer, store, payload, manifest = fixture(tmp_path)
    first = consumer.current()
    payload["valid_until"] = (datetime.now(UTC) + timedelta(seconds=7300)).isoformat()
    raw = wire(payload)
    store.evidence_path(sha(raw)).write_bytes(raw)
    store.manifest = wire(
        {
            **manifest,
            "generation": 2,
            "previous_sha256": sha(store.manifest),
            "evidence_sha256": sha(raw),
            "valid_until": payload["valid_until"],
        }
    )
    second = consumer.current()
    assert type(second) is original.VerifiedReviewActivation
    assert first.source_sha256 == second.source_sha256
    assert first.contracts_sha256 == second.contracts_sha256
    assert second.evidence_sha256 == sha(raw) and second.valid_until > first.valid_until


@pytest.mark.parametrize("mutation", ["source", "checks", "mode", "unknown"])
def test_original_source_checks_modes_schema_are_not_bypassed(
    tmp_path: Path, mutation: str
) -> None:
    q = api()
    consumer, store, payload, manifest = fixture(tmp_path)
    if mutation == "source":
        payload["worker_verification"]["source_sha256"] = "f" * 64
    elif mutation == "checks":
        payload["worker_verification"]["checks"][0] = "invented_check"
    elif mutation == "mode":
        payload["worker_verification"]["modes"][0] = "invented_mode"
    else:
        payload["credential"] = "must-not-appear-in-error"
    raw = wire(payload)
    store.evidence_path(sha(raw)).write_bytes(raw)
    store.manifest = wire({**manifest, "evidence_sha256": sha(raw)})
    with pytest.raises(q.QualificationUnavailable) as caught:
        consumer.current()
    assert "credential" not in str(caught.value)


def test_admitted_keeps_original_seal_even_when_current_is_unavailable(
    tmp_path: Path,
) -> None:
    q = api()
    consumer, store, _payload, manifest = fixture(tmp_path)
    activation = consumer.current()
    binding = activation.binding()
    store.manifest = wire({**manifest, "state": "HELD_UNKNOWN"})
    with pytest.raises(q.QualificationUnavailable):
        consumer.current()
    assert (
        consumer.admitted(
            binding, admitted_at=datetime.now(UTC) - timedelta(seconds=1)
        ).binding()
        == binding
    )
    assert activation.binding() == binding
    forged = {**binding, "record_reference": str(tmp_path / "unrelated.json")}
    with pytest.raises(q.QualificationUnavailable):
        consumer.admitted(forged, admitted_at=datetime.now(UTC))
    with pytest.raises(q.QualificationUnavailable):
        consumer.admitted(
            binding, admitted_at=datetime.now(UTC) + timedelta(seconds=10)
        )
