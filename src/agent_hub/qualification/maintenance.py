"""One root service transaction; never invoke an old operational once entry.

The production caller owns issuer EX. Its frame owns filesystem SH and the
same PostgreSQL transaction from collection through durable readback. Injectable
boundaries below support crash tests; the installed entry uses only root ones.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

from .issuance import Claim, IssuanceIO, IssuanceLedger
from .lifecycle import (
    PublicationPlan,
    QualificationUnavailable,
    _canonical,
    _need,
    parse_manifest,
    prepare_online_publication,
    sha256,
)
from .publication import JournaledPublisher, PublicationIO
from .store import InstallationPolicy


class ServiceIO(IssuanceIO, PublicationIO, Protocol):
    pass


class IdentityFrame(Protocol):
    @property
    def epoch(self) -> int: ...
    @property
    def policy_sha256(self) -> str: ...


class Collector(Protocol):
    async def collect(self, frame: IdentityFrame) -> dict[str, object]: ...


class Issuer(Protocol):
    def issue(self, claim: Claim, observation: dict[str, object]) -> dict[str, object]: ...


class MaintenanceService:
    def __init__(self, io: ServiceIO, policy: InstallationPolicy, policy_sha256: str,
                 frame: Callable[[], AbstractAsyncContextManager[IdentityFrame]],
                 collector: Collector, issuer: Issuer) -> None:
        self.io, self.policy, self.policy_sha256 = io, policy, policy_sha256
        self.frame, self.collector, self.issuer = frame, collector, issuer

    def _plan(self, claim: Claim, old_evidence: bytes, result: dict[str, object],
              now: datetime) -> PublicationPlan:
        records = cast(dict[str, object], result["records"])
        return prepare_online_publication(expected_manifest=claim.expected_manifest,
            old_evidence=old_evidence, issuer_result=result, new_evidence=_canonical(records["evidence"]),
            now=now, issued_at=claim.issued_at, live_identity=self.policy.identity,
            policy_sha256=self.policy_sha256, max_lifetime_seconds=self.policy.max_lifetime_seconds,
            observation_max_age_seconds=self.policy.observation_max_age_seconds)

    def _publish_unrecorded_result(
        self, ledger: IssuanceLedger, publisher: JournaledPublisher, held: IdentityFrame,
        *, saved: tuple[Claim, str] | None = None,
    ) -> str | None:
        pending = ledger.preview_unrecorded_result()
        if saved is not None:
            _need(pending is not None and (pending.claim, pending.digest) == saved,
                  "maintenance_unrecorded_result_changed")
        if pending is None:
            return None
        claim = pending.claim
        if (claim.policy_sha256 != self.policy_sha256 or claim.epoch != held.epoch
                or claim.expected_manifest != self.io.current()):
            return None
        current = parse_manifest(claim.expected_manifest)
        old_evidence = self.io.evidence(current.evidence_sha256)
        max_age = self.policy.observation_max_age_seconds
        now = datetime.now(UTC)
        if (not pending.abort_recorded and 0 <= (now-claim.issued_at).total_seconds() <= max_age
                and now < claim.valid_until):
            plan = self._plan(claim, old_evidence, pending.result, now)
            if ledger.prepare_publish(plan, unrecorded=(claim, pending.digest, max_age)):
                return self._finish(ledger, publisher, claim, plan, old_evidence)
        # A later wall-clock rollback cannot authorize a result already refused.
        ledger.abort_unrecorded_result(claim, pending.digest)
        return "ABORTED_STALE_NO_REISSUE"

    def _finish(
        self, ledger: IssuanceLedger, publisher: JournaledPublisher,
        claim: Claim, plan: PublicationPlan, old_evidence: bytes,
    ) -> str:
        publisher.commit(plan, operation_id=claim.operation_id)
        ledger.complete()
        _need(self.io.current() == plan.next_manifest
              and self.io.evidence(sha256(old_evidence)) == old_evidence,
              "maintenance_final_readback")
        return "COMMITTED"

    async def run(self, *, recover_only: bool = False) -> str:
        ledger = IssuanceLedger(self.io, max_lifetime_seconds=self.policy.max_lifetime_seconds)
        publisher = JournaledPublisher(self.io)
        # This frame is intentionally outside every recovery/claim/issuer/CAS
        # call; releasing PG SH after collection would create a TOCTOU permit.
        async with self.frame() as held:
            _need(held.policy_sha256 == self.policy_sha256, "maintenance_policy_changed")
            publisher.recover()
            # The immutable result already exists. Validate it against the
            # reconciled state, then persist its digest and plan in one head.
            outcome = self._publish_unrecorded_result(ledger, publisher, held)
            if outcome is not None:
                return outcome
            state = ledger.recover()
            if state == "HELD_UNKNOWN":
                return state
            if state == "COMPLETED_NO_REISSUE":
                return state
            if recover_only and state not in {"RESULT_RECOVERED_NO_REISSUE", "RESULT_SAVED"}:
                return state
            expected = self.io.current()
            current = parse_manifest(expected)
            _need(current.policy_sha256 == self.policy_sha256
                  and current.identity == self.policy.identity
                  and current.state == "ACTIVE", "maintenance_identity_changed")
            resume = state in {"RESULT_SAVED", "RESULT_RECOVERED_NO_REISSUE"}
            if not resume and (current.valid_until-datetime.now(UTC)).total_seconds() > self.policy.renew_before_seconds:
                return "NOT_DUE"
            old_evidence = self.io.evidence(current.evidence_sha256)
            if resume:
                _head, claim = ledger._head()
                _need(claim.epoch == held.epoch and claim.expected_manifest == expected,
                      "maintenance_recovery_identity_changed")
                now = datetime.now(UTC)
                if now >= claim.valid_until or (
                    (now-claim.issued_at).total_seconds() > self.policy.observation_max_age_seconds
                ):
                    ledger.abort_unpublished("result_stale")
                    return "ABORTED_STALE_NO_REISSUE"
                plan = self._plan(claim, old_evidence, ledger.load_result(), datetime.now(UTC))
            else:
                observation = await self.collector.collect(held)
                issued_at = datetime.now(UTC)
                claim = ledger.begin(expected_manifest=expected, policy_sha256=self.policy_sha256,
                    epoch=held.epoch, issued_at=issued_at,
                    valid_until=issued_at+timedelta(seconds=self.policy.max_lifetime_seconds))
                # CLAIMED is durable before the sole actual issuer invocation.
                try:
                    result = self.issuer.issue(claim, observation)
                    digest = ledger.save_result(claim, result, record_saved_phase=False)
                except Exception:  # noqa: BLE001 - no exception message/source/secret exits.
                    ledger.recover()  # no result -> durable HELD_UNKNOWN, never another issue.
                    raise QualificationUnavailable("maintenance_unknown") from None
                outcome = self._publish_unrecorded_result(ledger, publisher, held, saved=(claim, digest))
                _need(outcome is not None, "maintenance_unrecorded_result_changed")
                return cast(str, outcome)
            ledger.prepare_publish(plan)
            return self._finish(ledger, publisher, claim, plan, old_evidence)
