"""Pure, bounded DB-policy derivation inside an unchanged Root installation.

This plan is not authority. The caller must hold the actual Root/PG EX frame,
persist the operation before issuance, CAS the same epoch, and read back. No
clock, grant, existing business H, issuer call or publication is performed here.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import PurePosixPath
from typing import cast
from uuid import UUID

from agent_hub.api.routers.admin import SystemSettingsRequest
from agent_hub.capabilities.review_repository import review_config_sha256
from agent_hub.config.schema import PlatformConfig
from agent_hub.runtime.review_assembly import catalog_fingerprint
from agent_hub.security.secrets import SecretReference

from .lifecycle import (
    Identity,
    QualificationUnavailable,
    _canonical,
    _digest,
    _need,
    _object,
    _timestamp,
    sha256,
)
from .store import (
    InstallationPolicy,
    parse_policy,
    policy_document,
    validate_policy_derivation,
)

_CHECKS = frozenset({"original_pool", "original_lease", "physical_admission", "lazy_stream",
                     "revoke", "root_backend", "exact_consume", "same_run_recovery"})
_MODES = frozenset({"direct", "dispatch", "discuss", "hybrid"})
_BENIGN_SETTINGS = frozenset({"log_level", "channel_entry", "attachment_retention_days",
                            "attachment_max_mb", "temporary_agent_policy", "default_mode",
                            "default_agent_ids"})
_REVIEW_LIMITS = frozenset({"timeout_seconds", "max_input_tokens", "max_output_tokens",
                          "max_reviews_per_run", "max_cost_usd_per_run"})


@dataclass(frozen=True, slots=True)
class RequalificationPlan:
    policy_raw: bytes
    policy_sha256: str
    epoch: int
    identity: Identity
    billing_contracts: tuple[dict[str, object], ...]
    protected_secret_ids: tuple[UUID, ...]


def _document(value: Mapping[str, object]) -> dict[str, object]:
    return _object(_canonical(dict(value)), 4_194_304)


def _reference(value: object) -> str:
    _need(type(value) is str and 0 < len(value) <= 4096, "requal_evidence_reference")
    result = cast(str, value)
    path = PurePosixPath(result)
    _need(path.is_absolute() and ".." not in path.parts and "\x00" not in result
          and str(path) == result and path.is_relative_to("/opt/agent-hub-acceptance"),
          "requal_evidence_reference")
    return result


def _catalog_envelope(base: PlatformConfig, live: PlatformConfig) -> set[str]:
    _need(base.models.keys() == live.models.keys(), "requal_provider_set")
    refs: set[str] = set()
    mutable = {"credential_ref", "context_window_tokens", "max_output_tokens",
               "input_per_million_usd", "output_per_million_usd"}
    for alias, original in base.models.items():
        candidate = live.models[alias]
        _need(original.fallback_model == candidate.fallback_model
              and len(original.deployments) == len(candidate.deployments), "requal_provider_set")
        for old, new in zip(original.deployments, candidate.deployments, strict=True):
            before, after = old.model_dump(mode="json", by_alias=True), new.model_dump(mode="json", by_alias=True)
            _need({k: v for k, v in before.items() if k not in mutable}
                  == {k: v for k, v in after.items() if k not in mutable}, "requal_provider_identity")
            _need((new.context_window_tokens or 65536) <= (old.context_window_tokens or 65536),
                  "requal_provider_capacity")
            _need(old.max_output_tokens is None or (new.max_output_tokens is not None
                  and new.max_output_tokens <= old.max_output_tokens), "requal_provider_capacity")
            for previous, actual in ((old.input_per_million_usd, new.input_per_million_usd),
                                     (old.output_per_million_usd, new.output_per_million_usd)):
                # Preserve an existing unpriced deployment without allowing changes
                # to its pricing availability or relaxing runtime billing admission.
                _need(previous == actual or (previous is not None and actual is not None and actual >= previous),
                      "requal_provider_billing_rate")
            refs.add(new.secret_ref)
    return refs


def _settings_envelope(base: Mapping[str, object], live: Mapping[str, object],
                       catalog: PlatformConfig) -> str:
    before = SystemSettingsRequest.model_validate(base)
    after = SystemSettingsRequest.model_validate(live)
    before_doc, after_doc = before.model_dump(mode="json"), after.model_dump(mode="json")
    variable = _BENIGN_SETTINGS | {"approval_review"}
    _need({k: v for k, v in before_doc.items() if k not in variable}
          == {k: v for k, v in after_doc.items() if k not in variable}, "requal_settings_authority")
    _need(set(after.default_agent_ids) <= {agent.id for agent in catalog.agents}, "requal_default_agent")
    old_review, new_review = before.approval_review.to_payload(), after.approval_review.to_payload()
    _need({k: v for k, v in old_review.items() if k not in _REVIEW_LIMITS}
          == {k: v for k, v in new_review.items() if k not in _REVIEW_LIMITS}, "requal_review_authority")
    for name in _REVIEW_LIMITS:
        _need(Decimal(str(new_review[name])) <= Decimal(str(old_review[name])), "requal_review_budget")
    return review_config_sha256(after.approval_review)


def _billing(base: InstallationPolicy, current: InstallationPolicy, raw: bytes,
             catalog: PlatformConfig, next_catalog_sha: str) -> tuple[dict[str, object], ...]:
    old = _object(raw, 131072)
    _need(set(old) == {"schema_version", "valid_until", "billing_contracts", "worker_verification"}
          and type(old["schema_version"]) is int and old["schema_version"] == 1, "requal_old_evidence")
    _timestamp(old["valid_until"])  # Expired lineage is allowed; never extended by this pure core.
    worker = old["worker_verification"]
    _need(type(worker) is dict, "requal_old_native")
    worker = cast(dict[str, object], worker)
    _need(set(worker) == {"profile_version", "source_sha256", "modes", "checks", "evidence_reference"}
          and type(worker["profile_version"]) is int and worker["profile_version"] == 1
          and worker["source_sha256"] == current.identity.runtime, "requal_old_native")
    for key, expected in (("modes", _MODES), ("checks", _CHECKS)):
        values = worker[key]
        _need(type(values) is list and len(cast(list[object], values)) == len(expected)
              and all(type(v) is str for v in cast(list[object], values))
              and set(cast(list[str], values)) == expected, "requal_old_native")
    _reference(worker["evidence_reference"])
    value = old["billing_contracts"]
    _need(type(value) is list and 0 < len(cast(list[object], value)) <= 1024, "requal_old_billing")
    allowed = {f"{alias}_{index}" for alias, model in catalog.models.items()
               for index in range(1, len(model.deployments) + 1)}
    rows: list[dict[str, object]] = []
    for item in cast(list[object], value):
        _need(type(item) is dict, "requal_old_billing")
        row = cast(dict[str, object], item)
        _need(set(row) == {"tenant_id", "catalog_sha256", "deployment_id", "contract", "evidence_reference"}
              and row["tenant_id"] == str(base.tenant_id)
              and row["catalog_sha256"] == current.identity.catalog
              and type(row["deployment_id"]) is str and row["deployment_id"] in allowed
              and row["contract"] == "single_physical_all_billed_tokens_v1", "requal_old_billing")
        _reference(row["evidence_reference"])
        rows.append(dict(row))
    rows.sort(key=lambda row: (str(row["tenant_id"]), str(row["deployment_id"])))
    # The catalog may contain deployments outside the verified billing subset.
    # Current and genesis pins preserve the exact authorized rows across a catalog edit.
    _need(len({str(row["deployment_id"]) for row in rows}) == len(rows)
          and sha256(_canonical(rows)) == current.identity.provider_contracts, "requal_old_billing")
    genesis_rows = [{**row, "catalog_sha256": base.identity.catalog} for row in rows]
    _need(sha256(_canonical(genesis_rows)) == base.identity.provider_contracts,
          "requal_billing_independent_envelope")
    return tuple({**row, "catalog_sha256": next_catalog_sha} for row in rows)


def _plan(base: InstallationPolicy, baseline_catalog: Mapping[str, object],
          baseline_settings: Mapping[str, object], live: Mapping[str, object],
          old_evidence: bytes) -> RequalificationPlan:
    _need(type(base) is InstallationPolicy, "requal_root_policy")
    parse_policy(_canonical(policy_document(base)))
    current = live.get("current_effective_policy")
    _need(type(current) is InstallationPolicy, "requal_effective_policy")
    current = cast(InstallationPolicy, current)
    validate_policy_derivation(base, current)
    current_sha = _digest(live.get("current_policy_sha256"))
    control = live.get("control")
    _need(type(control) is dict, "requal_control")
    control = cast(dict[str, object], control)
    _need(set(control) == {"epoch", "policy_sha256", "state", "tenant_id", "protected_secret_ids"}
          and type(control["epoch"]) is int and 0 < control["epoch"] < 2**63
          and control["state"] == "REQUALIFICATION_REQUIRED"
          and control["policy_sha256"] == current_sha
          and str(control["tenant_id"]) == str(base.tenant_id), "requal_control")
    ids = control["protected_secret_ids"]
    _need(type(ids) in (list, tuple) and 0 < len(cast(list[object], ids)) <= 1024, "requal_protected_ids")
    expected = {str(SecretReference.parse(base.tenant_id, ref).secret_id) for ref in current.secret_fingerprints}
    _need(len(cast(list[object], ids)) == len(expected)
          and {str(value) for value in cast(list[object], ids)} == expected, "requal_protected_ids")
    original_catalog, original_settings = _document(baseline_catalog), _document(baseline_settings)
    genesis = PlatformConfig.model_validate(original_catalog)
    _need(catalog_fingerprint(genesis) == base.identity.catalog
          and sha256(_canonical(original_settings)) == base.identity.settings
          and review_config_sha256(SystemSettingsRequest.model_validate(original_settings).approval_review)
          == base.approval_review_sha256, "requal_genesis_material")
    catalog_value, settings_value = live.get("catalog_document"), live.get("system_settings")
    _need(isinstance(catalog_value, Mapping) and isinstance(settings_value, Mapping), "requal_live_material")
    catalog = PlatformConfig.model_validate(_document(cast(Mapping[str, object], catalog_value)))
    settings = _document(cast(Mapping[str, object], settings_value))
    refs = _catalog_envelope(genesis, catalog)
    review_sha = _settings_envelope(original_settings, settings, catalog)
    catalog_sha = catalog_fingerprint(catalog)
    version = live.get("catalog_version")
    _need(type(version) is int and current.catalog_version <= version < 2**63
          and (catalog_sha == current.identity.catalog or version > current.catalog_version),
          "requal_catalog_version")
    fingerprints = live.get("secret_fingerprints")
    _need(type(fingerprints) is dict and 0 < len(cast(dict[str, object], fingerprints)) <= 100_000,
          "requal_secret_snapshot")
    fingerprints = cast(dict[str, object], fingerprints)
    selected: dict[str, str] = {}
    for reference in sorted(refs):
        SecretReference.parse(base.tenant_id, reference)
        selected[reference] = _digest(fingerprints.get(reference))
    rows = _billing(base, current, old_evidence, catalog, catalog_sha)
    identity = replace(base.identity, catalog=catalog_sha, settings=sha256(_canonical(settings)),
                       provider_contracts=sha256(_canonical(rows)))
    policy = replace(base, identity=identity, catalog_version=cast(int, version),
                     approval_review_sha256=review_sha, secret_fingerprints=selected)
    raw = _canonical(policy_document(policy))
    _need(parse_policy(raw) == policy, "requal_policy_roundtrip")
    return RequalificationPlan(raw, sha256(raw), cast(int, control["epoch"]), identity, rows,
                              tuple(SecretReference.parse(base.tenant_id, ref).secret_id for ref in selected))


def plan_requalification(base_policy: InstallationPolicy, baseline_catalog: Mapping[str, object],
                         baseline_settings: Mapping[str, object], live_snapshot: Mapping[str, object],
                         old_evidence: bytes) -> RequalificationPlan:
    """Derive only within Genesis; actual authority and crash recovery are external."""
    try:
        return _plan(base_policy, baseline_catalog, baseline_settings, live_snapshot, old_evidence)
    except QualificationUnavailable:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise QualificationUnavailable("requal_invalid_material") from None
