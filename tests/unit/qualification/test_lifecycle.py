from __future__ import annotations

import hashlib
import importlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest


def api() -> Any:
    try:
        return importlib.import_module("agent_hub.qualification.lifecycle")
    except ModuleNotFoundError:
        pytest.fail("qualification lifecycle safety core is missing")


NOW = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
DIGEST = "a" * 64


def wire(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def identity() -> dict[str, str]:
    return {
        key: DIGEST
        for key in (
            "source",
            "runtime",
            "resources",
            "dependencies",
            "configuration",
            "catalog",
            "settings",
            "provider_contracts",
            "provenance",
        )
    }


def evidence(expiry: datetime | None = None) -> bytes:
    return wire(
        {
            "schema_version": 1,
            "valid_until": (expiry or NOW + timedelta(seconds=4800)).isoformat(),
            "billing_contracts": [{"fixture": "not a real proof"}],
            "worker_verification": {"fixture": "not a real proof"},
        }
    )


def manifest(
    record: bytes, *, generation: int = 1, previous: str | None = None
) -> dict[str, object]:
    return {
        "version": 1,
        "generation": generation,
        "previous_sha256": previous,
        "policy_sha256": DIGEST,
        "state": "ACTIVE",
        "evidence_sha256": digest(record),
        "issued_at": NOW.isoformat(),
        "valid_until": json.loads(record)["valid_until"],
        "identity": identity(),
    }


class TrustedStore:
    """Test boundary only: production needs independently root-anchored file IO."""

    def __init__(self, value: dict[str, object], record: bytes):
        self.manifest = wire(value)
        self.records = {digest(record): record}
        self.reads = 0
        self.change: bytes | None = None

    def read_manifest(self) -> bytes:
        self.reads += 1
        if self.change is not None and self.reads >= 2:
            self.manifest = self.change
        return self.manifest

    def read_evidence(self, sha256: str) -> bytes:
        return self.records[sha256]


def source(store: TrustedStore, *, verifier: Any = None) -> Any:
    q = api()
    return q.ReloadingSource(
        store,
        policy_sha256=DIGEST,
        identity=q.Identity(**identity()),
        max_lifetime_seconds=86400,
        verify_evidence=verifier or (lambda raw, at: (raw, at)),
    )


def test_missing_core_becomes_strict_manifest_parser() -> None:
    q = api()
    record = evidence()
    parsed = q.parse_manifest(wire(manifest(record)))
    assert parsed.generation == 1 and parsed.policy_sha256 == DIGEST


@pytest.mark.parametrize(
    "mutation",
    [
        {"generation": True},
        {"generation": 0},
        {"version": True},
        {"generation": 1.0},
        {"state": "approved"},
        {"evidence_path": "/etc/shadow"},
        {"policy_sha256": "BAD"},
        {"issued_at": "2026-11-15T00:00:00"},
        {"previous_sha256": DIGEST},
        {"generation": 2, "previous_sha256": None},
    ],
)
def test_manifest_rejects_malformed_authority_metadata(
    mutation: dict[str, object],
) -> None:
    q = api()
    with pytest.raises(q.QualificationUnavailable):
        q.parse_manifest(wire({**manifest(evidence()), **mutation}))


def test_duplicate_unknown_and_oversized_json_are_rejected() -> None:
    q = api()
    for raw in [
        b'{"version":1,"version":1}',
        b"{}" * 10000,
        wire([manifest(evidence())]),
    ]:
        with pytest.raises(q.QualificationUnavailable):
            q.parse_manifest(raw)


def test_reload_switches_generation_without_env_or_process_restart() -> None:
    q = api()
    old = evidence()
    first = manifest(old)
    store = TrustedStore(first, old)
    consumer = source(store)
    assert consumer.current(NOW)[0] == old
    newer = evidence(NOW + timedelta(seconds=4801))
    second = manifest(newer, generation=2, previous=digest(wire(first)))
    second.update(
        issued_at=(NOW + timedelta(seconds=1)).isoformat(),
        valid_until=(NOW + timedelta(seconds=4801)).isoformat(),
    )
    store.records[digest(newer)] = newer
    store.manifest = wire(second)
    assert consumer.current(NOW + timedelta(seconds=1))[0] == newer
    assert consumer.generation == 2
    store.manifest = wire(first)
    with pytest.raises(q.QualificationUnavailable):
        consumer.current(NOW + timedelta(seconds=2))


@pytest.mark.parametrize(
    "failure", ["expired", "digest", "policy", "identity", "state", "verifier"]
)
def test_reload_fails_closed_without_stale_fallback(failure: str) -> None:
    q = api()
    record = evidence()
    doc = manifest(record)
    store = TrustedStore(doc, record)
    consumer = source(store)
    consumer.current(NOW)
    if failure == "expired":
        at = NOW + timedelta(seconds=4800)
    else:
        at = NOW
    if failure == "digest":
        store.records[digest(record)] = b"tampered secret not public"
    if failure == "policy":
        doc["policy_sha256"] = "b" * 64
    if failure == "identity":
        doc["identity"] = {**identity(), "catalog": "b" * 64}
    if failure == "state":
        doc["state"] = "HELD_UNKNOWN"
    if failure == "verifier":

        def reject(raw: bytes, at: datetime) -> object:
            raise ValueError("credential=never-public")

        consumer = source(store, verifier=reject)
    store.manifest = wire(doc)
    with pytest.raises(q.QualificationUnavailable) as caught:
        consumer.current(at)
    assert "secret" not in str(caught.value) and "credential" not in str(caught.value)


def test_reader_rechecks_pointer_after_evidence_validation() -> None:
    record = evidence()
    store = TrustedStore(manifest(record), record)
    store.change = wire({**manifest(record), "state": "DRAINING"})
    q = api()
    with pytest.raises(q.QualificationUnavailable):
        source(store).current(NOW)


def test_evidence_parser_is_mandatory_and_runs_on_every_boundary() -> None:
    calls = []
    record = evidence()
    store = TrustedStore(manifest(record), record)

    def check(raw: bytes, at: datetime) -> object:
        calls.append((raw, at))
        return "verified by installed original validator"

    consumer = source(store, verifier=check)
    assert consumer.current(NOW) == "verified by installed original validator"
    assert (
        consumer.current(NOW + timedelta(seconds=1))
        == "verified by installed original validator"
    )
    assert len(calls) == 2


@pytest.mark.parametrize(
    "counter",
    [
        "nonterminal_runs",
        "nonterminal_queue",
        "inflight_model",
        "active_tools",
        "leases",
    ],
)
def test_global_zero_never_ignores_any_busy_counter(counter: str) -> None:
    q = api()
    counts = dict.fromkeys(
        [
            "nonterminal_runs",
            "nonterminal_queue",
            "inflight_model",
            "active_tools",
            "leases",
        ],
        0,
    )
    counts[counter] = 1
    with pytest.raises(q.QualificationUnavailable):
        q.require_global_zero(counts)
    counts[counter] = False
    with pytest.raises(q.QualificationUnavailable):
        q.require_global_zero(counts)


def test_drain_stops_new_authority_but_does_not_authorize_existing_work() -> None:
    q = api()
    for operation in ["new_run", "new_review", "config_write", "catalog_write"]:
        with pytest.raises(q.QualificationUnavailable):
            q.require_entry("DRAINING", operation)
    for operation in ["existing_work", "readonly_health"]:
        assert q.require_entry("DRAINING", operation) is None
    with pytest.raises(q.QualificationUnavailable):
        q.require_entry("ACTIVE", "invented_operation")
    with pytest.raises(q.QualificationUnavailable):
        q.require_entry("HELD_UNKNOWN", "new_review")


def test_issuer_result_is_required_no_manual_expiry_replacement() -> None:
    q = api()
    old = evidence(NOW + timedelta(seconds=1))
    new = evidence()
    with pytest.raises(q.QualificationUnavailable):
        q.validate_issuance(
            old,
            new,
            {"status": "C0", "blockers": [], "records": {}},
            NOW,
            issued_at=NOW,
            max_lifetime_seconds=86400,
            observation_max_age_seconds=300,
            identity_before=q.Identity(**identity()),
            identity_after=q.Identity(**identity()),
        )
    result: dict[str, Any] = {
        "status": "EVIDENCE_RENDERED_NOT_INSTALLED",
        "blockers": [],
        "records": {"evidence": json.loads(new)},
    }
    assert q.validate_issuance(
        old,
        new,
        result,
        NOW,
        issued_at=NOW,
        max_lifetime_seconds=86400,
        observation_max_age_seconds=300,
        identity_before=q.Identity(**identity()),
        identity_after=q.Identity(**identity()),
    ) == digest(new)
    corrupt = json.loads(new)
    corrupt["billing_contracts"] = []
    result["records"]["evidence"] = corrupt
    with pytest.raises(q.QualificationUnavailable):
        q.validate_issuance(
            old,
            wire(corrupt),
            result,
            NOW,
            issued_at=NOW,
            max_lifetime_seconds=86400,
            observation_max_age_seconds=300,
            identity_before=q.Identity(**identity()),
            identity_after=q.Identity(**identity()),
        )


def test_publication_plan_requires_drain_zero_current_identity_and_no_blockers() -> (
    None
):
    q = api()
    old = evidence(NOW + timedelta(seconds=1))
    new = evidence()
    doc = manifest(old)
    zero = dict.fromkeys(
        [
            "nonterminal_runs",
            "nonterminal_queue",
            "inflight_model",
            "active_tools",
            "leases",
        ],
        0,
    )
    response = {
        "status": "EVIDENCE_RENDERED_NOT_INSTALLED",
        "blockers": [],
        "records": {"evidence": json.loads(new)},
    }
    kwargs: dict[str, Any] = {
        "expected_manifest": wire(doc),
        "old_evidence": old,
        "issuer_result": response,
        "new_evidence": new,
        "now": NOW,
        "issued_at": NOW,
        "live_identity": q.Identity(**identity()),
        "policy_sha256": DIGEST,
        "counts": zero,
        "barrier_state": "DRAINING",
        "max_lifetime_seconds": 86400,
        "observation_max_age_seconds": 300,
    }
    plan = q.prepare_legacy_idle_publication(**kwargs)
    assert plan.expected_manifest_sha256 == digest(wire(doc))
    assert q.parse_manifest(plan.next_manifest).generation == 2
    assert plan.expected_manifest == wire(doc) and plan.evidence == new
    changes: list[dict[str, Any]] = [
        {"barrier_state": "ACTIVE"},
        {"counts": {**zero, "leases": 1}},
        {"live_identity": q.Identity(**{**identity(), "runtime": "b" * 64})},
        {"issuer_result": {**response, "blockers": ["global_not_zero"]}},
    ]
    for change in changes:
        with pytest.raises(q.QualificationUnavailable):
            q.prepare_legacy_idle_publication(**{**kwargs, **change})


def test_expiry_during_verifier_is_rechecked_before_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    record = evidence()
    store = TrustedStore(manifest(record), record)
    instants = iter([NOW, NOW + timedelta(seconds=4801)])
    monkeypatch.setattr(q, "_actual_now", lambda: next(instants))
    with pytest.raises(q.QualificationUnavailable):
        source(store).current()


def test_same_generation_cannot_equivocate_and_clock_cannot_go_backwards() -> None:
    q = api()
    record = evidence()
    store = TrustedStore(manifest(record), record)
    consumer = source(store)
    consumer.current(NOW + timedelta(seconds=2))
    with pytest.raises(q.QualificationUnavailable):
        consumer.current(NOW + timedelta(seconds=1))
    changed = manifest(record)
    changed["issued_at"] = (NOW + timedelta(seconds=1)).isoformat()
    store.manifest = wire(changed)
    with pytest.raises(q.QualificationUnavailable):
        consumer.current(NOW + timedelta(seconds=3))


def test_nonfinite_json_cannot_impersonate_null_chain_anchor() -> None:
    q = api()
    raw = wire(manifest(evidence())).replace(
        b'"previous_sha256":null', b'"previous_sha256":NaN'
    )
    with pytest.raises(q.QualificationUnavailable):
        q.parse_manifest(raw)


def test_deep_json_has_a_finite_rejection() -> None:
    q = api()
    with pytest.raises(q.QualificationUnavailable):
        q.parse_manifest(b'{"nested":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}")


def test_root_policy_may_allow_longer_than_old_operator_eighty_minutes() -> None:
    q = api()
    record = evidence(NOW + timedelta(seconds=7200))
    doc = manifest(record)
    store = TrustedStore(doc, record)
    consumer = q.ReloadingSource(
        store,
        policy_sha256=DIGEST,
        identity=q.Identity(**identity()),
        max_lifetime_seconds=10800,
        verify_evidence=lambda raw, at: (raw, at),
    )
    assert consumer.current(NOW)[0] == record
    restricted = q.ReloadingSource(
        store,
        policy_sha256=DIGEST,
        identity=q.Identity(**identity()),
        max_lifetime_seconds=3600,
        verify_evidence=lambda raw, at: (raw, at),
    )
    with pytest.raises(q.QualificationUnavailable):
        restricted.current(NOW)


def test_idle_consumer_can_skip_forward_root_generations_of_same_identity() -> None:
    record = evidence()
    store = TrustedStore(manifest(record), record)
    consumer = source(store)
    consumer.current(NOW)
    store.manifest = wire(manifest(record, generation=7, previous="b" * 64))
    assert consumer.current(NOW + timedelta(seconds=1))[0] == record
    assert consumer.generation == 7


def test_online_publication_plan_has_no_idle_or_business_grant_input() -> None:
    q = api()
    old = evidence(NOW - timedelta(seconds=1))
    previous = manifest(old)
    previous["issued_at"] = (NOW - timedelta(seconds=5000)).isoformat()
    new = evidence(NOW + timedelta(seconds=7200))
    result = {
        "status": "EVIDENCE_RENDERED_NOT_INSTALLED",
        "blockers": [],
        "records": {"evidence": json.loads(new)},
    }
    plan = q.prepare_online_publication(
        expected_manifest=wire(previous),
        old_evidence=old,
        issuer_result=result,
        new_evidence=new,
        now=NOW,
        issued_at=NOW,
        live_identity=q.Identity(**identity()),
        policy_sha256=DIGEST,
        max_lifetime_seconds=10800,
        observation_max_age_seconds=60,
    )
    assert q.parse_manifest(plan.next_manifest).valid_until == NOW + timedelta(
        seconds=7200
    )
    assert plan.expected_manifest == wire(previous) and plan.evidence == new
    assert set(plan.__dataclass_fields__) == {
        "expected_manifest",
        "expected_manifest_sha256",
        "next_manifest",
        "evidence",
    }
    with pytest.raises(q.QualificationUnavailable):
        q.prepare_online_publication(
            expected_manifest=wire(previous),
            old_evidence=old,
            issuer_result={**result, "blockers": ["live_identity_unknown"]},
            new_evidence=new,
            now=NOW,
            issued_at=NOW,
            live_identity=q.Identity(**identity()),
            policy_sha256=DIGEST,
            max_lifetime_seconds=10800,
            observation_max_age_seconds=60,
        )
