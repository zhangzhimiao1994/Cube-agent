"""Offline renderer contracts; these are not PostgreSQL execution evidence."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest

from agent_hub.qualification import database, database_install, database_packet
from agent_hub.qualification.lifecycle import QualificationUnavailable

TENANT = UUID("11111111-1111-4111-8111-111111111111")
SECRET = UUID("22222222-2222-4222-8222-222222222222")
POLICY = "a" * 64


def _inputs() -> dict[str, Any]:
    return {
        "application_role": "agent_hub",
        "owner_role": "agent_hub_qualification_owner",
        "migration_role": "postgres",
        "expected_owners": {table: "agent_hub" for table in database.TABLES},
        "expected_database_owner": "agent_hub",
        "expected_public_schema_owner": "pg_database_owner",
        "expected_application_create_public": True,
        "policy_sha256": POLICY,
        "epoch": 1,
        "tenant_id": TENANT,
        "protected_secret_ids": (SECRET,),
        "expected_control": None,
        "catalog_version": 11,
        "catalog_document": {
            "models": [{"name": "public model", "api_key_ref": "secret://" + str(SECRET)}]
        },
        "system_settings": {"approval_review": {"enabled": True}},
        "secret_fingerprints": {"secret://" + str(SECRET): "b" * 64},
    }


def test_install_packet_reuses_actual_ddl_and_closes_live_inputs_before_requal() -> None:
    value = _inputs()
    packet = database_packet.render_install_sql(**value)
    assert type(packet) is bytes and packet == database_packet.render_install_sql(**value)
    sql = packet.decode("ascii")
    assert sql.startswith("BEGIN;\n") and sql.endswith("COMMIT;\n")
    assert database.SCHEMA_SQL in sql
    for statement in (
        *database.protected_table_sql(value["application_role"], value["owner_role"]),
        *database_install.owner_statements(value["owner_role"]),
    ):
        assert statement + ";" in sql
    for code in (
        "database_migration_connection_required",
        "database_privileged_os_postgres_required",
        "database_owner_cas_changed",
        "database_catalog_changed",
        "database_settings_changed",
        "database_secret_changed",
        "database_clock_head_changed",
        "database_control_cas_changed",
    ):
        assert code in sql
    assert sql.index("database_control_cas_changed") < sql.index(database.SCHEMA_SQL)
    assert sql.index("database_catalog_changed") < sql.index(database.SCHEMA_SQL)
    assert 'CREATE ROLE "agent_hub_qualification_owner" NOLOGIN NOSUPERUSER' in sql
    assert "REQUALIFICATION_REQUIRED" in sql and "'ACTIVE'" not in sql.replace(
        database.SCHEMA_SQL, ""
    )
    assert "pg_advisory_xact_lock(1363953233,17)" in sql
    assert "FOR UPDATE" in sql and "LOCK TABLE public.agent_hub_config_revisions" in sql
    assert "secret_fingerprints" not in sql  # No copying the supplied mapping into readback.
    assert "jsonb_build_object('schema','qualification-db-install-v1'" in sql


def test_install_packet_requires_exactly_one_workspace_import_head() -> None:
    sql = database_packet.render_install_sql(**_inputs()).decode("ascii")
    guard = (
        "SELECT count(*)=1 AND bool_and(version_num='0038_workspace_import') "
        "FROM public.alembic_version"
    )
    assert guard in sql
    assert sql.index(guard) < sql.index(database.SCHEMA_SQL)


def test_data_cannot_escape_sql_or_create_psql_commands() -> None:
    value = _inputs()
    payload = {
        "text": "'; END; $$; DROP ROLE postgres; --\n\\! whoami\n中文",
        "nested": [None, 12, True],
    }
    value["catalog_document"] = payload
    sql = database_packet.render_install_sql(**value).decode("ascii")
    encoded = (
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        .encode()
        .hex()
    )
    assert "decode('" + encoded + "','hex')" in sql
    assert "DROP ROLE postgres" not in sql and "\\! whoami" not in sql


@pytest.mark.parametrize(
    "name,bad",
    [
        ("application_role", 'app"; DROP ROLE postgres; --'),
        ("owner_role", "所有者"),
        ("epoch", True),
        ("catalog_version", 0),
        ("policy_sha256", "A" * 64),
        ("tenant_id", str(TENANT)),
        ("protected_secret_ids", (SECRET, SECRET)),
        ("expected_owners", {"unknown": "agent_hub"}),
        (
            "secret_fingerprints",
            {"secret://33333333-3333-4333-8333-333333333333": "b" * 64},
        ),
        ("catalog_document", {"number": float("nan")}),
    ],
)
def test_install_packet_rejects_unbound_or_untyped_inputs(name: str, bad: object) -> None:
    value = _inputs()
    value[name] = bad
    with pytest.raises(QualificationUnavailable):
        database_packet.render_install_sql(**value)


def test_existing_control_requires_full_cas_and_monotonic_epoch() -> None:
    value = _inputs()
    prior = {
        "epoch": 1,
        "policy_sha256": "c" * 64,
        "state": "ACTIVE",
        "tenant_id": str(TENANT),
        "protected_secret_ids": [str(SECRET)],
    }
    value.update(expected_control=prior, epoch=2)
    packet = database_packet.render_install_sql(**value)
    expected_hex = (
        json.dumps(prior, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode().hex()
    )
    assert expected_hex.encode() in packet
    value["epoch"] = 1
    with pytest.raises(QualificationUnavailable, match="database_epoch_rollback"):
        database_packet.render_install_sql(**value)
    value.update(epoch=2, expected_control={**prior, "extra": "never copy"})
    with pytest.raises(QualificationUnavailable):
        database_packet.render_install_sql(**value)


def test_activation_is_exact_prepared_identity_and_single_requal_transition() -> None:
    value: dict[str, Any] = {
        "policy_sha256": POLICY,
        "epoch": 1,
        "expected_state": "REQUALIFICATION_REQUIRED",
        "tenant_id": TENANT,
        "protected_secret_ids": (SECRET,),
    }
    sql = database_packet.render_activation_sql(**value).decode("ascii")
    assert sql.startswith("BEGIN;\n") and sql.endswith("COMMIT;\n")
    assert "pg_advisory_xact_lock(1363953233,17)" in sql
    assert "FOR UPDATE" in sql and "GET DIAGNOSTICS changed = ROW_COUNT" in sql
    assert "database_activation_cas_changed" in sql and "SET state='ACTIVE'" in sql
    assert str(TENANT) in sql and POLICY in sql
    assert json.dumps([str(SECRET)], separators=(",", ":")).encode().hex() in sql
    assert "CREATE " not in sql and "ALTER " not in sql
    value["expected_state"] = "ACTIVE"
    with pytest.raises(QualificationUnavailable):
        database_packet.render_activation_sql(**value)
