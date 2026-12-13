"""Bounded native Responses encoding and exact structured-result validation."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from enum import Enum
from typing import Any, Protocol, cast

from jsonschema import Draft202012Validator, SchemaError

from agent_hub.models.types import (
    Deployment,
    ModelRequest,
    ModelResponse,
    RejectedOutputEvidence,
    RejectedOutputReason,
    RejectedOutputStatus,
    RejectedUsageStatus,
    TokenUsage,
    ToolCall,
)

_LEGACY_INPUT_BYTES = 262_144
_ABSOLUTE_INPUT_BYTES = 2_097_152
_ABSOLUTE_OUTPUT_BYTES = 262_144
_LEGACY_OUTPUT_BYTES = 65_536
_BYTES_PER_OUTPUT_TOKEN = 8
_LEGACY_MESSAGE_COUNT = 64
_ABSOLUTE_MESSAGE_COUNT = 512
_MESSAGE_BUDGET_BYTES = 4_096
_LEGACY_TOOL_ARGUMENT_BYTES = 32_768
_ABSOLUTE_TOOL_ARGUMENT_BYTES = 524_288
_PROJECT_ZIP_INLINE_ARGUMENT_BYTES = 128_000
_PROJECT_ZIP_TOOL_NAMES = frozenset({"project.generate_zip", "project_generate_zip"})
_MAX_DEPTH = 64
_MAX_NODES = 16_384

logger = logging.getLogger(__name__)


class _RejectSite(Enum):
    GENERIC = "generic"
    TOP_STATUS = "top_status"
    TOP_ERROR = "top_error"
    TOP_INCOMPLETE = "top_incomplete"
    TOP_INCOMPLETE_DETAILS = "top_incomplete_details"
    OUTPUT_CONTAINER = "output_container"
    ITEM_TYPE = "item_type"
    MESSAGE_ROLE = "message_role"
    ITEM_ERROR = "item_error"
    ITEM_INCOMPLETE = "item_incomplete"
    ITEM_INCOMPLETE_DETAILS = "item_incomplete_details"
    ITEM_STATUS = "item_status"
    MESSAGE_STATUS = "message_status"
    MESSAGE_PHASE = "message_phase"
    MULTIPLE_FINAL = "multiple_final"
    MESSAGE_CONTENT_CONTAINER = "message_content_container"
    MESSAGE_CONTENT_TYPE = "message_content_type"
    REFUSAL = "refusal"
    MIXED_FINAL_TOOL = "mixed_final_tool"
    NO_FINAL = "no_final"
    INVALID_TOOL = "invalid_tool"
    TOOL_JSON = "tool_json"
    FINAL_JSON = "final_json"
    OUTPUT_LIMIT = "output_limit"
    USAGE_MISSING = "usage_missing"
    USAGE_INVALID = "usage_invalid"


class ResponsesContractError(ValueError):
    """Safe diagnostic without provider text, schema contents, or credentials."""

    def __init__(
        self, message: str, *, evidence: RejectedOutputEvidence | None = None,
        reject_site: _RejectSite = _RejectSite.GENERIC,
    ) -> None:
        if type(reject_site) is not _RejectSite:
            raise ValueError("Responses reject site is invalid")
        super().__init__(message)
        self.evidence = evidence
        self.reject_site = reject_site


class _RejectOutput(Protocol):
    def __call__(
        self, reason: RejectedOutputReason, *, status: RejectedOutputStatus = "unknown",
        final_text: str | None = None,
        reject_site: _RejectSite = _RejectSite.GENERIC,
    ) -> ResponsesContractError: ...


def _get(value: object, key: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(key)
    return getattr(value, key, None)


def _estimated_input_tokens(request: ModelRequest) -> int:
    encoded_bytes = 0
    for message in request.messages:
        if isinstance(message.content, str):
            encoded_bytes += len(message.content.encode("utf-8"))
        else:
            encoded_bytes += len(
                json.dumps(
                    message.content,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
    return max(1, (encoded_bytes + 3) // 4 + len(request.messages) * 8)


def _effective_output_tokens(deployment: Deployment, request: ModelRequest) -> int:
    limit = request.max_output_tokens
    if deployment.max_output_tokens is not None:
        limit = min(limit, deployment.max_output_tokens)
    if deployment.context_window_tokens is not None:
        available = deployment.context_window_tokens - _estimated_input_tokens(request)
        if available <= 0:
            raise ResponsesContractError("Responses input exceeds deployment context window")
        limit = min(limit, available)
    if limit <= 0:  # pragma: no cover - guarded by request and deployment contracts
        raise ResponsesContractError("Responses output capacity is unavailable")
    return limit


def _output_byte_limit(max_output_tokens: int) -> int:
    return min(
        _ABSOLUTE_OUTPUT_BYTES,
        max(_LEGACY_OUTPUT_BYTES, max_output_tokens * _BYTES_PER_OUTPUT_TOKEN),
    )


def _input_byte_limit(deployment: Deployment) -> int:
    if deployment.context_window_tokens is None:
        return _LEGACY_INPUT_BYTES
    return min(
        _ABSOLUTE_INPUT_BYTES,
        max(_LEGACY_INPUT_BYTES, deployment.context_window_tokens * 4),
    )


def _input_message_limit(deployment: Deployment) -> int:
    return min(
        _ABSOLUTE_MESSAGE_COUNT,
        max(_LEGACY_MESSAGE_COUNT, _input_byte_limit(deployment) // _MESSAGE_BUDGET_BYTES),
    )


def _tool_argument_byte_limit(request: ModelRequest, tool_name: str) -> int:
    dynamic_limit = min(
        _ABSOLUTE_TOOL_ARGUMENT_BYTES,
        max(
            _LEGACY_TOOL_ARGUMENT_BYTES,
            request.max_output_tokens * _BYTES_PER_OUTPUT_TOKEN,
        ),
    )
    if tool_name in _PROJECT_ZIP_TOOL_NAMES:
        return min(dynamic_limit, _PROJECT_ZIP_INLINE_ARGUMENT_BYTES)
    return dynamic_limit


def _plain_json(value: object, *, max_bytes: int = _LEGACY_INPUT_BYTES) -> Any:
    remaining = _MAX_NODES

    def walk(item: object, depth: int) -> Any:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > _MAX_DEPTH:
            raise ResponsesContractError("Responses JSON exceeds structural limit")
        if isinstance(item, Mapping):
            if not all(type(key) is str for key in item):
                raise ResponsesContractError("Responses JSON has invalid keys")
            return {key: walk(child, depth + 1) for key, child in item.items()}
        if isinstance(item, tuple | list):
            return [walk(child, depth + 1) for child in item]
        if item is None or type(item) in {str, bool, int}:
            return item
        if type(item) is float and math.isfinite(item):
            return item
        raise ResponsesContractError("Responses JSON has invalid values")

    result = walk(value, 0)
    if len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode()) > min(
        max_bytes, _ABSOLUTE_INPUT_BYTES
    ):
        raise ResponsesContractError("Responses JSON exceeds byte limit")
    return result


def _schema(
    request: ModelRequest, *, max_bytes: int = _LEGACY_INPUT_BYTES
) -> dict[str, Any]:
    if request.response_schema is None:
        raise ResponsesContractError("Responses request requires a schema")
    schema = _plain_json(request.response_schema.schema, max_bytes=max_bytes)

    def check(item: object) -> None:
        if isinstance(item, dict):
            # No resolver/network I/O and no silently ignored format assertions.
            if any(key in item for key in ("$ref", "$dynamicRef", "$recursiveRef", "format")):
                raise ResponsesContractError(
                    "Responses schema uses unsupported references or format"
                )
            if (
                "$schema" in item
                and item["$schema"] != "https://json-schema.org/draft/2020-12/schema"
            ):
                raise ResponsesContractError("Responses schema dialect is unsupported")
            for key in (
                "properties",
                "patternProperties",
                "$defs",
                "definitions",
                "dependentSchemas",
            ):
                children = item.get(key)
                if isinstance(children, dict):
                    for child in children.values():
                        check(child)
            for key in (
                "additionalProperties",
                "unevaluatedProperties",
                "propertyNames",
                "items",
                "unevaluatedItems",
                "contains",
                "not",
                "if",
                "then",
                "else",
                "contentSchema",
            ):
                check(item.get(key))
            for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
                children = item.get(key)
                if isinstance(children, list):
                    for child in children:
                        check(child)

    check(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ResponsesContractError("Responses schema is invalid") from None
    return cast(dict[str, Any], schema)


def response_create_kwargs(deployment: Deployment, request: ModelRequest) -> dict[str, object]:
    input_byte_limit = _input_byte_limit(deployment)
    schema = _schema(request, max_bytes=input_byte_limit)
    assert request.response_schema is not None
    if not 1 <= len(request.messages) <= _input_message_limit(deployment):
        raise ResponsesContractError("Responses input message count is invalid")
    messages: list[dict[str, object]] = []
    for message in request.messages:
        if type(message.content) is not str or message.role not in {"system", "user", "assistant"}:
            raise ResponsesContractError("Responses input combination is unsupported")
        messages.append({"role": message.role, "content": message.content})
    _plain_json(messages, max_bytes=input_byte_limit)
    if len(request.tools) > 128 or len({tool.name for tool in request.tools}) != len(request.tools):
        raise ResponsesContractError("Responses input tools are invalid")
    payload: dict[str, object] = {
        "model": deployment.request_model or deployment.provider_model,
        "input": messages,
        "max_output_tokens": _effective_output_tokens(deployment, request),
        "timeout": request.timeout_seconds,
        "stream": False,
        "store": False,
        "text": {
            "format": {
                "type": "json_schema",
                "name": request.response_schema.name,
                "schema": schema,
                "strict": True,
            }
        },
    }
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "name": tool.name,
                "description": tool.description,
                "parameters": _plain_json(tool.parameters, max_bytes=input_byte_limit),
            }
            for tool in request.tools
        ]
        payload["tool_choice"] = (
            {"type": "function", "name": request.required_tool}
            if request.required_tool is not None else "auto"
        )
    _plain_json(payload, max_bytes=input_byte_limit)
    return payload


def _loads(text: str, *, max_bytes: int) -> object:
    if len(text.encode()) > min(max_bytes, _ABSOLUTE_OUTPUT_BYTES):
        raise ResponsesContractError("Responses output exceeds byte limit")

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ResponsesContractError("Responses JSON contains duplicate keys")
            result[key] = value
        return result

    def reject_constant(_: str) -> object:
        raise ResponsesContractError("Responses JSON contains nonfinite values")

    try:
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=reject_constant)
        return _plain_json(value, max_bytes=max_bytes)
    except (ValueError, RecursionError, OverflowError):
        raise ResponsesContractError("Responses output is not bounded strict JSON") from None


def parse_response(response: object, request: ModelRequest) -> ModelResponse:
    raw_usage = _get(response, "usage")
    usage: TokenUsage | None = None
    usage_status: RejectedUsageStatus = "missing" if raw_usage is None else "invalid"
    counts = [_get(raw_usage, name) for name in ("input_tokens", "output_tokens", "total_tokens")]
    if (
        all(type(value) is int and value >= 0 for value in counts)
        and counts[0] + counts[1] == counts[2]
    ):
        usage = TokenUsage(*counts)
        usage_status = "known"

    def rejected(
        reason: RejectedOutputReason, *, status: RejectedOutputStatus = "unknown",
        final_text: str | None = None,
        reject_site: _RejectSite = _RejectSite.GENERIC,
    ) -> ResponsesContractError:
        error = ResponsesContractError(
            "Responses output rejected",
            evidence=RejectedOutputEvidence(
                final_text=final_text, usage=usage, usage_status=usage_status,
                status=status, reason=reason,
            ),
            reject_site=reject_site,
        )
        logger.warning("Responses output rejected reject_site=%s", error.reject_site.value)
        return error

    try:
        schema = _schema(request)
    except ResponsesContractError:
        raise rejected("configuration_error") from None
    try:
        return _parse_output(response, request, usage, schema, rejected)
    except ResponsesContractError as error:
        if error.evidence is not None:
            raise
        raise rejected("invalid_output", reject_site=error.reject_site) from None
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise rejected("invalid_output") from None


def _parse_output(
    response: object, request: ModelRequest, usage: TokenUsage | None,
    schema: dict[str, Any], rejected: _RejectOutput,
) -> ModelResponse:
    output_byte_limit = _output_byte_limit(request.max_output_tokens)
    if (
        _get(response, "status") != "completed"
        or _get(response, "error") is not None
        or _get(response, "incomplete_details") is not None
    ):
        if _get(response, "status") == "incomplete" and _get(response, "error") is None:
            raise rejected(
                "incomplete", status="incomplete", reject_site=_RejectSite.TOP_INCOMPLETE,
            )
        if _get(response, "error") is not None:
            site = _RejectSite.TOP_ERROR
        elif _get(response, "status") != "completed":
            site = _RejectSite.TOP_STATUS
        else:
            site = _RejectSite.TOP_INCOMPLETE_DETAILS
        raise rejected("invalid_output", reject_site=site)
    output = _get(response, "output")
    if not isinstance(output, list | tuple) or not 1 <= len(output) <= 128:
        raise ResponsesContractError(
            "Responses output items are invalid", reject_site=_RejectSite.OUTPUT_CONTAINER,
        )
    texts: list[str] = []
    calls: list[ToolCall] = []
    call_ids: set[str] = set()
    permitted_names = {tool.name for tool in request.tools}
    message_count = 0
    output_text_bytes = 0
    for item in output:
        kind = _get(item, "type")
        if kind not in {"reasoning", "message", "function_call"}:
            raise ResponsesContractError(
                "Responses output item type is unsupported", reject_site=_RejectSite.ITEM_TYPE,
            )
        if kind == "message" and _get(item, "role") != "assistant":
            raise rejected("invalid_output", reject_site=_RejectSite.MESSAGE_ROLE)
        if (
            _get(item, "error") is not None
            or _get(item, "incomplete_details") is not None
            or _get(item, "status") not in {None, "completed"}
        ):
            if _get(item, "status") == "incomplete" and _get(item, "error") is None:
                raise rejected(
                    "incomplete", status="incomplete", reject_site=_RejectSite.ITEM_INCOMPLETE,
                )
            if _get(item, "error") is not None:
                site = _RejectSite.ITEM_ERROR
            elif _get(item, "incomplete_details") is not None:
                site = _RejectSite.ITEM_INCOMPLETE_DETAILS
            else:
                site = _RejectSite.ITEM_STATUS
            raise rejected("invalid_output", reject_site=site)
        if kind == "reasoning":
            continue
        if kind == "message":
            if _get(item, "role") != "assistant" or _get(item, "status") != "completed":
                raise rejected("invalid_output", reject_site=_RejectSite.MESSAGE_STATUS)
            phase = _get(item, "phase")
            if phase is not None and (
                type(phase) is not str or phase not in {"commentary", "final_answer"}
            ):
                raise rejected("invalid_output", reject_site=_RejectSite.MESSAGE_PHASE)
            if phase != "commentary":
                message_count += 1
                if message_count > 1:
                    raise ResponsesContractError(
                        "Responses output has multiple final messages",
                        reject_site=_RejectSite.MULTIPLE_FINAL,
                    )
            content = _get(item, "content")
            if not isinstance(content, list | tuple) or not 1 <= len(content) <= 128:
                raise ResponsesContractError(
                    "Responses message content is invalid",
                    reject_site=_RejectSite.MESSAGE_CONTENT_CONTAINER,
                )
            for part in content:
                text = _get(part, "text")
                if _get(part, "type") == "refusal":
                    raise rejected(
                        "refusal", status="refused", reject_site=_RejectSite.REFUSAL,
                    )
                if _get(part, "type") != "output_text" or type(text) is not str:
                    raise ResponsesContractError(
                        "Responses output is refused or unsupported",
                        reject_site=_RejectSite.MESSAGE_CONTENT_TYPE,
                    )
                output_text_bytes += len(text.encode())
                if phase != "commentary":
                    texts.append(text)
        elif kind == "function_call":
            call_id, name, arguments = (_get(item, key) for key in ("call_id", "name", "arguments"))
            argument_limit = (
                _tool_argument_byte_limit(request, name) if type(name) is str else 0
            )
            unsolicited = (
                not permitted_names and request.required_tool is None
                and _get(item, "status") == "completed"
            )
            if (
                type(call_id) is not str
                or not call_id
                or len(call_id) > 256
                or call_id in call_ids
                or type(name) is not str
                or (name not in permitted_names and not unsolicited)
                or type(arguments) is not str
                or len(arguments.encode()) > argument_limit
                or _get(item, "status") not in {None, "completed"}
                or len(calls) >= 16
            ):
                raise rejected("invalid_tool", reject_site=_RejectSite.INVALID_TOOL)
            try:
                parsed = _loads(arguments, max_bytes=argument_limit)
                if not isinstance(parsed, dict):
                    raise ResponsesContractError("Responses tool arguments must be an object")
                calls.append(ToolCall(id=call_id, name=name, arguments=parsed))
            except (ValueError, TypeError):
                raise rejected("invalid_tool", reject_site=_RejectSite.TOOL_JSON) from None
            call_ids.add(call_id)
        else:
            raise ResponsesContractError(
                "Responses output item type is unsupported", reject_site=_RejectSite.ITEM_TYPE,
            )
    if output_text_bytes > output_byte_limit:
        raise rejected(
            "output_limit", status="completed", reject_site=_RejectSite.OUTPUT_LIMIT,
        )
    text = "".join(texts) if texts else None
    if request.required_tool is not None and (
        not calls or any(call.name != request.required_tool for call in calls)
    ):
        raise rejected("invalid_tool", reject_site=_RejectSite.INVALID_TOOL)
    if calls and texts:
        raise ResponsesContractError(
            "Responses output mixes final text and function calls",
            reject_site=_RejectSite.MIXED_FINAL_TOOL,
        )
    # Only a fully validated batch can prove completion. Unsolicited calls
    # remain private rejections and never reach the tool dispatcher.
    if calls and not permitted_names:
        raise rejected("invalid_tool", status="completed", reject_site=_RejectSite.INVALID_TOOL)
    if not calls:
        if text is None:
            raise ResponsesContractError(
                "Responses output has no final result", reject_site=_RejectSite.NO_FINAL,
            )
        try:
            instance = _loads(text, max_bytes=output_byte_limit)
        except ResponsesContractError:
            raise rejected(
                "invalid_json", status="completed", final_text=text,
                reject_site=_RejectSite.FINAL_JSON,
            ) from None
        if not Draft202012Validator(schema).is_valid(instance):
            raise rejected("schema_mismatch", status="completed", final_text=text)
    if usage is None:
        reason: RejectedOutputReason = (
            "usage_missing" if _get(response, "usage") is None else "usage_invalid"
        )
        raise rejected(
            reason, status="completed", final_text=text,
            reject_site=(
                _RejectSite.USAGE_MISSING if reason == "usage_missing" else _RejectSite.USAGE_INVALID
            ),
        )
    return ModelResponse(
        text=text,
        tool_calls=tuple(calls),
        usage=usage,
        provider_metadata={
            "api_protocol": "responses",
            "finish_reason": "tool_calls" if calls else "stop",
        },
    )
