"""One root service transaction; never invoke an old operational once entry.

The production caller owns issuer EX. Its frame owns filesystem SH and the
same PostgreSQL transaction from collection through durable readback. Injectable
boundaries below support crash tests; the installed entry uses only root ones.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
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
                 collector: Collector, issuer: Issuer, *,
                 reconcile_files: Callable[[IdentityFrame], Awaitable[None]] | None = None) -> None:
        self.io, self.policy, self.policy_sha256 = io, policy, policy_sha256
        self.frame, self.collector, self.issuer = frame, collector, issuer
        self.reconcile_files = reconcile_files

    def _plan(self, claim: Claim, old_evidence: bytes, result: dict[str, object],
              now: datetime) -> PublicationPlan:
        records = cast(dict[str, object], result["records"])
        return prepare_online_publication(expected_manifest=claim.expected_manifest,
            old_evidence=old_evidence, issuer_result=result, new_evidence=_canonical(records["evidence"]),
            now=now, issued_at=claim.issued_at, live_identity=self.policy.identity,
            policy_sha256=self.policy_sha256, max_lifetime_seconds=self.policy.max_lifetime_seconds,
            observation_max_age_seconds=self.policy.observation_max_age_seconds)

    def _preview_recovery(
        self, ledger: IssuanceLedger, held: IdentityFrame,
    ) -> tuple[Claim, str, PublicationPlan] | None:
        pending = ledger.preview_unrecorded_result()
        if pending is None:
            return None
        claim, digest, result = pending
        if (claim.policy_sha256 != self.policy_sha256 or claim.epoch != held.epoch
                or claim.expected_manifest != self.io.current()):
            return None
        current = parse_manifest(claim.expected_manifest)
        old_evidence = self.io.evidence(current.evidence_sha256)
        return claim, digest, self._plan(claim, old_evidence, result, datetime.now(UTC))

    async def run(self, *, recover_only: bool = False) -> str:
        ledger = IssuanceLedger(self.io, max_lifetime_seconds=self.policy.max_lifetime_seconds)
        publisher = JournaledPublisher(self.io)
        # This frame is intentionally outside every recovery/claim/issuer/CAS
        # call; releasing PG SH after collection would create a TOCTOU permit.
        async with self.frame() as held:
            _need(held.policy_sha256 == self.policy_sha256, "maintenance_policy_changed")
            # Check the original result's freshness under the live identity
            # locks before filesystem and ledger recovery can delay it.
            try:
                preview = self._preview_recovery(ledger, held)
            except QualificationUnavailable:
                # An incomplete filesystem view may require reconciliation
                # first. Only a validated preview can carry its plan forward.
                preview = None
            if self.reconcile_files is not None:
                await self.reconcile_files(held)
            publisher.recover()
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
            plan = None
            if resume:
                head, claim = ledger._head()
                _need(claim.epoch == held.epoch and claim.expected_manifest == expected,
                      "maintenance_recovery_identity_changed")
                if preview is not None and state == "RESULT_RECOVERED_NO_REISSUE":
                    original, digest, plan = preview
                    _need(original == claim and head["result_sha256"] == digest,
                          "maintenance_recovery_result_changed")
                now = datetime.now(UTC)
                if now >= claim.valid_until or (
                    plan is None and
                    (now-claim.issued_at).total_seconds() > self.policy.observation_max_age_seconds
                ):
                    ledger.abort_unpublished("result_stale")
                    return "ABORTED_STALE_NO_REISSUE"
                if plan is None:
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
                    ledger.save_result(claim, result)
                except Exception:  # noqa: BLE001 - no exception message/source/secret exits.
                    ledger.recover()  # no result -> durable HELD_UNKNOWN, never another issue.
                    raise QualificationUnavailable("maintenance_unknown") from None
                plan = self._plan(claim, old_evidence, result, datetime.now(UTC))
            ledger.prepare_publish(plan)
            publisher.commit(plan, operation_id=claim.operation_id)
            ledger.complete()
            _need(self.io.current() == plan.next_manifest
                  and self.io.evidence(current.evidence_sha256) == old_evidence,
                  "maintenance_final_readback")
            return "COMMITTED"
