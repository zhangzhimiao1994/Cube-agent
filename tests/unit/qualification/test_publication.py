from __future__ import annotations

import importlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest


def api() -> Any:
    try:return importlib.import_module('agent_hub.qualification.publication')
    except ModuleNotFoundError:pytest.fail('journaled atomic publisher/recovery is missing')


def plan() -> Any:
    from agent_hub.qualification.lifecycle import PublicationPlan, sha256
    old=b'{"generation":1}'
    new=b'{"generation":2}'
    return PublicationPlan(old,sha256(old),new,b'new-private-fixture-not-a-proof')


class DiskIO:
    """Actual private local disk IO; NOT a root-authorized production adapter."""
    def __init__(self,path:Path,fail:str='') -> None:
        self.path=path;self.fail=fail;self.history: list[bytes]=[]
        (path/'current').write_bytes(plan().expected_manifest)
    def current(self)->bytes:return (self.path/'current').read_bytes()
    def journal(self)->bytes|None:
        p=self.path/'journal';return p.read_bytes() if p.exists() else None
    def write_journal(self,raw:bytes)->None:
        self.history.append(raw)
        (self.path/'journal').write_bytes(raw)
        if json.loads(raw)['phase']=='COMMITTED' and self.fail=='commit_journal':raise OSError('private secret not public')
    def publish_evidence(self,digest:str,raw:bytes)->None:
        p=self.path/digest
        with p.open('xb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
    def evidence(self,digest:str)->bytes:return (self.path/digest).read_bytes()
    def replace_current(self,expected:bytes,new:bytes)->None:
        assert self.current()==expected
        if self.fail=='before_switch':raise OSError('private failure')
        p=self.path/'next';p.write_bytes(new);os.replace(p,self.path/'current')
        if self.fail=='after_switch':raise OSError('private failure')


def test_real_disk_commit_keeps_old_and_journal_and_never_modifies_business(tmp_path:Path)->None:
    q=api();io=DiskIO(tmp_path);p=plan()
    assert q.JournaledPublisher(io).commit(p)=='COMMITTED'
    assert io.current()==p.next_manifest
    assert len(io.history)==2 and json.loads(io.history[0])['phase']=='PREPARED'
    assert io.evidence(q.sha256(p.evidence))==p.evidence
    with pytest.raises(q.QualificationUnavailable):q.JournaledPublisher(io).commit(p)


@pytest.mark.parametrize('fault,expected',[('before_switch','ABORTED_NOT_INSTALLED'),('after_switch','RECOVERED_COMMITTED'),('commit_journal','ALREADY_COMMITTED')])
def test_fault_recovery_classifies_actual_bytes_without_reissue(tmp_path:Path,fault:str,expected:str)->None:
    q=api();io=DiskIO(tmp_path,fault);publisher=q.JournaledPublisher(io);p=plan()
    with pytest.raises(q.QualificationUnavailable) as error:publisher.commit(p)
    assert 'private' not in str(error.value)
    io.fail=''
    before=sorted(x.name for x in tmp_path.iterdir())
    assert publisher.recover()==expected
    assert sorted(x.name for x in tmp_path.iterdir())==before
    if expected=='ABORTED_NOT_INSTALLED':assert io.current()==p.expected_manifest
    else:assert io.current()==p.next_manifest


def test_unknown_external_current_is_held_not_rolled_back_or_overwritten(tmp_path:Path)->None:
    q=api();io=DiskIO(tmp_path,'before_switch');p=plan();publisher=q.JournaledPublisher(io)
    with pytest.raises(q.QualificationUnavailable):publisher.commit(p)
    (tmp_path/'current').write_bytes(b'unknown-current')
    io.fail=''
    with pytest.raises(q.QualificationUnavailable):publisher.recover()
    assert io.current()==b'unknown-current'


def test_production_writer_does_not_emulate_root_on_windows()->None:
    q=api()
    if os.name!='nt':pytest.skip('native Windows privilege boundary')
    with pytest.raises(q.QualificationUnavailable):q.RootPublicationIO()


def test_real_root_writer_methods_cannot_run_outside_issuer_lease() -> None:
    q=api()
    io=object.__new__(q.RootPublicationIO)
    operations: list[Callable[[], object]] = [lambda:io.current(),lambda:io.journal(),lambda:io.write_journal(b'{}'),
                      lambda:io.publish_evidence('a'*64,b'x'),lambda:io.replace_current(b'a',b'b')]
    for operation in operations:
        with pytest.raises(q.QualificationUnavailable,match='issuer_lock_required'):
            operation()


def test_another_task_cannot_borrow_a_live_root_publisher_object() -> None:
    import asyncio
    from types import SimpleNamespace
    q=api()
    async def scenario()->None:
        io=object.__new__(q.RootPublicationIO)
        io._issuer_lease=SimpleNamespace(held=True,exclusive=True,fd=-1)
        io._issuer_pid=os.getpid()
        io._issuer_task=asyncio.current_task()
        async def foreign()->None:
            with pytest.raises(q.QualificationUnavailable,match='issuer_lock_owner'):
                io.current()
        await asyncio.create_task(foreign())
    asyncio.run(scenario())
