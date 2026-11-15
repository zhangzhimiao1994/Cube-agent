from __future__ import annotations

import pytest

from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical


def test_request_is_closed_and_cannot_carry_future_actual_or_old_business_grant() -> None:
    from agent_hub.qualification.installation import parse_installation_request
    value = {'schema':'root-installed-qualification-request-v1', 'revision':'1'*40,'tree':'2'*40,
        'release_stamp':'20261115000000','runtime_sha256':'a'*64, 'policy_sha256':'b'*64,
        'source_index_sha256':'c'*64,'review_index_sha256':'d'*64,'native_index_sha256':'e'*64,
        'native_receipt_sha256':'f'*64,'old_evidence_sha256':'0'*64,'provider_contracts_sha256':'1'*64,
        'max_lifetime_seconds':21600,'renew_before_seconds':600,'observation_max_age_seconds':30}
    assert parse_installation_request(_canonical(value)) == value
    for key in ('issued_at','valid_until','business_nonce','H','fenced'):
        with pytest.raises(QualificationUnavailable): parse_installation_request(_canonical({**value,key:True}))
    with pytest.raises(QualificationUnavailable): parse_installation_request(_canonical({**value,'renew_before_seconds':21600}))
