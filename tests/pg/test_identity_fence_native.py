"""Real PG identity-fence integration; source only until Main's final native run.

No mock lock, SQLite, SET ROLE impersonation, production DSN or Root execution.
Only the original fresh Unix-socket cluster is accepted. Independent LOGIN app
sessions exercise actual PostgreSQL backend PIDs and the original database API.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from agent_hub.qualification import (
    database,
    database_install,
    database_packet,
    database_roles,
)
from agent_hub.qualification.lifecycle import QualificationUnavailable
from alembic import command

ROOT = Path(__file__).resolve().parents[2]
POLICY = "a" * 64
ADMIN = "agent_hub_test"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        "AGENT_HUB_DATABASE_URL" not in os.environ,
        reason="requires the separately provisioned private native PostgreSQL fixture",
    ),
]


class _PacketDriver(Protocol):
    def execute(self, query: str) -> Awaitable[str]: ...
    def is_in_transaction(self) -> bool: ...


async def _execute_packet(connection: AsyncConnection, packet: bytes) -> None:
    # Execute the actual generated BEGIN..COMMIT body, without pretending that
    # an asyncpg command tag is the privileged psql/Root transport's evidence.
    assert not connection.in_transaction()
    driver = cast(
        _PacketDriver, (await connection.get_raw_connection()).driver_connection
    )
    try:
        assert await driver.execute(packet.decode("ascii")) == "COMMIT"
        assert not driver.is_in_transaction()
    finally:
        if driver.is_in_transaction():
            await driver.execute("ROLLBACK")


def _private_socket() -> str:
    assert sys.platform == "linux" and os.geteuid() == 65534
    raw = os.environ["AGENT_HUB_TEST_DATABASE_URL"]
    assert raw == os.environ["AGENT_HUB_DATABASE_URL"]
    url = make_url(raw)
    assert url.drivername == "postgresql+asyncpg"
    assert url.username == ADMIN and url.database == ADMIN
    assert url.password is None and url.host is None and url.port is None
    assert set(url.query) == {"host"}
    socket = url.query["host"]
    assert type(socket) is str and re.fullmatch(
        r"/run/mofang-review-pg-[0-9a-f]{32}/socket", socket
    )
    return socket


def _engine(socket: str, role: str) -> AsyncEngine:
    assert re.fullmatch(r"/run/mofang-review-pg-[0-9a-f]{32}/socket", socket)
    assert role == ADMIN or re.fullmatch(r"qif_app_[0-9a-f]{32}", role)
    return create_async_engine(
        URL.create(
            "postgresql+asyncpg", username=role, database=ADMIN, query={"host": socket}
        ),
        poolclass=NullPool,
        connect_args={"timeout": 3, "command_timeout": 10, "password": ""},
    )


async def _identity(connection: AsyncConnection, socket: str, role: str) -> int:
    assert connection.dialect.name == "postgresql"
    row = (
        await connection.execute(
            text(
                "SELECT current_database(),current_user,session_user,"
                "inet_server_addr(),current_setting('server_version_num')::int,pg_backend_pid()"
            )
        )
    ).one()
    assert tuple(row[:4]) == (
        ADMIN,
        role,
        role,
        None,
    )
    assert 160000 <= row[4] < 170000 and type(row[5]) is int
    if role == ADMIN:
        # data_directory is privileged. Never grant pg_read_all_settings to the
        # app merely to let the fixture identify the original socket cluster.
        settings = (
            await connection.execute(
                text(
                    "SELECT current_setting('data_directory'),current_setting('listen_addresses'),"
                    "current_setting('unix_socket_directories')"
                )
            )
        ).one()
        assert tuple(settings) == (str(Path(socket).parent / "data"), "", socket)
    return row[5]


async def _core_schema(engine: AsyncEngine) -> None:
    # Only an empty private public schema may be bootstrapped. Never reset an
    # existing DB. Config/src/alembic must belong to the same final source root.
    for module in (database, database_install, database_packet, database_roles):
        assert module.__file__ is not None
        assert Path(module.__file__).resolve() == ROOT / "src" / Path(
            *module.__name__.split(".")
        ).with_suffix(".py")
    assert (ROOT / "alembic.ini").is_file() and (
        ROOT / "alembic/versions/0037_execution_clock.py"
    ).is_file()
    async with engine.connect() as connection:
        tables = set(
            (
                await connection.scalars(
                    text("SELECT tablename FROM pg_tables WHERE schemaname='public'")
                )
            ).all()
        )
    if not tables:
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "alembic"))
        config.set_main_option(
            "sqlalchemy.url",
            engine.url.render_as_string(hide_password=False).replace("%", "%%"),
        )
        await asyncio.to_thread(command.upgrade, config, "0037_execution_clock")
    async with engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0037_execution_clock"
        )
        assert (
            await connection.scalar(
                text("SELECT to_regnamespace('agent_hub_qualification')")
            )
            is None
        )
        owners: dict[str, str] = {
            str(row[0]): str(row[1])
            for row in (
                await connection.execute(
                    text(
                        "SELECT c.relname,pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n "
                        "ON n.oid=c.relnamespace WHERE n.nspname='public' "
                        "AND c.relname IN ('agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets')"
                    )
                )
            ).all()
        }
        assert owners == {table: ADMIN for table in database.TABLES}


@dataclass(frozen=True)
class FenceCase:
    socket: str
    admin: AsyncEngine
    app_role: str
    owner_role: str
    tenant: UUID
    config_id: UUID

    @asynccontextmanager
    async def app(self) -> AsyncIterator[AsyncConnection]:
        engine = _engine(self.socket, self.app_role)
        try:
            async with engine.connect() as connection:
                await _identity(connection, self.socket, self.app_role)
                role = (
                    await connection.execute(
                        text(
                            "SELECT rolsuper,rolcreaterole,rolcreatedb,rolbypassrls FROM pg_roles WHERE rolname=current_user"
                        )
                    )
                ).one()
                assert tuple(role) == (False, False, False, False)
                await connection.rollback()
                yield connection
        finally:
            await engine.dispose()


@pytest_asyncio.fixture
async def private_fence() -> AsyncIterator[FenceCase]:
    socket = _private_socket()
    engine = _engine(socket, ADMIN)
    token = uuid4().hex  # Synthetic DB role suffix, not an operational/run nonce.
    app, owner = "qif_app_" + token, "qif_owner_" + token
    tenant, config_id, secret_id = uuid4(), uuid4(), uuid4()
    created, installed = False, False
    try:
        async with engine.connect() as connection:
            await _identity(connection, socket, ADMIN)
            assert (
                await connection.scalar(
                    text("SELECT rolsuper FROM pg_roles WHERE rolname=current_user")
                )
                is True
            )
        await _core_schema(engine)
        async with engine.begin() as connection:
            original_ownership = (
                await connection.execute(
                    text(
                        "SELECT pg_get_userbyid(d.datdba),pg_get_userbyid(n.nspowner) "
                        "FROM pg_database d CROSS JOIN pg_namespace n "
                        "WHERE d.datname=current_database() AND n.nspname='public'"
                    )
                )
            ).one()
            assert tuple(original_ownership) == (ADMIN, "pg_database_owner")
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM pg_roles WHERE rolname IN (:app,:owner)"
                    ),
                    {"app": app, "owner": owner},
                )
                == 0
            )
            await connection.execute(
                text(
                    f'CREATE ROLE "{app}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT'
                )
            )
            # Match both production readbacks: app owns the DB and the three
            # tables; public is owned by pg_database_owner. Its implicit current
            # DB membership matters despite zero pg_auth_members entries.
            await connection.execute(text(f'ALTER DATABASE "{ADMIN}" OWNER TO "{app}"'))
            for table in database.TABLES:
                await connection.execute(
                    text(f'ALTER TABLE public.{table} OWNER TO "{app}"')
                )
        created = True
        case = FenceCase(socket, engine, app, owner, tenant, config_id)
        async with case.app() as application:
            assert (
                await application.scalar(
                    text(
                        "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member "
                        "WHERE r.rolname=session_user"
                    )
                )
                == 0
            )
            pre_owners = (
                await application.execute(
                    text(
                        "SELECT c.relname,pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n "
                        "ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname IN "
                        "('agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets')"
                    )
                )
            ).all()
            assert {row[0]: row[1] for row in pre_owners} == {
                table: app for table in database.TABLES
            }
            assert (
                await application.scalar(
                    text("SELECT count(*) FROM pg_roles WHERE rolname=:owner"),
                    {"owner": owner},
                )
                == 0
            )
            assert (
                await application.scalar(
                    text("SELECT to_regnamespace('agent_hub_qualification')")
                )
                is None
            )
            ownership = (
                await application.execute(
                    text(
                        "SELECT pg_get_userbyid(d.datdba),pg_get_userbyid(n.nspowner),"
                        "has_schema_privilege(session_user,'public','CREATE'),"
                        "pg_has_role(session_user,'pg_database_owner','MEMBER') "
                        "FROM pg_database d CROSS JOIN pg_namespace n "
                        "WHERE d.datname=current_database() AND n.nspname='public'"
                    )
                )
            ).one()
            assert tuple(ownership) == (app, "pg_database_owner", True, True)
            await application.rollback()
            # Prove the actual pre-install escape with real DDL, then rollback
            # only this fresh private transaction. No mock permission result.
            attack = await application.begin()
            try:
                await application.execute(text("DROP SCHEMA public CASCADE"))
                assert (
                    await application.scalar(text("SELECT to_regnamespace('public')"))
                    is None
                )
            finally:
                await attack.rollback()
            # Real LOGIN identity cannot call the privileged SQL installer,
            # even when it supplies itself as migration_role. No mocked lease.
            with pytest.raises(
                QualificationUnavailable,
                match="^database_privileged_os_postgres_required$",
            ):
                async with AsyncSession(bind=application) as session, session.begin():
                    await database_install.install_privileged_database_fence(
                        session,
                        application_role=app,
                        owner_role=owner,
                        migration_role=app,
                        expected_owners={table: app for table in database.TABLES},
                    )
            denied_create = await application.begin()
            try:
                with pytest.raises(DBAPIError) as no_create:
                    await application.execute(text(f'CREATE ROLE "{owner}" NOLOGIN'))
                assert getattr(no_create.value.orig, "sqlstate", None) == "42501"
            finally:
                await denied_create.rollback()
        async with engine.begin() as connection:
            # Only synthetic public data. No qualification schema/owner/control
            # is installed by fixture SQL; use the actual renderer below.
            await connection.execute(
                text(
                    "INSERT INTO agent_hub_tenants(id,slug,name) VALUES (:id,:slug,'private PG identity test')"
                ),
                {"id": tenant, "slug": "qif_" + token},
            )
            await connection.execute(
                text(
                    "INSERT INTO agent_hub_config_revisions(id,tenant_id,version,status,document) "
                    "VALUES (:id,:tenant,1,'published',CAST(:doc AS jsonb))"
                ),
                {
                    "id": config_id,
                    "tenant": tenant,
                    "doc": json.dumps({"identity": "original"}),
                },
            )
            await connection.execute(
                text(
                    "INSERT INTO agent_hub_secrets(id,tenant_id,fingerprint,key_id,nonce,ciphertext) "
                    "VALUES (:id,:tenant,:fingerprint,'synthetic','synthetic_nonce','not-a-credential')"
                ),
                {"id": secret_id, "tenant": tenant, "fingerprint": "b" * 64},
            )
            await connection.execute(
                text(
                    "INSERT INTO agent_hub_admin_resources(id,tenant_id,kind,resource_id,payload) "
                    "VALUES (:id,:tenant,'setting','system',CAST(:payload AS jsonb))"
                ),
                {
                    "id": uuid4(),
                    "tenant": tenant,
                    "payload": json.dumps({"identity": "original"}),
                },
            )

        def install_packet(document: dict[str, object]) -> bytes:
            return database_packet.render_install_sql(
                application_role=app,
                owner_role=owner,
                migration_role=ADMIN,
                expected_owners={table: app for table in database.TABLES},
                expected_database_owner=app,
                expected_public_schema_owner="pg_database_owner",
                expected_application_create_public=True,
                policy_sha256=POLICY,
                epoch=1,
                tenant_id=tenant,
                protected_secret_ids=(secret_id,),
                expected_control=None,
                catalog_version=1,
                catalog_document=document,
                system_settings={"identity": "original"},
                secret_fingerprints={"secret://" + str(secret_id): "b" * 64},
            )

        async with engine.connect() as connection:
            # Real SQL/data mismatch aborts the entire generated transaction,
            # including its CREATE ROLE; no fixture mocks claim that CAS worked.
            with pytest.raises(Exception, match="database_catalog_changed") as mismatch:
                await _execute_packet(connection, install_packet({"identity": "wrong"}))
            assert getattr(mismatch.value, "sqlstate", None) == "55000"
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM pg_roles WHERE rolname=:owner"),
                    {"owner": owner},
                )
                == 0
            )
            assert (
                await connection.scalar(
                    text("SELECT to_regnamespace('agent_hub_qualification')")
                )
                is None
            )
            await connection.rollback()
            await _execute_packet(connection, install_packet({"identity": "original"}))
            installed = True
            state = (
                await connection.execute(
                    text(
                        "SELECT epoch,policy_sha256,state FROM agent_hub_qualification.control WHERE singleton"
                    )
                )
            ).one()
            assert tuple(state) == (1, POLICY, "REQUALIFICATION_REQUIRED")
            await connection.rollback()
            async with case.app() as application:
                with pytest.raises(DBAPIError) as not_active:
                    async with application.begin():
                        await application.scalar(
                            text(
                                "SELECT agent_hub_qualification.acquire_shared(:policy)"
                            ),
                            {"policy": POLICY},
                        )
                assert getattr(not_active.value.orig, "sqlstate", None) == "55000"
                assert "qualification_identity_unavailable" in str(
                    not_active.value.orig
                )
            # This only activates synthetic private test data. Production Root
            # must first verify its actual FS/policy/proofs under original EX.
            await _execute_packet(
                connection,
                database_packet.render_activation_sql(
                    policy_sha256=POLICY,
                    epoch=1,
                    expected_state="REQUALIFICATION_REQUIRED",
                    tenant_id=tenant,
                    protected_secret_ids=(secret_id,),
                ),
            )
        yield case
    finally:
        if created:
            # Only our newly-created schema/roles/rows. Do not DROP OWNED or
            # delete any old cluster/history. Main owns cluster lifecycle.
            async with engine.begin() as connection:
                await _identity(connection, socket, ADMIN)
                if installed:
                    row = (
                        await connection.execute(
                            text(
                                "SELECT c.tenant_id,pg_get_userbyid(n.nspowner) "
                                "FROM agent_hub_qualification.control c CROSS JOIN pg_namespace n "
                                "WHERE c.singleton AND n.nspname='agent_hub_qualification'"
                            )
                        )
                    ).one()
                    assert tuple(row) == (tenant, owner)
                    await connection.execute(
                        text("DROP SCHEMA agent_hub_qualification CASCADE")
                    )
                else:
                    assert (
                        await connection.scalar(
                            text("SELECT to_regnamespace('agent_hub_qualification')")
                        )
                        is None
                    )
                    assert (
                        await connection.scalar(
                            text("SELECT count(*) FROM pg_roles WHERE rolname=:owner"),
                            {"owner": owner},
                        )
                        == 0
                    )
                for table in database.TABLES:
                    await connection.execute(
                        text(f'ALTER TABLE public.{table} OWNER TO "{ADMIN}"')
                    )
                    await connection.execute(
                        text(f'REVOKE ALL ON TABLE public.{table} FROM "{app}"')
                    )
                    await connection.execute(
                        text(f"DELETE FROM public.{table} WHERE tenant_id=:tenant"),
                        {"tenant": tenant},
                    )
                await connection.execute(
                    text("DELETE FROM agent_hub_tenants WHERE id=:tenant"),
                    {"tenant": tenant},
                )
                # Restore only the pre-asserted ownership of this original
                # private database, before dropping our two synthetic roles.
                await connection.execute(
                    text("ALTER SCHEMA public OWNER TO pg_database_owner")
                )
                await connection.execute(
                    text(f'ALTER DATABASE "{ADMIN}" OWNER TO "{ADMIN}"')
                )
                await connection.execute(
                    text(f'REVOKE ALL ON SCHEMA public FROM "{app}"')
                )
                await connection.execute(
                    text(f'REVOKE ALL ON DATABASE "{ADMIN}" FROM "{app}"')
                )
                await connection.execute(text(f'DROP ROLE "{app}"'))
                if installed:
                    await connection.execute(text(f'DROP ROLE "{owner}"'))
        await engine.dispose()


async def _blocked(
    observer: AsyncConnection,
    task: asyncio.Task[Any],
    waiter: int,
    blocker: int,
    mode: str,
) -> None:
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        if task.done():
            task.result()  # Surface real SQL/permission failures, not a fake timeout.
            raise AssertionError(
                "identity operation completed before the fence released"
            )
        found = await observer.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid=:pid "
                "AND locktype='advisory' AND classid=CAST(:class AS oid) AND objid=CAST(:object AS oid) "
                "AND mode=:mode AND NOT granted) AND :blocker=ANY(pg_blocking_pids(:pid))"
            ),
            {
                "pid": waiter,
                "class": database.LOCK_CLASS,
                "object": database.LOCK_OBJECT,
                "mode": mode,
                "blocker": blocker,
            },
        )
        if found is True:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("actual PG advisory-lock contention was not observed")


async def _role_unavailable(connection: AsyncConnection) -> None:
    with pytest.raises(DBAPIError) as denied:
        async with connection.begin():
            await connection.scalar(
                text("SELECT agent_hub_qualification.acquire_shared(:policy)"),
                {"policy": POLICY},
            )
    assert getattr(denied.value.orig, "sqlstate", None) == "55000"
    assert "qualification_database_role_unavailable" in str(denied.value.orig)


async def _audit(case: FenceCase) -> database_roles.RoleAudit:
    async with (
        case.admin.connect() as connection,
        AsyncSession(bind=connection) as session,
    ):
        return await database_roles.read_role_audit(
            session,
            application_role=case.app_role,
            owner_role=case.owner_role,
            migration_role=ADMIN,
        )


async def _crud(case: FenceCase, connection: AsyncConnection) -> None:
    # Exercise each actual CRUD grant, not just has_table_privilege(). These are
    # synthetic draft/audit/unprotected-secret rows in one rollback-only tx.
    examples = (
        (
            "agent_hub_config_revisions",
            (
                "INSERT INTO agent_hub_config_revisions(id,tenant_id,version,status,document) "
                "VALUES(:id,:tenant,2,'draft',CAST(:payload AS jsonb))"
            ),
            "document=CAST(:payload AS jsonb)",
        ),
        (
            "agent_hub_admin_resources",
            (
                "INSERT INTO agent_hub_admin_resources(id,tenant_id,kind,resource_id,payload) "
                "VALUES(:id,:tenant,'audit','crud-proof',CAST(:payload AS jsonb))"
            ),
            "payload=CAST(:payload AS jsonb)",
        ),
        (
            "agent_hub_secrets",
            (
                "INSERT INTO agent_hub_secrets(id,tenant_id,fingerprint,key_id,nonce,ciphertext) "
                "VALUES(:id,:tenant,:fingerprint,'synthetic','synthetic','not-a-credential')"
            ),
            "fingerprint=:fingerprint",
        ),
    )
    transaction = await connection.begin()
    try:
        for table, insert, update in examples:
            row_id = uuid4()
            values = {
                "id": row_id,
                "tenant": case.tenant,
                "payload": "{}",
                "fingerprint": "c" * 64,
            }
            await connection.execute(text(insert), values)
            assert (
                await connection.scalar(
                    text(f"SELECT id FROM public.{table} WHERE id=:id"), {"id": row_id}
                )
                == row_id
            )
            assert (
                await connection.scalar(
                    text(
                        f"UPDATE public.{table} SET {update} WHERE id=:id RETURNING id"
                    ),
                    {**values, "payload": '{"changed":true}', "fingerprint": "d" * 64},
                )
                == row_id
            )
            assert (
                await connection.scalar(
                    text(f"DELETE FROM public.{table} WHERE id=:id RETURNING id"),
                    {"id": row_id},
                )
                == row_id
            )
        assert (
            await connection.scalar(
                text("SELECT agent_hub_qualification.acquire_shared(:policy)"),
                {"policy": POLICY},
            )
            == 1
        )
    finally:
        await transaction.rollback()


async def test_private_pg_identity_fence_transaction_roles_and_invalidation(
    private_fence: FenceCase,
) -> None:
    case = private_fence
    async with (
        case.app() as reader,
        case.app() as writer,
        case.app() as auxiliary,
        case.admin.connect() as observer,
    ):
        # These are separate LOGIN connections, not SET ROLE on a superuser session.
        pids = [
            cast(int, await c.scalar(text("SELECT pg_backend_pid()")))
            for c in (reader, writer, auxiliary)
        ]
        assert len(set(pids)) == 3
        for connection in (reader, writer, auxiliary):
            await connection.rollback()
        for sql in (
            *(
                f"ALTER TABLE public.{table} DISABLE TRIGGER qualification_identity_changed"
                for table in database.TABLES
            ),
            *(
                f"ALTER TABLE public.{table} ADD COLUMN app_should_not_add integer"
                for table in database.TABLES
            ),
            "UPDATE agent_hub_qualification.control SET epoch=999,state='ACTIVE' WHERE singleton",
            "SET session_replication_role='replica'",
            f'SET ROLE "{case.owner_role}"',
            "CREATE TABLE agent_hub_qualification.app_should_not_create (id integer)",
            "DROP SCHEMA public CASCADE",
            "DROP SCHEMA agent_hub_qualification CASCADE",
            f'ALTER SCHEMA public OWNER TO "{case.app_role}"',
            f'ALTER DATABASE "{ADMIN}" OWNER TO "{case.app_role}"',
            "CREATE TABLE public.app_should_not_create (id integer)",
            f'CREATE SCHEMA "{case.app_role}"',
        ):
            denied_tx = await auxiliary.begin()
            try:
                with pytest.raises(DBAPIError) as denied:
                    await auxiliary.execute(text(sql))
                assert getattr(denied.value.orig, "sqlstate", None) == "42501"
            finally:
                # Even an unexpected DDL success must not commit a DROP or
                # disabled trigger and obscure the actual failing assertion.
                await denied_tx.rollback()
        # PG16 checks ownership before the current-DB refusal (dropdb in
        # dbcommands.c). Require 42501, not 55006 or transaction error 25001.
        # Only this currently connected private DB is targeted; even if the
        # permission fence regresses, PostgreSQL cannot drop its current DB.
        async with case.app() as ddl:
            await ddl.execution_options(isolation_level="AUTOCOMMIT")
            try:
                with pytest.raises(DBAPIError) as no_drop:
                    await ddl.execute(text(f'DROP DATABASE "{ADMIN}"'))
                assert getattr(no_drop.value.orig, "sqlstate", None) == "42501"
            finally:
                await ddl.rollback()
        owner = (
            await observer.execute(
                text(
                    "SELECT rolcanlogin,rolsuper,rolbypassrls,rolcreaterole,rolcreatedb,rolreplication,rolinherit "
                    "FROM pg_roles WHERE rolname=:role"
                ),
                {"role": case.owner_role},
            )
        ).one()
        assert tuple(owner) == (False,) * 7
        ownership = (
            await observer.execute(
                text(
                    "SELECT pg_get_userbyid(d.datdba),pg_get_userbyid(n.nspowner),"
                    "has_schema_privilege(:app,'public','CREATE'),"
                    "has_database_privilege(:app,current_database(),'CREATE'),"
                    "has_database_privilege(:app,current_database(),'CONNECT'),"
                    "has_database_privilege(:app,current_database(),'TEMP'),"
                    "pg_has_role(:app,'pg_database_owner','MEMBER') "
                    "FROM pg_database d CROSS JOIN pg_namespace n "
                    "WHERE d.datname=current_database() AND n.nspname='public'"
                ),
                {"app": case.app_role},
            )
        ).one()
        assert tuple(ownership) == (
            case.owner_role,
            case.owner_role,
            False,
            False,
            True,
            True,
            False,
        )
        actual_audit = await _audit(case)
        database_roles.validate_role_audit(actual_audit)
        assert (
            actual_audit.database_owner
            == actual_audit.public_schema_owner
            == case.owner_role
        )
        assert actual_audit.application_database_owner_member is False
        assert actual_audit.application_public_schema_owner_member is False
        assert actual_audit.application_create_public is False
        assert actual_audit.application_create_database is False
        # Preserve privileges explicitly for this app instead of relying on an
        # ideal PUBLIC ACL not established by the actual production facts.
        assert (
            await observer.scalar(
                text(
                    "SELECT count(*)=2 AND bool_and(a.privilege_type IN ('CONNECT','TEMPORARY')) "
                    "FROM pg_catalog.pg_database d CROSS JOIN LATERAL pg_catalog.aclexplode("
                    "COALESCE(d.datacl,pg_catalog.acldefault('d',d.datdba))) a "
                    "WHERE d.datname=current_database() AND a.grantee=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname=:app)"
                ),
                {"app": case.app_role},
            )
            is True
        )
        assert (
            await observer.scalar(
                text(
                    "SELECT count(*)=1 AND bool_and(a.privilege_type='USAGE') "
                    "FROM pg_catalog.pg_namespace n CROSS JOIN LATERAL pg_catalog.aclexplode("
                    "COALESCE(n.nspacl,pg_catalog.acldefault('n',n.nspowner))) a "
                    "WHERE n.nspname='public' AND a.grantee=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname=:app)"
                ),
                {"app": case.app_role},
            )
            is True
        )
        assert (
            await observer.scalar(
                text("SELECT pg_has_role(:app,:owner,'MEMBER')"),
                {"app": case.app_role, "owner": case.owner_role},
            )
            is False
        )
        actual_owners = (
            await observer.execute(
                text(
                    "SELECT c.relname,pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n "
                    "ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname IN "
                    "('agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets')"
                )
            )
        ).all()
        assert {row[0]: row[1] for row in actual_owners} == {
            table: case.owner_role for table in database.TABLES
        }
        assert (
            await observer.scalar(
                text(
                    "SELECT count(*)=12 AND bool_and(has_table_privilege(:app,'public.'||t,p)) "
                    "FROM unnest(ARRAY['agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets']) t "
                    "CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) p"
                ),
                {"app": case.app_role},
            )
            is True
        )
        assert (
            await observer.scalar(
                text(
                    "SELECT has_schema_privilege(:app,'agent_hub_qualification','CREATE') "
                    "OR has_table_privilege(:app,'agent_hub_qualification.control','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')"
                ),
                {"app": case.app_role},
            )
            is False
        )
        installed = (
            await observer.execute(
                text(
                    "SELECT pg_get_userbyid(n.nspowner),pg_get_userbyid(c.relowner),"
                    "(SELECT count(*)=3 AND bool_and(p.proowner=n.nspowner AND p.prosecdef) "
                    "FROM pg_proc p WHERE p.pronamespace=n.oid) "
                    "FROM pg_namespace n JOIN pg_class c ON c.relnamespace=n.oid "
                    "WHERE n.nspname='agent_hub_qualification' AND c.relname='control'"
                )
            )
        ).one()
        assert tuple(installed) == (case.owner_role, case.owner_role, True)
        assert (
            await observer.scalar(
                text(
                    "SELECT count(*)=3 AND bool_and(t.tgenabled='O' AND "
                    "t.tgfoid='agent_hub_qualification.identity_changed()'::regprocedure) "
                    "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='public' AND c.relname IN "
                    "('agent_hub_config_revisions','agent_hub_admin_resources','agent_hub_secrets') "
                    "AND t.tgname='qualification_identity_changed'"
                )
            )
            is True
        )
        for signature, allowed in (
            ("acquire_shared(text)", True),
            ("validate_runtime_role()", False),
            ("identity_changed()", False),
        ):
            assert (
                await observer.scalar(
                    text("SELECT has_function_privilege(:app,:function,'EXECUTE')"),
                    {
                        "app": case.app_role,
                        "function": "agent_hub_qualification." + signature,
                    },
                )
                is allowed
            )
        await _crud(case, auxiliary)
        # Commit private-only ownership/CREATE drift, then require every fresh
        # app SH to fail. Restore each exact installed restriction in finally.
        for weaken, restore in (
            (
                f'ALTER DATABASE "{ADMIN}" OWNER TO "{case.app_role}"',
                f'ALTER DATABASE "{ADMIN}" OWNER TO "{case.owner_role}"',
            ),
            (
                f'ALTER SCHEMA public OWNER TO "{case.app_role}"',
                f'ALTER SCHEMA public OWNER TO "{case.owner_role}"',
            ),
            (
                f'GRANT CREATE ON SCHEMA public TO "{case.app_role}"',
                f'REVOKE CREATE ON SCHEMA public FROM "{case.app_role}"',
            ),
            (
                f'GRANT CREATE ON DATABASE "{ADMIN}" TO "{case.app_role}"',
                f'REVOKE CREATE ON DATABASE "{ADMIN}" FROM "{case.app_role}"',
            ),
        ):
            async with case.admin.begin() as admin:
                await admin.execute(text(weaken))
            try:
                with pytest.raises(
                    QualificationUnavailable,
                    match="^database_(schema_owner_not_independent|application_create_public|application_create_database)$",
                ):
                    database_roles.validate_role_audit(await _audit(case))
                await _role_unavailable(auxiliary)
            finally:
                async with case.admin.begin() as admin:
                    await admin.execute(text(restore))
        # The app retains TEMP; a fake pg_roles must not mask an actual unsafe
        # role flag. Copy only public flags, never password/authid columns.
        async with auxiliary.begin():
            await auxiliary.execute(
                text(
                    "CREATE TEMP TABLE pg_roles AS SELECT oid,rolname,rolsuper,rolbypassrls,"
                    "rolcreaterole,rolcanlogin,rolcreatedb,rolreplication,rolinherit FROM pg_catalog.pg_roles"
                )
            )
        async with case.admin.begin() as admin:
            await admin.execute(text(f'ALTER ROLE "{case.app_role}" CREATEROLE'))
        try:
            async with auxiliary.begin():
                flags = (
                    await auxiliary.execute(
                        text(
                            "SELECT fake.rolcreaterole,real.rolcreaterole "
                            "FROM pg_temp.pg_roles fake JOIN pg_catalog.pg_roles real ON real.oid=fake.oid "
                            "WHERE real.rolname=session_user"
                        )
                    )
                ).one()
                assert tuple(flags) == (False, True)
                async with AsyncSession(bind=auxiliary) as session:
                    actual_audit = await database_roles.read_role_audit(
                        session,
                        application_role=case.app_role,
                        owner_role=case.owner_role,
                        migration_role=ADMIN,
                    )
                assert actual_audit.application_createrole is True
                with pytest.raises(
                    QualificationUnavailable, match="^database_application_createrole$"
                ):
                    database_roles.validate_role_audit(actual_audit)
            await _role_unavailable(auxiliary)
        finally:
            async with case.admin.begin() as admin:
                await admin.execute(text(f'ALTER ROLE "{case.app_role}" NOCREATEROLE'))
            async with auxiliary.begin():
                await auxiliary.execute(text("DROP TABLE pg_temp.pg_roles"))
        read_tx, write_tx = await reader.begin(), await writer.begin()
        pending: list[asyncio.Task[Any]] = []
        try:
            assert (
                await reader.scalar(
                    text("SELECT agent_hub_qualification.acquire_shared(:policy)"),
                    {"policy": POLICY},
                )
                == 1
            )
            mutation = asyncio.create_task(
                writer.execute(
                    text(
                        "UPDATE agent_hub_config_revisions "
                        "SET document=CAST(:doc AS jsonb) WHERE id=:id"
                    ),
                    {"doc": json.dumps({"identity": "changed"}), "id": case.config_id},
                )
            )
            pending.append(mutation)
            await _blocked(observer, mutation, pids[1], pids[0], "ExclusiveLock")
            # Audit/log rows take no identity EX and do not queue behind the writer.
            for kind in ("audit", "log"):
                async with auxiliary.begin():
                    await asyncio.wait_for(
                        auxiliary.execute(
                            text(
                                "INSERT INTO agent_hub_admin_resources "
                                "(id,tenant_id,kind,resource_id,payload) VALUES "
                                "(:id,:tenant,:kind,:resource,CAST(:payload AS jsonb))"
                            ),
                            {
                                "id": uuid4(),
                                "tenant": case.tenant,
                                "kind": kind,
                                "resource": "fence-test-" + kind,
                                "payload": "{}",
                            },
                        ),
                        timeout=2,
                    )
            assert (
                await observer.scalar(
                    text(
                        "SELECT epoch FROM agent_hub_qualification.control WHERE singleton"
                    )
                )
                == 1
            )
            await read_tx.commit()
            await asyncio.wait_for(mutation, timeout=5)
            # A completed UPDATE still owns EX until its outer transaction commits.
            next_tx = await auxiliary.begin()
            next_read = asyncio.create_task(
                auxiliary.scalar(
                    text("SELECT agent_hub_qualification.acquire_shared(:policy)"),
                    {"policy": POLICY},
                )
            )
            pending.append(next_read)
            try:
                await _blocked(observer, next_read, pids[2], pids[1], "ShareLock")
                assert (
                    await observer.scalar(
                        text(
                            "SELECT epoch FROM agent_hub_qualification.control WHERE singleton"
                        )
                    )
                    == 1
                )
                await write_tx.commit()
                with pytest.raises(DBAPIError) as invalidated:
                    await asyncio.wait_for(next_read, timeout=5)
                assert getattr(invalidated.value.orig, "sqlstate", None) == "55000"
                assert "qualification_identity_unavailable" in str(
                    invalidated.value.orig
                )
            finally:
                await next_tx.rollback()
            state = (
                await observer.execute(
                    text(
                        "SELECT epoch,state FROM agent_hub_qualification.control WHERE singleton"
                    )
                )
            ).one()
            assert tuple(state) == (2, "REQUALIFICATION_REQUIRED")
            async with case.admin.begin() as admin:
                await admin.execute(
                    text(
                        "UPDATE agent_hub_qualification.control SET state='HELD_UNKNOWN' WHERE singleton"
                    )
                )
            with pytest.raises(DBAPIError) as held:
                async with auxiliary.begin():
                    await auxiliary.scalar(
                        text("SELECT agent_hub_qualification.acquire_shared(:policy)"),
                        {"policy": POLICY},
                    )
            assert getattr(held.value.orig, "sqlstate", None) == "55000"
            assert "qualification_identity_unavailable" in str(held.value.orig)
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if read_tx.is_active:
                await read_tx.rollback()
            if write_tx.is_active:
                await write_tx.rollback()
