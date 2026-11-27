"""Consume only this Hybrid execution's bound native Dispatch delivery outputs."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from uuid import NAMESPACE_URL, UUID, uuid5

from agent_hub.models.gateway import ConservativeTokenEstimator
from agent_hub.models.types import ModelRequest
from agent_hub.runtime import direct_delivery_report
from agent_hub.runtime.contracts import Artifact, JsonValue, TaskContext
from agent_hub.runtime.crew.delivery_report import final_evidence
from agent_hub.runtime.original_project_progress import original_contract_binding_matches
from agent_hub.runtime.python_project_history import HISTORY_KEY, python_history_selected

POLICY = "engineering_hybrid_report_version"
INPUT = "hybrid_delivery_report_input"
REVIEW_CONTEXT = "hybrid_review_context"
_REVIEW_TEXT_BYTES = 1_200
_FINAL_REPORT_OUTPUT_RESERVE = 768


def selected(context: TaskContext) -> bool:
    version = context.routing_decision.get(POLICY)
    return type(version) is int and version == 1


def delivery(context: TaskContext, artifacts: Sequence[Artifact], *,
             output_ids: set[UUID] | None = None) -> tuple[dict[str, JsonValue], tuple[Artifact, ...]]:
    by_id = {str(item.id): item for item in artifacts}
    if len(by_id) != len(artifacts):
        raise ValueError("hybrid final delivery inputs are ambiguous")
    for report in reversed(artifacts):
        metadata = report.content.get("delivery_report_binding")
        if (not isinstance(metadata, Mapping) or metadata.get("runtime") != "crew"
                or output_ids is not None and report.id not in output_ids):
            continue
        current = tuple(item for item in artifacts if output_ids is None or item.id in output_ids)
        observed = final_evidence(report, context, current)
        result, verified = observed["bundle"], observed["verification"]
        if not isinstance(result, Mapping) or not isinstance(verified, Mapping):
            raise TypeError("hybrid final delivery verification is unavailable")
        receipt = verified.get("verification")
        if not isinstance(receipt, Mapping):
            raise TypeError("hybrid final delivery verification is unavailable")
        required_ids = {str(report.id)}
        for name in ("bundle", "verification", "model"):
            reference = metadata.get(name + "_artifact_id")
            if type(reference) is not str or reference not in by_id:
                raise ValueError("hybrid final delivery reference is unavailable")
            required_ids.add(reference)
            if name != "model":
                required_ids.update(by_id[reference].source_ids)
        required = (report, *(item for item in current if item.id != report.id and str(item.id) in required_ids))
        if len(required) != len(required_ids):
            raise ValueError("hybrid final delivery model lineage is unavailable")
        return {**result, "verification": receipt,
                "upstream_report_artifact_id": str(report.id),
                "upstream_report_sha256": report.content_sha256}, required
    raise ValueError("hybrid final delivery report is missing")


def review_context_id(run_id: UUID, report_id: UUID) -> UUID:
    return uuid5(run_id, f"{REVIEW_CONTEXT}:{report_id}")


def _original_review_evidence(
    context: TaskContext, inventory: Mapping[str, JsonValue], *,
    bundle: Mapping[str, JsonValue], checked: Mapping[str, JsonValue],
) -> tuple[Artifact | None, dict[str, JsonValue]]:
    binding = bundle.get("original_check_contract")
    source = bundle.get("verification_source_sha256")
    checked_binding = checked.get("original_check_contract")
    if (not isinstance(binding, Mapping) or type(binding.get("schema_version")) is not int
            or not isinstance(checked_binding, Mapping) or type(checked_binding.get("schema_version")) is not int
            or not isinstance(source, str) or checked_binding != binding
            or not original_contract_binding_matches(context, bundle, source)):
        return None, {}
    if python_history_selected(context):
        from agent_hub.runs.python_preparation import validate_python_preparation

        try:
            validate_python_preparation(context)
        except RuntimeError:
            return None, {}
        original_id = uuid5(NAMESPACE_URL, f"original-project:{context.tenant_id}:{context.run_id}:"
                            f"{binding['baseline_observation_sha256']}")
        history = context.routing_decision.get(HISTORY_KEY)
        if not isinstance(history, Mapping) or history.get("artifact_id") != str(original_id):
            return None, {}
        original = next((item for item in context.artifacts if item.id == original_id), None)
    else:
        from agent_hub.runtime.crew.adapter import _authorized_original_project_observation

        original = _authorized_original_project_observation(context, context.artifacts)
    if original is None:
        return None, {}
    observation = original.content.get("observation")
    if not isinstance(observation, Mapping) or observation.get("status") not in ("passed", "failed"):
        return None, {}
    verification = observation.get("verification")
    if (not isinstance(verification, Mapping) or verification.get("source_sha256")
            != original.content.get("original_source_sha256")):
        return None, {}
    checks = verification.get("checks")
    phases: list[JsonValue] = []
    if isinstance(checks, tuple | list):
        for item in checks:
            if isinstance(item, Mapping) and item.get("phase") in ("install", "build", "test"):
                diagnostic = item.get("execution_diagnostic")
                status = item.get("status")
                if status in ("passed", "failed", "not_run"):
                    exit_code = diagnostic.get("exit_code") if isinstance(diagnostic, Mapping) else None
                    phases.append({"phase": item.get("phase"), "status": status,
                                   "exit_code": exit_code if type(exit_code) is int else None})
    diagnostic = observation.get("execution_diagnostic")
    compiler_codes: tuple[str, ...] = ()
    if isinstance(diagnostic, Mapping):
        codes = {code for key in ("stdout", "stderr") if isinstance(text := diagnostic.get(key), str)
                 for code in re.findall(r"\bTS[0-9]{4}\b", text)}
        compiler_codes = tuple(sorted(codes)[:8])
    evidence: dict[str, JsonValue] = {
        "initial_verification": {"status": observation.get("status"), "checks": tuple(phases),
                                 "compiler_codes": compiler_codes},
    }
    original_source = original.content.get("source_context")
    before = original_source.get("files") if isinstance(original_source, Mapping) else None
    after = inventory.get("members")
    if isinstance(before, tuple | list) and isinstance(after, tuple | list):
        entries = {row.get("path"): row.get("source_sha256") for row in after if isinstance(row, Mapping)
                   and isinstance(row.get("path"), str) and isinstance(row.get("source_sha256"), str)}
        compared: list[str] = []
        changed: list[str] = []
        for row in before:
            if isinstance(row, Mapping) and isinstance(path := row.get("path"), str) and path in entries:
                compared.append(path)
                if entries[path] != row.get("sha256"):
                    changed.append(path)
        evidence["compared_original_file_count"] = len(compared)
        evidence["changed_compared_original_paths"] = tuple(sorted(changed))
        evidence["original_comparison_complete"] = (
            isinstance(original_source, Mapping) and len(compared) == original_source.get("file_count")
        )
    return original, evidence


def review_context(
    context: TaskContext, artifacts: Sequence[Artifact], *, output_ids: set[UUID],
) -> tuple[Artifact, int]:
    """Project verified facts for discussion and reserve room for the final report."""
    verified, required = delivery(context, artifacts, output_ids=output_ids)
    report = required[0]
    text = report.content["text"]
    assert isinstance(text, str)  # Validated by delivery().
    projected = direct_delivery_report.evidence(context, verified)
    upstream = required
    inventory = verified.get("archive_inventory")
    if isinstance(inventory, Mapping):
        projected.pop("workspace_file_count", None)
        projected["archive_inventory"] = inventory
        projected["review_stage"] = (
            "Review the built archive and verification. The final user-facing summary and download link are "
            "published after this review and do not need to exist yet."
        )
        checked = next((item.content.get("result") for item in required
                        if item.type == "tool_result" and item.content.get("tool_name") == "project.verify"), None)
        if isinstance(checked, Mapping):
            original, observations = _original_review_evidence(context, inventory, bundle=verified, checked=checked)
            projected.update(observations)
            if original is not None:
                upstream = (*required, original)
    handoff = Artifact(
        id=review_context_id(context.run_id, report.id),
        type=REVIEW_CONTEXT,
        producer="hybrid",
        content={
            "delivery": projected,
            "crew_report_excerpt": text.encode()[:_REVIEW_TEXT_BYTES].decode(errors="ignore"),
            "crew_report_sha256": report.content_sha256,
            "notice": "Review context only. Use authorized tools and obtain all required approvals.",
        },
        source_ids=tuple(sorted({str(item.id) for item in upstream})),
    )
    report_reserve = ConservativeTokenEstimator().estimate(ModelRequest(
        logical_model="main",
        messages=direct_delivery_report.messages(context, verified),
        max_output_tokens=_FINAL_REPORT_OUTPUT_RESERVE,
    ))
    return handoff, report_reserve


def framed(context: TaskContext) -> tuple[dict[str, JsonValue], tuple[Artifact, ...]]:
    frame = context.routing_decision.get(INPUT)
    if not isinstance(frame, Mapping) or not frame:
        raise ValueError("hybrid final delivery frame is missing")
    chosen = tuple(item for item in context.artifacts if str(item.id) in frame)
    if (len(chosen) != len(frame)
            or any(item.content_sha256 != frame[str(item.id)] for item in chosen)):
        raise ValueError("hybrid final delivery frame changed")
    return delivery(context, chosen, output_ids={item.id for item in chosen})
