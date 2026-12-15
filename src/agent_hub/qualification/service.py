"""Installed root maintenance entry; default INERT, no operator once replay.

The fixed systemd entry invokes the actual product issuer under root-owned
policy, real kernel locks and a real PG transaction. No credential environment
file is loaded by systemd before nondump. No expiry/nonce/tenant overrides.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shlex
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from .collector import NativeLiveCollector, PGIdentityFrame, root_identity_frame
from .configuration import reuse_projection_intent_parsing
from .issuer import OnlineIssuer
from .lifecycle import QualificationUnavailable, _need
from .maintenance import MaintenanceService
from .provenance import OriginalChainVerifier, RootProofRepository
from .publication import RootPublicationIO, harden_root_process
from .store import RootFileStore, RootNamespace, reuse_policy_parsing

MAINTENANCE_TIMEOUT_SECONDS = 240

SERVICE_UNIT = '''[Unit]
Description=Agent Hub same-installed qualification maintenance
After=network.target postgresql.service
[Service]
Type=oneshot
User=root
Group=agent-hub
ExecStart=/opt/agent-hub/current/.venv/bin/python -I -B -m agent_hub.qualification.service --maintain
UMask=0077
LimitCORE=0
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=/var/lib/agent-hub-review-qualification /etc/agent-hub
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
TimeoutStartSec=240
'''
TIMER_UNIT = '''[Unit]
Description=Maintain installed review qualification
[Timer]
OnBootSec=30s
OnUnitActiveSec=60s
AccuracySec=5s
Unit=agent-hub-qualification.service
Persistent=true
[Install]
WantedBy=timers.target
'''


def database_url(raw: bytes) -> URL:
    """Parse the existing file as data; never source a shell or expose values."""
    try:
        _need(0 < len(raw) <= 131072, 'maintenance_database_configuration')
        values = []
        for line in raw.decode('utf-8', errors='strict').splitlines():
            tokens = shlex.split(line, comments=True, posix=True)
            if not tokens: continue
            _need(len(tokens) == 1 and '=' in tokens[0], 'maintenance_database_configuration')
            key, value = tokens[0].split('=', 1)
            if key == 'AGENT_HUB_DATABASE_URL': values.append(value)
        _need(len(values) == 1, 'maintenance_database_configuration')
        url = make_url(values[0])
        _need(url.drivername == 'postgresql+asyncpg' and bool(url.username) and bool(url.database)
              and url.host in {None, 'localhost', '127.0.0.1', '::1'}, 'maintenance_database_configuration')
        return url
    except Exception:  # noqa: BLE001 - SQLAlchemy/url/shlex exceptions may contain credentials.
        raise QualificationUnavailable('maintenance_database_configuration') from None


async def maintain(*, recover_only: bool = False) -> str:
    deadline = asyncio.get_running_loop().time() + MAINTENANCE_TIMEOUT_SECONDS
    # Explicit Root hardening remains before the first credential read even
    # though requalification now runs before the expiry-only issuer scope.
    harden_root_process()
    # Direct recovery and the CLI must share the same per-call lifetime.
    # Only parsing is reused. Each snapshot still reads and verifies its inputs.
    with reuse_policy_parsing(), reuse_projection_intent_parsing():
        return await _maintain(recover_only=recover_only, deadline=deadline)


async def _maintain(*, recover_only: bool, deadline: float) -> str:
    from .requalify_service import requalify
    url = database_url(RootNamespace(Path('/etc/agent-hub')).read('secrets.env', maximum=131072))
    owner_engine=create_async_engine(url,echo=False,hide_parameters=True)
    try:
        async with owner_engine.connect() as connection:
            owner=await connection.scalar(text("SELECT pg_catalog.pg_get_userbyid(nspowner) FROM pg_catalog.pg_namespace WHERE nspname='agent_hub_qualification'"))
        database, application_role = url.database, url.username
        _need(type(owner) is str and type(database) is str and type(application_role) is str,
              'maintenance_database_owner_missing')
        assert isinstance(owner,str) and database is not None and application_role is not None
        socket=url.query.get('host')
        _need(socket is None or type(socket) is str,'maintenance_database_socket')
        assert socket is None or isinstance(socket,str)
        outcome=await requalify(database=database,application_role=application_role,owner_role=owner,
            unix_socket=socket,port=url.port or 5432,recover_only=recover_only,deadline=deadline)
        if outcome!='NOT_REQUIRED': return outcome
    finally:
        await owner_engine.dispose()
    async with RootPublicationIO() as io:
        store = RootFileStore()
        policy, digest = store.effective_installation()
        engine = create_async_engine(url, echo=False, hide_parameters=True,
            connect_args={'server_settings': {'application_name': 'agent-hub-qualification'}})
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            ancestry = OriginalChainVerifier(RootProofRepository(policy), policy).verify_installed()
            @asynccontextmanager
            async def held_frame() -> AsyncIterator[PGIdentityFrame]:
                async with root_identity_frame(store,sessions) as frame:
                    await io.recover_replacements(frame)
                    yield frame
            service = MaintenanceService(io, policy, digest, held_frame,
                NativeLiveCollector(policy, ancestry), OnlineIssuer(ancestry, policy))
            return await service.run(recover_only=recover_only)
        finally:
            await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--maintain', action='store_true')
    mode.add_argument('--recover-only', action='store_true')
    args = parser.parse_args(argv)
    if not args.maintain and not args.recover_only:
        print(json.dumps({'schema':'qualification-maintenance-result-v1', 'status':'INERT'}))
        return 0
    try:
        result = asyncio.run(maintain(recover_only=args.recover_only))
        print(json.dumps({'schema':'qualification-maintenance-result-v1', 'status':result}))
        return 2 if result == 'HELD_UNKNOWN' else 1 if result == 'FINALIZATION_EXPIRED' else 0
    except Exception:  # noqa: BLE001 - bounded diagnostics only, never traceback/URL/source.
        print(json.dumps({'schema':'qualification-maintenance-result-v1', 'status':'BLOCKED',
                          'code':'qualification_unavailable'}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
