"""Orchestration fault tests: local disk boundary, not a Root/PG proof."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol, cast

import pytest

from agent_hub.qualification.issuance import Claim
from agent_hub.qualification.maintenance import IdentityFrame, MaintenanceService
from agent_hub.qualification.store import InstallationPolicy

from .test_issuance import Disk
from .test_lifecycle import evidence, identity, manifest, wire


class IssuerFixture(Protocol):
    calls: int
    issue: Callable[[Claim, dict[str, object]], dict[str, object]]


class ReplaceHook(Protocol):
    replace_current: Callable[[bytes, bytes], None]


def setup(tmp_path: Path) -> tuple[MaintenanceService, Disk, list[str], IssuerFixture]:
    from agent_hub.qualification.lifecycle import Identity
    from agent_hub.qualification.maintenance import MaintenanceService
    io = Disk(tmp_path)
    now = datetime.now(UTC)
    old = evidence(now - timedelta(seconds=1))
    initial = manifest(old)
    initial['issued_at'] = (now-timedelta(hours=1)).isoformat()
    io.current_raw = wire(initial)
    io.evidence_files = {__import__('hashlib').sha256(old).hexdigest(): old}
    events: list[str] = []
    # This focused fixture implements only the policy fields read by maintenance.
    policy = cast(InstallationPolicy, SimpleNamespace(max_lifetime_seconds=21600, observation_max_age_seconds=30,
                             renew_before_seconds=600, identity=Identity(**identity())))
    @asynccontextmanager
    async def frame() -> AsyncIterator[IdentityFrame]:
        events.append('SH-enter')
        try:
            yield SimpleNamespace(epoch=7, policy_sha256='a'*64)
        finally:
            events.append('SH-exit')
    class Collector:
        async def collect(self, held: IdentityFrame) -> dict[str, object]:
            assert events[-1] != 'SH-exit'
            events.append('collect')
            return {'local_fixture': True}
    class Issuer:
        calls = 0
        def issue(self, claim: Claim, observation: dict[str, object]) -> dict[str, object]:
            assert json.loads(cast(bytes, io.head))['phase'] == 'CLAIMED'
            assert events[-1] == 'collect'
            events.append('issuer')
            self.calls += 1
            record = json.loads(old)
            record['valid_until'] = claim.valid_until.isoformat()
            return {'status': 'EVIDENCE_RENDERED_NOT_INSTALLED', 'blockers': [], 'records': {'evidence': record}}
    issuer = Issuer()
    return MaintenanceService(io, policy, 'a'*64, frame, Collector(), issuer), io, events, cast(IssuerFixture, issuer)


@pytest.mark.asyncio
async def test_claim_issuer_cas_readback_all_inside_shared_frame(tmp_path: Path) -> None:
    service, io, events, issuer = setup(tmp_path)
    original = io.replace_current
    def replace(old: bytes, new: bytes) -> None:
        assert events[-1] == 'issuer'
        original(old, new)
    cast(ReplaceHook, io).replace_current = replace
    assert await service.run() == 'COMMITTED'
    assert issuer.calls == 1
    assert events == ['SH-enter', 'collect', 'issuer', 'SH-exit']
    assert json.loads(cast(bytes, io.head))['phase'] == 'COMPLETED'
    saved_phases = {json.loads(path.read_bytes())["phase"] for path in tmp_path.glob("audit-*")}
    assert saved_phases == {"CLAIMED", "PREPARED", "COMPLETED"}


@pytest.mark.asyncio
async def test_fresh_publication_preserves_the_exact_result_read_back_at_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_hub.qualification.lifecycle import QualificationUnavailable

    service, io, _events, issuer = setup(tmp_path)
    before = io.current()
    original_read = io.read_result
    saved_reads = 0

    def read(operation_id: str) -> bytes | None:
        nonlocal saved_reads
        raw = original_read(operation_id)
        if raw is None:
            return None
        saved_reads += 1
        if saved_reads == 1:
            return raw
        altered = json.loads(raw)
        altered["result"]["diagnostic"] = "same evidence in a different envelope"
        return wire(altered)

    monkeypatch.setattr(io, "read_result", read)
    with pytest.raises(QualificationUnavailable, match="maintenance_unrecorded_result_changed"):
        await service.run()
    assert io.current() == before and io.journal() is None and issuer.calls == 1
    assert json.loads(cast(bytes, io.head))["phase"] == "CLAIMED"


@pytest.mark.asyncio
async def test_issuer_exception_is_unknown_and_never_reissued(tmp_path: Path) -> None:
    from agent_hub.qualification.lifecycle import QualificationUnavailable
    service, io, _events, issuer = setup(tmp_path)
    def crash(*args: object) -> dict[str, object]:
        issuer.calls += 1
        raise ValueError('credential/source/message body MUST NOT escape')
    issuer.issue = crash
    with pytest.raises(QualificationUnavailable, match='maintenance_unknown'):
        await service.run()
    assert await service.run() == 'HELD_UNKNOWN'
    assert issuer.calls == 1
    assert json.loads(cast(bytes, io.head))['phase'] == 'HELD_UNKNOWN'


@pytest.mark.asyncio
async def test_crash_after_pointer_recovers_same_operation_without_issuer(tmp_path: Path) -> None:
    from agent_hub.qualification.lifecycle import QualificationUnavailable
    service, io, _events, issuer = setup(tmp_path)
    io.fail_after_pointer = True
    with pytest.raises(QualificationUnavailable):
        await service.run()
    operation = json.loads(cast(bytes, io.head))['claim']['operation_id']
    io.fail_after_pointer = False
    assert await service.run() == 'COMPLETED_NO_REISSUE'
    assert issuer.calls == 1
    assert json.loads(cast(bytes, io.head))['claim']['operation_id'] == operation


@pytest.mark.asyncio
@pytest.mark.parametrize("save_seconds", [29, 31])
async def test_slow_result_save_does_not_extend_publication_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_seconds: int,
) -> None:
    from agent_hub.qualification import issuance, maintenance

    service, io, _events, issuer = setup(tmp_path)
    saved_at = datetime.now(UTC)
    original = io.save_result
    before = io.current_raw

    def write(operation_id: str, raw: bytes) -> None:
        nonlocal saved_at
        original(operation_id, raw)
        saved_at += timedelta(seconds=save_seconds)

    monkeypatch.setattr(maintenance, "datetime", SimpleNamespace(now=lambda _tz: saved_at))
    monkeypatch.setattr(issuance, "datetime", SimpleNamespace(now=lambda _tz: saved_at))
    monkeypatch.setattr(io, "save_result", write)
    if save_seconds < 30:
        assert await service.run() == "COMMITTED"
        assert io.current_raw != before
    else:
        assert await service.run() == "ABORTED_STALE_NO_REISSUE"
        assert io.current_raw == before and io.journal() is None
        assert json.loads(cast(bytes, io.head))["phase"] == "ABORTED"
        assert await service.run(recover_only=True) == "ABORTED"
        assert io.current_raw == before and io.journal() is None
    assert issuer.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reconcile_seconds", "prepare_delay", "outcome"),
    [(3, 0, "COMMITTED"), (8, 0, "ABORTED_STALE_NO_REISSUE"),
     (3, 8, "ABORTED_STALE_NO_REISSUE"), (3, 0, "CHANGED_RESULT"),
     (3, 8, "CHANGED_RESULT"), (8, 0, "ABORT_CRASH"), (8, 0, "AUDIT_CRASH")],
)
async def test_pending_result_recovery_prepares_original_only_while_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    reconcile_seconds: int, prepare_delay: int, outcome: str,
) -> None:
    from agent_hub.qualification import issuance, maintenance
    from agent_hub.qualification.issuance import IssuanceLedger
    from agent_hub.qualification.lifecycle import QualificationUnavailable, parse_manifest

    service, io, events, issuer = setup(tmp_path)
    before = io.current()
    issued_at = datetime.now(UTC)
    claim = IssuanceLedger(io, max_lifetime_seconds=21600).begin(
        expected_manifest=before, policy_sha256="a" * 64, epoch=7, issued_at=issued_at,
        valid_until=issued_at + timedelta(seconds=21600),
    )
    record = json.loads(io.evidence(parse_manifest(before).evidence_sha256))
    record["valid_until"] = claim.valid_until.isoformat()
    raw = wire({"version": 1, "operation_id": claim.operation_id,
                "claim_sha256": claim.claim_sha256,
                "result": {"status": "EVIDENCE_RENDERED_NOT_INSTALLED", "blockers": [],
                           "records": {"evidence": record}}})
    # The original worker fsynced the result and died before writing RESULT_SAVED.
    io.save_result(claim.operation_id, raw)
    now = issued_at + timedelta(seconds=23)
    write = io.write_issuance
    phases: list[str] = []

    def slow_write(raw_head: bytes) -> None:
        nonlocal now
        phase = json.loads(raw_head)["phase"]
        if phase == "ABORTED" and outcome == "AUDIT_CRASH" and not phases:
            (io.path / "audit-abort-before-replacement").write_bytes(raw_head)
            phases.append("ABORT_AUDIT")
            raise RuntimeError("worker stopped before replacing the head")
        write(raw_head)
        phases.append(phase)
        if phase == "RESULT_SAVED" and not prepare_delay:
            now += timedelta(seconds=15)
        if phase == "ABORTED" and outcome == "ABORT_CRASH":
            raise RuntimeError("worker stopped after the stale head was made durable")

    frame = service.frame

    @asynccontextmanager
    async def reconciled_frame() -> AsyncIterator[IdentityFrame]:
        nonlocal now
        async with frame() as held:
            assert held.epoch == claim.epoch and events[-1] == "SH-enter"
            events.append("reconcile")
            now += timedelta(seconds=reconcile_seconds)
            yield held

    service.frame = reconciled_frame
    monkeypatch.setattr(io, "write_issuance", slow_write)
    monkeypatch.setattr(maintenance, "datetime", SimpleNamespace(now=lambda _tz: now))
    monkeypatch.setattr(issuance, "datetime", SimpleNamespace(
        now=lambda _tz: now + timedelta(seconds=prepare_delay),
    ))
    if outcome == "CHANGED_RESULT":
        altered = json.loads(raw)
        altered["result"]["diagnostic"] = "a different envelope with the same evidence"
        reads = iter([raw] * (2 if prepare_delay else 1) + [wire(altered)])
        monkeypatch.setattr(io, "read_result", lambda _op: next(reads))
        with pytest.raises(QualificationUnavailable, match="issuance_result_digest"):
            await service.run(recover_only=True)
        assert io.current() == before and io.journal() is None and issuer.calls == 0 and not phases
        return
    if outcome in {"ABORT_CRASH", "AUDIT_CRASH"}:
        with pytest.raises(RuntimeError, match="worker stopped"):
            await service.run(recover_only=True)
        now = issued_at + timedelta(seconds=26)
        service.frame = frame
        if outcome == "AUDIT_CRASH":
            assert json.loads(cast(bytes, io.head))["phase"] == "CLAIMED"
            assert await service.run(recover_only=True) == "ABORTED_STALE_NO_REISSUE"
            assert phases == ["ABORT_AUDIT", "ABORTED"]
        else:
            assert await service.run(recover_only=True) == "ABORTED"
            assert phases == ["ABORTED"]
        assert io.current() == before and io.journal() is None
        assert issuer.calls == 0 and io.read_result(claim.operation_id) == raw
        return
    assert await service.run(recover_only=True) == outcome
    assert events == ["SH-enter", "reconcile", "SH-exit"] and issuer.calls == 0
    assert io.read_result(claim.operation_id) == raw
    if outcome == "COMMITTED":
        assert phases == ["PREPARED", "COMPLETED"]
        current = parse_manifest(io.current())
        assert current.generation == parse_manifest(before).generation + 1
        assert current.issued_at == claim.issued_at and current.valid_until == claim.valid_until
        assert json.loads(cast(bytes, io.head))["phase"] == "COMPLETED"
    else:
        assert phases == ["ABORTED"]
        assert io.current() == before and io.journal() is None
        assert json.loads(cast(bytes, io.head))["reason"] == "result_stale"


@pytest.mark.asyncio
async def test_unknown_never_even_collects_or_changes_pointer(tmp_path: Path) -> None:
    service, io, events, issuer = setup(tmp_path)
    from agent_hub.qualification.issuance import IssuanceLedger
    now = datetime.now(UTC)
    IssuanceLedger(io, max_lifetime_seconds=21600).begin(expected_manifest=io.current_raw,
        policy_sha256='a'*64, epoch=7, issued_at=now, valid_until=now+timedelta(hours=6))
    before = io.current_raw
    assert await service.run() == 'HELD_UNKNOWN'
    assert events == ['SH-enter', 'SH-exit'] and issuer.calls == 0
    assert io.current_raw == before
