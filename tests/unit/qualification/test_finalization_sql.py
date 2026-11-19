"""Offline finalizer contracts, not native PostgreSQL evidence."""
from __future__ import annotations

import json
from uuid import UUID

import pytest

from agent_hub.qualification import database_packet
from agent_hub.qualification import requalification_sql as sql
from agent_hub.qualification.lifecycle import QualificationUnavailable

TENANT = UUID('11111111-1111-4111-8111-111111111111')
SECRET = '22222222-2222-4222-8222-222222222222'


def active() -> dict[str, object]:
    return {'epoch': 7, 'policy_sha256': 'a' * 64, 'state': 'ACTIVE',
            'tenant_id': str(TENANT), 'protected_secret_ids': [SECRET]}


def test_finalizer_is_readonly_sh_with_exact_control_and_installed_guards() -> None:
    raw = sql.begin_finalization_sql(tenant_id=TENANT, application_role='app', owner_role='guard',
                                     expected_active_control=active()).decode('ascii')
    assert raw.startswith('BEGIN READ ONLY;')
    assert 'pg_advisory_xact_lock_shared(1363953233,17)' in raw
    assert not any(word in raw for word in ('FOR UPDATE', 'UPDATE ', 'INSERT ', 'DELETE ', 'COMMIT;', 'CREATE ', 'ALTER '))
    assert database_packet._roles_sql('app', 'guard', 'postgres') in raw
    assert database_packet._installed_sql('app', 'guard') in raw
    assert sql._trigger_pin('guard') in raw
    assert json.dumps(active(), sort_keys=True, separators=(',', ':')).encode().hex() in raw
    for guard in ('transaction_read_only', 'database_owner', 'public_schema_owner',
                  'application_create', 'application_access', 'snapshot_bound',
                  'catalog_document', 'secret_fingerprints'):
        assert guard in raw


@pytest.mark.parametrize('key,value', [('state', 'REQUALIFICATION_REQUIRED'), ('epoch', True),
    ('extra_secret', 'must not pass'), ('protected_secret_ids', [SECRET, SECRET]),
    ('tenant_id', '33333333-3333-4333-8333-333333333333')])
def test_finalizer_rejects_nonclosed_nonactive_or_wrong_tenant(key: str, value: object) -> None:
    expected = active()
    expected[key] = value
    with pytest.raises(QualificationUnavailable):
        sql.begin_finalization_sql(tenant_id=TENANT, application_role='app', owner_role='guard',
                                  expected_active_control=expected)


def test_probe_rechecks_original_readonly_transaction_sh_and_control_without_relock() -> None:
    raw = sql.probe_finalization_sql(tenant_id=TENANT, application_role='app', owner_role='guard',
        expected_active_control=active(), transaction_id=123, backend_pid=456).decode('ascii')
    assert 'ShareLock' in raw and 'objsubid=2' in raw
    assert 'txid_current()=123' in raw and 'pg_backend_pid()=456' in raw
    assert "transaction_read_only" in raw
    assert not any(word in raw for word in ('BEGIN;', 'BEGIN READ', 'COMMIT;', 'FOR UPDATE', 'pg_advisory_xact_lock'))
    assert database_packet._roles_sql('app', 'guard', 'postgres') in raw


def test_recovery_finalizer_uses_readonly_ex_and_probes_the_same_lock() -> None:
    expected = active()
    shared = sql.begin_finalization_sql(tenant_id=TENANT, application_role='app', owner_role='guard',
                                        expected_active_control=expected)
    exclusive = sql.begin_finalization_sql(tenant_id=TENANT, application_role='app', owner_role='guard',
                                           expected_active_control=expected, exclusive=True)
    assert exclusive == shared.replace(b'pg_advisory_xact_lock_shared(', b'pg_advisory_xact_lock(')
    assert exclusive.startswith(b'BEGIN READ ONLY;')
    assert b"SET LOCAL statement_timeout='4000ms';" in exclusive
    assert b"SET LOCAL lock_timeout='4000ms';" in exclusive
    assert exclusive.index(b'pg_advisory_xact_lock(1363953233,17)') < exclusive.index(b'transaction_read_only')

    shared_probe = sql.probe_finalization_sql(tenant_id=TENANT, application_role='app', owner_role='guard',
        expected_active_control=expected, transaction_id=123, backend_pid=456)
    exclusive_probe = sql.probe_finalization_sql(tenant_id=TENANT, application_role='app', owner_role='guard',
        expected_active_control=expected, transaction_id=123, backend_pid=456, exclusive=True)
    assert exclusive_probe == shared_probe.replace(b"l.mode='ShareLock'", b"l.mode='ExclusiveLock'").replace(
        b'finalization_sh_not_held', b'finalization_ex_not_held')
    for guard in (b'txid_current()=123', b'pg_backend_pid()=456', b'objsubid=2', b'l.granted'):
        assert guard in exclusive_probe
    assert b'pg_advisory_xact_lock' not in exclusive_probe
