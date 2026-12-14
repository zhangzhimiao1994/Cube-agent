"""Installed Root DB-policy transition; imported entry, no operational once/CLI.

Genesis remains immutable. Only a real issuer EX + identity EX + held PG EX may
derive policy and render. Saved records recover their same operation and times;
an uncertain claim never invokes the renderer again. Existing business H,
grants and usage are neither read nor modified.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from .barrier import BarrierSnapshot
from .bootstrap import _render_first_records, _require_current_release, _Writer
from .collector import dependency_roots, inventory, validate_inventories
from .configuration import (
    MAX_INSTALLATION_RESULT_BYTES,
    full_configuration_snapshot,
    parse_installation_result,
    project_stable,
)
from .issuance import Claim, IssuanceLedger, _decode
from .lifecycle import (
    PublicationPlan,
    QualificationUnavailable,
    _canonical,
    _need,
    _object,
    parse_manifest,
    sha256,
)
from .locking import RootIdentityBackend, _held
from .postgres_ex import RootPostgresEX, _groups
from .provenance import OriginalChainVerifier, RootProofRepository, VerifiedAncestry
from .publication import JournaledPublisher, RootPublicationIO
from .store import (
    MAX_POLICY_BYTES,
    InstallationPolicy,
    RootFileStore,
    parse_policy,
    validate_policy_derivation,
)

if TYPE_CHECKING:
    from .postgres_ex import RootPostgresFinalizer
    from .requalification import RequalificationPlan

_CONTEXT_FIELDS = {"schema", "expected_control", "old_policy_sha256", "new_policy_sha256",
                   "cleanup_identity", "negative_identity_base64"}
_CONTROL_FIELDS = {"epoch", "policy_sha256", "state", "tenant_id", "protected_secret_ids"}
_CLEANUP_FIELDS = {"schema", "root_pid", "process_group", "process_start_ticks",
                   "application_name", "backend_pid", "transaction_id"}


@dataclass(frozen=True, slots=True)
class PendingActivation:
    claim: Claim
    policy: InstallationPolicy
    context: dict[str, object]
    current: bytes
    evidence: bytes
    expected_active_control: dict[str, object]


def _identity_bytes(store: RootFileStore) -> bytes:
    return store.control.read('identity.json', maximum=16384)


def _negative_document(raw: bytes) -> dict[str, object]:
    value = _object(raw, 16384)
    _need(set(value) == {'version', 'epoch', 'policy_sha256', 'state'}
          and type(value['version']) is int and value['version'] == 1
          and type(value['epoch']) is int and 0 < value['epoch'] < 2**63,
          'requalification_identity_shape')
    _need(value['state'] in {'ACTIVE', 'REQUALIFICATION_REQUIRED', 'HELD_UNKNOWN'},
          'requalification_identity_state')
    return value


def _persist_requal(io: RootPublicationIO, store: RootFileStore) -> bytes:
    """Fixed negative-only preclaim CAS under the actual original two EX FDs."""
    before = _identity_bytes(store)
    value = _negative_document(before)
    if value['state'] == 'HELD_UNKNOWN':
        return before  # Never reopen sticky HOLD.
    base, _ = store.installation()
    digest = cast(str, value['policy_sha256'])
    pinned = parse_policy(store.evidence.read('review-qualification-policy-' + digest + '.json',
                          maximum=MAX_POLICY_BYTES, expected_sha256=digest))
    validate_policy_derivation(base, pinned)
    if value['state'] == 'ACTIVE':
        _need(store.effective_installation() == (pinned, digest), 'requalification_foreign_identity')
    after = before if value['state'] == 'REQUALIFICATION_REQUIRED' else _canonical(
        {**value, 'state': 'REQUALIFICATION_REQUIRED'})
    writer = _writer(io)
    writer.require()
    if after != before:
        writer.operation_id = sha256(b'qualification-requal-negative-v1\0' + before)
        writer.put(store.control, 'identity.json', after, replace=True)
    _confirm_negative_durable(store, after)
    writer.require()
    _need(_identity_bytes(store) == after, 'requalification_negative_readback')
    return after


def _confirm_negative_durable(store: RootFileStore, expected: bytes) -> None:
    """Confirm even a visible prior rename before permitting a writable spawn."""
    _need(_negative_document(expected)['state'] == 'REQUALIFICATION_REQUIRED',
          'requalification_negative_state')
    with store.control.held() as parent:
        with store.control.leaf('identity.json', maximum=16384) as fd:
            _need(_identity_bytes(store) == expected, 'requalification_negative_cas')
            os.fsync(fd)
        os.fsync(parent)
    _need(_identity_bytes(store) == expected, 'requalification_negative_readback')


def _context_negative(context: Mapping[str, object]) -> bytes:
    value = context.get('negative_identity_base64')
    _need(type(value) is str and 0 < len(value) <= 21848,
          'requalification_negative_binding')
    raw = base64.b64decode(cast(str, value), validate=True)
    _need(base64.b64encode(raw).decode() == value
          and _negative_document(raw)['state'] == 'REQUALIFICATION_REQUIRED',
          'requalification_negative_binding')
    return raw


def _target_identity(claim: Claim, state: str) -> bytes:
    _need(state in {'ACTIVE', 'REQUALIFICATION_REQUIRED'}, 'requalification_target_state')
    return _canonical({'version': 1, 'epoch': claim.epoch,
                       'policy_sha256': claim.policy_sha256, 'state': state})


def _native_finalizer(io: RootPublicationIO, pg: RootPostgresEX, pending: PendingActivation,
                      *, predecessor: RootPostgresEX | None, deadline: float) -> RootPostgresFinalizer:
    from .postgres_ex import RootPostgresFinalizer
    return RootPostgresFinalizer(database=pg.database, application_role=pg.application_role,
        owner_role=pg.owner_role, tenant_id=pending.policy.tenant_id,
        expected_active_control=pending.expected_active_control,
        saved_cleanup_identity=cast(Mapping[str, object], pending.context['cleanup_identity']),
        deadline=deadline, predecessor=predecessor, unix_socket=pg.unix_socket,
        port=pg.port, on_cleanup_unknown=io.mark_cleanup_unknown)


async def _control_read(pg: RootPostgresEX) -> dict[str, object]:
    """Bounded fixed read only. The subsequent EX transaction repeats all facts."""
    pg.require_control_reader()
    sql = (b"BEGIN READ ONLY; SET LOCAL statement_timeout='5000ms'; "
           b"SELECT json_build_object('epoch',epoch,'policy_sha256',policy_sha256,'state',state,"
           b"'tenant_id',tenant_id::text,'protected_secret_ids',ARRAY(SELECT s::text FROM "
           b"unnest(protected_secret_ids) s ORDER BY s::text)) FROM "
           b"agent_hub_qualification.control WHERE singleton; ROLLBACK;\n")
    argv = ['/usr/sbin/runuser', '-u', 'postgres', '--', '/usr/bin/psql', '-X', '-qAt', '-w',
            '-v', 'ON_ERROR_STOP=1', '--username', 'postgres', '--dbname', pg.database,
            '--port', str(pg.port)]
    if pg.unix_socket is not None:
        argv.extend(('--host', pg.unix_socket))
    process = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True, limit=131073,
        env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/var/lib/postgresql',
             'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'PGCONNECT_TIMEOUT': '3',
             'PGAPPNAME': 'agent-hub-qualification-precheck'})

    async def close() -> None:
        # Never confuse runuser's exit with the owned session being gone.
        def alive() -> bool:
            try:
                _groups.killpg(process.pid, 0)
                return True
            except ProcessLookupError:
                return False

        if alive():
            try:
                _groups.killpg(process.pid, 15)
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except TimeoutError:
            try:
                _groups.killpg(process.pid, 9)
            except ProcessLookupError:
                pass
            await asyncio.wait_for(process.wait(), timeout=2)
        for _ in range(40):
            if not alive():
                break
            await asyncio.sleep(0.05)
        if alive():
            try:
                _groups.killpg(process.pid, 9)
            except ProcessLookupError:
                pass
            for _ in range(40):
                if not alive():
                    break
                await asyncio.sleep(0.05)
        _need(not alive(), 'requalification_precheck_cleanup_unknown')

    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(sql)
        await asyncio.wait_for(process.stdin.drain(), timeout=2)
        process.stdin.close()
        raw = await asyncio.wait_for(process.stdout.read(131073), timeout=8)
        _need(await asyncio.wait_for(process.wait(), timeout=2) == 0,
              'requalification_precheck_failed')
        value = _object(raw.strip(), 131072)
        _need(set(value) == _CONTROL_FIELDS, 'requalification_control_shape')
        return value
    finally:
        task = asyncio.create_task(close())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError


def _old_policy(store: RootFileStore, expected: bytes) -> tuple[InstallationPolicy, bytes]:
    current = parse_manifest(expected)
    raw = store.evidence.read('review-qualification-policy-' + current.policy_sha256 + '.json',
                              maximum=MAX_POLICY_BYTES, expected_sha256=current.policy_sha256)
    policy = parse_policy(raw)
    _need(current.identity == policy.identity and current.state == 'ACTIVE',
          'requalification_old_manifest_identity')
    return policy, store.read_evidence(current.evidence_sha256)


def _static(policy: InstallationPolicy) -> str:
    from agent_hub.runtime.review_assembly import runtime_source_fingerprint
    _require_current_release(policy)
    source = inventory(policy.release / 'src/agent_hub')
    installed = inventory(policy.release / '.venv/lib/python3.12/site-packages/agent_hub')
    dependencies = {root + '/' + name: pin for root in dependency_roots(policy.dependency_files)
                    for name, pin in inventory(policy.release / root).items()}
    validate_inventories(policy, source, installed, dependencies,
                         project_stable(full_configuration_snapshot()))
    _need(runtime_source_fingerprint() == policy.identity.runtime, 'requalification_runtime_changed')
    return sha256(_canonical(installed))


def _writer(io: RootPublicationIO) -> _Writer:
    io._require_issuer()
    identity = _held.get()
    _need(io._issuer_lease is not None and identity is not None and identity.exclusive
          and identity.lease.exclusive and identity.lease.held, 'requalification_root_fds')
    assert io._issuer_lease is not None and identity is not None
    writer = _Writer(io._issuer_lease.fd, identity.lease.fd, None)
    writer.census = io._replacement_census
    return writer


def _derive(store: RootFileStore, expected: bytes, live: Mapping[str, object]) -> RequalificationPlan:
    from .requalification import plan_requalification

    base, _ = store.installation()
    current, old = _old_policy(store, expected)
    result = parse_installation_result(store.control.read('installation-result.json',
                                      maximum=MAX_INSTALLATION_RESULT_BYTES))
    observation = cast(dict[str, object], result['observation'])
    baseline = cast(dict[str, object], observation['root_control_plane'])
    return plan_requalification(base, cast(Mapping[str, object], baseline['catalog_document']),
        cast(Mapping[str, object], baseline['system_settings']),
        {**live, 'current_effective_policy': current,
         'current_policy_sha256': parse_manifest(expected).policy_sha256}, old)


@dataclass(frozen=True, slots=True)
class _RenderProofs:
    request: bytes
    source: bytes
    coverage: bytes
    proofs: dict[str, Any]


def _proof_request(request: Mapping[str, Any]) -> bytes:
    return _canonical({key: value for key, value in request.items() if key not in {'valid_until', 'coverage'}})


def _prepare_render_proofs(ancestry: VerifiedAncestry) -> _RenderProofs:
    # The pinned chain checks historical ancestry. The renderer checks the new expiry.
    request = dict(ancestry.request)
    source, _review, proofs = ancestry.normal.chain(request, ancestry.original)
    _need(source == ancestry.source and proofs == ancestry.proofs, 'requalification_native_changed')
    # The renderer checks the concrete type of each native mode evidence record.
    return _RenderProofs(_proof_request(request), _canonical(source),
                         _canonical(ancestry.normal.mapping(proofs)), deepcopy(proofs))


def _render(ancestry: VerifiedAncestry, policy: InstallationPolicy, claim: Claim,
            live: Mapping[str, object], package_sha: str, *, prepared: _RenderProofs) -> dict[str, object]:
    from agent_hub.config.schema import PlatformConfig
    platform = PlatformConfig.model_validate(live['catalog_document'])
    definition = platform.models['deepseek'].deployments[0]
    observation: dict[str, Any] = {
        'schema': 'review-activation-observation-v1', 'origin': 'linux_readonly', 'frozen': False,
        'observed_at': claim.issued_at.isoformat(),
        'plan_candidate': {'tenant_id': str(policy.tenant_id), 'release_path': str(policy.release),
            'source_sha256': policy.identity.runtime, 'installed_package_sha256': package_sha},
        'sections': {'catalog': {'status': 'observed', 'metadata': {
            'official_endpoint': True, 'metadata_patch_eligible': True,
            'catalog_after_sha256': policy.identity.catalog,
            'deployment_after_sha256': sha256(_canonical(definition.model_dump(mode='json')))}}},
    }
    normal, original = ancestry.normal, ancestry.original
    expiry = claim.valid_until.isoformat()
    request = dict(ancestry.request, valid_until=expiry, coverage=json.loads(prepared.coverage))
    artifacts = request['artifacts']

    def proofs(req: dict[str, Any], source: dict[str, Any], paths: dict[str, str]) -> dict[str, Any]:
        _need(_proof_request(req) == prepared.request and req.get('valid_until') == expiry
              and _canonical(source) == prepared.source and paths == artifacts == req.get('artifacts')
              and _canonical(req.get('coverage')) == prepared.coverage,
              'requalification_native_changed')
        return deepcopy(prepared.proofs)

    namespace = dict(vars(original), _issuance_proofs=proofs,
                     read_pin=lambda spec: normal.value(spec, artifacts, original))
    records = _render_first_records(original, namespace, request, observation,
                                    dict(ancestry.source), artifacts)
    return {'status': 'EVIDENCE_RENDERED_NOT_INSTALLED', 'blockers': [], 'records': records}


def _publication(expected: bytes, claim: Claim, plan: RequalificationPlan,
                  result: Mapping[str, object], old_evidence: bytes, *, published: bool) -> PublicationPlan:
    old = _object(old_evidence, 131072)
    records = cast(dict[str, object], result['records'])
    _need(set(records) == {'provider_record', 'native_record', 'evidence'}, 'requalification_records_shape')
    evidence = _canonical(records['evidence'])
    required = {**old, 'valid_until': claim.valid_until.isoformat(),
                'billing_contracts': list(plan.billing_contracts)}
    _need(evidence == _canonical(required), 'requalification_evidence_envelope')
    current = parse_manifest(expected)
    _need(sha256(old_evidence) == current.evidence_sha256 and claim.expected_manifest == expected,
          'requalification_old_evidence_binding')
    now = datetime.now(UTC)
    _need(claim.valid_until > current.valid_until and claim.policy_sha256 == plan.policy_sha256
          and claim.epoch == plan.epoch, 'requalification_claim_binding')
    if published:
        _need(claim.issued_at <= now < claim.valid_until, 'requalification_claim_binding')
    else:
        _need(now < claim.valid_until and 0 <= (now - claim.issued_at).total_seconds() <=
              parse_policy(plan.policy_raw).observation_max_age_seconds, 'requalification_observation_stale')
    following = _canonical({'version': 1, 'generation': current.generation + 1,
        'previous_sha256': sha256(expected), 'policy_sha256': plan.policy_sha256, 'state': 'ACTIVE',
        'evidence_sha256': sha256(evidence), 'issued_at': claim.issued_at.isoformat(),
        'valid_until': claim.valid_until.isoformat(), 'identity': asdict(plan.identity)})
    return PublicationPlan(expected, sha256(expected), following, evidence)


async def _transition(io: RootPublicationIO, store: RootFileStore, pg: RootPostgresEX,
                       *, recover_only: bool, negative_identity: bytes | None = None) -> str | PendingActivation:
    assert pg.live is not None
    await io.recover_replacements(pg)
    if RootIdentityBackend()._snapshot().state == 'HELD_UNKNOWN':
        return 'HELD_UNKNOWN'
    actual_negative = _identity_bytes(store)
    _need(_negative_document(actual_negative)['state'] == 'REQUALIFICATION_REQUIRED'
          and (negative_identity is None or actual_negative == negative_identity),
          'requalification_negative_required')
    negative_identity = actual_negative
    base, _ = store.installation()
    ledger = IssuanceLedger(io, max_lifetime_seconds=base.max_lifetime_seconds)
    publisher = JournaledPublisher(io)
    head, claim = ledger._head() if io.issuance() is not None else ({}, None)
    # Do not let the generic ledger settle PREPARED before this operation's PG
    # commit. Publication CAS may already be known while DB remains REQUAL.
    published = (head.get('phase') == 'PREPARED' and head.get('next_manifest') is not None
                 and io.current() == _decode(head['next_manifest']))
    publisher.recover()
    if not published:
        pending = ledger.preview_unrecorded_result()
        if pending is not None and pending.abort_recorded:
            # Preserve a durable stale decision if the head write was interrupted.
            ledger.abort_unrecorded_result(pending.claim, pending.digest)
            return 'ABORTED_STALE_NO_REISSUE'
        status = ledger.recover()
        if status in {'HELD_UNKNOWN', 'ABORTED', 'COMPLETED_NO_REISSUE'}:
            return status
        head, claim = ledger._head() if io.issuance() is not None else ({}, None)
    resume = head.get('phase') in {'RESULT_SAVED', 'PREPARED'}
    if recover_only and not resume:
        return 'NO_REQUALIFICATION_OPERATION'
    expected = claim.expected_manifest if resume and claim is not None else io.current()
    old_policy, old_evidence = _old_policy(store, expected)
    ancestry = OriginalChainVerifier(RootProofRepository(old_policy), old_policy).verify_installed()
    plan = _derive(store, expected, pg.live)
    policy = parse_policy(plan.policy_raw)
    package_sha = _static(policy)
    await pg.probe()
    context: dict[str, object] = {'schema': 'root-requalification-result-v2', 'expected_control': pg.live['control'],
               'old_policy_sha256': parse_manifest(expected).policy_sha256,
               'new_policy_sha256': plan.policy_sha256,
               'cleanup_identity': pg.export_cleanup_identity(),
               'negative_identity_base64': base64.b64encode(negative_identity).decode()}
    writer = _writer(io)
    writer.put(store.evidence, 'review-qualification-policy-' + plan.policy_sha256 + '.json', plan.policy_raw)
    unrecorded: tuple[Claim, str, int] | None = None
    if resume:
        assert claim is not None
        result = ledger.load_result()
        stored = result.get('requalification_context')
        if stored is None:
            # A known ordinary-renewal result became invalidated by a later DB
            # mutation. Never reinterpret it as a new requalification request.
            if not published:
                ledger.abort_unpublished('result_stale')
                return 'ABORTED_STALE_NO_REISSUE'
            raise QualificationUnavailable('requalification_ordinary_pending')
        _need(type(stored) is dict and set(stored) == _CONTEXT_FIELDS and stored == context,
              'requalification_saved_context_changed')
    else:
        try:
            prepared = _prepare_render_proofs(ancestry)
        except Exception:  # noqa: BLE001 - Keep private renderer diagnostics out of the service response.
            raise QualificationUnavailable('requalification_render_preflight_failed') from None
        now = datetime.now(UTC)
        claim = ledger.begin(expected_manifest=expected, policy_sha256=plan.policy_sha256,
                             epoch=plan.epoch, issued_at=now,
                             valid_until=now + timedelta(seconds=policy.max_lifetime_seconds))
        try:
            result = _render(ancestry, policy, claim, pg.live, package_sha, prepared=prepared)
            result['requalification_context'] = context
            digest = ledger.save_result(claim, result, record_saved_phase=False)
        except Exception:  # noqa: BLE001 - Never leak renderer/private proof diagnostics.
            ledger.recover()  # No durable result -> HELD_UNKNOWN, no second render.
            raise QualificationUnavailable('requalification_renderer_unknown') from None
        unrecorded = (claim, digest, policy.observation_max_age_seconds)
    assert claim is not None
    writer.operation_id = claim.operation_id
    try:
        publication = _publication(expected, claim, plan, result, old_evidence, published=published)
    except QualificationUnavailable as error:
        if unrecorded is None or error.args != ('requalification_observation_stale',):
            raise
        ledger.abort_unrecorded_result(claim, unrecorded[1])
        return 'ABORTED_STALE_NO_REISSUE'
    if published:
        _need(io.current() == publication.next_manifest, 'requalification_recovery_manifest')
    else:
        # The result itself is already durable. Recheck the exact saved digest
        # and current time immediately before the single PREPARED ledger write.
        if not ledger.prepare_publish(publication, unrecorded=unrecorded):
            assert unrecorded is not None
            ledger.abort_unrecorded_result(claim, unrecorded[1])
            return 'ABORTED_STALE_NO_REISSUE'
        publisher.commit(publication, operation_id=claim.operation_id)
    await pg.probe()
    _need(_identity_bytes(store) == negative_identity, 'requalification_negative_changed')
    answer = await pg.commit(new_policy_sha256=plan.policy_sha256,
                             new_protected_secret_ids=plan.protected_secret_ids)
    target = {**cast(dict[str, object], pg.live['control']), 'policy_sha256': plan.policy_sha256,
              'state': 'ACTIVE', 'protected_secret_ids': sorted(str(v) for v in plan.protected_secret_ids)}
    _need(answer.get('control') == target and pg.committed, 'requalification_commit_readback')
    _need(store.effective_installation() == (policy, plan.policy_sha256)
          and io.current() == publication.next_manifest
          and io.evidence(sha256(publication.evidence)) == publication.evidence,
          'requalification_final_readback')
    return _pending_from_ledger(io, store)


def _pending_from_ledger(io: RootPublicationIO, store: RootFileStore) -> PendingActivation:
    """Exact original PREPARED result; not a new request or a new time window."""
    base, _ = store.installation()
    ledger = IssuanceLedger(io, max_lifetime_seconds=base.max_lifetime_seconds)
    head, claim = ledger._head()
    _need(head['phase'] in {'PREPARED', 'COMPLETED'}, 'requalification_pending_phase')
    result = ledger.load_result()
    context = result.get('requalification_context')
    _need(type(context) is dict and set(context) == _CONTEXT_FIELDS,
          'requalification_pending_context')
    context = cast(dict[str, object], context)
    _need(context['schema'] == 'root-requalification-result-v2'
          and context['new_policy_sha256'] == claim.policy_sha256,
          'requalification_pending_context')
    cleanup = context['cleanup_identity']
    _need(type(cleanup) is dict and set(cleanup) == _CLEANUP_FIELDS,
          'requalification_cleanup_binding')
    expected = cast(dict[str, object], context['expected_control'])
    previous = parse_manifest(claim.expected_manifest)
    policy, digest = store.effective_installation()
    _need(set(expected) == _CONTROL_FIELDS
          and expected['state'] == 'REQUALIFICATION_REQUIRED' and expected['epoch'] == claim.epoch
          and expected['policy_sha256'] == context['old_policy_sha256'] == previous.policy_sha256
          and expected['tenant_id'] == str(policy.tenant_id) and digest == claim.policy_sha256,
          'requalification_pending_control')
    current_raw = io.current()
    current = parse_manifest(current_raw)
    records = cast(dict[str, object], result['records'])
    _need(set(records) == {'provider_record', 'native_record', 'evidence'}, 'requalification_records_shape')
    evidence = _canonical(records['evidence'])
    body = _object(evidence, 131072)
    _, old_evidence = _old_policy(store, claim.expected_manifest)
    old_body = _object(old_evidence, 131072)
    contracts = cast(list[dict[str, object]], body['billing_contracts'])
    ordered = sorted(contracts, key=lambda row: (str(row['tenant_id']), str(row['deployment_id'])))
    _need(body == {**old_body, 'billing_contracts': contracts, 'valid_until': claim.valid_until.isoformat()}
          and sha256(_canonical(ordered)) == policy.identity.provider_contracts
          and current.state == 'ACTIVE' and current.identity == policy.identity
          and current.policy_sha256 == claim.policy_sha256
          and current.previous_sha256 == claim.expected_manifest_sha256
          and current.generation == previous.generation + 1
          and current.issued_at == claim.issued_at and current.valid_until == claim.valid_until
          and current.evidence_sha256 == sha256(evidence)
          and io.evidence(current.evidence_sha256) == evidence
          and _decode(head['next_manifest']) == current_raw,
          'requalification_pending_records')
    negative = _context_negative(context)
    active = {**expected, 'state': 'ACTIVE', 'policy_sha256': claim.policy_sha256,
              'protected_secret_ids': sorted(ref.removeprefix('secret://') for ref in policy.secret_fingerprints)}
    _need(_identity_bytes(store) in {negative, _target_identity(claim, 'ACTIVE'),
          _target_identity(claim, 'REQUALIFICATION_REQUIRED')},
          'requalification_pending_identity')
    _need(ledger._bound_publication(head, claim)['phase'] == 'COMMITTED',
          'requalification_pending_publication')
    return PendingActivation(claim, policy, context, current_raw, evidence, active)


def _latch_unconfirmed(io: RootPublicationIO, store: RootFileStore) -> None:
    """No immutable claim/result/window changes; terminal negative head only."""
    base, _ = store.installation()
    ledger = IssuanceLedger(io, max_lifetime_seconds=base.max_lifetime_seconds)
    if io.issuance() is None:
        return
    head, _ = ledger._head()
    if head['next_manifest'] is None:
        if head['phase'] == 'RESULT_SAVED':
            ledger.abort_unpublished('result_stale')
        return
    head.update(phase='HELD_UNKNOWN', reason='unknown')
    ledger._write(head)


def _cleanup_failure(io: RootPublicationIO, store: RootFileStore, frame: object) -> str:
    # Re-establish negative-only state if the readonly finalizer had reached FS
    # CAS. Never call this a durable HOLD merely because cleanup was unknown.
    _persist_requal(io, store)
    _latch_unconfirmed(io, store)
    if getattr(frame, 'cleanup_marker_confirmed', False) is True:
        return 'HELD_UNKNOWN'
    raise QualificationUnavailable('requalification_cleanup_unconfirmed')


def _expire_finalization(io: RootPublicationIO, store: RootFileStore,
                         ledger: IssuanceLedger, pending: PendingActivation) -> str:
    # Preserve the committed database/publication evidence and the exact claim.
    # A restarted or rolled-back wall clock must not revive this activation.
    _persist_requal(io, store)
    head, claim = ledger._head()
    _need(claim == pending.claim and head['phase'] in {'PREPARED', 'COMPLETED'},
          'requalification_pending_phase')
    if head['reason'] != 'finalization_window_expired':
        head['reason'] = 'finalization_window_expired'
        ledger._write(head)
    return 'FINALIZATION_EXPIRED'


async def _finish_pending(io: RootPublicationIO, store: RootFileStore, pg: RootPostgresEX,
                           *, predecessor: RootPostgresEX | None, deadline: float) -> str:
    pending = _pending_from_ledger(io, store)
    ledger = IssuanceLedger(io, max_lifetime_seconds=pending.policy.max_lifetime_seconds)
    head, _ = ledger._head()
    if head['reason'] == 'finalization_window_expired':
        return 'FINALIZATION_EXPIRED'
    # A crash can land the immutable audit before replacing the head.
    if io.has_issuance_audit(_canonical({**head, 'reason': 'finalization_window_expired'})):
        return _expire_finalization(io, store, ledger, pending)
    target = _target_identity(pending.claim, 'ACTIVE')
    if _identity_bytes(store) == target:
        # Older maintenance could leave ACTIVE at a crash before finalization.
        # Close that gate before attempting to prove the same saved operation.
        _persist_requal(io, store)
    clock = asyncio.get_running_loop().time
    observed_at = datetime.now(UTC)
    if not pending.claim.issued_at <= observed_at < pending.claim.valid_until:
        return _expire_finalization(io, store, ledger, pending)
    claimed_deadline = clock() + (pending.claim.valid_until - observed_at).total_seconds()
    # Reserve time within the existing service window for the final durable
    # identity CAS and readback, measured at ~13s on the native fixture.
    finalizer = _native_finalizer(io, pg, pending, predecessor=predecessor,
                                  deadline=min(deadline - 20.0, claimed_deadline))
    try:
        async with finalizer as held:
            await held.probe()
            _need(held.live is not None and held.live['control'] == pending.expected_active_control,
                  'requalification_final_control')
            _need(io.current() == pending.current, 'requalification_final_current')
            _static(pending.policy)
            before = _identity_bytes(store)
            _need(before in {_context_negative(pending.context),
                  _target_identity(pending.claim, 'REQUALIFICATION_REQUIRED')},
                  'requalification_final_negative_cas')
            _need(io.evidence(sha256(pending.evidence)) == pending.evidence,
                  'requalification_final_readback')
            await held.probe()
            ledger.complete()
    except (QualificationUnavailable, OSError, TimeoutError, asyncio.CancelledError):
        if finalizer.cleanup_unknown:
            return _cleanup_failure(io, store, finalizer)
        raise
    if finalizer.cleanup_unknown or not finalizer.cleanup_quiet_confirmed:
        return _cleanup_failure(io, store, finalizer)

    # A kill before this point leaves the identity closed. Application writers
    # may now win the PG fence, but every consumer independently takes the
    # live shared fence and requires the exact activated epoch and policy.
    if clock() >= claimed_deadline or not pending.claim.issued_at <= datetime.now(UTC) < pending.claim.valid_until:
        return _expire_finalization(io, store, ledger, pending)
    _need(clock() < deadline, 'requalification_deadline')
    _need(_identity_bytes(store) == before and io.current() == pending.current
          and io.evidence(sha256(pending.evidence)) == pending.evidence,
          'requalification_final_readback')
    writer = _writer(io)
    writer.operation_id = pending.claim.operation_id
    writer.put(store.control, 'identity.json', target, replace=True)
    _need(_identity_bytes(store) == target, 'requalification_final_readback')
    if clock() >= claimed_deadline or not pending.claim.issued_at <= datetime.now(UTC) < pending.claim.valid_until:
        return _expire_finalization(io, store, ledger, pending)
    return 'COMMITTED'

async def _settle_superseded(io: RootPublicationIO, store: RootFileStore,
                             pg: RootPostgresEX, ledger: IssuanceLedger,
                             head: dict[str, object], claim: Claim) -> bool:
    """Prove an older PG commit before settling it under a later REQUAL epoch.

The protected DB policy changed to this operation's new hash, and a later
legitimate write advanced its epoch. Same-hash ambiguous transitions are not
treated as proof of a prior COMMIT. No records are rendered by this settlement.
"""
    assert pg.live is not None
    control = cast(dict[str, object], pg.live['control'])
    previous = parse_manifest(claim.expected_manifest)
    if (control.get('policy_sha256') != claim.policy_sha256
            or type(control.get('epoch')) is not int
            or cast(int, control['epoch']) <= claim.epoch
            or claim.policy_sha256 == previous.policy_sha256):
        return False
    result = ledger.load_result()
    context = result.get('requalification_context')
    _need(type(context) is dict and set(context) == _CONTEXT_FIELDS,
          'requalification_prior_commit_context')
    context = cast(dict[str, object], context)
    expected_control = context['expected_control']
    _need(type(expected_control) is dict and set(expected_control) == _CONTROL_FIELDS,
          'requalification_prior_commit_context')
    expected_control = cast(dict[str, object], expected_control)
    policy, digest = store.effective_installation()
    identity = RootIdentityBackend()._snapshot()
    current = parse_manifest(io.current())
    records = cast(dict[str, object], result['records'])
    evidence = _canonical(records['evidence'])
    _need(context['schema'] == 'root-requalification-result-v2'
          and context['old_policy_sha256'] == previous.policy_sha256
          and context['new_policy_sha256'] == digest == claim.policy_sha256
          and expected_control['epoch'] == claim.epoch
          and expected_control['policy_sha256'] == previous.policy_sha256
          and expected_control['state'] == 'REQUALIFICATION_REQUIRED'
          and expected_control['tenant_id'] == control['tenant_id'] == str(policy.tenant_id)
          and control['protected_secret_ids'] == sorted(
              ref.removeprefix('secret://') for ref in policy.secret_fingerprints)
          and identity.state == 'REQUALIFICATION_REQUIRED'
          and _identity_bytes(store) in {_context_negative(context),
              _target_identity(claim, 'REQUALIFICATION_REQUIRED')}
          and current.policy_sha256 == digest
          and current.state == 'ACTIVE' and current.identity == policy.identity
          and current.previous_sha256 == claim.expected_manifest_sha256
          and current.generation == previous.generation + 1
          and current.issued_at == claim.issued_at and current.valid_until == claim.valid_until
          and sha256(evidence) == current.evidence_sha256
          and io.evidence(current.evidence_sha256) == evidence,
          'requalification_prior_commit_proof')
    await pg.probe()
    _static(policy)
    pending = _pending_from_ledger(io, store)
    observer = _native_finalizer(io, pg, pending, predecessor=None,
                                 deadline=asyncio.get_running_loop().time() + 5.0)
    await observer.verify_saved_cleanup()
    await pg.probe()
    ledger._bound_publication(head, claim)
    ledger.complete()
    return True


def _terminal_unknown(io: RootPublicationIO, store: RootFileStore) -> bool:
    if io.issuance() is None:
        return False
    base, _ = store.installation()
    head, _ = IssuanceLedger(io, max_lifetime_seconds=base.max_lifetime_seconds)._head()
    return head['phase'] == 'HELD_UNKNOWN' and head['next_manifest'] is not None


def _check_active(store: RootFileStore, identity: BarrierSnapshot, control: Mapping[str, object],
                  renewal: Claim | None = None) -> None:
    policy, digest = store.effective_installation()
    _need(control.get('policy_sha256') == digest == identity.policy_sha256
          and control.get('epoch') == identity.epoch and identity.state == 'ACTIVE'
          and control.get('tenant_id') == str(policy.tenant_id)
          and control.get('protected_secret_ids') == sorted(
              ref.removeprefix('secret://') for ref in policy.secret_fingerprints)
          and (renewal is None or renewal.policy_sha256 == digest and renewal.epoch == identity.epoch),
          'requalification_active_identity_changed')


async def _settled_active(io: RootPublicationIO, *, database: str, application_role: str,
                          owner_role: str, unix_socket: str | None, port: int) -> bool:
    """Avoid contending with model readers on a routine tick. No write or grant.

    The issuer lease pins the journal. Any transition is re-read under EX after
    releasing SH. Ordinary renewal still takes its own full native + PG frame.
    """
    async with RootIdentityBackend().shared() as identity:
        if identity.state != 'ACTIVE':
            return False
        store = RootFileStore()
        base, _ = store.installation()
        if io.issuance() is not None:
            head, claim = IssuanceLedger(io, max_lifetime_seconds=base.max_lifetime_seconds)._head()
            if head['phase'] == 'ABORTED':
                # Match IssuanceLedger.recover: the unpublished claim must still
                # refer to the current manifest. No recovery or publication here.
                _need(io.current() == claim.expected_manifest, 'issuance_current_changed')
            elif head['phase'] != 'COMPLETED':
                return False
        pg = RootPostgresEX(database=database, application_role=application_role, owner_role=owner_role,
                            tenant_id=base.tenant_id, unix_socket=unix_socket, port=port,
                            on_cleanup_unknown=io.mark_cleanup_unknown)
        control = await _control_read(pg)
        if control.get('state') != 'ACTIVE':
            return False
        _check_active(store, identity, control)
        return True


async def requalify_held(io: RootPublicationIO, *, database: str, application_role: str,
                         owner_role: str, unix_socket: str | None = None, port: int = 5432,
                         recover_only: bool = False, deadline: float | None = None) -> str:
    """Caller already owns issuer EX; never acquire a nested issuer scope."""
    if deadline is None:
        from .service import MAINTENANCE_TIMEOUT_SECONDS
        deadline = asyncio.get_running_loop().time() + MAINTENANCE_TIMEOUT_SECONDS
    io._require_issuer()
    async with RootIdentityBackend().exclusive() as identity:
        if identity.state == 'HELD_UNKNOWN':
            return 'HELD_UNKNOWN'
        store = RootFileStore()
        base, _ = store.installation()
        if _terminal_unknown(io, store):
            raise QualificationUnavailable('requalification_cleanup_unconfirmed')
        pg = RootPostgresEX(database=database, application_role=application_role,
            owner_role=owner_role, tenant_id=base.tenant_id, unix_socket=unix_socket, port=port,
            on_cleanup_unknown=io.mark_cleanup_unknown)
        control = await _control_read(pg)
        if control.get('state') == 'ACTIVE':
            renewal: Claim | None = None
            if io.issuance() is not None:
                ledger = IssuanceLedger(io, max_lifetime_seconds=base.max_lifetime_seconds)
                head, claim = ledger._head()
                if head['phase'] == 'PREPARED' or (
                    head['phase'] == 'COMPLETED' and identity.state == 'REQUALIFICATION_REQUIRED'):
                    previous = parse_manifest(claim.expected_manifest)
                    # A same-policy renewal is settled by maintenance. A saved
                    # requalification context still requires the PG finalizer.
                    if (claim.policy_sha256 != previous.policy_sha256
                            or 'requalification_context' in ledger.load_result()):
                        pending = _pending_from_ledger(io, store)
                        _need(control == pending.expected_active_control,
                              'requalification_recovery_active_control')
                        return await _finish_pending(io, store, pg, predecessor=None, deadline=deadline)
                    renewal = claim
            _check_active(store, identity, control, renewal)
            return 'NOT_REQUIRED'
        if control.get('state') != 'REQUALIFICATION_REQUIRED' or identity.state == 'HELD_UNKNOWN':
            return 'HELD_UNKNOWN'
        negative = _persist_requal(io, store)
        if _negative_document(negative)['state'] == 'HELD_UNKNOWN':
            return 'HELD_UNKNOWN'
        # A saved, different native session cannot be replayed as a fresh
        # activation just because a new PG child could be constructed.
        try:
            async with pg:
                await io.recover_replacements(pg)
                if RootIdentityBackend()._snapshot().state == 'HELD_UNKNOWN':
                    return 'HELD_UNKNOWN'
                settled = False
                ledger = IssuanceLedger(io, max_lifetime_seconds=base.max_lifetime_seconds)
                if io.issuance() is not None:
                    head, claim = ledger._head()
                    if (head['phase'] == 'PREPARED' and head['next_manifest'] is not None
                            and io.current() == _decode(head['next_manifest'])):
                        settled = await _settle_superseded(io, store, pg, ledger, head, claim)
                if settled and recover_only:
                    outcome: str | PendingActivation = 'PRIOR_COMMIT_SETTLED_REQUAL_REQUIRED'
                else:
                    outcome = await _transition(io, store, pg, recover_only=recover_only,
                                                negative_identity=negative)
        except (QualificationUnavailable, OSError, TimeoutError, asyncio.CancelledError):
            if pg.cleanup_unknown:
                return _cleanup_failure(io, store, pg)
            raise
        if pg.cleanup_unknown or not pg.cleanup_quiet_confirmed:
            return _cleanup_failure(io, store, pg)
        if isinstance(outcome, PendingActivation):
            _need(pg.committed, 'requalification_commit_unconfirmed')
            return await _finish_pending(io, store, pg, predecessor=pg, deadline=deadline)
        return outcome


async def requalify(*, database: str, application_role: str, owner_role: str,
                     unix_socket: str | None = None, port: int = 5432,
                     recover_only: bool = False, deadline: float | None = None) -> str:
    """Explicit installed service call; importing this module performs no IO."""
    async with RootPublicationIO() as io:
        if not recover_only and await _settled_active(io, database=database, application_role=application_role,
                                                     owner_role=owner_role, unix_socket=unix_socket, port=port):
            return 'NOT_REQUIRED'
        return await requalify_held(io, database=database, application_role=application_role,
            owner_role=owner_role, unix_socket=unix_socket, port=port, recover_only=recover_only, deadline=deadline)
