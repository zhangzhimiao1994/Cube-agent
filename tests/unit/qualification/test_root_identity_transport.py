"""Actual HTTP/SDK sends to local delegates; modeled Root gate, no real network."""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import NoReturn, cast

import httpx
import pytest
from openai import APIConnectionError, AsyncOpenAI

from agent_hub.models.litellm_client import (
    HTTPClientFactory,
    LiteLLMClient,
    ModelClientError,
    OpenAIClientFactory,
)
from agent_hub.qualification import installed, mutation
from agent_hub.qualification.lifecycle import QualificationUnavailable


@dataclass
class Gate:
    required: bool = True
    state: str = "ACTIVE"
    inside: bool = False
    events: list[str] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> Gate:
    state = Gate()

    def forbidden_network(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("real network is forbidden in this module")

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def local_connect(self: socket.socket, address: object) -> None:
        # Windows asyncio's self-pipe uses a local socketpair during loop setup.
        if not isinstance(address, tuple) or not address or address[0] not in ("127.0.0.1", "::1"):
            forbidden_network()
        original_connect(self, cast(tuple[str, int], address))

    def local_connect_ex(self: socket.socket, address: object) -> int:
        if not isinstance(address, tuple) or not address or address[0] not in ("127.0.0.1", "::1"):
            forbidden_network()
        return original_connect_ex(self, cast(tuple[str, int], address))

    monkeypatch.setattr(socket, "getaddrinfo", forbidden_network)
    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", local_connect_ex)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                 "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mutation, "installation_required", lambda: state.required)

    @asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        state.events.append("guard-enter")
        if state.state != "ACTIVE":
            raise QualificationUnavailable("identity_control_changed")
        state.inside = True
        try:
            yield
        finally:
            state.inside = False
            state.events.append("guard-exit")

    monkeypatch.setattr(installed, "physical_identity_guard", guard)

    def local_transport() -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            state.requests.append(request)
            assert not state.required or state.inside, "required send escaped Root guard"
            return httpx.Response(200, json={
                "id": "local-chat", "object": "chat.completion", "created": 1,
                "model": "fixture", "choices": [{"index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop"}],
            })
        return httpx.MockTransport(handle)

    # Preserve the actual SDK/httpx clients; replace only their bottom wire.
    # This also intercepts old unwrapped default clients during RED.
    def initialize_transport(self: httpx.AsyncClient, *args: object, **kwargs: object) -> httpx.AsyncBaseTransport:
        transport = kwargs.get("transport")
        if transport is not None:
            assert isinstance(transport, httpx.AsyncBaseTransport)
            return transport
        return local_transport()

    monkeypatch.setattr(httpx.AsyncClient, "_init_transport", initialize_transport)
    # Windows system proxy settings may exist independently of env vars.
    monkeypatch.setattr(httpx.AsyncClient, "_init_proxy_transport", initialize_transport)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: local_transport())
    return state


def client(gate: Gate, delegate: bool) -> LiteLLMClient:
    if not delegate:
        return LiteLLMClient()

    def handle(request: httpx.Request) -> httpx.Response:
        gate.requests.append(request)
        assert not gate.required or gate.inside, "required delegate escaped Root guard"
        return httpx.Response(200, json={
            "id": "local-chat", "object": "chat.completion", "created": 1,
            "model": "fixture", "choices": [{"index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop"}],
        })

    return LiteLLMClient(_network_delegate_factory=lambda: httpx.MockTransport(handle))


async def send(transport: LiteLLMClient, kind: str) -> None:
    if kind == "http":
        http = transport._new_http_client(timeout=1)
        try:
            response = await http.post("https://local.invalid/v1/messages", headers={}, json={})
            assert response.status_code == 200
        finally:
            await http.aclose()
    else:
        sdk = transport._new_openai_client(
            api_key="local-unused", base_url="https://local.invalid/v1/", max_retries=0,
        )
        try:
            await sdk.chat.completions.create(model="fixture", messages=[{"role": "user", "content": "x"}])
        finally:
            await sdk.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["http", "sdk"])
@pytest.mark.parametrize("delegate", [False, True])
@pytest.mark.parametrize("state", ["ACTIVE", "HELD_UNKNOWN", "REQUALIFICATION_REQUIRED"])
async def test_required_send_without_physical_call_uses_root_guard(
    gate: Gate, kind: str, delegate: bool, state: str,
) -> None:
    gate.state = state
    if state == "ACTIVE":
        await send(client(gate, delegate), kind)
        assert gate.events == ["guard-enter", "guard-exit"]
        assert len(gate.requests) == 1 and not gate.inside
    else:
        # The SDK may wrap a transport guard failure as its connection error;
        # inspect the cause chain without accepting any physical send.
        with pytest.raises(Exception) as caught:
            await send(client(gate, delegate), kind)
        error: BaseException | None = caught.value
        while error is not None and not isinstance(error, QualificationUnavailable):
            error = error.__cause__
        assert isinstance(error, QualificationUnavailable)
        assert str(error) == "identity_control_changed"
        assert gate.events == ["guard-enter"]
        assert gate.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["http", "sdk"])
async def test_required_guard_is_checked_at_send_after_client_creation(gate: Gate, kind: str) -> None:
    transport = client(gate, True)
    if kind == "http":
        http = transport._new_http_client(timeout=1)
        gate.state = "HELD_UNKNOWN"
        try:
            with pytest.raises(QualificationUnavailable):
                await http.post("https://local.invalid/v1/messages", headers={}, json={})
        finally:
            await http.aclose()
    else:
        sdk = transport._new_openai_client(api_key="local-unused", base_url="https://local.invalid/v1/", max_retries=0)
        gate.state = "HELD_UNKNOWN"
        try:
            with pytest.raises(APIConnectionError) as caught:
                await sdk.chat.completions.create(model="fixture", messages=[])
            assert isinstance(caught.value.__cause__, QualificationUnavailable)
        finally:
            await sdk.close()
    assert gate.requests == [] and gate.events == ["guard-enter"]


@pytest.mark.parametrize("kind", ["http", "sdk"])
def test_required_custom_factory_cannot_bypass_guard(gate: Gate, kind: str) -> None:
    called: list[str] = []

    def factory(**kwargs: object) -> object:
        called.append(kind)
        return object()

    if kind == "http":
        transport = LiteLLMClient(http_client_factory=cast(HTTPClientFactory, factory))
        with pytest.raises(ModelClientError):
            transport._new_http_client(timeout=1)
    else:
        transport = LiteLLMClient(client_factory=cast(OpenAIClientFactory, factory))
        with pytest.raises(ModelClientError):
            transport._new_openai_client(api_key="local-unused", base_url="https://local.invalid/v1/", max_retries=0)
    assert called == [] and gate.requests == []


@pytest.mark.parametrize("kind", ["http", "sdk"])
def test_uninstalled_custom_factory_is_unchanged(gate: Gate, kind: str) -> None:
    gate.required = False
    result = object()
    called: list[str] = []

    def factory(**kwargs: object) -> object:
        called.append(kind)
        return result

    if kind == "http":
        transport = LiteLLMClient(http_client_factory=cast(HTTPClientFactory, factory))
        assert transport._new_http_client(timeout=1) is result
    else:
        transport = LiteLLMClient(client_factory=cast(OpenAIClientFactory, factory))
        assert transport._new_openai_client(api_key="local-unused", base_url="https://local.invalid/v1/", max_retries=0) is result
    assert called == [kind] and gate.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["http", "sdk"])
@pytest.mark.parametrize("delegate", [False, True])
async def test_uninstalled_wire_behavior_is_unchanged(gate: Gate, kind: str, delegate: bool) -> None:
    gate.required = False
    await send(client(gate, delegate), kind)
    assert len(gate.requests) == 1 and gate.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("delegate", [False, True])
async def test_required_sdk_preserves_original_retry_setting(gate: Gate, delegate: bool) -> None:
    sdk = client(gate, delegate)._new_openai_client(
        api_key="local-unused", base_url="https://local.invalid/v1/", max_retries=2,
    )
    try:
        assert cast(AsyncOpenAI, sdk).max_retries == (0 if delegate else 2)
    finally:
        await sdk.close()
    assert gate.requests == []
