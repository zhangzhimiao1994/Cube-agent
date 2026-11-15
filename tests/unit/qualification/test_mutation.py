from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Protocol, Self, cast
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_hub.qualification import mutation


class _DraftRow(Protocol):
    status: str
    version: int
    document: dict[str, object]


class _PublishedVersion(Protocol):
    version: int


def test_admin_audit_is_not_fenced_but_system_settings_are(monkeypatch: pytest.MonkeyPatch) -> None:
    active: list[bool] = []
    seen: list[bool] = []

    @asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        active.append(True)
        try:
            yield
        finally:
            active.pop()

    monkeypatch.setattr(mutation, "identity_change_guard", guard)

    @mutation.identity_admin_mutation
    async def upsert(kind: str, resource_id: str) -> None:
        seen.append(bool(active))

    @mutation.identity_admin_mutation
    async def batch(
        *,
        upserts: tuple[tuple[str, str, dict[str, object]], ...] = (),
        deletes: tuple[tuple[str, str], ...] = (),
    ) -> None:
        seen.append(bool(active))

    async def scenario() -> None:
        await upsert("audit", "audit-1")
        await upsert("setting", "system")
        await batch(upserts=(("setting", "system", {}),))
        await batch(deletes=(("audit", "old-audit"),))

    asyncio.run(scenario())
    assert seen == [False, True, True, False] and not active


def test_actual_config_publish_holds_fence_until_commit_and_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_hub.config.repository import ConfigRepository, ConfigStatus
    from agent_hub.config.service import ConfigPublishedEvent, ConfigService

    active: list[bool] = []
    events: list[str] = []

    @asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        active.append(True)
        try:
            yield
        finally:
            active.pop()

    monkeypatch.setattr(mutation, "identity_change_guard", guard)

    class Session:
        async def __aenter__(self) -> Self:
            assert active
            return self

        async def __aexit__(self, *args: object) -> None:
            assert active
            events.append("commit_or_close")

        def begin(self) -> Session:
            return self

        async def flush(self, *args: object) -> None:
            assert active

    target = cast(
        _DraftRow, SimpleNamespace(status="draft", version=2, document={"models": {}, "agents": []})
    )

    class Repo:
        async def lock_tenant(self, *args: object) -> None:
            assert active

        async def get_version(self, *args: object, **kwargs: object) -> _DraftRow:
            return target

        async def get_current_row(self, *args: object, **kwargs: object) -> None:
            return None

        def set_status(self, row: _DraftRow, status: ConfigStatus) -> None:
            assert active
            row.status = status.value

        def materialize(self, row: _DraftRow) -> _PublishedVersion:
            return cast(_PublishedVersion, SimpleNamespace(version=row.version))

    class Notifier:
        async def notify(self, event: ConfigPublishedEvent) -> None:
            assert active
            events.append("notified")

    async def scenario() -> None:
        # Only these injected fake boundaries are cast; real publish/guards run.
        result = await ConfigService(
            cast(async_sessionmaker[AsyncSession], lambda: Session()),
            cast(ConfigRepository, Repo()),
            Notifier(),
        ).publish(UUID(int=1), 2, UUID(int=2))
        assert result.version == 2

    asyncio.run(scenario())
    assert events[-1] == "notified" and len(events) == 3 and not active
