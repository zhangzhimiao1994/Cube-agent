"""Complete fixed Root configuration census and exact publication deltas.

Snapshots are observations, never authority. The real collector/writer must hold
their original identity/issuer fences. No path, UID or reader trust overrides.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, cast

from .lifecycle import (
    QualificationUnavailable,
    _canonical,
    _digest,
    _need,
    _object,
    _timestamp,
    parse_manifest,
    sha256,
)
from .store import (
    CONTROL_DIRECTORY,
    EVIDENCE_DIRECTORY,
    INSTALLATION_NAME,
    MAX_POLICY_BYTES,
    InstallationPolicy,
    RootNamespace,
    _linux,
    _name,
    check_directory,
    parse_policy,
    stamp,
)

if TYPE_CHECKING:
    from .replacement import ReplacementIntent


CONFIGURATION_ROOTS = (
    Path("/etc/agent-hub"),
    Path("/etc/caddy"),
    Path("/etc/systemd/system"),
)
QUALIFICATION_UNIT_NAMES = (
    "agent-hub-qualification.service",
    "agent-hub-qualification.timer",
)
UNIT_NAMES = (
    "agent-hub-skill-broker.service",
    "agent-hub-preview-broker.service",
    "agent-hub-litellm.service",
    "agent-hub-worker.service",
    "agent-hub-api.service",
    "caddy.service",
    "agent-hub-skill-broker.socket",
    "agent-hub-preview-broker.socket",
) + QUALIFICATION_UNIT_NAMES
MAX_FILE_BYTES = 2_000_000
# Aggregates request/observation/records by reference, not code/proof byte bodies.
# This dedicated result envelope is larger than a control head, but no larger
# than its census file reader. All other control documents retain 131072.
MAX_INSTALLATION_RESULT_BYTES = 2_000_000
MAX_NODES = 100_000
_EMPTY = sha256(b"")
_HASH = r"[0-9a-f]{64}"
_ID = r"[0-9a-f]{32}"
_POLICY = re.compile(r"review-qualification-policy-(" + _HASH + r")\.json")
_EVIDENCE = re.compile(r"review-evidence-(" + _HASH + r")\.json")
_AUDIT = re.compile(r"(?:journal|issuance-audit)-(" + _HASH + r")\.json")
_TEMPORARY = re.compile(r"\.qualification-" + _ID)
_RESULT = re.compile(r"issuer-result-" + _ID + r"\.json")
_REPLACEMENT_RECORD = re.compile(r'replacement-' + _HASH + r'(?:\.done)?\.json')
_BLOB = re.compile(r"(" + _HASH + r")\.blob")
_CONTROL_FIXED = frozenset(
    {
        "issuer.lock",
        "identity.lock",
        "identity.json",
        "current.json",
        "transaction.json",
        "issuance.json",
        "installation.json",
        "installation-result.json",
    }
)
_HEADS = frozenset(
    {
        "current.json",
        "transaction.json",
        "issuance.json",
        "installation.json",
        "installation-result.json",
    }
)


@dataclass(frozen=True, slots=True)
class ConfigurationNode:
    kind: str
    mode: int
    uid: int
    gid: int
    sha256: str

    @property
    def digest(self) -> str:
        return sha256(
            _canonical(
                {
                    "kind": self.kind,
                    "mode": self.mode,
                    "uid": self.uid,
                    "gid": self.gid,
                    "sha256": self.sha256,
                }
            )
        )


@dataclass(frozen=True, slots=True)
class ConfigurationSnapshot:
    configuration: Mapping[str, ConfigurationNode]
    control: Mapping[str, ConfigurationNode]
    managed_contents: Mapping[str, bytes]
    units: Mapping[str, ConfigurationNode] = field(default_factory=dict)
    managed_gid: int = 10001

    def __post_init__(self) -> None:
        for name in ("configuration", "control", "managed_contents", "units"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))


class _Posix(Protocol):
    O_NOFOLLOW: int
    O_CLOEXEC: int
    O_NONBLOCK: int
    O_DIRECTORY: int

    def getuid(self) -> int: ...
    def geteuid(self) -> int: ...
    def listdir(self, fd: int) -> list[str]: ...
    def stat(
        self, name: str, *, dir_fd: int, follow_symlinks: bool
    ) -> os.stat_result: ...
    def fstat(self, fd: int) -> os.stat_result: ...
    def open(self, name: str, flags: int, *, dir_fd: int) -> int: ...
    def read(self, fd: int, count: int) -> bytes: ...
    def close(self, fd: int) -> None: ...
    def readlink(self, name: str, *, dir_fd: int) -> str: ...


_posix = cast(_Posix, os)


class _Group(Protocol):
    gr_gid: int


class _Groups(Protocol):
    def getgrnam(self, name: str) -> _Group: ...


def _protocol_configuration(path: str) -> bool:
    p = PurePosixPath(path)
    return p.parent == PurePosixPath(EVIDENCE_DIRECTORY.as_posix()) and (
        p.name in {INSTALLATION_NAME, "review-qualification-required"}
        or _POLICY.fullmatch(p.name) is not None
        or _EVIDENCE.fullmatch(p.name) is not None
    )


def _capture(path: str) -> bool:
    parent = PurePosixPath(path).parent
    root = PurePosixPath(CONTROL_DIRECTORY.as_posix())
    return (
        _protocol_configuration(path)
        or parent == root
        or (
            parent == root / "proofs"
            and _BLOB.fullmatch(PurePosixPath(path).name) is not None
        )
    )


def _scan_root(root: Path) -> tuple[dict[str, ConfigurationNode], dict[str, bytes]]:
    nodes: dict[str, ConfigurationNode] = {}
    contents: dict[str, bytes] = {}

    links: list[tuple[int, str, int]] = []
    flags = os.O_RDONLY | _posix.O_DIRECTORY | _posix.O_NOFOLLOW | _posix.O_CLOEXEC

    @contextmanager
    def pin_directory(parent: int, name: str) -> Iterator[int]:
        fd = _posix.open(name, flags, dir_fd=parent)
        links.append((parent, name, fd))
        try:
            yield fd
        finally:
            links.pop()
            _posix.close(fd)

    def verify_links() -> None:
        # Keep RootNamespace's ancestor checks at each subtree boundary,
        # even though descendants are opened from the pinned parent.
        for parent, name, fd in links:
            opened = _posix.fstat(fd)
            check_directory(opened)
            named = _posix.stat(name, dir_fd=parent, follow_symlinks=False)
            check_directory(named)
            _need(
                (named.st_dev, named.st_ino, named.st_mode, named.st_uid, named.st_gid)
                == (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_uid, opened.st_gid),
                "root_ancestor_replaced",
            )

    def walk(path: Path, parent: int, directory: os.stat_result, depth: int) -> None:
        _need(depth <= 64 and len(nodes) < MAX_NODES, "configuration_inventory_limit")
        verify_links()
        check_directory(directory)
        nodes[str(path)] = ConfigurationNode(
            "directory",
            stat.S_IMODE(directory.st_mode),
            directory.st_uid,
            directory.st_gid,
            _EMPTY,
        )
        names = sorted(_posix.listdir(parent))
        _need(len(names) <= MAX_NODES, "configuration_inventory_limit")
        for name in names:
            _name(name)
            child = path / name
            info = _posix.stat(name, dir_fd=parent, follow_symlinks=False)
            _need(
                info.st_uid == 0
                and (stat.S_ISLNK(info.st_mode) or not info.st_mode & 0o022),
                "configuration_metadata",
            )
            if stat.S_ISDIR(info.st_mode):
                check_directory(info)
                _need(
                    depth < 64 and len(nodes) < MAX_NODES, "configuration_inventory_limit"
                )
                with pin_directory(parent, name) as child_fd:
                    opened = _posix.fstat(child_fd)
                    _need(
                        stamp(info) == stamp(opened), "configuration_directory_changed"
                    )
                    walk(child, child_fd, opened, depth + 1)
                _need(
                    stamp(info)
                    == stamp(
                        _posix.stat(name, dir_fd=parent, follow_symlinks=False)
                    ),
                    "configuration_directory_changed",
                )
                continue
            _need(info.st_nlink == 1, "configuration_hardlink")
            digest: str
            if stat.S_ISLNK(info.st_mode):
                target = _posix.readlink(name, dir_fd=parent).encode()
                _need(
                    0 < len(target) <= MAX_FILE_BYTES, "configuration_symlink_size"
                )
                digest = sha256(target)
                kind = "symlink"
            else:
                _need(stat.S_ISREG(info.st_mode), "configuration_special_file")
                parent_path = PurePosixPath(child.parent.as_posix())
                control_path = PurePosixPath(CONTROL_DIRECTORY.as_posix())
                limit = (
                    MAX_INSTALLATION_RESULT_BYTES
                    if child == CONTROL_DIRECTORY / "installation-result.json"
                    else MAX_POLICY_BYTES
                    if _POLICY.fullmatch(name)
                    and child.parent == EVIDENCE_DIRECTORY
                    else 4_000_000
                    if parent_path
                    in {control_path / "code", control_path / "proofs"}
                    else MAX_FILE_BYTES
                )
                _need(0 <= info.st_size <= limit, "configuration_size")
                fd = _posix.open(
                    name,
                    os.O_RDONLY
                    | _posix.O_NOFOLLOW
                    | _posix.O_CLOEXEC
                    | _posix.O_NONBLOCK,
                    dir_fd=parent,
                )
                try:
                    _need(
                        stamp(info) == stamp(_posix.fstat(fd)),
                        "configuration_open_changed",
                    )
                    hashed = hashlib.sha256()
                    retained: list[bytes] = []
                    count = 0
                    while part := _posix.read(fd, 65_536):
                        count += len(part)
                        _need(count <= limit, "configuration_size")
                        hashed.update(part)
                        if _capture(str(child)):
                            retained.append(part)
                    _need(
                        count == info.st_size
                        and stamp(info) == stamp(_posix.fstat(fd)),
                        "configuration_file_changed",
                    )
                    digest = hashed.hexdigest()
                    if _capture(str(child)):
                        contents[str(child)] = b"".join(retained)
                finally:
                    _posix.close(fd)
                kind = "regular"
            _need(
                stamp(info)
                == stamp(_posix.stat(name, dir_fd=parent, follow_symlinks=False)),
                "configuration_file_changed",
            )
            nodes[str(child)] = ConfigurationNode(
                kind, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, digest
            )
            _need(len(nodes) <= MAX_NODES, "configuration_inventory_limit")
        _need(
            names == sorted(_posix.listdir(parent))
            and stamp(directory) == stamp(_posix.fstat(parent)),
            "configuration_tree_changed",
        )
        verify_links()

    try:
        _need(root.is_absolute() and ".." not in root.parts, "root_namespace_path")
        anchor = root.parents[-1] if root != root.parent else root
        with RootNamespace(anchor).held() as anchor_fd, ExitStack() as chain:
            # The absolute name also binds the pinned slash to the live root.
            links.append((anchor_fd, anchor.as_posix(), anchor_fd))
            parent = anchor_fd
            for name in root.parts[1:]:
                parent = chain.enter_context(pin_directory(parent, name))
                check_directory(_posix.fstat(parent))
            walk(root, parent, _posix.fstat(parent), 0)
    except (OSError, UnicodeError):
        raise QualificationUnavailable("configuration_unavailable") from None
    return nodes, contents


def _systemctl_output(arguments: list[str]) -> bytes:
    try:
        result = subprocess.run(
            ["/usr/bin/systemctl", *arguments],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        raise QualificationUnavailable("configuration_unit_unavailable") from None
    _need(0 < len(result.stdout) <= MAX_FILE_BYTES, "configuration_unit_size")
    return result.stdout


def _unit_inventory() -> dict[str, ConfigurationNode]:
    def load_state(name: str) -> bytes:
        return _systemctl_output(
            ["show", name, "--property=LoadState", "--value", "--no-pager"]
        )

    # Every snapshot still reads each effective unit and hashes its exact bytes.
    with ThreadPoolExecutor(max_workers=4) as pool:
        states = dict(zip(QUALIFICATION_UNIT_NAMES,
                          pool.map(load_state, QUALIFICATION_UNIT_NAMES), strict=True))
        _need(
            set(states.values()) in ({b"not-found\n"}, {b"loaded\n"}),
            "configuration_qualification_units_incomplete",
        )

        def read_unit(name: str) -> ConfigurationNode:
            if states.get(name) == b"not-found\n":
                return ConfigurationNode("unit_absent", 0, 0, 0, sha256(states[name]))
            return ConfigurationNode(
                "unit", 0, 0, 0, sha256(_systemctl_output(["cat", name, "--no-pager"]))
            )

        return {
            "unit:" + name: node
            for name, node in zip(UNIT_NAMES, pool.map(read_unit, UNIT_NAMES), strict=True)
        }


def full_configuration_snapshot() -> ConfigurationSnapshot:
    """Actual fixed-root walk; Linux/Root only. Nothing is a source/static receipt."""
    _linux()
    _need(_posix.getuid() == _posix.geteuid() == 0, "configuration_root_required")
    import grp

    gid = cast(_Groups, grp).getgrnam("agent-hub").gr_gid
    configuration: dict[str, ConfigurationNode] = {}
    contents: dict[str, bytes] = {}
    for root in CONFIGURATION_ROOTS:
        nodes, managed = _scan_root(root)
        configuration.update(nodes)
        contents.update(managed)
    control, managed = _scan_root(CONTROL_DIRECTORY)
    contents.update(managed)
    return ConfigurationSnapshot(
        configuration, control, contents, _unit_inventory(), gid
    )


def _validate_snapshot(value: ConfigurationSnapshot) -> None:
    _need(
        isinstance(value, ConfigurationSnapshot)
        and type(value.managed_gid) is int
        and value.managed_gid >= 0,
        "configuration_snapshot",
    )
    _need(
        set(value.units) == {"unit:" + name for name in UNIT_NAMES},
        "configuration_unit_inventory",
    )
    roots = tuple(PurePosixPath(p.as_posix()) for p in CONFIGURATION_ROOTS)
    for group, root in (
        (value.configuration, None),
        (value.control, PurePosixPath(CONTROL_DIRECTORY.as_posix())),
    ):
        _need(0 < len(group) <= MAX_NODES, "configuration_inventory_limit")
        for path, node in group.items():
            p = PurePosixPath(path)
            _need(
                p.is_absolute()
                and p.as_posix() == path
                and ".." not in p.parts
                and "\\" not in path
                and "\0" not in path
                and (
                    any(p == r or r in p.parents for r in roots)
                    if root is None
                    else p == root or root in p.parents
                ),
                "configuration_namespace",
            )
            _need(
                node.kind in {"regular", "directory", "symlink"}
                and type(node.mode) is int
                and 0 <= node.mode <= 0o7777
                and type(node.uid) is int
                and node.uid == 0
                and type(node.gid) is int
                and node.gid >= 0
                and (node.kind == "symlink" or not node.mode & 0o022),
                "configuration_metadata",
            )
            _digest(node.sha256)
            if node.kind == "directory":
                _need(node.sha256 == _EMPTY, "configuration_directory_digest")
            selected_roots = roots if root is None else (root,)
            if p not in selected_roots:
                _need(
                    p.parent.as_posix() in group
                    and group[p.parent.as_posix()].kind == "directory",
                    "configuration_parent_inventory",
                )
    for declared_root in (*CONFIGURATION_ROOTS, CONTROL_DIRECTORY):
        group = (
            value.control if declared_root == CONTROL_DIRECTORY else value.configuration
        )
        _need(
            declared_root.as_posix() in group
            and group[declared_root.as_posix()].kind == "directory",
            "configuration_root_inventory",
        )
    for key, node in value.units.items():
        _need(
            node.mode == node.uid == node.gid == 0
            and (
                node.kind == "unit"
                or (
                    key in {"unit:" + n for n in QUALIFICATION_UNIT_NAMES}
                    and node.kind == "unit_absent"
                    and node.sha256 == sha256(b"not-found\n")
                )
            ),
            "configuration_unit_inventory",
        )
        _digest(node.sha256)
    _need(
        len({value.units["unit:" + name].kind for name in QUALIFICATION_UNIT_NAMES})
        == 1,
        "configuration_qualification_units_incomplete",
    )
    nodes = {**value.configuration, **value.control}
    for path, raw in value.managed_contents.items():
        _need(
            path in nodes and type(raw) is bytes and sha256(raw) == nodes[path].sha256,
            "configuration_managed_digest",
        )


def _managed_node(value: ConfigurationSnapshot, path: str) -> ConfigurationNode:
    node = value.configuration.get(path) or value.control.get(path)
    _need(node is not None, "configuration_managed_missing")
    assert node is not None
    _need(
        node.kind == "regular"
        and node.uid == 0
        and node.gid == value.managed_gid
        and node.mode == 0o640,
        "configuration_managed_metadata",
    )
    return node


def _raw(value: ConfigurationSnapshot, path: str) -> bytes:
    node = _managed_node(value, path)
    raw = value.managed_contents.get(path)
    _need(
        type(raw) is bytes and raw is not None and sha256(raw) == node.sha256,
        "configuration_managed_digest",
    )
    assert raw is not None
    return raw


def _control_names(value: ConfigurationSnapshot, *, allow_temporary: bool) -> None:
    root = PurePosixPath(CONTROL_DIRECTORY.as_posix())
    for path, node in value.control.items():
        p = PurePosixPath(path)
        if path == CONTROL_DIRECTORY.as_posix():
            continue
        if p in {root / "code", root / "proofs"}:
            _need(
                node.kind == "directory"
                and node.uid == 0
                and node.gid == value.managed_gid
                and node.mode == 0o750,
                "configuration_repository_directory",
            )
            continue
        if p.parent == root / "code":
            _need(p.name.endswith(".py"), "configuration_code_name")
            _managed_node(value, path)
            continue
        if p.parent == root / "proofs":
            match = _BLOB.fullmatch(p.name)
            _need(
                match is not None and node.sha256 == match[1],
                "configuration_proof_digest",
            )
            _managed_node(value, path)
            continue
        _need(
            p.parent == root
            and node.kind == "regular"
            and (
                p.name in _CONTROL_FIXED
                or _AUDIT.fullmatch(p.name) is not None
                or _RESULT.fullmatch(p.name) is not None
                or _REPLACEMENT_RECORD.fullmatch(p.name) is not None
                or (allow_temporary and _TEMPORARY.fullmatch(p.name) is not None)
            ),
            "configuration_control_inventory",
        )
        raw = _raw(value, path)
        addressed = _AUDIT.fullmatch(p.name)
        if addressed:
            _need(sha256(raw) == addressed[1], "configuration_control_digest")


def _repository_closure(
    value: ConfigurationSnapshot,
    active: InstallationPolicy | None,
    policies: Mapping[str, InstallationPolicy],
    installation: dict[str, object] | None,
) -> None:
    """Exact RootProofRepository trees; artifact bytes are data, never executed."""
    root = PurePosixPath(CONTROL_DIRECTORY.as_posix())
    code_root, proof_root = root / "code", root / "proofs"
    repository_present = any(
        PurePosixPath(p) in {code_root, proof_root}
        or code_root in PurePosixPath(p).parents
        or proof_root in PurePosixPath(p).parents
        for p in value.control
    )
    if not repository_present and active is None:
        return
    _need(active is not None, "configuration_repository_policy")
    assert active is not None
    _need(
        code_root.as_posix() in value.control
        and proof_root.as_posix() in value.control,
        "configuration_repository_missing",
    )
    actual_code = {
        PurePosixPath(p).name: node.sha256
        for p, node in value.control.items()
        if PurePosixPath(p).parent == code_root
    }
    _need(actual_code == dict(active.issuer_code), "configuration_code_closure")
    required: set[str] = set()
    # Previously installed policy records/proofs remain intact; code filenames
    # select only the active policy. Old code may be preserved as a pinned blob.
    preserved_code: set[str] = set()
    for policy in policies.values():
        required.update(policy.provenance_files.values())
        preserved_code.update(policy.issuer_code.values())
        request_digest = policy.provenance_files.get("issuer-request.json")
        _need(request_digest is not None, "configuration_issuer_request")
        assert request_digest is not None
        request = _object(
            _raw(value, (proof_root / (request_digest + ".blob")).as_posix()), 4_000_000
        )
        aliases = request.get("artifacts")
        _need(
            type(aliases) is dict and 0 < len(aliases) <= 10000,
            "configuration_artifact_map",
        )
        assert isinstance(aliases, dict)
        for digest, label in aliases.items():
            required.add(_digest(digest))
            _need(
                type(label) is str
                and 0 < len(label) <= 4096
                and all(ord(c) >= 32 for c in label),
                "configuration_artifact_label",
            )
        receipt_digest = policy.provenance_files.get("native-receipt.json")
        if receipt_digest is not None:
            receipt = _object(
                _raw(value, (proof_root / (receipt_digest + ".blob")).as_posix()), 4_000_000
            )
            fields = ("native_source_proof", "native_metadata", "native_collection")
            # Older receipts have none of these references. A current receipt
            # binds all three; paths are labels, not additional filesystem roots.
            if any(key in receipt for key in fields):
                for key in fields:
                    reference = receipt.get(key)
                    _need(
                        type(reference) is dict and set(reference) == {"path", "sha256"},
                        "configuration_native_receipt_reference",
                    )
                    assert isinstance(reference, dict)
                    label = reference["path"]
                    _need(
                        type(label) is str
                        and 0 < len(label) <= 4096
                        and all(ord(c) >= 32 for c in label),
                        "configuration_native_receipt_reference",
                    )
                    required.add(_digest(reference["sha256"]))
    actual_proofs = {
        node.sha256
        for p, node in value.control.items()
        if PurePosixPath(p).parent == proof_root
    }
    if installation is not None:
        request = cast(dict[str, object], installation["issued_request"])
        aliases = request.get("artifacts")
        _need(
            type(aliases) is dict and 0 < len(aliases) <= 10000,
            "configuration_artifact_map",
        )
        assert isinstance(aliases, dict)
        for digest, label in aliases.items():
            required.add(_digest(digest))
            _need(
                type(label) is str
                and 0 < len(label) <= 4096
                and all(ord(c) >= 32 for c in label),
                "configuration_artifact_label",
            )
        # The committed Root head pins this optional immutable result mirror.
        preserved_code.add(
            sha256(_raw(value, (root / "installation-result.json").as_posix()))
        )
    _need(
        required <= actual_proofs <= required | preserved_code,
        "configuration_proof_closure",
    )


def parse_installation_result(raw: bytes) -> dict[str, object]:
    """Shared bounded closed-envelope reader; never implies committed admission."""
    result = _object(raw, MAX_INSTALLATION_RESULT_BYTES)
    _need(
        set(result)
        == {
            "version",
            "request_sha256",
            "policy_sha256",
            "epoch",
            "issued_request",
            "observation",
            "records",
            "receipt",
        }
        and type(result["version"]) is int
        and result["version"] == 1
        and type(result["epoch"]) is int
        and 0 < result["epoch"] < 2**63
        and all(
            type(result[k]) is dict
            for k in ("issued_request", "observation", "records", "receipt")
        ),
        "configuration_installation_result",
    )
    _digest(result["request_sha256"])
    _digest(result["policy_sha256"])
    records = cast(dict[str, object], result["records"])
    _need(
        set(records) == {"provider_record", "native_record", "evidence"}
        and all(type(v) is dict for v in records.values()),
        "configuration_installation_records",
    )
    return result


def _installation_result(
    value: ConfigurationSnapshot, policy_sha: str | None
) -> dict[str, object] | None:
    root = PurePosixPath(CONTROL_DIRECTORY.as_posix())
    head_path = (root / "installation.json").as_posix()
    result_path = (root / "installation-result.json").as_posix()
    if head_path not in value.control and result_path not in value.control:
        return None
    head = _object(_raw(value, head_path), 131_072)
    _need(
        set(head)
        == {
            "version",
            "request_sha256",
            "policy_sha256",
            "epoch",
            "phase",
            "issued_at",
            "valid_until",
            "result_sha256",
        }
        and type(head["version"]) is int
        and head["version"] == 1
        and type(head["epoch"]) is int
        and 0 < head["epoch"] < 2**63
        and head["phase"] in {"CLAIMED", "RESULT_SAVED", "COMMITTED"},
        "configuration_installation_head",
    )
    _digest(head["request_sha256"])
    _need(
        _digest(head["policy_sha256"]) == policy_sha,
        "configuration_installation_policy",
    )
    _need(
        _timestamp(head["valid_until"]) > _timestamp(head["issued_at"]),
        "configuration_installation_window",
    )
    _need(head["phase"] == "COMMITTED", "configuration_installation_incomplete")
    _need(
        all(
            value.units["unit:" + name].kind == "unit"
            for name in QUALIFICATION_UNIT_NAMES
        ),
        "configuration_installed_units_missing",
    )
    raw = _raw(value, result_path)
    _need(
        sha256(raw) == _digest(head["result_sha256"]),
        "configuration_installation_result_digest",
    )
    result = parse_installation_result(raw)
    _need(
        all(result[k] == head[k] for k in ("request_sha256", "policy_sha256", "epoch")),
        "configuration_installation_result",
    )
    return result


_projection_intent_parser: ContextVar[Callable[[str, bytes], ReplacementIntent] | None] = ContextVar(
    "qualification_projection_intent_parser", default=None
)


@contextmanager
def reuse_projection_intent_parsing() -> Iterator[None]:
    """Reuse validated immutable records within one maintenance invocation."""
    from .replacement import parse_intent

    cache = lru_cache(maxsize=2048)(parse_intent)
    token = _projection_intent_parser.set(cache)
    try:
        yield
    finally:
        _projection_intent_parser.reset(token)
        cache.cache_clear()


def _parse_projection_intent(name: str, raw: bytes) -> ReplacementIntent:
    from .replacement import parse_intent

    parser = _projection_intent_parser.get()
    if parser is None or type(name) is not str or type(raw) is not bytes or len(raw) > 16 * 1024:
        return parse_intent(name, raw)
    # _raw has already checked this snapshot's bytes. The full projection,
    # completion comparison, and the independent recovery parser still run.
    return parser(name, raw)


def project_stable(value: ConfigurationSnapshot) -> dict[str, str]:
    """Stable identity covers three configuration trees, including directories.

    CONTROL is deliberately not in that identity: its protocol data contains
    the policy/identity itself. Its complete directory/leaf metadata stays in
    the snapshot, Root checks, repository closure and exact before/after audit.
    Only individually validated protocol leaves leave the three-tree projection.
    """
    _validate_snapshot(value)
    _control_names(value, allow_temporary=False)
    excluded: set[str] = set()
    policies: dict[str, InstallationPolicy] = {}
    active_digest: str | None = None
    for path in value.configuration:
        p = PurePosixPath(path)
        if p.parent != PurePosixPath(EVIDENCE_DIRECTORY.as_posix()):
            continue
        policy = _POLICY.fullmatch(p.name)
        evidence = _EVIDENCE.fullmatch(p.name)
        if p.name == INSTALLATION_NAME:
            anchor = _object(_raw(value, path), 16_384)
            _need(
                set(anchor) == {"version", "policy_sha256"}
                and type(anchor["version"]) is int
                and anchor["version"] == 1,
                "configuration_anchor",
            )
            digest = _digest(anchor["policy_sha256"])
            active_digest = digest
            policy_path = (
                EVIDENCE_DIRECTORY / ("review-qualification-policy-" + digest + ".json")
            ).as_posix()
            _need(sha256(_raw(value, policy_path)) == digest, "configuration_anchor")
            excluded.add(path)
        elif p.name == "review-qualification-required":
            _need(
                _raw(value, path) == b"root-installed-qualification-required-v1\n",
                "configuration_required_marker",
            )
            excluded.add(path)
        elif policy:
            raw = _raw(value, path)
            _need(sha256(raw) == policy[1], "configuration_policy_digest")
            policies[policy[1]] = parse_policy(raw)
            excluded.add(path)
        elif evidence:
            raw = _raw(value, path)
            _need(sha256(raw) == evidence[1], "configuration_evidence_digest")
            _object(raw, 131_072)
            excluded.add(path)
        else:
            _need(
                not p.name.startswith(
                    ("review-qualification-policy-", "review-evidence-")
                ),
                "configuration_managed_name",
            )
    _need(not policies or active_digest in policies, "configuration_anchor")
    installation = _installation_result(value, active_digest)
    _repository_closure(
        value,
        policies.get(active_digest) if active_digest is not None else None,
        policies,
        installation,
    )
    for path in value.control:
        p = PurePosixPath(path)
        name = p.name
        if path == CONTROL_DIRECTORY.as_posix():
            continue
        if (
            p.parent != PurePosixPath(CONTROL_DIRECTORY.as_posix())
            or value.control[path].kind == "directory"
        ):
            # Fixed subtrees are already checked against complete policy closure.
            continue
        raw = _raw(value, path)
        if name.endswith(".lock"):
            _need(
                raw == b"qualification-kernel-lock-v1\n", "configuration_control_lock"
            )
        elif name == "current.json":
            parse_manifest(raw)
        elif name == "installation-result.json":
            # Already parsed with the dedicated bound and tied to COMMITTED head
            # above. Never reapply the unrelated 131072-byte control-head cap.
            continue
        elif _REPLACEMENT_RECORD.fullmatch(name):
            if name.endswith('.done.json'):
                owner_name = name.removesuffix('.done.json') + '.json'
                owner_raw = _raw(value, (CONTROL_DIRECTORY/owner_name).as_posix())
                intent = _parse_projection_intent(owner_name, owner_raw)
                _need(raw == intent.completion_raw,'configuration_replacement_completion')
            else:
                _parse_projection_intent(name, raw)
            continue  # Dedicated bounded parser, not an unrelated 131072 cap.
        else:
            document = _object(raw, 131_072)
            _need(
                type(document.get("version")) is int and document["version"] == 1,
                "configuration_control_document",
            )
            if name == "identity.json":
                _need(
                    set(document) == {"version", "epoch", "policy_sha256", "state"}
                    and type(document["epoch"]) is int
                    and 0 < document["epoch"] < 2**63
                    and document["state"]
                    in {
                        "ACTIVE",
                        "DRAINING",
                        "HELD_UNKNOWN",
                        "REQUALIFICATION_REQUIRED",
                    },
                    "configuration_control_identity",
                )
                _digest(document["policy_sha256"])
    return {
        **{
            path: node.digest
            for path, node in value.configuration.items()
            if path not in excluded
        },
        **{path: node.digest for path, node in value.units.items()},
    }


def assert_exact_delta(
    before: ConfigurationSnapshot,
    after: ConfigurationSnapshot,
    changes: Mapping[str, tuple[str | None, str | None]],
) -> None:
    """Whole-tree audit, not write authority: only explicit protocol-file deltas."""
    _validate_snapshot(before)
    _validate_snapshot(after)
    _control_names(before, allow_temporary=True)
    _control_names(after, allow_temporary=True)
    _need(
        before.managed_gid == after.managed_gid and len(changes) <= 2,
        "configuration_publication_scope",
    )
    old = {**before.configuration, **before.control, **before.units}
    new = {**after.configuration, **after.control, **after.units}
    wanted: set[str] = set()
    for path, (expected_old, expected_new) in changes.items():
        p = PurePosixPath(path)
        _need(
            path == p.as_posix() and ".." not in p.parts,
            "configuration_publication_path",
        )
        if p.parent == PurePosixPath(EVIDENCE_DIRECTORY.as_posix()):
            match = _EVIDENCE.fullmatch(p.name)
            _need(
                match is not None and expected_old is None and expected_new is not None,
                "configuration_publication_scope",
            )
            assert match is not None
            _need(
                path in new and new[path].sha256 == match[1],
                "configuration_publication_evidence",
            )
        else:
            _need(
                p.parent == PurePosixPath(CONTROL_DIRECTORY.as_posix())
                and (
                    p.name in _HEADS
                    or _AUDIT.fullmatch(p.name) is not None
                    or _RESULT.fullmatch(p.name) is not None
                    or _TEMPORARY.fullmatch(p.name) is not None
                ),
                "configuration_publication_scope",
            )
            _need(
                expected_new is not None or _TEMPORARY.fullmatch(p.name) is not None,
                "configuration_publication_delete",
            )
            if p.name not in _HEADS and _TEMPORARY.fullmatch(p.name) is None:
                _need(
                    expected_old is None or expected_old == expected_new,
                    "configuration_publication_immutable",
                )
        for nodes, expected, frame in (
            (old, expected_old, before),
            (new, expected_new, after),
        ):
            if expected is None:
                _need(path not in nodes, "configuration_publication_expected")
            else:
                _digest(expected)
                _need(
                    path in nodes and nodes[path].digest == expected,
                    "configuration_publication_expected",
                )
                _raw(frame, path)
        if expected_old != expected_new:
            wanted.add(path)
    actual = {
        path for path in old.keys() | new.keys() if old.get(path) != new.get(path)
    }
    _need(actual == wanted, "configuration_publication_unexpected_delta")
