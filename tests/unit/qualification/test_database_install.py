from __future__ import annotations

from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agent_hub.qualification.lifecycle import QualificationUnavailable


def test_owner_ddl_covers_schema_control_all_definers_and_all_tables() -> None:
    from agent_hub.qualification.database_install import owner_statements

    sql = "\n".join(owner_statements("guard_owner"))
    assert 'ALTER SCHEMA agent_hub_qualification OWNER TO "guard_owner"' in sql
    assert 'ALTER TABLE agent_hub_qualification.control OWNER TO "guard_owner"' in sql
    for name in ("acquire_shared(text)", "identity_changed()", "validate_runtime_role()"):
        assert f'ALTER FUNCTION agent_hub_qualification.{name} OWNER TO "guard_owner"' in sql
    with pytest.raises(QualificationUnavailable):
        owner_statements("app;DROP ROLE x")


@pytest.mark.asyncio
async def test_database_install_cannot_run_outside_actual_deployment_lease() -> None:
    from agent_hub.qualification.database_install import install_database_fence

    with pytest.raises(QualificationUnavailable, match="deployment_identity_fence_required"):
        # Deliberately invalid session must fail the real lease guard first.
        await install_database_fence(
            cast(AsyncSession, None),
            application_role="app",
            owner_role="guard",
            migration_role="migrator",
            expected_owners={},
        )
