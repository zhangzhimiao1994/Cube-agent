from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.integration

from agent_hub.qualification.lifecycle import QualificationUnavailable, sha256

from .archive_fixture import ARCHIVE


def api()->Any:
    try:return importlib.import_module('agent_hub.qualification.provenance')
    except ModuleNotFoundError:pytest.fail('approved original proof-chain adapter missing')


class ArchivedRepository:
    """Historical receipt bytes only; no old Root/collector/server entrypoint runs."""
    def __init__(self)->None:
        self.request_path=ARCHIVE/'fresh-materials-de9f08de4962437bb15dfd8baf84f8d0/issuer-request.json'
        self.request=json.loads(self.request_path.read_bytes())
        self.codes={p.name:p for p in (ARCHIVE/'issuer').glob('*.py')}
        self.artifacts={**self.request['artifacts'],sha256(self.request_path.read_bytes()):str(self.request_path)}
        self.loads: list[str]=[]
    def code(self,name:str)->bytes:
        self.loads.append(name)
        return self.codes[name].read_bytes()
    def blob(self,digest:str)->bytes:
        raw=Path(self.artifacts[digest]).read_bytes()
        assert sha256(raw)==digest
        return raw
    def policy(self)->Any:
        indices={name:self.request[key]['sha256'] for key,name in [('source_index','source-index.json'),('review_index','review-index.json'),('native_index','native-index.json')]}
        indices['issuer-request.json']=sha256(self.request_path.read_bytes())
        source=json.loads(self.blob(indices['source-index.json']))
        return SimpleNamespace(revision=self.request['revision'],identity=SimpleNamespace(runtime=source['runtime_source_sha256']),
            provenance_files=indices,issuer_code={name:sha256(path.read_bytes()) for name,path in self.codes.items()})


def test_original_actual_archive_chain_validates_without_becoming_current_proof()->None:
    q=api();repo=ArchivedRepository();policy=repo.policy()
    result=q.OriginalChainVerifier(repo,policy).verify()
    assert result.source['revision']==policy.revision
    assert result.source['runtime_source_sha256']==policy.identity.runtime
    assert result.proofs and result.observation['origin']=='linux_readonly'
    assert 'collector.py' in repo.loads  # Only its pure receipt algorithms ran.


@pytest.mark.parametrize('change',['revision','runtime','code','index'])
def test_old_receipts_cannot_be_relabelled_as_new_target(change:str)->None:
    q=api();repo=ArchivedRepository();policy=repo.policy()
    if change=='revision':policy.revision='1'*40
    elif change=='runtime':policy.identity.runtime='f'*64
    elif change=='code':policy.issuer_code['collector.py']='e'*64
    else:policy.provenance_files['native-index.json']='d'*64
    with pytest.raises(QualificationUnavailable):q.OriginalChainVerifier(repo,policy).verify()
