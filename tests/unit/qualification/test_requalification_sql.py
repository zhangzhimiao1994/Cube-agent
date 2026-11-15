"""Offline held-transaction SQL contracts; not PostgreSQL execution evidence."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest

from agent_hub.qualification import database_packet, requalification_sql
from agent_hub.qualification.database import SCHEMA_SQL
from agent_hub.qualification.lifecycle import QualificationUnavailable

TENANT = UUID("11111111-1111-4111-8111-111111111111")
SECRET = UUID("22222222-2222-4222-8222-222222222222")
NEW_SECRET = UUID("33333333-3333-4333-8333-333333333333")


def _control() -> dict[str, object]:
    return {
        "epoch": 7,
        "policy_sha256": "a" * 64,
        "state": "REQUALIFICATION_REQUIRED",
        "tenant_id": str(TENANT),
        "protected_secret_ids": [str(SECRET)],
    }


def _held() -> dict[str, Any]:
    return {
        "transaction_id": 123456,
        "backend_pid": 321,
        "expected_control": _control(),
    }


def test_begin_holds_actual_ex_and_emits_only_bounded_metadata_without_commit() -> None:
    raw = requalification_sql.begin_requalification_sql(
        tenant_id=TENANT,
        application_role="agent_hub",
        owner_role="agent_hub_qualification_owner",
    )
    sql = raw.decode("ascii")
    assert sql.startswith("BEGIN;\n") and not any(
        word in sql
        for word in ("COMMIT;", "CREATE ", "ALTER ", "UPDATE ", "DELETE ", "INSERT ")
    )
    assert (
        "session_user='postgres'" in sql
        and "current_user=session_user" in sql
        and "rolsuper" in sql
    )
    assert sql.count("PERFORM pg_advisory_xact_lock(1363953233,17)") == 1
    assert (
        database_packet._roles_sql(
            "agent_hub", "agent_hub_qualification_owner", "postgres"
        )
        in sql
    )
    assert (
        database_packet._installed_sql("agent_hub", "agent_hub_qualification_owner")
        in sql
    )
    for word in (
        "database_owner",
        "public_schema_owner",
        "root-requalification-live-v1",
        "catalog_version",
        "catalog_document",
        "system_settings",
        "secret_fingerprints",
        "txid_current()",
        "pg_backend_pid()",
        "octet_length",
        "16777216",
        "1024",
    ):
        assert word in sql
    assert (
        "status='published'" in sql
        and "kind='setting'" in sql
        and "resource_id='system'" in sql
    )
    assert "'REQUALIFICATION_REQUIRED'" in sql
    assert all(
        word not in sql.lower()
        for word in ("ciphertext", "password", "pg_authid", "key_id")
    )


def test_probe_verifies_exact_backend_transaction_lock_and_full_control_without_reacquire() -> (
    None
):
    sql = requalification_sql.probe_requalification_sql(**_held()).decode("ascii")
    assert not any(
        word in sql
        for word in ("BEGIN;", "COMMIT;", "pg_advisory_xact_lock(", "SET state=")
    )
    for word in (
        "pg_catalog.pg_locks",
        "ExclusiveLock",
        "granted",
        "objsubid=2",
        "123456",
        "321",
        "1363953233",
        "17",
        "txid_current()",
        "pg_backend_pid()",
        "requalification_transaction_changed",
        "requalification_ex_not_held",
        "requalification_control_cas_changed",
    ):
        assert word in sql
    expected = (
        json.dumps(_control(), sort_keys=True, separators=(",", ":")).encode().hex()
    )
    assert expected in sql


def test_begin_pins_actual_all_secret_trigger_source_and_metadata() -> None:
    body = (
        SCHEMA_SQL.split(
            "CREATE OR REPLACE FUNCTION agent_hub_qualification.identity_changed()\n", 1
        )[1]
        .split(" AS $$", 1)[1]
        .split("$$;", 1)[0]
    )
    assert body.index("PERFORM pg_advisory_xact_lock(") < body.index(
        "ANY(row.protected_secret_ids)"
    )
    assert "ELSIF TG_TABLE_NAME = 'agent_hub_secrets' THEN\n  affected := true;" in body
    sql = requalification_sql.begin_requalification_sql(
        tenant_id=TENANT,
        application_role="agent_hub",
        owner_role="agent_hub_qualification_owner",
    ).decode("ascii")
    assert body.encode().hex() in sql
    assert "p.prosrc=" in sql and "p.proconfig=ARRAY[" in sql
    assert "'pg_catalog.trigger'::regtype" in sql and "lanname='plpgsql'" in sql
    assert "requalification_trigger_body_changed" in sql


def test_commit_keeps_actual_epoch_updates_only_control_then_readback_before_commit() -> (
    None
):
    sql = requalification_sql.commit_requalification_sql(
        **_held(), new_policy_sha256="b" * 64, new_protected_secret_ids=(NEW_SECRET,)
    ).decode("ascii")
    assert not sql.startswith("BEGIN") and sql.endswith("COMMIT;\n")
    assert "pg_advisory_xact_lock(" not in sql
    assert "UPDATE agent_hub_qualification.control SET policy_sha256=" in sql
    assert "state='ACTIVE'" in sql and "GET DIAGNOSTICS changed = ROW_COUNT" in sql
    assert (
        "epoch+1" not in sql and "epoch = epoch +" not in sql and "SET epoch" not in sql
    )
    assert "requalification_new_secret_changed" in sql
    assert "root-requalification-precommit-v1" in sql
    assert sql.index("root-requalification-precommit-v1") < sql.rindex("COMMIT;")
    assert not any(
        word in sql
        for word in ("CREATE ", "ALTER ", "INSERT ", "DELETE ", "now()", "expires_at")
    )


@pytest.mark.parametrize(
    "key,bad",
    [
        ("transaction_id", True),
        ("transaction_id", 0),
        ("backend_pid", False),
        ("backend_pid", 2**31),
        ("expected_control", {**_control(), "state": "HELD_UNKNOWN"}),
        ("expected_control", {**_control(), "epoch": True}),
        (
            "expected_control",
            {**_control(), "tenant_id": str(TENANT).upper().replace("1111", "FFFF", 1)},
        ),
        (
            "expected_control",
            {**_control(), "protected_secret_ids": [str(SECRET), str(SECRET)]},
        ),
        ("expected_control", {**_control(), "source": "never copy"}),
    ],
)
def test_held_identity_rejects_untyped_unknown_or_non_requal_controls(
    key: str, bad: object
) -> None:
    value = _held()
    value[key] = bad
    with pytest.raises(QualificationUnavailable):
        requalification_sql.probe_requalification_sql(**value)


def test_begin_and_new_policy_reject_injection_and_unbound_secret_ids() -> None:
    with pytest.raises(QualificationUnavailable):
        requalification_sql.begin_requalification_sql(
            tenant_id=TENANT,
            application_role="app;DROP ROLE postgres",
            owner_role="owner",
        )
    with pytest.raises(QualificationUnavailable):
        requalification_sql.commit_requalification_sql(
            **_held(),
            new_policy_sha256="B" * 64,
            new_protected_secret_ids=(NEW_SECRET,),
        )
    with pytest.raises(QualificationUnavailable):
        requalification_sql.commit_requalification_sql(
            **_held(),
            new_policy_sha256="b" * 64,
            new_protected_secret_ids=(NEW_SECRET, NEW_SECRET),
        )
