"""Pure, non-secret SQL packets for the existing privileged psql transport.

No I/O, credential lookup, Root lease imitation or SQL execution. The actual
Root parent must retain its original filesystem EX and validate pinned source,
policy/proofs and the psql exit status. JSON readback alone is not authority.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import cast
from uuid import UUID

from .database import LOCK_CLASS, LOCK_OBJECT, SCHEMA_SQL, TABLES, protected_table_sql
from .database_install import owner_statements
from .lifecycle import QualificationUnavailable, _digest, _need

_SCHEMA = "agent_hub_qualification"
_STATES = {"ACTIVE", "REQUALIFICATION_REQUIRED", "HELD_UNKNOWN"}


def _role(value: object) -> str:
    _need(
        type(value) is str
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", value) is not None,
        "database_role_name",
    )
    return cast(str, value)


def _epoch(value: object) -> int:
    _need(type(value) is int and 0 < value <= 2**63 - 1, "database_initial_control")
    return cast(int, value)


def _uuid(value: object) -> UUID:
    _need(type(value) is UUID, "database_initial_control")
    return cast(UUID, value)


def _ids(value: object) -> tuple[UUID, ...]:
    _need(
        type(value) is tuple and 0 < len(value) <= 1024, "database_protected_secret_ids"
    )
    result = tuple(_uuid(item) for item in cast(tuple[object, ...], value))
    _need(len(set(result)) == len(result), "database_protected_secret_ids")
    return tuple(sorted(result, key=str))


def _json(value: object) -> str:
    def check(item: object, depth: int = 0) -> None:
        _need(depth <= 64, "database_packet_json")
        if type(item) is dict:
            for key, child in cast(dict[object, object], item).items():
                _need(type(key) is str, "database_packet_json")
                check(child, depth + 1)
        elif type(item) is list:
            for child in cast(list[object], item):
                check(child, depth + 1)
        else:
            _need(
                item is None or type(item) in (str, bool, int, float),
                "database_packet_json",
            )

    check(value)
    try:
        raw = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise QualificationUnavailable("database_packet_json") from None
    _need(0 < len(raw) <= 16_777_216, "database_packet_json")
    # Input data never becomes SQL/DO delimiters or psql backslash commands.
    return f"convert_from(decode('{raw.hex()}','hex'),'UTF8')::jsonb"


def _condition(sql: str, code: str) -> str:
    return f"IF NOT COALESCE(({sql}),false) THEN RAISE EXCEPTION USING MESSAGE='{code}', ERRCODE='55000'; END IF;\n"


def _do(body: str, declarations: str = "") -> str:
    return (
        "DO $qualification_packet$\n"
        + declarations
        + "BEGIN\n"
        + body
        + "END;\n$qualification_packet$;\n"
    )


def _begin(migration_role: str | None = None) -> str:
    identity = "current_user=session_user"
    if migration_role is not None:
        identity += f" AND session_user='{migration_role}'"
    return (
        "BEGIN;\nSET LOCAL statement_timeout='60000ms';\n"
        "SET LOCAL lock_timeout='5000ms';\n"
        "SET LOCAL idle_in_transaction_session_timeout='65000ms';\n"
        "SET LOCAL standard_conforming_strings=on;\n"
        "SET LOCAL search_path=pg_catalog,public,pg_temp;\nSET LOCAL client_min_messages=warning;\n"
        + _do(
            _condition(identity, "database_migration_connection_required")
            + _condition(
                "SELECT rolsuper FROM pg_roles WHERE rolname=session_user",
                "database_privileged_os_postgres_required",
            )
            + f"PERFORM pg_advisory_xact_lock({LOCK_CLASS},{LOCK_OBJECT});\n"
        )
    )


def _roles_sql(app: str, owner: str, migration: str) -> str:
    return _condition(
        f"SELECT EXISTS(SELECT 1 FROM pg_roles a WHERE a.rolname='{app}' "
        "AND NOT a.rolsuper AND NOT a.rolbypassrls AND NOT a.rolcreaterole "
        "AND NOT EXISTS(SELECT 1 FROM pg_roles r WHERE "
        f"(r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolname IN ('{owner}','{migration}')) "
        "AND pg_has_role(a.oid,r.oid,'MEMBER'))) "
        f"AND EXISTS(SELECT 1 FROM pg_roles WHERE rolname='{owner}' "
        "AND NOT (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication OR rolinherit))",
        "database_roles_not_independent",
    )


def _owners_sql(owners: Mapping[str, str]) -> str:
    return (
        "SELECT COALESCE(jsonb_object_agg(c.relname,pg_get_userbyid(c.relowner)),'{}'::jsonb)="
        + _json(dict(owners))
        + " FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relkind='r' AND c.relname IN "
        "('agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets')"
    )


def _read_control() -> str:
    return (
        f"SELECT jsonb_build_object('epoch',c.epoch,'policy_sha256',c.policy_sha256,'state',c.state,"
        "'tenant_id',c.tenant_id::text,'protected_secret_ids',"
        "to_jsonb(ARRAY(SELECT s::text FROM unnest(c.protected_secret_ids) s ORDER BY s::text))) "
        f"INTO actual_control FROM {_SCHEMA}.control c WHERE c.singleton FOR UPDATE;\n"
        + _condition(
            f"SELECT count(*)<=1 AND bool_and(singleton) IS NOT FALSE FROM {_SCHEMA}.control",
            "database_control_cas_changed",
        )
    )


def _prior_control(value: Mapping[str, object] | None, epoch: int) -> str:
    if value is None:
        return "NULL::jsonb"
    _need(
        isinstance(value, Mapping)
        and set(value)
        == {"epoch", "policy_sha256", "state", "tenant_id", "protected_secret_ids"},
        "database_control_shape",
    )
    old = _epoch(value["epoch"])
    _need(epoch > old, "database_epoch_rollback")
    _digest(value["policy_sha256"])
    _need(
        type(value["state"]) is str and value["state"] in _STATES,
        "database_control_shape",
    )
    tenant = value["tenant_id"]
    ids = value["protected_secret_ids"]
    _need(
        type(tenant) is str and type(ids) is list and len(ids) <= 1024,
        "database_control_shape",
    )
    try:
        _need(str(UUID(cast(str, tenant))) == tenant, "database_control_shape")
        items = cast(list[object], ids)
        _need(
            all(type(item) is str and str(UUID(item)) == item for item in items),
            "database_control_shape",
        )
        _need(items == sorted(set(cast(list[str], items))), "database_control_shape")
    except (ValueError, TypeError, AttributeError):
        raise QualificationUnavailable("database_control_shape") from None
    return _json(dict(value))


def _installed_sql(app: str, owner: str) -> str:
    return (
        _condition(
            _owners_sql(dict.fromkeys(TABLES, owner)),
            "database_independent_owner_required",
        )
        + _condition(
            "SELECT pg_get_userbyid(n.nspowner)=" + f"'{owner}' "
            "AND (SELECT count(*)=1 AND bool_and(c.relowner=n.nspowner AND c.relkind='r') "
            "FROM pg_class c WHERE c.relnamespace=n.oid AND c.relname='control') "
            "AND (SELECT count(*)=3 AND bool_and(p.proowner=n.nspowner AND p.prosecdef "
            "AND p.proname IN ('acquire_shared','identity_changed','validate_runtime_role')) "
            "FROM pg_proc p WHERE p.pronamespace=n.oid) "
            f"FROM pg_namespace n WHERE n.nspname='{_SCHEMA}'",
            "database_guard_owner_install_failed",
        )
        + _condition(
            f"NOT has_schema_privilege('{app}','{_SCHEMA}','CREATE') "
            f"AND NOT has_table_privilege('{app}','{_SCHEMA}.control','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')",
            "database_application_guard_write",
        )
        + _condition(
            "SELECT count(*)=12 AND bool_and(has_table_privilege("
            + f"'{app}','public.'||t,p)) "
            "FROM unnest(ARRAY['agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets']) t "
            "CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) p",
            "database_application_crud_missing",
        )
        + _condition(
            "SELECT count(*)=3 AND bool_and(t.tgenabled='O' AND "
            f"t.tgfoid='{_SCHEMA}.identity_changed()'::regprocedure) "
            "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relname IN "
            "('agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets') "
            "AND t.tgname='qualification_identity_changed'",
            "database_identity_triggers_missing",
        )
    )


def _readback(schema: str) -> str:
    return (
        f"SELECT jsonb_build_object('schema','{schema}','epoch',epoch,'policy_sha256',policy_sha256,"
        "'state',state,'protected_secret_count',cardinality(protected_secret_ids)) "
        f"FROM {_SCHEMA}.control WHERE singleton;\nCOMMIT;\n"
    )


def render_install_sql(
    *,
    application_role: str,
    owner_role: str,
    migration_role: str,
    expected_owners: Mapping[str, str],
    expected_database_owner: str,
    expected_public_schema_owner: str,
    expected_application_create_public: bool,
    policy_sha256: str,
    epoch: int,
    tenant_id: UUID,
    protected_secret_ids: tuple[UUID, ...],
    expected_control: Mapping[str, object] | None,
    catalog_version: int,
    catalog_document: dict[str, object],
    system_settings: dict[str, object],
    secret_fingerprints: Mapping[str, str],
) -> bytes:
    """Render one atomic install/REQUAL packet; callers execute only via original transport."""
    app, owner, migration = map(_role, (application_role, owner_role, migration_role))
    _need(len({app, owner, migration}) == 3, "database_roles_not_independent")
    _need(
        isinstance(expected_owners, Mapping) and set(expected_owners) == set(TABLES),
        "database_owner_cas_shape",
    )
    owners = {table: _role(expected_owners[table]) for table in TABLES}
    db_owner, public_owner = _role(expected_database_owner), _role(expected_public_schema_owner)
    _need(type(expected_application_create_public) is bool, 'database_owner_cas_shape')
    policy, epoch, tenant = _digest(policy_sha256), _epoch(epoch), _uuid(tenant_id)
    ids = _ids(protected_secret_ids)
    prior = _prior_control(expected_control, epoch)
    _need(
        type(catalog_version) is int and 0 < catalog_version <= 2**63 - 1,
        "database_catalog_version",
    )
    _need(
        type(catalog_document) is dict and type(system_settings) is dict,
        "database_packet_json",
    )
    catalog, settings = _json(catalog_document), _json(system_settings)
    _need(
        isinstance(secret_fingerprints, Mapping)
        and 0 < len(secret_fingerprints) <= 1024,
        "database_secret_mapping",
    )
    fingerprints: dict[str, str] = {}
    for reference, digest in secret_fingerprints.items():
        _need(
            type(reference) is str
            and re.fullmatch(
                r"secret://[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}",
                reference,
            )
            is not None,
            "database_secret_mapping",
        )
        secret = UUID(reference.removeprefix("secret://"))
        fingerprints[str(secret)] = _digest(digest)
    _need(set(fingerprints) == {str(item) for item in ids}, "database_secret_mapping")
    array = "ARRAY[" + ",".join(f"'{item}'::uuid" for item in ids) + "]::uuid[]"
    desired = _json(
        {
            "epoch": epoch,
            "policy_sha256": policy,
            "state": "REQUALIFICATION_REQUIRED",
            "tenant_id": str(tenant),
            "protected_secret_ids": [str(item) for item in ids],
        }
    )
    before = (
        f"IF NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='{owner}') THEN\n"
        f'CREATE ROLE "{owner}" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;\nEND IF;\n'
        + _roles_sql(app, owner, migration)
        + _condition(_owners_sql(owners), "database_owner_cas_changed")
        + _condition(f"SELECT pg_get_userbyid(datdba)='{db_owner}' FROM pg_database WHERE datname=current_database()", "database_database_owner_cas_changed")
        + _condition(f"SELECT pg_get_userbyid(nspowner)='{public_owner}' AND has_schema_privilege('{app}','public','CREATE') IS {str(expected_application_create_public).lower()} FROM pg_namespace WHERE nspname='public'", "database_public_owner_cas_changed")
        + _condition(
            "SELECT count(*)=1 AND bool_and(version_num='0038_workspace_import') FROM public.alembic_version",
            "database_clock_head_changed",
        )
        + _condition(
            f"SELECT count(*)=1 AND bool_and(version={catalog_version} AND document={catalog}) "
            f"FROM public.agent_hub_config_revisions WHERE tenant_id='{tenant}'::uuid AND status='published'",
            "database_catalog_changed",
        )
        + _condition(
            f"SELECT count(*)=1 AND bool_and(payload={settings}) FROM public.agent_hub_admin_resources "
            f"WHERE tenant_id='{tenant}'::uuid AND kind='setting' AND resource_id='system'",
            "database_settings_changed",
        )
        + _condition(
            f"SELECT count(*)={len(ids)} AND COALESCE(jsonb_object_agg(id::text,fingerprint),'{{}}'::jsonb)="
            + _json(fingerprints)
            + f" FROM public.agent_hub_secrets WHERE tenant_id='{tenant}'::uuid AND id=ANY({array})",
            "database_secret_changed",
        )
        + f"IF to_regnamespace('{_SCHEMA}') IS NOT NULL THEN\n"
        + _condition(
            f"SELECT pg_get_userbyid(nspowner)='{owner}' FROM pg_namespace WHERE nspname='{_SCHEMA}'",
            "database_guard_owner_install_failed",
        )
        + f"END IF;\nIF to_regclass('{_SCHEMA}.control') IS NOT NULL THEN\n"
        + _condition(
            f"SELECT pg_get_userbyid(relowner)='{owner}' AND relkind='r' FROM pg_class "
            f"WHERE oid='{_SCHEMA}.control'::regclass",
            "database_guard_owner_install_failed",
        )
        + f"LOCK TABLE {_SCHEMA}.control IN EXCLUSIVE MODE;\n"
        + _read_control()
        + "END IF;\n"
        + _condition(
            f"actual_control IS NOT DISTINCT FROM {prior}",
            "database_control_cas_changed",
        )
    )
    after = (
        _roles_sql(app, owner, migration)
        + _installed_sql(app, owner)
        + _condition(f"SELECT pg_get_userbyid(datdba)='{owner}' AND NOT has_database_privilege('{app}',current_database(),'CREATE') FROM pg_database WHERE datname=current_database()", "database_database_owner_install_failed")
        + _condition(f"SELECT pg_get_userbyid(nspowner)='{owner}' AND NOT has_schema_privilege('{app}','public','CREATE') FROM pg_namespace WHERE nspname='public'", "database_public_owner_install_failed")
        + _read_control()
        + _condition(
            f"actual_control IS NOT DISTINCT FROM {prior}",
            "database_control_cas_changed",
        )
        + f"INSERT INTO {_SCHEMA}.control(singleton,epoch,policy_sha256,state,tenant_id,protected_secret_ids) "
        f"VALUES(true,{epoch},'{policy}','REQUALIFICATION_REQUIRED','{tenant}'::uuid,{array}) "
        "ON CONFLICT(singleton) DO UPDATE SET epoch=EXCLUDED.epoch,policy_sha256=EXCLUDED.policy_sha256,"
        "state=EXCLUDED.state,tenant_id=EXCLUDED.tenant_id,protected_secret_ids=EXCLUDED.protected_secret_ids;\n"
        + _read_control()
        + _condition(
            f"actual_control IS NOT DISTINCT FROM {desired}",
            "database_control_readback_changed",
        )
    )
    ddl = "\n".join(
        statement + ";"
        for statement in (*protected_table_sql(app, owner), *owner_statements(owner, app))
    )
    return (
        _begin(migration)
        + "LOCK TABLE public.agent_hub_config_revisions,public.agent_hub_admin_resources,public.agent_hub_secrets "
        "IN SHARE ROW EXCLUSIVE MODE;\n"
        + _do(before, "DECLARE actual_control jsonb;\n")
        + SCHEMA_SQL
        + "\n"
        + ddl
        + "\n"
        + _do(after, "DECLARE actual_control jsonb;\n")
        + _readback("qualification-db-install-v1")
    ).encode("ascii")


def render_activation_sql(
    *,
    policy_sha256: str,
    epoch: int,
    expected_state: str,
    tenant_id: UUID,
    protected_secret_ids: tuple[UUID, ...],
) -> bytes:
    """Activate exactly the prepared REQUAL row, never retry ACTIVE/UNKNOWN."""
    policy, epoch, tenant = _digest(policy_sha256), _epoch(epoch), _uuid(tenant_id)
    ids = _ids(protected_secret_ids)
    _need(
        type(expected_state) is str and expected_state == "REQUALIFICATION_REQUIRED",
        "database_activation_state",
    )
    expected = {
        "epoch": epoch,
        "policy_sha256": policy,
        "state": expected_state,
        "tenant_id": str(tenant),
        "protected_secret_ids": [str(item) for item in ids],
    }
    body = (
        _read_control()
        + _condition(
            f"actual_control IS NOT DISTINCT FROM {_json(expected)}",
            "database_activation_cas_changed",
        )
        + f"UPDATE {_SCHEMA}.control SET state='ACTIVE' WHERE singleton AND epoch={epoch} "
        f"AND policy_sha256='{policy}' AND state='REQUALIFICATION_REQUIRED' AND tenant_id='{tenant}'::uuid "
        "AND to_jsonb(ARRAY(SELECT s::text FROM unnest(protected_secret_ids) s ORDER BY s::text))="
        + _json([str(item) for item in ids])
        + ";\nGET DIAGNOSTICS changed = ROW_COUNT;\n"
        + _condition("changed=1", "database_activation_cas_changed")
        + _read_control()
        + _condition(
            f"actual_control IS NOT DISTINCT FROM {_json({**expected, 'state': 'ACTIVE'})}",
            "database_activation_readback_changed",
        )
    )
    return (
        _begin()
        + _do(body, "DECLARE actual_control jsonb; changed bigint;\n")
        + _readback("qualification-db-activation-v1")
    ).encode("ascii")
