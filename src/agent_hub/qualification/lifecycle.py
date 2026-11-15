"""Pure qualification lifecycle safety core; it does not confer issuer authority.

Store must be a root-anchored deployment adapter. verify_evidence must be the
installed original evidence validator, not a caller-supplied approval. This core
has no file writes, host calls, secret reads, signing, or automatic retry path.
PublicationPlan is data for independent privileged validation, never a permit.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from threading import RLock
from typing import Protocol, cast

MAX_MANIFEST_BYTES = 16_384
MAX_EVIDENCE_BYTES = 131_072
MAX_READ_ATTEMPTS = 3
_COUNTERS = frozenset(
    {
        "nonterminal_runs",
        "nonterminal_queue",
        "inflight_model",
        "active_tools",
        "leases",
    }
)
_STATES = frozenset({"ACTIVE", "DRAINING", "HELD_UNKNOWN"})
_NEW_ENTRIES = frozenset({"new_run", "new_review", "config_write", "catalog_write"})
_EXISTING_ENTRIES = frozenset({"existing_work", "readonly_health"})


class QualificationUnavailable(ValueError):
    """Finite public code only; never propagate private exception messages."""


def _need(value: bool, code: str) -> None:
    if not value:
        raise QualificationUnavailable(code)


def _digest(value: object) -> str:
    _need(
        type(value) is str and re.fullmatch("[a-f0-9]{64}", value) is not None,
        "invalid_digest",
    )
    return cast(str, value)


def _actual_now() -> datetime:
    return datetime.now(UTC)


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _object(raw: bytes, limit: int) -> dict[str, object]:
    _need(type(raw) is bytes and 0 < len(raw) <= limit, "invalid_document_size")

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            _need(key not in result, "duplicate_key")
            result[key] = value
        return result

    def reject_constant(value: str) -> object:
        raise QualificationUnavailable("nonfinite_json")

    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=reject_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise QualificationUnavailable("invalid_document") from None
    _need(type(value) is dict, "invalid_document")
    return cast(dict[str, object], value)


def _utc(value: datetime) -> datetime:
    offset = value.utcoffset() if type(value) is datetime else None
    _need(offset is not None and offset.total_seconds() == 0, "invalid_utc")
    return value


def _timestamp(value: object) -> datetime:
    _need(type(value) is str and len(value) <= 40, "invalid_timestamp")
    try:
        return _utc(datetime.fromisoformat(cast(str, value)))
    except (ValueError, OverflowError):
        raise QualificationUnavailable("invalid_timestamp") from None


@dataclass(frozen=True, slots=True)
class Identity:
    source: str
    runtime: str
    resources: str
    dependencies: str
    configuration: str
    catalog: str
    settings: str
    provider_contracts: str
    provenance: str

    def __post_init__(self) -> None:
        for value in asdict(self).values():
            _digest(value)


@dataclass(frozen=True, slots=True)
class Manifest:
    generation: int
    previous_sha256: str | None
    policy_sha256: str
    state: str
    evidence_sha256: str
    issued_at: datetime
    valid_until: datetime
    identity: Identity


def parse_manifest(raw: bytes) -> Manifest:
    value = _object(raw, MAX_MANIFEST_BYTES)
    _need(
        set(value)
        == {
            "version",
            "generation",
            "previous_sha256",
            "policy_sha256",
            "state",
            "evidence_sha256",
            "issued_at",
            "valid_until",
            "identity",
        },
        "manifest_shape",
    )
    _need(type(value["version"]) is int and value["version"] == 1, "manifest_version")
    generation = value["generation"]
    _need(
        type(generation) is int and 1 <= generation <= 2**63 - 1, "manifest_generation"
    )
    previous = value["previous_sha256"]
    if generation == 1:
        _need(previous is None, "manifest_chain")
    else:
        _digest(previous)
    state = value["state"]
    _need(type(state) is str and state in _STATES, "manifest_state")
    installed = value["identity"]
    _need(type(installed) is dict, "identity_shape")
    try:
        identity = Identity(**cast(dict[str, str], installed))
    except TypeError:
        raise QualificationUnavailable("identity_shape") from None
    issued, expiry = _timestamp(value["issued_at"]), _timestamp(value["valid_until"])
    _need(
        0 < (expiry - issued).total_seconds(),
        "qualification_window",
    )
    return Manifest(
        cast(int, generation),
        cast(str | None, previous),
        _digest(value["policy_sha256"]),
        cast(str, state),
        _digest(value["evidence_sha256"]),
        issued,
        expiry,
        identity,
    )


def require_global_zero(counts: Mapping[str, object]) -> None:
    _need(
        set(counts) == _COUNTERS
        and all(type(n) is int and n == 0 for n in counts.values()),
        "global_not_zero",
    )


def require_entry(state: str, operation: str) -> None:
    """A negative gate only. Existing-work bypass still needs original run authority.

    All processes must hold the same durable transaction fence around this check
    AND the protected operation; calling this alone is not a global barrier.
    """
    _need(
        state in _STATES and operation in _NEW_ENTRIES | _EXISTING_ENTRIES,
        "entry_unknown",
    )
    if operation == "readonly_health":
        return
    _need(state != "HELD_UNKNOWN", "maintenance_unknown")
    _need(state == "ACTIVE" or operation in _EXISTING_ENTRIES, "maintenance_draining")


class TrustedStore(Protocol):
    """Privileged adapter contract: fixed namespace, root ownership, anchored reads.

    Implementations must reject writable ancestors/symlinks/hardlinks/mount races.
    No production store factory is installed by this private candidate.
    """

    def read_manifest(self) -> bytes: ...
    def read_evidence(self, sha256: str) -> bytes: ...


class ReloadingSource[T]:
    """Read a trusted pointer at each boundary, never mutate environment/processes.

    current(now) is a pure-core evaluation API, not a broker/user endpoint. An
    eventual broker adapter must supply actual UTC internally, preserve admitted()
    validation, and pass the ORIGINAL installed evidence parser as verifier.
    """

    def __init__(
        self,
        store: TrustedStore,
        *,
        policy_sha256: str,
        identity: Identity,
        max_lifetime_seconds: int,
        verify_evidence: Callable[[bytes, datetime], T],
    ) -> None:
        self._store, self._identity = store, identity
        self._policy = _digest(policy_sha256)
        _need(
            type(max_lifetime_seconds) is int and max_lifetime_seconds > 0,
            "invalid_policy_lifetime",
        )
        self._maximum_lifetime = max_lifetime_seconds
        self._verify = verify_evidence
        self.generation = 0
        self._last_manifest: bytes | None = None
        self._last_now: datetime | None = None
        self._lock = RLock()

    def current(self, now: datetime | None = None) -> T:
        with self._lock:
            return self._current(now)

    def _current(self, now: datetime | None) -> T:
        at = _utc(now if now is not None else _actual_now())
        _need(self._last_now is None or at >= self._last_now, "clock_regressed")
        self._last_now = at
        try:
            for _ in range(MAX_READ_ATTEMPTS):
                before = self._store.read_manifest()
                current = parse_manifest(before)
                _need(
                    current.policy_sha256 == self._policy
                    and current.identity == self._identity,
                    "qualification_identity_changed",
                )
                _need(
                    (current.valid_until - current.issued_at).total_seconds()
                    <= self._maximum_lifetime,
                    "qualification_policy_lifetime",
                )
                _need(current.state == "ACTIVE", "qualification_not_active")
                _need(
                    current.issued_at <= at < current.valid_until,
                    "qualification_expired",
                )
                _need(current.generation >= self.generation, "generation_rollback")
                if self._last_manifest is not None:
                    if current.generation == self.generation:
                        _need(before == self._last_manifest, "generation_equivocation")
                    elif current.generation == self.generation + 1:
                        _need(
                            current.previous_sha256 == sha256(self._last_manifest),
                            "generation_chain",
                        )
                    # A trusted root pointer may advance multiple generations while
                    # this consumer is idle. Same pinned policy + complete identity
                    # and fresh original proof are still mandatory, without replaying
                    # every intermediate renewal or extending any admitted run.
                raw = self._store.read_evidence(current.evidence_sha256)
                _need(
                    type(raw) is bytes
                    and 0 < len(raw) <= MAX_EVIDENCE_BYTES
                    and sha256(raw) == current.evidence_sha256,
                    "evidence_digest",
                )
                evidence = _object(raw, MAX_EVIDENCE_BYTES)
                _need(
                    _timestamp(evidence.get("valid_until")) == current.valid_until,
                    "evidence_expiry_mismatch",
                )
                result = self._verify(raw, at)
                if self._store.read_manifest() != before:
                    continue
                final_at = _utc(now if now is not None else _actual_now())
                _need(
                    at <= final_at < current.valid_until,
                    "qualification_expired_during_read",
                )
                self._last_now = final_at
                self.generation, self._last_manifest = current.generation, before
                return result
        except QualificationUnavailable:
            raise
        except Exception:  # noqa: BLE001 - finite safe projection; never expose backend/verifier error bodies.
            raise QualificationUnavailable("qualification_read_failed") from None
        raise QualificationUnavailable("qualification_changed_during_read")


def validate_issuance(
    old_evidence: bytes,
    new_evidence: bytes,
    issuer_result: Mapping[str, object],
    now: datetime,
    *,
    issued_at: datetime,
    identity_before: Identity,
    identity_after: Identity,
    max_lifetime_seconds: int,
    observation_max_age_seconds: int,
) -> str:
    """Bind a trusted issuer result to an expiry-only delta; DOES NOT prove origin.

    This is a necessary negative validator. Its input must come from root-pinned
    approved product issuer after all its real provenance and live-identity checks.
    Legacy idle issuers retain their own global-zero guard; this data validator
    neither weakens those guards nor imports them into the online protocol.
    Handcrafted JSON with a matching status remains untrusted, never a permit.
    """
    _need(
        type(max_lifetime_seconds) is int
        and max_lifetime_seconds > 0
        and type(observation_max_age_seconds) is int
        and observation_max_age_seconds > 0,
        "invalid_policy_lifetime",
    )
    at, start = _utc(now), _utc(issued_at)
    _need(identity_before == identity_after, "qualification_identity_changed")
    old, new = (
        _object(old_evidence, MAX_EVIDENCE_BYTES),
        _object(new_evidence, MAX_EVIDENCE_BYTES),
    )
    keys = {"schema_version", "valid_until", "billing_contracts", "worker_verification"}
    _need(
        set(old) == set(new) == keys
        and type(old["schema_version"]) is int
        and type(new["schema_version"]) is int
        and old["schema_version"] == new["schema_version"] == 1,
        "evidence_shape",
    )
    expiry, previous = _timestamp(new["valid_until"]), _timestamp(old["valid_until"])
    _need(
        start <= at < expiry
        and 0 <= (at - start).total_seconds() <= observation_max_age_seconds
        and 0 < (expiry - start).total_seconds() <= max_lifetime_seconds
        and expiry > previous,
        "issuance_window",
    )
    _need(
        _canonical(new) == _canonical({**old, "valid_until": new["valid_until"]}),
        "not_expiry_only",
    )
    records = issuer_result.get("records")
    _need(
        issuer_result.get("status") == "EVIDENCE_RENDERED_NOT_INSTALLED"
        and issuer_result.get("blockers") == []
        and type(records) is dict,
        "issuer_refused",
    )
    _need(
        cast(dict[str, object], records).get("evidence") == new,
        "issuer_record_mismatch",
    )
    return sha256(new_evidence)


@dataclass(frozen=True, slots=True)
class PublicationPlan:
    expected_manifest: bytes
    expected_manifest_sha256: str
    next_manifest: bytes
    evidence: bytes


def _prepare_bound_plan(
    *,
    expected_manifest: bytes,
    old_evidence: bytes,
    issuer_result: Mapping[str, object],
    new_evidence: bytes,
    now: datetime,
    issued_at: datetime,
    live_identity: Identity,
    policy_sha256: str,
    max_lifetime_seconds: int,
    observation_max_age_seconds: int,
) -> PublicationPlan:
    """Pure necessary validation only; not root provenance or a publishing permit."""
    current = parse_manifest(expected_manifest)
    _need(current.state in {"ACTIVE", "DRAINING"}, "maintenance_unknown")
    _need(
        current.policy_sha256 == _digest(policy_sha256)
        and current.identity == live_identity,
        "qualification_identity_changed",
    )
    _need(sha256(old_evidence) == current.evidence_sha256, "old_evidence_mismatch")
    _need(
        _timestamp(_object(old_evidence, MAX_EVIDENCE_BYTES).get("valid_until"))
        == current.valid_until,
        "old_evidence_expiry",
    )
    digest = validate_issuance(
        old_evidence,
        new_evidence,
        issuer_result,
        now,
        issued_at=issued_at,
        identity_before=current.identity,
        identity_after=live_identity,
        max_lifetime_seconds=max_lifetime_seconds,
        observation_max_age_seconds=observation_max_age_seconds,
    )
    evidence = _object(new_evidence, MAX_EVIDENCE_BYTES)
    next_manifest = _canonical(
        {
            "version": 1,
            "generation": current.generation + 1,
            "previous_sha256": sha256(expected_manifest),
            "policy_sha256": policy_sha256,
            "state": "ACTIVE",
            "evidence_sha256": digest,
            "issued_at": issued_at.isoformat(),
            "valid_until": evidence["valid_until"],
            "identity": asdict(live_identity),
        }
    )
    parse_manifest(next_manifest)
    return PublicationPlan(
        expected_manifest, sha256(expected_manifest), next_manifest, new_evidence
    )


def prepare_online_publication(
    *,
    expected_manifest: bytes,
    old_evidence: bytes,
    issuer_result: Mapping[str, object],
    new_evidence: bytes,
    now: datetime,
    issued_at: datetime,
    live_identity: Identity,
    policy_sha256: str,
    max_lifetime_seconds: int,
    observation_max_age_seconds: int,
) -> PublicationPlan:
    """Online same-identity CAS data; no global idle or business-grant input.

    Root must hold its issuer-serialization lock AND the shared live-identity
    fence, and obtain the result from the separately approved ONLINE issuer.
    The legacy idle issuer is not silently adapted or bypassed by this function.
    Real root provenance, collector freshness, epoch/generation CAS, complete
    allowed file delta and durable UNKNOWN journal remain publisher obligations.
    """
    _need(
        parse_manifest(expected_manifest).state == "ACTIVE",
        "online_identity_not_active",
    )
    return _prepare_bound_plan(
        expected_manifest=expected_manifest,
        old_evidence=old_evidence,
        issuer_result=issuer_result,
        new_evidence=new_evidence,
        now=now,
        issued_at=issued_at,
        live_identity=live_identity,
        policy_sha256=policy_sha256,
        max_lifetime_seconds=max_lifetime_seconds,
        observation_max_age_seconds=observation_max_age_seconds,
    )


def prepare_legacy_idle_publication(
    *,
    expected_manifest: bytes,
    old_evidence: bytes,
    issuer_result: Mapping[str, object],
    new_evidence: bytes,
    now: datetime,
    issued_at: datetime,
    live_identity: Identity,
    policy_sha256: str,
    max_lifetime_seconds: int,
    observation_max_age_seconds: int,
    counts: Mapping[str, object],
    barrier_state: str,
) -> PublicationPlan:
    """Isolated legacy-idle compatibility; NOT the online product path.

    Preserve the original conservative idle/drain preconditions explicitly.
    This neither changes old receipts nor authorizes replay of any old once.
    """
    _need(barrier_state == "DRAINING", "drain_required")
    require_global_zero(counts)
    return _prepare_bound_plan(
        expected_manifest=expected_manifest,
        old_evidence=old_evidence,
        issuer_result=issuer_result,
        new_evidence=new_evidence,
        now=now,
        issued_at=issued_at,
        live_identity=live_identity,
        policy_sha256=policy_sha256,
        max_lifetime_seconds=max_lifetime_seconds,
        observation_max_age_seconds=observation_max_age_seconds,
    )
