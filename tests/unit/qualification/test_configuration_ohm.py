"""Synthetic configuration/inventory faults; never Root or installation evidence."""

from __future__ import annotations

import asyncio
import importlib
from dataclasses import replace
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import Any

import pytest

from agent_hub.qualification.lifecycle import (
    QualificationUnavailable,
    _canonical,
    sha256,
)


def api() -> Any:
    try:
        return importlib.import_module("agent_hub.qualification.configuration")
    except ModuleNotFoundError:
        pytest.fail("complete Root configuration inventory module is missing")


def node(raw: bytes = b"", *, kind: str = "regular", **kwargs: object) -> Any:
    q = api()
    return q.ConfigurationNode(
        kind=kind, mode=0o640, uid=0, gid=10001, sha256=sha256(raw), **kwargs
    )


def snapshot() -> Any:
    q = api()
    roots = {
        p.as_posix(): q.ConfigurationNode("directory", 0o755, 0, 0, sha256(b""))
        for p in q.CONFIGURATION_ROOTS
    }
    roots["/etc/agent-hub/secrets.env"] = node(b"synthetic-private-value")
    control = {
        q.CONTROL_DIRECTORY.as_posix(): q.ConfigurationNode(
            "directory", 0o750, 0, 10001, sha256(b"")
        )
    }
    units = {
        "unit:" + name: q.ConfigurationNode("unit", 0, 0, 0, sha256(name.encode()))
        for name in q.UNIT_NAMES
    }
    return q.ConfigurationSnapshot(roots, control, {}, units=units, managed_gid=10001)


def add_file(s: Any, path: str, raw: bytes, *, control: bool = False) -> Any:
    files = dict(s.control if control else s.configuration)
    files[path] = node(raw)
    contents = {**s.managed_contents, path: raw}
    return replace(
        s,
        **{"control" if control else "configuration": files},
        managed_contents=contents,
    )


def installation(stable: dict[str, str]) -> bytes:
    fields = (
        "source",
        "runtime",
        "resources",
        "dependencies",
        "configuration",
        "catalog",
        "settings",
        "provider_contracts",
        "provenance",
    )
    identity = dict.fromkeys(fields, "a" * 64)
    identity["configuration"] = sha256(_canonical(stable))
    return _canonical(
        {
            "version": 1,
            "revision": "1" * 40,
            "tree": "2" * 40,
            "release_stamp": "20261115000000",
            "identity": identity,
            "tenant_id": "00000000-0000-4000-8000-000000000001",
            "catalog_version": 7,
            "approval_review_sha256": "b" * 64,
            "secret_fingerprints": {
                "secret://00000000-0000-4000-8000-000000000002": "c" * 64
            },
            "max_lifetime_seconds": 21600,
            "observation_max_age_seconds": 90,
            "renew_before_seconds": 1800,
            "source_files": {"app.py": "d" * 64},
            "resource_files": {"app.py": "d" * 64},
            "dependency_files": {".venv/pyvenv.cfg": "e" * 64},
            "configuration_files": stable,
            "provenance_files": {"index.json": "f" * 64},
            "issuer_code": {"issuer.py": "a" * 64},
        }
    )


def test_policy_anchor_self_reference_has_stable_nonrecursive_projection() -> None:
    q = api()
    before = snapshot()
    stable = q.project_stable(before)
    after = installed_layout()
    after = add_file(
        after,
        "/etc/agent-hub/review-qualification-required",
        b"root-installed-qualification-required-v1\n",
    )
    assert q.project_stable(after) == stable
    assert after.configuration.keys() > before.configuration.keys()


@pytest.mark.parametrize("kind", ["regular", "directory", "symlink"])
def test_unknown_added_leaf_or_directory_cannot_hide_in_parent_projection(
    kind: str,
) -> None:
    q = api()
    before = snapshot()
    other = q.ConfigurationNode(
        kind, 0o777 if kind == "symlink" else 0o755, 0, 0, sha256(b"")
    )
    after = replace(
        before,
        configuration={**before.configuration, "/etc/caddy/new-unexpected": other},
    )
    assert q.project_stable(after) != q.project_stable(before)


@pytest.mark.parametrize(
    "field,value", [("sha256", "f" * 64), ("mode", 0o600), ("gid", 123)]
)
def test_secret_metadata_or_bytes_change_changes_identity(
    field: str, value: object
) -> None:
    q = api()
    before = snapshot()
    key = "/etc/agent-hub/secrets.env"
    after = replace(
        before,
        configuration={
            **before.configuration,
            key: replace(before.configuration[key], **{field: value}),
        },
    )
    assert q.project_stable(after) != q.project_stable(before)


def test_effective_unit_hash_is_part_of_identity_not_static_source() -> None:
    q = api()
    before = snapshot()
    key = "unit:" + q.UNIT_NAMES[0]
    after = replace(
        before, units={**before.units, key: replace(before.units[key], sha256="e" * 64)}
    )
    assert q.project_stable(after) != q.project_stable(before)


@pytest.mark.parametrize("corruption", ["digest", "owner", "mode", "anchor"])
def test_managed_leaf_must_be_verified_individually_before_exclusion(
    corruption: str,
) -> None:
    q = api()
    s = snapshot()
    raw = _canonical({"version": 1})
    path = "/etc/agent-hub/review-evidence-" + sha256(raw) + ".json"
    s = add_file(s, path, raw)
    if corruption == "anchor":
        s = add_file(
            s,
            "/etc/agent-hub/review-qualification-installation.json",
            _canonical({"version": 1, "policy_sha256": "a" * 64}),
        )
    else:
        changes: dict[str, dict[str, Any]] = {
            "digest": {"sha256": "f" * 64},
            "owner": {"uid": 10001},
            "mode": {"mode": 0o660},
        }
        s = replace(
            s,
            configuration={
                **s.configuration,
                path: replace(s.configuration[path], **changes[corruption]),
            },
        )
    with pytest.raises(QualificationUnavailable):
        q.project_stable(s)


def test_exact_new_digest_evidence_leaf_only_and_unknown_side_effects_refused() -> None:
    q = api()
    before = snapshot()
    raw = _canonical({"version": 1, "synthetic": "evidence"})
    path = "/etc/agent-hub/review-evidence-" + sha256(raw) + ".json"
    after = add_file(before, path, raw)
    allowed = {path: (None, after.configuration[path].digest)}
    q.assert_exact_delta(before, after, allowed)
    assert q.project_stable(before) == q.project_stable(after)
    extra = add_file(after, "/etc/caddy/unknown.conf", b"new config")
    with pytest.raises(QualificationUnavailable):
        q.assert_exact_delta(before, extra, allowed)
    wrong = "/etc/agent-hub/review-evidence-" + "a" * 64 + ".json"
    bad = add_file(before, wrong, raw)
    with pytest.raises(QualificationUnavailable):
        q.assert_exact_delta(
            before, bad, {wrong: (None, bad.configuration[wrong].digest)}
        )


def test_control_temp_and_cas_rename_are_exact_two_leaf_delta() -> None:
    q = api()
    before = snapshot()
    raw = _canonical({"version": 1})
    temporary = (q.CONTROL_DIRECTORY / (".qualification-" + "a" * 32)).as_posix()
    target = (q.CONTROL_DIRECTORY / "transaction.json").as_posix()
    staged = add_file(before, temporary, raw, control=True)
    q.assert_exact_delta(
        before, staged, {temporary: (None, staged.control[temporary].digest)}
    )
    files = dict(staged.control)
    files.pop(temporary)
    files[target] = node(raw)
    after = replace(staged, control=files, managed_contents={target: raw})
    q.assert_exact_delta(
        staged,
        after,
        {
            temporary: (staged.control[temporary].digest, None),
            target: (None, after.control[target].digest),
        },
    )
    with pytest.raises(QualificationUnavailable):
        q.project_stable(staged)
    with pytest.raises(QualificationUnavailable):
        q.assert_exact_delta(before, after, {})


@pytest.mark.parametrize(
    "path",
    [
        "/etc/agent-hub/secrets.env",
        "/etc/systemd/system/new.service",
        "/etc/agent-hub/review-qualification-installation.json",
    ],
)
def test_explicit_caller_change_map_cannot_authorize_arbitrary_configuration_write(
    path: str,
) -> None:
    q = api()
    before = snapshot()
    after = add_file(before, path, b"not permitted")
    old = before.configuration.get(path)
    with pytest.raises(QualificationUnavailable):
        q.assert_exact_delta(
            before,
            after,
            {
                path: (
                    None if old is None else old.digest,
                    after.configuration[path].digest,
                )
            },
        )


def test_snapshot_has_no_production_root_path_or_uid_override() -> None:
    q = api()
    import inspect

    assert not inspect.signature(q.full_configuration_snapshot).parameters
    if __import__("os").name == "nt":
        with pytest.raises(QualificationUnavailable):
            q.full_configuration_snapshot()


class SyntheticPosix:
    """Finite descriptor filesystem fault model; not native Root evidence."""

    O_RDONLY = 0
    O_NOFOLLOW = 1
    O_CLOEXEC = 2
    O_NONBLOCK = 4
    O_DIRECTORY = 8

    def __init__(
        self,
        *,
        changed_listing: bool = False,
        replaced_inode: bool = False,
        uid: int = 0,
        mode: int = 0o640,
        nlink: int = 1,
        nested: bool = False,
        directory_race: str | None = None,
    ) -> None:
        self.directory_entries = {
            (3, "etc"): 4,
            (4, "agent-hub"): 1,
            (1, "nested"): 5,
            (5, "inner"): 6,
        }
        self.raw = b"synthetic secret only"
        self.changed_listing, self.replaced_inode = changed_listing, replaced_inode
        self.uid, self.mode, self.nlink = uid, mode, nlink
        self.nested, self.directory_race = nested, directory_race
        self.offset = self.listings = 0
        self.opens: list[str] = []
        self.namespaces: list[str] = []
        self.directory_opens: list[tuple[int, str]] = []
        self.nested_visited = False
        self.inner_visited = False

    def info(self, name: str) -> Any:
        kind = 0o040000 if name == "root" else 0o120000 if name == "alias" else 0o100000
        mode = 0o755 if name == "root" else 0o777 if name == "alias" else self.mode
        inode = 1 if name == "root" else 2 if name == "alias" else 3
        if name == "secrets.env" and self.replaced_inode and self.offset:
            inode += 100
        return SimpleNamespace(
            st_mode=kind | mode,
            st_uid=self.uid,
            st_gid=0,
            st_nlink=2 if name == "root" else self.nlink,
            st_dev=1,
            st_ino=inode,
            st_size=len(self.raw) if name == "secrets.env" else 0,
            st_mtime_ns=1,
            st_ctime_ns=1,
        )

    def fstat(self, fd: int) -> Any:
        if fd == 3 or fd in self.directory_entries.values():
            result = self.directory_info(fd)
            if fd == 5 and self.directory_race == "open":
                result.st_ino += 100
            return result
        assert fd == 2
        return self.info("secrets.env")

    def directory_info(self, fd: int) -> Any:
        result = self.info("root")
        result.st_ino = fd
        if self.listings == 1 and not self.nested_visited and (
            (fd == 3 and self.directory_race == "anchor_entry")
            or (fd == 4 and self.directory_race == "ancestor_entry")
        ):
            result.st_mode |= 0o022
        return result

    def listdir(self, fd: int) -> list[str]:
        if fd == 5:
            self.nested_visited = True
            return ["inner"]
        if fd == 6:
            self.inner_visited = True
            return []
        assert fd == 1
        self.listings += 1
        return [
            "alias",
            "secrets.env",
            *(["nested"] if self.nested else []),
            *(["surprise"] if self.changed_listing and self.listings > 1 else []),
        ]

    def stat(self, name: str, **kwargs: Any) -> Any:
        assert kwargs["follow_symlinks"] is False
        if name == "/":
            assert kwargs["dir_fd"] == 3
            result = self.directory_info(3)
            if self.inner_visited and self.directory_race == "anchor_exit":
                result.st_ino += 100
            return result
        entry = (kwargs["dir_fd"], name)
        if entry in self.directory_entries:
            result = self.directory_info(self.directory_entries[entry])
            if (
                entry == (3, "etc")
                and self.listings == 1
                and not self.nested_visited
                and self.directory_race == "ancestor_name_entry"
            ):
                result.st_mode |= 0o022
            if (
                self.inner_visited
                and self.listings == 1
                and self.directory_race == "ancestor"
                and entry == (3, "etc")
            ):
                result.st_ino += 100
            return result
        assert kwargs["dir_fd"] == 1
        return self.info(name)

    def readlink(self, name: str, **kwargs: Any) -> str:
        assert name == "alias" and kwargs == {"dir_fd": 1}
        return "/outside/must-never-be-opened"

    def open(self, name: str, flags: int, *, dir_fd: int | None = None) -> int:
        if dir_fd is None:
            assert name == "/" and flags & self.O_DIRECTORY and flags & self.O_NOFOLLOW
            self.namespaces.append(name)
            return 3
        entry = (dir_fd, name)
        if entry in self.directory_entries:
            assert flags & self.O_DIRECTORY and flags & self.O_NOFOLLOW
            self.directory_opens.append(entry)
            return self.directory_entries[entry]
        assert dir_fd == 1 and name == "secrets.env"
        assert flags & self.O_NOFOLLOW
        self.opens.append(name)
        return 2

    def read(self, fd: int, count: int) -> bytes:
        assert fd == 2
        raw = self.raw[self.offset : self.offset + count]
        self.offset += len(raw)
        return raw

    def close(self, fd: int) -> None:
        assert fd in {2, 3} or fd in self.directory_entries.values()


def scan(monkeypatch: pytest.MonkeyPatch, filesystem: SyntheticPosix) -> Any:
    q = api()
    store = importlib.import_module("agent_hub.qualification.store")
    monkeypatch.setattr(store, "_linux", lambda: None)
    monkeypatch.setattr(store, "os", filesystem)
    monkeypatch.setattr(q, "_posix", filesystem)
    return q._scan_root(PurePosixPath("/etc/agent-hub"))


def test_scanner_hashes_all_entries_without_following_symlinks_or_retaining_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fs = SyntheticPosix()
    nodes, retained = scan(monkeypatch, fs)
    assert set(nodes) == {
        "/etc/agent-hub",
        "/etc/agent-hub/alias",
        "/etc/agent-hub/secrets.env",
    }
    assert nodes["/etc/agent-hub/alias"].sha256 == sha256(
        b"/outside/must-never-be-opened"
    )
    assert nodes["/etc/agent-hub/secrets.env"].sha256 == sha256(fs.raw)
    assert fs.opens == ["secrets.env"] and retained == {}


def test_scanner_opens_each_directory_edge_once(monkeypatch: pytest.MonkeyPatch) -> None:
    fs = SyntheticPosix(nested=True)
    nodes, retained = scan(monkeypatch, fs)

    assert fs.namespaces == ["/"]
    assert fs.directory_opens == [(3, "etc"), (4, "agent-hub"), (1, "nested"), (5, "inner")]
    assert nodes["/etc/agent-hub/nested"].kind == "directory"
    assert nodes["/etc/agent-hub/nested/inner"].kind == "directory"
    assert nodes["/etc/agent-hub/secrets.env"].sha256 == sha256(fs.raw)
    assert retained == {}


@pytest.mark.parametrize(
    ("race", "reason"),
    [
        ("open", "configuration_directory_changed|root_ancestor_replaced"),
        ("ancestor", "root_ancestor_replaced"),
    ],
)
def test_scanner_rejects_directory_rebinding(
    monkeypatch: pytest.MonkeyPatch, race: str, reason: str
) -> None:
    with pytest.raises(QualificationUnavailable, match=reason):
        scan(monkeypatch, SyntheticPosix(nested=True, directory_race=race))


@pytest.mark.parametrize(
    "race", ["anchor_entry", "ancestor_entry", "ancestor_name_entry"]
)
def test_scanner_rejects_writable_ancestors_before_entering_a_subtree(
    monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    fs = SyntheticPosix(nested=True, directory_race=race)
    with pytest.raises(QualificationUnavailable, match="root_directory_identity"):
        scan(monkeypatch, fs)
    assert not fs.nested_visited  # The fault clears if the subtree's listing starts.


def test_scanner_rechecks_slash_binding_at_subtree_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(QualificationUnavailable, match="root_ancestor_replaced"):
        scan(monkeypatch, SyntheticPosix(nested=True, directory_race="anchor_exit"))


@pytest.mark.parametrize(
    "changes",
    [
        {"changed_listing": True},
        {"replaced_inode": True},
        {"uid": 10001},
        {"mode": 0o660},
        {"nlink": 2},
    ],
)
def test_real_scanner_branch_rejects_tree_open_inode_owner_mode_and_link_races(
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, Any],
) -> None:
    with pytest.raises(QualificationUnavailable):
        scan(monkeypatch, SyntheticPosix(**changes))


def test_control_directory_is_audited_not_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    before = snapshot()
    path = (q.CONTROL_DIRECTORY / "unknown-not-a-protocol-leaf.json").as_posix()
    after = add_file(before, path, b"{}", control=True)
    with pytest.raises(QualificationUnavailable):
        q.project_stable(after)
    with pytest.raises(QualificationUnavailable):
        q.assert_exact_delta(before, after, {})



def test_projection_reuses_exact_intents_and_revalidates_live_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_hub.qualification import replacement

    q = api()
    intent = replacement.make_intent("a" * 32, "control:current.json", None, b'{"fixture":1}')
    owner = (q.CONTROL_DIRECTORY / intent.name).as_posix()
    done = (q.CONTROL_DIRECTORY / intent.completion_name).as_posix()
    identity = (q.CONTROL_DIRECTORY / "identity.json").as_posix()
    frame = add_file(add_file(snapshot(), owner, intent.raw, control=True), done, intent.completion_raw, control=True)
    stock = q.project_stable(frame)
    calls: list[tuple[str, bytes]] = []
    parse = replacement.parse_intent

    def trace(name: str, raw: bytes) -> replacement.ReplacementIntent:
        calls.append((name, raw))
        return parse(name, raw)

    monkeypatch.setattr(replacement, "parse_intent", trace)
    with q.reuse_projection_intent_parsing():
        assert q.project_stable(frame) == stock
        reread = add_file(frame, owner, bytes(bytearray(intent.raw)), control=True)
        assert q.project_stable(reread) == stock
        assert calls == [(intent.name, intent.raw)]
        with pytest.raises(QualificationUnavailable, match="configuration_replacement_completion"):
            q.project_stable(add_file(frame, done, b"{}", control=True))
        with pytest.raises(QualificationUnavailable, match="configuration_control_identity"):
            q.project_stable(add_file(frame, identity, b'{"version":1}', control=True))
        bad = add_file(frame, owner, intent.raw + b" ", control=True)
        for _ in range(2):
            with pytest.raises(replacement.ReplacementRejected, match="replacement_intent_digest"):
                q.project_stable(bad)
        assert calls[1:] == [(intent.name, intent.raw + b" ")] * 2
    with q.reuse_projection_intent_parsing():
        assert q.project_stable(frame) == stock
    assert calls[-1] == (intent.name, intent.raw) and len(calls) == 4


def test_projection_cache_skips_oversize_and_evicts_at_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_hub.qualification import replacement

    q = api()
    parse = replacement.parse_intent
    count = 0

    def trace(name: str, raw: bytes) -> replacement.ReplacementIntent:
        nonlocal count
        count += 1
        return parse(name, raw)

    monkeypatch.setattr(replacement, "parse_intent", trace)
    big = replacement.make_intent("a" * 32, "control:current.json", None, b"x" * 16_384)
    first = replacement.make_intent("a" * 32, "control:current.json", None, b"first")
    with pytest.raises(RuntimeError, match="scope exit"), q.reuse_projection_intent_parsing():
        q._parse_projection_intent(big.name, big.raw)
        q._parse_projection_intent(big.name, big.raw)
        assert count == 2
        q._parse_projection_intent(first.name, first.raw)
        for index in range(2048):
            intent = replacement.make_intent("a" * 32, "control:current.json", None, str(index).encode())
            q._parse_projection_intent(intent.name, intent.raw)
        q._parse_projection_intent(first.name, first.raw)
        assert count == 2052
        raise RuntimeError("scope exit")
    q._parse_projection_intent(first.name, first.raw)
    q._parse_projection_intent(first.name, first.raw)
    assert count == 2054



@pytest.mark.parametrize("mode", ["--maintain", "--recover-only"])
def test_service_main_scopes_projection_cache_to_one_invocation(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from types import SimpleNamespace

    from agent_hub.qualification import service, store

    q = api()
    scopes = []

    class ScopeObserved(Exception):
        pass

    def observe_read(self: object, name: str, *, maximum: int) -> bytes:
        assert name == "secrets.env"
        parser = q._projection_intent_parser.get()
        assert parser is not None
        scopes.append(parser)
        raise ScopeObserved

    maintain = service.maintain

    async def observe_scope(*, recover_only: bool) -> str:
        assert recover_only is (mode == "--recover-only")
        with pytest.raises(ScopeObserved):
            await maintain(recover_only=recover_only)
        return "NOT_DUE"

    def run_without_socket(coroutine: Any) -> str:
        # The fake coroutine has no suspension point or external IO.
        try:
            coroutine.send(None)
        except StopIteration as done:
            assert isinstance(done.value, str)
            return done.value
        finally:
            coroutine.close()
        raise AssertionError("maintenance fixture unexpectedly suspended")

    # Exercise the real public maintain() used by both the CLI and recovery.
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: 100.0))
    monkeypatch.setattr(service, "harden_root_process", lambda: None)
    monkeypatch.setattr(store.RootNamespace, "read", observe_read)
    monkeypatch.setattr(service, "maintain", observe_scope)
    monkeypatch.setattr(asyncio, "run", run_without_socket)
    for _ in range(2):
        assert service.main([mode]) == 0
        assert q._projection_intent_parser.get() is None
    assert scopes[0] is not scopes[1]


def installed_layout(*, native_receipt: bool = False) -> Any:
    """Match RootProofRepository's real two-subtree layout, not a flat fake."""
    import json

    q = api()
    base = snapshot()
    code = b"# synthetic immutable issuer code\n"
    artifact = _canonical({"version": 1, "synthetic": "artifact"})
    artifact_sha = sha256(artifact)
    request = _canonical({"artifacts": {artifact_sha: "synthetic-original-artifact"}})
    policy = json.loads(installation(q.project_stable(base)))
    policy["issuer_code"] = {"issuer.py": sha256(code)}
    policy["provenance_files"] = {"issuer-request.json": sha256(request)}
    receipt_blobs: dict[str, bytes] = {}
    if native_receipt:
        native = {}
        for field in ("native_source_proof", "native_metadata", "native_collection"):
            body = _canonical({"synthetic": field})
            receipt_blobs[sha256(body)] = body
            native[field] = {"path": field + ".json", "sha256": sha256(body)}
        receipt = _canonical(native)
        receipt_blobs[sha256(receipt)] = receipt
        policy["provenance_files"]["native-receipt.json"] = sha256(receipt)
    raw_policy = _canonical(policy)
    digest = sha256(raw_policy)
    out = add_file(
        base,
        "/etc/agent-hub/review-qualification-policy-" + digest + ".json",
        raw_policy,
    )
    out = add_file(
        out,
        "/etc/agent-hub/review-qualification-installation.json",
        _canonical({"version": 1, "policy_sha256": digest}),
    )
    control = dict(out.control)
    for directory in ("code", "proofs"):
        control[(q.CONTROL_DIRECTORY / directory).as_posix()] = q.ConfigurationNode(
            "directory", 0o750, 0, 10001, sha256(b"")
        )
    out = replace(out, control=control)
    out = add_file(
        out, (q.CONTROL_DIRECTORY / "code/issuer.py").as_posix(), code, control=True
    )
    out = add_file(
        out,
        (q.CONTROL_DIRECTORY / ("proofs/" + sha256(request) + ".blob")).as_posix(),
        request,
        control=True,
    )
    for pin, body in receipt_blobs.items():
        path = (q.CONTROL_DIRECTORY / "proofs" / (pin + ".blob")).as_posix()
        out = add_file(out, path, body, control=True)
    return add_file(
        out,
        (q.CONTROL_DIRECTORY / ("proofs/" + artifact_sha + ".blob")).as_posix(),
        artifact,
        control=True,
    )


def test_pinned_native_receipt_closes_only_its_three_artifact_references() -> None:
    q = api()
    before = installed_layout(native_receipt=True)
    expected = q.project_stable(snapshot())
    assert q.project_stable(before) == expected

    native = _canonical({"synthetic": "native_collection"})
    path = (q.CONTROL_DIRECTORY / "proofs" / (sha256(native) + ".blob")).as_posix()
    incomplete = replace(
        before,
        control={key: node for key, node in before.control.items() if key != path},
        managed_contents={key: body for key, body in before.managed_contents.items() if key != path},
    )
    with pytest.raises(QualificationUnavailable, match="configuration_proof_closure"):
        q.project_stable(incomplete)

    unknown = _canonical({"synthetic": "unreferenced"})
    path = (q.CONTROL_DIRECTORY / "proofs" / (sha256(unknown) + ".blob")).as_posix()
    with pytest.raises(QualificationUnavailable, match="configuration_proof_closure"):
        q.project_stable(add_file(before, path, unknown, control=True))


def test_actual_rootproof_repository_code_and_proofs_layout_has_closed_inventory() -> (
    None
):
    q = api()
    before = installed_layout()
    assert q.project_stable(before) == q.project_stable(snapshot())
    q.assert_exact_delta(before, before, {})


@pytest.mark.parametrize(
    "fault",
    [
        "missing-code",
        "code-drift",
        "missing-artifact",
        "extra-proof",
        "extra-code",
        "foreign-subtree",
    ],
)
def test_installed_code_provenance_and_artifact_closure_never_ignored(
    fault: str,
) -> None:
    q = api()
    s = installed_layout()
    files = dict(s.control)
    raw = dict(s.managed_contents)
    code_path = (q.CONTROL_DIRECTORY / "code/issuer.py").as_posix()
    if fault == "missing-code":
        files.pop(code_path)
        raw.pop(code_path)
    elif fault == "code-drift":
        files[code_path] = replace(files[code_path], sha256="f" * 64)
        raw.pop(code_path)
    elif fault == "missing-artifact":
        candidates = [
            p for p, b in raw.items() if "/proofs/" in p and b.find(b'"synthetic"') >= 0
        ]
        assert len(candidates) == 1
        files.pop(candidates[0])
        raw.pop(candidates[0])
    elif fault in {"extra-proof", "extra-code"}:
        leaf = (
            ("proofs/" + sha256(b"orphan") + ".blob")
            if fault == "extra-proof"
            else "code/orphan.py"
        )
        key = (q.CONTROL_DIRECTORY / leaf).as_posix()
        files[key] = node(b"orphan")
        raw[key] = b"orphan"
    else:
        files[(q.CONTROL_DIRECTORY / "anything-else").as_posix()] = q.ConfigurationNode(
            "directory", 0o750, 0, 10001, sha256(b"")
        )
    with pytest.raises(QualificationUnavailable):
        q.project_stable(replace(s, control=files, managed_contents=raw))


def test_publisher_cannot_mutate_repository_with_explicit_delta() -> None:
    q = api()
    before = installed_layout()
    key = (q.CONTROL_DIRECTORY / "code/issuer.py").as_posix()
    after = add_file(before, key, b"changed code", control=True)
    with pytest.raises(QualificationUnavailable):
        q.assert_exact_delta(
            before,
            after,
            {key: (before.control[key].digest, after.control[key].digest)},
        )


def bootstrap_layout() -> Any:
    import json

    q = api()
    s = installed_layout()
    anchor = json.loads(
        s.managed_contents["/etc/agent-hub/review-qualification-installation.json"]
    )
    artifact = _canonical({"synthetic": "new actual observation"})
    digest = sha256(artifact)
    result = _canonical(
        {
            "version": 1,
            "request_sha256": "d" * 64,
            "policy_sha256": anchor["policy_sha256"],
            "epoch": 1,
            "issued_request": {"artifacts": {digest: "new-root-observation"}},
            "observation": {},
            "records": {"provider_record": {}, "native_record": {}, "evidence": {}},
            "receipt": {},
        }
    )
    head = _canonical(
        {
            "version": 1,
            "request_sha256": "d" * 64,
            "policy_sha256": anchor["policy_sha256"],
            "epoch": 1,
            "phase": "COMMITTED",
            "issued_at": "2026-11-15T00:00:00+00:00",
            "valid_until": "2026-11-15T01:00:00+00:00",
            "result_sha256": sha256(result),
        }
    )
    s = add_file(
        s,
        (q.CONTROL_DIRECTORY / ("proofs/" + digest + ".blob")).as_posix(),
        artifact,
        control=True,
    )
    s = add_file(
        s, (q.CONTROL_DIRECTORY / "installation.json").as_posix(), head, control=True
    )
    return add_file(
        s,
        (q.CONTROL_DIRECTORY / "installation-result.json").as_posix(),
        result,
        control=True,
    )


def test_exact_committed_bootstrap_heads_reference_the_new_root_artifact_closure() -> (
    None
):
    q = api()
    assert q.project_stable(bootstrap_layout()) == q.project_stable(snapshot())


@pytest.mark.parametrize(
    "fault",
    ["unknown-field", "not-committed", "result-sha", "epoch", "missing-root-artifact"],
)
def test_bootstrap_heads_are_closed_schema_and_digest_bound(fault: str) -> None:
    import json

    q = api()
    s = bootstrap_layout()
    key = (q.CONTROL_DIRECTORY / "installation.json").as_posix()
    head = json.loads(s.managed_contents[key])
    if fault == "unknown-field":
        head["new_authority"] = True
    elif fault == "not-committed":
        head["phase"] = "CLAIMED"
        head["result_sha256"] = None
    elif fault == "result-sha":
        head["result_sha256"] = "f" * 64
    elif fault == "epoch":
        head["epoch"] = 2
    else:
        proof = next(
            p
            for p, b in s.managed_contents.items()
            if b.find(b'"new actual observation"') >= 0
        )
        files = dict(s.control)
        contents = dict(s.managed_contents)
        files.pop(proof)
        contents.pop(proof)
        s = replace(s, control=files, managed_contents=contents)
    s = add_file(s, key, _canonical(head), control=True)
    with pytest.raises(QualificationUnavailable):
        q.project_stable(s)


@pytest.mark.parametrize("states", [("not-found", "not-found"), ("loaded", "loaded")])
def test_qualification_units_have_real_command_absence_or_complete_effective_content(
    monkeypatch: pytest.MonkeyPatch,
    states: tuple[str, str],
) -> None:
    q = api()
    assert hasattr(q, "QUALIFICATION_UNIT_NAMES") and hasattr(q, "_unit_inventory")
    calls: list[list[str]] = []
    bodies = {
        name: (
            "# /usr/lib/systemd/system/" + name + ".d/vendor.conf\nEnvironment=SAFE=1\n"
        ).encode()
        for name in q.UNIT_NAMES
    }

    def systemctl(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        assert argv[0] == "/usr/bin/systemctl" and kwargs["timeout"] == 5
        if argv[1] == "show":
            return SimpleNamespace(
                stdout=(
                    states[q.QUALIFICATION_UNIT_NAMES.index(argv[2])] + "\n"
                ).encode()
            )
        assert argv[1] == "cat"
        return SimpleNamespace(stdout=bodies[argv[2]])

    monkeypatch.setattr(q.subprocess, "run", systemctl)
    units = q._unit_inventory()
    assert len(units) == 10
    for name in q.QUALIFICATION_UNIT_NAMES:
        actual = units["unit:" + name]
        assert actual.kind == ("unit_absent" if states[0] == "not-found" else "unit")
        assert actual.sha256 == sha256(
            b"not-found\n" if states[0] == "not-found" else bodies[name]
        )
    assert len([c for c in calls if c[1] == "show"]) == 2
    assert len([c for c in calls if c[1] == "cat"]) == (
        8 if states[0] == "not-found" else 10
    )


@pytest.mark.parametrize("states", [("not-found", "loaded"), ("masked", "masked")])
def test_qualification_units_half_install_or_unknown_manager_state_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    states: tuple[str, str],
) -> None:
    q = api()
    assert hasattr(q, "QUALIFICATION_UNIT_NAMES") and hasattr(q, "_unit_inventory")

    def systemctl(argv: list[str], **kwargs: Any) -> Any:
        state = (
            states[q.QUALIFICATION_UNIT_NAMES.index(argv[2])]
            if argv[1] == "show"
            else "synthetic base unit"
        )
        return SimpleNamespace(stdout=(state + "\n").encode())

    monkeypatch.setattr(q.subprocess, "run", systemctl)
    with pytest.raises(QualificationUnavailable):
        q._unit_inventory()


def test_effective_units_are_observed_concurrently_without_changing_hashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import Barrier, BrokenBarrierError

    q = api()
    first = frozenset(q.UNIT_NAMES[:2])
    together = Barrier(len(first))
    bodies = {name: (f"# effective {name}\n[Unit]\n").encode() for name in q.UNIT_NAMES}

    def systemctl(argv: list[str], **_kwargs: Any) -> Any:
        _, action, name, *_ = argv
        if action == "show":
            return SimpleNamespace(stdout=b"loaded\n")
        assert action == "cat"
        if name in first:
            try:
                together.wait(timeout=2)
            except BrokenBarrierError:
                pytest.fail("independent unit reads still execute serially")
        return SimpleNamespace(stdout=bodies[name])

    monkeypatch.setattr(q.subprocess, "run", systemctl)
    units = q._unit_inventory()
    assert list(units) == ["unit:" + name for name in q.UNIT_NAMES]
    assert {name: node.sha256 for name, node in units.items()} == {
        "unit:" + name: sha256(body) for name, body in bodies.items()
    }
    altered = q.UNIT_NAMES[-1]
    bodies[altered] = b"# changed unit"
    assert q._unit_inventory()["unit:" + altered].sha256 == sha256(bodies[altered])


def test_one_unreadable_unit_still_rejects_the_whole_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()

    def systemctl(argv: list[str], **_kwargs: Any) -> Any:
        if argv[1] == "show":
            return SimpleNamespace(stdout=b"loaded\n")
        if argv[2] == "agent-hub-api.service":
            raise q.subprocess.TimeoutExpired(argv, 5)
        return SimpleNamespace(stdout=b"[Service]\n")

    monkeypatch.setattr(q.subprocess, "run", systemctl)
    with pytest.raises(QualificationUnavailable, match="configuration_unit_unavailable"):
        q._unit_inventory()


def test_committed_installation_cannot_claim_qualification_units_still_absent() -> None:
    q = api()
    assert hasattr(q, "QUALIFICATION_UNIT_NAMES")
    s = bootstrap_layout()
    units = dict(s.units)
    for name in q.QUALIFICATION_UNIT_NAMES:
        units["unit:" + name] = q.ConfigurationNode(
            "unit_absent", 0, 0, 0, sha256(b"not-found\n")
        )
    with pytest.raises(QualificationUnavailable):
        q.project_stable(replace(s, units=units))


@pytest.mark.parametrize("phase", ["RESULT_SAVED", "COMMITTED"])
def test_large_installation_result_uses_its_closed_reader_through_projection(
    phase: str,
) -> None:
    import json

    q = api()
    s = bootstrap_layout()
    result_path = (q.CONTROL_DIRECTORY / "installation-result.json").as_posix()
    head_path = (q.CONTROL_DIRECTORY / "installation.json").as_posix()
    result = json.loads(s.managed_contents[result_path])
    result["observation"]["synthetic_full_inventory"] = "x" * (140 * 1024)
    raw = _canonical(result)
    assert 131_072 < len(raw) < 2_000_000
    head = json.loads(s.managed_contents[head_path])
    head.update(phase=phase, result_sha256=sha256(raw))
    s = add_file(
        add_file(s, result_path, raw, control=True),
        head_path,
        _canonical(head),
        control=True,
    )
    # The old dedicated reader already accepted this; only its later generic
    # control projection incorrectly imposed the unrelated 128 KiB header cap.
    if phase == "COMMITTED":
        q._installation_result(s, head["policy_sha256"])
        assert q.project_stable(s) == q.project_stable(snapshot())
    else:
        assert hasattr(q, "parse_installation_result"), (
            "missing shared bounded result reader"
        )
        assert q.parse_installation_result(raw) == result
        with pytest.raises(
            QualificationUnavailable, match="configuration_installation_incomplete"
        ):
            q.project_stable(s)


def test_only_installation_result_gets_special_limit_and_keeps_closed_schema() -> None:
    q = api()
    import json

    assert hasattr(q, "parse_installation_result") and hasattr(
        q, "MAX_INSTALLATION_RESULT_BYTES"
    )
    assert q.MAX_INSTALLATION_RESULT_BYTES == 2_000_000
    s = bootstrap_layout()
    path = (q.CONTROL_DIRECTORY / "installation-result.json").as_posix()
    result = json.loads(s.managed_contents[path])
    with pytest.raises(QualificationUnavailable):
        q.parse_installation_result(
            _canonical({**result, "unreviewed_extra_field": True})
        )
    result["observation"]["synthetic_full_inventory"] = (
        "x" * q.MAX_INSTALLATION_RESULT_BYTES
    )
    with pytest.raises(QualificationUnavailable, match="invalid_document_size"):
        q.parse_installation_result(_canonical(result))
    control_head = (q.CONTROL_DIRECTORY / "transaction.json").as_posix()
    s = add_file(
        s,
        control_head,
        _canonical({"version": 1, "padding": "x" * (140 * 1024)}),
        control=True,
    )
    with pytest.raises(QualificationUnavailable, match="invalid_document_size"):
        q.project_stable(s)
