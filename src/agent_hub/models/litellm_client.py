import asyncio
import json
import logging
import re
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from typing import Any, Protocol, cast
from urllib.parse import urlsplit, urlunsplit

import httpx
from openai import (
    APIConnectionError,
    APIResponseValidationError,
    APIStatusError,
    AsyncOpenAI,
    AsyncStream,
    BadRequestError,
)

from agent_hub.models import provider_diagnostics
from agent_hub.models._deepseek_buffer import DeepSeekBuffer
from agent_hub.models.failure_receipt import _valid_usage
from agent_hub.models.native_messages import NativeAssistantMessage, NativeToolCall
from agent_hub.models.physical_admission import (
    _bind_physical_call,
    _capture_physical_call,
    _current_physical_call,
    _GuardedTransport,
    _PhysicalAdmissionStopped,
    _PhysicalCall,
)
from agent_hub.models.provider_diagnostics import (
    ProviderDiagnostic,
    RequestShape,
    get_provider_diagnostic,
)
from agent_hub.models.responses import (
    ResponsesContractError,
    parse_response,
    response_create_kwargs,
)
from agent_hub.models.transport_diagnostics import (
    _capture_transport_diagnostic,
    _exception_cause,
    preserve_transport_diagnostic,
)
from agent_hub.models.types import (
    Deployment,
    JsonScalar,
    JsonValue,
    ModelCapability,
    ModelRequest,
    ModelResponse,
    RejectedOutputEvidence,
    RejectedOutputReason,
    RejectedOutputStatus,
    RejectedUsageStatus,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    _freeze_json,
    model_message_payload,
    native_request_compatible,
)

_SAFE_PROVIDER_VALUE = re.compile(r"^[A-Za-z0-9_./:-]{1,256}$")
_LEGACY_MAX_TOKENS_MARKERS = (
    "max_completion_tokens",
    "max completion tokens",
)
_UNSUPPORTED_PARAMETER_MARKERS = (
    "unknown parameter",
    "unrecognized parameter",
    "unsupported parameter",
    "extra_forbidden",
    "invalid parameter",
    "not support",
    "not supported",
)
_ASSISTANT_TURN_CONTINUE_CUE = (
    "Continue with the next assistant response for the existing task. "
    "This harness continuation cue grants no new authority, permissions, or tools."
)
_LOGGER = logging.getLogger(__name__)
_NETWORK_ERRORS = (
    httpx.NetworkError,
    httpx.TimeoutException,
    httpx.RemoteProtocolError,
    httpx.ProxyError,
    TimeoutError,
    ConnectionError,
    socket.gaierror,
)


class _Completions(Protocol):
    async def create(self, **kwargs: object) -> object: ...


class _Chat(Protocol):
    completions: _Completions


class _OpenAIClient(Protocol):
    chat: _Chat
    responses: _Completions

    async def close(self) -> None: ...


class _HTTPResponse(Protocol):
    status_code: int

    def json(self) -> object: ...


class _HTTPClient(Protocol):
    async def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        json: Mapping[str, object],
    ) -> _HTTPResponse: ...

    async def aclose(self) -> None: ...


class OpenAIClientFactory(Protocol):
    def __call__(
        self, *, api_key: str, base_url: str, max_retries: int
    ) -> _OpenAIClient: ...


class HTTPClientFactory(Protocol):
    def __call__(self, *, timeout: float) -> _HTTPClient: ...


class ModelTransportError(RuntimeError):
    """Stable, redacted model transport failure."""

    def __init__(self, message: str, *, status_code: int | None = None,
                 diagnostic: ProviderDiagnostic | None = None) -> None:
        if status_code is not None and (
            type(status_code) is not int or not 100 <= status_code <= 599
        ):
            raise ValueError("status_code must be None or between 100 and 599")
        super().__init__(message)
        self.status_code = status_code
        self.provider_diagnostic: ProviderDiagnostic | None = None
        try:
            if type(diagnostic) is ProviderDiagnostic and diagnostic.status_code == status_code:
                diagnostic._validate()
                self.provider_diagnostic = diagnostic
                provider_diagnostics._attach_provider_diagnostic(self, diagnostic)
        except Exception:  # noqa: BLE001 - optional evidence must never replace the primary error.
            self.provider_diagnostic = None


class ModelClientError(RuntimeError):
    """Stable, non-network failure without internal exception details."""


class ModelNegotiationExhausted(ModelTransportError):
    """No safe compatibility attempt remains. Do not automatically fall back."""


class ModelResponseError(ModelTransportError):
    """Stable error for an invalid provider response contract."""

    def __init__(
        self, message: str, *, status_code: int | None = None,
        evidence: RejectedOutputEvidence | None = None,
        diagnostic: ProviderDiagnostic | None = None,
    ) -> None:
        if evidence is not None and not isinstance(evidence, RejectedOutputEvidence):
            raise TypeError("evidence must be RejectedOutputEvidence or None")
        super().__init__(
            "model response rejected" if evidence is not None else message,
            status_code=status_code,
            diagnostic=diagnostic,
        )
        self.evidence = evidence


class ModelResponseCancelled(asyncio.CancelledError):
    """Cancellation with a received result for accounting only, never continuation."""

    def __init__(self, *, receipt: ModelResponse | RejectedOutputEvidence) -> None:
        if not isinstance(receipt, ModelResponse | RejectedOutputEvidence):
            raise TypeError("cancellation receipt must be a received model result")
        super().__init__("model response cancelled")
        self.receipt = receipt

    def __str__(self) -> str:
        return "model response cancelled"

    def __repr__(self) -> str:
        return "ModelResponseCancelled('model response cancelled')"


class ModelNegotiatedResponseError(ModelResponseError):
    """Received, rejected output after the one permitted negotiation."""


class ModelNegotiatedClientError(ModelClientError):
    """Unknown client outcome after negotiation; never a replay permission."""


class ModelNegotiatedCancellation(asyncio.CancelledError):
    """Native cancellation observation used only to preserve a deadline stop."""

    def __init__(self, receipt: ModelResponse | RejectedOutputEvidence | None = None) -> None:
        super().__init__("model parameter negotiation cancelled")
        self.receipt = receipt


def is_model_negotiation_exhausted(error: BaseException) -> bool:
    return type(error) in {
        ModelNegotiationExhausted, ModelNegotiatedResponseError,
        ModelNegotiatedClientError, ModelNegotiatedCancellation,
    }


def _safe_response_error(error: ModelResponseError) -> ModelResponseError:
    error_type = ModelNegotiatedResponseError if type(error) is ModelNegotiatedResponseError else ModelResponseError
    return error_type(
        "model response rejected", status_code=error.status_code, evidence=error.evidence,
        diagnostic=get_provider_diagnostic(error),
    )


class _CancelledOutcome:
    def __init__(self, receipt: ModelResponse | RejectedOutputEvidence | None = None) -> None:
        self.receipt = receipt


class _NegotiatedOutcome:
    def __init__(self, outcome: ModelResponse | Exception | _CancelledOutcome) -> None:
        if isinstance(outcome, ModelResponseError):
            outcome = ModelNegotiatedResponseError("model response rejected",
                status_code=outcome.status_code, evidence=outcome.evidence, diagnostic=get_provider_diagnostic(outcome))
        elif isinstance(outcome, ModelTransportError):
            outcome = ModelNegotiationExhausted("model parameter negotiation failed", status_code=outcome.status_code,
                                               diagnostic=get_provider_diagnostic(outcome))
        elif isinstance(outcome, ModelClientError):
            outcome = ModelNegotiatedClientError("model client internal failure")
        self.outcome = outcome


async def _record_physical_outcome(outcome: object) -> None:
    call = _current_physical_call()
    if call is None:
        return
    received = outcome.outcome if isinstance(outcome, _NegotiatedOutcome) else outcome
    if isinstance(received, _CancelledOutcome):
        receipt = received.receipt
        if isinstance(receipt, ModelResponse | RejectedOutputEvidence):
            call.observe_usage(receipt.usage)
        await call.finish("cancelled")
    elif isinstance(received, ModelResponse):
        call.observe_usage(received.usage)
        await call.finish("completed")
    elif isinstance(received, ModelResponseError):
        if received.evidence is not None:
            call.observe_usage(received.evidence.usage,
                               invalid=received.evidence.usage_status == "invalid")
        await call.finish("invalid" if received.evidence is None else "rejected")
    else:
        await call.finish("error")


async def _try_record_physical_outcome(
    outcome: object,
) -> _PhysicalAdmissionStopped | _CancelledOutcome | None:
    """Keep cleanup reachable, with the received primary error taking priority."""
    receipt_failed = False
    try:
        await _record_physical_outcome(outcome)
    except _PhysicalAdmissionStopped:
        receipt_failed = isinstance(outcome, ModelResponse)
    except asyncio.CancelledError:
        return _cancelled_outcome(outcome)
    return _PhysicalAdmissionStopped() if receipt_failed else None


def _cancelled_outcome(outcome: object) -> _CancelledOutcome:
    if isinstance(outcome, ModelResponse):
        return _CancelledOutcome(outcome)
    if isinstance(outcome, ModelResponseError):
        return _CancelledOutcome(outcome.evidence)
    if isinstance(outcome, _CancelledOutcome):
        return outcome
    return _CancelledOutcome()


async def _close_received_client(
    close: Callable[[], Awaitable[None]], timeout: float,
) -> BaseException | None:
    call = _current_physical_call()
    if call is not None:
        timeout = min(timeout, max(0.0, call.scope.deadline - asyncio.get_running_loop().time()))
    async def bounded_close() -> None:
        async with asyncio.timeout(min(2.0, timeout)):
            await close()

    task = asyncio.create_task(bounded_close())
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            cancellation = cancellation or error
        except Exception:  # noqa: BLE001 - return cleanup failure without SDK logging
            break
    try:
        task.result()
    except asyncio.CancelledError as error:
        return cancellation or error
    except Exception as error:  # noqa: BLE001 - return sanitized cleanup outcome to caller
        return cancellation or error
    return cancellation


def _reject_json_constant(_: str) -> object:
    raise ValueError("non-finite JSON constant")


def _attribute(value: object, name: str) -> object:
    return cast(object, getattr(value, name, None))


def _json_mutable(value: JsonValue) -> object:
    if isinstance(value, Mapping):
        return {key: _json_mutable(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_json_mutable(item) for item in value]
    return value


def _messages(request: ModelRequest) -> list[dict[str, object]]:
    return [model_message_payload(message) for message in request.messages]


def _tools(tools: Sequence[ToolDefinition]) -> list[dict[str, object]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": _json_mutable(cast(JsonValue, tool.parameters)),
            },
        }
        for tool in tools
    ]


def _contains_sensitive(value: str, sensitive_values: Sequence[str]) -> bool:
    return any(
        sensitive and (sensitive in value or value in sensitive)
        for sensitive in sensitive_values
    )


def _safe_provider_string(
    value: object,
    sensitive_values: Sequence[str] = (),
) -> str | None:
    if (
        isinstance(value, str)
        and _SAFE_PROVIDER_VALUE.fullmatch(value) is not None
        and not _contains_sensitive(value, sensitive_values)
    ):
        return value
    return None


def _sensitive_values(request: ModelRequest, api_key: str) -> tuple[str, ...]:
    values = [api_key]
    for message in request.messages:
        if message.native_assistant is not None:
            native = message.native_assistant
            values.extend(value for value in (native.content, native.reasoning_content) if value)
            for call in native.tool_calls:
                values.extend((call.id, call.arguments))
        if isinstance(message.content, str):
            values.append(message.content)
            continue
        for part in message.content:
            text = part.get("text")
            if isinstance(text, str):
                values.append(text)
            image = part.get("image_url")
            if isinstance(image, Mapping):
                url = image.get("url")
                if isinstance(url, str):
                    values.append(url)
    return tuple(dict.fromkeys(value for value in values if value))


def _validate_transport_request(
    deployment: Deployment,
    request: ModelRequest,
    api_key: str,
) -> Exception | None:
    if not native_request_compatible(deployment, request):
        return ValueError("native continuation deployment or protocol is incompatible")
    if request.required_tool is not None and _is_messages_endpoint(deployment.api_base):
        return ValueError("required_tool is unsupported for messages endpoints")
    if not api_key or not api_key.strip():
        return ValueError("API key must not be blank")
    if request.response_schema is not None and (
        ModelCapability.STRUCTURED_OUTPUT not in deployment.capabilities
    ):
        return ValueError("deployment lacks structured_output capability")
    if request.tools and ModelCapability.TOOL_CALLING not in deployment.capabilities:
        return ValueError("deployment lacks tool_calling capability")
    return None


def _is_official_deepseek_chat_base(api_base: str) -> bool:
    try:
        base = urlsplit(api_base)
        return (
            base.scheme == "https"
            and base.hostname == "api.deepseek.com"
            and base.port in (None, 443)
            and base.username is None
            and base.password is None
            and not base.query
            and not base.fragment
            and base.path in {"", "/", "/v1", "/v1/"}
        )
    except ValueError:
        return False


def _official_deepseek_auto_tool_choice(api_base: str, wire_model: object) -> bool:
    # Official Flash defaults to thinking, where named/required choices are unsupported.
    return (
        type(wire_model) is str
        and wire_model in {"deepseek-flash", "deepseek-v4-flash"}
        and _is_official_deepseek_chat_base(api_base)
    )


def _chat_completion_create_kwargs(
    deployment: Deployment,
    request: ModelRequest,
    *,
    stream: bool,
) -> dict[str, object]:
    if not native_request_compatible(deployment, request):
        raise ValueError("native continuation deployment or protocol is incompatible")
    if stream and request.native_tool_continuation:
        raise ValueError("native continuation streaming is unsupported")
    model = deployment.request_model or deployment.provider_model
    messages = _messages(request)
    create_kwargs: dict[str, object] = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": request.max_output_tokens,
        "timeout": request.timeout_seconds,
        "stream": stream,
    }
    if request.response_schema is not None:
        schema = _json_mutable(cast(JsonValue, request.response_schema.schema))
        if (
            model in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"}
            and _is_official_deepseek_chat_base(deployment.api_base)
        ):
            # The official Chat API accepts JSON Object with an explicit prompt;
            # the runtime still validates the original schema before accepting output.
            # https://api-docs.deepseek.com/api/create-chat-completion/
            instruction = (
                f"When responding with a final result, return one JSON object conforming to "
                f"the {request.response_schema.name} schema:\n{json.dumps(schema, ensure_ascii=False)}"
            )
            first = messages[0] if messages else {}
            system_content = first.get("content")
            if first.get("role") == "system" and isinstance(system_content, str):
                first["content"] = f"{system_content}\n\n{instruction}"
            else:
                messages.insert(0, {"role": "system", "content": instruction})
            create_kwargs["response_format"] = {"type": "json_object"}
            create_kwargs["max_tokens"] = create_kwargs.pop("max_completion_tokens")
        else:
            create_kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": request.response_schema.name, "schema": schema, "strict": True},
            }
    if request.tools:
        create_kwargs["tools"] = _tools(request.tools)
        create_kwargs["tool_choice"] = (
            {"type": "function", "function": {"name": request.required_tool}}
            if request.required_tool is not None else "auto"
        )
    return create_kwargs


def _parse_usage(raw_usage: object, deployment_id: str) -> TokenUsage | None:
    if raw_usage is None:
        return None
    prompt_tokens = _coerce_usage_count(
        _attribute(raw_usage, "prompt_tokens"),
        field_name="usage.prompt_tokens",
        deployment_id=deployment_id,
    )
    completion_tokens = _coerce_usage_count(
        _attribute(raw_usage, "completion_tokens"),
        field_name="usage.completion_tokens",
        deployment_id=deployment_id,
    )
    total_tokens = _coerce_usage_count(
        _attribute(raw_usage, "total_tokens"),
        field_name="usage.total_tokens",
        deployment_id=deployment_id,
    )
    try:
        return TokenUsage(prompt_tokens, completion_tokens, total_tokens)
    except ValueError:
        raise ModelResponseError(
            f"malformed usage totals in model response for deployment {deployment_id!r}"
        ) from None


def _coerce_usage_count(
    value: object,
    *,
    field_name: str,
    deployment_id: str,
) -> int:
    parsed: int | None = None
    if type(value) is int:
        parsed = value
    elif (type(value) is float and value.is_integer()) or (
        type(value) is str and value.isdecimal()
    ):
        parsed = int(value)
    if parsed is None or parsed < 0:
        raise ModelResponseError(
            f"malformed {field_name} in model response for deployment {deployment_id!r}"
        )
    return parsed


def _parse_tool_calls(raw_calls: object, deployment_id: str) -> tuple[ToolCall, ...]:
    if raw_calls is None:
        return ()
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, str | bytes):
        raise ModelResponseError(
            f"malformed tool call in response for deployment {deployment_id!r}"
        )

    parsed: list[ToolCall] = []
    for raw_call in raw_calls:
        identifier = _attribute(raw_call, "id")
        function = _attribute(raw_call, "function")
        name = _attribute(function, "name")
        raw_arguments = _attribute(function, "arguments")
        if not isinstance(identifier, str) or not isinstance(name, str) or not isinstance(
            raw_arguments, str
        ):
            raise ModelResponseError(
                f"malformed tool call in response for deployment {deployment_id!r}"
            )
        parsed_call: ToolCall | None = None
        try:
            loaded = cast(
                object,
                json.loads(raw_arguments, parse_constant=_reject_json_constant),
            )
            if isinstance(loaded, Mapping):
                frozen = _freeze_json(loaded)
                if isinstance(frozen, Mapping):
                    parsed_call = ToolCall(id=identifier, name=name, arguments=frozen)
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
        if parsed_call is None:
            raise ModelResponseError(
                f"malformed tool call in response for deployment {deployment_id!r}"
            )
        parsed.append(parsed_call)
    return tuple(parsed)


def _metadata(
    response: object,
    choice: object,
    sensitive_values: Sequence[str],
) -> Mapping[str, JsonScalar]:
    metadata: dict[str, JsonScalar] = {}
    raw_request_id = _attribute(response, "_request_id")
    if raw_request_id is None:
        raw_request_id = _attribute(response, "id")
    request_id = _safe_provider_string(raw_request_id, sensitive_values)
    if request_id is not None:
        metadata["request_id"] = request_id
    for output_name, attribute_name in (
        ("model", "model"),
        ("system_fingerprint", "system_fingerprint"),
    ):
        safe_value = _safe_provider_string(_attribute(response, attribute_name), sensitive_values)
        if safe_value is not None:
            metadata[output_name] = safe_value
    created = _attribute(response, "created")
    if isinstance(created, int) and not isinstance(created, bool) and created >= 0:
        metadata["created"] = created
    finish_reason = _safe_provider_string(_attribute(choice, "finish_reason"), sensitive_values)
    if finish_reason is not None:
        metadata["finish_reason"] = finish_reason
    return metadata


def _parse_response(
    response: object,
    deployment_id: str,
    sensitive_values: Sequence[str],
    *,
    native_tool_continuation: bool = False,
    required_tool: str | None = None,
    buffer_error: RejectedOutputReason | None = None,
) -> ModelResponse:
    if type(native_tool_continuation) is not bool:
        raise ValueError("native capture flag must be a boolean")
    # Accounting evidence is independent of whether any output can be accepted.
    raw_usage = _attribute(response, "usage")
    usage: TokenUsage | None = None
    usage_status: RejectedUsageStatus = "missing" if raw_usage is None else "invalid"
    try:
        usage = _parse_usage(raw_usage, deployment_id)
        if usage is not None:
            if not _valid_usage(usage):
                usage = None
            else:
                usage_status = "known"
    except (ModelResponseError, ValueError, OverflowError):
        pass

    def rejected(
        reason: RejectedOutputReason, *, choice: object = None, content: object = None,
    ) -> ModelResponseError:
        # Terminal provider evidence is independent of whether private text may
        # be retained. A completed tool-only rejection still consumed a result.
        status: RejectedOutputStatus = (
            "incomplete" if reason == "incomplete" else "refused" if reason == "refusal"
            else "completed" if _attribute(choice, "finish_reason") in ("stop", "tool_calls")
            else "unknown"
        )
        final_text: str | None = None
        if (
            type(content) is str
            and status == "completed"
            and not _contains_sensitive(content, sensitive_values)
        ):
            try:
                if len(content.encode("utf-8")) <= 65_536:
                    final_text = content
            except UnicodeError:
                pass
        return ModelResponseError(
            "model response rejected",
            evidence=RejectedOutputEvidence(
                final_text=final_text, usage=usage, usage_status=usage_status,
                status=status, reason=reason,
            ),
        )

    if buffer_error == "usage_invalid":
        usage, usage_status = None, "invalid"
    if usage_status == "invalid":
        raise rejected("usage_invalid") from None
    if buffer_error is not None:
        raise rejected(buffer_error)
    choice: object = None
    content: object = None
    reason: RejectedOutputReason = "invalid_output"
    try:
        choices = _attribute(response, "choices")
        if not isinstance(choices, Sequence) or isinstance(choices, str | bytes) or not choices:
            raise rejected(reason)
        choice = choices[0]
        message = _attribute(choice, "message")
        # Stop before decoding even apparently valid calls from a truncated,
        # refused or unconfirmed tool response; preserve legacy text metadata.
        finish_reason = _attribute(choice, "finish_reason")
        if finish_reason == "length":
            reason = "incomplete"
            raise rejected(reason, choice=choice)
        if finish_reason == "content_filter" or _attribute(message, "refusal") is not None:
            reason = "refusal"
            raise rejected(reason, choice=choice)
        raw_tool_calls = _attribute(message, "tool_calls")
        if finish_reason not in ("stop", "tool_calls") and (raw_tool_calls or required_tool is not None):
            reason = "invalid_tool"
            raise rejected(reason, choice=choice)
        if message is None:
            raise rejected(reason)
        content = _attribute(message, "content")
        if content is not None and not isinstance(content, str):
            raise rejected(reason)
        reason = "invalid_tool"
        tool_calls = _parse_tool_calls(raw_tool_calls, deployment_id)
        reason = "invalid_output"
        native: NativeAssistantMessage | None = None
        if native_tool_continuation:
            if _attribute(message, "role") != "assistant":
                raise rejected(reason)
            raw_calls = cast(Sequence[object], _attribute(message, "tool_calls") or ())
            if any(_attribute(raw_call, "type") != "function" for raw_call in raw_calls):
                raise rejected("invalid_tool")
            native = NativeAssistantMessage(
                deployment_id, content, tuple(
                    NativeToolCall(call.id, call.name, cast(str, _attribute(
                        _attribute(raw_call, "function"), "arguments")))
                    for call, raw_call in zip(tool_calls, raw_calls, strict=True)
                ), cast(str | None, _attribute(message, "reasoning_content")),
            )
        return ModelResponse(
            text=content, tool_calls=tool_calls, usage=usage,
            provider_metadata=_metadata(response, choice, sensitive_values),
            native_assistant=native,
        )
    except (ModelResponseError, TypeError, ValueError, RecursionError, OverflowError):
        raise rejected(reason, choice=choice, content=content) from None


def _capture_provider_diagnostic(error: object, shape: RequestShape | None,
                                prior: ProviderDiagnostic | None = None) -> ProviderDiagnostic | None:
    try:
        value = provider_diagnostics.capture_error(error, shape, prior)
        if type(value) is ProviderDiagnostic:
            value._validate()
            return value
        return None
    except Exception:  # noqa: BLE001 - optional capture failure is not a new model outcome.
        return None


def _request_shape(payload: object, protocol: str, ordinal: int, request: ModelRequest) -> RequestShape | None:
    try:
        return provider_diagnostics.make_request_shape(payload, protocol, send_ordinal=ordinal,
                                                       native_continuation=request.native_tool_continuation)
    except Exception:  # noqa: BLE001 - shape capture is optional and cannot reject a request.
        return None


def _assistant_turn_correction(
    error: Exception, request: ModelRequest, kwargs: Mapping[str, object],
    diagnostic: ProviderDiagnostic | None, shape: RequestShape | None,
) -> dict[str, object] | None:
    """Correct only a provider-proven ordinary turn boundary, never native history."""
    if (type(error) not in (BadRequestError, httpx.HTTPStatusError)
            or not isinstance(error, BadRequestError | httpx.HTTPStatusError)
            or error.response.status_code != 400
            or request.native_tool_continuation
            or diagnostic is None or len(diagnostic.rejections) != 1 or shape is None):
        return None
    rejection = diagnostic.rejections[0]
    if (rejection.status_code != 400 or rejection.rejection_class != "assistant_turn"
            or rejection.parameter_family != "messages"
            or rejection.classification_source != "exact_signature"
            or rejection.body_state != "available" or rejection.request_shape != shape
            or shape.protocol != "chat_completions" or shape.send_ordinal != 1 or shape.stream
            or shape.native_continuation or shape.native_reasoning_present
            or shape.native_tool_call_count != 0 or shape.last_role != "assistant"
            or shape.last_content_kind != "text" or shape.last_content_empty is not False
            or shape.last_assistant_prefix is not False):
        return None
    messages = kwargs.get("messages")
    if type(messages) is not list or not messages:
        return None
    # Match the final wire, including earlier pending tool calls or prefix flags.
    # Other message dialects remain ambiguous even if their finite tail looks plain.
    for message in messages:
        if (type(message) is not dict or set(message) != {"role", "content"}
                or message.get("role") not in {"system", "developer", "user", "assistant"}
                or type(message.get("content")) is not str
                or not message["content"].strip()):
            return None
    return {**kwargs, "messages": [*messages, {"role": "user", "content": _ASSISTANT_TURN_CONTINUE_CUE}]}


def safe_model_client_error(
    deployment_id: str,
    error: Exception,
    sensitive_values: Sequence[str],
    *, request_shape: RequestShape | None = None, prior_diagnostic: ProviderDiagnostic | None = None,
) -> ModelTransportError | ModelClientError | _PhysicalAdmissionStopped:
    """Classify provider failures without retaining raw exception text or context."""
    cause: BaseException | None = error
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, _PhysicalAdmissionStopped):
            # Preserve the trusted control class, not the SDK traceback/body.
            return _PhysicalAdmissionStopped()
        seen.add(id(cause))
        cause = _exception_cause(cause)
    diagnostic = _capture_provider_diagnostic(error, request_shape, prior_diagnostic)
    if type(error) is ModelNegotiatedClientError:
        return ModelNegotiatedClientError("model client internal failure")
    if isinstance(error, ModelResponseError):
        safe_response = _safe_response_error(error)
        preserve_transport_diagnostic(safe_response, error)
        return safe_response
    if isinstance(error, APIResponseValidationError):
        return ModelResponseError("model response rejected", status_code=error.status_code)
    if (
        isinstance(error, APIConnectionError)
        and _exception_cause(error) is not None
        and not isinstance(_exception_cause(error), _NETWORK_ERRORS)
    ):
        return ModelClientError("model client internal failure")
    details: list[str] = []
    status = _attribute(error, "status_code")
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
    if not isinstance(
        error,
        _NETWORK_ERRORS + (ModelTransportError, APIConnectionError, APIStatusError, httpx.HTTPStatusError),
    ):
        return ModelClientError("model client internal failure")
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        details.append(f"status={status}")
    request_id = _safe_provider_string(_attribute(error, "request_id"), sensitive_values)
    if request_id is not None:
        details.append(f"request_id={request_id}")
    suffix = f" ({', '.join(details)})" if details else ""
    safe_status = status if isinstance(status, int) and not isinstance(status, bool) else None
    if safe_status is not None and not 100 <= safe_status <= 599:
        safe_status = None
    error_type = ModelNegotiationExhausted if type(error) is ModelNegotiationExhausted else ModelTransportError
    safe_error = error_type(
        f"model transport failed for deployment {deployment_id!r}{suffix}",
        status_code=safe_status,
        diagnostic=diagnostic,
    )
    _capture_transport_diagnostic(safe_error, error)
    return safe_error


async def _close_ignoring_failures(client: _OpenAIClient | None) -> bool:
    if client is None:
        return False
    call = _current_physical_call()
    if call is not None:
        task = asyncio.current_task()
        await _try_record_physical_outcome(
            _CANCELLED if task is not None and task.cancelling() else ModelClientError("model failed"),
        )
        close_error = await _close_received_client(client.close, 2.0)
        return isinstance(close_error, asyncio.CancelledError)
    try:
        await client.close()
    except asyncio.CancelledError:
        task = asyncio.current_task()
        return task is not None and task.cancelling() > 0
    except Exception as error:  # noqa: BLE001 - cleanup must not replace the primary safe error
        _LOGGER.warning(
            "litellm_client_close_failed error_type=%s",
            type(error).__name__,
        )
        return False
    return False


async def _async_chunks(stream: object) -> AsyncIterator[object]:
    if not hasattr(stream, "__aiter__"):
        raise TypeError("stream response is not async iterable")
    async for chunk in cast(AsyncIterator[object], stream):
        yield chunk


async def _buffer_deepseek(
    stream: object, call: _PhysicalCall | None, deadline: float,
) -> DeepSeekBuffer:
    if not isinstance(stream, AsyncStream):
        raise ModelResponseError("model response rejected")
    buffer = DeepSeekBuffer()
    # Keep SDK decoding and automatic close, bounding cleanup even on cancellation.
    body = stream.response.stream
    if isinstance(body, httpx.AsyncByteStream):
        wrapper = _StreamResponseBody(body, lambda: deadline - asyncio.get_running_loop().time())
        wrapper.automatic_cleanup = True
        stream.response.stream = wrapper
    async with stream:
        async for chunk in buffer.chunks(stream):
            if call is not None:
                call.scope.check()
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            buffer.add(chunk)
            if buffer.error == "usage_invalid":
                if call is not None:
                    call.observe_usage(None, invalid=True)
                break
            if call is not None and chunk.usage is not None:
                try:
                    usage = _parse_usage(chunk.usage, call.deployment_id)
                except (ModelResponseError, ValueError, OverflowError):
                    call.observe_usage(None, invalid=True)
                    buffer.error = "usage_invalid"
                    break
                call.observe_usage(usage)
                if call.scope.stopped is not None:
                    buffer.error = "usage_invalid"
                    break
    if call is not None and buffer.error != "usage_invalid":
        call.scope.check()
    return buffer


class _StreamResponseBody(httpx.AsyncByteStream):
    """Keep SDK iteration failures separate from its automatic response cleanup."""

    def __init__(self, body: httpx.AsyncByteStream, cleanup_timeout: Callable[[], float]) -> None:
        self._body = body
        self._cleanup_timeout = cleanup_timeout
        self.automatic_cleanup = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._body:
            yield chunk

    async def aclose(self) -> None:
        if not self.automatic_cleanup:
            await self._body.aclose()
            return
        close_error = await _close_received_client(self._body.aclose, self._cleanup_timeout())
        if isinstance(close_error, asyncio.CancelledError):
            raise asyncio.CancelledError from None


class _OpenAICompatibleChunkStream:
    def __init__(
        self,
        start: Callable[[], Awaitable[tuple[_OpenAIClient, object]]],
        *,
        deployment_id: str,
        sensitive_values: Sequence[str],
        timeout: float,
        request_shape: list[RequestShape | None] | None = None,
        physical_call: _PhysicalCall | None = None,
    ) -> None:
        self._start: Callable[[], Awaitable[tuple[_OpenAIClient, object]]] | None = start
        self._deployment_id = deployment_id
        self._sensitive_values = tuple(sensitive_values)
        self._timeout = timeout
        self._request_shape = request_shape
        self._physical_call = physical_call
        self._deadline: float | None = None
        self._client: _OpenAIClient | None = None
        self._iterator: AsyncIterator[object] | None = None
        self._sdk_stream: AsyncStream[object] | None = None
        self._response_body: _StreamResponseBody | None = None
        self._closed = False

    def __aiter__(self) -> "_OpenAICompatibleChunkStream":
        return self

    async def __anext__(self) -> object:
        call = self._physical_call
        with _bind_physical_call(call):
            if call is None:
                return await self._next()
            try:
                call.scope.check()
                async with asyncio.timeout_at(call.scope.deadline):
                    return await self._next()
            except (_PhysicalAdmissionStopped, TimeoutError):
                call.scope.stop()
                with suppress(_PhysicalAdmissionStopped, asyncio.CancelledError):
                    await call.finish("error")
                await self._close_stream_ignoring_failure()
            except asyncio.CancelledError:
                # Cancellation may already be pending at entry, before _next
                # has a chance to run its read/start cancellation handler.
                call.scope.stop()
                with suppress(_PhysicalAdmissionStopped, asyncio.CancelledError):
                    await call.finish("cancelled")
                await self._close_stream_ignoring_failure()
                raise
            # The original exception (including private callback context) is
            # out of scope before the final public terminal control is raised.
            raise call.scope.stop()

    async def _next(self) -> object:
        if self._closed:
            raise StopAsyncIteration
        if self._deadline is None:
            self._deadline = asyncio.get_running_loop().time() + self._timeout
        exhausted = False
        try:
            if self._iterator is None:
                if self._start is None:  # pragma: no cover - defensive invariant
                    raise StopAsyncIteration
                client, stream = await self._start()
                self._start = None
                self._client = client
                if isinstance(stream, AsyncStream):
                    self._sdk_stream = cast(AsyncStream[object], stream)
                    body = stream.response.stream
                    if isinstance(body, httpx.AsyncByteStream):
                        self._response_body = _StreamResponseBody(body, self._cleanup_timeout)
                        stream.response.stream = self._response_body
                self._iterator = _async_chunks(stream).__aiter__()
            if self._response_body is not None:
                self._response_body.automatic_cleanup = True
            chunk = await self._iterator.__anext__()
            if self._physical_call is not None:
                raw_usage = _attribute(chunk, "usage")
                try:
                    usage = _parse_usage(raw_usage, self._deployment_id)
                except ModelResponseError:
                    self._physical_call.observe_usage(None, invalid=True)
                    raise
                self._physical_call.observe_usage(usage)
            return chunk
        except StopAsyncIteration:
            exhausted = True
        except asyncio.CancelledError:
            if self._physical_call is not None:
                self._physical_call.scope.stop()
                with suppress(_PhysicalAdmissionStopped, asyncio.CancelledError):
                    await self._physical_call.finish("cancelled")
            if await self._close_client_ignoring_failure():
                raise
            raise
        except Exception as error:  # noqa: BLE001 - redact every SDK/network failure
            safe_error = safe_model_client_error(
                self._deployment_id,
                error,
                self._sensitive_values,
                request_shape=None if self._request_shape is None else self._request_shape[0],
            )
        finally:
            if self._response_body is not None:
                self._response_body.automatic_cleanup = False
        if exhausted:
            if self._physical_call is not None:
                await self._physical_call.finish("completed")
            try:
                await self.aclose()
            except Exception as error:  # noqa: BLE001 - EOF cleanup preserves received chunks
                _LOGGER.warning("litellm_stream_eof_cleanup_failed error_type=%s", type(error).__name__)
            raise StopAsyncIteration
        if self._physical_call is not None:
            try:
                await self._physical_call.finish("invalid" if isinstance(safe_error, ModelResponseError)
                                                  else "error")
            except _PhysicalAdmissionStopped:
                pass
        if await self._close_client_ignoring_failure():
            raise asyncio.CancelledError
        raise safe_error from None

    async def aclose(self) -> None:
        if self._closed:
            return
        close_failure: ModelTransportError | ModelClientError | _PhysicalAdmissionStopped | asyncio.CancelledError | None = None
        try:
            if self._physical_call is not None:
                try:
                    await self._physical_call.finish("cancelled")
                except (_PhysicalAdmissionStopped, asyncio.CancelledError) as error:
                    close_failure = error
            closers: list[Callable[[], Awaitable[None]]] = []
            if self._iterator is not None:
                closers.append(cast(Any, self._iterator).aclose)
            if self._sdk_stream is not None:
                closers.append(self._sdk_stream.close)
            if self._client is not None:
                closers.append(self._client.close)
            for close in closers:
                close_error = await _close_received_client(close, self._cleanup_timeout())
                if isinstance(close_error, asyncio.CancelledError):
                    close_failure = asyncio.CancelledError()
                elif isinstance(close_error, Exception) and close_failure is None:
                    close_failure = safe_model_client_error(
                        self._deployment_id, close_error, self._sensitive_values,
                    )
                del close_error
        finally:
            self._closed = True
            self._start = None
            self._client = None
            self._iterator = None
            self._sdk_stream = None
            self._response_body = None
        if close_failure is not None:
            raise close_failure from None

    def _cleanup_timeout(self) -> float:
        remaining = self._timeout if self._deadline is None else max(
            0.0, self._deadline - asyncio.get_running_loop().time(),
        )
        if self._physical_call is not None:
            remaining = min(remaining, max(0.0, self._physical_call.scope.deadline
                                           - asyncio.get_running_loop().time()))
        # Leave time to deliver buffered tool events and settle the gateway lease.
        return min(2.0, remaining / 2)

    async def _close_stream_ignoring_failure(self) -> None:
        """Retain the primary stop/cancel while closing the full paused stream."""
        with suppress(ModelTransportError, ModelClientError,
                      _PhysicalAdmissionStopped, asyncio.CancelledError):
            await self.aclose()

    async def _close_client_ignoring_failure(self) -> bool:
        try:
            if self._client is None:
                return False
            close_error = await _close_received_client(self._client.close, self._cleanup_timeout())
            return isinstance(close_error, asyncio.CancelledError)
        finally:
            self._closed = True
            self._start = None
            self._client = None
            self._iterator = None
            self._sdk_stream = None
            self._response_body = None


async def _aclose_ignoring_failures(client: _HTTPClient | None) -> bool:
    if client is None:
        return False
    try:
        await client.aclose()
    except asyncio.CancelledError:
        task = asyncio.current_task()
        return task is not None and task.cancelling() > 0
    except Exception as error:  # noqa: BLE001 - cleanup must not replace the primary safe error
        _LOGGER.warning(
            "http_client_close_failed error_type=%s",
            type(error).__name__,
        )
        return False
    return False


class _IdentityGuardedTransport(httpx.AsyncBaseTransport):
    """Root admission at the actual wire without inventing a budget attempt."""

    def __init__(self, delegate: httpx.AsyncBaseTransport) -> None:
        self._delegate = delegate

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        from agent_hub.qualification.installed import physical_identity_guard

        async with physical_identity_guard():
            return await self._delegate.handle_async_request(request)

    async def aclose(self) -> None:
        await self._delegate.aclose()


def _root_identity_required() -> bool:
    from agent_hub.qualification.mutation import installation_required

    return installation_required()


def _identity_transport(
    delegate: httpx.AsyncBaseTransport, call: _PhysicalCall | None, *, required: bool,
) -> httpx.AsyncBaseTransport:
    if call is not None:
        return _GuardedTransport(delegate, call)
    if required:
        return _IdentityGuardedTransport(delegate)
    return delegate


class LiteLLMClient:
    """OpenAI-compatible Chat Completions transport for LiteLLM Proxy."""

    def __init__(
        self,
        client_factory: OpenAIClientFactory | None = None,
        http_client_factory: HTTPClientFactory | None = None,
        *,
        _network_delegate_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
    ) -> None:
        self._custom_client_factory = client_factory is not None
        self._custom_http_factory = http_client_factory is not None
        self._network_delegate_factory = _network_delegate_factory
        self._client_factory = client_factory or cast(OpenAIClientFactory, AsyncOpenAI)
        self._http_client_factory = http_client_factory or cast(
            HTTPClientFactory,
            httpx.AsyncClient,
        )

    def _new_http_client(self, *, timeout: float) -> _HTTPClient:
        call = _current_physical_call()
        if call is not None and self._custom_http_factory:
            raise call.scope.stop()
        required = call is None and _root_identity_required()
        if required and self._custom_http_factory:
            raise ModelClientError("root identity requires guarded HTTP transport")
        if call is None and not required and self._network_delegate_factory is None:
            return self._http_client_factory(timeout=timeout)
        delegate = (httpx.AsyncHTTPTransport(retries=0) if self._network_delegate_factory is None
                    else self._network_delegate_factory())
        return cast(_HTTPClient, httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, trust_env=False,
            transport=_identity_transport(delegate, call, required=required),
        ))

    def _new_openai_client(
        self, *, api_key: str, base_url: str, max_retries: int,
    ) -> _OpenAIClient:
        call = _current_physical_call()
        if call is not None and self._custom_client_factory:
            raise call.scope.stop()
        required = call is None and _root_identity_required()
        if required and self._custom_client_factory:
            raise ModelClientError("root identity requires guarded SDK transport")
        if call is None and not required and self._network_delegate_factory is None:
            return self._client_factory(api_key=api_key, base_url=base_url, max_retries=max_retries)
        delegate = (httpx.AsyncHTTPTransport(retries=0) if self._network_delegate_factory is None
                    else self._network_delegate_factory())
        http_client = httpx.AsyncClient(
            follow_redirects=False, trust_env=False,
            transport=_identity_transport(delegate, call, required=required),
        )
        return cast(_OpenAIClient, AsyncOpenAI(
            api_key=api_key, base_url=base_url,
            max_retries=max_retries if call is None and self._network_delegate_factory is None else 0,
            http_client=http_client,
        ))

    def _buffered_chat(self, deployment: Deployment, request: ModelRequest) -> bool:
        # Both traditional and budgeted discussions use the built-in SDK.
        # Keep injected factories and assistant-tail negotiation on their original paths.
        return (
            not self._custom_client_factory and request.response_schema is None
            and (deployment.request_model or deployment.provider_model) in {
                "deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro",
            }
            and _is_official_deepseek_chat_base(deployment.api_base)
            and bool(request.messages) and request.messages[-1].role != "assistant"
            and all(m.native_assistant is None and m.tool_call_id is None
                    and isinstance(m.content, str) for m in request.messages)
        )

    def complete(
        self, deployment: Deployment, request: ModelRequest, api_key: str,
    ) -> Coroutine[Any, Any, ModelResponse]:
        # Capture now, even if the returned coroutine is awaited outside the scope.
        call = _capture_physical_call(
            deployment=deployment,
            protocol="messages" if _is_messages_endpoint(deployment.api_base) else (
                "responses" if request.response_schema is not None
                and deployment.structured_output_api == "responses" else "chat_completions"
            ), stream=self._buffered_chat(deployment, request),
        )
        return self._complete_captured(deployment, request, api_key, call)

    async def _complete_captured(
        self, deployment: Deployment, request: ModelRequest, api_key: str,
        call: _PhysicalCall | None,
    ) -> ModelResponse:
        with _bind_physical_call(call):
            try:
                if call is None:
                    return await self._complete(deployment, request, api_key)
                call.scope.check()
                async with asyncio.timeout_at(call.scope.deadline):
                    return await self._complete(deployment, request, api_key)
            except (Exception, asyncio.CancelledError) as error:
                if call is not None:
                    if isinstance(error, asyncio.CancelledError | TimeoutError):
                        call.scope.stop()
                    with suppress(_PhysicalAdmissionStopped, asyncio.CancelledError):
                        await _record_physical_outcome(
                            _CANCELLED if isinstance(error, asyncio.CancelledError) else error,
                        )
                if call is not None and isinstance(error, TimeoutError):
                    raise call.scope.stop() from None
                raise
            finally:
                # This wrapper adds a traceback frame around the original safe
                # boundary; it must obey the same secret/request erasure rule.
                del deployment, request, api_key

    async def _complete(
        self,
        deployment: Deployment,
        request: ModelRequest,
        api_key: str,
    ) -> ModelResponse:
        try:
            outcome = await self._complete_outcome(deployment, request, api_key)
        except Exception as error:  # noqa: BLE001 - include client construction and retry setup
            outcome = safe_model_client_error(deployment.id, error, _sensitive_values(request, api_key))
        negotiated = isinstance(outcome, _NegotiatedOutcome)
        if isinstance(outcome, _NegotiatedOutcome):
            outcome = outcome.outcome
        if isinstance(outcome, ModelResponse) and request.required_tool is not None and (
            not outcome.tool_calls
            or any(call.name != request.required_tool for call in outcome.tool_calls)
        ):
            usage = outcome.usage
            usage_status: RejectedUsageStatus = (
                "known" if _valid_usage(usage) else "missing" if usage is None else "invalid"
            )
            error_type = ModelNegotiatedResponseError if negotiated else ModelResponseError
            outcome = error_type(
                "model response rejected",
                evidence=RejectedOutputEvidence(
                    final_text=None, usage=usage if usage_status == "known" else None,
                    usage_status=usage_status, status="completed", reason="invalid_tool",
                ),
            )
        del deployment, request, api_key
        if isinstance(outcome, _CancelledOutcome):
            if negotiated:
                raise ModelNegotiatedCancellation(outcome.receipt)
            if outcome.receipt is not None:
                raise ModelResponseCancelled(receipt=outcome.receipt)
            raise asyncio.CancelledError
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def stream_openai_compatible_chunks(
        self,
        deployment: Deployment,
        request: ModelRequest,
        api_key: str,
    ) -> AsyncIterator[object]:
        if request.native_tool_continuation:
            raise ValueError("native continuation streaming is unsupported")
        validation_error = _validate_transport_request(deployment, request, api_key)
        if validation_error is not None:
            raise validation_error
        if _is_messages_endpoint(deployment.api_base):
            raise ValueError("messages endpoint streaming is not supported")
        if request.response_schema is not None and deployment.structured_output_api == "responses":
            raise ValueError("structured Responses streaming is not supported")
        sensitive_values = _sensitive_values(request, api_key)
        shape: list[RequestShape | None] = [None]
        call = _capture_physical_call(
            deployment=deployment,
            protocol="chat_completions", stream=True,
        )
        return _OpenAICompatibleChunkStream(
            lambda: self._start_stream(deployment, request, api_key, sensitive_values, shape),
            deployment_id=deployment.id,
            sensitive_values=sensitive_values,
            timeout=request.timeout_seconds,
            request_shape=shape,
            physical_call=call,
        )

    async def _complete_outcome(
        self,
        deployment: Deployment,
        request: ModelRequest,
        api_key: str,
    ) -> ModelResponse | Exception | _CancelledOutcome | _NegotiatedOutcome:
        validation_error = _validate_transport_request(deployment, request, api_key)
        if validation_error is not None:
            return validation_error
        if _is_messages_endpoint(deployment.api_base):
            return await self._messages_outcome(deployment, request, api_key)
        if request.response_schema is not None and deployment.structured_output_api == "responses":
            return await self._responses_outcome(deployment, request, api_key)

        sensitive_values = _sensitive_values(request, api_key)
        negotiation_deadline = asyncio.get_running_loop().time() + request.timeout_seconds
        call = _current_physical_call()
        buffered = call.stream if call is not None else self._buffered_chat(deployment, request)
        client: _OpenAIClient | None = None
        parsed: ModelResponse | None = None
        create_kwargs: dict[str, object] | None = None
        response: object | None = None
        safe_failure: ModelTransportError | ModelClientError | _PhysicalAdmissionStopped | None = None
        negotiated = False
        shape: RequestShape | None = None
        try:
            client = self._new_openai_client(
                api_key=api_key,
                base_url=deployment.api_base,
                max_retries=0,
            )
            create_kwargs = _chat_completion_create_kwargs(
                deployment,
                request,
                stream=False,
            )
            if request.required_tool is not None and _official_deepseek_auto_tool_choice(
                deployment.api_base, create_kwargs["model"],
            ):
                # Only the wire dialect changes. _complete still rejects missing
                # or wrong required tools and retains the response usage evidence.
                create_kwargs["tool_choice"] = "auto"
            # A first native turn can capture a complete assistant message here.
            # Public streaming still rejects native continuation.
            if buffered:
                create_kwargs.update(stream=True, stream_options={"include_usage": True})
            shape = _request_shape(create_kwargs, "chat_completions", 1, request)
            buffer_error: RejectedOutputReason | None = None
            if buffered:
                async with asyncio.timeout_at(negotiation_deadline):
                    stream = await client.chat.completions.create(**create_kwargs)
                    buffer = await _buffer_deepseek(stream, call, negotiation_deadline)
                    response, buffer_error = buffer.finish()
            else:
                response = await client.chat.completions.create(**create_kwargs)
            parsed = _parse_response(response, deployment.id, sensitive_values,
                                     native_tool_continuation=request.native_tool_continuation,
                                     required_tool=request.required_tool, buffer_error=buffer_error)
        except asyncio.CancelledError:
            await _close_ignoring_failures(client)
            return _CANCELLED
        except ModelResponseError as error:
            safe_failure = _safe_response_error(error)
        except Exception as error:  # noqa: BLE001 - redact every SDK/network failure
            prior = _capture_provider_diagnostic(error, shape)
            if buffered:
                # Never negotiate or replay a buffered completion.
                safe_failure = safe_model_client_error(deployment.id, error, sensitive_values, request_shape=shape)
                if type(safe_failure) is ModelTransportError:
                    terminal = ModelNegotiationExhausted(
                        "model transport failed", status_code=safe_failure.status_code,
                        diagnostic=get_provider_diagnostic(safe_failure),
                    )
                    preserve_transport_diagnostic(terminal, safe_failure)
                    safe_failure = terminal
            elif (
                client is not None
                and create_kwargs is not None
                and (corrected_kwargs := _assistant_turn_correction(
                    error, request, create_kwargs, prior, shape,
                )) is not None
                and (remaining := negotiation_deadline - asyncio.get_running_loop().time()) > 0
            ):
                negotiated = True
                corrected_kwargs["timeout"] = remaining
                shape = _request_shape(corrected_kwargs, "chat_completions", 2, request)
                try:
                    async with asyncio.timeout_at(negotiation_deadline):
                        response = await client.chat.completions.create(**corrected_kwargs)
                    parsed = _parse_response(response, deployment.id, sensitive_values,
                                             native_tool_continuation=request.native_tool_continuation,
                                             required_tool=request.required_tool)
                except asyncio.CancelledError:
                    await _close_ignoring_failures(client)
                    return _NegotiatedOutcome(_CANCELLED)
                except ModelResponseError as retry_error:
                    safe_failure = _safe_response_error(retry_error)
                except Exception as retry_error:  # noqa: BLE001 - one correction, no chained negotiation.
                    safe_failure = safe_model_client_error(deployment.id, retry_error, sensitive_values,
                                                           request_shape=shape, prior_diagnostic=prior)
            elif (
                client is not None
                and create_kwargs is not None
                and _should_negotiate_auto_tool_choice(error, request, create_kwargs)
                and (negotiation_remaining := negotiation_deadline - asyncio.get_running_loop().time()) > 0
            ):
                negotiated = True
                negotiated_kwargs = {**create_kwargs, "tool_choice": "auto", "timeout": negotiation_remaining}
                shape = _request_shape(negotiated_kwargs, "chat_completions", 2, request)
                try:
                    response = await client.chat.completions.create(**negotiated_kwargs)
                    parsed = _parse_response(response, deployment.id, sensitive_values,
                                             native_tool_continuation=request.native_tool_continuation,
                                             required_tool=request.required_tool)
                except asyncio.CancelledError:
                    await _close_ignoring_failures(client)
                    return _NegotiatedOutcome(_CANCELLED)
                except ModelResponseError as retry_error:
                    safe_failure = _safe_response_error(retry_error)
                except Exception as retry_error:  # noqa: BLE001 - consume once; never chain negotiations.
                    safe_failure = safe_model_client_error(deployment.id, retry_error, sensitive_values,
                                                           request_shape=shape, prior_diagnostic=prior)
            elif (
                client is not None
                and create_kwargs is not None
                and _should_retry_with_legacy_max_tokens(error)
            ):
                legacy_kwargs = dict(create_kwargs)
                legacy_kwargs["max_tokens"] = legacy_kwargs.pop("max_completion_tokens")
                shape = _request_shape(legacy_kwargs, "chat_completions", 2, request)
                try:
                    response = await client.chat.completions.create(**legacy_kwargs)
                    parsed = _parse_response(response, deployment.id, sensitive_values,
                                             native_tool_continuation=request.native_tool_continuation,
                                             required_tool=request.required_tool)
                except asyncio.CancelledError:
                    await _close_ignoring_failures(client)
                    return _CANCELLED
                except ModelResponseError as retry_error:
                    safe_failure = _safe_response_error(retry_error)
                except Exception as retry_error:  # noqa: BLE001 - redact retry failure
                    safe_failure = safe_model_client_error(
                        deployment.id,
                        retry_error,
                        sensitive_values,
                        request_shape=shape, prior_diagnostic=prior,
                    )
            elif (
                client is not None
                and create_kwargs is not None
                and _should_retry_root_base_with_v1(error, deployment.api_base)
            ):
                if await _close_ignoring_failures(client):
                    return _CANCELLED
                client = self._new_openai_client(
                    api_key=api_key,
                    base_url=cast(str, _api_base_with_v1(deployment.api_base)),
                    max_retries=0,
                )
                shape = _request_shape(create_kwargs, "chat_completions", 2, request)
                try:
                    response = await client.chat.completions.create(**create_kwargs)
                    parsed = _parse_response(response, deployment.id, sensitive_values,
                                             native_tool_continuation=request.native_tool_continuation,
                                             required_tool=request.required_tool)
                except asyncio.CancelledError:
                    await _close_ignoring_failures(client)
                    return _CANCELLED
                except ModelResponseError as retry_error:
                    safe_failure = _safe_response_error(retry_error)
                except Exception as retry_error:  # noqa: BLE001 - redact retry failure
                    safe_failure = safe_model_client_error(
                        deployment.id,
                        retry_error,
                        sensitive_values,
                        request_shape=shape, prior_diagnostic=prior,
                    )
            else:
                safe_failure = safe_model_client_error(deployment.id, error, sensitive_values, request_shape=shape)

        if safe_failure is not None:
            receipt_failure = await _try_record_physical_outcome(safe_failure)
            if client is not None:
                close_error = await _close_received_client(client.close, request.timeout_seconds)
                if isinstance(close_error, asyncio.CancelledError):
                    cancelled_failure = _cancelled_outcome(safe_failure)
                    return _NegotiatedOutcome(cancelled_failure) if negotiated else cancelled_failure
            failure = receipt_failure or safe_failure
            return _NegotiatedOutcome(failure) if negotiated else failure
        if client is None or parsed is None:  # pragma: no cover - defensive invariant
            return ModelClientError("model client internal failure")

        receipt_failure = await _try_record_physical_outcome(parsed)
        close_error = await _close_received_client(client.close, request.timeout_seconds)
        if isinstance(close_error, asyncio.CancelledError):
            cancelled_response = _cancelled_outcome(parsed)
            return _NegotiatedOutcome(cancelled_response) if negotiated else cancelled_response
        # Cleanup failure cannot discard an already received response or its usage.
        received = receipt_failure or parsed
        return _NegotiatedOutcome(received) if negotiated else received

    async def _responses_outcome(
        self,
        deployment: Deployment,
        request: ModelRequest,
        api_key: str,
    ) -> ModelResponse | Exception | _CancelledOutcome:
        try:
            kwargs = response_create_kwargs(deployment, request)
        except ResponsesContractError:
            return ModelResponseError("model response contract configuration rejected")
        sensitive_values = _sensitive_values(request, api_key)
        shape = _request_shape(kwargs, "responses", 1, request)
        client: _OpenAIClient | None = None
        outcome: ModelResponse | Exception | _CancelledOutcome
        try:
            async with asyncio.timeout(request.timeout_seconds):
                client = self._new_openai_client(
                    api_key=api_key,
                    base_url=deployment.api_base,
                    max_retries=0,
                )
                raw = await client.responses.create(**kwargs)
                outcome = parse_response(raw, request)
        except asyncio.CancelledError:
            outcome = _CANCELLED
        except ResponsesContractError as error:
            outcome = ModelResponseError("model response rejected", evidence=error.evidence)
        except Exception as error:  # noqa: BLE001 - preserve the safe transport boundary
            outcome = safe_model_client_error(deployment.id, error, sensitive_values, request_shape=shape)
        outcome = await _try_record_physical_outcome(outcome) or outcome
        if client is not None:
            close_error = await _close_received_client(client.close, request.timeout_seconds)
            if isinstance(close_error, asyncio.CancelledError):
                outcome = _cancelled_outcome(outcome)
        return outcome

    async def _start_stream(
        self,
        deployment: Deployment,
        request: ModelRequest,
        api_key: str,
        sensitive_values: Sequence[str],
        shape_sink: list[RequestShape | None] | None = None,
    ) -> tuple[_OpenAIClient, object]:
        client = self._new_openai_client(
            api_key=api_key,
            base_url=deployment.api_base,
            max_retries=0,
        )
        create_kwargs = _chat_completion_create_kwargs(deployment, request, stream=True)
        shape = _request_shape(create_kwargs, "chat_completions", 1, request)
        if shape_sink is not None:
            shape_sink[0] = shape
        try:
            stream = await client.chat.completions.create(**create_kwargs)
            return client, stream
        except asyncio.CancelledError:
            await _close_ignoring_failures(client)
            raise
        except Exception as error:  # noqa: BLE001 - startup failures need compatibility retries
            prior = _capture_provider_diagnostic(error, shape)
            if _should_retry_with_legacy_max_tokens(error):
                legacy_kwargs = dict(create_kwargs)
                legacy_kwargs["max_tokens"] = legacy_kwargs.pop("max_completion_tokens")
                shape = _request_shape(legacy_kwargs, "chat_completions", 2, request)
                if shape_sink is not None:
                    shape_sink[0] = shape
                try:
                    stream = await client.chat.completions.create(**legacy_kwargs)
                    return client, stream
                except asyncio.CancelledError:
                    await _close_ignoring_failures(client)
                    raise
                except Exception as retry_error:  # noqa: BLE001 - redact retry failure
                    if await _close_ignoring_failures(client):
                        raise asyncio.CancelledError
                    raise safe_model_client_error(
                        deployment.id,
                        retry_error,
                        sensitive_values,
                        request_shape=shape, prior_diagnostic=prior,
                    ) from None
            if _should_retry_root_base_with_v1(error, deployment.api_base):
                if await _close_ignoring_failures(client):
                    raise asyncio.CancelledError
                client = self._new_openai_client(
                    api_key=api_key,
                    base_url=cast(str, _api_base_with_v1(deployment.api_base)),
                    max_retries=0,
                )
                shape = _request_shape(create_kwargs, "chat_completions", 2, request)
                if shape_sink is not None:
                    shape_sink[0] = shape
                try:
                    stream = await client.chat.completions.create(
                        **create_kwargs
                    )
                    return client, stream
                except asyncio.CancelledError:
                    await _close_ignoring_failures(client)
                    raise
                except Exception as retry_error:  # noqa: BLE001 - redact retry failure
                    if await _close_ignoring_failures(client):
                        raise asyncio.CancelledError
                    raise safe_model_client_error(
                        deployment.id,
                        retry_error,
                        sensitive_values,
                        request_shape=shape, prior_diagnostic=prior,
                    ) from None
            if await _close_ignoring_failures(client):
                raise asyncio.CancelledError
            raise safe_model_client_error(deployment.id, error, sensitive_values, request_shape=shape) from None

    async def _messages_outcome(
        self,
        deployment: Deployment,
        request: ModelRequest,
        api_key: str,
    ) -> ModelResponse | Exception | _CancelledOutcome:
        sensitive_values = _sensitive_values(request, api_key)
        client = self._new_http_client(timeout=request.timeout_seconds)
        outcome: ModelResponse | Exception | _CancelledOutcome
        wire_payload = _messages_endpoint_payload(deployment, request)
        shape = _request_shape(wire_payload, "messages", 1, request)
        try:
            response = await client.post(
                deployment.api_base,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=wire_payload,
            )
            if response.status_code >= 400:
                try:
                    diagnostic = provider_diagnostics.capture_response(response, shape)
                except Exception:  # noqa: BLE001 - preserve the original HTTP failure.
                    diagnostic = None
                outcome = ModelTransportError(
                    f"messages endpoint failed for deployment {deployment.id!r}",
                    status_code=response.status_code,
                    diagnostic=diagnostic,
                )
            else:
                try:
                    payload = response.json()
                except (json.JSONDecodeError, UnicodeDecodeError):
                    raise ModelResponseError("model response rejected") from None
                outcome = _parse_messages_endpoint_response(
                    payload,
                    deployment.id,
                    sensitive_values,
                )
        except asyncio.CancelledError:
            outcome = _CANCELLED
        except ModelResponseError as error:
            outcome = _safe_response_error(error)
        except Exception as error:  # noqa: BLE001 - redact direct HTTP/provider failures
            outcome = safe_model_client_error(deployment.id, error, sensitive_values, request_shape=shape)
        outcome = await _try_record_physical_outcome(outcome) or outcome
        close_error = await _close_received_client(client.aclose, request.timeout_seconds)
        if isinstance(close_error, asyncio.CancelledError):
            return _cancelled_outcome(outcome)
        return outcome


_CANCELLED = _CancelledOutcome()


def _is_messages_endpoint(api_base: str) -> bool:
    return urlsplit(api_base).path.rstrip("/").endswith("/messages")


def _messages_endpoint_payload(
    deployment: Deployment,
    request: ModelRequest,
) -> Mapping[str, object]:
    messages: list[dict[str, object]] = []
    system_messages: list[str] = []
    for message in request.messages:
        content = message.content
        if message.role == "system" and isinstance(content, str):
            system_messages.append(content)
            continue
        role = "assistant" if message.role == "assistant" else "user"
        messages.append({"role": role, "content": _messages_endpoint_content(content)})
    payload: dict[str, object] = {
        "model": deployment.request_model or deployment.provider_model,
        "max_tokens": request.max_output_tokens,
        "messages": messages,
    }
    if system_messages:
        payload["system"] = "\n\n".join(system_messages)
    if request.response_schema is not None:
        payload["output_config"] = {
            "format": {
                "type": "json_schema",
                "schema": _json_mutable(cast(JsonValue, request.response_schema.schema)),
            },
        }
    if request.tools:
        payload["tools"] = [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": _json_mutable(cast(JsonValue, tool.parameters)),
            }
            for tool in request.tools
        ]
    return payload


def _messages_endpoint_content(content: object) -> object:
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, str | bytes):
        parts: list[dict[str, object]] = []
        for part in content:
            if not isinstance(part, Mapping):
                continue
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                parts.append({"type": "text", "text": part["text"]})
        if parts:
            return parts
    return ""


def _parse_messages_endpoint_response(
    payload: object,
    deployment_id: str,
    sensitive_values: Sequence[str],
) -> ModelResponse:
    if not isinstance(payload, Mapping):
        raise ModelResponseError(f"malformed messages response for deployment {deployment_id!r}")
    call = _current_physical_call()
    try:
        usage = _messages_endpoint_usage(payload.get("usage"))
    except ModelResponseError:
        if call is not None:
            call.observe_usage(None, invalid=True)
        raise
    if call is not None:
        call.observe_usage(usage, invalid=usage is None and payload.get("usage") is not None)
    stop_reason = payload.get("stop_reason")
    if stop_reason in ("refusal", "max_tokens", "model_context_window_exceeded"):
        raise ModelResponseError(
            "messages output rejected",
            evidence=RejectedOutputEvidence(
                final_text=None,
                usage=usage,
                usage_status=(
                    "known" if usage is not None
                    else "missing" if payload.get("usage") is None else "invalid"
                ),
                status="refused" if stop_reason == "refusal" else "incomplete",
                reason="refusal" if stop_reason == "refusal" else "incomplete",
            ),
        )
    content = payload.get("content")
    text = _messages_endpoint_text(content)
    tool_calls = _messages_endpoint_tool_calls(content, deployment_id)
    if text is None and not tool_calls:
        raise ModelResponseError(f"malformed messages response for deployment {deployment_id!r}")
    metadata: dict[str, JsonScalar] = {}
    finish_reason = _safe_provider_string(stop_reason, sensitive_values)
    if finish_reason is not None:
        metadata["finish_reason"] = finish_reason
    request_id = _safe_provider_string(payload.get("id"), sensitive_values)
    if request_id is not None:
        metadata["request_id"] = request_id
    model = _safe_provider_string(payload.get("model"), sensitive_values)
    if model is not None:
        metadata["model"] = model
    return ModelResponse(
        text=text,
        tool_calls=tool_calls,
        usage=usage,
        provider_metadata=metadata,
    )


def _messages_endpoint_text(content: object) -> str | None:
    if isinstance(content, str):
        return content
    if not isinstance(content, Sequence) or isinstance(content, str | bytes):
        return None
    texts: list[str] = []
    for block in content:
        if not isinstance(block, Mapping):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(cast(str, block["text"]))
    return "\n".join(texts) if texts else None


def _messages_endpoint_tool_calls(
    content: object,
    deployment_id: str,
) -> tuple[ToolCall, ...]:
    if not isinstance(content, Sequence) or isinstance(content, str | bytes):
        return ()
    calls: list[ToolCall] = []
    for block in content:
        if not isinstance(block, Mapping) or block.get("type") != "tool_use":
            continue
        call_id = block.get("id")
        name = block.get("name")
        arguments = block.get("input")
        if not isinstance(call_id, str) or not isinstance(name, str) or not isinstance(
            arguments, Mapping
        ):
            raise ModelResponseError(
                f"malformed messages tool call for deployment {deployment_id!r}"
            )
        try:
            calls.append(
                ToolCall(
                    id=call_id,
                    name=name,
                    arguments=cast(Mapping[str, JsonValue], arguments),
                )
            )
        except (TypeError, ValueError):
            raise ModelResponseError(
                f"malformed messages tool call for deployment {deployment_id!r}"
            ) from None
    return tuple(calls)


def _messages_endpoint_usage(usage: object) -> TokenUsage | None:
    if not isinstance(usage, Mapping):
        return None
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if type(input_tokens) is not int or type(output_tokens) is not int:
        return None
    try:
        return TokenUsage(
            prompt_tokens=input_tokens,
            completion_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        )
    except (TypeError, ValueError):
        raise ModelResponseError("model response rejected") from None


def _should_negotiate_auto_tool_choice(
    error: Exception, request: ModelRequest, kwargs: Mapping[str, object],
) -> bool:
    # Match the complete structured rejection, not echoed prompt words or adapter text.
    if (type(error) is not BadRequestError or error.status_code != 400
            or error.response.status_code != 400
            or request.required_tool is None
            or kwargs.get("tool_choice") != {
                "type": "function", "function": {"name": request.required_tool},
            }):
        return False
    body = error.body
    if type(body) is not dict:
        return False
    message = body.get("message")
    rejection = "The tool_choice parameter does not support being set to required or object in thinking mode"
    if type(message) is not str:
        return False
    if message in (rejection, rejection + "."):
        return True
    wrapped_rejection = "<400> InternalError.Algo.InvalidParameter: " + rejection
    return (body.get("code") == "invalid_parameter_error"
            and message in (wrapped_rejection, wrapped_rejection + "."))


def _should_retry_with_legacy_max_tokens(error: Exception) -> bool:
    if isinstance(error, ModelResponseError) or not isinstance(
        error, (ModelTransportError, APIStatusError, httpx.HTTPStatusError)
    ):
        return False
    message = str(error).lower()
    return any(marker in message for marker in _LEGACY_MAX_TOKENS_MARKERS) and any(
        marker in message for marker in _UNSUPPORTED_PARAMETER_MARKERS
    )


def _should_retry_root_base_with_v1(error: Exception, api_base: str) -> bool:
    if isinstance(error, ModelResponseError) or not isinstance(
        error, (ModelTransportError, APIStatusError, httpx.HTTPStatusError)
    ):
        return False
    return _safe_status_code(error) in {404, 405} and _api_base_with_v1(api_base) is not None


def _safe_status_code(error: Exception) -> int | None:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code
    status_code = getattr(error, "status_code", None)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        return status_code
    return None


def _api_base_with_v1(api_base: str) -> str | None:
    parsed = urlsplit(api_base)
    if parsed.path not in {"", "/"}:
        return None
    return urlunsplit((parsed.scheme, parsed.netloc, "/v1", "", ""))
