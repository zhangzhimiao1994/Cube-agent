from __future__ import annotations

import importlib
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


def api() -> Any:
    try:
        return importlib.import_module("agent_hub.qualification.store")
    except ModuleNotFoundError:
        pytest.fail("root-anchored production store is missing")


def node(**changes: int) -> Any:
    fields = {
        "st_mode": stat.S_IFREG | 0o640,
        "st_uid": 0,
        "st_gid": 10001,
        "st_nlink": 1,
        "st_dev": 1,
        "st_ino": 2,
        "st_size": 8,
        "st_mtime_ns": 1,
        "st_ctime_ns": 1,
    }
    return SimpleNamespace(**{**fields, **changes})


@pytest.mark.parametrize(
    "change",
    [
        {"st_uid": 10001},
        {"st_mode": stat.S_IFREG | 0o660},
        {"st_mode": stat.S_IFLNK | 0o777},
        {"st_nlink": 2},
        {"st_size": 20000},
    ],
)
def test_leaf_rejects_nonroot_writable_links_special_or_oversized(
    change: dict[str, int],
) -> None:
    q = api()
    with pytest.raises(q.QualificationUnavailable):
        q.check_leaf(node(**change), maximum=16384)


def test_root_metadata_contract_is_strict_not_a_configurable_uid_bypass() -> None:
    q = api()
    q.check_leaf(node(), maximum=16384)
    q.check_directory(node(st_mode=stat.S_IFDIR | 0o750, st_nlink=3))
    for wrong in [
        node(st_mode=stat.S_IFDIR | 0o770),
        node(st_mode=stat.S_IFDIR | 0o755, st_uid=10001),
    ]:
        with pytest.raises(q.QualificationUnavailable):
            q.check_directory(wrong)


def test_root_store_denies_unsafe_names_before_opening_anything() -> None:
    q = api()
    store = q.RootNamespace(Path("/var/lib/agent-hub-review-qualification"))
    for leaf in ["../secrets.env", "/etc/shadow", "x/y", ".", "", "a\\b"]:
        with pytest.raises(q.QualificationUnavailable):
            store.read(leaf, maximum=10)


def test_native_windows_has_no_silent_unprivileged_root_emulation(
    tmp_path: Path,
) -> None:
    if os.name != "nt":
        pytest.skip("Windows-only platform denial")
    q = api()
    with pytest.raises(q.QualificationUnavailable, match="linux_required"):
        q.RootNamespace(tmp_path).read("current.json", maximum=1024)


def policy() -> dict[str, object]:
    fields = [
        "source",
        "runtime",
        "resources",
        "dependencies",
        "configuration",
        "catalog",
        "settings",
        "provider_contracts",
        "provenance",
    ]
    return {
        "version": 1,
        "revision": "1" * 40,
        "tree": "2" * 40,
        "release_stamp": "20261115000000",
        "identity": dict.fromkeys(fields, "a" * 64),
        "tenant_id": "00000000-0000-4000-8000-000000000001",
        "catalog_version": 7,
        "approval_review_sha256": "b" * 64,
        "secret_fingerprints": {"secret://00000000-0000-4000-8000-000000000002": "c" * 64},
        "max_lifetime_seconds": 21600,
        "observation_max_age_seconds": 90,
        "renew_before_seconds": 1800,
        "source_files": {"src/agent_hub/app.py": "d" * 64},
        "resource_files": {"web/dist/index.html": "e" * 64},
        "dependency_files": {".venv/pyvenv.cfg": "f" * 64},
        "configuration_files": {"/etc/agent-hub/review-activation.env": "a" * 64},
        "provenance_files": {
            "source-index.json": "b" * 64,
            "review-index.json": "c" * 64,
            "native-index.json": "d" * 64,
        },
        "issuer_code": {"online_issuer.py": "e" * 64},
    }


def test_root_policy_not_bound_to_legacy_eighty_minutes() -> None:
    q = api()
    parsed = q.parse_policy(json.dumps(policy()).encode())
    assert parsed.max_lifetime_seconds == 21600 and parsed.catalog_version == 7


def test_maintenance_reuses_only_successful_parses_of_identical_policy_bytes() -> None:
    q = api()
    original = json.dumps(policy()).encode()
    changed = json.dumps({**policy(), "catalog_version": 8}).encode()
    malformed = json.dumps({**policy(), "catalog_version": 0}).encode()

    with q.reuse_policy_parsing():
        first = q.parse_policy(original)
        assert q.parse_policy(memoryview(original).tobytes()) is first
        assert q.parse_policy(changed).catalog_version == 8
        with pytest.raises(q.QualificationUnavailable):
            q.parse_policy(malformed)
        with pytest.raises(q.QualificationUnavailable):
            q.parse_policy(bytearray(original))
        with pytest.raises(TypeError):
            first.dependency_files["new"] = "a" * 64

    assert q.parse_policy(original) is not first


def test_cached_installation_still_checks_the_content_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    raw = json.dumps(policy()).encode()
    digest = sha256(raw).hexdigest()
    filenames = {
        q.INSTALLATION_NAME: 0,
        f"review-qualification-policy-{digest}.json": 1,
    }
    opened = {0: json.dumps({"version": 1, "policy_sha256": digest}).encode(), 1: raw}

    @contextmanager
    def leaf(namespace: object, name: str, *, maximum: int) -> Iterator[int]:
        yield filenames[name]

    def read_bytes(fd: int, maximum: int) -> bytes:
        return opened[fd]

    monkeypatch.setattr(q.RootNamespace, "leaf", leaf)
    monkeypatch.setattr(q.RootNamespace, "_read_bytes", staticmethod(read_bytes))
    store = q.RootFileStore()

    with q.reuse_policy_parsing():
        assert store.installation()[1] == digest
        opened[1] = json.dumps({**policy(), "catalog_version": 8}).encode()
        with pytest.raises(q.QualificationUnavailable, match="root_leaf_digest"):
            store.installation()


@pytest.mark.parametrize(
    "change",
    [
        {"version": True},
        {"max_lifetime_seconds": True},
        {"renew_before_seconds": 21600},
        {"source_files": {"../escape.py": "d" * 64}},
        {"configuration_files": {"/proc/self/environ": "a" * 64}},
        {"issuer_code": {"../run.py": "a" * 64}},
        {"tenant_id": "not-uuid"},
        {"caller_approved": True},
        {"catalog_version": 0},
    ],
)
def test_policy_rejects_untrusted_shape_paths_and_lifetime(
    change: dict[str, object],
) -> None:
    q = api()
    with pytest.raises(q.QualificationUnavailable):
        q.parse_policy(json.dumps({**policy(), **change}).encode())


def test_real_secret_reference_is_metadata_not_a_filesystem_path() -> None:
    q=api();value=policy()
    value['secret_fingerprints']={'secret://00000000-0000-4000-8000-000000000002':'a'*64}
    assert q.parse_policy(json.dumps(value).encode()).secret_fingerprints


def test_relative_inventories_validate_without_per_file_path_objects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    path_type = q.PurePosixPath

    def absolute_path_only(path: str) -> Any:
        assert path.startswith("/"), "relative policy path created a pathlib object"
        return path_type(path)

    monkeypatch.setattr(q, "PurePosixPath", absolute_path_only)
    value = policy()
    names = [".", ".hidden/β.py", "site-packages/module..name/entry.py", "package/.dot"]
    value["dependency_files"] = dict.fromkeys(names, "f" * 64)
    assert q.parse_policy(json.dumps(value).encode()).dependency_files == value["dependency_files"]
    for name in ("", "/pkg/file", "pkg/", "./pkg", "pkg/./file", "pkg//file", "pkg/../file", ".."):
        with pytest.raises(q.QualificationUnavailable, match="policy_path"):
            q.parse_policy(json.dumps({**value, "dependency_files": {name: "f" * 64}}).encode())
