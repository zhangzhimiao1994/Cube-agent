"""Finite real PostgreSQL role/owner audit; never reads DSNs or password catalogs."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .lifecycle import QualificationUnavailable, _need

PROTECTED_TABLES = ("agent_hub_config_revisions", "agent_hub_admin_resources", "agent_hub_secrets")

ROLE_AUDIT_SQL = """
WITH app AS (SELECT * FROM pg_catalog.pg_roles WHERE rolname=:application_role),
 owner_role AS (SELECT * FROM pg_catalog.pg_roles WHERE rolname=:owner_role),
 migration AS (SELECT * FROM pg_catalog.pg_roles WHERE rolname=:migration_role)
SELECT app.rolname::text AS application_role, owner_role.rolname::text AS owner_role,
 migration.rolname::text AS migration_role,
 pg_get_userbyid(d.datdba)::text AS database_owner,
 pg_get_userbyid(pub.nspowner)::text AS public_schema_owner,
 pg_has_role(app.oid,d.datdba,'MEMBER') AS application_database_owner_member,
 pg_has_role(app.oid,pub.nspowner,'MEMBER') AS application_public_schema_owner_member,
 has_schema_privilege(app.oid,'public','CREATE') AS application_create_public,
 has_database_privilege(app.oid,current_database(),'CREATE') AS application_create_database,
 app.rolsuper AS application_superuser, app.rolbypassrls AS application_bypassrls,
 app.rolcreaterole AS application_createrole,
 pg_catalog.pg_has_role(app.oid,owner_role.oid,'MEMBER') AS application_member_of_owner,
 pg_catalog.pg_has_role(app.oid,migration.oid,'MEMBER') AS application_member_of_migration,
 owner_role.rolcanlogin AS owner_login, owner_role.rolsuper AS owner_superuser,
 owner_role.rolbypassrls AS owner_bypassrls,
 (migration.rolsuper OR pg_catalog.pg_has_role(migration.oid,owner_role.oid,'MEMBER')) AS migration_can_own,
 (SELECT COALESCE(jsonb_object_agg(c.relname,pg_catalog.pg_get_userbyid(c.relowner)), '{}'::jsonb)
  FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname='public' AND c.relname IN
   ('agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets')
 ) AS protected_table_owners
FROM app CROSS JOIN owner_role CROSS JOIN migration
 CROSS JOIN pg_catalog.pg_database d CROSS JOIN pg_catalog.pg_namespace pub
 WHERE d.datname=current_database() AND pub.nspname='public'
"""


@dataclass(frozen=True, slots=True)
class RoleAudit:
    application_role: str
    owner_role: str
    migration_role: str
    application_superuser: bool
    application_bypassrls: bool
    application_createrole: bool
    application_member_of_owner: bool
    application_member_of_migration: bool
    owner_login: bool
    owner_superuser: bool
    owner_bypassrls: bool
    migration_can_own: bool
    protected_table_owners: Mapping[str, str]
    database_owner: str
    public_schema_owner: str
    application_database_owner_member: bool
    application_public_schema_owner_member: bool
    application_create_public: bool
    application_create_database: bool


def validate_role_audit(audit: RoleAudit, *, require_protected_owners: bool = True) -> None:
    _need(len({audit.application_role, audit.owner_role, audit.migration_role}) == 3, "database_roles_not_independent")
    forbidden = ("application_superuser", "application_bypassrls", "application_createrole",
                 "application_member_of_owner", "application_member_of_migration",
                 "owner_login", "owner_superuser", "owner_bypassrls")
    for field in forbidden:
        value = getattr(audit, field)
        _need(type(value) is bool and value is False, "database_" + field)
    _need(type(audit.migration_can_own) is bool and audit.migration_can_own, "database_privileged_migration_required")
    _need(set(audit.protected_table_owners) == set(PROTECTED_TABLES), "database_protected_tables_missing")
    if require_protected_owners:
        _need(audit.database_owner == audit.public_schema_owner == audit.owner_role, "database_schema_owner_not_independent")
        for field in ("application_database_owner_member", "application_public_schema_owner_member", "application_create_public", "application_create_database"):
            _need(getattr(audit, field) is False, "database_"+field)
        _need(all(owner == audit.owner_role for owner in audit.protected_table_owners.values()), "database_independent_owner_required")


async def read_role_audit(session: AsyncSession, *, application_role: str, owner_role: str, migration_role: str) -> RoleAudit:
    for role in (application_role, owner_role, migration_role):
        _need(type(role) is str and re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,62}", role) is not None, "database_role_name")
    row = (await session.execute(text(ROLE_AUDIT_SQL), {"application_role": application_role,
        "owner_role": owner_role, "migration_role": migration_role})).mappings().one_or_none()
    if row is None:
        raise QualificationUnavailable("database_role_missing")
    try:
        return RoleAudit(**dict(row))
    except (TypeError, ValueError):
        raise QualificationUnavailable("database_role_unknown") from None
