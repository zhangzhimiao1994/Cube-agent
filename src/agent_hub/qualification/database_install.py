"""Privileged installation, explicit role/owner CAS; no role/credential creation."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Protocol, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .database import LOCK_CLASS, LOCK_OBJECT, SCHEMA_SQL, protected_table_sql
from .database_roles import read_role_audit, validate_role_audit
from .deployment import require_deployment_lease
from .lifecycle import _need


class _Driver(Protocol):
    async def execute(self, query: str) -> object: ...


async def initialise_control(session: AsyncSession, *, epoch: int, policy_sha256: str,
                             tenant_id: object, protected_secret_ids: tuple[object, ...],
                             expected_control: Mapping[str, object] | None) -> None:
    from uuid import UUID

    from .lifecycle import _digest
    _need(type(epoch) is int and 0 < epoch <= 2**63-1 and isinstance(tenant_id, UUID)
          and all(isinstance(item, UUID) for item in protected_secret_ids), 'database_initial_control')
    _digest(policy_sha256)
    _need(await session.scalar(text('SELECT rolsuper FROM pg_roles WHERE rolname=session_user')) is True,
          'database_privileged_os_postgres_required')
    await session.execute(text('SELECT pg_advisory_xact_lock(:class,:object)'), {'class':LOCK_CLASS, 'object':LOCK_OBJECT})
    row = (await session.execute(text('SELECT epoch,policy_sha256,state FROM agent_hub_qualification.control WHERE singleton FOR UPDATE'))).mappings().one_or_none()
    _need((None if row is None else dict(row)) == expected_control, 'database_control_cas_changed')
    if row is not None: _need(epoch > row['epoch'], 'database_epoch_rollback')
    await session.execute(text('''INSERT INTO agent_hub_qualification.control
      (singleton,epoch,policy_sha256,state,tenant_id,protected_secret_ids)
      VALUES(true,:epoch,:policy,'REQUALIFICATION_REQUIRED',:tenant,CAST(:secrets AS uuid[]))
      ON CONFLICT(singleton) DO UPDATE SET epoch=EXCLUDED.epoch,policy_sha256=EXCLUDED.policy_sha256,
        state=EXCLUDED.state,tenant_id=EXCLUDED.tenant_id,protected_secret_ids=EXCLUDED.protected_secret_ids'''),
      {'epoch':epoch,'policy':policy_sha256,'tenant':tenant_id,'secrets':list(protected_secret_ids)})


def owner_statements(owner_role: str, application_role: str | None = None) -> tuple[str, ...]:
    _need(re.fullmatch('[A-Za-z_][A-Za-z0-9_]{0,62}', owner_role) is not None, 'database_role_name')
    owner = '"'+owner_role+'"'
    database = f"DO $owner$ BEGIN EXECUTE format('ALTER DATABASE %I OWNER TO %I',current_database(),'{owner_role}'); END $owner$"
    revokes: tuple[str, ...] = ("DO $revoke$ BEGIN EXECUTE format('REVOKE CREATE ON DATABASE %I FROM PUBLIC',current_database()); END $revoke$", 'REVOKE CREATE ON SCHEMA public FROM PUBLIC')
    if application_role is not None:
        _need(re.fullmatch('[A-Za-z_][A-Za-z0-9_]{0,62}', application_role) is not None, 'database_role_name')
        revokes += (f'REVOKE CREATE ON SCHEMA public FROM "{application_role}"', f"DO $revoke$ BEGIN EXECUTE format('REVOKE CREATE ON DATABASE %I FROM %I',current_database(),'{application_role}'); END $revoke$")
        revokes += (f'GRANT USAGE ON SCHEMA public TO "{application_role}"',
                    f"DO $grant$ BEGIN EXECUTE format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO %I',current_database(),'{application_role}'); END $grant$")
    return (database, f'ALTER SCHEMA public OWNER TO {owner}', *revokes, f'ALTER SCHEMA agent_hub_qualification OWNER TO {owner}',
        f'ALTER TABLE agent_hub_qualification.control OWNER TO {owner}',
        *(f'ALTER FUNCTION agent_hub_qualification.{name} OWNER TO {owner}'
          for name in ('acquire_shared(text)', 'identity_changed()', 'validate_runtime_role()')))


async def install_database_fence(session: AsyncSession, *, application_role: str, owner_role: str,
                                 migration_role: str, expected_owners: Mapping[str, str]) -> None:
    # Actual lease, not a callback/flag. The installer already ran clock migration
    # with its own connection; this short EX tx cannot deadlock that migration.
    require_deployment_lease()
    await install_privileged_database_fence(session, application_role=application_role, owner_role=owner_role,
        migration_role=migration_role, expected_owners=expected_owners)


async def install_privileged_database_fence(session: AsyncSession, *, application_role: str, owner_role: str,
                                           migration_role: str, expected_owners: Mapping[str, str]) -> None:
    """Actual privileged SQL core; app cannot pass the real session-user gate.

    Production wrapper also requires the Root deployment lease. Native tests
    exercise this very core using their original isolated privileged PG role,
    without mocking/impersonating Root or weakening the installed entry.
    """
    _need(session.in_transaction(), 'database_install_transaction_required')
    for role in (application_role, owner_role, migration_role):
        _need(re.fullmatch('[A-Za-z_][A-Za-z0-9_]{0,62}', role) is not None, 'database_role_name')
    _need(await session.scalar(text('SELECT session_user')) == migration_role,
          'database_migration_connection_required')
    _need(await session.scalar(text('SELECT rolsuper FROM pg_roles WHERE rolname=session_user')) is True,
          'database_privileged_os_postgres_required')
    await session.execute(text('SELECT pg_advisory_xact_lock(:class,:object)'), {'class':LOCK_CLASS, 'object':LOCK_OBJECT})
    exists = await session.scalar(text('SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=:owner)'), {'owner':owner_role})
    if not exists:
        await session.execute(text(f'CREATE ROLE "{owner_role}" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT'))
    before = await read_role_audit(session, application_role=application_role,
                                   owner_role=owner_role, migration_role=migration_role)
    validate_role_audit(before, require_protected_owners=False)
    _need(dict(before.protected_table_owners) == dict(expected_owners), 'database_owner_cas_changed')
    connection = await session.connection()
    raw = await connection.get_raw_connection()
    # Only fixed source SQL uses asyncpg's simple protocol. No user material is
    # interpolated into this multi-statement body; role names are strict tokens.
    await cast(_Driver, raw.driver_connection).execute(SCHEMA_SQL)
    for statement in (*protected_table_sql(application_role, owner_role), *owner_statements(owner_role, application_role)):
        await session.execute(text(statement))
    after = await read_role_audit(session, application_role=application_role,
                                  owner_role=owner_role, migration_role=migration_role)
    validate_role_audit(after)
    _need(before.application_role == after.application_role and before.owner_role == after.owner_role,
          'database_install_role_changed')
    owners = (await session.execute(text('''
      SELECT pg_get_userbyid(n.nspowner) AS owner,
        NOT EXISTS(SELECT 1 FROM pg_proc p WHERE p.pronamespace=n.oid
          AND (pg_get_userbyid(p.proowner)<>:owner OR NOT p.prosecdef)) AS definers_safe
      FROM pg_namespace n WHERE n.nspname='agent_hub_qualification'
    '''), {'owner':owner_role})).mappings().one()
    _need(owners['owner'] == owner_role and owners['definers_safe'] is True,
          'database_guard_owner_install_failed')
