"""Pure policy plans; no Root/PG/issuer, no existing business record mutation."""
from __future__ import annotations

import copy
import importlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any
from uuid import UUID

import pytest

from agent_hub.api.routers.admin import SystemSettingsRequest
from agent_hub.capabilities.review_repository import review_config_sha256
from agent_hub.config.schema import PlatformConfig
from agent_hub.qualification.lifecycle import Identity, _canonical, sha256
from agent_hub.qualification.store import InstallationPolicy, parse_policy, policy_document
from agent_hub.runtime.review_assembly import catalog_fingerprint

TENANT = UUID("00000000-0000-4000-8000-000000000001")
OLD_REF = "secret://00000000-0000-4000-8000-000000000002"
NEW_REF = "secret://00000000-0000-4000-8000-000000000003"
CHECKS = ["original_pool", "original_lease", "physical_admission", "lazy_stream",
          "revoke", "root_backend", "exact_consume", "same_run_recovery"]


def api() -> ModuleType:
    try:
        return importlib.import_module("agent_hub.qualification.requalification")
    except ModuleNotFoundError:
        pytest.fail("actual requalification core missing")


def fixture(*, unpriced_deployment: bool = False) -> tuple[
    InstallationPolicy, dict[str, Any], dict[str, Any], bytes, dict[str, Any]
]:
    catalog = PlatformConfig.model_validate({
        "models": {"deepseek": {"deployments": [{
            "provider": "deepseek", "model": "deepseek-v4-flash", "api_base": "https://api.deepseek.com",
            "credential_ref": OLD_REF, "quota_scope_id": "org-root-approved",
            "context_window_tokens": 1048576, "max_output_tokens": 393216,
            "input_per_million_usd": "0.3", "output_per_million_usd": "1.2",
        }]}}, "agents": [{"id": "main", "role": "main", "prompt": "initial", "model": "deepseek"}],
    }).model_dump(mode="json", by_alias=True)
    if unpriced_deployment:
        unpriced = copy.deepcopy(catalog["models"]["deepseek"])
        unpriced["deployments"][0].update(input_per_million_usd=None, output_per_million_usd=None)
        catalog["models"]["unpriced"] = unpriced
    settings = SystemSettingsRequest.model_validate({"approval_review": {
        "engine": "rules_then_model", "reviewer_logical_model": "deepseek", "max_cost_usd_per_run": "1.00",
    }}).model_dump(mode="json")
    catalog_sha = catalog_fingerprint(PlatformConfig.model_validate(catalog))
    contracts = [{"tenant_id": str(TENANT), "catalog_sha256": catalog_sha,
                  "deployment_id": "deepseek_1", "contract": "single_physical_all_billed_tokens_v1",
                  "evidence_reference": "/opt/agent-hub-acceptance/root-approved/provider.json"}]
    identity = Identity(source="a" * 64, runtime="b" * 64, resources="c" * 64,
                        dependencies="d" * 64, configuration="e" * 64,
                        catalog=catalog_sha, settings=sha256(_canonical(settings)),
                        provider_contracts=sha256(_canonical(contracts)), provenance="f" * 64)
    policy = InstallationPolicy(
        revision="1" * 40, tree="2" * 40, release_stamp="20261115000000", identity=identity,
        tenant_id=TENANT, catalog_version=1,
        approval_review_sha256=review_config_sha256(SystemSettingsRequest.model_validate(settings).approval_review),
        secret_fingerprints={OLD_REF: "3" * 64}, max_lifetime_seconds=21600,
        observation_max_age_seconds=30, renew_before_seconds=600,
        source_files={"fixture.py": "4" * 64}, resource_files={"fixture.py": "4" * 64},
        dependency_files={"fixture": "5" * 64}, configuration_files={"/etc/agent-hub/fixture": "6" * 64},
        provenance_files={"fixture.json": "7" * 64}, issuer_code={"fixture.py": "8" * 64},
    )
    evidence = _canonical({
        "schema_version": 1, "valid_until": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "billing_contracts": contracts, "worker_verification": {
            "profile_version": 1, "source_sha256": identity.runtime,
            "modes": ["direct", "dispatch", "discuss", "hybrid"], "checks": CHECKS,
            "evidence_reference": "/opt/agent-hub-acceptance/root-approved/native",
        },
    })
    current_sha = sha256(_canonical(policy_document(policy)))
    live = {"current_effective_policy": policy, "current_policy_sha256": current_sha,
            "control": {"epoch": 7, "policy_sha256": current_sha, "state": "REQUALIFICATION_REQUIRED",
                        "tenant_id": str(TENANT), "protected_secret_ids": [OLD_REF.removeprefix("secret://")]},
            "catalog_version": 1, "catalog_document": copy.deepcopy(catalog),
            "system_settings": copy.deepcopy(settings), "secret_fingerprints": {OLD_REF: "3" * 64}}
    return policy, catalog, settings, evidence, live


def plan(q: ModuleType, data: tuple[Any, ...]) -> Any:
    base, catalog, settings, evidence, live = data
    return q.plan_requalification(base, catalog, settings, live, evidence)


def test_same_provider_secret_rotation_and_nonsecurity_settings_are_recoverable() -> None:
    q = api()
    data = fixture()
    base, _, _, old, live = data
    live["catalog_version"] = 2
    live["catalog_document"]["models"]["deepseek"]["deployments"][0]["credential_ref"] = NEW_REF
    live["catalog_document"]["agents"][0]["prompt"] = "updated non-provider agent prompt"
    live["system_settings"]["log_level"] = "error"
    live["secret_fingerprints"] = {NEW_REF: "9" * 64, OLD_REF: "3" * 64}
    derived = plan(q, data)
    policy = parse_policy(derived.policy_raw)
    assert policy.secret_fingerprints == {NEW_REF: "9" * 64}
    assert policy.catalog_version == 2 and derived.epoch == 7
    assert policy.identity.runtime == base.identity.runtime and policy.max_lifetime_seconds == 21600
    assert derived.policy_sha256 == sha256(derived.policy_raw)
    assert derived.billing_contracts[0]["evidence_reference"] in old.decode()
    assert derived.billing_contracts[0]["catalog_sha256"] == policy.identity.catalog
    assert "valid_until" not in policy_document(policy)


def test_settings_only_change_preserves_unpriced_deployment_without_granting_pricing() -> None:
    q = api()
    data = fixture(unpriced_deployment=True)
    base, _, _, _, live = data
    live["system_settings"]["log_level"] = "error"

    derived = plan(q, data)
    assert derived.identity.settings != base.identity.settings
    assert derived.identity.catalog == base.identity.catalog
    assert derived.identity.provider_contracts == base.identity.provider_contracts
    assert [row["deployment_id"] for row in derived.billing_contracts] == ["deepseek_1"]

    live["catalog_version"] = 2
    deployment = live["catalog_document"]["models"]["unpriced"]["deployments"][0]
    deployment.update(input_per_million_usd="0.3", output_per_million_usd="1.2")
    with pytest.raises(ValueError, match="requal_provider_billing_rate"):
        plan(q, data)


@pytest.mark.parametrize("change", ["provider", "context", "price", "review_budget", "unknown_settings"])
def test_root_static_provider_and_budget_envelope_cannot_be_enlarged(change: str) -> None:
    q = api()
    data = fixture()
    live = data[-1]
    deployment = live["catalog_document"]["models"]["deepseek"]["deployments"][0]
    live["catalog_version"] = 2
    if change == "provider":
        deployment["api_base"] = "https://other-provider.invalid"
    elif change == "context":
        deployment["context_window_tokens"] = 1048577
    elif change == "price":
        deployment["input_per_million_usd"] = "0.299999"
    elif change == "review_budget":
        live["system_settings"]["approval_review"]["max_input_tokens"] += 1
    else:
        live["system_settings"]["unknown_model_budget"] = 1000000
    with pytest.raises(ValueError):
        plan(q, data)


def test_static_source_change_is_not_a_database_requalification() -> None:
    q = api()
    data = fixture()
    current = data[0]
    data[-1]["current_effective_policy"] = replace(current, tree="9" * 40)
    with pytest.raises(ValueError):
        plan(q, data)


def test_unsupported_or_unknown_state_is_not_a_fenced_permission() -> None:
    q = api()
    data = fixture()
    data[-1]["control"]["state"] = "HELD_UNKNOWN"
    with pytest.raises(ValueError):
        plan(q, data)


def test_second_generation_may_restore_genesis_limits_without_new_billing_authority() -> None:
    q = api()
    data = fixture()
    base, catalog, settings, evidence, live = data
    live["catalog_version"] = 2
    deployment = live["catalog_document"]["models"]["deepseek"]["deployments"][0]
    deployment["context_window_tokens"] = 524288
    deployment["max_output_tokens"] = 131072
    live["system_settings"]["approval_review"]["max_input_tokens"] = 2048
    first = plan(q, data)
    lowered = parse_policy(first.policy_raw)
    old = json.loads(evidence)
    old["billing_contracts"] = first.billing_contracts
    live["current_effective_policy"] = lowered
    live["current_policy_sha256"] = first.policy_sha256
    live["control"]["policy_sha256"] = first.policy_sha256
    live["control"]["epoch"] += 1
    live["catalog_document"] = copy.deepcopy(catalog)
    live["catalog_version"] = 3
    live["system_settings"] = copy.deepcopy(settings)
    restored = q.plan_requalification(base, catalog, settings, live, _canonical(old))
    final = parse_policy(restored.policy_raw)
    assert final.identity == base.identity
    assert final.approval_review_sha256 == base.approval_review_sha256
    assert restored.epoch == 8 and final.catalog_version == 3
    assert final.max_lifetime_seconds == 21600


def test_forged_current_billing_hash_cannot_replace_genesis_independent_evidence() -> None:
    q = api()
    data = fixture()
    base, catalog, settings, evidence, live = data
    old = json.loads(evidence)
    old["billing_contracts"][0]["evidence_reference"] = "/opt/agent-hub-acceptance/unreviewed/provider.json"
    forged = replace(base, identity=replace(base.identity,
                     provider_contracts=sha256(_canonical(old["billing_contracts"]))))
    live["current_effective_policy"] = forged
    live["current_policy_sha256"] = sha256(_canonical(policy_document(forged)))
    live["control"]["policy_sha256"] = live["current_policy_sha256"]
    with pytest.raises(ValueError, match="requal_billing_independent_envelope"):
        q.plan_requalification(base, catalog, settings, live, _canonical(old))


def test_catalog_member_without_genesis_contract_cannot_acquire_billing_authority() -> None:
    q = api()
    base, catalog, settings, evidence, live = fixture(unpriced_deployment=True)
    old = json.loads(evidence)
    previous = old["billing_contracts"][0]
    old["billing_contracts"].append({**previous, "deployment_id": "unpriced_1"})
    forged = replace(base, identity=replace(base.identity,
                     provider_contracts=sha256(_canonical(old["billing_contracts"]))))
    live["current_effective_policy"] = forged
    live["current_policy_sha256"] = sha256(_canonical(policy_document(forged)))
    live["control"]["policy_sha256"] = live["current_policy_sha256"]

    with pytest.raises(ValueError, match="requal_billing_independent_envelope"):
        q.plan_requalification(base, catalog, settings, live, _canonical(old))


def test_alltenant_snapshot_does_not_grant_unreferenced_secret_and_missing_ref_is_rejected() -> None:
    q = api()
    data = fixture()
    data[-1]["secret_fingerprints"][NEW_REF] = "a" * 64
    assert parse_policy(plan(q, data).policy_raw).secret_fingerprints == {OLD_REF: "3" * 64}
    del data[-1]["secret_fingerprints"][OLD_REF]
    with pytest.raises(ValueError):
        plan(q, data)


def test_in_place_credential_rotation_keeps_exact_protected_ids_and_provider_envelope() -> None:
    q = api()
    data = fixture()
    data[-1]["secret_fingerprints"][OLD_REF] = "c" * 64
    result = plan(q, data)
    policy = parse_policy(result.policy_raw)
    assert policy.secret_fingerprints == {OLD_REF: "c" * 64}
    assert result.protected_secret_ids == (UUID(OLD_REF.removeprefix("secret://")),)
    assert result.identity == data[0].identity


def test_unknown_private_payload_has_only_finite_error_and_duplicate_evidence_is_rejected() -> None:
    q = api()
    data = fixture()
    data[-1]["system_settings"]["private_password"] = "DO_NOT_EXPOSE_THIS"
    with pytest.raises(ValueError) as error:
        plan(q, data)
    assert str(error.value) == "requal_invalid_material"
    assert "DO_NOT_EXPOSE_THIS" not in str(error.value)
    data = fixture()
    with pytest.raises(ValueError):
        q.plan_requalification(data[0], data[1], data[2], data[4], b'{"schema_version":1,"schema_version":1}')


def test_raw_default_materialization_is_not_an_authority_change() -> None:
    q = api()
    data = fixture()
    base, catalog, _, evidence, live = data
    minimal = {"approval_review": copy.deepcopy(live["system_settings"]["approval_review"])}
    base = replace(base, identity=replace(base.identity, settings=sha256(_canonical(minimal))))
    live["current_effective_policy"] = base
    live["current_policy_sha256"] = sha256(_canonical(policy_document(base)))
    live["control"]["policy_sha256"] = live["current_policy_sha256"]
    result = q.plan_requalification(base, catalog, minimal, live, evidence)
    assert result.identity.settings == sha256(_canonical(live["system_settings"]))
    live["system_settings"]["require_approval_for_tools"] = False
    with pytest.raises(ValueError, match="requal_settings_authority"):
        q.plan_requalification(base, catalog, minimal, live, evidence)
