from __future__ import annotations

import asyncio
import importlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest


def api() -> Any:
    try:
        return importlib.import_module("agent_hub.qualification.barrier")
    except ModuleNotFoundError:
        pytest.fail("transactional drain barrier is missing")


class Backend:
    """Real task exclusion for the portable contract test, not a PG adapter."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.row = None
        self.held = False

    @asynccontextmanager
    async def shared(self) -> AsyncIterator[Any]:
        async with self.lock:
            self.held = True
            try:
                yield self.row
            finally:
                self.held = False

    exclusive = shared


def test_operation_keeps_fence_through_effect_and_drain_serializes_after_it() -> None:
    q = api()

    async def scenario() -> None:
        backend = Backend()
        backend.row = q.BarrierSnapshot(epoch=1, policy_sha256="a" * 64, state="ACTIVE")
        barrier = q.DrainBarrier(backend, policy_sha256="a" * 64)
        started, release, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def operation() -> None:
            async with barrier.operation("new_run"):
                assert backend.held
                started.set()
                await release.wait()
                assert not draining.is_set()

        async def root_control() -> None:
            await started.wait()
            async with backend.exclusive():
                backend.row = q.BarrierSnapshot(
                    epoch=2, policy_sha256="a" * 64, state="DRAINING"
                )
                draining.set()

        task, controller = (
            asyncio.create_task(operation()),
            asyncio.create_task(root_control()),
        )
        await started.wait()
        await asyncio.sleep(0)
        assert not draining.is_set()
        release.set()
        await asyncio.gather(task, controller)
        with pytest.raises(q.QualificationUnavailable):
            async with barrier.operation("new_run"):
                pytest.fail("drained new run entered")
        async with barrier.operation("existing_work"):
            assert backend.held  # Original run/lease auth is still the caller's job.

    asyncio.run(scenario())


def test_publication_probes_inside_exclusive_lock_and_checks_epoch() -> None:
    q = api()

    async def scenario() -> None:
        backend = Backend()
        backend.row = q.BarrierSnapshot(
            epoch=2, policy_sha256="a" * 64, state="DRAINING"
        )
        barrier = q.DrainBarrier(backend, policy_sha256="a" * 64)

        async def probe() -> dict[str, object]:
            assert backend.held
            return dict.fromkeys(
                [
                    "nonterminal_runs",
                    "nonterminal_queue",
                    "inflight_model",
                    "active_tools",
                    "leases",
                ],
                0,
            )

        async with barrier.publication(expected_epoch=2, probe=probe):
            assert backend.held
        with pytest.raises(q.QualificationUnavailable):
            async with barrier.publication(expected_epoch=1, probe=probe):
                pytest.fail("stale epoch published")

        async def busy() -> dict[str, object]:
            return {**await probe(), "leases": 1}

        with pytest.raises(q.QualificationUnavailable):
            async with barrier.publication(expected_epoch=2, probe=busy):
                pytest.fail("busy host published")

    asyncio.run(scenario())


def test_missing_control_wrong_policy_and_held_unknown_are_closed() -> None:
    q = api()

    async def scenario() -> None:
        backend = Backend()
        barrier = q.DrainBarrier(backend, policy_sha256="a" * 64)
        for row in [
            None,
            q.BarrierSnapshot(epoch=1, policy_sha256="b" * 64, state="ACTIVE"),
            q.BarrierSnapshot(epoch=1, policy_sha256="a" * 64, state="HELD_UNKNOWN"),
        ]:
            backend.row = row
            with pytest.raises(q.QualificationUnavailable):
                async with barrier.operation("new_review"):
                    pytest.fail("untrusted control opened")
        assert not backend.held

    asyncio.run(scenario())


def test_online_identity_renewal_uses_shared_fence_and_never_demands_global_idle() -> (
    None
):
    q = api()

    async def scenario() -> None:
        class OnlineBackend:
            def __init__(self) -> None:
                self.active = 0
                self.exclusive_calls = 0
                self.row = q.BarrierSnapshot(
                    epoch=3, policy_sha256="a" * 64, state="ACTIVE"
                )

            @asynccontextmanager
            async def shared(self) -> AsyncIterator[Any]:
                self.active += 1
                try:
                    yield self.row
                finally:
                    self.active -= 1

            @asynccontextmanager
            async def exclusive(self) -> AsyncIterator[Any]:
                self.exclusive_calls += 1
                pytest.fail(
                    "ordinary same-identity renewal must not request global drain"
                )
                yield self.row

        from agent_hub.qualification.lifecycle import Identity

        installed = Identity(
            **dict.fromkeys(
                [
                    "source",
                    "runtime",
                    "resources",
                    "dependencies",
                    "configuration",
                    "catalog",
                    "settings",
                    "provider_contracts",
                    "provenance",
                ],
                "b" * 64,
            )
        )
        backend = OnlineBackend()
        barrier = q.OnlineIdentityFence(
            backend, policy_sha256="a" * 64, identity=installed
        )

        async def probe() -> Any:
            assert backend.active >= 1
            return installed

        # An existing operation may remain inside the same shared epoch throughout
        # renewal. This demonstrates the lock contract, not a real PG deployment.
        async with (
            backend.shared(),
            barrier.same_installed(expected_epoch=3, probe=probe),
        ):
            assert backend.active == 2
        assert backend.exclusive_calls == 0
        with pytest.raises(q.QualificationUnavailable):
            async with barrier.same_installed(expected_epoch=2, probe=probe):
                pytest.fail("stale live identity epoch accepted")

        async def changed() -> Any:
            return Identity(
                **{
                    **dict.fromkeys(
                        [
                            "source",
                            "runtime",
                            "resources",
                            "dependencies",
                            "configuration",
                            "catalog",
                            "settings",
                            "provider_contracts",
                            "provenance",
                        ],
                        "b" * 64,
                    ),
                    "catalog": "c" * 64,
                }
            )

        with pytest.raises(q.QualificationUnavailable):
            async with barrier.same_installed(expected_epoch=3, probe=changed):
                pytest.fail("changed catalog was renewed")

    asyncio.run(scenario())
