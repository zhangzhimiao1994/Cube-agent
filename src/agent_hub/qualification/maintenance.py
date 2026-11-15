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
                 collector: Collector, issuer: Issuer) -> None:
        self.io, self.policy, self.policy_sha256 = io, policy, policy_sha256
        self.frame, self.collector, self.issuer = frame, collector, issuer

    async def run(self, *, recover_only: bool = False) -> str:
        ledger = IssuanceLedger(self.io, max_lifetime_seconds=self.policy.max_lifetime_seconds)
        publisher = JournaledPublisher(self.io)
        # This frame is intentionally outside every recovery/claim/issuer/CAS
        # call; releasing PG SH after collection would create a TOCTOU permit.
        async with self.frame() as held:
            _need(held.policy_sha256 == self.policy_sha256, "maintenance_policy_changed")
            publisher.recover()
            state = ledger.recover()
            if state == "HELD_UNKNOWN":
                return state
            # A recovered saved result may be published below, never issued again.
            if (state in {"COMPLETED_NO_REISSUE", "RESULT_RECOVERED_NO_REISSUE"}
                    and state == "COMPLETED_NO_REISSUE"):
                return state
            if recover_only and state not in {"RESULT_RECOVERED_NO_REISSUE", "RESULT_SAVED"}:
                return state
            expected = self.io.current()
            current = parse_manifest(expected)
            _need(current.policy_sha256 == self.policy_sha256
                  and current.identity == self.policy.identity
                  and current.state == "ACTIVE", "maintenance_identity_changed")
            resume = state in {"RESULT_SAVED", "RESULT_RECOVERED_NO_REISSUE"}
            now = datetime.now(UTC)
            if not resume and (current.valid_until-now).total_seconds() > self.policy.renew_before_seconds:
                return "NOT_DUE"
            old_evidence = self.io.evidence(current.evidence_sha256)
            if resume:
                _head, claim = ledger._head()
                _need(claim.epoch == held.epoch and claim.expected_manifest == expected,
                      "maintenance_recovery_identity_changed")
                if (now-claim.issued_at).total_seconds() > self.policy.observation_max_age_seconds:
                    ledger.abort_unpublished("result_stale")
                    return "ABORTED_STALE_NO_REISSUE"
                result = ledger.load_result()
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
            records = cast(dict[str, object], result["records"])
            evidence = _canonical(records["evidence"])
            plan = prepare_online_publication(expected_manifest=expected,
                old_evidence=old_evidence, issuer_result=result, new_evidence=evidence,
                now=datetime.now(UTC), issued_at=claim.issued_at, live_identity=self.policy.identity,
                policy_sha256=self.policy_sha256, max_lifetime_seconds=self.policy.max_lifetime_seconds,
                observation_max_age_seconds=self.policy.observation_max_age_seconds)
            ledger.prepare_publish(plan)
            publisher.commit(plan, operation_id=claim.operation_id)
            ledger.complete()
            _need(self.io.current() == plan.next_manifest
                  and self.io.evidence(current.evidence_sha256) == old_evidence,
                  "maintenance_final_readback")
            return "COMMITTED"
