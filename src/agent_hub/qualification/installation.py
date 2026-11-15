"""Closed first-install protocol. Request is preparation, never actual authority.

Root determines issuance time only after target proof and actual installation
validation. Old expired evidence is retained as billing lineage, not admission.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import cast

from .lifecycle import _canonical, _digest, _need, _object, _timestamp, sha256
from .store import InstallationPolicy, parse_policy

REQUEST_FIELDS = frozenset({'schema','revision','tree','release_stamp','runtime_sha256','policy_sha256',
    'source_index_sha256','review_index_sha256','native_index_sha256','native_receipt_sha256',
    'old_evidence_sha256','provider_contracts_sha256','max_lifetime_seconds','renew_before_seconds',
    'observation_max_age_seconds'})
RECEIPT_FIELDS = frozenset({'schema','request_sha256','policy_sha256','revision','tree','release_stamp',
    'runtime_sha256','epoch','issued_at','valid_until','evidence_sha256','manifest_sha256',
    'original_issuer_request_sha256','source_index_sha256','review_index_sha256','native_index_sha256',
    'native_receipt_sha256'})


def parse_installation_request(raw: bytes) -> dict[str, object]:
    value = _object(raw, 16384)
    _need(set(value) == REQUEST_FIELDS and value['schema'] == 'root-installed-qualification-request-v1', 'installation_request_shape')
    for name in ('revision','tree'):
        _need(type(value[name]) is str and re.fullmatch('[a-f0-9]{40}',cast(str,value[name])) is not None, 'installation_target')
    _need(type(value['release_stamp']) is str and re.fullmatch('[0-9]{14}',value['release_stamp']) is not None,'installation_target')
    for name in REQUEST_FIELDS:
        if name.endswith('_sha256'): _digest(value[name])
    for name in ('max_lifetime_seconds','renew_before_seconds','observation_max_age_seconds'):
        _need(type(value[name]) is int and 0 < cast(int,value[name]) <= 2**31-1, 'installation_policy_window')
    _need(cast(int,value['renew_before_seconds']) < cast(int,value['max_lifetime_seconds'])
          and cast(int,value['observation_max_age_seconds']) < cast(int,value['max_lifetime_seconds']), 'installation_policy_window')
    return value


def validate_installation_request(raw: bytes, *, policy_raw: bytes, old_evidence: bytes) -> InstallationPolicy:
    request = parse_installation_request(raw)
    policy = parse_policy(policy_raw)
    _need(sha256(policy_raw) == request['policy_sha256'] and sha256(old_evidence) == request['old_evidence_sha256'], 'installation_material_pin')
    for name in ('revision','tree','release_stamp','max_lifetime_seconds','renew_before_seconds','observation_max_age_seconds'):
        _need(getattr(policy,name) == request[name], 'installation_policy_binding')
    _need(policy.identity.runtime == request['runtime_sha256']
          and policy.identity.provider_contracts == request['provider_contracts_sha256'], 'installation_policy_identity')
    for name, leaf in (('source_index_sha256','source-index.json'),('review_index_sha256','review-index.json'),
                       ('native_index_sha256','native-index.json'),('native_receipt_sha256','native-receipt.json')):
        _need(policy.provenance_files.get(leaf) == request[name], 'installation_provenance_binding')
    old = _object(old_evidence, 131072)
    contracts = old.get('billing_contracts')
    _need(type(contracts) is list and 0 < len(cast(list[object],contracts)) <= 1024, 'installation_old_billing')
    _need(all(type(item) is dict for item in cast(list[object],contracts)), 'installation_old_billing')
    rows = sorted(cast(list[dict[str,object]],contracts), key=lambda item:(str(item.get('tenant_id')),str(item.get('deployment_id'))))
    _need(sha256(_canonical(rows)) == policy.identity.provider_contracts, 'installation_old_billing')
    return policy


def validate_installation_receipt(raw: bytes, *, request_raw: bytes, evidence: bytes, manifest: bytes,
                                  now: datetime) -> Mapping[str, object]:
    from .lifecycle import parse_manifest
    request = parse_installation_request(request_raw)
    value = _object(raw, 16384)
    _need(set(value) == RECEIPT_FIELDS and value['schema'] == 'root-installed-qualification-receipt-v1', 'installation_receipt_shape')
    _need(value['request_sha256'] == sha256(request_raw), 'installation_receipt_request')
    for name in ('revision','tree','release_stamp','runtime_sha256','policy_sha256','source_index_sha256',
                 'review_index_sha256','native_index_sha256','native_receipt_sha256'):
        _need(value[name] == request[name], 'installation_receipt_target')
    for name in RECEIPT_FIELDS:
        if name.endswith('_sha256'): _digest(value[name])
    issued, expiry = _timestamp(value['issued_at']), _timestamp(value['valid_until'])
    # Freshness is enforced by the Root issuer against its live observation.
    # Later readback verifies the unchanged six-hour certificate, not a fake
    # requirement to consume an actual receipt within another 30-second window.
    _need(issued <= now < expiry and (expiry-issued).total_seconds() == request['max_lifetime_seconds'], 'installation_receipt_window')
    current = parse_manifest(manifest)
    _need(type(value['epoch']) is int and value['epoch'] > 0
          and current.policy_sha256 == value['policy_sha256'] and current.identity.runtime == value['runtime_sha256']
          and current.issued_at == issued and current.valid_until == expiry and current.state == 'ACTIVE'
          and current.evidence_sha256 == value['evidence_sha256'] == sha256(evidence)
          and value['manifest_sha256'] == sha256(manifest), 'installation_receipt_manifest')
    return value
