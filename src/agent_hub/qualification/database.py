"""Root-installed DB identity fence. No connection/DDL execution at import time."""
from __future__ import annotations

import re

from .lifecycle import _need

# Separate two-int advisory-lock namespace, never reuse tenant bigint locks.
LOCK_CLASS = 1363953233
LOCK_OBJECT = 17

SCHEMA_SQL = r"""
CREATE SCHEMA IF NOT EXISTS agent_hub_qualification;
REVOKE ALL ON SCHEMA agent_hub_qualification FROM PUBLIC;
GRANT USAGE ON SCHEMA agent_hub_qualification TO PUBLIC;
CREATE TABLE IF NOT EXISTS agent_hub_qualification.control (
 singleton boolean PRIMARY KEY CHECK (singleton),
 epoch bigint NOT NULL CHECK (epoch > 0),
 policy_sha256 text NOT NULL CHECK (policy_sha256 ~ '^[a-f0-9]{64}$'),
 state text NOT NULL CHECK (state IN ('ACTIVE','REQUALIFICATION_REQUIRED','HELD_UNKNOWN')),
 tenant_id uuid NOT NULL,
 protected_secret_ids uuid[] NOT NULL
);
REVOKE ALL ON agent_hub_qualification.control FROM PUBLIC;
CREATE OR REPLACE FUNCTION agent_hub_qualification.validate_runtime_role()
RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, agent_hub_qualification, pg_temp AS $$
DECLARE guard_owner oid; caller oid;
BEGIN
 SELECT nspowner INTO STRICT guard_owner FROM pg_catalog.pg_namespace WHERE nspname='agent_hub_qualification';
 SELECT oid INTO STRICT caller FROM pg_catalog.pg_roles WHERE rolname=session_user;
 IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE oid=guard_owner
              AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole))
    OR EXISTS (SELECT 1 FROM pg_catalog.pg_roles r WHERE
         (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.oid=guard_owner)
         AND pg_has_role(caller,r.oid,'MEMBER'))
    OR (SELECT datdba FROM pg_catalog.pg_database WHERE datname=current_database()) <> guard_owner
    OR (SELECT nspowner FROM pg_catalog.pg_namespace WHERE nspname='public') <> guard_owner
    OR has_schema_privilege(caller,'public','CREATE')
    OR has_database_privilege(caller,current_database(),'CREATE')
    OR has_schema_privilege(caller,'agent_hub_qualification','CREATE')
    OR has_table_privilege(caller,'agent_hub_qualification.control','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')
    OR (SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname IN
          ('agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets')
          AND c.relowner=guard_owner) <> 3
    OR (SELECT relowner FROM pg_catalog.pg_class WHERE oid='agent_hub_qualification.control'::regclass) <> guard_owner
    OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='agent_hub_qualification'
          AND p.proname IN ('acquire_shared','identity_changed','validate_runtime_role')
          AND (p.proowner<>guard_owner OR NOT p.prosecdef))
    OR (SELECT count(*) FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid
         JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
         WHERE n.nspname='public' AND c.relname IN
           ('agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets')
         AND t.tgname='qualification_identity_changed' AND t.tgenabled='O'
         AND t.tgfoid='agent_hub_qualification.identity_changed()'::regprocedure) <> 3
 THEN
   RAISE EXCEPTION USING MESSAGE='qualification_database_role_unavailable', ERRCODE='55000';
 END IF;
END;
$$;
REVOKE ALL ON FUNCTION agent_hub_qualification.validate_runtime_role() FROM PUBLIC;
CREATE OR REPLACE FUNCTION agent_hub_qualification.acquire_shared(expected_policy text)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, agent_hub_qualification, pg_temp AS $$
DECLARE row agent_hub_qualification.control%ROWTYPE;
BEGIN
 PERFORM agent_hub_qualification.validate_runtime_role();
 PERFORM pg_advisory_xact_lock_shared(1363953233,17);
 SELECT * INTO STRICT row FROM agent_hub_qualification.control WHERE singleton;
 IF row.state <> 'ACTIVE' OR row.policy_sha256 <> expected_policy THEN
  RAISE EXCEPTION USING MESSAGE = 'qualification_identity_unavailable', ERRCODE = '55000';
 END IF;
 RETURN row.epoch;
END;
$$;
REVOKE ALL ON FUNCTION agent_hub_qualification.acquire_shared(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent_hub_qualification.acquire_shared(text) TO PUBLIC;
CREATE OR REPLACE FUNCTION agent_hub_qualification.identity_changed()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, agent_hub_qualification, pg_temp AS $$
DECLARE row agent_hub_qualification.control%ROWTYPE; affected boolean := false;
BEGIN
 -- Classify only stable row semantics before acquiring the exclusive lock.
 -- Never take a shared lock then upgrade: concurrent writers could deadlock.
 IF TG_TABLE_NAME = 'agent_hub_admin_resources' THEN
  IF TG_OP <> 'INSERT' THEN affected := OLD.kind = 'setting' AND OLD.resource_id = 'system'; END IF;
  IF TG_OP <> 'DELETE' THEN affected := affected OR (NEW.kind = 'setting' AND NEW.resource_id = 'system'); END IF;
 ELSIF TG_TABLE_NAME = 'agent_hub_config_revisions' THEN
  IF TG_OP <> 'INSERT' THEN affected := OLD.status = 'published'; END IF;
  IF TG_OP <> 'DELETE' THEN affected := affected OR NEW.status = 'published'; END IF;
 ELSIF TG_TABLE_NAME = 'agent_hub_secrets' THEN
  affected := true;
 END IF;
 IF NOT affected THEN
  IF TG_OP = 'DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
 END IF;
 PERFORM pg_advisory_xact_lock(1363953233,17);
 SELECT * INTO row FROM agent_hub_qualification.control WHERE singleton;
 IF NOT FOUND THEN
  IF TG_OP = 'DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
 END IF;
 affected := false;
 IF TG_TABLE_NAME = 'agent_hub_config_revisions' THEN
  IF TG_OP <> 'INSERT' THEN affected := OLD.tenant_id = row.tenant_id AND OLD.status = 'published'; END IF;
  IF TG_OP <> 'DELETE' THEN affected := affected OR (NEW.tenant_id = row.tenant_id AND NEW.status = 'published'); END IF;
 ELSIF TG_TABLE_NAME = 'agent_hub_admin_resources' THEN
  IF TG_OP <> 'INSERT' THEN affected := OLD.tenant_id = row.tenant_id AND OLD.kind = 'setting' AND OLD.resource_id = 'system'; END IF;
  IF TG_OP <> 'DELETE' THEN affected := affected OR (NEW.tenant_id = row.tenant_id AND NEW.kind = 'setting' AND NEW.resource_id = 'system'); END IF;
 ELSIF TG_TABLE_NAME = 'agent_hub_secrets' THEN
  IF TG_OP <> 'INSERT' THEN affected := OLD.tenant_id = row.tenant_id AND OLD.id = ANY(row.protected_secret_ids); END IF;
  IF TG_OP <> 'DELETE' THEN affected := affected OR (NEW.tenant_id = row.tenant_id AND NEW.id = ANY(row.protected_secret_ids)); END IF;
 ELSE
  RAISE EXCEPTION USING MESSAGE = 'qualification_trigger_table', ERRCODE = '55000';
 END IF;
 IF affected THEN
  UPDATE agent_hub_qualification.control SET epoch = epoch + 1, state = 'REQUALIFICATION_REQUIRED' WHERE singleton;
 END IF;
 IF TG_OP = 'DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
END;
$$;
REVOKE ALL ON FUNCTION agent_hub_qualification.identity_changed() FROM PUBLIC;
"""

TABLES = ("agent_hub_config_revisions", "agent_hub_admin_resources", "agent_hub_secrets")


def protected_table_sql(application_role: str, owner_role: str) -> tuple[str, ...]:
    """Normal root installation applies this, never a runtime application request.

    A distinct NOLOGIN owner must already exist. Table ownership is transferred
    so the app cannot disable its own identity trigger. Schema upgrades then use
    the privileged migration owner; do not silently keep app-owned guard tables.
    """
    for role in (application_role, owner_role):
        _need(re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,62}", role) is not None, "database_role")
    _need(application_role != owner_role, "database_owner_must_be_independent")
    statements: list[str] = []
    for table in TABLES:
        statements.extend((
            f'ALTER TABLE public.{table} OWNER TO "{owner_role}"',
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO "{application_role}"',
            f'DROP TRIGGER IF EXISTS qualification_identity_changed ON public.{table}',
            f'CREATE TRIGGER qualification_identity_changed BEFORE INSERT OR UPDATE OR DELETE ON public.{table} FOR EACH ROW EXECUTE FUNCTION agent_hub_qualification.identity_changed()',
        ))
    return tuple(statements)
