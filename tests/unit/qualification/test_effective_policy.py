from __future__ import annotations

from dataclasses import replace
from typing import TypedDict, cast

import pytest

from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical, sha256
from agent_hub.qualification.store import (
    InstallationPolicy,
    RootFileStore,
    RootNamespace,
    parse_policy,
)

from .test_lifecycle import evidence, manifest, wire
from .test_store import policy


def test_only_database_derived_policy_can_follow_root_manifest() -> None:
    from agent_hub.qualification.store import policy_document, validate_policy_derivation
    base=parse_policy(_canonical(policy()))
    effective=replace(base,catalog_version=base.catalog_version+1,identity=replace(base.identity,catalog='b'*64,settings='c'*64))
    validate_policy_derivation(base,effective)
    assert parse_policy(_canonical(policy_document(effective)))==effective
    for changed in (replace(effective,identity=replace(effective.identity,runtime='d'*64)),
                    replace(effective,max_lifetime_seconds=effective.max_lifetime_seconds+1),
                    replace(effective,tenant_id=__import__('uuid').uuid4())):
        with pytest.raises(QualificationUnavailable): validate_policy_derivation(base,changed)


def test_root_effective_policy_file_is_bound_to_actual_manifest_not_env() -> None:
    from agent_hub.qualification.store import policy_document
    base=parse_policy(_canonical(policy()))
    effective=replace(base,catalog_version=base.catalog_version+1)
    raw=_canonical(policy_document(effective));digest=sha256(raw)
    current=manifest(evidence(),generation=2,previous='a'*64)
    current.update(policy_sha256=digest,identity=policy_document(effective)['identity'])
    class Evidence:
        def read(self,name: str,*,maximum: int,expected_sha256: str) -> bytes:
            assert name=='review-qualification-policy-'+digest+'.json'
            assert expected_sha256==digest
            return raw
    class Store(RootFileStore):
        def __init__(self) -> None: self.evidence=cast(RootNamespace,Evidence())
        def installation(self) -> tuple[InstallationPolicy, str]: return base,'a'*64
        def read_manifest(self) -> bytes: return wire(current)
    assert Store().effective_installation()==(effective,digest)


def test_installed_reader_hot_switches_only_forward_without_environment_or_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_hub.qualification import installed
    from agent_hub.qualification.store import policy_document
    base=parse_policy(_canonical(policy()))
    changed=replace(base,catalog_version=base.catalog_version+1,identity=replace(base.identity,catalog='b'*64))
    class State(TypedDict):
        policy: InstallationPolicy
        digest: str
        generation: int
    state: State={'policy':base,'digest':'a'*64,'generation':1}
    class Store:
        def effective_installation(self) -> tuple[InstallationPolicy, str]: return state['policy'],state['digest']
        def read_manifest(self) -> bytes:
            current=manifest(evidence(),generation=state['generation'],previous=None if state['generation']==1 else 'a'*64)
            current.update(policy_sha256=state['digest'],identity=policy_document(state['policy'])['identity'])
            return wire(current)
    monkeypatch.setattr(installed,'RootFileStore',Store)
    reader=installed.InstalledEvidenceSource()
    first=reader._get()
    state.update({'policy':changed,'digest':'b'*64,'generation':2})
    assert reader._get() is not first and reader.policy==changed
    state.update({'policy':base,'digest':'a'*64,'generation':1})
    with pytest.raises(QualificationUnavailable,match='installed_generation_rollback'): reader._get()
