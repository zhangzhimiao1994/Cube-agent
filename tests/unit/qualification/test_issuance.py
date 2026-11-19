from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from agent_hub.qualification.issuance import Claim, IssuanceLedger
from agent_hub.qualification.lifecycle import (
    PublicationPlan,
    QualificationUnavailable,
    _canonical,
    sha256,
)
from agent_hub.qualification.publication import JournaledPublisher


class Disk:
    """Local fault injection, not Linux root or PostgreSQL validation."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.head: bytes | None = None
        self.current_raw = b"original-current"
        self.pub: bytes | None = None
        self.fail_head = False
        self.fail_after_pointer = False
        self.fail_before_pointer = False
        self.evidence_files: dict[str, bytes] = {}

    def issuance(self) -> bytes | None:
        return self.head

    def write_issuance(self, raw: bytes) -> None:
        if self.fail_head:
            raise OSError("private-credential-not-for-errors")
        with (self.path / ("audit-" + str(len(list(self.path.iterdir()))))).open("xb") as f:
            f.write(raw)
        self.head = raw

    def has_issuance_audit(self, raw: bytes) -> bool:
        return any(path.read_bytes() == raw for path in self.path.glob("audit-*"))

    def save_result(self, operation_id: str, raw: bytes) -> None:
        with (self.path / operation_id).open("xb") as f:
            f.write(raw)

    def read_result(self, operation_id: str) -> bytes | None:
        path = self.path / operation_id
        return path.read_bytes() if path.exists() else None

    def current(self) -> bytes:
        return self.current_raw

    def journal(self) -> bytes | None:
        return self.pub

    def write_journal(self, raw: bytes) -> None:
        if self.fail_after_pointer and json.loads(raw)["phase"] == "COMMITTED":
            raise OSError("private-publication-error")
        self.pub = raw

    def publish_evidence(self, digest: str, raw: bytes) -> None:
        self.evidence_files[digest] = raw

    def evidence(self, digest: str) -> bytes:
        return self.evidence_files[digest]

    def replace_current(self, expected: bytes, new: bytes) -> None:
        assert self.current_raw == expected
        if self.fail_before_pointer:
            raise OSError("private-before-pointer-error")
        self.current_raw = new


def ledger(io: Disk) -> IssuanceLedger:
    return IssuanceLedger(io, max_lifetime_seconds=21600)


def begin(value: IssuanceLedger) -> Claim:
    now = datetime.now(UTC)
    return value.begin(
        expected_manifest=b"original-current", policy_sha256="a" * 64, epoch=7,
        issued_at=now, valid_until=now + timedelta(hours=6),
    )


def result(claim: Claim) -> dict[str, object]:
    return {"status": "EVIDENCE_RENDERED_NOT_INSTALLED", "blockers": [],
            "records": {"evidence": {"valid_until": claim.valid_until.isoformat()}}}


def phase(io: Disk) -> str:
    assert io.head is not None
    return cast(str, json.loads(io.head)["phase"])


def plan(claim: Claim) -> PublicationPlan:
    records = cast(dict[str, object], result(claim)["records"])
    evidence = _canonical(records["evidence"])
    following = _canonical({
        "version": 1, "generation": 2,
        "previous_sha256": claim.expected_manifest_sha256,
        "policy_sha256": claim.policy_sha256, "state": "ACTIVE",
        "evidence_sha256": sha256(evidence),
        "issued_at": claim.issued_at.isoformat(),
        "valid_until": claim.valid_until.isoformat(),
        "identity": dict.fromkeys(("source", "runtime", "resources", "dependencies",
                                   "configuration", "catalog", "settings",
                                   "provider_contracts", "provenance"), "b" * 64),
    })
    return PublicationPlan(claim.expected_manifest, claim.expected_manifest_sha256,
                           following, evidence)


def test_claim_is_durable_before_any_issuer_call_and_cannot_be_reclaimed(tmp_path: Path) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    claim = begin(value)
    assert phase(io) == "CLAIMED" and claim.epoch == 7
    with pytest.raises(QualificationUnavailable, match="issuance_unresolved"):
        begin(value)
    assert len(list(tmp_path.iterdir())) == 1


def test_missing_postclaim_result_becomes_unknown_never_blind_reissue(tmp_path: Path) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    begin(value)
    assert value.recover() == "HELD_UNKNOWN"
    with pytest.raises(QualificationUnavailable, match="issuance_unresolved"):
        begin(value)
    assert io.current() == b"original-current"


def test_result_saved_before_head_crash_is_recovered_without_issuer(tmp_path: Path) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    claim = begin(value)
    io.fail_head = True
    with pytest.raises(QualificationUnavailable, match="^issuance_write_failed$"):
        value.save_result(claim, result(claim))
    io.fail_head = False
    assert value.recover() == "RESULT_RECOVERED_NO_REISSUE"
    assert value.load_result() == result(claim)
    with pytest.raises(QualificationUnavailable):
        begin(value)


def test_known_unpublished_result_can_abort_but_unknown_current_is_held(tmp_path: Path) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    claim = begin(value)
    value.save_result(claim, result(claim))
    io.current_raw = b"foreign-current"
    with pytest.raises(QualificationUnavailable):
        value.abort_unpublished("result_stale")
    assert phase(io) == "RESULT_SAVED"
    io.current_raw = b"original-current"
    value.abort_unpublished("result_stale")
    assert phase(io) == "ABORTED" and (tmp_path / claim.operation_id).exists()
    assert begin(value).operation_id != claim.operation_id


def test_publication_crash_recovers_same_operation_without_second_issuer(tmp_path: Path) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    claim = begin(value)
    value.save_result(claim, result(claim))
    publication = plan(claim)
    value.prepare_publish(publication)
    io.fail_after_pointer = True
    publisher = JournaledPublisher(io)
    with pytest.raises(QualificationUnavailable, match="publication_unknown"):
        publisher.commit(publication, operation_id=claim.operation_id)
    assert phase(io) == "PREPARED"
    with pytest.raises(QualificationUnavailable):
        value.recover()
    io.fail_after_pointer = False
    assert publisher.recover() == "RECOVERED_COMMITTED"
    assert value.recover() == "COMPLETED_NO_REISSUE"
    assert phase(io) == "COMPLETED" and value.load_result() == result(claim)
    assert io.pub is not None and json.loads(io.pub)["operation_id"] == claim.operation_id


def test_foreign_operation_cannot_complete_even_with_matching_pointer(tmp_path: Path) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    claim = begin(value)
    value.save_result(claim, result(claim))
    publication = plan(claim)
    value.prepare_publish(publication)
    JournaledPublisher(io).commit(publication, operation_id="f" * 32)
    with pytest.raises(QualificationUnavailable, match="issuance_publication_binding"):
        value.complete()
    with pytest.raises(QualificationUnavailable):
        begin(value)


@pytest.mark.parametrize("seconds", [0, 21601])
def test_claim_cannot_extend_root_policy_ttl(tmp_path: Path, seconds: int) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    now = datetime.now(UTC)
    with pytest.raises(QualificationUnavailable, match="issuance_lifetime"):
        value.begin(expected_manifest=io.current(), policy_sha256="a" * 64, epoch=7,
                    issued_at=now, valid_until=now + timedelta(seconds=seconds))
    assert io.head is None


@pytest.mark.parametrize("mutation", ["duplicate", "wrong_claim", "expiry", "status"])
def test_root_result_recovery_rejects_corrupt_or_unbound_envelope(
    tmp_path: Path, mutation: str,
) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    claim = begin(value)
    rendered = result(claim)
    if mutation == "expiry":
        rendered["records"] = {"evidence": {"valid_until": claim.issued_at.isoformat()}}
    if mutation == "status":
        rendered["status"] = "PASS"
    envelope = {"version": 1, "operation_id": claim.operation_id,
                "claim_sha256": "f" * 64 if mutation == "wrong_claim" else claim.claim_sha256,
                "result": rendered}
    raw = _canonical(envelope)
    if mutation == "duplicate":
        raw = b'{"version":0,' + raw[1:]
    io.save_result(claim.operation_id, raw)
    with pytest.raises(QualificationUnavailable):
        value.recover()
    assert phase(io) == "CLAIMED"
    with pytest.raises(QualificationUnavailable):
        begin(value)


def test_prepared_plan_cannot_swap_result_evidence(tmp_path: Path) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    claim = begin(value)
    value.save_result(claim, result(claim))
    original = plan(claim)
    altered = PublicationPlan(original.expected_manifest, original.expected_manifest_sha256,
                              original.next_manifest, b"{}")
    with pytest.raises(QualificationUnavailable, match="issuance_plan_evidence"):
        value.prepare_publish(altered)
    assert phase(io) == "RESULT_SAVED"


def test_head_operation_is_not_caller_replaceable(tmp_path: Path) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    claim = begin(value)
    foreign = Claim("f" * 32, claim.expected_manifest, claim.policy_sha256,
                    claim.epoch, claim.issued_at, claim.valid_until)
    with pytest.raises(QualificationUnavailable, match="issuance_claim_changed"):
        value.save_result(foreign, result(foreign))
    assert io.read_result(foreign.operation_id) is None


def test_known_aborted_publication_releases_claim_without_erasing_issuer_result(tmp_path: Path) -> None:
    io = Disk(tmp_path)
    value = ledger(io)
    claim = begin(value)
    value.save_result(claim, result(claim))
    publication = plan(claim)
    value.prepare_publish(publication)
    # Crash after PREPARED journal, before pointer CAS. Reconcile the actual
    # publisher, rather than fabricate an ABORTED success in the ledger.
    io.fail_before_pointer = True
    publisher = JournaledPublisher(io)
    with pytest.raises(QualificationUnavailable, match="publication_unknown"):
        publisher.commit(publication, operation_id=claim.operation_id)
    assert publisher.recover() == "ABORTED_NOT_INSTALLED"
    assert value.recover() == "ABORTED"
    assert io.current() == claim.expected_manifest and phase(io) == "ABORTED"
    assert value.load_result() == result(claim)
    assert begin(value).operation_id != claim.operation_id


@pytest.mark.parametrize("previous_terminal", [False, True])
def test_prepared_before_this_journal_is_known_uninstalled(
    tmp_path: Path, previous_terminal: bool,
) -> None:
    io = Disk(tmp_path)
    if previous_terminal:
        old = b"previous-root-evidence"
        io.evidence_files[sha256(old)] = old
        io.pub = _canonical({
            "version": 1, "operation_id": "e" * 32, "phase": "COMMITTED",
            "expected": base64.b64encode(b"older-current").decode("ascii"),
            "next": base64.b64encode(io.current()).decode("ascii"),
            "evidence_sha256": sha256(old),
        })
    value = ledger(io)
    claim = begin(value)
    value.save_result(claim, result(claim))
    value.prepare_publish(plan(claim))
    # Process died before JournaledPublisher.commit wrote this operation's
    # journal. Reboot follows the real maintenance order, publisher then ledger.
    JournaledPublisher(io).recover()
    assert value.recover() == "RESULT_RECOVERED_NO_REISSUE"
    assert phase(io) == "RESULT_SAVED" and io.current() == claim.expected_manifest
    assert value.load_result() == result(claim)
    with pytest.raises(QualificationUnavailable, match="issuance_unresolved"):
        begin(value)
    value.prepare_publish(plan(claim))
    JournaledPublisher(io).commit(plan(claim), operation_id=claim.operation_id)
    value.complete()
    assert io.pub is not None and json.loads(io.pub)["operation_id"] == claim.operation_id
