"""Internal complete through the real SDK with an in-memory HTTP delegate."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from agent_hub.models.litellm_client import LiteLLMClient, ModelResponseError, ModelTransportError
from agent_hub.models.native_messages import NativeAssistantMessage, NativeToolCall
from agent_hub.models.physical_admission import _bind_physical_admission, _PhysicalAdmissionStopped
from agent_hub.models.transport_diagnostics import TransportFailureKind, get_transport_diagnostic
from agent_hub.models.types import ModelMessage, ModelRequest, TokenUsage
from tests.contracts.test_deepseek_official_tool_dialect import (
    official_deployment,
    required_request,
)
from tests.contracts.test_required_tool_transport import provider_response
from tests.unit.models.test_physical_admission import Admission, admission_scope

USAGE = {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}
TOKENS = TokenUsage(12, 5, 17)
PLAIN = ModelRequest("primary", (ModelMessage("user", "Discuss"),))
DEPLOYMENT = replace(official_deployment(), structured_output_api="chat_completions")
DONE = b"data: [DONE]\n\n"


def event(delta: dict[str, Any] | None = None, finish: str | None = None,
          usage: dict[str, int] | None = None) -> bytes:
    chunk = {
        "id": "chat_1", "model": "deepseek-v4-flash", "created": 42,
        "object": "chat.completion.chunk", "usage": usage,
        "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(chunk)}\n\n".encode()


def mock(response: httpx.Response) -> tuple[LiteLLMClient, list[dict[str, Any]]]:
    wire: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        wire.append(json.loads(req.content))
        return response

    return LiteLLMClient(_network_delegate_factory=lambda: httpx.MockTransport(handle)), wire


def sse(data: bytes) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data)


async def test_plain_first_send_uses_stream_with_accounted_tail() -> None:
    client, wire = mock(sse(event({"role": "assistant", "reasoning_content": "private"})
                            + event({"content": "abc"}) + event({"content": "def"}, "stop")
                            + event(usage=USAGE) + DONE))
    admission = Admission()
    scope = admission_scope(admission, purpose="primary", max_attempts=3)
    with _bind_physical_admission(scope):
        result = await client.complete(DEPLOYMENT, PLAIN, "mock-key")
    assert len(wire) == 1 and wire[0]["stream"] is True
    assert wire[0]["stream_options"] == {"include_usage": True}
    assert result.text == "abcdef" and result.usage == TOKENS
    assert result.provider_metadata["finish_reason"] == "stop"
    assert result.provider_metadata["request_id"] == "chat_1"
    assert len(admission.metadata) == 1 and admission.metadata[0].stream
    assert len(admission.receipts) == 1 and admission.receipts[0][1].usage == TOKENS
    assert admission.deadlines == [scope.deadline, scope.deadline]


CALL = {"index": 0, "type": "function", "id": "call_1",
        "function": {"name": "project_inspect", "arguments": '{"p":'}}
TAIL = {"index": 0, "function": {"arguments": ' "ok"}'}}


async def test_native_first_turn_preserves_raw_arguments_and_private_reasoning() -> None:
    client, wire = mock(sse(event({"role": "assistant", "reasoning_content": "pri"})
                            + event({"reasoning_content": "vate", "tool_calls": [CALL]})
                            + event({"tool_calls": [TAIL]}, "tool_calls", USAGE) + DONE))
    with _bind_physical_admission(admission_scope()):
        result = await client.complete(
            DEPLOYMENT, replace(required_request(), native_tool_continuation=True), "mock-key",
        )
    assert len(wire) == 1 and wire[0]["stream"] and wire[0]["tool_choice"] == "auto"
    assert result.usage == TOKENS and result.tool_calls[0].arguments == {"p": "ok"}
    assert result.native_assistant == NativeAssistantMessage(
        "primary", None, (NativeToolCall("call_1", "project_inspect", '{"p": "ok"}'),), "private",
    )


@pytest.mark.parametrize(("tail", "reason"), [
    (event(usage=USAGE) + DONE, "incomplete"),
    (event({}, "tool_calls") + DONE, "incomplete"),
    (event({}, "tool_calls", USAGE), "incomplete"),
    (event({}, "length", USAGE) + DONE, "incomplete"),
    (event({}, "content_filter", USAGE) + DONE, "refusal"),
    (event({}, "tool_calls") + event({"content": "late"}) + event(usage=USAGE) + DONE, "invalid_output"),
])
async def test_no_partial_tool_acceptance_or_replay(tail: bytes, reason: str) -> None:
    client, wire = mock(sse(event({"tool_calls": [CALL]}) + event({"tool_calls": [TAIL]}) + tail))
    admission = Admission()
    scope = admission_scope(admission, purpose="primary", max_attempts=3)
    with _bind_physical_admission(scope), pytest.raises(ModelResponseError) as caught:
        await client.complete(DEPLOYMENT, required_request(), "mock-key")
    assert len(wire) == len(admission.receipts) == 1
    evidence = caught.value.evidence
    assert evidence is not None and evidence.reason == reason and evidence.final_text is None
    assert evidence.usage == admission.receipts[0][1].usage == (TOKENS if b"prompt_tokens" in tail else None)


@pytest.mark.parametrize("extra", [
    event(usage=USAGE),
    event(usage={"prompt_tokens": 14, "completion_tokens": 6, "total_tokens": 20}),
    event({"content": "late"}),
    event({"tool_calls": [CALL]}),
])
@pytest.mark.parametrize("guarded", [False, True])
async def test_usage_must_be_unique_and_terminal(extra: bytes, guarded: bool) -> None:
    client, wire = mock(sse(event({"content": "private"}, "stop", USAGE) + extra + DONE))
    admission = Admission()
    scope = admission_scope(admission, purpose="primary", max_attempts=3)
    with pytest.raises(ModelResponseError) as caught:
        if guarded:
            with _bind_physical_admission(scope):
                await client.complete(DEPLOYMENT, PLAIN, "mock-key")
        else:
            await client.complete(DEPLOYMENT, PLAIN, "mock-key")
    assert len(wire) == 1
    evidence = caught.value.evidence
    assert evidence and evidence.usage_status == "invalid" and evidence.usage is None
    assert evidence.final_text is None and "private" not in str(caught.value)
    if guarded:
        assert len(admission.receipts) == 1 and scope.stopped is not None
        receipt = admission.receipts[0][1]
        assert receipt.usage_status == "invalid" and receipt.outcome == "rejected"


class BrokenBody(httpx.AsyncByteStream):
    def __init__(self, hang: bool) -> None:
        self.hang = hang
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield event({"content": "partial"}, "stop", USAGE)
        if self.hang:
            await asyncio.Event().wait()
        raise httpx.RemoteProtocolError("private error")

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("hang", [False, True])
async def test_transport_failure_after_finish_never_returns_text(hang: bool) -> None:
    body = BrokenBody(hang)
    client, wire = mock(httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body))
    admission = Admission()
    scope = admission_scope(admission, purpose="primary", max_attempts=3,
                            deadline=asyncio.get_running_loop().time() + (0.3 if hang else 5))
    expected = (_PhysicalAdmissionStopped, asyncio.CancelledError) if hang else ModelTransportError
    with _bind_physical_admission(scope), pytest.raises(expected):
        await client.complete(DEPLOYMENT, PLAIN, "mock-key")
    assert body.closed and len(wire) == len(admission.receipts) == 1
    assert admission.receipts[0][1].usage == TOKENS
    assert admission.receipts[0][1].outcome != "completed"


async def test_unguarded_transport_failure_preserves_diagnostic_and_blocks_fallback() -> None:
    from agent_hub.models.gateway import _retryable_model_failure

    body = BrokenBody(False)
    client, wire = mock(httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body))
    with pytest.raises(ModelTransportError) as caught:
        await client.complete(DEPLOYMENT, PLAIN, "mock-key")
    assert len(wire) == 1 and body.closed and not _retryable_model_failure(caught.value)
    diagnostic = get_transport_diagnostic(caught.value)
    assert diagnostic is not None and diagnostic.kind is TransportFailureKind.REMOTE_PROTOCOL_ERROR
    assert "private" not in str(caught.value) and caught.value.__context__ is None


@pytest.mark.parametrize("base", ["https://proxy.example/v1", "https://api.deepseek.com/beta"])
async def test_noncanonical_base_stays_nonstreaming(base: str) -> None:
    client, wire = mock(httpx.Response(200, json=provider_response("chat_completions", None)))
    result = await client.complete(official_deployment(base=base), PLAIN, "mock-key")
    assert len(wire) == 1 and wire[0]["stream"] is False and result.text == "done"


async def test_native_continuation_still_nonstreaming() -> None:
    previous = NativeAssistantMessage(
        "primary", None, (NativeToolCall("call_prev", "project_inspect", "{}"),), "private",
    )
    request = replace(required_request(), native_tool_continuation=True, messages=(
        ModelMessage("user", "Verify"), ModelMessage("assistant", "", native_assistant=previous),
        ModelMessage("tool", "ok", tool_call_id="call_prev"),
    ))
    client, wire = mock(httpx.Response(200, json=provider_response("chat_completions", "project_inspect")))
    admission = Admission()
    with _bind_physical_admission(admission_scope(admission)):
        await client.complete(DEPLOYMENT, request, "mock-key")
    assert len(wire) == 1 and wire[0]["stream"] is admission.metadata[0].stream is False
    assert wire[0]["messages"][1]["reasoning_content"] == "private"


@pytest.mark.parametrize("tools", [False, True])
async def test_production_discussion_without_physical_scope(
    tools: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_hub.runtime.defaults import ConfigBackedDiscussionRuntime

    runtime = ConfigBackedDiscussionRuntime(
        config_service=Mock(), secret_service=Mock(), capacity_factory=Mock(),
    )
    client = runtime._transport
    assert isinstance(client, LiteLLMClient)
    wire: list[dict[str, Any]] = []

    async def handle(_: httpx.AsyncHTTPTransport, req: httpx.Request) -> httpx.Response:
        wire.append(json.loads(req.content))
        return sse(event({"content": "answer"}, "stop", USAGE) + DONE)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    request = replace(required_request() if tools else PLAIN, timeout_seconds=300, required_tool=None)
    result = await client.complete(official_deployment(), request, "mock-key")
    assert len(wire) == 1 and wire[0]["stream"] is True
    if tools:
        assert wire[0]["tool_choice"] == "auto"
    assert result.text == "answer" and result.usage == TOKENS


@pytest.mark.parametrize("data", [
    DONE,
    event({"content": "partial"}) + DONE,
    event({"reasoning_content": "private"}, "stop", USAGE) + DONE,
    event({"tool_calls": [CALL]}, "tool_calls", USAGE) + DONE,
    event({"tool_calls": [TAIL]}, "tool_calls", USAGE) + DONE,
    event({"tool_calls": [CALL, TAIL]}, "stop", USAGE) + DONE,
    event({"content": "partial"}, "stop", {**USAGE, "total_tokens": 999}) + DONE,
])
async def test_missing_or_malformed_result_never_accepted_without_scope(data: bytes) -> None:
    client, wire = mock(sse(data))
    with pytest.raises(ModelResponseError) as caught:
        await client.complete(DEPLOYMENT, PLAIN, "mock-key")
    assert len(wire) == 1 and caught.value.evidence is not None
    assert caught.value.evidence.final_text is None


async def test_unguarded_request_timeout_includes_stream_consumption() -> None:
    body = BrokenBody(True)
    client, wire = mock(httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body))
    async with asyncio.timeout(5):
        with pytest.raises(ModelTransportError):
            await client.complete(DEPLOYMENT, replace(PLAIN, timeout_seconds=0.3), "mock-key")
    assert body.closed and len(wire) == 1
