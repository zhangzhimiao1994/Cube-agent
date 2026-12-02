"""Linux root namespace reader and closed installation policy; no privileged writes."""

from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, fields
from functools import lru_cache
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Protocol, cast
from uuid import UUID

from .lifecycle import (
    Identity,
    QualificationUnavailable,
    _digest,
    _need,
    _object,
    parse_manifest,
    sha256,
)

CONTROL_DIRECTORY = Path("/var/lib/agent-hub-review-qualification")
EVIDENCE_DIRECTORY = Path("/etc/agent-hub")
INSTALLATION_NAME = "review-qualification-installation.json"
MAX_POLICY_BYTES = 33_554_432


class _PosixFlags(Protocol):
    O_DIRECTORY: int
    O_NOFOLLOW: int
    O_CLOEXEC: int
    O_NONBLOCK: int


def check_directory(info: os.stat_result) -> None:
    _need(
        stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
        "root_directory_identity",
    )


def check_leaf(info: os.stat_result, *, maximum: int) -> None:
    _need(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == 0
        and info.st_nlink == 1
        and not info.st_mode & 0o022
        and 0 < info.st_size <= maximum,
        "root_leaf_identity",
    )


def stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _name(value: str) -> str:
    _need(
        type(value) is str
        and 0 < len(value) <= 255
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and "\0" not in value,
        "root_leaf_name",
    )
    return value


def _linux() -> None:
    _need(sys.platform == "linux" and os.name == "posix", "linux_required")


class RootNamespace:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def held(self) -> Iterator[int]:
        _linux()
        _need(
            self.path.is_absolute() and ".." not in self.path.parts,
            "root_namespace_path",
        )
        posix = cast(_PosixFlags, os)
        flags = os.O_RDONLY | posix.O_DIRECTORY | posix.O_NOFOLLOW | posix.O_CLOEXEC
        opened: list[int] = []
        links: list[tuple[int, str, int]] = []
        try:
            current = os.open("/", flags)
            opened.append(current)
            check_directory(os.fstat(current))
            for component in self.path.parts[1:]:
                parent = current
                current = os.open(component, flags, dir_fd=parent)
                opened.append(current)
                check_directory(os.fstat(current))
                links.append((parent, component, current))
            yield current
            for parent, component, child in links:
                info = os.stat(component, dir_fd=parent, follow_symlinks=False)
                actual = os.fstat(child)
                check_directory(info)
                _need(
                    (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)
                    == (
                        actual.st_dev,
                        actual.st_ino,
                        actual.st_mode,
                        actual.st_uid,
                        actual.st_gid,
                    ),
                    "root_ancestor_replaced",
                )
        except OSError:
            raise QualificationUnavailable("root_namespace_unavailable") from None
        finally:
            for fd in reversed(opened):
                os.close(fd)

    @contextmanager
    def leaf(self, name: str, *, maximum: int) -> Iterator[int]:
        self._validate_read(name, maximum)
        with self.held() as parent, self._leaf_at(parent, name, maximum) as fd:
            yield fd

    @staticmethod
    def _validate_read(name: str, maximum: int) -> None:
        _name(name)
        _need(
            type(maximum) is int and 0 < maximum <= MAX_POLICY_BYTES, "root_read_limit"
        )

    @staticmethod
    @contextmanager
    def _leaf_at(parent: int, name: str, maximum: int) -> Iterator[int]:
        fd = -1
        try:
            posix = cast(_PosixFlags, os)
            fd = os.open(
                name,
                os.O_RDONLY | posix.O_NOFOLLOW | posix.O_NONBLOCK | posix.O_CLOEXEC,
                dir_fd=parent,
            )
            before = os.fstat(fd)
            check_leaf(before, maximum=maximum)
            yield fd
            after = os.fstat(fd)
            check_leaf(after, maximum=maximum)
            _need(
                stamp(before) == stamp(after)
                and stamp(os.stat(name, dir_fd=parent, follow_symlinks=False))
                == stamp(after),
                "root_leaf_replaced",
            )
        except OSError:
            raise QualificationUnavailable("root_leaf_unavailable") from None
        finally:
            if fd >= 0:
                os.close(fd)

    @staticmethod
    def _read_bytes(fd: int, maximum: int) -> bytes:
        chunks: list[bytes] = []
        remaining = maximum + 1
        while remaining:
            part = os.read(fd, min(remaining, 65_536))
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        raw = b"".join(chunks)
        _need(0 < len(raw) <= maximum, "root_leaf_size")
        return raw

    def read(
        self, name: str, *, maximum: int, expected_sha256: str | None = None
    ) -> bytes:
        _name(name)
        if expected_sha256 is not None:
            _digest(expected_sha256)
        with self.leaf(name, maximum=maximum) as fd:
            raw = self._read_bytes(fd, maximum)
            if expected_sha256 is not None:
                _need(sha256(raw) == expected_sha256, "root_leaf_digest")
            return raw

    def read_optional(self, name: str, *, maximum: int) -> bytes | None:
        """Check presence and read under the same verified directory chain."""
        self._validate_read(name, maximum)
        with self.held() as parent:
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return None
            with self._leaf_at(parent, name, maximum) as fd:
                return self._read_bytes(fd, maximum)


@dataclass(frozen=True, slots=True)
class InstallationPolicy:
    revision: str
    tree: str
    release_stamp: str
    identity: Identity
    tenant_id: UUID
    catalog_version: int
    approval_review_sha256: str
    secret_fingerprints: Mapping[str, str]
    max_lifetime_seconds: int
    observation_max_age_seconds: int
    renew_before_seconds: int
    source_files: Mapping[str, str]
    resource_files: Mapping[str, str]
    dependency_files: Mapping[str, str]
    configuration_files: Mapping[str, str]
    provenance_files: Mapping[str, str]
    issuer_code: Mapping[str, str]

    @property
    def release(self) -> Path:
        return Path("/opt/agent-hub/releases") / self.release_stamp


def policy_document(policy: InstallationPolicy) -> dict[str, object]:
    result: dict[str,object] = {'version':1}
    for field in fields(policy):
        value = getattr(policy,field.name)
        if isinstance(value, Identity): value = asdict(value)
        elif isinstance(value, UUID): value = str(value)
        elif isinstance(value, Mapping): value = dict(value)
        result[field.name] = value
    return result


def validate_policy_derivation(base: InstallationPolicy, effective: InstallationPolicy) -> None:
    """A Root-derived DB policy cannot change its installed trust/source envelope.

    The Root requalification issuer separately validates the actual provider,
    settings and credential changes under PG EX. This negative reader check
    never makes app-provided JSON or a digest into an issuing permit.
    """
    mutable = {'catalog_version','approval_review_sha256','secret_fingerprints','identity'}
    _need(all(getattr(base,f.name)==getattr(effective,f.name) for f in fields(base) if f.name not in mutable),
          'effective_policy_static_identity_changed')
    _need(effective.catalog_version >= base.catalog_version, 'effective_policy_catalog_rollback')
    _need(all(getattr(base.identity,f.name)==getattr(effective.identity,f.name)
              for f in fields(base.identity) if f.name not in {'catalog','settings','provider_contracts'}),
          'effective_policy_static_identity_changed')


def _positive(value: object) -> int:
    _need(type(value) is int and 0 < value <= 2**31 - 1, "policy_integer")
    return cast(int, value)


def _pins(
    value: object, *, absolute: bool = False, leaves: bool = False
) -> Mapping[str, str]:
    _need(
        type(value) is dict and 0 < len(cast(dict[str, object], value)) <= 100_000,
        "policy_inventory",
    )
    result: dict[str, str] = {}
    for key, digest in cast(dict[str, object], value).items():
        if absolute and key in {
            'unit:agent-hub-skill-broker.service', 'unit:agent-hub-preview-broker.service',
            'unit:agent-hub-litellm.service', 'unit:agent-hub-worker.service', 'unit:agent-hub-api.service',
            'unit:agent-hub-qualification.service', 'unit:agent-hub-qualification.timer',
            'unit:caddy.service', 'unit:agent-hub-skill-broker.socket', 'unit:agent-hub-preview-broker.socket',
        }:
            result[key] = _digest(digest)
            continue
        _need(
            type(key) is str
            and 0 < len(key) <= 1024
            and "\\" not in key
            and "\0" not in key,
            "policy_path",
        )
        if absolute:
            path = PurePosixPath(key)
            canonical = ".." not in path.parts and path.as_posix() == key and path.is_absolute()
        else:
            # A relative POSIX path is already canonical if each component is
            # literal. Preserve the canonical spelling of the current directory.
            canonical = key == "." or not {"", ".", ".."}.intersection(key.split("/"))
        _need(canonical, "policy_path")
        if leaves:
            _name(key)
        if absolute:
            _need(
                any(key == root or key.startswith(root + "/")
                    for root in ("/etc/agent-hub", "/etc/systemd/system", "/etc/caddy")),
                "policy_config_namespace",
            )
        result[key] = _digest(digest)
    return MappingProxyType(result)


def _secret_pins(value: object, tenant: UUID) -> Mapping[str, str]:
    from agent_hub.security.secrets import SecretReference

    _need(type(value) is dict and 0 < len(value) <= 1024, "policy_secret_references")
    result: dict[str, str] = {}
    for reference, digest in cast(dict[str, object], value).items():
        try:
            SecretReference.parse(tenant, reference)
        except (ValueError, TypeError):
            raise QualificationUnavailable("policy_secret_reference") from None
        result[reference] = _digest(digest)
    return MappingProxyType(result)


_policy_parser: ContextVar[Callable[[bytes], InstallationPolicy] | None] = ContextVar(
    "qualification_policy_parser", default=None
)


@contextmanager
def reuse_policy_parsing() -> Iterator[None]:
    """Reuse immutable parse results during one maintenance invocation.

    Namespace reads and expected digests are still checked before each parse.
    The cache key is the complete policy bytes, including its inventory.
    """
    cache = lru_cache(maxsize=12)(_parse_policy)
    token = _policy_parser.set(cache)
    try:
        yield
    finally:
        _policy_parser.reset(token)
        cache.cache_clear()


def parse_policy(raw: bytes) -> InstallationPolicy:
    parser = _policy_parser.get()
    if parser is None or type(raw) is not bytes or len(raw) > 8 * 1024 * 1024:
        return _parse_policy(raw)
    return parser(raw)


def _parse_policy(raw: bytes) -> InstallationPolicy:
    value = _object(raw, MAX_POLICY_BYTES)
    expected = {
        "version",
        "revision",
        "tree",
        "release_stamp",
        "identity",
        "tenant_id",
        "catalog_version",
        "approval_review_sha256",
        "secret_fingerprints",
        "max_lifetime_seconds",
        "observation_max_age_seconds",
        "renew_before_seconds",
        "source_files",
        "resource_files",
        "dependency_files",
        "configuration_files",
        "provenance_files",
        "issuer_code",
    }
    _need(
        set(value) == expected
        and type(value["version"]) is int
        and value["version"] == 1,
        "policy_shape",
    )
    for name in ("revision", "tree"):
        _need(
            type(value[name]) is str
            and re.fullmatch("[a-f0-9]{40}", cast(str, value[name])) is not None,
            "policy_revision",
        )
    stamp_value = value["release_stamp"]
    _need(
        type(stamp_value) is str and re.fullmatch("[0-9]{14}", stamp_value) is not None,
        "policy_release",
    )
    try:
        tenant = UUID(cast(str, value["tenant_id"]))
        _need(str(tenant) == value["tenant_id"], "policy_tenant")
        _need(type(value["identity"]) is dict, "policy_identity")
        identity = Identity(**cast(dict[str, str], value["identity"]))
    except (ValueError, TypeError, AttributeError):
        raise QualificationUnavailable("policy_identity") from None
    lifetime = _positive(value["max_lifetime_seconds"])
    observation = _positive(value["observation_max_age_seconds"])
    lead = _positive(value["renew_before_seconds"])
    _need(observation < lifetime and lead < lifetime, "policy_window")
    return InstallationPolicy(
        cast(str, value["revision"]),
        cast(str, value["tree"]),
        cast(str, stamp_value),
        identity,
        tenant,
        _positive(value["catalog_version"]),
        _digest(value["approval_review_sha256"]),
        _secret_pins(value["secret_fingerprints"], tenant),
        lifetime,
        observation,
        lead,
        _pins(value["source_files"]),
        _pins(value["resource_files"]),
        _pins(value["dependency_files"]),
        _pins(value["configuration_files"], absolute=True),
        _pins(value["provenance_files"], leaves=True),
        _pins(value["issuer_code"], leaves=True),
    )


class RootFileStore:
    """Production fixed namespaces. No caller UID, path, or trust-mode overrides."""

    evidence_directory = EVIDENCE_DIRECTORY

    def __init__(self) -> None:
        self.control = RootNamespace(CONTROL_DIRECTORY)
        self.evidence = RootNamespace(EVIDENCE_DIRECTORY)

    def read_manifest(self) -> bytes:
        return self.control.read("current.json", maximum=16_384)

    def read_evidence(self, digest: str) -> bytes:
        _digest(digest)
        return self.evidence.read(
            "review-evidence-" + digest + ".json",
            maximum=131_072,
            expected_sha256=digest,
        )

    def evidence_path(self, digest: str) -> Path:
        _digest(digest)
        return self.evidence_directory / ("review-evidence-" + digest + ".json")

    def installation(self) -> tuple[InstallationPolicy, str]:
        anchor = _object(self.evidence.read(INSTALLATION_NAME, maximum=16_384), 16_384)
        _need(
            set(anchor) == {"version", "policy_sha256"}
            and type(anchor["version"]) is int
            and anchor["version"] == 1,
            "installation_anchor",
        )
        digest = _digest(anchor["policy_sha256"])
        raw = self.evidence.read(
            "review-qualification-policy-" + digest + ".json",
            maximum=MAX_POLICY_BYTES,
            expected_sha256=digest,
        )
        return parse_policy(raw), digest

    def effective_installation(self) -> tuple[InstallationPolicy, str]:
        # The immutable Root installation anchor remains the authorization
        # envelope. A later Root-only content-addressed policy is selected solely
        # by the actual journaled current manifest, never environment/API input.
        base, base_digest = self.installation()
        current = parse_manifest(self.read_manifest())
        if current.policy_sha256 == base_digest:
            _need(current.identity == base.identity, 'effective_policy_manifest_identity')
            return base, base_digest
        raw = self.evidence.read('review-qualification-policy-'+current.policy_sha256+'.json',
            maximum=MAX_POLICY_BYTES, expected_sha256=current.policy_sha256)
        effective = parse_policy(raw)
        validate_policy_derivation(base,effective)
        _need(current.identity == effective.identity, 'effective_policy_manifest_identity')
        return effective,current.policy_sha256
