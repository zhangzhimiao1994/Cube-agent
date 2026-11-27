from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath, PureWindowsPath
from typing import cast
from uuid import UUID

from agent_hub.harness.provider import NormalizedProviderEvent
from agent_hub.harness.types import HarnessToolCallRequest, JsonValue
from agent_hub.models.gateway import GatewayCompletion
from agent_hub.models.types import ToolCall, _require_safe_identifier
from agent_hub.runtime.contracts import RunEvent

_SENSITIVE_TEXT = re.compile(
    r"(?:api[_ -]?key|sk-[a-z0-9_-]{8,}|bearer\s+|authorization|password|secret|token)",
    re.IGNORECASE,
)
_MAX_PROFILE_ITEMS = 6
_MAX_PROFILE_TEXT = 160
_MAX_FILE_SUMMARY_ITEMS = 12
_MAX_FILE_SUMMARY_TEXT = 160
_PUBLIC_DELTA_PHASES = frozenset({"analysis", "draft", "final"})
_PUBLIC_FALLBACK_REASONS = frozenset(
    {
        "capacity_unavailable",
        "empty_response",
        "gateway_retryable",
        "transport_retryable",
    }
)
_PUBLIC_TOOL_RESULT_EVIDENCE_KEYS = frozenset(
    {
        "deliverable_quality",
        "agent_standard_verification",
        "discussion_trace",
        "plugin_contract",
    }
)
_SAFE_FILE_OPERATION_KINDS = frozenset(
    {
        "browser",
        "file_create",
        "file_edit",
        "file_read",
        "file_write",
        "generic",
        "terminal",
    }
)


def provider_events_to_run_events(
    events: Iterable[NormalizedProviderEvent],
    *,
    run_id: UUID,
    start_sequence: int,
) -> Iterable[RunEvent]:
    """Project normalized provider stream events onto the shared runtime event log."""

    sequence = start_sequence
    for event in events:
        if not isinstance(event, NormalizedProviderEvent):
            raise TypeError("provider events must be NormalizedProviderEvent values")
        payload = _provider_event_payload(event)
        if event.kind in {"model.fallback", "tool.requested"} and not payload:
            continue
        if event.kind == "tool.requested":
            tool_call_id = _safe_text(event.payload.get("id"))
            tool_name = _safe_text(event.payload.get("name"))
            if tool_call_id is not None and tool_name is not None:
                yield RunEvent(
                    kind=event.kind,
                    sequence=sequence,
                    run_id=run_id,
                    actor="provider",
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    payload=payload,
                )
                sequence += 1
                continue
        yield RunEvent(
            kind=event.kind,
            sequence=sequence,
            run_id=run_id,
            payload=payload,
        )
        sequence += 1


def harness_started_event(
    *,
    routing_decision: Mapping[str, object],
    run_id: UUID,
    start_sequence: int,
) -> RunEvent | None:
    """Project the selected harness profile into a public lifecycle event."""

    decision = routing_decision.get("harness_decision")
    if not isinstance(decision, Mapping):
        return None
    provider = _safe_text(decision.get("selected_provider"))
    model = _safe_text(decision.get("selected_model"))
    logical_model = _safe_text(decision.get("selected_logical_model"))
    mode = _safe_text(decision.get("mode"))
    requires_approval = decision.get("requires_approval")
    if (
        provider is None
        or model is None
        or logical_model is None
        or mode is None
        or type(requires_approval) is not bool
    ):
        return None
    return RunEvent(
        kind="harness.started",
        sequence=start_sequence,
        run_id=run_id,
        payload={
            "schema_version": 1,
            "phase": "started",
            "mode": mode,
            "provider": provider,
            "model": model,
            "logical_model": logical_model,
            "requires_approval": requires_approval,
            "capabilities": _safe_text_tuple(decision.get("capability_reasons")),
            "policy": _safe_text_tuple(decision.get("policy_reasons")),
            "context": _safe_text_tuple(decision.get("context_reasons")),
            "fallbacks": _safe_text_tuple(decision.get("fallbacks_considered")),
            "fallback_candidates": _safe_fallback_candidates(
                decision.get("fallback_candidates")
            ),
        },
    )


def gateway_completion_events(
    completion: GatewayCompletion,
    *,
    run_id: UUID,
    start_sequence: int,
    actor: str = "main_agent",
) -> Iterable[RunEvent]:
    """Project a completed non-streaming gateway response into harness events."""

    if not isinstance(completion, GatewayCompletion):
        raise TypeError("completion must be GatewayCompletion")
    yield RunEvent(
        kind="model.completed",
        sequence=start_sequence,
        run_id=run_id,
        payload=_completion_payload(completion, actor=actor),
    )


def _safe_text(value: object) -> str | None:
    if type(value) is not str:
        return None
    text = value.strip()
    if not text or _SENSITIVE_TEXT.search(text):
        return None
    if len(text) > _MAX_PROFILE_TEXT:
        return f"{text[:_MAX_PROFILE_TEXT]}..."
    return text


def _safe_text_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        return ()
    result: list[str] = []
    for item in value:
        text = _safe_text(item)
        if text is None:
            continue
        result.append(text)
        if len(result) >= _MAX_PROFILE_ITEMS:
            break
    return tuple(result)


def _safe_fallback_candidates(value: object) -> tuple[Mapping[str, str], ...]:
    if not isinstance(value, list | tuple):
        return ()
    result: list[Mapping[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        provider = _safe_text(item.get("provider"))
        model = _safe_text(item.get("model"))
        logical_model = _safe_text(item.get("logical_model"))
        reason = _safe_text(item.get("reason"))
        if provider is None or model is None or logical_model is None or reason is None:
            continue
        candidate = {
            "provider": provider,
            "model": model,
            "logical_model": logical_model,
            "reason": reason,
        }
        detail = _safe_text(item.get("detail"))
        if detail is not None:
            candidate["detail"] = detail
        result.append(candidate)
        if len(result) >= _MAX_PROFILE_ITEMS:
            break
    return tuple(result)


def _provider_event_payload(event: NormalizedProviderEvent) -> Mapping[str, JsonValue]:
    if event.kind in {"model.text_delta", "model.reasoning_delta"}:
        return _provider_delta_payload(event)
    if event.kind == "model.fallback":
        return _provider_fallback_payload(event)
    if event.kind != "tool.requested":
        return event.payload
    identifier = _safe_text(event.payload.get("id"))
    name = _safe_text(event.payload.get("name"))
    arguments = event.payload.get("arguments")
    if identifier is None or name is None or not isinstance(arguments, Mapping):
        return {}
    canonical_arguments = json.dumps(
        _mutable_json(arguments),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    argument_keys = tuple(sorted(key for key in arguments if isinstance(key, str)))
    safe_argument_keys = tuple(key for key in argument_keys if _safe_text(key) is not None)
    return {
        "argument_keys": safe_argument_keys,
        "argument_key_count": len(argument_keys),
        "redacted_argument_key_count": len(argument_keys) - len(safe_argument_keys),
        "argument_bytes": len(canonical_arguments),
    }


def _provider_fallback_payload(event: NormalizedProviderEvent) -> Mapping[str, JsonValue]:
    from_logical_model = _safe_identifier(event.payload.get("from_logical_model"))
    to_logical_model = _safe_identifier(event.payload.get("to_logical_model"))
    reason = _safe_identifier(event.payload.get("reason"))
    attempted_logical_models = _safe_identifier_tuple(
        event.payload.get("attempted_logical_models")
    )
    if (
        from_logical_model is None
        or to_logical_model is None
        or reason not in _PUBLIC_FALLBACK_REASONS
        or not attempted_logical_models
    ):
        return {}
    return {
        "schema_version": 1,
        "phase": "attempted",
        "from_logical_model": from_logical_model,
        "to_logical_model": to_logical_model,
        "reason": reason,
        "attempted_logical_models": attempted_logical_models,
    }


def _safe_identifier(value: object) -> str | None:
    if type(value) is not str:
        return None
    if _SENSITIVE_TEXT.search(value):
        return None
    try:
        _require_safe_identifier("provider event field", value)
    except ValueError:
        return None
    return value


def _safe_identifier_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        return ()
    result: list[str] = []
    for item in value:
        identifier = _safe_identifier(item)
        if identifier is None:
            continue
        result.append(identifier)
        if len(result) >= _MAX_PROFILE_ITEMS:
            break
    return tuple(result)


def _provider_delta_payload(event: NormalizedProviderEvent) -> Mapping[str, JsonValue]:
    text = event.payload.get("text")
    text_bytes = len(text.encode("utf-8")) if isinstance(text, str) else 0
    payload: dict[str, JsonValue] = {
        "schema_version": 1,
        "delta_kind": "reasoning" if event.kind == "model.reasoning_delta" else "visible_text",
        "text_bytes": text_bytes,
    }
    chunk_index = event.payload.get("chunk_index")
    if type(chunk_index) is int and chunk_index >= 0:
        payload["chunk_index"] = chunk_index
    phase = _safe_text(event.payload.get("phase"))
    if phase in _PUBLIC_DELTA_PHASES:
        payload["phase"] = phase
    return payload


def safe_tool_event_payload(
    *,
    name: str,
    status: str,
    arguments: Mapping[str, JsonValue] | None = None,
    result: Mapping[str, JsonValue] | None = None,
    sandbox: str | None = None,
    artifact_id: str | None = None,
    replay_safe: bool | None = None,
    failure_kind: str | None = None,
) -> Mapping[str, JsonValue]:
    if name == "project.inspect" and status == "succeeded" and result is not None:
        from agent_hub.capabilities.project_inspection import is_python_catalog_query_feedback

        if is_python_catalog_query_feedback(result):
            status = "rejected"
    payload: dict[str, JsonValue] = {
        "schema_version": 1,
        "status": status,
        "operation_kind": _tool_operation_kind(name),
    }
    if sandbox is not None:
        safe_sandbox = _safe_text(sandbox)
        if safe_sandbox is not None:
            payload["sandbox"] = safe_sandbox
    if replay_safe is not None:
        payload["replay_safe"] = replay_safe
    if arguments is not None:
        argument_keys = tuple(sorted(key for key in arguments if isinstance(key, str)))
        safe_argument_keys = tuple(key for key in argument_keys if _safe_text(key) is not None)
        payload.update(
            argument_keys=safe_argument_keys,
            argument_key_count=len(argument_keys),
            redacted_argument_key_count=len(argument_keys) - len(safe_argument_keys),
        )
        argument_bytes = _encoded_json_bytes(arguments)
        if argument_bytes is not None:
            payload["argument_bytes"] = argument_bytes
    if result is not None:
        for key in sorted(_PUBLIC_TOOL_RESULT_EVIDENCE_KEYS):
            value = result.get(key)
            if _is_public_evidence_mapping(value):
                payload[key] = value
        exit_code = result.get("exit_code")
        if type(exit_code) is int:
            payload["exit_code"] = exit_code
        stdout = result.get("stdout")
        stderr = result.get("stderr")
        output = result.get("output")
        if type(stdout) is str:
            payload["stdout_bytes"] = len(stdout.encode("utf-8"))
        if type(stderr) is str:
            payload["stderr_bytes"] = len(stderr.encode("utf-8"))
        if type(output) is str:
            payload["output_bytes"] = len(output.encode("utf-8"))
        elif type(stdout) is str or type(stderr) is str:
            payload["output_bytes"] = len(
                (
                    (stdout if type(stdout) is str else "")
                    + (stderr if type(stderr) is str else "")
                ).encode("utf-8")
            )
        truncated = result.get("truncated")
        if type(truncated) is bool:
            payload["truncated"] = truncated
        result_bytes = _encoded_json_bytes(result)
        if result_bytes is not None:
            payload["result_bytes"] = result_bytes
        workspace_files = _safe_file_summaries(result.get("workspace_files"))
        if workspace_files:
            payload["workspace_files"] = workspace_files
    if artifact_id is not None:
        safe_artifact_id = _safe_text(artifact_id)
        if safe_artifact_id is not None:
            payload["artifact_id"] = safe_artifact_id
    if failure_kind is not None:
        safe_failure_kind = _safe_text(failure_kind)
        if safe_failure_kind is not None:
            payload["failure_kind"] = safe_failure_kind
    return payload


def _is_public_evidence_mapping(value: object) -> bool:
    return isinstance(value, Mapping) and all(
        isinstance(key, str) and type(item) in {bool, str, int}
        for key, item in value.items()
    )


def _tool_operation_kind(name: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "_", name.casefold()).strip("_")
    if any(token in normalized for token in ("run_safe_command", "terminal", "shell", "exec")):
        return "terminal"
    if (
        normalized
        in {
            "document_generate_docx",
            "presentation_generate_pptx",
            "project_generate_zip",
            "project_preflight_architecture",
        }
        or any(token in normalized for token in ("generate_docx", "generate_pptx", "generate_zip", "preflight_architecture"))
    ):
        return "file_create"
    if any(token in normalized for token in ("edit", "write", "patch")):
        return "file_edit"
    if any(token in normalized for token in ("read", "context", "workspace")):
        return "file_read"
    if any(token in normalized for token in ("browser", "click", "screen")):
        return "browser"
    return "generic"


def _safe_file_summaries(value: object) -> tuple[Mapping[str, JsonValue], ...]:
    if not isinstance(value, list | tuple):
        return ()
    summaries: list[Mapping[str, JsonValue]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        summary = _safe_file_summary(item)
        if summary is None:
            continue
        summaries.append(summary)
        if len(summaries) >= _MAX_FILE_SUMMARY_ITEMS:
            break
    return tuple(summaries)


def _safe_file_summary(item: Mapping[object, object]) -> Mapping[str, JsonValue] | None:
    path = _safe_file_path(item.get("path"))
    filename = _safe_file_text(item.get("filename"))
    mime_type = _safe_file_text(item.get("mime_type"))
    size_bytes = item.get("size_bytes")
    if path is None:
        return None
    summary: dict[str, JsonValue] = {"path": path}
    if filename is not None:
        summary["filename"] = filename
    operation_kind = _safe_file_operation_kind(item.get("operation_kind"))
    if operation_kind is not None:
        summary["operation_kind"] = operation_kind
    if mime_type is not None:
        summary["mime_type"] = mime_type
    if type(size_bytes) is int and size_bytes >= 0:
        summary["size_bytes"] = size_bytes
    sha256 = _safe_sha256(item.get("sha256"))
    if sha256 is not None:
        summary["sha256"] = sha256
    download_url = _safe_download_url(item.get("download_url"))
    if download_url is not None:
        summary["download_url"] = download_url
    return summary


def _safe_file_operation_kind(value: object) -> str | None:
    if type(value) is not str:
        return None
    normalized = value.strip().casefold()
    if normalized in _SAFE_FILE_OPERATION_KINDS:
        return normalized
    return None


def _safe_file_text(value: object) -> str | None:
    if type(value) is not str:
        return None
    text = value.strip()
    if not text or len(text) > _MAX_FILE_SUMMARY_TEXT or _SENSITIVE_TEXT.search(text):
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in text):
        return None
    return text


def _safe_file_path(value: object) -> str | None:
    text = _safe_file_text(value)
    if text is None:
        return None
    normalized = text.replace("\\", "/")
    posix = PurePosixPath(normalized)
    if (
        posix.is_absolute()
        or PureWindowsPath(text).is_absolute()
        or normalized.startswith("/")
        or any(part in {"", ".", ".."} for part in posix.parts)
        or len(posix.parts) > 12
    ):
        return None
    return posix.as_posix()


def _safe_sha256(value: object) -> str | None:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        return None
    return value


def _safe_download_url(value: object) -> str | None:
    text = _safe_file_text(value)
    if text is None:
        return None
    if not text.startswith("/api/") or _SENSITIVE_TEXT.search(text):
        return None
    return text


def _encoded_json_bytes(value: Mapping[str, JsonValue]) -> int | None:
    try:
        encoded = json.dumps(
            _mutable_json(value),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return len(encoded)


def _mutable_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _mutable_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_mutable_json(item) for item in value]
    if isinstance(value, tuple):
        return [_mutable_json(item) for item in value]
    return value


def _completion_payload(
    completion: GatewayCompletion,
    *,
    actor: str,
) -> Mapping[str, JsonValue]:
    response = completion.response
    attempted_logical_models = completion.attempted_logical_models
    requested_logical_model = (
        attempted_logical_models[0] if attempted_logical_models else completion.logical_model
    )
    payload: dict[str, JsonValue] = {
        "actor": actor,
        "requested_logical_model": requested_logical_model,
        "logical_model": completion.logical_model,
        "deployment_id": completion.deployment_id,
        "provider_id": completion.provider_id,
        "provider_model": completion.provider_model,
        "cost_usd": None if completion.cost_usd is None else str(completion.cost_usd),
        "fallback_used": completion.fallback_used,
        "fallback_from_logical_model": completion.fallback_from_logical_model,
        "fallback_reason": completion.fallback_reason,
        "attempted_logical_models": attempted_logical_models,
        "fallback_attempt_count": max(0, len(attempted_logical_models) - 1),
        "text_bytes": 0 if response.text is None else len(response.text.encode("utf-8")),
        "tool_calls": tuple(_tool_call_payload(call) for call in response.tool_calls),
        "metadata": _safe_provider_metadata(response.provider_metadata),
    }
    if response.usage is not None:
        payload.update(
            {
                "input_tokens": response.usage.prompt_tokens,
                "output_tokens": response.usage.completion_tokens,
                "total_tokens": response.usage.total_tokens,
            }
        )
    return payload


def _tool_call_payload(call: ToolCall) -> Mapping[str, JsonValue]:
    request = HarnessToolCallRequest(
        run_id=UUID("00000000-0000-4000-8000-000000000000"),
        actor="model",
        tool_name=call.name,
        arguments=call.arguments,
        approval_required=True,
        sandbox="restricted",
        idempotency_key=call.id,
        call_id=call.id,
    )
    argument_bytes = _encoded_json_bytes(request.arguments)
    argument_keys = tuple(sorted(key for key in request.arguments if isinstance(key, str)))
    safe_argument_keys = tuple(key for key in argument_keys if _safe_text(key) is not None)
    payload: dict[str, JsonValue] = {
        "id": request.call_id,
        "name": request.tool_name,
        "argument_keys": safe_argument_keys,
        "argument_key_count": len(argument_keys),
        "redacted_argument_key_count": len(argument_keys) - len(safe_argument_keys),
    }
    if argument_bytes is not None:
        payload["argument_bytes"] = argument_bytes
    return payload


def _safe_provider_metadata(metadata: Mapping[str, object]) -> Mapping[str, JsonValue]:
    payload: dict[str, JsonValue] = {}
    for key, value in metadata.items():
        if type(key) is not str:
            continue
        if type(value) is str:
            if _safe_text(value) is None:
                continue
            payload[key] = value
            continue
        if type(value) in {int, float, bool}:
            payload[key] = cast(JsonValue, value)
    return payload


__all__ = [
    "gateway_completion_events",
    "harness_started_event",
    "provider_events_to_run_events",
]
