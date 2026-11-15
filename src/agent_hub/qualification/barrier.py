"""Transaction-fence boundary, NOT a replacement for original run authorization.

A production backend must implement a shared, durable, cross-process fence and
root-only control writes. No such backend or automatic issuer is activated here.
The context must enclose the actual operation; checking then releasing is unsafe.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

from .lifecycle import (
    Identity,
    QualificationUnavailable,
    _digest,
    _need,
    require_entry,
    require_global_zero,
)


@dataclass(frozen=True, slots=True)
class BarrierSnapshot:
    epoch: int
    policy_sha256: str
    state: str

    def __post_init__(self) -> None:
        _need(type(self.epoch) is int and 0 < self.epoch <= 2**63 - 1, "barrier_epoch")
        _digest(self.policy_sha256)
        _need(
            self.state
            in {"ACTIVE", "DRAINING", "HELD_UNKNOWN", "REQUALIFICATION_REQUIRED"},
            "barrier_state",
        )


class BarrierBackend(Protocol):
    """Hold locks until context exit; missing control must produce None.

    Durable control transitions and original authority are outside this protocol.
    PG transaction/advisory-lock implementation must be independently integrated
    across all mutators, with root-owned control rows and a consistent lock order.
    """

    def shared(self) -> AbstractAsyncContextManager[BarrierSnapshot | None]: ...
    def exclusive(self) -> AbstractAsyncContextManager[BarrierSnapshot | None]: ...


class DrainBarrier:
    def __init__(self, backend: BarrierBackend, *, policy_sha256: str) -> None:
        self._backend = backend
        self._policy = _digest(policy_sha256)

    def _check(self, snapshot: BarrierSnapshot | None) -> BarrierSnapshot:
        if (
            type(snapshot) is not BarrierSnapshot
            or snapshot.policy_sha256 != self._policy
        ):
            raise QualificationUnavailable("barrier_control_unavailable")
        return snapshot

    @asynccontextmanager
    async def operation(self, operation: str) -> AsyncIterator[BarrierSnapshot]:
        async with self._backend.shared() as raw:
            snapshot = self._check(raw)
            require_entry(snapshot.state, operation)
            yield snapshot  # Original lease/actor/pool/permission checks still run here.

    @asynccontextmanager
    async def publication(
        self,
        *,
        expected_epoch: int,
        probe: Callable[[], Awaitable[Mapping[str, object]]],
    ) -> AsyncIterator[BarrierSnapshot]:
        _need(type(expected_epoch) is int and expected_epoch > 0, "barrier_epoch")
        async with self._backend.exclusive() as raw:
            snapshot = self._check(raw)
            _need(
                snapshot.state == "DRAINING" and snapshot.epoch == expected_epoch,
                "drain_epoch_changed",
            )
            require_global_zero(
                await probe()
            )  # Must be a fresh real collector in the root adapter.
            yield snapshot  # Root CAS, complete revalidation and publish stay under this lock.


class OnlineIdentityFence:
    """Shared identity fence: same-source renewal coexists with existing work.

    Identity-changing commits use the backend's EXCLUSIVE side; root renewals
    and ordinary work use SHARED. Qualification generation is NOT the identity
    epoch, and renewal must never rewrite an original run's grant/H/budget.
    Every relevant mutator still needs the real cross-process backend wiring.
    """

    def __init__(
        self, backend: BarrierBackend, *, policy_sha256: str, identity: Identity
    ) -> None:
        self._backend = backend
        self._control = DrainBarrier(backend, policy_sha256=policy_sha256)
        self._identity = identity

    @asynccontextmanager
    async def same_installed(
        self, *, expected_epoch: int, probe: Callable[[], Awaitable[Identity]]
    ) -> AsyncIterator[BarrierSnapshot]:
        _need(type(expected_epoch) is int and expected_epoch > 0, "identity_epoch")
        async with self._backend.shared() as raw:
            current = self._control._check(raw)
            _need(
                current.state == "ACTIVE" and current.epoch == expected_epoch,
                "identity_epoch_changed",
            )
            actual = await probe()
            _need(
                type(actual) is Identity and actual == self._identity,
                "live_identity_changed",
            )
            yield current  # Keep shared fence through root CAS+publish; do not drain work.
