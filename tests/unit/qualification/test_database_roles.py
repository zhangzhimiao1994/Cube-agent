from __future__ import annotations

import importlib
from dataclasses import replace
from typing import Any

import pytest


def api()->Any:
    try:return importlib.import_module('agent_hub.qualification.database_roles')
    except ModuleNotFoundError:pytest.fail('real DB role installation preconditions missing')


def valid(q:Any)->Any:
    return q.RoleAudit(application_role='app',owner_role='guard_owner',migration_role='migrator',
        application_superuser=False,application_bypassrls=False,application_createrole=False,
        application_member_of_owner=False,application_member_of_migration=False,
        owner_login=False,owner_superuser=False,owner_bypassrls=False,
        migration_can_own=True,database_owner='guard_owner',public_schema_owner='guard_owner',
        application_database_owner_member=False,application_public_schema_owner_member=False,
        application_create_public=False,application_create_database=False,protected_table_owners={x:'guard_owner' for x in q.PROTECTED_TABLES})


@pytest.mark.parametrize('change',[{'application_superuser':True},{'application_bypassrls':True},
    {'application_createrole':True},{'application_member_of_owner':True},{'application_member_of_migration':True},
    {'owner_login':True},{'owner_superuser':True},{'owner_bypassrls':True},{'migration_can_own':False},
    {'protected_table_owners':{'agent_hub_secrets':'app'}},
    {'database_owner':'app'},{'public_schema_owner':'pg_database_owner'},
    {'application_create_public':True},{'application_create_database':True},
    {'application_database_owner_member':True},{'application_public_schema_owner_member':True}])
def test_application_privilege_or_unprotected_owner_fails_closed(change:dict[str,object])->None:
    q=api()
    with pytest.raises(q.QualificationUnavailable):q.validate_role_audit(replace(valid(q),**change))


def test_strict_independent_no_login_owner_and_privileged_migration_are_required()->None:
    q=api();q.validate_role_audit(valid(q))
    assert 'pg_authid' not in q.ROLE_AUDIT_SQL
    assert 'rolpassword' not in q.ROLE_AUDIT_SQL
    assert 'pg_roles' in q.ROLE_AUDIT_SQL and 'pg_has_role' in q.ROLE_AUDIT_SQL
