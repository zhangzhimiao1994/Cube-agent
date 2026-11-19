"""Full bootstrap ordering on local disk; NOT Root/Linux/PG authority evidence.

Root filesystem/unit/FD/PG boundaries are modeled explicitly. The native chain,
original pure renderer, policy parser, complete census projection and installation
orchestration are real. Actual Root/PG execution belongs to the final native job.
"""
from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Protocol, TypedDict, cast

import pytest

pytestmark = pytest.mark.integration

from agent_hub.config import schema
from agent_hub.qualification import bootstrap as b
from agent_hub.qualification import configuration as c
from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical, sha256
from agent_hub.qualification.store import CONTROL_DIRECTORY, EVIDENCE_DIRECTORY
from agent_hub.runtime import review_assembly

from .archive_fixture import ARCHIVE
from .test_online_issuer import Archive
from .test_store import policy as policy_template


class Crash(RuntimeError): pass


class NamespaceFixture(Protocol):
    path: Path

    @property
    def disk(self) -> Path: ...

    def read(self, name: str, *, maximum: int, expected_sha256: str | None = None) -> bytes: ...


class HarnessState(TypedDict):
    crashed: bool
    renders: int
    database: str
    activations: int


def harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, crash: str = ''
) -> tuple[dict[str, Any], HarnessState, Callable[[], c.ConfigurationSnapshot], Callable[[Path], NamespaceFixture]]:
    class NS:
        def __init__(self,path: Path) -> None: self.path=Path(path)
        @property
        def disk(self) -> Path: return tmp_path/self.path.as_posix().lstrip('/')
        def read(self,name: str,*,maximum: int,expected_sha256: str | None = None) -> bytes:
            raw=(self.disk/name).read_bytes()
            assert len(raw)<=maximum
            if expected_sha256: assert sha256(raw)==expected_sha256
            return raw
    class Store:
        evidence_directory=EVIDENCE_DIRECTORY
        def __init__(self) -> None: self.control=NS(CONTROL_DIRECTORY);self.evidence=NS(EVIDENCE_DIRECTORY)
        def read_manifest(self) -> bytes: return self.control.read('current.json',maximum=16384)
    def optional(namespace: NamespaceFixture,name: str) -> bytes | None:
        path=namespace.disk/name
        return path.read_bytes() if path.exists() else None
    roots=(*c.CONFIGURATION_ROOTS,CONTROL_DIRECTORY)
    for root in roots: NS(root).disk.mkdir(parents=True,exist_ok=True)
    for lock in ('issuer.lock','identity.lock'): (NS(CONTROL_DIRECTORY).disk/lock).write_bytes(b'qualification-kernel-lock-v1\n')
    (NS(EVIDENCE_DIRECTORY).disk/'review-qualification-required').write_bytes(b'root-installed-qualification-required-v1\n')
    def snapshot() -> c.ConfigurationSnapshot:
        configs: dict[str,c.ConfigurationNode]={};control: dict[str,c.ConfigurationNode]={};contents: dict[str,bytes]={}
        for root in roots:
            nodes=control if root==CONTROL_DIRECTORY else configs
            disk=NS(root).disk
            for path in (disk,*sorted(disk.rglob('*'))):
                absolute=(root/path.relative_to(disk)).as_posix()
                if path.is_dir(): node=c.ConfigurationNode('directory',0o750,0,10001,sha256(b''))
                else:
                    raw=path.read_bytes();node=c.ConfigurationNode('regular',0o640,0,10001,sha256(raw));contents[absolute]=raw
                nodes[absolute]=node
        units={'unit:'+name:c.ConfigurationNode('unit',0,0,0,sha256(name.encode())) for name in c.UNIT_NAMES}
        return c.ConfigurationSnapshot(configs,control,contents,units)
    baseline=c.project_stable(snapshot())
    state: HarnessState={'crashed':False,'renders':0,'database':'REQUALIFICATION_REQUIRED','activations':0}
    class Writer:
        def __init__(self,*args: object) -> None: self.changes: dict[str,tuple[str | None,str | None]]={}
        def require(self) -> None: pass
        def recover(self) -> None: pass  # Replacement durability is exercised by its adapter tests.
        def put(self,ns: NamespaceFixture,name: str,raw: bytes,*,replace: bool = False) -> None:
            path=ns.disk/name;old=path.read_bytes() if path.exists() else None
            if old==raw: return
            assert old is None or replace
            old_digest=None if old is None else c.ConfigurationNode('regular',0o640,0,10001,sha256(old)).digest
            with path.with_suffix(path.suffix+'.next').open('xb') as f: f.write(raw);f.flush();os.fsync(f.fileno())
            os.replace(path.with_suffix(path.suffix+'.next'),path)
            absolute=(ns.path/name).as_posix()
            initial=self.changes.get(absolute,(old_digest,None))[0]
            self.changes[absolute]=(initial,c.ConfigurationNode('regular',0o640,0,10001,sha256(raw)).digest)
            if not state['crashed'] and name==crash:
                state['crashed']=True;raise Crash(name)
        def directory(self,name: str) -> NS:
            ns=NS(CONTROL_DIRECTORY/name)
            if not ns.disk.exists():
                ns.disk.mkdir()
                self.changes[ns.path.as_posix()]=(None,c.ConfigurationNode('directory',0o750,0,10001,sha256(b'')).digest)
            return ns
    repo=Archive()
    source=json.loads(repo.blob(repo.request['source_index']['sha256']))
    old=(ARCHIVE/'baseline-review-evidence.json').read_bytes()
    contracts=json.loads(old)['billing_contracts']
    resources={'fixture.py':'a'*64}
    deps={root+'/fixture.py':'b'*64 for root in ('.venv/lib/python3.12/site-packages','.litellm-venv/lib/python3.12/site-packages')}
    value=policy_template()
    value.update(revision=repo.request['revision'],tree='2'*40,release_stamp='20261114144842',
        tenant_id=contracts[0]['tenant_id'],max_lifetime_seconds=21600,renew_before_seconds=600,observation_max_age_seconds=30,
        source_files=resources,resource_files=resources,dependency_files=deps,configuration_files=baseline,
        secret_fingerprints={'secret://22222222-2222-4222-8222-222222222222':'3'*64})
    value['identity']={'source':sha256(_canonical(resources)),'resources':sha256(_canonical(resources)),
        'runtime':source['runtime_source_sha256'],'dependencies':sha256(_canonical(deps)),
        'configuration':sha256(_canonical(baseline)),'catalog':contracts[0]['catalog_sha256'],
        'settings':sha256(_canonical({})),'provider_contracts':sha256(_canonical(contracts)),'provenance':'4'*64}
    value['issuer_code']={name:sha256(path.read_bytes()) for name,path in repo.codes.items()}
    value['provenance_files']={name:repo.request[key]['sha256'] for key,name in
        [('source_index','source-index.json'),('review_index','review-index.json'),('native_index','native-index.json')]}
    cast(dict[str,str],value['provenance_files']).update({'issuer-request.json':sha256(repo.request_raw),'native-receipt.json':repo.request['native_index']['sha256']})
    policy_raw=_canonical(value)
    request={'schema':'root-installed-qualification-request-v1','revision':value['revision'],'tree':value['tree'],
        'release_stamp':value['release_stamp'],'runtime_sha256':cast(dict[str,str],value['identity'])['runtime'],'policy_sha256':sha256(policy_raw),
        'old_evidence_sha256':sha256(old),'provider_contracts_sha256':cast(dict[str,str],value['identity'])['provider_contracts'],
        'max_lifetime_seconds':21600,'renew_before_seconds':600,'observation_max_age_seconds':30,
        **{name:repo.request[key]['sha256'] for name,key in [('source_index_sha256','source_index'),
            ('review_index_sha256','review_index'),('native_index_sha256','native_index'),('native_receipt_sha256','native_index')]}}
    enc: Callable[[bytes],str]=lambda raw:base64.b64encode(raw).decode()
    packet={'schema':'root-installed-qualification-material-v1','request':request,'policy_base64':enc(policy_raw),
        'old_evidence_base64':enc(old),'issuer_code_base64':{name:enc(path.read_bytes()) for name,path in repo.codes.items()},
        'proof_blobs_base64':{digest:enc(repo.blob(digest)) for digest in repo.artifacts},'database_name':'agent_hub','epoch':1,
        'catalog_document':{},'system_settings':{},'expected_anchor_sha256':None}
    monkeypatch.setattr(b,'require_parent_deployment_fds',lambda *args,**kw:None)
    monkeypatch.setattr(b,'_parent_pg_tag',lambda: 'modeled-root-installer-tag')
    monkeypatch.setattr(b,'RootFileStore',Store);monkeypatch.setattr(b,'_Writer',Writer);monkeypatch.setattr(b,'_optional',optional)
    monkeypatch.setattr(c,'full_configuration_snapshot',snapshot)
    monkeypatch.setattr(b,'_require_current_release',lambda policy:None)
    monkeypatch.setattr(review_assembly,'runtime_source_fingerprint',lambda:cast(dict[str,str],value['identity'])['runtime'])
    monkeypatch.setattr(review_assembly,'catalog_fingerprint',lambda platform:cast(dict[str,str],value['identity'])['catalog'])
    definition=SimpleNamespace(model='deepseek-v4-flash',api_base='https://api.deepseek.com',model_dump=lambda **kw:{'fixture':True})
    monkeypatch.setattr(schema,'PlatformConfig',SimpleNamespace(model_validate=lambda data:SimpleNamespace(models={'deepseek':SimpleNamespace(deployments=[definition])})))
    monkeypatch.setattr(b,'inventory',lambda root: {'fixture.py':'b'*64} if str(root).endswith('site-packages') else resources)
    render=b._render_first_records
    def spy(*args: *tuple[ModuleType,dict[str,Any],dict[str,Any],dict[str,Any],dict[str,Any],dict[str,str]]) -> dict[str,object]: state['renders']+=1;return render(*args)
    monkeypatch.setattr(b,'_render_first_records',spy)
    def psql(database: str,sql: bytes) -> dict[str,object]:
        if b'UPDATE agent_hub_qualification.control' in sql:
            state['activations']+=1
            state['database']='ACTIVE'
        return {'policy_sha256':sha256(policy_raw),'epoch':1,'state':state['database'],
            'tenant_id':value['tenant_id'],'protected_secret_ids':['22222222-2222-4222-8222-222222222222']}
    monkeypatch.setattr(b,'_psql',psql)
    return packet,state,snapshot,NS


@pytest.mark.parametrize('crash',['', 'installation-result.json','review-qualification-installation.json'])
def test_real_bootstrap_order_and_saved_result_recovery_no_second_renderer(tmp_path: Path,monkeypatch: pytest.MonkeyPatch,crash: str) -> None:
    packet,state,snapshot,ns=harness(tmp_path,monkeypatch,crash=crash)
    if crash:
        with pytest.raises(Crash): b.install_qualification(_canonical(packet),issuer_fd=10,identity_fd=11)
        head=json.loads((ns(CONTROL_DIRECTORY).disk/'installation.json').read_bytes())
        original_times=(head['issued_at'],head['valid_until'])
        result_path=ns(CONTROL_DIRECTORY).disk/'installation-result.json'
        saved=result_path.read_bytes()
    receipt=b.install_qualification(_canonical(packet),issuer_fd=10,identity_fd=11)
    assert state['renders']==1 and state['database']=='ACTIVE'
    final=json.loads((ns(CONTROL_DIRECTORY).disk/'installation.json').read_bytes())
    assert final['phase']=='COMMITTED'
    if crash:
        assert original_times==(final['issued_at'],final['valid_until'])
        assert result_path.read_bytes()==saved
    assert receipt['request_sha256']==sha256(_canonical(packet['request']))
    assert c.project_stable(snapshot())==json.loads(base64.b64decode(packet['policy_base64']))['configuration_files']


def test_activation_response_lost_is_read_back_without_second_update_or_renderer(tmp_path: Path,monkeypatch: pytest.MonkeyPatch) -> None:
    packet,state,_snapshot,_ns=harness(tmp_path,monkeypatch)
    original=b._psql
    def lost(database: str,sql: bytes) -> dict[str,object]:
        answer=original(database,sql)
        if b'UPDATE agent_hub_qualification.control' in sql:
            raise QualificationUnavailable('private_response_lost')
        return answer
    monkeypatch.setattr(b,'_psql',lost)
    receipt=b.install_qualification(_canonical(packet),issuer_fd=10,identity_fd=11)
    assert state['renders']==state['activations']==1 and state['database']=='ACTIVE'
    assert receipt['request_sha256']==sha256(_canonical(packet['request']))
