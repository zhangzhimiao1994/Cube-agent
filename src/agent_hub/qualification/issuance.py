"""Durable pre-issuer state; callers must hold the root IO issuer scope.

An issuer result is retained for recovery, never promoted to authority here.
The service still verifies the original issuer and creates the validated plan.
No method invokes an issuer, publishes, extends TTL, or retries an operation.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, cast
from uuid import uuid4

from .lifecycle import (
    PublicationPlan,
    QualificationUnavailable,
    _canonical,
    _digest,
    _need,
    _object,
    _timestamp,
    _utc,
    parse_manifest,
    sha256,
)

_PHASES = frozenset(
    {"CLAIMED", "RESULT_SAVED", "PREPARED", "COMPLETED", "ABORTED", "HELD_UNKNOWN"}
)


class IssuanceIO(Protocol):
    def issuance(self) -> bytes | None: ...
    def write_issuance(self, raw: bytes) -> None: ...
    def has_issuance_audit(self, raw: bytes) -> bool: ...
    def save_result(self, operation_id: str, raw: bytes) -> None: ...
    def read_result(self, operation_id: str) -> bytes | None: ...
    def current(self) -> bytes: ...
    def journal(self) -> bytes | None: ...


def _operation(value: object) -> str:
    _need(
        type(value) is str
        and len(value) == 32
        and all(c in "0123456789abcdef" for c in value),
        "issuance_operation",
    )
    return cast(str, value)


def _encode(raw: bytes) -> str:
    _need(type(raw) is bytes and 0 < len(raw) <= 16384, "issuance_manifest_size")
    return base64.b64encode(raw).decode("ascii")


def _decode(value: object) -> bytes:
    _need(type(value) is str and len(value) <= 21848, "issuance_manifest_size")
    try:
        raw = base64.b64decode(cast(str, value), validate=True)
    except (ValueError, UnicodeError):
        raise QualificationUnavailable("issuance_manifest_encoding") from None
    _need(_encode(raw) == value, "issuance_manifest_encoding")
    return raw


@dataclass(frozen=True, slots=True)
class Claim:
    operation_id: str
    expected_manifest: bytes
    policy_sha256: str
    epoch: int
    issued_at: datetime
    valid_until: datetime

    @property
    def expected_manifest_sha256(self) -> str:
        return sha256(self.expected_manifest)

    def document(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "expected_manifest": _encode(self.expected_manifest),
            "expected_manifest_sha256": self.expected_manifest_sha256,
            "policy_sha256": self.policy_sha256,
            "epoch": self.epoch,
            "issued_at": self.issued_at.isoformat(),
            "valid_until": self.valid_until.isoformat(),
        }

    @property
    def claim_sha256(self) -> str:
        return sha256(_canonical(self.document()))


@dataclass(frozen=True, slots=True)
class UnrecordedResult:
    claim: Claim
    digest: str
    result: dict[str, object]
    abort_recorded: bool


class IssuanceLedger:
    def __init__(self, io: IssuanceIO, *, max_lifetime_seconds: int) -> None:
        _need(
            type(max_lifetime_seconds) is int and max_lifetime_seconds > 0,
            "issuance_policy_lifetime",
        )
        self.io = io
        self.max_lifetime_seconds = max_lifetime_seconds

    def _claim(self, value: object) -> Claim:
        _need(type(value) is dict, "issuance_claim_shape")
        data = cast(dict[str, object], value)
        _need(
            set(data)
            == {
                "operation_id", "expected_manifest", "expected_manifest_sha256",
                "policy_sha256", "epoch", "issued_at", "valid_until",
            },
            "issuance_claim_shape",
        )
        epoch = data["epoch"]
        _need(type(epoch) is int and 0 <= epoch < 2**63, "issuance_epoch")
        claim = Claim(
            _operation(data["operation_id"]), _decode(data["expected_manifest"]),
            _digest(data["policy_sha256"]), cast(int, epoch),
            _timestamp(data["issued_at"]), _timestamp(data["valid_until"]),
        )
        _need(
            claim.expected_manifest_sha256 == _digest(data["expected_manifest_sha256"]),
            "issuance_manifest_digest",
        )
        lifetime = (claim.valid_until - claim.issued_at).total_seconds()
        _need(0 < lifetime <= self.max_lifetime_seconds, "issuance_lifetime")
        return claim

    def _head(self) -> tuple[dict[str, object], Claim]:
        raw = self.io.issuance()
        _need(raw is not None, "issuance_missing")
        data = _object(cast(bytes, raw), 65536)
        _need(
            set(data) == {
                "version", "claim", "phase", "result_sha256", "next_manifest",
                "evidence_sha256", "reason",
            }
            and type(data["version"]) is int and data["version"] == 1,
            "issuance_head_shape",
        )
        _need(type(data["phase"]) is str and data["phase"] in _PHASES, "issuance_phase")
        claim = self._claim(data["claim"])
        if data["result_sha256"] is not None:
            _digest(data["result_sha256"])
        if data["next_manifest"] is not None:
            _decode(data["next_manifest"])
            _digest(data["evidence_sha256"])
        else:
            _need(data["evidence_sha256"] is None, "issuance_head_shape")
        _need(
            data["reason"] in (None, "result_stale", "publication_aborted", "unknown")
            or (data["reason"] == "finalization_window_expired" and data["phase"] in {"PREPARED", "COMPLETED"}),
            "issuance_reason",
        )
        if data["phase"] in {"RESULT_SAVED", "PREPARED", "COMPLETED", "ABORTED"}:
            _need(data["result_sha256"] is not None, "issuance_result_missing")
        if data["phase"] in {"PREPARED", "COMPLETED"}:
            _need(data["next_manifest"] is not None, "issuance_plan_missing")
        return data, claim

    def _write(self, data: dict[str, object]) -> None:
        raw = _canonical(data)
        _need(len(raw) <= 65536, "issuance_head_size")
        try:
            self.io.write_issuance(raw)
        except OSError:
            raise QualificationUnavailable("issuance_write_failed") from None

    def begin(
        self, *, expected_manifest: bytes, policy_sha256: str, epoch: int,
        issued_at: datetime, valid_until: datetime,
    ) -> Claim:
        if self.io.issuance() is not None:
            old, old_claim = self._head()
            _need(old["phase"] in {"ABORTED", "COMPLETED"}, "issuance_unresolved")
            expected_old = (
                _decode(old["next_manifest"])
                if old["phase"] == "COMPLETED" else old_claim.expected_manifest
            )
            _need(self.io.current() == expected_old, "issuance_current_changed")
        self._publication_idle()
        claim = Claim(uuid4().hex, expected_manifest, policy_sha256, epoch,
                      _utc(issued_at), _utc(valid_until))
        self._claim(claim.document())
        _need(self.io.current() == expected_manifest, "issuance_current_changed")
        self._write({
            "version": 1, "claim": claim.document(), "phase": "CLAIMED",
            "result_sha256": None, "next_manifest": None,
            "evidence_sha256": None, "reason": None,
        })
        return claim

    def _publication_idle(self) -> None:
        raw = self.io.journal()
        if raw is not None:
            from .publication import _journal

            journal = _journal(raw)
            _need(journal["phase"] in {"COMMITTED", "ABORTED"}, "issuance_publication_pending")
            key = "next" if journal["phase"] == "COMMITTED" else "expected"
            _need(self.io.current() == _decode(journal[key]), "issuance_publication_current")

    def _result(self, raw: bytes, claim: Claim) -> dict[str, object]:
        envelope = _object(raw, 131072)
        _need(
            set(envelope) == {"version", "operation_id", "claim_sha256", "result"}
            and type(envelope["version"]) is int and envelope["version"] == 1
            and envelope["operation_id"] == claim.operation_id
            and envelope["claim_sha256"] == claim.claim_sha256,
            "issuance_result_binding",
        )
        value = envelope["result"]
        _need(type(value) is dict, "issuance_result_shape")
        result = cast(dict[str, object], value)
        _need(result.get("status") == "EVIDENCE_RENDERED_NOT_INSTALLED"
              and result.get("blockers") == [], "issuance_result_rejected")
        records = result.get("records")
        _need(type(records) is dict, "issuance_result_records")
        evidence = cast(dict[str, object], records).get("evidence")
        _need(type(evidence) is dict, "issuance_result_evidence")
        _need(_timestamp(cast(dict[str, object], evidence).get("valid_until"))
              == claim.valid_until, "issuance_result_expiry")
        return result

    def save_result(
        self, claim: Claim, result: dict[str, object], *, record_saved_phase: bool = True,
    ) -> str:
        head, actual = self._head()
        _need(actual == claim and head["phase"] == "CLAIMED", "issuance_claim_changed")
        raw = _canonical({"version": 1, "operation_id": claim.operation_id,
                          "claim_sha256": claim.claim_sha256, "result": result})
        self._result(raw, claim)
        previous = self.io.read_result(claim.operation_id)
        _need(previous is None or previous == raw, "issuance_result_conflict")
        if previous is None:
            try:
                self.io.save_result(claim.operation_id, raw)
            except OSError:
                raise QualificationUnavailable("issuance_result_write_failed") from None
        _need(self.io.read_result(claim.operation_id) == raw, "issuance_result_readback")
        digest = sha256(raw)
        if record_saved_phase:
            head.update(phase="RESULT_SAVED", result_sha256=digest)
            self._write(head)
        return digest

    def load_result(self) -> dict[str, object]:
        head, claim = self._head()
        _need(head["phase"] in {"RESULT_SAVED", "PREPARED", "COMPLETED", "ABORTED"},
              "issuance_result_unavailable")
        raw = self.io.read_result(claim.operation_id)
        _need(raw is not None and sha256(raw) == head["result_sha256"],
              "issuance_result_digest")
        return self._result(cast(bytes, raw), claim)

    @staticmethod
    def _stale_head(head: dict[str, object], digest: str) -> dict[str, object]:
        return {**head, "phase": "ABORTED", "result_sha256": digest, "reason": "result_stale"}

    def preview_unrecorded_result(self) -> UnrecordedResult | None:
        """Read original result bytes before recovery writes their ledger head."""
        if self.io.issuance() is None:
            return None
        head, claim = self._head()
        if (head["phase"] not in {"CLAIMED", "HELD_UNKNOWN"}
                or head["result_sha256"] is not None or head["next_manifest"] is not None):
            return None
        raw = self.io.read_result(claim.operation_id)
        if raw is None:
            return None
        digest = sha256(raw)
        result = self._result(raw, claim)
        aborted = self.io.has_issuance_audit(_canonical(self._stale_head(head, digest)))
        return UnrecordedResult(claim, digest, result, aborted)

    def _match_unrecorded_result(
        self, head: dict[str, object], claim: Claim, original: Claim, digest: str,
    ) -> dict[str, object]:
        _need(head["phase"] in {"CLAIMED", "HELD_UNKNOWN"} and original == claim
              and head["result_sha256"] is None and head["next_manifest"] is None,
              "issuance_claim_changed")
        raw = self.io.read_result(claim.operation_id)
        _need(raw is not None and sha256(raw) == digest, "issuance_result_digest")
        assert raw is not None
        return self._result(raw, claim)

    def prepare_publish(
        self, plan: PublicationPlan, *,
        unrecorded: tuple[Claim, str, int] | None = None,
    ) -> bool:
        """Return False without writing if the recovered result became stale."""
        head, claim = self._head()
        if unrecorded is None:
            _need(head["phase"] == "RESULT_SAVED", "issuance_not_result_saved")
        _need(plan.expected_manifest == claim.expected_manifest
              and plan.expected_manifest_sha256 == claim.expected_manifest_sha256
              and self.io.current() == claim.expected_manifest, "issuance_plan_current")
        self._publication_idle()
        if unrecorded is None:
            result = self.load_result()
        else:
            original, digest, max_age = unrecorded
            result = self._match_unrecorded_result(head, claim, original, digest)
            if self.io.has_issuance_audit(_canonical(self._stale_head(head, digest))):
                return False
            head.update(result_sha256=digest, reason=None)
        records = cast(dict[str, object], result["records"])
        _need(plan.evidence == _canonical(records["evidence"]), "issuance_plan_evidence")
        following = parse_manifest(plan.next_manifest)
        _need(following.state == "ACTIVE" and following.policy_sha256 == claim.policy_sha256
              and following.previous_sha256 == claim.expected_manifest_sha256
              and following.issued_at == claim.issued_at
              and following.valid_until == claim.valid_until
              and following.evidence_sha256 == sha256(plan.evidence), "issuance_plan_binding")
        head.update(phase="PREPARED", next_manifest=_encode(plan.next_manifest),
                    evidence_sha256=sha256(plan.evidence))
        if unrecorded is not None:
            now = datetime.now(UTC)
            if not (0 <= (now - claim.issued_at).total_seconds() <= max_age
                    and now < claim.valid_until):
                return False
        self._write(head)
        return True

    def abort_unrecorded_result(self, original: Claim, digest: str) -> None:
        """Bind the stale decision and result digest in one durable head."""
        head, claim = self._head()
        self._match_unrecorded_result(head, claim, original, digest)
        _need(self.io.current() == claim.expected_manifest, "issuance_current_changed")
        self._publication_idle()
        self._write(self._stale_head(head, digest))

    def complete(self) -> None:
        head, claim = self._head()
        _need(head["phase"] in {"PREPARED", "COMPLETED"}, "issuance_not_prepared")
        self.load_result()
        journal = self._bound_publication(head, claim)
        _need(journal["phase"] == "COMMITTED"
              and self.io.current() == _decode(head["next_manifest"]),
              "issuance_publication_binding")
        if head["phase"] != "COMPLETED":
            head["phase"] = "COMPLETED"
            self._write(head)

    def _bound_publication(self, head: dict[str, object], claim: Claim) -> dict[str, object]:
        raw = self.io.journal()
        _need(raw is not None, "issuance_publication_missing")
        from .publication import _journal

        journal = _journal(cast(bytes, raw))
        _need(journal["operation_id"] == claim.operation_id
              and _decode(journal["expected"]) == claim.expected_manifest
              and journal["next"] == head["next_manifest"]
              and journal["evidence_sha256"] == head["evidence_sha256"],
              "issuance_publication_binding")
        return journal

    def abort_unpublished(self, reason: str) -> None:
        _need(reason in {"result_stale", "publication_aborted"}, "issuance_reason")
        head, claim = self._head()
        _need(head["phase"] in {"RESULT_SAVED", "PREPARED"}, "issuance_abort_unsafe")
        self.load_result()
        _need(self.io.current() == claim.expected_manifest, "issuance_current_changed")
        if head["phase"] == "PREPARED":
            _need(self._bound_publication(head, claim)["phase"] == "ABORTED",
                  "issuance_abort_unsafe")
        else:
            self._publication_idle()
        head.update(phase="ABORTED", reason=reason)
        self._write(head)

    def recover(self) -> str:
        if self.io.issuance() is None:
            return "NO_CLAIM"
        head, claim = self._head()
        if head["phase"] in {"CLAIMED", "HELD_UNKNOWN"}:
            raw = self.io.read_result(claim.operation_id)
            if raw is None:
                if head["phase"] != "HELD_UNKNOWN":
                    head.update(phase="HELD_UNKNOWN", reason="unknown")
                    self._write(head)
                return "HELD_UNKNOWN"
            self._result(raw, claim)
            head.update(phase="RESULT_SAVED", result_sha256=sha256(raw), reason=None)
            self._write(head)
            return "RESULT_RECOVERED_NO_REISSUE"
        if head["phase"] == "PREPARED":
            raw = self.io.journal()
            from .publication import _journal

            journal = None if raw is None else _journal(raw)
            if journal is None or journal["operation_id"] != claim.operation_id:
                # Crash after durable plan, before this operation's publication
                # journal. Under the actual issuer EX, no journal (or a prior
                # reconciled terminal journal) plus exact expected current proves
                # no CAS began. Restore the SAME saved result, never reissue it.
                _need(self.io.current() == claim.expected_manifest, "issuance_current_changed")
                self._publication_idle()
                self.load_result()
                head.update(phase="RESULT_SAVED", next_manifest=None,
                            evidence_sha256=None, reason=None)
                self._write(head)
                return "RESULT_RECOVERED_NO_REISSUE"
            if journal["phase"] == "ABORTED":
                self.abort_unpublished("publication_aborted")
                return "ABORTED"
            # Only exact committed readback can settle this state. A caller may
            # reconcile the publication journal first; this ledger never replays it.
            self.complete()
            return "COMPLETED_NO_REISSUE"
        if head["phase"] == "COMPLETED":
            self.complete()
        elif head["phase"] == "RESULT_SAVED":
            self.load_result()
            _need(self.io.current() == claim.expected_manifest, "issuance_current_changed")
        elif head["phase"] == "ABORTED":
            _need(self.io.current() == claim.expected_manifest, "issuance_current_changed")
        return cast(str, head["phase"])
