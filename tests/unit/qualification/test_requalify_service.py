"""Service wiring boundaries only; no Linux/PG/Root or issued authority."""
from __future__ import annotations

import importlib
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from typing import Self, cast

import pytest

from agent_hub.qualification import issuance
from agent_hub.qualification.issuance import IssuanceLedger
from agent_hub.qualification.lifecycle import (
    PublicationPlan,
    QualificationUnavailable,
    _canonical,
    _object,
    parse_manifest,
    sha256,
)
from agent_hub.qualification.postgres_ex import RootPostgresEX
from agent_hub.qualification.publication import JournaledPublisher, RootPublicationIO
from agent_hub.qualification.store import (
    InstallationPolicy,
    RootFileStore,
    RootNamespace,
)

from .test_requalification import fixture


def api() -> ModuleType:
    try:
        return importlib.import_module("agent_hub.qualification.requalify_service")
    except ModuleNotFoundError:
        pytest.fail("actual requalification service entry missing")


def test_cold_precheck_import_defers_dependencies_for_new_qualification() -> None:
    subprocess.run(
        [sys.executable, "-c", """
import sys
from agent_hub.qualification import bootstrap, requalify_service, service
assert callable(requalify_service.requalify)
assert callable(bootstrap.install_qualification) and callable(service.maintain)
assert "agent_hub.qualification.requalification" not in sys.modules
assert "agent_hub.runtime.review_assembly" not in sys.modules
"""],
        check=True,
        timeout=45,
    )


@pytest.mark.asyncio
async def test_public_entry_passes_exact_context_once_and_preserves_recover_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    calls: list[object] = []

    class IO:
        async def __aenter__(self) -> Self:
            calls.append("issuer-enter")
            return self

        async def __aexit__(self, *exc: object) -> None:
            calls.append("issuer-exit")

    async def held(io: object, **kwargs: object) -> str:
        assert type(io) is IO
        calls.append(kwargs)
        return "NOT_REQUIRED"

    monkeypatch.setattr(q, "RootPublicationIO", IO)
    monkeypatch.setattr(q, "requalify_held", held)
    result = await q.requalify(database="fixture", application_role="app", owner_role="owner",
                              unix_socket="/run/postgresql", port=5433, recover_only=True, deadline=90.0)
    assert result == "NOT_REQUIRED"
    assert calls == ["issuer-enter", {"database": "fixture", "application_role": "app",
                     "owner_role": "owner", "unix_socket": "/run/postgresql", "port": 5433,
                     "recover_only": True, "deadline": 90.0}, "issuer-exit"]


class MemoryIO:
    """Only local state ordering; not filesystem ownership or a PG lock proof."""

    def __init__(self, current: bytes, evidence: bytes) -> None:
        self.current_raw = current
        self.head: bytes | None = None
        self.issuance_audit: list[bytes] = []
        self.journal_raw: bytes | None = None
        self.results: dict[str, bytes] = {}
        self.evidence_rows = {sha256(evidence): evidence}

    async def recover_replacements(self, frame: object) -> None:
        pass

    def _require_issuer(self) -> None:
        pass  # OS fence is a declared unit boundary, never a Root proof.

    def mark_cleanup_unknown(self) -> None:
        pass  # Negative-only OS writer is independently tested by its owner.

    def current(self) -> bytes:
        return self.current_raw

    def issuance(self) -> bytes | None:
        return self.head

    def write_issuance(self, raw: bytes) -> None:
        self.issuance_audit.append(raw)
        self.head = raw

    def has_issuance_audit(self, raw: bytes) -> bool:
        return raw in self.issuance_audit

    def save_result(self, operation_id: str, raw: bytes) -> None:
        assert operation_id not in self.results
        self.results[operation_id] = raw

    def read_result(self, operation_id: str) -> bytes | None:
        return self.results.get(operation_id)

    def journal(self) -> bytes | None:
        return self.journal_raw

    def write_journal(self, raw: bytes) -> None:
        self.journal_raw = raw

    def evidence(self, digest: str) -> bytes:
        return self.evidence_rows[digest]

    def publish_evidence(self, digest: str, raw: bytes) -> None:
        assert sha256(raw) == digest
        self.evidence_rows[digest] = raw

    def replace_current(self, expected: bytes, raw: bytes) -> None:
        assert self.current_raw == expected
        self.current_raw = raw


def model() -> tuple[InstallationPolicy, bytes, MemoryIO]:
    base, _, _, evidence, _ = fixture()
    now = datetime.now(UTC) - timedelta(minutes=1)
    current = _canonical({"version": 1, "generation": 1, "previous_sha256": None,
        "policy_sha256": "a" * 64, "state": "ACTIVE", "evidence_sha256": sha256(evidence),
        "issued_at": now.isoformat(), "valid_until": (now + timedelta(hours=6)).isoformat(),
        "identity": asdict(base.identity)})
    return base, evidence, MemoryIO(current, evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [None, "control_epoch", "claim_epoch", "protected_ids", "malformed_context"])
async def test_active_prepared_renewal_requires_matching_identity_before_maintenance_recovery(
    monkeypatch: pytest.MonkeyPatch, problem: str | None,
) -> None:
    from .test_requalify_order import Crash, World

    world = World(api(), monkeypatch)
    world.control.update(state="ACTIVE", epoch=6)
    if problem == "control_epoch":
        world.control["epoch"] = 7
    if problem == "protected_ids":
        world.control["protected_secret_ids"] = []

    io = world.io
    expected = io.current()
    previous = parse_manifest(expected)
    ledger = IssuanceLedger(io, max_lifetime_seconds=world.base.max_lifetime_seconds)
    step = timedelta(seconds=1)
    claim = ledger.begin(
        expected_manifest=expected, policy_sha256=previous.policy_sha256,
        epoch=5 if problem == "claim_epoch" else 6,
        issued_at=previous.issued_at + step, valid_until=previous.valid_until + step,
    )
    evidence = {**_object(world.old_evidence, 131072), "valid_until": claim.valid_until.isoformat()}
    raw_evidence = _canonical(evidence)
    result: dict[str, object] = {
        "status": "EVIDENCE_RENDERED_NOT_INSTALLED", "blockers": [], "records": {"evidence": evidence},
    }
    if problem == "malformed_context":
        result["requalification_context"] = None
    ledger.save_result(claim, result)
    following = _canonical({
        **_object(expected, 16384), "generation": previous.generation + 1,
        "previous_sha256": sha256(expected), "evidence_sha256": sha256(raw_evidence),
        "issued_at": claim.issued_at.isoformat(), "valid_until": claim.valid_until.isoformat(),
    })
    plan = PublicationPlan(expected, sha256(expected), following, raw_evidence)
    ledger.prepare_publish(plan)
    publisher = JournaledPublisher(io)
    original_cas = io.replace_current

    def crash_after_cas(old: bytes, new: bytes) -> None:
        original_cas(old, new)
        raise Crash("after renewal CAS")

    with monkeypatch.context() as crash:
        crash.setattr(io, "replace_current", crash_after_cas)
        with pytest.raises(Crash, match="after renewal CAS"):
            publisher.commit(plan, operation_id=claim.operation_id)
    head, journal = io.issuance(), io.journal()
    assert head is not None and journal is not None
    assert _object(head, 65536)["phase"] == _object(journal, 131072)["phase"] == "PREPARED"

    def forbid_cas(old: bytes, new: bytes) -> None:
        pytest.fail("renewal recovery must not replay current CAS")

    monkeypatch.setattr(io, "replace_current", forbid_cas)
    if problem is None:
        assert await world.run(recover_only=True) == "NOT_REQUIRED"
        assert (io.issuance(), io.journal()) == (head, journal)
        assert publisher.recover() == "RECOVERED_COMMITTED"
        assert ledger.recover() == "COMPLETED_NO_REISSUE"
        assert ledger._head()[1] == claim and ledger.load_result() == result
    else:
        reason = "requalification_pending_context" if problem == "malformed_context" else "requalification_active_identity_changed"
        with pytest.raises(QualificationUnavailable, match=reason):
            await world.run(recover_only=True)
        assert (io.issuance(), io.journal()) == (head, journal)
    assert io.current() == following and world.renders == [] and world.spawns == 0


@pytest.mark.asyncio
async def test_unknown_preissuer_claim_never_renders_or_creates_successor_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    base, _, io = model()

    negative = _canonical({'version': 1, 'epoch': 7, 'policy_sha256': 'a' * 64,
                           'state': 'REQUALIFICATION_REQUIRED'})

    class Store:
        control = SimpleNamespace(read=lambda *args, **kwargs: negative)

        def installation(self) -> tuple[InstallationPolicy, str]:
            return base, "a" * 64

    class Backend:
        def _snapshot(self) -> SimpleNamespace:
            return SimpleNamespace(state='REQUALIFICATION_REQUIRED')

    monkeypatch.setattr(q, 'RootIdentityBackend', Backend)

    pg = type("PG", (), {"live": {"control": {}}})()
    ledger = IssuanceLedger(io, max_lifetime_seconds=21600)
    now = datetime.now(UTC)
    claim = ledger.begin(expected_manifest=io.current(), policy_sha256="b" * 64, epoch=7,
                         issued_at=now, valid_until=now + timedelta(hours=6))

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("unknown must not issue")

    monkeypatch.setattr(q, "_render", forbidden)
    for _ in range(2):
        result = await q._transition(cast(RootPublicationIO, io), cast(RootFileStore, Store()),
                                     cast(RootPostgresEX, pg), recover_only=False)
        assert result == "HELD_UNKNOWN"
        assert ledger._head()[1] == claim
    assert ledger._head()[0]["phase"] == "HELD_UNKNOWN" and io.results == {}


@pytest.mark.asyncio
async def test_recover_only_without_operation_does_not_derive_or_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    base, _, io = model()

    negative = _canonical({'version': 1, 'epoch': 7, 'policy_sha256': 'a' * 64,
                           'state': 'REQUALIFICATION_REQUIRED'})

    class Store:
        control = SimpleNamespace(read=lambda *args, **kwargs: negative)

        def installation(self) -> tuple[InstallationPolicy, str]:
            return base, "a" * 64

    class Backend:
        def _snapshot(self) -> SimpleNamespace:
            return SimpleNamespace(state='REQUALIFICATION_REQUIRED')

    monkeypatch.setattr(q, 'RootIdentityBackend', Backend)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("recover only must not start")

    monkeypatch.setattr(q, "_derive", forbidden)
    pg = type("PG", (), {"live": {"control": {}}})()
    assert await q._transition(cast(RootPublicationIO, io), cast(RootFileStore, Store()),
                               cast(RootPostgresEX, pg), recover_only=True) == "NO_REQUALIFICATION_OPERATION"
    assert io.head is None and io.results == {}


@pytest.mark.asyncio
async def test_committed_prior_operation_is_settled_before_later_settings_requalification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unlike new test_requalify_order's target-FS-CAS crash, this leaves the
    # ORIGINAL context's REQUAL identity: PG committed, FS never became ACTIVE.
    # The old operation is settled readonly; only the later epoch gets a new op.
    from .test_requalify_order import Crash, World

    qualification = api()
    world = World(qualification, monkeypatch)
    now = datetime.now(UTC)
    clock = SimpleNamespace(now=lambda _tz: now)
    monkeypatch.setattr(qualification, "datetime", clock)
    monkeypatch.setattr(issuance, "datetime", clock)
    world.crash_after_commit = True
    with pytest.raises(Crash):
        await world.run()
    ledger = IssuanceLedger(world.io, max_lifetime_seconds=21600)
    head, previous = ledger._head()
    saved = world.io.read_result(previous.operation_id)
    assert saved is not None and head['phase'] == 'PREPARED'
    identity = _object(world.identity, 16384)
    assert identity['state'] == 'REQUALIFICATION_REQUIRED'
    assert identity['policy_sha256'] == parse_manifest(previous.expected_manifest).policy_sha256
    assert 'fs-active' not in world.events and world.events.count('pg-commit') == 1
    world.control = {**world.control, 'epoch': previous.epoch + 1, 'state': 'REQUALIFICATION_REQUIRED'}
    world.live['system_settings']['channel_entry'] = 'newly-saved-channel'
    now += timedelta(seconds=1)
    assert await world.run() == 'COMMITTED'
    following_head, following = ledger._head()
    assert following_head['phase'] == 'COMPLETED'
    assert following.operation_id != previous.operation_id and following.epoch == previous.epoch + 1
    assert world.io.read_result(previous.operation_id) == saved
    assert world.renders == [previous.operation_id, following.operation_id]
    assert world.spawns == 2 and world.events.count('pg-commit') == 2


def test_immutable_policy_repeat_or_conflict_never_uses_none_operation_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_hub.qualification import bootstrap
    writer = bootstrap._Writer(0, 1, None)
    raw = b'{"unit_policy_fixture":true}'
    monkeypatch.setattr(bootstrap._Writer, 'require', lambda self: None)
    monkeypatch.setattr(bootstrap, '_optional', lambda namespace, name: raw)
    namespace = cast(RootNamespace, object())
    writer.put(namespace, 'policy-fixture.json', raw)
    with pytest.raises(QualificationUnavailable, match='bootstrap_destination_exists'):
        writer.put(namespace, 'policy-fixture.json', b'{"different":true}')
    assert writer.operation_id is None and writer._engines == {}


@pytest.mark.asyncio
async def test_existing_identity_unknown_never_constructs_pg_or_reads_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    base, _, io = model()
    calls: list[str] = []

    class Backend:
        @asynccontextmanager
        async def exclusive(self) -> AsyncIterator[object]:
            calls.append('identity-enter')
            try:
                yield SimpleNamespace(state='HELD_UNKNOWN')
            finally:
                calls.append('identity-exit')

    class Store:
        def installation(self) -> tuple[InstallationPolicy, str]:
            return base, 'a' * 64

    def forbidden_constructor(*args: object, **kwargs: object) -> None:
        calls.append('pg-constructor')
        raise AssertionError('existing UNKNOWN must not construct PG')

    async def forbidden_read(*args: object, **kwargs: object) -> dict[str, object]:
        calls.append('control-read')
        raise AssertionError('existing UNKNOWN must not query control')

    def forbidden_marker() -> None:
        raise AssertionError('existing UNKNOWN marker must remain untouched')

    monkeypatch.setattr(q, 'RootIdentityBackend', Backend)
    monkeypatch.setattr(q, 'RootFileStore', Store)
    monkeypatch.setattr(q, 'RootPostgresEX', forbidden_constructor)
    monkeypatch.setattr(q, '_control_read', forbidden_read)
    monkeypatch.setattr(io, 'mark_cleanup_unknown', forbidden_marker)
    assert await q.requalify_held(io, database='fixture', application_role='app', owner_role='owner') == 'HELD_UNKNOWN'
    assert calls == ['identity-enter', 'identity-exit']
