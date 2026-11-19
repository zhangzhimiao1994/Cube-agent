"""Actual local identity collection under Root inode SH and one PG transaction.

No RPC, secret plaintext, environment dump, business counter or paid call. The
root installed policy pins complete package trees and both dependency trees.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .database import LOCK_CLASS, LOCK_OBJECT
from .lifecycle import _canonical, _need, parse_manifest, sha256
from .locking import RootIdentityBackend, _held
from .provenance import VerifiedAncestry
from .store import (
    CONTROL_DIRECTORY,
    InstallationPolicy,
    RootFileStore,
    RootNamespace,
    check_directory,
    stamp,
)


class _Posix(Protocol):
    O_NOFOLLOW: int
    O_CLOEXEC: int
    def getuid(self) -> int: ...
    def geteuid(self) -> int: ...


def require_native_shared() -> None:
    posix = cast(_Posix, os)
    _need(os.name == 'posix' and posix.getuid() == posix.geteuid() == 0, 'collector_root_required')
    value = _held.get()
    _need(value is not None and value.pid == os.getpid() and value.task is asyncio.current_task()
          and value.lease.held, 'collector_identity_lease_required')
    assert value is not None
    with RootNamespace(CONTROL_DIRECTORY).held() as parent:
        _need(stamp(os.stat('identity.lock', dir_fd=parent, follow_symlinks=False))
              == stamp(os.fstat(value.lease.fd)), 'collector_identity_inode_changed')


@dataclass(frozen=True, slots=True)
class PGIdentityFrame:
    session: AsyncSession
    epoch: int
    policy_sha256: str
    transaction: int
    pid: int
    task: object

    async def assert_live(self) -> None:
        require_native_shared()
        _need(self.pid == os.getpid() and self.task is asyncio.current_task()
              and self.session.in_transaction(), 'collector_transaction_lost')
        row = (await self.session.execute(text('''
          SELECT txid_current() AS transaction,
            EXISTS(SELECT 1 FROM pg_catalog.pg_locks WHERE pid=pg_backend_pid()
              AND locktype='advisory' AND classid=:class AND objid=:object
              AND objsubid=2 AND mode='ShareLock' AND granted) AS locked,
            agent_hub_qualification.acquire_shared(:policy) AS epoch
        '''), {'class': LOCK_CLASS, 'object': LOCK_OBJECT, 'policy':self.policy_sha256})).mappings().one()
        _need(row['locked'] is True and row['transaction'] == self.transaction
              and row['epoch'] == self.epoch, 'collector_database_fence_changed')


@asynccontextmanager
async def root_identity_frame(store: RootFileStore, sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[PGIdentityFrame]:
    async with RootIdentityBackend().shared() as control:
        _policy, digest = store.effective_installation()
        _need(control.state == 'ACTIVE' and control.policy_sha256 == digest, 'collector_control_changed')
        async with sessions() as session, session.begin():
            epoch = await session.scalar(text('SELECT agent_hub_qualification.acquire_shared(:policy)'), {'policy': digest})
            _need(type(epoch) is int and epoch == control.epoch, 'collector_epoch_changed')
            transaction = await session.scalar(text('SELECT txid_current()'))
            _need(type(transaction) is int, 'collector_transaction_missing')
            frame = PGIdentityFrame(session, cast(int, epoch), digest, cast(int, transaction), os.getpid(), asyncio.current_task())
            await frame.assert_live()
            yield frame
            await frame.assert_live()  # CAS/result/readback complete BEFORE PG SH exits.
            _need(store.effective_installation()[1] == digest, 'collector_policy_changed')


def inventory(root: Path) -> dict[str, str]:
    """Root directory walk with no symlink traversal; byte hashes permit UV hardlinks.

    Python bytecode caches are the only excluded entries. Hardlinked regular
    dependencies are allowed, never writable/non-root/special files. Inode,
    ownership, link count and timestamps are stable across each streaming read.
    """
    result: dict[str, str] = {}
    def walk(path: Path) -> None:
        with RootNamespace(path).held() as parent:
            names = sorted(os.listdir(parent))
            for name in names:
                if name == '__pycache__' or name.endswith('.pyc'):
                    continue
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    check_directory(info)
                    walk(path/name)
                else:
                    _need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                          and info.st_nlink >= 1 and 0 <= info.st_size <= 536_870_912, 'collector_file_identity')
                    flags = cast(_Posix, os)
                    fd = os.open(name, os.O_RDONLY | flags.O_NOFOLLOW | flags.O_CLOEXEC, dir_fd=parent)
                    try:
                        _need(stamp(info) == stamp(os.fstat(fd)), 'collector_file_open_changed')
                        digest = hashlib.sha256()
                        while chunk := os.read(fd, 1_048_576): digest.update(chunk)
                        _need(stamp(info) == stamp(os.fstat(fd))
                              == stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)), 'collector_file_changed')
                        result[(path/name).relative_to(root).as_posix()] = digest.hexdigest()
                        _need(len(result) <= 100_000, 'collector_inventory_limit')
                    finally:
                        os.close(fd)
            _need(names == sorted(os.listdir(parent)), 'collector_tree_changed')
    walk(root)
    return result


def dependency_roots(pins: Mapping[str, str]) -> tuple[str, str]:
    roots = ('.venv/lib/python3.12/site-packages', '.litellm-venv/lib/python3.12/site-packages')
    _need(all(any(name.startswith(root+'/') for name in pins) for root in roots)
          and all(any(name.startswith(root+'/') for root in roots) for name in pins), 'collector_dependency_scope')
    return roots


def validate_inventories(policy: InstallationPolicy, source: Mapping[str, str], installed: Mapping[str, str],
                         dependencies: Mapping[str, str], configuration: Mapping[str, str]) -> None:
    python = {name: digest for name, digest in source.items() if name.endswith('.py')}
    _need(source == installed == policy.resource_files and python == policy.source_files,
          'collector_source_inventory_changed')
    for actual, expected, digest in ((python, policy.source_files, policy.identity.source),
        (source, policy.resource_files, policy.identity.resources),
        (dependencies, policy.dependency_files, policy.identity.dependencies),
        (configuration, policy.configuration_files, policy.identity.configuration)):
        _need(actual == expected and sha256(_canonical(dict(actual))) == digest, 'collector_inventory_changed')


def matches_deepseek_flash_provider(model: str, api_base: str | None) -> bool:
    return model == 'deepseek-v4-flash' and api_base in {
        'https://api.deepseek.com',
        'https://api.deepseek.com/',
        'https://api.deepseek.com/v1',
        'https://api.deepseek.com/v1/',
    }


class NativeLiveCollector:
    def __init__(self, policy: InstallationPolicy, ancestry: VerifiedAncestry) -> None:
        self.policy, self.ancestry = policy, ancestry

    async def collect(self, frame: object) -> dict[str, object]:
        _need(isinstance(frame, PGIdentityFrame), 'collector_root_frame_required')
        assert isinstance(frame, PGIdentityFrame)

        from agent_hub.capabilities.review_contracts import ApprovalReviewConfig
        from agent_hub.capabilities.review_repository import review_config_sha256
        from agent_hub.config.schema import PlatformConfig
        from agent_hub.db.models import AdminResourceRow, ConfigRevisionRow, SecretRow
        from agent_hub.runtime.review_assembly import (
            catalog_fingerprint,
            runtime_source_fingerprint,
        )
        from agent_hub.security.secrets import SecretReference

        await frame.assert_live()
        policy = self.policy
        store = RootFileStore()
        _need(store.effective_installation() == (policy, frame.policy_sha256), 'collector_policy_changed')
        with RootNamespace(policy.release.parent.parent).held() as parent:
            before = os.stat('current', dir_fd=parent, follow_symlinks=False)
            target = os.readlink('current', dir_fd=parent)
            _need(stat.S_ISLNK(before.st_mode) and before.st_uid == 0 and before.st_nlink == 1
                  and target in {str(policy.release), 'releases/'+policy.release_stamp}, 'collector_current_changed')
            source = inventory(policy.release/'src/agent_hub')
            installed = inventory(policy.release/'.venv/lib/python3.12/site-packages/agent_hub')
            dependencies: dict[str, str] = {}
            for root in dependency_roots(policy.dependency_files):
                for name, digest in inventory(policy.release/root).items(): dependencies[root+'/'+name] = digest
            from .configuration import full_configuration_snapshot, project_stable
            config = project_stable(full_configuration_snapshot())
            validate_inventories(policy, source, installed, dependencies, config)
            _need(runtime_source_fingerprint() == policy.identity.runtime, 'collector_runtime_changed')
            _need(stamp(before) == stamp(os.stat('current', dir_fd=parent, follow_symlinks=False))
                  and target == os.readlink('current', dir_fd=parent), 'collector_current_changed')
        current = parse_manifest(store.read_manifest())
        _need(current.identity == policy.identity and current.policy_sha256 == frame.policy_sha256,
              'collector_manifest_identity_changed')
        session = frame.session
        row = (await session.execute(select(ConfigRevisionRow.version, ConfigRevisionRow.document).where(
            ConfigRevisionRow.tenant_id == policy.tenant_id, ConfigRevisionRow.status == 'published'))).one()
        config_model = PlatformConfig.model_validate(row.document)
        _need(row.version == policy.catalog_version and catalog_fingerprint(config_model) == policy.identity.catalog,
              'collector_catalog_changed')
        settings = (await session.execute(select(AdminResourceRow.payload).where(AdminResourceRow.tenant_id == policy.tenant_id,
            AdminResourceRow.kind == 'setting', AdminResourceRow.resource_id == 'system'))).scalar_one()
        _need(sha256(_canonical(settings)) == policy.identity.settings and review_config_sha256(
            ApprovalReviewConfig.from_payload(settings.get('approval_review'))) == policy.approval_review_sha256,
            'collector_settings_changed')
        for reference, digest in policy.secret_fingerprints.items():
            secret = SecretReference.parse(policy.tenant_id, reference)
            actual = await session.scalar(select(SecretRow.fingerprint).where(SecretRow.tenant_id == policy.tenant_id,
                SecretRow.id == secret.secret_id))
            _need(actual == digest, 'collector_secret_changed')
        # Provider eligibility remains rooted in original independently reviewed
        # provider facts, and is reused only for the exact whole live catalog.
        original_catalog = self.ancestry.observation['sections']['catalog']['metadata']
        # A Root-authorized derived policy binds the new whole normalized
        # catalog. Genesis proves its provider contract; it is not a perpetual
        # equality assertion against every later supported catalog revision.
        definition=config_model.models['deepseek'].deployments[0]
        _need(matches_deepseek_flash_provider(definition.model, definition.api_base), 'collector_provider_changed')
        metadata={'official_endpoint':original_catalog['official_endpoint'],
            'metadata_patch_eligible':original_catalog['metadata_patch_eligible'],
            'catalog_after_sha256':policy.identity.catalog,
            'deployment_after_sha256':sha256(_canonical(definition.model_dump(mode='json')))}
        await frame.assert_live()
        return {'schema':'review-activation-observation-v1', 'origin':'linux_readonly', 'frozen':False,
            'observed_at':datetime.now(UTC).isoformat(), 'epoch':frame.epoch, 'policy_sha256':frame.policy_sha256,
            'manifest_sha256':sha256(store.read_manifest()), 'identity':asdict(policy.identity),
            'plan_candidate':{'tenant_id':str(policy.tenant_id), 'release_path':str(policy.release),
                'source_sha256':policy.identity.runtime, 'installed_package_sha256':sha256(_canonical(installed))},
            'sections':{'catalog':{'status':'observed','metadata':metadata}}}
