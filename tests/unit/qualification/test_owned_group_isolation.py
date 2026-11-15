"""Actual Linux process-group isolation; not Root or PostgreSQL qualification."""
from __future__ import annotations

import asyncio
import os
import sys
from uuid import UUID

import pytest

from agent_hub.qualification.postgres_ex import RootPostgresEX


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != 'linux', reason='actual POSIX owned process groups')
async def test_finite_owned_group_cleanup_does_not_signal_independent_process() -> None:
    # Construct the absolute deadline in the actual running loop, never during
    # import/collection or before a different asyncio.run invocation.
    deadline = asyncio.get_running_loop().time() + 10.0
    pg = RootPostgresEX(database='unused', application_role='unused_app',
        owner_role='unused_owner', tenant_id=UUID(int=1), deadline=deadline)
    primary: asyncio.subprocess.Process | None = None
    independent: asyncio.subprocess.Process | None = None
    try:
        primary = await asyncio.create_subprocess_exec(sys.executable, '-c',
            'import time; time.sleep(60)', start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        independent = await asyncio.create_subprocess_exec(sys.executable, '-c',
            'import time; time.sleep(60)', start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        pg.process, pg._group = primary, primary.pid
        # No mocking of _signal_group, _group_alive, killpg, wait or clocks.
        # No _close/_backend_quiet call: this case opens no PG connection.
        await pg._stop_owned()
        assert primary.returncode is not None and not pg._group_alive()
        assert independent.returncode is None
        os.kill(independent.pid, 0)
        assert not pg.cleanup_quiet_confirmed  # OS scope is not PG quiet proof.
    finally:
        for process in (primary, independent):
            if process is not None:
                if process.returncode is None:
                    process.kill()
                await asyncio.wait_for(process.wait(), timeout=3.0)
