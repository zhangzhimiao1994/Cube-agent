"""Lazy root installation binding. Missing/corrupt anchor fails closed, no env fallback."""
from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from functools import lru_cache
from threading import RLock
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_hub.capabilities.review_contracts import ApprovalReviewConfig
from agent_hub.capabilities.review_repository import review_config_sha256
from agent_hub.db.models import AdminResourceRow
from agent_hub.runtime.review_assembly import VerifiedReviewActivation

from .lifecycle import _canonical, _need, parse_manifest, sha256
from .locking import RootIdentityBackend
from .mutation import installation_required
from .source import BrokerEvidenceSource
from .store import InstallationPolicy, RootFileStore


class InstalledEvidenceSource:
    def __init__(self) -> None:
        self._store = RootFileStore()
        self._lock = RLock()
        self._source: BrokerEvidenceSource | None = None
        self._policy: InstallationPolicy | None = None
        self._policy_sha256: str | None = None
        self._sessions: async_sessionmaker[AsyncSession] | None = None
        self._seen_generation = 0
        self._seen_manifest: bytes | None = None

    def _get(self) -> BrokerEvidenceSource:
        with self._lock:
            policy, digest = self._store.effective_installation()
            raw = self._store.read_manifest()
            current = parse_manifest(raw)
            _need(current.policy_sha256 == digest and current.identity == policy.identity,
                  'installed_policy_changed_during_read')
            _need(current.generation >= self._seen_generation, 'installed_generation_rollback')
            if self._seen_manifest is not None and current.generation == self._seen_generation:
                _need(raw == self._seen_manifest, 'installed_generation_equivocation')
            if self._source is None or self._policy_sha256 != digest:
                _need(self._policy_sha256 is None or current.generation > self._seen_generation,
                      'installed_policy_generation')
                self._source = BrokerEvidenceSource(self._store, policy_sha256=digest,
                    identity=policy.identity, max_lifetime_seconds=policy.max_lifetime_seconds)
                self._policy, self._policy_sha256 = policy, digest
            self._seen_generation, self._seen_manifest = current.generation, raw
            return self._source

    @property
    def policy(self) -> InstallationPolicy:
        self._get()
        assert self._policy is not None
        return self._policy

    @property
    def policy_sha256(self) -> str:
        self._get()
        assert self._policy_sha256 is not None
        return self._policy_sha256

    def bind_sessions(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = factory

    def verify_control_plane(self, tenant: UUID, config: ApprovalReviewConfig, version: int, catalog: str) -> None:
        policy = self.policy
        _need(tenant == policy.tenant_id and version == policy.catalog_version
              and catalog == policy.identity.catalog
              and review_config_sha256(config) == policy.approval_review_sha256, "installed_control_plane_changed")

    def verify_secret_fingerprint(self, reference: str, fingerprint: str) -> None:
        _need(self.policy.secret_fingerprints.get(reference) == fingerprint, "installed_secret_changed")

    async def verify_database_control(self, factory: async_sessionmaker[AsyncSession]) -> None:
        policy = self.policy
        async with factory() as session:
            payload = (await session.execute(select(AdminResourceRow.payload).where(
                AdminResourceRow.tenant_id == policy.tenant_id,
                AdminResourceRow.kind == "setting", AdminResourceRow.resource_id == "system"))).scalar_one_or_none()
        _need(payload is not None and sha256(_canonical(payload)) == policy.identity.settings, "installed_settings_changed")

    @asynccontextmanager
    async def identity_guard(self) -> AsyncIterator[None]:
        backend = RootIdentityBackend()
        async with backend.shared() as control:
            _need(control.policy_sha256 == self.policy_sha256 and control.state == "ACTIVE", "identity_control_changed")
            sessions = self._sessions
            _need(sessions is not None, "identity_database_not_bound")
            assert sessions is not None
            async with sessions() as session, session.begin():
                # Root-owned DB function also locks the actual identity tables'
                # trigger fence; no app-provided 'locked' boolean is accepted.
                epoch = await session.scalar(text("SELECT agent_hub_qualification.acquire_shared(:policy)"), {"policy": self.policy_sha256})
                _need(type(epoch) is int and epoch == control.epoch, "database_identity_epoch_changed")
                yield

    def current(self) -> VerifiedReviewActivation:
        return self._get().current()

    def admitted(self, binding: Mapping[str, object], *, admitted_at: datetime) -> VerifiedReviewActivation:
        return self._get().admitted(binding, admitted_at=admitted_at)


@lru_cache(maxsize=1)
def installed_source() -> InstalledEvidenceSource:
    # Construction performs no credential/config IO; readiness does anchored reads.
    return InstalledEvidenceSource()


@asynccontextmanager
async def physical_identity_guard() -> AsyncIterator[None]:
    from agent_hub.runtime.review_assembly import _execution
    execution = _execution.get()
    source = None if execution is None else execution.identity_source
    guard = getattr(source, "identity_guard", None)
    if guard is None and installation_required():
        # Root-required installations fence ALL actual model HTTP sends,
        # including rules/nonprofile calls without a review execution.
        guard = installed_source().identity_guard
    if guard is None:
        yield  # Authenticated uninstalled/legacy setup only; no qualification grant.
        return
    async with guard():
        yield
