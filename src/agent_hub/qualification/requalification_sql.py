"""Pure bounded SQL for one existing Root-controlled held-PG-EX transaction.

No process, DSN, credential, Root lease, timer, issuer or execution API. The
Root parent owns the original filesystem EX and actual postgres pipe. A live
JSON line is not commit authority: readback precedes COMMIT; its actual command
completion must also be observed. On error/UNKNOWN the parent must not replay.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast
from uuid import UUID

from .database import LOCK_CLASS, LOCK_OBJECT, SCHEMA_SQL
from .database_packet import (
    _condition,
    _do,
    _epoch,
    _ids,
    _installed_sql,
    _json,
    _read_control,
    _role,
    _roles_sql,
    _uuid,
)
from .lifecycle import QualificationUnavailable, _digest, _need

MAX_JSON_LINE_BYTES = 16_777_216
MAX_SECRET_ROWS = 1024
_SCHEMA = "agent_hub_qualification"
_SEARCH = "SET LOCAL standard_conforming_strings=on;\nSET LOCAL search_path=pg_catalog,agent_hub_qualification,pg_temp;\nSET LOCAL client_min_messages=warning;\n"


def _privileged() -> str:
    return _condition(
        "session_user='postgres' AND current_user=session_user",
        "requalification_postgres_identity_required",
    ) + _condition(
        "SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname=session_user",
        "requalification_postgres_superuser_required",
    )


def _trigger_pin(owner: str) -> str:
    """Pin the actual ALL-secret EX body, not just a function name/owner."""
    marker = "CREATE OR REPLACE FUNCTION agent_hub_qualification.identity_changed()\n"
    _need(SCHEMA_SQL.count(marker) == 1, "requalification_trigger_source_shape")
    tail = SCHEMA_SQL.split(marker, 1)[1]
    header, sep, rest = tail.partition(" AS $$")
    _need(
        bool(sep)
        and header
        == (
            "RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER\n"
            "SET search_path = pg_catalog, agent_hub_qualification, pg_temp"
        ),
        "requalification_trigger_source_shape",
    )
    body, end, _ = rest.partition("$$;")
    _need(
        bool(end) and body.startswith("\n") and body.endswith("\n"),
        "requalification_trigger_source_shape",
    )
    expected = (
        "pg_catalog.convert_from(pg_catalog.decode('"
        + body.encode().hex()
        + "','hex'),'UTF8')"
    )
    return _condition(
        f"SELECT p.prosrc={expected} AND p.prosecdef AND NOT p.proretset AND p.prokind='f' "
        "AND p.prorettype='pg_catalog.trigger'::regtype "
        "AND p.prolang=(SELECT oid FROM pg_catalog.pg_language WHERE lanname='plpgsql') "
        "AND p.proconfig=ARRAY['search_path=pg_catalog, agent_hub_qualification, pg_temp']::text[] "
        f"AND pg_catalog.pg_get_userbyid(p.proowner)='{owner}' FROM pg_catalog.pg_proc p "
        "WHERE p.oid='agent_hub_qualification.identity_changed()'::regprocedure",
        "requalification_trigger_body_changed",
    )


def _control_expression() -> str:
    return (
        "(SELECT pg_catalog.jsonb_build_object('epoch',c.epoch,'policy_sha256',c.policy_sha256,"
        "'state',c.state,'tenant_id',c.tenant_id::text,'protected_secret_ids',"
        "pg_catalog.to_jsonb(ARRAY(SELECT s::text FROM pg_catalog.unnest(c.protected_secret_ids) s ORDER BY s::text))) "
        f"FROM {_SCHEMA}.control c WHERE c.singleton)"
    )


def _expected(value: Mapping[str, object]) -> dict[str, object]:
    _need(
        isinstance(value, Mapping)
        and set(value)
        == {"epoch", "policy_sha256", "state", "tenant_id", "protected_secret_ids"},
        "requalification_control_shape",
    )
    epoch, policy = _epoch(value["epoch"]), _digest(value["policy_sha256"])
    _need(
        type(value["state"]) is str and value["state"] == "REQUALIFICATION_REQUIRED",
        "requalification_state_required",
    )
    tenant, ids = value["tenant_id"], value["protected_secret_ids"]
    _need(
        type(tenant) is str and type(ids) is list and 0 < len(ids) <= MAX_SECRET_ROWS,
        "requalification_control_shape",
    )
    try:
        _need(str(UUID(cast(str, tenant))) == tenant, "requalification_control_shape")
        texts = cast(list[object], ids)
        _need(
            all(type(item) is str and str(UUID(item)) == item for item in texts),
            "requalification_control_shape",
        )
        canonical = [
            str(item) for item in _ids(tuple(UUID(cast(str, item)) for item in texts))
        ]
        _need(texts == canonical, "requalification_control_shape")
    except (ValueError, TypeError, AttributeError):
        raise QualificationUnavailable("requalification_control_shape") from None
    # Only the five validated facts, never arbitrary input fields/messages.
    return {
        "epoch": epoch,
        "policy_sha256": policy,
        "state": "REQUALIFICATION_REQUIRED",
        "tenant_id": tenant,
        "protected_secret_ids": canonical,
    }


def _held(transaction_id: int, backend_pid: int) -> str:
    txid = _epoch(transaction_id)
    _need(
        type(backend_pid) is int and 0 < backend_pid <= 2**31 - 1,
        "requalification_backend_pid",
    )
    return (
        _privileged()
        + _condition(
            f"pg_catalog.txid_current()={txid} AND pg_catalog.pg_backend_pid()={backend_pid}",
            "requalification_transaction_changed",
        )
        + _condition(
            "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_locks l "
            "WHERE l.pid=pg_catalog.pg_backend_pid() AND l.locktype='advisory' "
            f"AND l.classid={LOCK_CLASS}::oid AND l.objid={LOCK_OBJECT}::oid AND l.objsubid=2 "
            "AND l.database=(SELECT oid FROM pg_catalog.pg_database WHERE datname=pg_catalog.current_database()) "
            "AND l.mode='ExclusiveLock' AND l.granted)",
            "requalification_ex_not_held",
        )
    )


def _cas(expected: dict[str, object]) -> str:
    return _read_control() + _condition(
        f"actual_control IS NOT DISTINCT FROM {_json(expected)}",
        "requalification_control_cas_changed",
    )


def _output(schema: str) -> str:
    return (
        "SELECT pg_catalog.jsonb_build_object('schema','" + schema + "',"
        "'transaction_id',pg_catalog.txid_current(),'backend_pid',pg_catalog.pg_backend_pid(),"
        "'control'," + _control_expression() + ")::text;\n"
    )


def begin_requalification_sql(
    *, tenant_id: UUID, application_role: str, owner_role: str
) -> bytes:
    """Emit one bounded REQUAL snapshot, leaving this exact transaction/EX open."""
    tenant, app, owner = _uuid(tenant_id), _role(application_role), _role(owner_role)
    _need(len({app, owner, "postgres"}) == 3, "database_roles_not_independent")
    catalog_where = f"tenant_id='{tenant}'::uuid AND status='published'"
    setting_where = (
        f"tenant_id='{tenant}'::uuid AND kind='setting' AND resource_id='system'"
    )
    secret_where = f"tenant_id='{tenant}'::uuid"
    snapshot = (
        "pg_catalog.jsonb_build_object('schema','root-requalification-live-v1',"
        "'transaction_id',pg_catalog.txid_current(),'backend_pid',pg_catalog.pg_backend_pid(),"
        "'control'," + _control_expression() + ",'catalog_version',"
        f"(SELECT version FROM public.agent_hub_config_revisions WHERE {catalog_where}),"
        f"'catalog_document',(SELECT document FROM public.agent_hub_config_revisions WHERE {catalog_where}),"
        f"'system_settings',(SELECT payload FROM public.agent_hub_admin_resources WHERE {setting_where}),"
        "'secret_fingerprints',(SELECT COALESCE(pg_catalog.jsonb_object_agg('secret://'||id::text,fingerprint),"
        f"'{{}}'::jsonb) FROM public.agent_hub_secrets WHERE {secret_where}))"
    )
    body = (
        _privileged()
        + f"PERFORM pg_advisory_xact_lock({LOCK_CLASS},{LOCK_OBJECT});\n"
        + _roles_sql(app, owner, "postgres")
        + _installed_sql(app, owner)
        + _trigger_pin(owner)
        + _condition(
            f"SELECT pg_catalog.pg_get_userbyid(datdba)='{owner}' "
            "FROM pg_catalog.pg_database WHERE datname=pg_catalog.current_database()",
            "requalification_database_owner",
        )
        + _condition(
            f"SELECT pg_catalog.pg_get_userbyid(nspowner)='{owner}' "
            "FROM pg_catalog.pg_namespace WHERE nspname='public'",
            "requalification_public_schema_owner",
        )
        + _condition(
            f"NOT pg_catalog.has_schema_privilege('{app}','public','CREATE') "
            f"AND NOT pg_catalog.has_database_privilege('{app}',pg_catalog.current_database(),'CREATE')",
            "requalification_application_create",
        )
        + _condition(
            f"pg_catalog.has_database_privilege('{app}',pg_catalog.current_database(),'CONNECT') "
            f"AND pg_catalog.has_database_privilege('{app}',pg_catalog.current_database(),'TEMP') "
            f"AND pg_catalog.has_schema_privilege('{app}','public','USAGE')",
            "requalification_application_access",
        )
        + _read_control()
        + _condition(
            f"actual_control->>'state'='REQUALIFICATION_REQUIRED' "
            f"AND actual_control->>'tenant_id'='{tenant}'",
            "requalification_state_required",
        )
        + _condition(
            f"SELECT cardinality(protected_secret_ids) BETWEEN 1 AND {MAX_SECRET_ROWS} "
            f"AND array_position(protected_secret_ids,NULL) IS NULL FROM {_SCHEMA}.control WHERE singleton",
            "requalification_control_shape",
        )
        + _condition(
            f"SELECT count(*)=1 FROM public.agent_hub_config_revisions WHERE {catalog_where}",
            "requalification_catalog_ambiguous",
        )
        + _condition(
            f"SELECT count(*)=1 FROM public.agent_hub_admin_resources WHERE {setting_where}",
            "requalification_settings_ambiguous",
        )
        + _condition(
            f"SELECT version>0 AND pg_catalog.jsonb_typeof(document)='object' "
            f"AND pg_catalog.pg_column_size(document)<={MAX_JSON_LINE_BYTES} "
            f"FROM public.agent_hub_config_revisions WHERE {catalog_where}",
            "requalification_catalog_bound",
        )
        + _condition(
            f"SELECT pg_catalog.jsonb_typeof(payload)='object' "
            f"AND pg_catalog.pg_column_size(payload)<={MAX_JSON_LINE_BYTES} "
            f"FROM public.agent_hub_admin_resources WHERE {setting_where}",
            "requalification_settings_bound",
        )
        + _condition(
            f"SELECT count(*)<={MAX_SECRET_ROWS} AND COALESCE(bool_and("
            "fingerprint IS NOT NULL AND fingerprint ~ '^[a-f0-9]{64}$'),true) "
            f"FROM public.agent_hub_secrets WHERE {secret_where}",
            "requalification_secret_metadata_bound",
        )
        + f"live_snapshot := {snapshot};\n"
        + _condition(
            f"pg_catalog.pg_column_size(live_snapshot)<={MAX_JSON_LINE_BYTES} "
            f"AND pg_catalog.octet_length(live_snapshot::text)+1<={MAX_JSON_LINE_BYTES}",
            "requalification_snapshot_bound",
        )
    )
    return (
        "BEGIN;\n"
        + _SEARCH
        + _do(body, "DECLARE actual_control jsonb; live_snapshot jsonb;\n")
        + "SELECT "
        + snapshot
        + "::text;\n"
    ).encode("ascii")


def probe_requalification_sql(
    *, transaction_id: int, backend_pid: int, expected_control: Mapping[str, object]
) -> bytes:
    """Check an already-held EX; never open/reacquire a replacement transaction."""
    expected = _expected(expected_control)
    return (
        _SEARCH
        + _do(
            _held(transaction_id, backend_pid) + _cas(expected),
            "DECLARE actual_control jsonb;\n",
        )
        + _output("root-requalification-probe-v1")
    ).encode("ascii")


def commit_requalification_sql(
    *,
    transaction_id: int,
    backend_pid: int,
    expected_control: Mapping[str, object],
    new_policy_sha256: str,
    new_protected_secret_ids: tuple[UUID, ...],
) -> bytes:
    """CAS exactly REQUAL to ACTIVE, same epoch/tenant; parent owns policy proof."""
    expected = _expected(expected_control)
    policy, ids = _digest(new_policy_sha256), _ids(new_protected_secret_ids)
    tenant = expected["tenant_id"]
    array = "ARRAY[" + ",".join(f"'{item}'::uuid" for item in ids) + "]::uuid[]"
    target = {
        "epoch": expected["epoch"],
        "policy_sha256": policy,
        "state": "ACTIVE",
        "tenant_id": tenant,
        "protected_secret_ids": [str(item) for item in ids],
    }
    body = (
        _held(transaction_id, backend_pid)
        + _cas(expected)
        + _condition(
            f"SELECT count(*)={len(ids)} AND bool_and(fingerprint IS NOT NULL "
            "AND fingerprint ~ '^[a-f0-9]{64}$') FROM public.agent_hub_secrets "
            f"WHERE tenant_id='{tenant}'::uuid AND id=ANY({array})",
            "requalification_new_secret_changed",
        )
        + f"UPDATE {_SCHEMA}.control SET policy_sha256='{policy}',protected_secret_ids={array},state='ACTIVE' "
        f"WHERE singleton AND epoch={expected['epoch']} AND policy_sha256='{expected['policy_sha256']}' "
        f"AND state='REQUALIFICATION_REQUIRED' AND tenant_id='{tenant}'::uuid "
        "AND pg_catalog.to_jsonb(ARRAY(SELECT s::text FROM pg_catalog.unnest(protected_secret_ids) s ORDER BY s::text))="
        + _json(expected["protected_secret_ids"])
        + ";\n"
        + "GET DIAGNOSTICS changed = ROW_COUNT;\n"
        + _condition("changed=1", "requalification_control_cas_changed")
        + _read_control()
        + _condition(
            f"actual_control IS NOT DISTINCT FROM {_json(target)}",
            "requalification_readback_changed",
        )
    )
    return (
        _SEARCH
        + _do(body, "DECLARE actual_control jsonb; changed bigint;\n")
        + _output("root-requalification-precommit-v1")
        + "COMMIT;\n"
    ).encode("ascii")


def active_control(value: Mapping[str, object], tenant_id: UUID) -> dict[str, object]:
    """Closed five-fact ACTIVE target only, never an arbitrary state mode."""
    _need(isinstance(value, Mapping) and type(value.get('state')) is str and value.get('state') == 'ACTIVE',
          'finalization_active_required')
    expected = _expected({**value, 'state': 'REQUALIFICATION_REQUIRED'})
    _need(expected['tenant_id'] == str(_uuid(tenant_id)), 'finalization_tenant_changed')
    return {**expected, 'state': 'ACTIVE'}


def _finalization_invariants(app: str, owner: str, expected: dict[str, object]) -> str:
    # A readonly transaction cannot use _read_control(), which takes FOR UPDATE.
    return (
        _privileged()
        + _condition("pg_catalog.current_setting('transaction_read_only')='on'",
                     'finalization_readonly_required')
        + _roles_sql(app, owner, 'postgres') + _installed_sql(app, owner) + _trigger_pin(owner)
        + _condition(f"SELECT pg_catalog.pg_get_userbyid(datdba)='{owner}' FROM pg_catalog.pg_database "
                     "WHERE datname=pg_catalog.current_database()", 'requalification_database_owner')
        + _condition(f"SELECT pg_catalog.pg_get_userbyid(nspowner)='{owner}' FROM pg_catalog.pg_namespace "
                     "WHERE nspname='public'", 'requalification_public_schema_owner')
        + _condition(f"NOT pg_catalog.has_schema_privilege('{app}','public','CREATE') "
                     f"AND NOT pg_catalog.has_database_privilege('{app}',pg_catalog.current_database(),'CREATE')",
                     'requalification_application_create')
        + _condition(f"pg_catalog.has_database_privilege('{app}',pg_catalog.current_database(),'CONNECT') "
                     f"AND pg_catalog.has_database_privilege('{app}',pg_catalog.current_database(),'TEMP') "
                     f"AND pg_catalog.has_schema_privilege('{app}','public','USAGE')",
                     'requalification_application_access')
        + f"SELECT {_control_expression()} INTO actual_control;\n"
        + _condition(f"actual_control IS NOT DISTINCT FROM {_json(expected)}",
                     'finalization_control_changed')
    )


def _finalization_snapshot(tenant: UUID) -> str:
    return (
        "pg_catalog.jsonb_build_object('schema','root-finalization-live-v1',"
        "'transaction_id',pg_catalog.txid_current(),'backend_pid',pg_catalog.pg_backend_pid(),"
        "'control'," + _control_expression() + ",'catalog_version',"
        f"(SELECT version FROM public.agent_hub_config_revisions WHERE tenant_id='{tenant}'::uuid AND status='published'),"
        "'catalog_document',"
        f"(SELECT document FROM public.agent_hub_config_revisions WHERE tenant_id='{tenant}'::uuid AND status='published'),"
        "'system_settings',"
        f"(SELECT payload FROM public.agent_hub_admin_resources WHERE tenant_id='{tenant}'::uuid "
        "AND kind='setting' AND resource_id='system'),'secret_fingerprints',"
        "(SELECT COALESCE(pg_catalog.jsonb_object_agg('secret://'||id::text,fingerprint),'{}'::jsonb) "
        f"FROM public.agent_hub_secrets WHERE tenant_id='{tenant}'::uuid))"
    )


def begin_finalization_sql(*, tenant_id: UUID, application_role: str, owner_role: str,
                           expected_active_control: Mapping[str, object],
                           exclusive: bool = False) -> bytes:
    """Root-only READ ONLY frame while FS is REQUAL; no activation writes."""
    tenant, app, owner = _uuid(tenant_id), _role(application_role), _role(owner_role)
    _need(len({app, owner, 'postgres'}) == 3, 'database_roles_not_independent')
    expected = active_control(expected_active_control, tenant_id)
    snapshot = _finalization_snapshot(tenant)
    lock = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    body = (
        _privileged() + f"PERFORM {lock}({LOCK_CLASS},{LOCK_OBJECT});\n"
        + _finalization_invariants(app, owner, expected)
        + _condition(f"SELECT count(*)=1 FROM public.agent_hub_config_revisions "
                     f"WHERE tenant_id='{tenant}'::uuid AND status='published'", 'requalification_catalog_ambiguous')
        + _condition(f"SELECT count(*)=1 FROM public.agent_hub_admin_resources WHERE tenant_id='{tenant}'::uuid "
                     "AND kind='setting' AND resource_id='system'", 'requalification_settings_ambiguous')
        + _condition(f"SELECT version>0 AND pg_catalog.jsonb_typeof(document)='object' "
                     f"AND pg_catalog.pg_column_size(document)<={MAX_JSON_LINE_BYTES} "
                     f"FROM public.agent_hub_config_revisions WHERE tenant_id='{tenant}'::uuid AND status='published'",
                     'requalification_catalog_bound')
        + _condition(f"SELECT pg_catalog.jsonb_typeof(payload)='object' "
                     f"AND pg_catalog.pg_column_size(payload)<={MAX_JSON_LINE_BYTES} "
                     f"FROM public.agent_hub_admin_resources WHERE tenant_id='{tenant}'::uuid "
                     "AND kind='setting' AND resource_id='system'", 'requalification_settings_bound')
        + _condition(f"SELECT count(*)<={MAX_SECRET_ROWS} AND COALESCE(bool_and(fingerprint IS NOT NULL "
                     "AND fingerprint ~ '^[a-f0-9]{64}$'),true) FROM public.agent_hub_secrets "
                     f"WHERE tenant_id='{tenant}'::uuid", 'requalification_secret_metadata_bound')
        + f"live_snapshot := {snapshot};\n"
        + _condition(f"pg_catalog.pg_column_size(live_snapshot)<={MAX_JSON_LINE_BYTES} "
                     f"AND pg_catalog.octet_length(live_snapshot::text)+1<={MAX_JSON_LINE_BYTES}",
                     'requalification_snapshot_bound')
    )
    return ('BEGIN READ ONLY;\n' + _SEARCH
            + "SET LOCAL statement_timeout='4000ms';\nSET LOCAL lock_timeout='4000ms';\n"
            + _do(body, 'DECLARE actual_control jsonb; live_snapshot jsonb;\n')
            + 'SELECT ' + snapshot + '::text;\n').encode('ascii')


def probe_finalization_sql(*, tenant_id: UUID, application_role: str, owner_role: str,
                           expected_active_control: Mapping[str, object],
                           transaction_id: int, backend_pid: int, exclusive: bool = False) -> bytes:
    """Validate the same readonly transaction and held lock mode without reacquisition."""
    expected = active_control(expected_active_control, tenant_id)
    app, owner = _role(application_role), _role(owner_role)
    _need(len({app, owner, 'postgres'}) == 3, 'database_roles_not_independent')
    txid = _epoch(transaction_id)
    _need(type(backend_pid) is int and 0 < backend_pid <= 2**31 - 1, 'requalification_backend_pid')
    lock_mode = 'ExclusiveLock' if exclusive else 'ShareLock'
    lock_error = 'finalization_ex_not_held' if exclusive else 'finalization_sh_not_held'
    body = (_finalization_invariants(app, owner, expected)
            + _condition(f"pg_catalog.txid_current()={txid} AND pg_catalog.pg_backend_pid()={backend_pid}",
                         'requalification_transaction_changed')
            + _condition("SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_locks l WHERE l.pid=pg_catalog.pg_backend_pid() "
                         "AND l.locktype='advisory' "
                         f"AND l.classid={LOCK_CLASS}::oid AND l.objid={LOCK_OBJECT}::oid AND l.objsubid=2 "
                         "AND l.database=(SELECT oid FROM pg_catalog.pg_database WHERE datname=pg_catalog.current_database()) "
                         f"AND l.mode='{lock_mode}' AND l.granted)", lock_error))
    return (_SEARCH + _do(body, 'DECLARE actual_control jsonb;\n')
            + _output('root-finalization-probe-v1')).encode('ascii')
