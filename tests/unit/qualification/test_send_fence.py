from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import httpx
import pytest

from agent_hub.models.physical_admission import (
    _GuardedTransport,
    _PhysicalAdmissionScope,
    _PhysicalCall,
    _PhysicalPermit,
)


def test_actual_transport_holds_fence_during_admission_and_delegate(monkeypatch:pytest.MonkeyPatch)->None:
    from agent_hub.qualification import installed
    assert hasattr(installed,'physical_identity_guard'),'actual send guard missing'
    active=[]
    @asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        active.append(True)
        try:yield
        finally:active.pop()
    monkeypatch.setattr(installed,'physical_identity_guard',guard)
    class Admission:
        async def before_send(self,meta:Any,*,deadline:float)->Any:
            assert active,'admission happened outside identity fence'
            await asyncio.sleep(0)
            return _PhysicalPermit(UUID(int=1))
        async def after_receipt(self,*args:Any,**kwargs:Any)->None:return None
    async def scenario()->None:
        scope=_PhysicalAdmissionScope(Admission(),request_sha256='a'*64,purpose='review',deadline=asyncio.get_running_loop().time()+5,max_attempts=1)
        call=_PhysicalCall(scope,deployment_id='d',provider_model='fixture-not-model-call',protocol='chat_completions',stream=False)
        def wire(request:httpx.Request)->httpx.Response:
            assert active,'physical delegation happened outside identity fence'
            return httpx.Response(200)
        response=await _GuardedTransport(httpx.MockTransport(wire),call).handle_async_request(httpx.Request('POST','https://fixture.invalid'))
        assert response.status_code==200 and not active and len(scope.attempts)==1
    asyncio.run(scenario())


def test_root_required_installation_fences_even_rules_or_nonprofile_send(monkeypatch:pytest.MonkeyPatch)->None:
    from agent_hub.qualification import installed
    from agent_hub.runtime.review_assembly import _execution
    active=[]
    @asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        active.append(True)
        try:yield
        finally:active.pop()
    source=type('RootSource',(),{'identity_guard':staticmethod(guard)})()
    monkeypatch.setattr(installed,'installation_required',lambda:True,raising=False)
    monkeypatch.setattr(installed,'installed_source',lambda:source)
    async def scenario()->None:
        token=_execution.set(None)
        try:
            async with installed.physical_identity_guard():
                assert active,'required root identity fence was bypassed by missing review context'
        finally:_execution.reset(token)
        assert not active
    asyncio.run(scenario())
