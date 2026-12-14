"""Generated Crew deliveries use post-model acceptance, without an original input."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from uuid import uuid4

import pytest
import pytest_asyncio

from agent_hub.domain.runs import TaskMode
from agent_hub.runtime.contracts import Artifact, JsonValue, TaskContext, _mutable_json
from agent_hub.runtime.crew.delivery_report import _verified_successor_verification, validate_report
from agent_hub.runtime.crew.engineering_delivery import _successful_source
from tests.unit.capabilities.test_generated_project_delivery import configured
from tests.unit.runtime.crew.test_delivery_report_verification_tail import (
    TAIL,
    TESTER,
    WRITER,
    Case,
    digest,
    plan,
    report,
)
from tests.unit.runtime.delivery_report_typed_fixture import json_map, mapping, mutable, sequence
from tests.unit.runtime.test_generated_project_history import evidence as python_evidence

ACCEPTANCE = "generated_project_acceptance"


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def generated_node(tmp_path_factory: pytest.TempPathFactory) -> Case:
    # Only the native executor is synthetic. Capture, validation and ZIP binding are real.
    backend, repo = await configured(tmp_path_factory.mktemp("generated-node"))
    row = repo.row
    context = TaskContext(
        run_id=row.id,
        tenant_id=row.tenant_id,
        actor_id=row.actor_id,
        actor_role=row.actor_role,
        request=row.request,
        mode=TaskMode.DISPATCH,
        routing_decision={**row.routing_decision, "engineering_dispatch_report_version": 1},
    )
    case = Case(context, plan(), {}, {}, {})
    write = {"path": "src/index.js", "content": "exports.add = (a,b) => a + b;\n"}
    calls: tuple[tuple[str, str, str, int, Mapping[str, JsonValue]], ...] = (
        ("write", WRITER, "workspace.write_text", 0, write),
        ("verify", WRITER, "project.verify", 1, {}),
        ("bundle", WRITER, "workspace.bundle", 2, {}),
        (TAIL, TESTER, "project.verify", 0, {}),
    )
    for key, step_id, name, round_, args in calls:
        actor = next(step.agent for step in case.plan.steps if step.id == step_id)
        result = await backend.execute(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            actor=actor,
            name=name,
            arguments=args,
            idempotency_key=f"{actor}-{round_}",
        )
        trigger = Artifact(
            id=uuid4(),
            type="model_response",
            producer=actor,
            content=json_map({"tool_calls": [{"id": key, "name": name, "arguments": args}]}),
        )
        case.sources[str(trigger.id)] = trigger
        artifact = Artifact(
            id=uuid4(),
            type="tool_result",
            producer=actor,
            source_ids=(str(trigger.id),),
            content={
                "agent_id": actor,
                "tool_name": name,
                "arguments_sha256": digest(args),
                "result": result,
            },
        )
        case.artifacts[key] = artifact
        case.states[key] = {
            "step_id": step_id,
            "name": name,
            "status": "succeeded",
            "attempt": 0,
            "round": round_,
            "tool_index": 0,
            "arguments_sha256": digest(args),
            "artifact_id": str(artifact.id),
            "sha256": artifact.content_sha256,
        }
    return case


def test_generated_node_reverification_keeps_writer_delivery(generated_node: Case) -> None:
    case = generated_node
    writer, bundle, tester = (
        mapping(case.artifacts[key].content["result"]) for key in ("verify", "bundle", TAIL)
    )
    assert all("original_check_contract" not in item for item in (writer, bundle, tester))
    assert writer[ACCEPTANCE] == bundle[ACCEPTANCE] == tester[ACCEPTANCE]
    assert mapping(writer[ACCEPTANCE])["stack"] == "node"
    assert mapping(writer["verification"])["runtime"] == mapping(tester["verification"])["runtime"]
    assert case.artifacts["verify"].id != case.artifacts[TAIL].id
    phase, evidence = case.evidence()
    assert phase["verification_artifact_id"] == str(case.artifacts["verify"].id)
    assert phase["bundle_artifact_id"] == str(case.artifacts["bundle"].id)
    assert evidence["verification"] == writer
    assert evidence["additional_same_source_rechecks_passed"] == 1
    candidate, rows, models = report(case)
    validate_report(
        candidate,
        context=case.context,
        plan=case.plan,
        step=case.step,
        states=case.states,
        artifacts=case.artifacts,
        models=rows,
        model_artifacts=models,
    )


def test_completed_dispatch_selects_bound_text_over_native_model_copy(generated_node: Case) -> None:
    from agent_hub.api.routers.admin import _admin_run_artifacts
    from agent_hub.runs.repository import _dispatch_answer_id, _public_artifact_payload

    case = generated_node
    candidate, _, models = report(case)
    artifacts = [*models.values(), *case.sources.values(), *case.artifacts.values(), candidate]
    raw = tuple(item.to_payload() for item in artifacts)
    answer_id = _dispatch_answer_id(case.context, raw)
    assert answer_id == str(candidate.id)
    public = tuple(_public_artifact_payload(item) for item in raw)
    assert "delivery_report_binding" not in str(public)
    displayed = _admin_run_artifacts(public, run_id=case.context.run_id, dispatch_answer_id=answer_id)
    assert [a.id for a in displayed if a.presentation == "final_answer"] == [answer_id]
    assert _dispatch_answer_id(case.context, raw[1:]) is None
    assert _dispatch_answer_id(case.context, raw[:-1]) is None
    assert _dispatch_answer_id(case.context, public) is None
    other = case.context.model_copy(update={"run_id": uuid4()})
    assert _dispatch_answer_id(other, raw) is None


@pytest.fixture
def case(generated_node: Case) -> Case:
    return replace(
        generated_node,
        states=dict(generated_node.states),
        artifacts=dict(generated_node.artifacts),
    )


@pytest.mark.parametrize(
    "defect", ["source", "acceptance", "manifest", "raw_manifest", "names", "node", "npm"]
)
def test_individually_valid_tester_must_match_delivered_project(case: Case, defect: str) -> None:
    value = mutable(_mutable_json(case.artifacts[TAIL].content["result"]))
    receipt = mutable(value["verification"])
    binding = mutable(value[ACCEPTANCE])
    proof = mutable(binding["test_execution"])
    if defect == "source":
        binding["source_sha256"] = receipt["source_sha256"] = "0" * 64
    elif defect == "acceptance":
        binding["acceptance_sha256"] = receipt["generated_acceptance_sha256"] = "0" * 64
    elif defect == "manifest":
        binding["manifest_sha256"] = "0" * 64
    elif defect == "raw_manifest":
        binding["manifest_raw_sha256"] = proof["manifest_sha256"] = "0" * 64
    elif defect == "names":
        proof["names"] = ["subtracts two numbers"]
        proof["test_evidence_sha256"] = digest(
            {"schema_version": 1, "passed_tests": proof["names"]}
        )
    else:
        mutable(receipt["runtime"])[defect] = "v22.13.0" if defect == "node" else "10.9.1"
    assert _successful_source(json_map(value), context=case.context) == binding["source_sha256"]
    case.replace_result(TAIL, value)
    with pytest.raises(ValueError, match="delivery report"):
        case.evidence()


@pytest.mark.parametrize("key", ["verify", "bundle", TAIL])
def test_generated_delivery_rejects_mixed_original_contract(case: Case, key: str) -> None:
    value = mutable(_mutable_json(case.artifacts[key].content["result"]))
    value["original_check_contract"] = {
        "schema_version": 1,
        "candidate_source_sha256": mapping(value[ACCEPTANCE])["source_sha256"],
        "protected_sha256": "a" * 64,
    }
    case.replace_result(key, value)
    with pytest.raises(ValueError, match="delivery report"):
        case.evidence()


@pytest.mark.parametrize(
    "defect", ["tampered_digest", "missing_proof", "missing_diagnostic", "failed_test", "timeout"]
)
def test_generated_tester_requires_successful_execution_evidence(case: Case, defect: str) -> None:
    value = mutable(_mutable_json(case.artifacts[TAIL].content["result"]))
    binding = mutable(value[ACCEPTANCE])
    check = mutable(sequence(mapping(value["verification"])["checks"])[-1])
    if defect == "tampered_digest":
        mutable(binding["test_execution"])["test_evidence_sha256"] = "0" * 64
    elif defect == "missing_proof":
        del binding["test_execution"]
    elif defect == "missing_diagnostic":
        del check["execution_diagnostic"]
    elif defect == "failed_test":
        mutable(check["execution_diagnostic"])["exit_code"] = 1
    else:
        mutable(check["execution_diagnostic"])["timed_out"] = True
    case.replace_result(TAIL, value)
    with pytest.raises(ValueError, match="delivery report"):
        case.evidence()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def generated_python(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[TaskContext, Mapping[str, JsonValue], dict[str, JsonValue]]:
    return await python_evidence(tmp_path_factory.mktemp("py"))


@pytest.mark.parametrize("changed_environment", [False, True])
def test_generated_python_recheck_requires_same_environment(
    case: Case,
    generated_python: tuple[TaskContext, Mapping[str, JsonValue], dict[str, JsonValue]],
    changed_environment: bool,
) -> None:
    context, writer, bundle = generated_python
    context = context.model_copy(
        update={
            "mode": TaskMode.DISPATCH,
            "routing_decision": {
                **context.routing_decision,
                "engineering_dispatch_report_version": 1,
            },
        }
    )
    # Reuse only the tester's ledger position and lineage from the Crew fixture.
    tester = mutable(_mutable_json(writer))
    receipt = mutable(tester["verification"])
    receipt["execution_id"] = "tester_recheck"
    mutable(receipt["dependency_install"])["mode"] = "reused"
    if changed_environment:
        receipt["environment_sha256"] = "0" * 64
        mutable(tester["python_environment_reference"])["environment_sha256"] = "0" * 64
    assert (
        _successful_source(json_map(tester), context=context)
        == bundle["verification_source_sha256"]
    )
    case.replace_result(TAIL, tester)
    accepted = _verified_successor_verification(
        context=context,
        plan=case.plan,
        report_step=case.step,
        writer=next(step for step in case.plan.steps if step.id == WRITER),
        key=TAIL,
        row=case.states[TAIL],
        artifacts={TAIL: case.artifacts[TAIL]},
        verified=writer,
        bundle=bundle,
    )
    assert accepted is (not changed_environment)
