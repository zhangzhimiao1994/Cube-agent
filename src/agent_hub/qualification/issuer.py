"""Root-service online issuer using the approved original pure renderer.

Historical idle/first-install checks stay in OriginalChainVerifier. They are not
replayed or deleted here. The actual service must hold its real PG shared
transaction throughout this call and CAS/readback; observation JSON is never a
lock token, authority, or a replacement for root installation/provenance.
"""

from __future__ import annotations

import asyncio
import os
import types
from dataclasses import asdict
from datetime import UTC, datetime
from typing import cast

from .issuance import Claim
from .lifecycle import (
    QualificationUnavailable,
    _canonical,
    _need,
    _object,
    _timestamp,
    parse_manifest,
    validate_issuance,
)
from .locking import RootIdentityBackend, _held
from .provenance import VerifiedAncestry
from .publication import harden_root_process
from .store import InstallationPolicy, RootFileStore, stamp


def _root_context(policy: InstallationPolicy, claim: Claim) -> bytes:
    """Recheck actual held native scope and the durable pre-issuer claim."""
    held = _held.get()
    _need(held is not None and held.pid == os.getpid() and held.lease.held
          and not held.exclusive and not held.lease.exclusive,
          "online_identity_fence_required")
    assert held is not None
    _need(held.task is asyncio.current_task(), "online_identity_task_changed")
    harden_root_process()
    store = RootFileStore()
    actual_policy, digest = store.effective_installation()
    _need(actual_policy == policy and digest == claim.policy_sha256, "online_root_policy_changed")
    with store.control.held() as parent:
        _need(stamp(os.stat("identity.lock", dir_fd=parent, follow_symlinks=False))
              == stamp(os.fstat(held.lease.fd)), "online_identity_inode_changed")
    control = RootIdentityBackend()._snapshot()
    _need(control.state == "ACTIVE" and control.epoch == claim.epoch
          and control.policy_sha256 == digest, "online_identity_epoch_changed")
    _need(store.read_manifest() == claim.expected_manifest, "online_manifest_changed")
    head = _object(store.control.read("issuance.json", maximum=65536), 65536)
    _need(type(head.get("version")) is int and head["version"] == 1
          and head.get("phase") == "CLAIMED"
          and head.get("claim") == claim.document() and head.get("result_sha256") is None,
          "online_durable_claim_required")
    current = parse_manifest(claim.expected_manifest)
    _need(current.policy_sha256 == digest and current.identity == policy.identity
          and current.state == "ACTIVE", "online_installed_identity_changed")
    return store.read_evidence(current.evidence_sha256)


class OnlineIssuer:
    """No public request/CLI boundary; ancestry comes from the root verifier."""

    def __init__(self, ancestry: VerifiedAncestry, policy: InstallationPolicy) -> None:
        self.ancestry, self.policy = ancestry, policy

    def _observation(self, claim: Claim, observation: dict[str, object]) -> dict[str, object]:
        # Freeze bounded JSON once. Do not carry old observations/sections into
        # live output and never accept a caller's `fenced` boolean as evidence.
        value = _object(_canonical(observation), 131072)
        _need(value.get("schema") == "review-activation-observation-v1"
              and value.get("origin") == "linux_readonly" and value.get("frozen") is False,
              "online_observation_shape")
        _need(type(value.get("epoch")) is int and value["epoch"] == claim.epoch
              and value.get("policy_sha256") == claim.policy_sha256
              and value.get("manifest_sha256") == claim.expected_manifest_sha256
              and value.get("identity") == asdict(self.policy.identity), "online_observation_identity")
        now = datetime.now(UTC)
        observed_at = _timestamp(value.get("observed_at"))
        _need(0 <= (now - observed_at).total_seconds() <= self.policy.observation_max_age_seconds
              and 0 <= (now - claim.issued_at).total_seconds() <= self.policy.observation_max_age_seconds
              and now < claim.valid_until
              and 0 < (claim.valid_until - claim.issued_at).total_seconds()
              <= self.policy.max_lifetime_seconds, "online_observation_window")
        candidate = value.get("plan_candidate")
        _need(type(candidate) is dict, "online_candidate_shape")
        candidate = cast(dict[str, object], candidate)
        _need(candidate.get("tenant_id") == str(self.policy.tenant_id)
              and candidate.get("release_path") == str(self.policy.release.as_posix())
              and candidate.get("source_sha256") == self.policy.identity.runtime,
              "online_candidate_identity")
        sections = value.get("sections")
        _need(type(sections) is dict, "online_sections_shape")
        catalog = cast(dict[str, object], sections).get("catalog")
        _need(type(catalog) is dict, "online_catalog_shape")
        catalog = cast(dict[str, object], catalog)
        _need(catalog.get("status") == "observed" and type(catalog.get("metadata")) is dict,
              "online_catalog_unobserved")
        metadata = cast(dict[str, object], catalog["metadata"])
        _need(metadata.get("official_endpoint") is True
              and metadata.get("metadata_patch_eligible") is True
              and metadata.get("catalog_after_sha256") == self.policy.identity.catalog,
              "online_catalog_identity")
        return value

    def issue(self, claim: Claim, observation: dict[str, object]) -> dict[str, object]:
        try:
            old_evidence = _root_context(self.policy, claim)
            live = self._observation(claim, observation)
            ancestry, normal, original = self.ancestry, self.ancestry.normal, self.ancestry.original
            _need(ancestry.source["revision"] == self.policy.revision
                  and ancestry.source["runtime_source_sha256"] == self.policy.identity.runtime,
                  "online_ancestry_target")
            request = dict(ancestry.request)
            request["valid_until"] = claim.valid_until.isoformat()
            request["coverage"] = normal.mapping(ancestry.proofs)
            artifacts = request["artifacts"]

            def current_proofs(
                req: dict[str, object], src: dict[str, object], paths: dict[str, str],
            ) -> dict[str, object]:
                base = {key: value for key, value in req.items() if key != "coverage"}
                source, _review, proofs = normal.chain(base, original)
                _need(source == ancestry.source == src and proofs == ancestry.proofs
                      and paths == artifacts and req["coverage"] == normal.mapping(proofs),
                      "online_proof_chain_changed")
                return cast(dict[str, object], proofs)

            def read_pin(spec: object) -> dict[str, object]:
                return cast(dict[str, object], normal.value(spec, artifacts, original))

            # Same reviewed pure renderer code as the normal issuer. Adapt only
            # the current proof/index lookup and root-pinned read descriptors;
            # do not replace its native/mode/release/catalog/expiry checks.
            namespace = dict(vars(original), _issuance_proofs=current_proofs, read_pin=read_pin)
            renderer = types.FunctionType(original.render_records.__code__, namespace)
            records = _object(_canonical(renderer(request, live, ancestry.source, artifacts)), 131072)
            _need(set(records) == {"provider_record", "native_record", "evidence"},
                  "online_records_shape")
            result: dict[str, object] = {
                "status": "EVIDENCE_RENDERED_NOT_INSTALLED", "blockers": [], "records": records,
            }
            validate_issuance(
                old_evidence, _canonical(records["evidence"]), result, datetime.now(UTC),
                issued_at=claim.issued_at, identity_before=self.policy.identity,
                identity_after=self.policy.identity,
                max_lifetime_seconds=self.policy.max_lifetime_seconds,
                observation_max_age_seconds=self.policy.observation_max_age_seconds,
            )
            return result
        except QualificationUnavailable:
            raise
        except Exception:  # noqa: BLE001 - no source/observation/private exception body escapes.
            raise QualificationUnavailable("online_issuance_rejected") from None
