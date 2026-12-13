"""Immutable, framework-neutral contracts shared by every execution runtime."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import AsyncIterator, Mapping
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Literal, Never, Protocol, Self, cast
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from agent_hub.auth.models import Role
from agent_hub.domain.runs import TaskMode
from agent_hub.models.capacity import (
    CapacityBackendReason,
    CapacityCommitState,
    CapacityExceptionCategory,
    CapacityOperation,
    CapacityTimeoutOrigin,
)
from agent_hub.models.failure_receipt import MAX_GATEWAY_FAILURE_ATTEMPTS
from agent_hub.models.gateway import ScopeIncompletePhase, ScopeIncompleteReason
from agent_hub.models.transport_diagnostics import TransportFailureKind
from agent_hub.models.types import ModelCapability
from agent_hub.runtime.instruction_context import InstructionContext

type JsonScalar = None | bool | int | float | str
type JsonValue = JsonScalar | tuple["JsonValue", ...] | Mapping[str, "JsonValue"]

AUTOGEN_ROLE_MESSAGE_VERSION_KEY = "autogen_role_message_version"


def is_structured_role_message(value: object) -> bool:
    if type(value) is not str:
        return False
    return re.match(
        r"^\s*(?:\{|\[\s*(?:[{}\[\]\"0-9-]|null|true|false)|(?:\x60{3}|~~~)\s*(?:json\b|\{))",
        value, re.IGNORECASE,
    ) is not None or re.search(r"</?(?:think|thinking|analysis|reasoning)\b", value, re.IGNORECASE) is not None


_SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+){0,2}$")
_EXECUTABLE_MODES = frozenset(TaskMode) - {TaskMode.AUTO}
_MAX_JSON_DEPTH = 20
_MAX_JSON_NODES = 4_096
_MAX_JSON_STRING = 512_000
_MAX_JSON_BYTES = 2_000_000
_CHECKPOINT_LEDGER_FIELDS = frozenset(
    {
        "tools",
        "models",
        "rejected_outputs",
        "structured_repairs",
        "review_refs",
        "artifact_registry",
        "step_usage",
    }
)
_MAX_TEXT_BYTES = _MAX_JSON_STRING
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "secret_ref",
        "password",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "raw_prompt",
        "prompt",
        "hidden_reasoning",
        "reasoning",
        "chain_of_thought",
        "cot",
    }
)
_SAFE_TOOL_EVENT_PAYLOAD_KEYS = frozenset(
    {
        "schema_version",
        "status",
        "operation_kind",
        "sandbox",
        "replay_safe",
        "argument_keys",
        "argument_key_count",
        "redacted_argument_key_count",
        "argument_bytes",
        "result_bytes",
        "output_bytes",
        "stdout_bytes",
        "stderr_bytes",
        "exit_code",
        "truncated",
        "artifact_id",
        "approval_id",
        "failure_kind",
        "deliverable_quality",
        "agent_standard_verification",
        "discussion_trace",
        "plugin_contract",
        "workspace_files",
    }
)
_REQUIRED_FAILURE_DIAGNOSTIC_KEYS = frozenset(
    {"error_code", "error_stage", "error_category", "error_summary", "retryable", "suggested_action"}
)
_CAPACITY_DIAGNOSTIC_ENUMS = {
    'capacity_operation': CapacityOperation, 'capacity_backend_reason': CapacityBackendReason,
    'capacity_exception_category': CapacityExceptionCategory,
    'capacity_timeout_origin': CapacityTimeoutOrigin, 'capacity_commit_state': CapacityCommitState,
}
_MODEL_PREFLIGHT_DIAGNOSTIC_ENUMS = {
    "model_preflight_error_type": "NoCapableDeployment",
    "model_preflight_error_code": "model.no_capable_deployment",
    "model_preflight_phase": "candidate_selection",
}
_MODEL_PREFLIGHT_DIAGNOSTIC_KEYS = frozenset(_MODEL_PREFLIGHT_DIAGNOSTIC_ENUMS) | {
    "model_preflight_logical_model", "model_preflight_required_capabilities",
}
_PROVIDER_FAILURE_DIAGNOSTIC_KEYS = frozenset({
    "provider_rejection_class", "provider_parameter_family", "provider_protocol",
    "provider_classification_source", "provider_body_state",
})
_DISCUSSION_FAILURE_DIAGNOSTIC_KEYS = frozenset({"discussion_failure_phase", "discussion_failure_kind"})
_RESOLUTION_TIMEOUT_DIAGNOSTIC_KEYS = frozenset({
    "resolution_phase", "resolution_progress", "resolution_progress_evidence", "original_deadline_expired",
})
_OPTIONAL_FAILURE_DIAGNOSTIC_KEYS = frozenset(
    {
        "status_code", "hybrid_child_mode", "orchestration_recovery_hint", "step_id", "actor",
        "compression_trigger", "termination_reason",
        "runtime_timeout_kind", "remaining_soft_timeout_seconds", "remaining_absolute_timeout_seconds",
        "engineering_work_progress_units",
        "provider_request_shape", "resolution_failure",
    }
) | _RESOLUTION_TIMEOUT_DIAGNOSTIC_KEYS | frozenset(_CAPACITY_DIAGNOSTIC_ENUMS) | _MODEL_PREFLIGHT_DIAGNOSTIC_KEYS | _PROVIDER_FAILURE_DIAGNOSTIC_KEYS | _DISCUSSION_FAILURE_DIAGNOSTIC_KEYS
_FAILURE_DIAGNOSTIC_KEYS = _REQUIRED_FAILURE_DIAGNOSTIC_KEYS | _OPTIONAL_FAILURE_DIAGNOSTIC_KEYS
_GATEWAY_SCOPE_REQUIRED_KEYS = frozenset({
    "gateway_scope_phase", "gateway_scope_reason",
    "gateway_scope_transport_entered_count", "gateway_scope_failure_attempt_count",
})
_GATEWAY_SCOPE_DIAGNOSTIC_KEYS = _GATEWAY_SCOPE_REQUIRED_KEYS | {"gateway_scope_transport_kind"}


def _mutable_json(value: JsonValue) -> object:
    if isinstance(value, Mapping):
        return {key: _mutable_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_mutable_json(item) for item in value]
    return value


def _strict_json_input(value: JsonValue) -> object:
    """Return built-in containers while preserving tuples required by strict parsing."""
    if isinstance(value, Mapping):
        return {key: _strict_json_input(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(_strict_json_input(item) for item in value)
    return value


def _canonical_json_bytes(value: Mapping[str, JsonValue]) -> bytes:
    return json.dumps(
        _mutable_json(value),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _freeze_json(value: object, *, max_nodes: int = _MAX_JSON_NODES) -> JsonValue:
    nodes = 0

    def visit(item: object, depth: int) -> JsonValue:
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes or depth > _MAX_JSON_DEPTH:
            raise ValueError("JSON value exceeds structural limits")
        if item is None or type(item) is bool or type(item) is int:
            return cast(JsonScalar, item)
        if type(item) is float:
            number = item
            if not math.isfinite(number):
                raise ValueError("JSON numbers must be finite")
            return number
        if type(item) is str:
            text = item
            if len(text.encode("utf-8")) > _MAX_JSON_STRING:
                raise ValueError("JSON string exceeds size limit")
            return text
        if isinstance(item, Mapping):
            frozen: dict[str, JsonValue] = {}
            for key, nested in item.items():
                if type(key) is not str:
                    raise TypeError("JSON object keys must be strings")
                nodes += 1
                if nodes > max_nodes:
                    raise ValueError("JSON value exceeds structural limits")
                if len(key.encode("utf-8")) > _MAX_JSON_STRING:
                    raise ValueError("JSON string exceeds size limit")
                frozen[key] = visit(nested, depth + 1)
            return MappingProxyType(frozen)
        if isinstance(item, list | tuple):
            return tuple(visit(nested, depth + 1) for nested in item)
        raise TypeError("value is not JSON-compatible")

    frozen = visit(value, 0)
    if isinstance(frozen, Mapping) and len(_canonical_json_bytes(frozen)) > _MAX_JSON_BYTES:
        raise ValueError("JSON value exceeds serialized size limit")
    return frozen


def _freeze_object(
    value: object, *, name: str, max_nodes: int = _MAX_JSON_NODES
) -> Mapping[str, JsonValue]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a JSON object")
    frozen = _freeze_json(value, max_nodes=max_nodes)
    if not isinstance(frozen, Mapping):  # pragma: no cover - guarded above
        raise TypeError(f"{name} must be a JSON object")
    return frozen


def _contains_sensitive_key(value: JsonValue) -> bool:
    if isinstance(value, tuple):
        return any(_contains_sensitive_key(item) for item in value)
    if not isinstance(value, Mapping):
        return False
    for key, item in value.items():
        normalized = re.sub(r"[^a-z0-9]+", "_", key.casefold()).strip("_")
        if normalized in _SENSITIVE_KEYS or normalized.endswith(
            ("_api_key", "_secret", "_password", "_access_token", "_refresh_token")
        ):
            return True
        if _contains_sensitive_key(item):
            return True
    return False


def _safe_free_text(value: str, *, name: str, max_bytes: int, allow_crlf: bool = False) -> str:
    if not value.strip() or len(value.encode("utf-8")) > max_bytes:
        raise ValueError(f"{name} must be nonblank and bounded")
    if unicodedata.normalize("NFC", value) != value:
        raise ValueError(f"{name} must use normalized Unicode")
    # Validate paired Windows line endings without rewriting content-addressed text.
    control_view = value.replace("\r\n", "\n") if allow_crlf else value
    for character in control_view:
        category = unicodedata.category(character)
        if category == "Cf" or (category == "Cc" and character not in "\n\t"):
            raise ValueError(f"{name} contains unsafe control characters")
    return value


def _safe_identifier(value: str, *, name: str) -> str:
    if _SAFE_ID.fullmatch(value) is None:
        raise ValueError(f"{name} must be a safe identifier")
    return value


def _validate_failure_diagnostic(payload: Mapping[str, JsonValue]) -> None:
    if not _REQUIRED_FAILURE_DIAGNOSTIC_KEYS <= set(payload) or (
        set(payload) - _FAILURE_DIAGNOSTIC_KEYS - _GATEWAY_SCOPE_DIAGNOSTIC_KEYS
    ):
        raise ValueError("runtime failure diagnostic fields are invalid")
    if payload.keys() & _RESOLUTION_TIMEOUT_DIAGNOSTIC_KEYS:
        from agent_hub.capabilities.python_resolution_diagnostics import (
            validate_resolution_timeout_payload,
        )

        validate_resolution_timeout_payload(payload)
    if "resolution_failure" in payload:
        from agent_hub.runtime.failure_reason import resolution_failure_payload

        expected = resolution_failure_payload(payload["resolution_failure"])
        if any(payload.get(key) != value for key, value in expected.items()):
            raise ValueError("resolution failure diagnostic fields are inconsistent")
    for name in ("error_code", "error_stage", "error_category", "step_id", "actor"):
        if name in payload:
            value = payload[name]
            if type(value) is not str:
                raise ValueError("runtime failure diagnostic identifier is invalid")
            _safe_identifier(value, name="runtime failure diagnostic identifier")
    for name, limit in (("error_summary", 240), ("suggested_action", 1024)):
        value = payload[name]
        if type(value) is not str or len(value) > limit:
            raise ValueError("runtime failure diagnostic text is invalid")
        _safe_free_text(value, name="runtime failure diagnostic text", max_bytes=limit * 4)
    if type(payload["retryable"]) is not bool:
        raise ValueError("runtime failure diagnostic retryable must be boolean")
    if payload.keys() & _DISCUSSION_FAILURE_DIAGNOSTIC_KEYS:
        from agent_hub.runtime.failure_reason import discussion_failure_diagnostic

        if not _DISCUSSION_FAILURE_DIAGNOSTIC_KEYS <= payload.keys():
            raise ValueError("discussion failure diagnostic fields are incomplete")
        expected = discussion_failure_diagnostic(
            phase=cast(str, payload["discussion_failure_phase"]), kind=cast(str, payload["discussion_failure_kind"]),
        )
        if any(type(payload.get(key)) is not type(value) or payload[key] != value for key, value in expected.items()):
            raise ValueError("discussion failure diagnostic fields are inconsistent")
    if payload.keys() & (_PROVIDER_FAILURE_DIAGNOSTIC_KEYS | {"provider_request_shape"}):
        from agent_hub.models.provider_diagnostics import ProviderRejection, RequestShape

        if (not _PROVIDER_FAILURE_DIAGNOSTIC_KEYS <= payload.keys()
                or type(payload.get("status_code")) is not int or payload["status_code"] != 400
                or payload["retryable"] is not False
                or type(payload["provider_protocol"]) is not str
                or payload["provider_protocol"] not in {"unknown", "chat_completions", "responses", "messages"}):
            raise ValueError("provider failure diagnostic fields are invalid")
        # Reuse the finite DTO's exact enum and source/body joint invariants.
        ProviderRejection.from_payload({
            "status_code": 400, "exception_family": "sdk_bad_request",
            "rejection_class": payload["provider_rejection_class"],
            "parameter_family": payload["provider_parameter_family"],
            "classification_source": payload["provider_classification_source"],
            "body_state": payload["provider_body_state"], "request_shape": None,
        })
        if "provider_request_shape" in payload:
            shape = RequestShape.from_payload(_mutable_json(payload["provider_request_shape"]))
            if shape.protocol != payload["provider_protocol"]:
                raise ValueError("provider request shape protocol is inconsistent")
    if payload.keys() & _MODEL_PREFLIGHT_DIAGNOSTIC_KEYS:
        if any(payload.get(name) != expected for name, expected in _MODEL_PREFLIGHT_DIAGNOSTIC_ENUMS.items()):
            raise ValueError("model preflight diagnostic type fields are invalid")
        if "model_preflight_logical_model" in payload:
            from agent_hub.runtime.failure_reason import SENSITIVE_FAILURE_REASON

            model = payload["model_preflight_logical_model"]
            if (type(model) is not str
                    or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", model) is None
                    or SENSITIVE_FAILURE_REASON.search(model) is not None):
                raise ValueError("model preflight diagnostic model is invalid")
        if "model_preflight_required_capabilities" in payload:
            capabilities = payload["model_preflight_required_capabilities"]
            if type(capabilities) is not str or len(capabilities) > 256:
                raise ValueError("model preflight diagnostic capabilities are invalid")
            if capabilities != "none":
                parts = capabilities.split(", ")
                if (len(parts) > len(ModelCapability)
                        or parts != sorted(set(parts))
                        or not set(parts) <= {item.value for item in ModelCapability}):
                    raise ValueError("model preflight diagnostic capabilities are invalid")
    if "compression_trigger" in payload and (
        type(payload["compression_trigger"]) is not str
        or payload["compression_trigger"] != "incomplete_response"
        or payload["error_code"] != "model.incomplete_response"
        or payload["error_stage"] != "model_response"
        or payload["error_category"] != "incomplete_response"
    ):
        raise ValueError("runtime failure diagnostic compression trigger is invalid")
    if "termination_reason" in payload and (
        payload["termination_reason"] != "wall_time"
        or payload["error_code"] != "runtime.discussion_budget_exhausted"
        or payload["error_stage"] != "runtime_budget"
        or payload["error_category"] != "budget_exhausted"
        or payload["retryable"] is not False
    ):
        raise ValueError("runtime failure diagnostic termination reason is invalid")
    wall_keys = {"runtime_timeout_kind", "remaining_soft_timeout_seconds", "remaining_absolute_timeout_seconds"}
    if payload.keys() & (wall_keys | {"engineering_work_progress_units"}):
        if not wall_keys <= payload.keys() or payload.get("termination_reason") != "wall_time":
            raise ValueError("runtime timeout diagnostic fields are invalid")
        timeout_kind = payload["runtime_timeout_kind"]
        if type(timeout_kind) is not str or timeout_kind not in {"soft", "absolute", "explicit"}:
            raise ValueError("runtime timeout diagnostic kind is invalid")
        for name in ("remaining_soft_timeout_seconds", "remaining_absolute_timeout_seconds"):
            remaining = payload[name]
            if (type(remaining) not in (int, float) or not isinstance(remaining, int | float)
                or not math.isfinite(remaining) or not 0 <= remaining <= 3600):
                raise ValueError("runtime timeout diagnostic remaining time is invalid")
        soft_remaining = payload["remaining_soft_timeout_seconds"]
        absolute_remaining = payload["remaining_absolute_timeout_seconds"]
        if (not isinstance(soft_remaining, int | float) or not isinstance(absolute_remaining, int | float)
            or soft_remaining > absolute_remaining
            or (timeout_kind != "soft" and soft_remaining != absolute_remaining)):
            raise ValueError("runtime timeout diagnostic classification is invalid")
        if "engineering_work_progress_units" in payload:
            units = payload["engineering_work_progress_units"]
            if type(units) is not int or not 0 <= units < 2**63:
                raise ValueError("runtime timeout diagnostic work count is invalid")
    if "status_code" in payload:
        status_code = payload["status_code"]
        if type(status_code) is not int or not 100 <= status_code <= 599:
            raise ValueError("runtime failure diagnostic status code is invalid")
    if "hybrid_child_mode" in payload:
        mode = payload["hybrid_child_mode"]
        if type(mode) is not str or mode not in {"direct", "dispatch", "discuss"}:
            raise ValueError("runtime failure diagnostic child mode is invalid")
    if "orchestration_recovery_hint" in payload and (
        payload["orchestration_recovery_hint"] != "retry_blocked_contract_chain"
    ):
        raise ValueError("runtime failure diagnostic recovery hint is invalid")


def _validate_gateway_scope_diagnostic(payload: Mapping[str, JsonValue]) -> None:
    fields = {key for key in payload if key.startswith("gateway_scope_")}
    capacity_fields = set(payload) & _CAPACITY_DIAGNOSTIC_ENUMS.keys()
    if capacity_fields:
        allowed = _CAPACITY_DIAGNOSTIC_ENUMS
        # Scope records the first gap; a later fallback can supply backend details.
        if capacity_fields != set(allowed) or not fields:
            raise ValueError('capacity diagnostic fields are invalid')
        for name, enum in allowed.items():
            value = payload[name]
            if type(value) is not str or value not in {item.value for item in enum}:
                raise ValueError('capacity diagnostic value is invalid')
    if not fields:
        return
    if not _GATEWAY_SCOPE_REQUIRED_KEYS <= fields <= _GATEWAY_SCOPE_DIAGNOSTIC_KEYS:
        raise ValueError("gateway scope diagnostic fields are invalid")
    phase = payload["gateway_scope_phase"]
    reason = payload["gateway_scope_reason"]
    entered = payload["gateway_scope_transport_entered_count"]
    attempts = payload["gateway_scope_failure_attempt_count"]
    if (
        type(phase) is not str or phase not in {item.value for item in ScopeIncompletePhase}
        or type(reason) is not str or reason not in {item.value for item in ScopeIncompleteReason}
        or type(entered) is not int or type(attempts) is not int
        or not 0 <= attempts <= entered <= MAX_GATEWAY_FAILURE_ATTEMPTS
    ):
        raise ValueError("gateway scope diagnostic values are invalid")
    if "gateway_scope_transport_kind" in fields:
        kind = payload["gateway_scope_transport_kind"]
        if (
            phase != ScopeIncompletePhase.TRANSPORT.value or reason != ScopeIncompleteReason.MISSING_STATUS.value
            or not attempts or type(kind) is not str or kind not in {item.value for item in TransportFailureKind}
        ):
            raise ValueError("gateway scope transport diagnostic is invalid")


def _preflight_payload(
    value: object, *, max_nodes: int = _MAX_JSON_NODES, max_bytes: int = _MAX_JSON_BYTES
) -> None:
    nodes = 0
    estimated_bytes = 0
    active: set[int] = set()

    def visit(item: object, depth: int) -> None:
        nonlocal nodes, estimated_bytes
        nodes += 1
        if nodes > max_nodes or depth > _MAX_JSON_DEPTH:
            raise ValueError("payload exceeds structural limits")
        if item is None or type(item) is bool:
            estimated_bytes += 5
            return
        if type(item) is int:
            if item.bit_length() > 4096:
                raise ValueError("payload integer exceeds size limit")
            estimated_bytes += max(1, len(str(item)))
            return
        if type(item) is float:
            if not math.isfinite(item):
                raise ValueError("payload numbers must be finite")
            estimated_bytes += 32
            return
        if type(item) is str:
            size = len(item.encode("utf-8"))
            if size > _MAX_JSON_STRING:
                raise ValueError("payload string exceeds size limit")
            estimated_bytes += size + 2
            return
        if type(item) is dict:
            container_size = len(cast(dict[object, object], item))
        elif type(item) is list:
            container_size = len(cast(list[object], item))
        else:
            raise TypeError("payload must contain exact JSON types")
        if container_size > _MAX_JSON_NODES:
            raise ValueError("payload container exceeds width limit")
        identity = id(item)
        if identity in active:
            raise ValueError("payload cycles are forbidden")
        active.add(identity)
        estimated_bytes += 2
        if type(item) is dict:
            for key, child in cast(dict[object, object], item).items():
                if type(key) is not str:
                    raise TypeError("payload keys must be strings")
                visit(key, depth + 1)
                visit(child, depth + 1)
        else:
            for child in cast(list[object], item):
                visit(child, depth + 1)
        active.remove(identity)
        if estimated_bytes > max_bytes:
            raise ValueError("payload exceeds estimated size limit")

    visit(value, 0)
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValueError("payload exceeds serialized size limit")


def _preflight_checkpoint_json(value: object) -> None:
    # Cumulative records get individual node budgets; the complete snapshot still
    # obeys the original byte/depth/width bounds, including all nested envelopes.
    # One node per byte is a conservative ceiling, not a raised input allowance.
    _preflight_payload(value, max_nodes=_MAX_JSON_BYTES)


def _preflight_checkpoint_payload(value: object) -> None:
    _preflight_checkpoint_json(value)
    if type(value) is not dict:
        raise TypeError("checkpoint must be a JSON object")
    envelope = dict(cast(dict[str, object], value))
    state = envelope.get("state")
    if type(state) is not dict:
        raise TypeError("checkpoint state must be a JSON object")
    metadata = dict(cast(dict[str, object], state))
    runtime_type = envelope.get("runtime_type")
    fields = _CHECKPOINT_LEDGER_FIELDS if runtime_type == "crew" else frozenset()
    if runtime_type == "hybrid":
        fields = frozenset({"artifact_registry"})
        child = metadata.get("child_checkpoint")
        if child is not None:
            _preflight_checkpoint_payload(child)
            metadata["child_checkpoint"] = None
    for name in fields:
        records = metadata.get(name)
        if records is None:
            continue
        if type(records) is not dict:
            raise TypeError("checkpoint ledger must be a JSON object")
        for key, record in cast(dict[str, object], records).items():
            _preflight_payload({key: record})
        metadata[name] = {}
    _preflight_payload(metadata)
    envelope["state"] = {}
    _preflight_payload(envelope)


def _preflight_checkpoint_carrier(
    value: object, *, artifact_field: Literal["inputs", "artifacts"]
) -> None:
    if type(value) is not dict:
        _preflight_payload(value)
        return
    envelope = dict(cast(dict[str, object], value))
    artifacts = envelope.get(artifact_field, [])
    if type(artifacts) is not list or len(cast(list[object], artifacts)) > 64:
        raise ValueError("runtime artifacts must be a bounded JSON list")
    records = cast(list[object], artifacts)
    for record in records:
        _preflight_payload(record)
    # Validated typed artifacts are cumulative inputs, not arbitrary metadata.
    # Reserve one bounded envelope per record without removing any source IDs;
    # the runtime prompt builder can then compact them at its soft waterline.
    checkpoint_nodes = _MAX_JSON_BYTES if envelope.get("checkpoint") is not None else _MAX_JSON_NODES
    _preflight_payload(
        value,
        max_nodes=checkpoint_nodes + len(records) * _MAX_JSON_NODES,
        max_bytes=_MAX_JSON_BYTES * (1 + len(records)) + max(0, len(records) - 1),
    )
    envelope[artifact_field] = []
    if envelope.get("checkpoint") is None:
        _preflight_payload(envelope)
        return
    _preflight_checkpoint_json(envelope)
    _preflight_checkpoint_payload(envelope["checkpoint"])
    envelope["checkpoint"] = None
    _preflight_payload(envelope)


class RuntimeContractError(ValueError):
    """A stable error that never exposes hostile contract input."""


def _raise_contract_error() -> Never:
    raise RuntimeContractError("invalid runtime contract") from None


class _RuntimeContractModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )

    @classmethod
    def _preflight_contract(cls, payload: object) -> None:
        _preflight_payload(payload)

    @classmethod
    def from_payload(cls, payload: object) -> Self:
        failed = False
        validated: Self | None = None
        encoded: str | None = None
        try:
            cls._preflight_contract(payload)
            encoded = json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            validated = cls.model_validate_json(encoded, strict=True)
        except Exception as error:  # noqa: BLE001 - hostile serialization boundary
            error.__traceback__ = None
            error.__context__ = None
            error.__cause__ = None
            del error
            failed = True
        del payload, encoded
        if failed or validated is None:
            _raise_contract_error()
        return validated


class GatewayProvenance(_RuntimeContractModel):
    """Only gateway-trusted supplier metadata; credentials never belong here."""

    logical_model: str
    deployment_id: str
    provider_id: str
    provider_model: str = Field(repr=False, min_length=1, max_length=512)

    @field_validator("logical_model", "deployment_id", "provider_id")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        return _safe_identifier(value, name="provenance")

    @field_validator("provider_model")
    @classmethod
    def validate_provider_model(cls, value: str) -> str:
        if value != value.strip() or any(
            ord(character) < 32 or ord(character) == 127 for character in value
        ):
            raise ValueError("provider model must be unpadded printable text")
        return value

    @model_validator(mode="after")
    def provider_invariants(self) -> GatewayProvenance:
        if self.provider_model.split("/", 1)[0] != self.provider_id:
            raise ValueError("provider provenance is inconsistent")
        return self

    def to_payload(self) -> dict[str, object]:
        return {
            "logical_model": self.logical_model,
            "deployment_id": self.deployment_id,
            "provider_id": self.provider_id,
            "provider_model": self.provider_model,
        }


class Artifact(_RuntimeContractModel):
    """A bounded, content-addressed runtime output."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: UUID
    version: int = Field(default=1, ge=1, le=2**31 - 1)
    type: str
    producer: str
    content: Mapping[str, JsonValue] = Field(repr=False)
    source_ids: tuple[str, ...] = Field(default=(), max_length=256)
    content_sha256: str = Field(default="", pattern=r"^(?:|[0-9a-f]{64})$")
    provenance: GatewayProvenance | None = None

    @field_validator("type", "producer")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        return _safe_identifier(value, name="artifact identifier")

    @field_validator("version")
    @classmethod
    def strict_version(cls, value: int) -> int:
        if type(value) is not int:
            raise TypeError("artifact version must be an integer")
        return value

    @field_validator("content", mode="before")
    @classmethod
    def validate_content(cls, value: object) -> object:
        return _strict_json_input(_freeze_object(value, name="artifact content"))

    @field_validator("source_ids", mode="before")
    @classmethod
    def freeze_source_ids(cls, value: object) -> tuple[str, ...]:
        if not isinstance(value, list | tuple):
            raise TypeError("source_ids must be a list or tuple")
        result = tuple(value)
        if not all(type(item) is str for item in result):
            raise TypeError("source_ids must contain strings")
        for item in result:
            if str(UUID(item)) != item:
                raise ValueError("source_ids must contain canonical UUIDs")
        if len(set(result)) != len(result):
            raise ValueError("source_ids must be unique")
        return cast(tuple[str, ...], result)

    @model_validator(mode="after")
    def content_invariants(self) -> Artifact:
        object.__setattr__(self, "content", _freeze_object(self.content, name="artifact content"))
        if str(self.id) in self.source_ids:
            raise ValueError("artifact cannot list itself as a source")
        if _contains_sensitive_key(self.content):
            raise ValueError("artifact content contains hidden reasoning or sensitive state")
        if self.type == "text":
            text = self.content.get("text")
            if type(text) is not str:
                raise ValueError("text artifacts require text content")
            _safe_free_text(text, name="artifact text", max_bytes=_MAX_TEXT_BYTES, allow_crlf=True)
        digest = self.recompute_content_sha256()
        if self.content_sha256 and self.content_sha256 != digest:
            raise ValueError("artifact content hash does not match content")
        object.__setattr__(self, "content_sha256", digest)
        _preflight_payload(self.to_payload())
        return self

    def recompute_content_sha256(self) -> str:
        provenance: Mapping[str, JsonValue] | None = None
        if self.provenance is not None:
            provenance = MappingProxyType(
                cast(dict[str, JsonValue], GatewayProvenance.to_payload(self.provenance))
            )
        envelope: Mapping[str, JsonValue] = MappingProxyType(
            {
                "type": self.type,
                "producer": self.producer,
                "version": self.version,
                "content": self.content,
                "source_ids": self.source_ids,
                "provenance": provenance,
            }
        )
        return hashlib.sha256(_canonical_json_bytes(envelope)).hexdigest()

    def to_payload(self) -> dict[str, object]:
        return {
            "id": str(self.id),
            "version": self.version,
            "type": self.type,
            "producer": self.producer,
            "content": _mutable_json(self.content),
            "source_ids": list(self.source_ids),
            "content_sha256": self.content_sha256,
            "provenance": None
            if self.provenance is None
            else GatewayProvenance.to_payload(self.provenance),
        }

    @model_serializer(mode="plain")
    def serialize_model(self) -> dict[str, object]:
        return self.to_payload()


class RuntimeCheckpoint(_RuntimeContractModel):
    """A resumable boundary whose immutable state is locally content-addressed."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: UUID
    runtime_type: str
    runtime_version: str
    run_id: UUID
    tenant_id: UUID
    mode: TaskMode
    state: Mapping[str, JsonValue] = Field(repr=False)
    state_sha256: str = Field(default="", pattern=r"^(?:|[0-9a-f]{64})$", repr=False)

    @classmethod
    def _preflight_contract(cls, payload: object) -> None:
        _preflight_checkpoint_payload(payload)

    @field_validator("runtime_type")
    @classmethod
    def validate_runtime_type(cls, value: str) -> str:
        return _safe_identifier(value, name="runtime type")

    @field_validator("runtime_version")
    @classmethod
    def validate_runtime_version(cls, value: str) -> str:
        if _VERSION.fullmatch(value) is None:
            raise ValueError("runtime version is invalid")
        return value

    @field_validator("mode")
    @classmethod
    def executable_mode(cls, value: TaskMode) -> TaskMode:
        if value not in _EXECUTABLE_MODES:
            raise ValueError("checkpoint mode must be executable")
        return value

    @field_validator("state", mode="before")
    @classmethod
    def validate_state(cls, value: object) -> object:
        return _strict_json_input(
            _freeze_object(value, name="checkpoint state", max_nodes=_MAX_JSON_BYTES)
        )

    @model_validator(mode="after")
    def state_invariants(self) -> RuntimeCheckpoint:
        object.__setattr__(
            self,
            "state",
            _freeze_object(self.state, name="checkpoint state", max_nodes=_MAX_JSON_BYTES),
        )
        if _contains_sensitive_key(self.state):
            raise ValueError("checkpoint state contains sensitive data")
        digest = self.recompute_state_sha256()
        if self.state_sha256 and self.state_sha256 != digest:
            raise ValueError("checkpoint state hash does not match state")
        object.__setattr__(self, "state_sha256", digest)
        _preflight_checkpoint_payload(
            {
                "id": str(self.id),
                "runtime_type": self.runtime_type,
                "runtime_version": self.runtime_version,
                "run_id": str(self.run_id),
                "tenant_id": str(self.tenant_id),
                "mode": self.mode.value,
                "state": _mutable_json(self.state),
                "state_sha256": digest,
            }
        )
        return self

    def recompute_state_sha256(self) -> str:
        return hashlib.sha256(_canonical_json_bytes(self.state)).hexdigest()

    def to_payload(self) -> dict[str, object]:
        return {
            "id": str(self.id),
            "runtime_type": self.runtime_type,
            "runtime_version": self.runtime_version,
            "run_id": str(self.run_id),
            "tenant_id": str(self.tenant_id),
            "mode": self.mode.value,
            "state": _mutable_json(self.state),
            "state_sha256": self.state_sha256,
        }

    @model_serializer(mode="plain")
    def serialize_model(self) -> dict[str, object]:
        return self.to_payload()


class EventKind(StrEnum):
    MODEL_STARTED = "model.started"
    MODEL_COMPLETED = "model.completed"
    ARTIFACT_CREATED = "artifact.created"
    CHECKPOINT_SAVED = "checkpoint.saved"
    RUNTIME_COMPLETED = "runtime.completed"
    RUNTIME_FAILED = "runtime.failed"
    RUNTIME_CANCELLED = "runtime.cancelled"
    STEP_STARTED = "step.started"
    STEP_COMPLETED = "step.completed"
    STEP_FAILED = "step.failed"
    STEP_RETRYING = "step.retrying"
    REVIEW_COMPLETED = "review.completed"
    DISCUSSION_STARTED = "discussion.started"
    MESSAGE_CREATED = "message.created"
    TOOL_REQUESTED = "tool.requested"
    TOOL_STARTED = "tool.started"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_RESOLVED = "approval.resolved"
    COST_RECORDED = "cost.recorded"


class RunEvent(_RuntimeContractModel):
    """One monotonically sequenced event within a run."""

    kind: EventKind | str
    sequence: int = Field(ge=1, le=2**63 - 1)
    run_id: UUID
    artifact: Artifact | None = None
    checkpoint: RuntimeCheckpoint | None = None
    reason: str | None = Field(default=None, repr=False, max_length=512)
    inputs: tuple[Artifact, ...] = Field(default=(), max_length=64)
    step_id: str | None = None
    actor: str | None = None
    message: str | None = Field(default=None, repr=False)
    payload: Mapping[str, JsonValue] = Field(default_factory=dict, repr=False)
    session_id: str | None = None
    participants: tuple[str, ...] = Field(default=(), max_length=8)
    tool_call_id: str | None = None
    tool_name: str | None = None
    approval_id: str | None = None
    action: str | None = None
    decision: Literal["approved", "rejected"] | None = None
    provider_id: str | None = None
    cost_usd: Decimal | None = Field(
        default=None,
        ge=0,
        le=Decimal(1000000),
        max_digits=13,
        decimal_places=6,
        allow_inf_nan=False,
    )
    currency: Literal["USD"] | None = None

    @classmethod
    def _preflight_contract(cls, payload: object) -> None:
        _preflight_checkpoint_carrier(payload, artifact_field="inputs")

    @field_validator("kind", mode="before")
    @classmethod
    def safe_kind(cls, value: object) -> EventKind | str:
        if isinstance(value, EventKind):
            return value
        if type(value) is not str or re.fullmatch(
            r"[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,31}", value
        ) is None:
            raise ValueError("event kind must be a safe namespaced identifier")
        try:
            return EventKind(value)
        except ValueError:
            return value

    @field_validator("sequence")
    @classmethod
    def strict_sequence(cls, value: int) -> int:
        if type(value) is not int:
            raise TypeError("sequence must be an integer")
        return value

    @field_validator("reason")
    @classmethod
    def safe_reason(cls, value: str | None) -> str | None:
        if value is not None:
            _safe_free_text(value, name="event reason", max_bytes=512)
        return value

    @field_validator(
        "step_id",
        "actor",
        "session_id",
        "tool_call_id",
        "tool_name",
        "approval_id",
        "action",
        "provider_id",
    )
    @classmethod
    def safe_optional_identifier(cls, value: str | None) -> str | None:
        if value is not None:
            return _safe_identifier(value, name="event identifier")
        return value

    @field_validator("message")
    @classmethod
    def safe_message(cls, value: str | None) -> str | None:
        if value is not None:
            return _safe_free_text(value, name="event message", max_bytes=65_536)
        return value

    @field_validator("payload", mode="before")
    @classmethod
    def validate_payload(cls, value: object) -> object:
        return _strict_json_input(_freeze_object(value, name="event payload"))

    @field_validator("participants", mode="before")
    @classmethod
    def freeze_participants(cls, value: object) -> tuple[str, ...]:
        if not isinstance(value, list | tuple):
            raise TypeError("participants must be a list or tuple")
        result = tuple(value)
        if not all(type(item) is str and _SAFE_ID.fullmatch(item) is not None for item in result):
            raise ValueError("participants must contain safe identifiers")
        if len(set(result)) != len(result):
            raise ValueError("participants must be unique")
        return cast(tuple[str, ...], result)

    @field_validator("cost_usd", mode="before")
    @classmethod
    def bounded_cost_input(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        if type(value) is bool:
            raise ValueError("cost_usd must be a bounded decimal")
        text: str
        if type(value) is bytes:
            if len(value) > 32:
                raise ValueError("cost_usd must be a bounded decimal")
            try:
                text = value.decode("ascii")
            except UnicodeDecodeError:
                raise ValueError("cost_usd must be a bounded decimal") from None
        elif type(value) in {Decimal, int, float, str}:
            text = str(value)
        else:
            raise ValueError("cost_usd must be a bounded decimal")
        if len(text) > 32 or re.fullmatch(r"(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,6})?", text) is None:
            raise ValueError("cost_usd must be a bounded decimal")
        number = Decimal(text)
        if not number.is_finite():  # pragma: no cover - excluded by lexical grammar
            raise ValueError("cost_usd must be finite")
        return Decimal(0) if number.is_zero() else number.normalize()

    @field_validator("inputs", mode="before")
    @classmethod
    def freeze_inputs(cls, value: object) -> tuple[Artifact, ...]:
        if not isinstance(value, list | tuple):
            raise TypeError("event inputs must be a list or tuple")
        return tuple(value)

    @model_validator(mode="after")
    def event_invariants(self) -> RunEvent:
        object.__setattr__(self, "payload", _freeze_object(self.payload, name="event payload"))
        if _contains_sensitive_key(self.payload):
            raise ValueError("event payload contains sensitive data")
        if (any(key.startswith("gateway_scope_") for key in self.payload)
                or self.payload.keys() & _CAPACITY_DIAGNOSTIC_ENUMS.keys()):
            if self.kind not in {EventKind.STEP_FAILED, EventKind.RUNTIME_FAILED, EventKind.RUNTIME_CANCELLED}:
                raise ValueError("gateway scope diagnostic event kind is invalid")
            if self.kind is EventKind.RUNTIME_CANCELLED and (
                self.reason is not None
                or set(self.payload) - _GATEWAY_SCOPE_DIAGNOSTIC_KEYS - _CAPACITY_DIAGNOSTIC_ENUMS.keys()
            ):
                raise ValueError("cancelled gateway scope diagnostic fields are invalid")
            _validate_gateway_scope_diagnostic(self.payload)
        if self.kind is EventKind.ARTIFACT_CREATED:
            if self.artifact is None or self.checkpoint is not None or self.reason is not None:
                raise ValueError("artifact.created requires only an artifact")
        elif self.kind is EventKind.CHECKPOINT_SAVED:
            if self.checkpoint is None or self.artifact is not None or self.reason is not None:
                raise ValueError("checkpoint.saved requires only a checkpoint")
            if self.checkpoint.run_id != self.run_id:
                raise ValueError("checkpoint event run_id mismatch")
        elif self.kind is EventKind.RUNTIME_FAILED:
            if self.reason is None or self.artifact is not None or self.checkpoint is not None:
                raise ValueError("runtime.failed requires only a reason")
            if self.payload:
                _validate_failure_diagnostic(self.payload)
        elif self.kind in {EventKind.MODEL_STARTED, EventKind.RUNTIME_CANCELLED}:
            if self.artifact is not None or self.checkpoint is not None:
                raise ValueError("event kind forbids artifact and checkpoint")
            if self.kind is EventKind.MODEL_STARTED and (self.reason is not None or self.inputs):
                raise ValueError("model.started forbids reason and inputs")
        elif self.kind is EventKind.RUNTIME_COMPLETED and (
            self.artifact is not None or self.checkpoint is not None
        ):
            raise ValueError("runtime.completed forbids artifact and checkpoint")
        if self.kind in {
            EventKind.ARTIFACT_CREATED,
            EventKind.CHECKPOINT_SAVED,
            EventKind.RUNTIME_FAILED,
        } and self.inputs:
            raise ValueError("event kind forbids inputs")
        step_kinds = {
            EventKind.STEP_STARTED,
            EventKind.STEP_COMPLETED,
            EventKind.STEP_FAILED,
            EventKind.STEP_RETRYING,
        }
        if self.kind in step_kinds and (self.step_id is None or self.actor is None):
            raise ValueError("step events require step_id and actor")
        if self.kind in {EventKind.STEP_FAILED, EventKind.TOOL_FAILED} and self.reason is None:
            raise ValueError("failed events require a reason")
        if self.kind is EventKind.MESSAGE_CREATED and (
            self.actor is None or self.message is None
        ):
            raise ValueError("message.created requires actor and message")
        if self.kind is EventKind.REVIEW_COMPLETED and (
            self.actor is None
            or not self.inputs
            or self.payload.get("verdict") not in {"approve", "revise", "reject"}
        ):
            raise ValueError("review.completed requires actor, inputs, and verdict")
        if self.kind is EventKind.DISCUSSION_STARTED and (
            self.actor is None
            or self.session_id is None
            or not 2 <= len(self.participants) <= 8
            or self.actor not in self.participants
        ):
            raise ValueError("discussion.started requires actor, session, and participants")
        tool_kinds = {
            EventKind.TOOL_REQUESTED,
            EventKind.TOOL_STARTED,
            EventKind.TOOL_COMPLETED,
            EventKind.TOOL_FAILED,
        }
        if self.kind in tool_kinds and (
            self.actor is None or self.tool_call_id is None or self.tool_name is None
        ):
            raise ValueError("tool events require actor, call id, and tool name")
        if self.kind in tool_kinds:
            allowed_tool_keys = _SAFE_TOOL_EVENT_PAYLOAD_KEYS
            if self.kind is EventKind.TOOL_FAILED:
                diagnostic = {
                    key: value for key, value in self.payload.items() if key in _FAILURE_DIAGNOSTIC_KEYS
                }
                if diagnostic:
                    _validate_failure_diagnostic(diagnostic)
                allowed_tool_keys |= _FAILURE_DIAGNOSTIC_KEYS
            if set(self.payload) - allowed_tool_keys:
                raise ValueError("tool event payload contains unsafe keys")
        if self.kind is EventKind.TOOL_COMPLETED and self.artifact is None and not self.payload:
            raise ValueError("tool.completed requires an artifact or result payload")
        if self.kind is EventKind.APPROVAL_REQUESTED and (
            self.approval_id is None
            or self.actor is None
            or self.action is None
            or self.reason is None
            or self.decision is not None
        ):
            raise ValueError("approval.requested fields are inconsistent")
        if self.kind is EventKind.APPROVAL_RESOLVED and (
            self.approval_id is None
            or self.actor is None
            or self.decision is None
            or self.action is not None
            or self.reason is not None
        ):
            raise ValueError("approval.resolved fields are inconsistent")
        if self.kind is EventKind.COST_RECORDED and (
            self.actor is None
            or self.provider_id is None
            or self.cost_usd is None
            or not self.cost_usd.is_finite()
            or self.currency != "USD"
        ):
            raise ValueError("cost.recorded fields are inconsistent")
        specialized_present = any(
            (
                self.session_id is not None,
                bool(self.participants),
                self.tool_call_id is not None,
                self.tool_name is not None,
                self.approval_id is not None,
                self.action is not None,
                self.decision is not None,
                self.provider_id is not None,
                self.cost_usd is not None,
                self.currency is not None,
            )
        )
        present: set[str] = set()
        for name, is_present in (
            ("artifact", self.artifact is not None),
            ("checkpoint", self.checkpoint is not None),
            ("reason", self.reason is not None),
            ("inputs", bool(self.inputs)),
            ("step_id", self.step_id is not None),
            ("actor", self.actor is not None),
            ("message", self.message is not None),
            ("payload", bool(self.payload)),
            ("session_id", self.session_id is not None),
            ("participants", bool(self.participants)),
            ("tool_call_id", self.tool_call_id is not None),
            ("tool_name", self.tool_name is not None),
            ("approval_id", self.approval_id is not None),
            ("action", self.action is not None),
            ("decision", self.decision is not None),
            ("provider_id", self.provider_id is not None),
            ("cost_usd", self.cost_usd is not None),
            ("currency", self.currency is not None),
        ):
            if is_present:
                present.add(name)
        allowed_by_kind: dict[EventKind, frozenset[str]] = {
            EventKind.STEP_STARTED: frozenset({"step_id", "actor", "payload", "inputs"}),
            EventKind.STEP_COMPLETED: frozenset({"step_id", "actor", "payload", "inputs"}),
            EventKind.STEP_FAILED: frozenset({"step_id", "actor", "reason", "payload"}),
            EventKind.STEP_RETRYING: frozenset({"step_id", "actor", "reason", "payload"}),
            EventKind.REVIEW_COMPLETED: frozenset({"actor", "inputs", "payload"}),
            EventKind.DISCUSSION_STARTED: frozenset(
                {"actor", "session_id", "participants", "inputs", "payload"}
            ),
            EventKind.MESSAGE_CREATED: frozenset(
                {"actor", "session_id", "message", "inputs", "payload"}
            ),
            EventKind.TOOL_REQUESTED: frozenset(
                {"actor", "tool_call_id", "tool_name", "payload"}
            ),
            EventKind.TOOL_STARTED: frozenset(
                {"actor", "tool_call_id", "tool_name", "payload"}
            ),
            EventKind.TOOL_COMPLETED: frozenset(
                {"actor", "tool_call_id", "tool_name", "artifact", "payload"}
            ),
            EventKind.TOOL_FAILED: frozenset(
                {"actor", "tool_call_id", "tool_name", "reason", "payload"}
            ),
            EventKind.APPROVAL_REQUESTED: frozenset(
                {"actor", "approval_id", "action", "reason", "payload"}
            ),
            EventKind.APPROVAL_RESOLVED: frozenset(
                {"actor", "approval_id", "decision", "payload"}
            ),
            EventKind.COST_RECORDED: frozenset(
                {"actor", "provider_id", "cost_usd", "currency", "payload"}
            ),
        }
        if (
            isinstance(self.kind, EventKind)
            and self.kind in allowed_by_kind
            and present - allowed_by_kind[self.kind]
        ):
            raise ValueError("event carries fields unrelated to its kind")
        direct_allowed_by_kind: dict[EventKind, frozenset[str]] = {
            EventKind.MODEL_STARTED: frozenset({"actor", "message", "payload"}),
            EventKind.ARTIFACT_CREATED: frozenset({"artifact", "actor", "message", "payload"}),
            EventKind.CHECKPOINT_SAVED: frozenset({"checkpoint"}),
            EventKind.RUNTIME_COMPLETED: frozenset({"actor", "message", "payload", "inputs", "reason"}),
            EventKind.RUNTIME_FAILED: frozenset({"reason", "payload"}),
            EventKind.RUNTIME_CANCELLED: (
                frozenset({"payload"}) if self.payload.keys() & _GATEWAY_SCOPE_DIAGNOSTIC_KEYS
                else frozenset()
            ),
        }
        if (
            isinstance(self.kind, EventKind)
            and self.kind in direct_allowed_by_kind
            and present - direct_allowed_by_kind[self.kind]
        ):
            raise ValueError("direct runtime event carries fields unrelated to its kind")
        if self.artifact is not None and self.kind not in {
            EventKind.ARTIFACT_CREATED,
            EventKind.TOOL_COMPLETED,
        }:
            raise ValueError("only artifact.created may carry an artifact")
        if self.checkpoint is not None and self.kind is not EventKind.CHECKPOINT_SAVED:
            raise ValueError("only checkpoint.saved may carry a checkpoint")
        if self.message is not None and self.kind not in {
            EventKind.MESSAGE_CREATED,
            EventKind.MODEL_STARTED,
            EventKind.ARTIFACT_CREATED,
            EventKind.RUNTIME_COMPLETED,
        }:
            raise ValueError("only message.created may carry a message")
        if (
            isinstance(self.kind, str)
            and not isinstance(self.kind, EventKind)
            and (
                not self.payload
                or self.artifact is not None
                or self.checkpoint is not None
                or self.step_id is not None
                or self.actor is not None
                or self.message is not None
                or self.inputs
                or self.reason is not None
                or specialized_present
            )
        ):
            raise ValueError("extension events require payload and forbid direct objects")
        _preflight_checkpoint_carrier(self.to_payload(), artifact_field="inputs")
        return self

    def to_payload(self) -> dict[str, object]:
        return {
            "kind": self.kind.value if isinstance(self.kind, EventKind) else self.kind,
            "sequence": self.sequence,
            "run_id": str(self.run_id),
            "artifact": None if self.artifact is None else self.artifact.to_payload(),
            "checkpoint": None if self.checkpoint is None else self.checkpoint.to_payload(),
            "reason": self.reason,
            "inputs": [item.to_payload() for item in self.inputs],
            "step_id": self.step_id,
            "actor": self.actor,
            "message": self.message,
            "payload": _mutable_json(self.payload),
            "session_id": self.session_id,
            "participants": list(self.participants),
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "approval_id": self.approval_id,
            "action": self.action,
            "decision": self.decision,
            "provider_id": self.provider_id,
            "cost_usd": None if self.cost_usd is None else str(self.cost_usd),
            "currency": self.currency,
        }

    @model_serializer(mode="plain")
    def serialize_model(self) -> dict[str, object]:
        return self.to_payload()


class TaskContext(_RuntimeContractModel):
    """The only durable input accepted by an execution runtime."""

    run_id: UUID
    tenant_id: UUID
    execution_token: UUID | None = Field(default=None, repr=False, exclude=True)
    actor_id: UUID | None = None
    actor_role: Role | None = None
    mode: TaskMode
    request: str = Field(repr=False)
    instruction_context: InstructionContext | None = Field(default=None, repr=False, exclude=True)
    artifacts: tuple[Artifact, ...] = Field(default=(), max_length=64)
    checkpoint: RuntimeCheckpoint | None = Field(default=None, repr=False)
    routing_decision: Mapping[str, JsonValue] = Field(default_factory=dict, repr=False)
    timeout_seconds: float = Field(default=60.0, gt=0, le=3600, allow_inf_nan=False)
    token_budget: int = Field(default=16_384, ge=1, le=10_000_000)

    @classmethod
    def _preflight_contract(cls, payload: object) -> None:
        _preflight_checkpoint_carrier(payload, artifact_field="artifacts")

    @field_validator("instruction_context", mode="before")
    @classmethod
    def internal_instructions_only(cls, value: object) -> object:
        if value is not None and type(value) is not InstructionContext:
            raise ValueError("instruction context must come from the service loader")
        return value

    @field_validator("mode")
    @classmethod
    def executable_mode(cls, value: TaskMode) -> TaskMode:
        if value not in _EXECUTABLE_MODES:
            raise ValueError("task mode must be executable")
        return value

    @field_validator("request")
    @classmethod
    def safe_request(cls, value: str) -> str:
        return _safe_free_text(value, name="request", max_bytes=65_536)

    @field_validator("artifacts", mode="before")
    @classmethod
    def freeze_artifacts(cls, value: object) -> tuple[Artifact, ...]:
        if not isinstance(value, list | tuple):
            raise TypeError("artifacts must be a list or tuple")
        return tuple(value)

    @field_validator("routing_decision", mode="before")
    @classmethod
    def validate_routing_decision(cls, value: object) -> object:
        return _strict_json_input(_freeze_object(value, name="routing decision"))

    @field_validator("timeout_seconds")
    @classmethod
    def strict_timeout(cls, value: float) -> float:
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise TypeError("timeout must be a finite number")
        return float(value)

    @field_validator("token_budget")
    @classmethod
    def strict_budget(cls, value: int) -> int:
        if type(value) is not int:
            raise TypeError("token budget must be an integer")
        return value

    @model_validator(mode="after")
    def context_invariants(self) -> TaskContext:
        if self.instruction_context is not None and (
            self.instruction_context.run_id != self.run_id
            or self.instruction_context.tenant_id != self.tenant_id
        ):
            raise ValueError("instruction context run or tenant does not match")
        artifact_ids = [item.id for item in self.artifacts]
        if len(set(artifact_ids)) != len(artifact_ids):
            raise ValueError("task artifacts must be unique")
        if self.checkpoint is not None and (
            self.checkpoint.run_id != self.run_id
            or self.checkpoint.tenant_id != self.tenant_id
            or self.checkpoint.mode is not self.mode
        ):
            raise ValueError("checkpoint run, tenant, or mode does not match task context")
        _preflight_checkpoint_carrier(self.to_payload(), artifact_field="artifacts")
        return self

    def validated_internal_clone(self) -> TaskContext:
        public = TaskContext.from_payload(self.to_payload())
        values = {name: getattr(public, name) for name in TaskContext.model_fields}
        values["instruction_context"] = self.instruction_context
        values["execution_token"] = self.execution_token
        return TaskContext.model_validate(values, strict=True)

    def to_payload(self) -> dict[str, object]:
        return {
            "run_id": str(self.run_id),
            "tenant_id": str(self.tenant_id),
            "actor_id": None if self.actor_id is None else str(self.actor_id),
            "actor_role": None if self.actor_role is None else self.actor_role.value,
            "mode": self.mode.value,
            "request": self.request,
            "artifacts": [Artifact.to_payload(item) for item in self.artifacts],
            "routing_decision": _mutable_json(cast(JsonValue, self.routing_decision)),
            "checkpoint": None
            if self.checkpoint is None
            else RuntimeCheckpoint.to_payload(self.checkpoint),
            "timeout_seconds": self.timeout_seconds,
            "token_budget": self.token_budget,
        }

    @model_serializer(mode="plain")
    def serialize_model(self) -> dict[str, object]:
        return self.to_payload()


class ExecutionRuntime(Protocol):
    mode: TaskMode

    def run(self, context: TaskContext) -> AsyncIterator[RunEvent]: ...

    async def save_checkpoint(self) -> RuntimeCheckpoint: ...

    async def restore_checkpoint(self, checkpoint: RuntimeCheckpoint) -> None: ...

    async def cancel(self) -> None: ...


def validate_publication_checkpoint(
    runtime: object, checkpoint: RuntimeCheckpoint, context: TaskContext,
) -> None:
    """Delegate read-only validation to the actual execution, never rebuild it.

    This optional interface does not extend the legacy ExecutionRuntime protocol.
    Selected final-report publishers must implement it; wrappers forward only to
    their owned active child. It must not run, restore, or reserve any work.
    """
    validator = getattr(runtime, "validate_publication_checkpoint", None)
    if getattr(runtime, "mode", None) is not context.mode or not callable(validator):
        raise RuntimeContractError("native publication checkpoint validation unavailable")
    validator(checkpoint, context)


Artifact.__hash__ = None  # type: ignore[assignment]
RuntimeCheckpoint.__hash__ = None  # type: ignore[assignment]
RunEvent.__hash__ = None  # type: ignore[assignment]
TaskContext.__hash__ = None  # type: ignore[assignment]
