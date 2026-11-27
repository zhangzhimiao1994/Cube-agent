"""Task-authorized project verification and source-bound delivery receipts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from inspect import isawaitable
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast
from uuid import UUID, uuid4

from agent_hub.auth.models import Role
from agent_hub.capabilities.approvals import (
    capability_approval_scope,
    fingerprint_capability_request,
)
from agent_hub.capabilities.execution_diagnostics import ExecutionDiagnostic
from agent_hub.capabilities.node_lockfile import NodeLockfile
from agent_hub.capabilities.project_prerequisites import (
    ProjectPrerequisiteObservation,
    validate_project_prerequisite_report,
)
from agent_hub.capabilities.project_stack_admission import (
    UnsupportedProjectStack,
    require_supported_project_paths,
)
from agent_hub.capabilities.scoped_read import authorized_workspace_scope
from agent_hub.capabilities.types import CapabilityRequest
from agent_hub.runtime.contracts import JsonValue, _freeze_object
from agent_hub.skills.sandbox.base import SkillResult
from agent_hub.subprocess_cleanup import ProcessCleanupIncomplete

if TYPE_CHECKING:
    from agent_hub.capabilities.generated_project_service import GeneratedProjectContext
    from agent_hub.capabilities.project_baselines import (
        ProjectBaselineReference,
        StoredProjectBaseline,
    )
    from agent_hub.capabilities.python_project_inputs import PythonProjectInputs
    from agent_hub.capabilities.python_project_reports import PythonProjectFailure
    from agent_hub.capabilities.python_project_service import (
        PythonOriginalContext,
        PythonProjectExecutor,
    )
    from agent_hub.files.generated import GeneratedFileStore
    from agent_hub.runs.original_python_offline_review import OriginalPythonOfflineReview
    from agent_hub.runs.project_verification_receipts import ProjectVerificationReceiptRepository
    from agent_hub.runtime.artifacts import ArtifactRepository
    from agent_hub.skills.sandbox.project import ProjectInvocation
    from agent_hub.skills.sandbox.python_project_protocol import PythonProjectInvocation

PROJECT_VERIFY_TOOL = "project.verify"
PROJECT_VERIFY_RESOURCE = "workspace/current/project-verification"


def original_project_admission_key(run_id: UUID) -> str:
    return 'original-project-admission-' + run_id.hex


async def has_exact_project_install_approval(repository: object, request: CapabilityRequest) -> bool:
    checker = getattr(repository, 'is_capability_approval_approved', None)
    return callable(checker) and await checker(request.tenant_id, request.run_id,
        fingerprint_capability_request(request), tool_origin=request.tool_origin) is True
_SHA = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True, slots=True)
class ProjectVerificationFailure:
    """Validated failed execution metadata, not a successful delivery receipt."""

    report: Mapping[str, JsonValue]

    def __post_init__(self) -> None:
        report = _freeze_object(self.report, name="project verification failure")
        source = report.get("source_sha256")
        if (set(report) != {"schema_version", "status", "source_sha256", "checks", "runtime"}
            or type(report.get("schema_version")) is not int or report["schema_version"] != 1
            or report.get("status") != "failed" or not isinstance(source, str)
            or _SHA.fullmatch(source) is None):
            raise ValueError("invalid project verification failure")
        checks, runtime = report["checks"], report["runtime"]
        if (not isinstance(checks, tuple) or len(checks) != 3
            or not isinstance(runtime, Mapping) or set(runtime) - {"node", "npm"}
            or any(not isinstance(value, str)
                   or re.fullmatch(r"v?[0-9][A-Za-z0-9.+-]{0,63}", value) is None
                   for value in runtime.values())):
            raise ValueError("invalid project verification failure")
        failed = False
        for phase, check in zip(("install", "build", "test"), checks, strict=True):
            if not isinstance(check, Mapping) or check.get("phase") != phase:
                raise ValueError("invalid project verification failure")
            status = check.get("status")
            if status == "not_run":
                if not failed or set(check) != {"phase", "status"}:
                    raise ValueError("invalid project verification failure")
                continue
            diagnostic = check.get("execution_diagnostic")
            if (failed or status not in {"passed", "failed"}
                or set(check) != {"phase", "status", "execution_diagnostic"}
                or not isinstance(diagnostic, Mapping)
                or set(diagnostic) != {"schema_version", "backend", "exit_code", "timed_out",
                                       "stdout_metadata", "stderr_metadata"}
                or type(diagnostic["schema_version"]) is not int or diagnostic["schema_version"] != 1
                or diagnostic["backend"] != "systemd"
                or type(diagnostic["timed_out"]) is not bool
                or (diagnostic["exit_code"] is not None and type(diagnostic["exit_code"]) is not int)):
                raise ValueError("invalid project verification failure")
            if ((status == "passed" and (diagnostic["exit_code"] != 0 or diagnostic["timed_out"]))
                or (status == "failed" and not diagnostic["timed_out"]
                    and diagnostic["exit_code"] in (None, 0))):
                raise ValueError("invalid project verification failure")
            for stream in ("stdout_metadata", "stderr_metadata"):
                metadata = diagnostic[stream]
                if (not isinstance(metadata, Mapping)
                    or set(metadata) != {"sanitized_bytes", "returned_bytes", "sha256", "truncated",
                                         "redacted", "redacted_lines"}
                    or any(type(metadata[key]) is not int or not 0 <= cast(int, metadata[key]) <= 2**63 - 1
                           for key in ("sanitized_bytes", "returned_bytes", "redacted_lines"))
                    or cast(int, metadata["returned_bytes"]) > cast(int, metadata["sanitized_bytes"])
                    or any(type(metadata[key]) is not bool for key in ("truncated", "redacted"))
                    or not isinstance(metadata["sha256"], str)
                    or _SHA.fullmatch(metadata["sha256"]) is None):
                    raise ValueError("invalid project verification failure")
            failed = status == "failed"
        if not failed:
            raise ValueError("invalid project verification failure")
        object.__setattr__(self, "report", report)

    def to_payload(self) -> Mapping[str, JsonValue]:
        return self.report


def validated_project_failure_payload(
    value: object, *, diagnostic: Mapping[str, JsonValue],
) -> Mapping[str, JsonValue] | None:
    """Validate persisted failure metadata and bind it to its process diagnostic."""
    if not isinstance(value, Mapping):
        return None
    try:
        report = ProjectVerificationFailure(value).to_payload()
        checks = cast(tuple[Mapping[str, JsonValue], ...], report["checks"])
        failed = next(check for check in checks if check["status"] == "failed")
        if failed["execution_diagnostic"] != {
            key: item for key, item in diagnostic.items() if key not in {"stdout", "stderr"}
        }:
            return None
        return report
    except (ValueError, TypeError, RecursionError):
        return None


class ProjectVerificationError(RuntimeError):
    def __init__(self, message: str, diagnostic: ExecutionDiagnostic | None = None, *,
                 project_failure: ProjectVerificationFailure | None = None,
                 project_prerequisite: ProjectPrerequisiteObservation | None = None,
                 python_project_failure: PythonProjectFailure | None = None,
                 resolution_failure: object = None) -> None:
        if resolution_failure is not None:
            from agent_hub.skills.sandbox.python_resolution_protocol import (
                ResolutionFailureDiagnostic,
            )

            if any(value is not None for value in (diagnostic, project_failure,
                                                  project_prerequisite, python_project_failure)):
                raise TypeError('resolution failure must remain a separate typed observation')
            resolution_failure = ResolutionFailureDiagnostic.model_validate(resolution_failure, strict=True)
        if python_project_failure is not None:
            from agent_hub.capabilities.python_project_reports import PythonProjectFailure
            if (type(python_project_failure) is not PythonProjectFailure
                    or project_failure is not None or project_prerequisite is not None
                    or diagnostic is not python_project_failure.diagnostic):
                raise TypeError('Python failure must remain separate from Node observations')
        if project_prerequisite is not None and (
            type(project_prerequisite) is not ProjectPrerequisiteObservation
            or diagnostic is not None or project_failure is not None
        ):
            raise TypeError("project prerequisite must be a separate typed blocked observation")
        super().__init__(message)
        self.diagnostic = diagnostic
        self.project_failure = project_failure
        self.project_prerequisite = project_prerequisite
        self.python_project_failure = python_project_failure
        self.resolution_failure = resolution_failure


def _validate_original_diagnostic(value: object, *, retain_tail: bool = False) -> None:
    if (not isinstance(value, Mapping)
            or set(value) != {'schema_version', 'backend', 'exit_code', 'timed_out',
                              'stdout', 'stderr', 'stdout_metadata', 'stderr_metadata'}
            or type(value['schema_version']) is not int or value['schema_version'] != 1
            or value['backend'] != 'systemd' or type(value['timed_out']) is not bool
            or (value['exit_code'] is not None and type(value['exit_code']) is not int)
            or (value['exit_code'] is None and not value['timed_out'])):
        raise ValueError('invalid original process diagnostic')
    for stream in ('stdout', 'stderr'):
        text, metadata = value[stream], value[f'{stream}_metadata']
        if (not isinstance(text, str) or len(text.encode('utf-8')) > 4096
                or not isinstance(metadata, Mapping)
                or set(metadata) != {'sanitized_bytes', 'returned_bytes', 'sha256', 'truncated',
                                     'redacted', 'redacted_lines'}
                or any(type(metadata[key]) is not int or not 0 <= metadata[key] <= 2**63 - 1
                       for key in ('sanitized_bytes', 'returned_bytes', 'redacted_lines'))
                or metadata['returned_bytes'] != len(text.encode('utf-8'))
                or metadata['sanitized_bytes'] < metadata['returned_bytes']
                or any(type(metadata[key]) is not bool for key in ('truncated', 'redacted'))
                or metadata['redacted'] != (metadata['redacted_lines'] > 0)
                or not isinstance(metadata['sha256'], str)
                or _SHA.fullmatch(metadata['sha256']) is None):
            raise ValueError('invalid original process diagnostic')
        if metadata['truncated'] and (
            metadata['sanitized_bytes'] <= 4096
            or not (text.endswith('\n[truncated]')
                    or retain_tail and '\n[truncated]\n' in text)
            or metadata['returned_bytes'] < 4093
        ):
            raise ValueError('invalid original process diagnostic')
        if not metadata['truncated'] and (
            metadata['sanitized_bytes'] != metadata['returned_bytes']
            or metadata['sha256'] != hashlib.sha256(text.encode('utf-8')).hexdigest()
        ):
            raise ValueError('invalid original process diagnostic')


def validated_original_observation(
    value: object, *, expected_source: str, expected_contract: str,
    expected_python_inputs: PythonProjectInputs | None = None,
    expected_python_invocation: PythonProjectInvocation | None = None,
) -> Mapping[str, JsonValue]:
    """Decode trusted persisted metadata; never create an observation from model text."""
    if expected_python_inputs is not None or expected_python_invocation is not None:
        from agent_hub.capabilities.python_project_service import (
            validate_python_original_observation,
        )
        if expected_python_inputs is None or expected_python_invocation is None:
            raise ProjectVerificationError('original project observation is unavailable or changed')
        return validate_python_original_observation(value, inputs=expected_python_inputs,
            invocation=expected_python_invocation, expected_source=expected_source,
            expected_contract=expected_contract)
    try:
        item = _freeze_object(value, name='original project observation')
        failed = item.get('status') == 'failed'
        binding = item.get('original_check_contract')
        verification = item.get('verification')
        if (set(item) != {'schema_version', 'status', 'verification', 'original_check_contract'}
                | ({'execution_diagnostic'} if failed else set())
                or type(item.get('schema_version')) is not int or item['schema_version'] != 1
                or item.get('status') not in {'passed', 'failed'}
                or not isinstance(binding, Mapping)
                or type(binding.get('schema_version')) is not int
                or binding != {'schema_version': 1, 'contract_sha256': expected_contract,
                               'protected_sha256': expected_contract}
                or not isinstance(verification, Mapping)
                or verification.get('source_sha256') != expected_source
                or verification.get('status') != item['status']):
            raise ValueError
        if failed:
            diagnostic = item.get('execution_diagnostic')
            _validate_original_diagnostic(diagnostic)
            if (not isinstance(diagnostic, Mapping)
                    or validated_project_failure_payload(verification, diagnostic=diagnostic) is None):
                raise ValueError
        else:
            if (set(verification) != {'schema_version', 'status', 'source_sha256', 'checks', 'runtime'}
                    or type(verification.get('schema_version')) is not int or verification['schema_version'] != 1
                    or not isinstance(verification.get('checks'), tuple)
                    or len(cast(tuple[JsonValue, ...], verification['checks'])) != 3):
                raise ValueError
            # Re-use the native decoder to check completed phase structure. The original
            # metadata hash remains unchanged; bounded diagnostic text is not re-hashed.
            checks: list[dict[str, object]] = []
            for phase, check in zip(('install', 'build', 'test'),
                                    cast(tuple[JsonValue, ...], verification['checks']), strict=True):
                if (not isinstance(check, Mapping) or set(check) != {'phase', 'status', 'execution_diagnostic'}
                        or check.get('phase') != phase or check.get('status') != 'passed'
                        or not isinstance(check.get('execution_diagnostic'), Mapping)):
                    raise ValueError
                diagnostic = cast(Mapping[str, JsonValue], check['execution_diagnostic'])
                _validate_original_diagnostic(diagnostic)
                if (type(diagnostic.get('schema_version')) is not int or diagnostic['schema_version'] != 1
                        or diagnostic.get('backend') != 'systemd'
                        or type(diagnostic.get('exit_code')) is not int or diagnostic['exit_code'] != 0
                        or diagnostic.get('timed_out') is not False):
                    raise ValueError
                checks.append({'phase': phase, 'status': 'passed',
                    **{key: diagnostic.get(key) for key in ('exit_code', 'timed_out', 'stdout', 'stderr')}})
            _validate_report(json.dumps({'schema_version': 1, 'status': 'passed', 'source_sha256': expected_source,
                'runtime': verification.get('runtime'), 'checks': checks}, default=dict),
                expected_source=expected_source)
        return item
    except Exception:  # noqa: BLE001 - malformed persisted observation has no repair or replay authority.
        raise ProjectVerificationError('original project observation is unavailable or changed') from None


class ProjectExecutor(Protocol):
    async def run(self, invocation: ProjectInvocation) -> SkillResult: ...


@dataclass(frozen=True, slots=True)
class _OriginalScope:
    stored: StoredProjectBaseline
    observation_sha256: str | None

    def binding(self, source: str) -> Mapping[str, JsonValue]:
        if self.observation_sha256 is None:
            raise ProjectVerificationError('original project observation is unavailable or changed')
        return {'schema_version': 1, 'contract_sha256': self.stored.contract.protected_sha256,
                'protected_sha256': self.stored.contract.protected_sha256,
                'baseline_envelope_sha256': self.stored.reference.contract_sha256,
                'baseline_source_sha256': self.stored.reference.input_source_sha256,
                'baseline_observation_sha256': self.observation_sha256, 'candidate_source_sha256': source}


@dataclass(frozen=True, slots=True)
class _GeneratedReceipt:
    context: GeneratedProjectContext
    source_sha256: str
    actor: str
    action_key: str


class ProjectVerificationService:
    def __init__(self, *, root: Path, repository: object, executor: ProjectExecutor | None,
                 python_executor: PythonProjectExecutor | None = None,
                 receipt_repository: ProjectVerificationReceiptRepository | None = None,
                 artifact_repository: ArtifactRepository | None = None,
                 generated_file_store: GeneratedFileStore | None = None) -> None:
        from agent_hub.capabilities.durable_verification import DurableVerification
        from agent_hub.capabilities.generated_project_service import GeneratedProjectService
        from agent_hub.capabilities.python_generated_service import PythonGeneratedProjectService
        from agent_hub.capabilities.python_project_service import PythonProjectService
        self.root = root
        self.repository = repository
        self.executor = executor
        self.generated_file_store = generated_file_store
        self._pending_python_products: dict[tuple[UUID, UUID], Mapping[str, JsonValue]] = {}
        self._node_lockfiles: dict[tuple[UUID, UUID], NodeLockfile] = {}
        self._receipts: dict[tuple[UUID, UUID], tuple[ProjectInvocation, str]] = {}
        self._original_receipts: dict[tuple[UUID, UUID], Mapping[str, JsonValue]] = {}
        self._python = PythonProjectService(self, python_executor)
        self.generated = GeneratedProjectService(root=root, repository=repository)
        self._python_generated = PythonGeneratedProjectService(self, self.generated, python_executor)
        self._generated_receipts: dict[tuple[UUID, UUID], _GeneratedReceipt] = {}
        if (receipt_repository is None) != (artifact_repository is None):
            raise ValueError('durable verification requires both repositories')
        self._durable = (DurableVerification(self, receipt_repository, artifact_repository)
                         if receipt_repository is not None and artifact_repository is not None else None)

    def _clear_receipts(self, tenant_id: UUID, run_id: UUID) -> None:
        key = (tenant_id, run_id)
        for receipts in (self._receipts, self._original_receipts, self._python.receipts,
                         self._generated_receipts, self._python_generated.receipts, self._node_lockfiles):
            receipts.pop(key, None)
        self._python.environments.pop(key, None)
        if self._durable is not None:
            self._durable.clear(tenant_id, run_id)

    async def _begin_verification(self, *, tenant_id: UUID, run_id: UUID, actor: str,
                                  execution_id: str, source_sha256: str) -> None:
        if self._durable is not None:
            await self._durable.begin(tenant_id=tenant_id, run_id=run_id, actor=actor,
                execution_id=execution_id, source_sha256=source_sha256)

    async def restore(self, *, tenant_id: UUID, run_id: UUID, actor: str,
                      action_key: str) -> Mapping[str, JsonValue]:
        if self._durable is None:
            self._clear_receipts(tenant_id, run_id)
            raise ProjectVerificationError('durable verification is not configured')
        return await self._durable.restore(tenant_id=tenant_id, run_id=run_id,
                                           actor=actor, action_key=action_key)

    async def _require_legacy_candidate_scope(self, tenant_id: UUID, run_id: UUID) -> None:
        if self._durable is not None:
            return
        from agent_hub.runs.project_verification_receipts import RECEIPT_KEY

        try:
            getter = getattr(self.repository, 'get', None)
            if not callable(getter):
                raise TypeError
            record = await getter(tenant_id, run_id)
            route = getattr(record, 'routing_decision', None)
            if not isinstance(route, Mapping):
                raise TypeError
            if RECEIPT_KEY in route:
                self._clear_receipts(tenant_id, run_id)
                raise ProjectVerificationError('durable verification recovery required')
        except ProjectVerificationError:
            raise
        except Exception:  # noqa: BLE001 - legacy fallback never reveals private index contents.
            self._clear_receipts(tenant_id, run_id)
            raise ProjectVerificationError('project verification scope is unavailable') from None

    async def _require_supported_source(self, tenant_id: UUID, run_id: UUID) -> None:
        from agent_hub.files.workspace import ProjectWorkspaceStore

        try:
            getter = getattr(self.repository, 'get', None)
            if not callable(getter):
                raise TypeError
            record = await getter(tenant_id, run_id)
            project, session = authorized_workspace_scope(record, tenant_id=tenant_id, run_id=run_id)
            files = await asyncio.to_thread(
                ProjectWorkspaceStore(self.root).list_files, tenant_id, project, session,
            )
            require_supported_project_paths(tuple(item.path for item in files))
        except UnsupportedProjectStack:
            raise ProjectVerificationError('project stack execution is unsupported') from None
        except Exception:  # noqa: BLE001 - path and repository details stay private.
            raise ProjectVerificationError('project stack discovery is unavailable') from None

    async def authorization_request(self, request: CapabilityRequest) -> CapabilityRequest | None:
        await self._require_legacy_candidate_scope(request.tenant_id, request.run_id)
        await self._require_supported_source(request.tenant_id, request.run_id)
        from agent_hub.capabilities.generated_project_service import (
            PythonMetadataPreparationApprovalRequired,
        )

        try:
            generated = await self.generated.prepare(request.tenant_id, request.run_id, request.agent_id,
                                                     user_id=request.user_id)
        except PythonMetadataPreparationApprovalRequired as error:
            return error.approval_request.model_copy(update={'idempotency_key': request.idempotency_key})
        if generated is not None:
            if generated.envelope.manifest.stack == 'python':
                return await self._python_generated.authorization_request(request, generated)
            return None
        return await self._python.authorization_request(request)

    async def prepare_python_original(
        self, *, invocation: ProjectInvocation, reference: ProjectBaselineReference,
    ) -> PythonProjectInputs | None:
        await self._require_supported_source(invocation.tenant_id, invocation.run_id)
        return await self._python.prepare(invocation, reference)

    async def python_original_context(self, tenant_id: UUID, run_id: UUID) -> PythonOriginalContext | None:
        return await self._python.original_context(tenant_id, run_id)

    async def python_expired_environment_invocation(
        self, tenant_id: UUID, run_id: UUID,
    ) -> PythonProjectInvocation | None:
        """Readonly internal maintenance selector; never a model tool/grant."""
        return await self._python.expired_environment_invocation(tenant_id, run_id)

    async def _original_scope(
        self, invocation: ProjectInvocation, *, reference: ProjectBaselineReference | None = None,
        original: bool = False,
    ) -> _OriginalScope | None:
        from agent_hub.capabilities.project_baselines import (
            ProjectBaselineReference,
            ProjectBaselineStore,
        )
        from agent_hub.capabilities.project_contracts import ManagedProjectInput

        try:
            getter = getattr(self.repository, 'get', None)
            if not callable(getter):
                raise TypeError
            record = await getter(invocation.tenant_id, invocation.run_id)
            project, session = authorized_workspace_scope(
                record, tenant_id=invocation.tenant_id, run_id=invocation.run_id,
            )
            route = record.routing_decision
            if ('project_input_contract_version' not in route and 'project_input' not in route
                    and reference is None):
                return None
            selection = ManagedProjectInput.from_payload(route.get('project_input'))
            state = route.get('project_input_preparation')
            if (type(route.get('project_input_contract_version')) is not int
                    or route['project_input_contract_version'] != 1
                    or (project, session) != (invocation.project_id, invocation.session_id)
                    or not isinstance(state, Mapping)
                    or type(state.get('schema_version')) is not int or state['schema_version'] != 1
                    or state.get('phase') != ('executing' if original else 'observed')):
                raise ValueError
            trusted_reference = ProjectBaselineReference.from_payload(state.get('reference'))
            if reference is not None and reference != trusted_reference:
                raise ValueError
            loaded = await asyncio.to_thread(ProjectBaselineStore(self.root).load, invocation, trusted_reference)
            if loaded.contract.editable_paths != selection.editable_paths:
                raise ValueError
            observation_sha: str | None = None
            if original:
                if (set(state) != {'schema_version', 'phase', 'reference', 'execution_id'}
                        or state['execution_id'] != invocation.execution_id):
                    raise ValueError
            else:
                observed = validated_original_observation(
                    state.get('observation'), expected_source=trusted_reference.input_source_sha256,
                    expected_contract=loaded.contract.protected_sha256,
                )
                observation_sha = hashlib.sha256(json.dumps(observed, default=dict, ensure_ascii=True,
                    sort_keys=True, separators=(',', ':')).encode('ascii')).hexdigest()
                if state.get('observation_sha256') != observation_sha:
                    raise ValueError
            return _OriginalScope(loaded, observation_sha)
        except Exception:  # noqa: BLE001 - no project data or alternate scope can replace the original.
            raise ProjectVerificationError('original project contract is unavailable or changed') from None

    async def _run_original_contract(
        self, invocation: ProjectInvocation, stored: StoredProjectBaseline, *, original: bool,
        actor: str = 'main_agent',
    ) -> Mapping[str, JsonValue]:
        from agent_hub.skills.sandbox.project import (
            ContractProjectInvocation,
            ProjectSystemdSandbox,
            project_source_fingerprint,
            project_source_manifest,
        )

        try:
            files = await project_source_manifest(self.root, invocation)
            stored.contract.require_current(files)
            before = await project_source_fingerprint(self.root, invocation)
            if original and before != stored.reference.input_source_sha256:
                raise ValueError
        except Exception:  # noqa: BLE001 - unreadable or unsafe source is never executed.
            raise ProjectVerificationError('original project checks or source changed before execution') from None
        scoped = ContractProjectInvocation.model_validate({
            **invocation.model_dump(), 'source_kind': 'original' if original else 'candidate',
            'original_reference': stored.reference.to_payload(),
        }, strict=True)
        try:
            if not original:
                await self._begin_verification(tenant_id=invocation.tenant_id, run_id=invocation.run_id,
                    actor=actor, execution_id=invocation.execution_id, source_sha256=before)
            result = await (self.executor or ProjectSystemdSandbox()).run(scoped)
            if result.exit_code != 0 or result.timed_out:
                raise ProjectVerificationError('project execution outcome is not confirmed')
            if await project_source_fingerprint(self.root, invocation) != before:
                raise ProjectVerificationError('project source changed during verification')
            # The native runner seals every candidate byte, not just conventional tests/**.
            report = json.loads(result.stdout, object_pairs_hook=_strict_object)
            binding: dict[str, JsonValue] = {
                'schema_version': 1, 'contract_sha256': stored.contract.protected_sha256,
                'protected_sha256': stored.contract.protected_sha256,
            }
            native_binding = report.get('original_check_contract') if isinstance(report, dict) else None
            if (not isinstance(native_binding, dict) or type(native_binding.get('schema_version')) is not int
                    or native_binding != binding):
                raise ProjectVerificationError('original project contract execution is not confirmed')
            try:
                receipt = _validate_report(result.stdout, expected_source=before, expected_contract_binding=binding)
            except ProjectVerificationError as error:
                if not original or error.project_failure is None or error.diagnostic is None:
                    raise
                return {'schema_version': 1, 'status': 'failed',
                        'verification': error.project_failure.to_payload(),
                        'execution_diagnostic': error.diagnostic.to_payload(),
                        'original_check_contract': binding}
            if 'npm_lockfile' in report:
                if (original or stored.generated_metadata is not None
                        or {'package-lock.json', 'npm-shrinkwrap.json'} & files.keys()):
                    raise ProjectVerificationError('verified npm lockfile is invalid')
                self._node_lockfiles[(invocation.tenant_id, invocation.run_id)] = NodeLockfile.from_payload(
                    report['npm_lockfile'],
                )
            return {'schema_version': 1, 'status': 'passed', 'verification': receipt,
                    'original_check_contract': binding,
                    **({'generated_test_execution': report['generated_test_execution']}
                       if stored.generated_metadata is not None and 'generated_test_execution' in report else {})}
        except (ProjectVerificationError, ProcessCleanupIncomplete):
            raise
        except Exception:  # noqa: BLE001 - unexpected executor output cannot become a native observation.
            raise ProjectVerificationError('original project contract execution is not confirmed') from None

    async def observe_original(
        self, *, tenant_id: UUID, run_id: UUID, actor: str, reference: ProjectBaselineReference,
        execution_id: str, timeout_seconds: float,
        offline_review: OriginalPythonOfflineReview | None = None,
    ) -> Mapping[str, JsonValue]:
        await self._require_supported_source(tenant_id, run_id)
        python = await self._python.select(tenant_id, run_id, actor, phases=('executing',))
        if python is not None:
            if offline_review is None:
                await self._python._approval(python, actor)
            return await self._python.observe_original(python, actor=actor, reference=reference,
                execution_id=execution_id, timeout_seconds=timeout_seconds, offline_review=offline_review)
        if offline_review is not None:
            raise ProjectVerificationError('python_project_install_approval_required')
        invocation = await self._invocation(tenant_id, run_id, actor,
            action_key=original_project_admission_key(run_id))
        invocation = invocation.model_copy(update={
            'execution_id': execution_id,
            'timeout_seconds': min(invocation.timeout_seconds, max(1, math.ceil(timeout_seconds))),
        })
        stored = await self._original_scope(invocation, reference=reference, original=True)
        if stored is None:
            raise ProjectVerificationError('original project contract is unavailable or changed')
        return await self._run_original_contract(invocation, stored.stored, original=True)

    async def _invocation(
        self, tenant_id: UUID, run_id: UUID, actor: str, *, action_key: str = '',
    ) -> ProjectInvocation:
        from agent_hub.skills.sandbox.project import ProjectInvocation

        await self._require_supported_source(tenant_id, run_id)
        python = await self._python.select(tenant_id, run_id, actor,
                                          phases=('captured', 'executing', 'observed'))
        if python is not None:
            await self._python._approval(python, actor)
            return python.invocation
        try:
            getter = getattr(self.repository, "get", None)
            if not callable(getter):
                raise TypeError
            record = await getter(tenant_id, run_id)
            project, session = authorized_workspace_scope(record, tenant_id=tenant_id, run_id=run_id)
            routing = getattr(record, "routing_decision", None)
            if not isinstance(routing, Mapping):
                raise TypeError
            permissions = routing.get("requested_permissions", ())
            profile = routing.get("sandbox_profile")
            if (profile not in {"restricted", "workspace_write"}
                or not isinstance(permissions, (tuple, list)) or "command.run" not in permissions):
                raise ValueError
            if routing.get("execution_backend", "systemd") != "systemd":
                raise ProjectVerificationError("project execution backend is unsupported")
            install_allowed = "network.read" in permissions
            actor_id = getattr(record, 'actor_id', None)
            if not install_allowed and isinstance(actor_id, UUID):
                request = CapabilityRequest(tenant_id=tenant_id, user_id=actor_id, agent_id=actor,
                    capability='command', operation='run', resource=PROJECT_VERIFY_RESOURCE,
                    arguments={}, run_id=run_id, idempotency_key=action_key or 'project-verification-scope')
                if action_key:
                    install_allowed = await has_exact_project_install_approval(self.repository, request)
                if not install_allowed:
                    conversation_checker = getattr(self.repository, 'is_conversation_capability_approved', None)
                    role = getattr(record, 'actor_role', None)
                    if action_key and callable(conversation_checker) and isinstance(role, Role):
                        install_allowed = await conversation_checker(request, role=role) is True
                checker = getattr(self.repository, 'is_capability_approval_scope_approved', None)
                if not install_allowed and callable(checker):
                    scope = capability_approval_scope(request)
                    approved = checker(tenant_id, run_id, scope)
                    install_allowed = bool(
                        await cast(Awaitable[object], approved) if isawaitable(approved) else approved
                    )
            if not install_allowed:
                raise ProjectVerificationError("project dependency installation approval required")
            raw_timeout = routing.get("runtime_timeout_seconds", 300)
            if (not isinstance(raw_timeout, (int, float)) or isinstance(raw_timeout, bool)
                or not math.isfinite(raw_timeout) or raw_timeout <= 0):
                raise ValueError
            timeout = min(3600, max(1, math.ceil(raw_timeout)))
            return ProjectInvocation(
                execution_id="project_" + uuid4().hex, tenant_id=tenant_id, run_id=run_id,
                project_id=project, session_id=session, sandbox_profile=profile,
                install_allowed=True, timeout_seconds=timeout,
            )
        except ProjectVerificationError:
            raise
        except Exception:  # noqa: BLE001 - no repository/path details cross this boundary.
            raise ProjectVerificationError("project verification scope is not authorized") from None

    async def verify(self, *, tenant_id: UUID, run_id: UUID, actor: str,
                     action_key: str = '') -> Mapping[str, JsonValue]:
        from agent_hub.capabilities.python_product_delivery import discard_product

        key = (tenant_id, run_id)
        self._pending_python_products.pop(key, None)
        await self._require_legacy_candidate_scope(tenant_id, run_id)
        if self._durable is not None:
            # Durable owns publication disposition: a missing CAS/abort reply
            # cannot prove that its private body and product are unpublished.
            return await self._durable.verify(tenant_id=tenant_id, run_id=run_id,
                                              actor=actor, action_key=action_key)
        try:
            result = await self._verify(tenant_id=tenant_id, run_id=run_id, actor=actor, action_key=action_key)
            self._pending_python_products.pop(key, None)
            return result
        except BaseException:
            self._clear_receipts(tenant_id, run_id)
            discard_product(self.generated_file_store, self._pending_python_products.pop(key, None))
            raise

    async def _verify(self, *, tenant_id: UUID, run_id: UUID, actor: str,
                      action_key: str = '') -> Mapping[str, JsonValue]:
        from agent_hub.skills.sandbox.project import (
            ProjectSystemdSandbox,
            project_source_fingerprint,
        )

        key = (tenant_id, run_id)
        self._clear_receipts(tenant_id, run_id)
        from agent_hub.capabilities.generated_project_service import (
            generated_authority,
            generated_selected,
            generated_verification_binding,
        )
        getter = getattr(self.repository, 'get', None)
        if not callable(getter):
            raise ProjectVerificationError('project verification scope is not authorized')
        record = await getter(tenant_id, run_id)
        await self._require_supported_source(tenant_id, run_id)
        if generated_selected(record):
            authority = generated_authority(record, tenant_id, run_id)
            context = await self.generated.prepare(tenant_id, run_id, actor, user_id=authority.user_id)
            if context is None:
                raise ProjectVerificationError('generated_acceptance_unavailable_or_changed')
            if context.envelope.manifest.stack == 'python':
                return await self._python_generated.verify(context, actor)
            invocation = await self._invocation(tenant_id, run_id, actor, action_key=action_key)
            await self._current_generated(context, actor)
            generated_result = await self._run_original_contract(invocation, context.stored, original=False, actor=actor)
            generated_receipt = dict(cast(Mapping[str, JsonValue], generated_result['verification']))
            source = cast(str, generated_receipt['source_sha256'])
            evidence = generated_result.get('generated_test_execution')
            if not isinstance(evidence, Mapping):
                raise ProjectVerificationError('generated_acceptance_test_evidence_missing')
            binding = generated_verification_binding(context, source, evidence)
            await self._invocation(tenant_id, run_id, actor, action_key=action_key)
            await self._current_generated(context, actor)
            generated_receipt['generated_acceptance_sha256'] = context.envelope.sha256
            self._receipts[key] = (invocation, source)
            self._generated_receipts[key] = _GeneratedReceipt(context, source, actor, action_key)
            return {'verification': generated_receipt, 'generated_project_acceptance': binding,
                    'summary': 'Generated acceptance criteria, dependencies, build and named tests verified in isolation.'}
        python = await self._python.select(tenant_id, run_id, actor)
        if python is not None:
            return await self._python.verify(python, actor)
        invocation = await self._invocation(tenant_id, run_id, actor, action_key=action_key)
        stored = await self._original_scope(invocation)
        if stored is not None:
            contract_result = await self._run_original_contract(invocation, stored.stored, original=False, actor=actor)
            receipt = cast(Mapping[str, JsonValue], contract_result['verification'])
            source = cast(str, receipt['source_sha256'])
            binding = stored.binding(source)
            self._receipts[key] = (invocation, source)
            self._original_receipts[key] = binding
            lockfile = self._node_lockfiles.get(key)
            return {'verification': receipt, 'original_check_contract': binding,
                    'summary': ('Original checks preserved; dependencies, build and tests verified in isolation.'
                                if lockfile is None else
                                'Original checks preserved; dependencies, build and tests verified in isolation. '
                                'workspace.bundle includes the verified npm package-lock.json automatically; '
                                'continue with workspace.bundle without editing the lockfile.')}
        try:
            before = await project_source_fingerprint(self.root, invocation)
            await self._begin_verification(tenant_id=tenant_id, run_id=run_id, actor=actor,
                execution_id=invocation.execution_id, source_sha256=before)
            try:
                result = await (self.executor or ProjectSystemdSandbox()).run(invocation)
            except ProcessCleanupIncomplete:
                raise
            except Exception:  # noqa: BLE001 - executor exceptions are never trusted observations.
                # Only our decoded, source-checked report can create process evidence.
                raise ProjectVerificationError("project execution backend is unavailable") from None
            if result.exit_code != 0 or result.timed_out:
                raise ProjectVerificationError("project execution outcome is not confirmed")
            current = await project_source_fingerprint(self.root, invocation)
            if current != before:
                raise ProjectVerificationError("project source changed during verification")
            receipt = _validate_report(result.stdout, expected_source=before)
        except (ProjectVerificationError, ProcessCleanupIncomplete):
            raise
        except Exception:  # noqa: BLE001 - backend failures are not trusted process evidence.
            raise ProjectVerificationError("project execution backend is unavailable") from None
        self._receipts[key] = (invocation, current)
        return {"verification": receipt, "summary": "Dependencies, build and tests verified in isolation."}

    async def _current_generated(self, expected: GeneratedProjectContext, actor: str) -> None:
        current = await self.generated.load(expected.authority.tenant_id, expected.authority.run_id, actor)
        if (current is None or current.authority != expected.authority or current.state != expected.state
                or current.envelope.sha256 != expected.envelope.sha256):
            raise ProjectVerificationError('generated_acceptance_scope_changed')

    async def require_current_receipt(self, tenant_id: UUID, run_id: UUID) -> str:
        from agent_hub.skills.sandbox.project import project_source_fingerprint

        await self._require_legacy_candidate_scope(tenant_id, run_id)
        if self._durable is not None:
            try:
                await self._durable.require_current(tenant_id, run_id)
            except (asyncio.CancelledError, ProcessCleanupIncomplete):
                self._clear_receipts(tenant_id, run_id)
                raise
            except Exception:  # noqa: BLE001 - revoked issuance never authorizes cached delivery.
                self._clear_receipts(tenant_id, run_id)
                raise ProjectVerificationError('project verification required before delivery') from None
        if (tenant_id, run_id) in self._python_generated.receipts:
            return await self._python_generated.require_current(tenant_id, run_id)
        generated = self._generated_receipts.get((tenant_id, run_id))
        if generated is not None:
            try:
                invocation = await self._invocation(tenant_id, run_id, generated.actor, action_key=generated.action_key)
                await self._current_generated(generated.context, generated.actor)
                if await project_source_fingerprint(self.root, invocation) != generated.source_sha256:
                    raise ValueError
                await self._invocation(tenant_id, run_id, generated.actor, action_key=generated.action_key)
                await self._current_generated(generated.context, generated.actor)
                return generated.source_sha256
            except (asyncio.CancelledError, ProcessCleanupIncomplete):
                self._generated_receipts.pop((tenant_id, run_id), None)
                self._receipts.pop((tenant_id, run_id), None)
                raise
            except Exception:  # noqa: BLE001 - revoked or stale generated proof cannot authorize delivery.
                self._generated_receipts.pop((tenant_id, run_id), None)
                self._receipts.pop((tenant_id, run_id), None)
                raise ProjectVerificationError('project verification required before delivery') from None
        if (tenant_id, run_id) in self._python.receipts:
            return await self._python.require_current(tenant_id, run_id)
        record = self._receipts.get((tenant_id, run_id))
        if record is not None:
            invocation, expected = record
            try:
                original = await self._original_scope(invocation)
                if original is not None:
                    from agent_hub.skills.sandbox.project import project_source_manifest

                    original.stored.contract.require_current(await project_source_manifest(self.root, invocation))
                    if self._original_receipts.get((tenant_id, run_id)) != original.binding(expected):
                        raise ValueError
                elif (tenant_id, run_id) in self._original_receipts:
                    raise ValueError
                if await project_source_fingerprint(self.root, invocation) == expected:
                    return expected
            except Exception:  # noqa: BLE001 - a stale/unreadable source cannot be delivered as verified.
                self._receipts.pop((tenant_id, run_id), None)
        raise ProjectVerificationError("project verification required before delivery")

    async def require_current_python_product(
        self, tenant_id: UUID, run_id: UUID,
    ) -> Mapping[str, JsonValue] | None:
        from agent_hub.capabilities.python_product_delivery import open_product

        source = await self.require_current_receipt(tenant_id, run_id)
        key = (tenant_id, run_id)
        generated = self._python_generated.receipts.get(key)
        original = self._python.receipts.get(key)
        receipt = generated if generated is not None else original
        if receipt is None:
            return None
        ref = receipt.product
        if self.generated_file_store is None:
            if ref is not None:
                raise ProjectVerificationError('python_project_product_unavailable')
            return None
        if ref is None:
            raise ProjectVerificationError('python_project_product_unavailable')
        with open_product(self.generated_file_store, ref, tenant_id, run_id, source) as (_, descriptor):
            descriptor.require_for(receipt.invocation)
        return ref

    def original_receipt_binding(self, tenant_id: UUID, run_id: UUID) -> Mapping[str, JsonValue] | None:
        return self._original_receipts.get((tenant_id, run_id))


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _validate_report(text: str, *, expected_source: str,
                     expected_contract_binding: Mapping[str, JsonValue] | None = None) -> Mapping[str, JsonValue]:
    try:
        if len(text.encode("utf-8")) > 262144:
            raise ValueError
        report: object = json.loads(text, object_pairs_hook=_strict_object)
        if (not isinstance(report, dict) or type(report.get("schema_version")) is not int
            or report.get("schema_version") != 1):
            raise ValueError
        if (report.get("source_sha256") != expected_source
            or _SHA.fullmatch(expected_source) is None):
            raise ValueError
        if report.get("status") == "blocked":
            if (expected_contract_binding is not None
                    and report.pop('original_check_contract', None) != expected_contract_binding):
                raise ValueError
            prerequisite = validate_project_prerequisite_report(report, expected_source)
            raise ProjectVerificationError("project verification blocked by execution prerequisites",
                                           project_prerequisite=prerequisite)
        checks = report.get("checks")
        runtime = report.get("runtime")
        if not isinstance(checks, list) or len(checks) != 3 or not isinstance(runtime, dict):
            raise ValueError
        safe_checks: list[JsonValue] = []
        failure: tuple[str, ExecutionDiagnostic] | None = None
        for phase, check in zip(("install", "build", "test"), checks, strict=True):
            if not isinstance(check, dict) or check.get("phase") != phase:
                raise ValueError
            status = check.get("status")
            observed = SkillResult.model_validate({
                name: check[name] for name in ("exit_code", "timed_out", "stdout", "stderr")
            }, strict=True)
            if status not in {"passed", "failed", "not_run"}:
                raise ValueError
            if report.get("status") == "failed" and (
                (failure is None and status == "not_run")
                or (failure is not None and status != "not_run")
            ):
                raise ValueError
            if status == "not_run":
                if (observed.exit_code is not None or observed.timed_out
                    or observed.stdout or observed.stderr):
                    raise ValueError
                safe_checks.append({"phase": phase, "status": "not_run"})
                continue
            if status == "passed" and (observed.exit_code != 0 or observed.timed_out):
                raise ValueError
            diagnostic = ExecutionDiagnostic(backend="systemd", result=observed)
            safe_checks.append({"phase": phase, "status": status,
                                "execution_diagnostic": diagnostic.to_payload()})
            if status == "failed" and failure is None:
                if observed.exit_code in (0, None) and not observed.timed_out:
                    raise ValueError
                failure = (phase, diagnostic)
        if report.get("status") == "failed" and failure is not None:
            safe_failure_checks: list[JsonValue] = []
            for item in safe_checks:
                check = cast(Mapping[str, JsonValue], item)
                safe_check = dict(check)
                diagnostic_payload = check.get("execution_diagnostic")
                if isinstance(diagnostic_payload, Mapping):
                    safe_check["execution_diagnostic"] = {
                        key: value for key, value in diagnostic_payload.items()
                        if key not in {"stdout", "stderr"}
                    }
                safe_failure_checks.append(safe_check)
            failure_runtime: dict[str, JsonValue] = {}
            for name in ("node", "npm"):
                if name not in runtime:
                    continue
                value = runtime[name]
                if (not isinstance(value, str)
                    or re.fullmatch(r"v?[0-9][A-Za-z0-9.+-]{0,63}", value) is None):
                    raise ValueError
                failure_runtime[name] = value
            observation = ProjectVerificationFailure({
                "schema_version": 1, "status": "failed", "source_sha256": expected_source,
                "checks": tuple(safe_failure_checks), "runtime": failure_runtime,
            })
            raise ProjectVerificationError(f"project {failure[0]} failed", failure[1],
                                           project_failure=observation)
        if report.get("status") != "passed" or any(
            check["status"] != "passed" for check in checks
        ):
            raise ValueError
        safe_runtime: dict[str, JsonValue] = {}
        for name in ("node", "npm"):
            value = runtime.get(name)
            if not isinstance(value, str) or re.fullmatch(r"v?[0-9][A-Za-z0-9.+-]{0,63}", value) is None:
                raise ValueError
            safe_runtime[name] = value
        return {"schema_version": 1, "status": "passed", "source_sha256": expected_source,
                "checks": tuple(safe_checks), "runtime": safe_runtime}
    except ProjectVerificationError:
        raise
    except Exception:  # noqa: BLE001 - never accept malformed/untrusted success or emit its content.
        raise ProjectVerificationError("project execution report is invalid") from None
