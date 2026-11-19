"""First Root policy installation; prepared native chain -> actual local issuer.

Invoked only inside the reviewed installer's real EX lifetime. No old expiry,
once, business grant or fresh-E3 window is reused. Missing actual target proofs
fail closed. Default CLI is INERT; no credential file or application DSN is read.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import stat
import subprocess
import types
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, cast

from .collector import (
    dependency_roots,
    inventory,
    matches_deepseek_flash_provider,
    validate_inventories,
)
from .database_packet import render_activation_sql
from .installation import validate_installation_receipt, validate_installation_request
from .lifecycle import QualificationUnavailable, _canonical, _need, _object, parse_manifest, sha256
from .provenance import OriginalChainVerifier
from .publication import _Groups, _PosixPublication, harden_root_process
from .store import (
    CONTROL_DIRECTORY,
    INSTALLATION_NAME,
    RootFileStore,
    RootNamespace,
    check_directory,
    stamp,
)

BUNDLE_FIELDS = frozenset({'schema','request','policy_base64','old_evidence_base64','issuer_code_base64',
    'proof_blobs_base64','database_name','epoch','catalog_document','system_settings','expected_anchor_sha256'})


class _BootstrapPosix(_PosixPublication, Protocol):
    O_DIRECTORY: int

    def major(self, device: int) -> int: ...
    def minor(self, device: int) -> int: ...


_posix=cast(_BootstrapPosix,os)


def require_parent_deployment_fds(issuer_fd: int, identity_fd: int, *, parent_pid: int | None = None) -> None:
    harden_root_process()  # Before packet, source, configuration or stdin reads.
    owner = os.getpid() if parent_pid is None else parent_pid
    _need(type(owner) is int and owner in {os.getpid(),os.getppid()}, 'bootstrap_parent_identity')
    with RootNamespace(Path('/proc')/str(owner)).held() as parent:
        fd = os.open('status', os.O_RDONLY | _posix.O_NOFOLLOW | _posix.O_CLOEXEC, dir_fd=parent)
        try: status = os.read(fd, 65536)
        finally: os.close(fd)
    _need(re.search(rb'^Uid:\s+0\s+0\s+0\s+0\s*$',status,re.MULTILINE) is not None, 'bootstrap_parent_identity')
    for name, fd in (('issuer.lock',issuer_fd),('identity.lock',identity_fd)):
        _need(type(fd) is int and fd >= 0, 'bootstrap_native_fds')
        with RootNamespace(CONTROL_DIRECTORY).held() as parent:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            _need(stamp(info) == stamp(os.fstat(fd)) and stat.S_ISREG(info.st_mode)
                  and info.st_uid == 0 and info.st_nlink == 1 and not info.st_mode & 0o022, 'bootstrap_native_inode')
        # fdinfo is kernel output for this exact open description, not a claim
        # supplied by the caller. Inherited FLOCK retains the actual parent PID.
        with RootNamespace(Path('/proc')/str(os.getpid())/'fdinfo').held() as parent:
            record = os.open(str(fd), os.O_RDONLY | _posix.O_NOFOLLOW | _posix.O_CLOEXEC, dir_fd=parent)
            try: raw = os.read(record, 16384)
            finally: os.close(record)
        pattern = (rb'^lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+WRITE\s+'+str(owner).encode()
            +rb'\s+0*'+format(_posix.major(info.st_dev),'x').encode()+rb':0*'
            +format(_posix.minor(info.st_dev),'x').encode()+b':'+str(info.st_ino).encode()+rb'\s+0\s+EOF\s*$')
        _need(re.search(pattern,raw,re.MULTILINE) is not None, 'bootstrap_native_ex_required')


def _decode(value: object, maximum: int) -> bytes:
    _need(type(value) is str and len(value) <= (maximum+2)//3*4, 'bootstrap_material_size')
    try: raw = base64.b64decode(cast(str,value),validate=True)
    except (ValueError,TypeError): raise QualificationUnavailable('bootstrap_material_encoding') from None
    _need(0 < len(raw) <= maximum, 'bootstrap_material_size')
    return raw


class _Repository:
    def __init__(self, code: Mapping[str, bytes], blobs: Mapping[str, bytes]) -> None:
        self.codes, self.blobs = dict(code), dict(blobs)
    def code(self, name: str) -> bytes: return self.codes[name]
    def blob(self, digest: str) -> bytes:
        raw = self.blobs[digest]
        _need(sha256(raw) == digest, 'bootstrap_proof_digest')
        return raw
    def add(self, value: object) -> tuple[str, bytes]:
        raw = _canonical(value)
        digest = sha256(raw)
        self.blobs[digest] = raw
        return digest, raw


def _optional(namespace: RootNamespace, name: str) -> bytes | None:
    with namespace.held() as parent:
        if name not in os.listdir(parent): return None
    if name == 'installation-result.json':
        from .configuration import MAX_INSTALLATION_RESULT_BYTES, parse_installation_result
        raw = namespace.read(name, maximum=MAX_INSTALLATION_RESULT_BYTES)
        parse_installation_result(raw)
        return raw
    return namespace.read(name, maximum=33_554_432)


def reconstruct_dynamic_proofs(result: Mapping[str, object], *, policy: object,
                               request_sha: str, policy_sha: str, epoch: int) -> dict[str, bytes]:
    """Rebuild exact saved bytes; no renderer, clock, new claim or expiry change."""
    from .store import InstallationPolicy
    _need(isinstance(policy, InstallationPolicy), 'bootstrap_policy')
    assert isinstance(policy, InstallationPolicy)
    request = cast(dict[str,Any], result['issued_request'])
    observation = cast(dict[str,Any], result['observation'])
    receipt = cast(dict[str,Any], result['receipt'])
    _need(result['request_sha256']==request_sha and result['policy_sha256']==policy_sha and result['epoch']==epoch
          and receipt['issued_at']==observation['observed_at'], 'bootstrap_result_binding')
    actual_fs={'schema':'root-installed-filesystem-attestation-v1','request_sha256':request_sha,'policy_sha256':policy_sha,
        'revision':policy.revision,'tree':policy.tree,'identity':asdict(policy.identity),'epoch':epoch,'observed_at':observation['observed_at']}
    actual_fs_raw=_canonical(actual_fs)
    release={'schema':'review-activation-installed-release-v1','issuer':request['issuer'],'revision':policy.revision,
        'release_path':str(policy.release),'source_sha256':policy.identity.runtime,'installed_package_sha256':policy.identity.resources,
        'installed':True,'installer_receipt_sha256':sha256(actual_fs_raw)}
    release_raw, observation_raw=_canonical(release),_canonical(observation)
    _need(request['release_receipt']=={'sha256':sha256(release_raw)}
          and request['observation']=={'sha256':sha256(observation_raw)}, 'bootstrap_saved_proof_binding')
    result_blobs={sha256(raw):raw for raw in (actual_fs_raw,release_raw,observation_raw)}
    _need(all(request['artifacts'].get(digest)==str(CONTROL_DIRECTORY/'proofs'/(digest+'.blob'))
              for digest in result_blobs), 'bootstrap_saved_artifact_binding')
    return result_blobs


def _stable_installation_view(snapshot: Any, *, policy_raw: bytes, request_sha: str,
                              codes: Mapping[str,bytes], blobs: Mapping[str,bytes]) -> dict[str,str]:
    """Validate partial known install separately from the ACTIVE consumer path.

    CONTROL never contributes to stable configuration. Its complete pending
    contents are still checked against this exact Root packet/result, and the
    final complete snapshot is verified without this partial view before entry.
    No ordinary broker/reader uses this function or a selectable trust mode.
    """
    from .configuration import (
        ConfigurationSnapshot,
        _control_names,
        _validate_snapshot,
        project_stable,
    )
    from .store import parse_policy
    _validate_snapshot(snapshot)
    _control_names(snapshot,allow_temporary=False)
    from .replacement_io import validate_replacement_records
    replacement_records=validate_replacement_records(snapshot)
    root=CONTROL_DIRECTORY.as_posix()
    allowed={root,root+'/issuer.lock',root+'/identity.lock',root+'/identity.json',root+'/installation.json',
             root+'/installation-result.json',root+'/current.json',root+'/code',root+'/proofs'}
    for path,node in snapshot.control.items():
        parent=Path(path).parent.as_posix()
        if parent==root+'/code':
            _need(Path(path).name in codes and node.sha256==sha256(codes[Path(path).name]),'bootstrap_partial_code')
        elif parent==root+'/proofs':
            name=Path(path).name
            _need(name.endswith('.blob') and name[:-5] in blobs and node.sha256==name[:-5], 'bootstrap_partial_proof')
        else: _need(path in allowed or path in replacement_records,'bootstrap_partial_control')
    head=snapshot.managed_contents.get(root+'/installation.json')
    if head is not None:
        value=_object(head,16384)
        _need(value.get('request_sha256')==request_sha and value.get('policy_sha256')==sha256(policy_raw),'bootstrap_partial_claim')
    config=dict(snapshot.configuration); contents=dict(snapshot.managed_contents)
    anchor=(RootFileStore.evidence_directory/INSTALLATION_NAME).as_posix()
    if anchor in config:
        _need(contents.get(anchor)==_canonical({'version':1,'policy_sha256':sha256(policy_raw)}),'bootstrap_partial_anchor')
        config.pop(anchor); contents.pop(anchor,None)
    candidate_policy=(RootFileStore.evidence_directory/('review-qualification-policy-'+sha256(policy_raw)+'.json')).as_posix()
    if candidate_policy in config:
        _need(contents.get(candidate_policy)==policy_raw,'bootstrap_partial_policy')
        config.pop(candidate_policy); contents.pop(candidate_policy,None)
    # A separate projection checks every configuration protocol leaf's hash and
    # grammar without requiring an incomplete installation to be ACTIVE. The
    # actual complete CONTROL was checked above and is checked again at commit.
    base={path:node for path,node in snapshot.control.items() if path in {root,root+'/issuer.lock',root+'/identity.lock'}}
    keep=set(config)|set(base)
    view=ConfigurationSnapshot(config,base,{path:body for path,body in contents.items() if path in keep},snapshot.units,snapshot.managed_gid)
    expected=parse_policy(policy_raw)
    projected=project_stable(view)
    _need(projected==expected.configuration_files,'bootstrap_full_configuration_changed')
    return projected


def _assert_installation_delta(before: Any, after: Any, changes: Mapping[str,tuple[str|None,str|None]]) -> None:
    """Exact Root-install delta, not the publisher's intentionally two-leaf API."""
    old={**before.configuration,**before.control,**before.units}
    new={**after.configuration,**after.control,**after.units}
    for path,(a,b) in changes.items():
        _need((None if path not in old else old[path].digest)==a
              and (None if path not in new else new[path].digest)==b,'bootstrap_write_delta')
    actual={path for path in old.keys()|new.keys() if old.get(path)!=new.get(path)}
    wanted={path for path,(a,b) in changes.items() if a!=b}
    _need(actual==wanted,'bootstrap_unexpected_delta')


def _require_current_release(policy: Any) -> None:
    with RootNamespace(policy.release.parent.parent).held() as parent:
        info=os.stat('current',dir_fd=parent,follow_symlinks=False)
        _need(stat.S_ISLNK(info.st_mode) and info.st_uid==0 and info.st_nlink==1
              and os.readlink('current',dir_fd=parent) in {str(policy.release),'releases/'+policy.release_stamp},'bootstrap_actual_current_changed')


class _Writer:
    def __init__(self, issuer_fd: int, identity_fd: int, parent_pid: int | None) -> None:
        self.fds, self.parent_pid = (issuer_fd, identity_fd), parent_pid
        self.changes: dict[str, tuple[str | None,str | None]] = {}
        self.operation_id: str | None = None
        self.census: Any = None
        self._engines: dict[str,object] = {}
    def require(self) -> None:
        require_parent_deployment_fds(*self.fds,parent_pid=self.parent_pid)
    def _engine(self, namespace: str) -> Any:
        from .replacement import DurableReplacement
        from .replacement_io import RootReplacementIO
        _need(self.census is not None and self.operation_id is not None,'bootstrap_replacement_context')
        if namespace not in self._engines:
            self._engines[namespace]=DurableReplacement(RootReplacementIO(namespace,self.require,self._replacement_census))
        return self._engines[namespace]
    def _replacement_census(self, owned: tuple[Any,...]) -> None:
        # Census covers both fixed namespaces, including a temp left by the
        # other writer. Each descriptor is revalidated by the original engine.
        combined = tuple(intent for namespace in ('control','evidence')
                         for intent in self._engine(namespace).owned_temporaries())
        self.census(combined)
    def recover(self) -> None:
        engines=[self._engine(namespace) for namespace in ('control','evidence')]
        for engine in engines:
            _need(all(intent.operation_id==self.operation_id for intent in engine.list_pending()),'bootstrap_replacement_operation')
        for engine in engines:
            engine.recover_all_owned()
    def put(self, namespace: RootNamespace, name: str, raw: bytes, *, replace: bool = False) -> None:
        from .configuration import ConfigurationNode
        self.require()
        before = _optional(namespace,name)
        if before == raw: return
        _need(before is None or replace, 'bootstrap_destination_exists')
        if namespace.path==CONTROL_DIRECTORY and name=='identity.json' and before is not None:
            # An inherited installer FD may still be held by a late child.
            # That child cannot reopen a durable cleanup fence with old output.
            prior=_object(before,16384)
            _need(prior.get('state')!='HELD_UNKNOWN','bootstrap_identity_held_unknown')
        if before is not None:
            from .configuration import full_configuration_snapshot
            from .replacement_io import assert_replacement_delta
            snapshot_before=full_configuration_snapshot()
            kind='control' if namespace.path==CONTROL_DIRECTORY else 'evidence'
            intent=self._engine(kind).replace(self.operation_id,kind+':'+name,before,raw)
            snapshot_after=full_configuration_snapshot()
            assert_replacement_delta(snapshot_before,snapshot_after,intent)
            old_nodes={**snapshot_before.configuration,**snapshot_before.control,**snapshot_before.units}
            new_nodes={**snapshot_after.configuration,**snapshot_after.control,**snapshot_after.units}
            for path in old_nodes.keys()|new_nodes.keys():
                if old_nodes.get(path)==new_nodes.get(path): continue
                initial=self.changes.get(path,(None if path not in old_nodes else old_nodes[path].digest,None))[0]
                self.changes[path]=(initial,None if path not in new_nodes else new_nodes[path].digest)
            return
        import grp
        gid = cast(_Groups,grp).getgrnam('agent-hub').gr_gid
        name_before = None if before is None else ConfigurationNode('regular',0o640,0,gid,sha256(before)).digest
        temporary = name if before is None else '.qualification-'+__import__('uuid').uuid4().hex
        with namespace.held() as parent:
            fd = os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|_posix.O_NOFOLLOW|_posix.O_CLOEXEC,0o640,dir_fd=parent)
            try:
                _posix.fchown(fd,0,gid); _posix.fchmod(fd,0o640)
                offset = 0
                while offset < len(raw):
                    count = os.write(fd,raw[offset:]); _need(count > 0,'bootstrap_short_write'); offset += count
                os.fsync(fd)
            finally: os.close(fd)
            if before is not None:
                _need(namespace.read(name,maximum=33_554_432)==before,'bootstrap_final_cas')
                os.replace(temporary,name,src_dir_fd=parent,dst_dir_fd=parent)
            os.fsync(parent)
        _need(namespace.read(name,maximum=33_554_432)==raw,'bootstrap_readback')
        path=(namespace.path/name).as_posix()
        initial = self.changes.get(path,(name_before,None))[0]
        self.changes[path]=(initial,ConfigurationNode('regular',0o640,0,gid,sha256(raw)).digest)
    def directory(self, name: str) -> RootNamespace:
        from .configuration import ConfigurationNode
        self.require()
        import grp
        gid=cast(_Groups,grp).getgrnam('agent-hub').gr_gid
        namespace=RootNamespace(CONTROL_DIRECTORY/name)
        with RootNamespace(CONTROL_DIRECTORY).held() as parent:
            try:
                os.mkdir(name, 0o750, dir_fd=parent)
            except FileExistsError:
                check_directory(os.stat(name, dir_fd=parent, follow_symlinks=False))
            else:
                fd = os.open(name, os.O_RDONLY | _posix.O_DIRECTORY | _posix.O_NOFOLLOW | _posix.O_CLOEXEC,
                             dir_fd=parent)
                try:
                    check_directory(os.fstat(fd))
                    _posix.fchown(fd, 0, gid)
                    # Root hardening sets umask 077; mkdir alone would leave 0700.
                    _posix.fchmod(fd, 0o750)
                    os.fsync(fd)
                    info = os.fstat(fd)
                    _need(info.st_gid == gid and stat.S_IMODE(info.st_mode) == 0o750
                          and stamp(info) == stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)),
                          'bootstrap_repository_directory')
                finally:
                    os.close(fd)
                os.fsync(parent)
                self.changes[namespace.path.as_posix()]=(None,ConfigurationNode('directory',0o750,0,gid,sha256(b'')).digest)
        return namespace


def _parent_pg_tag() -> str:
    tag=os.environ.get('PGAPPNAME','')
    _need(re.fullmatch(r'ah-install-bootstrap-'+str(os.getppid())+r'-[a-f0-9]{24}',tag) is not None,
          'bootstrap_parent_pg_tag')
    return tag


def _psql(database: str, sql: bytes) -> dict[str, object]:
    _need(re.fullmatch('[A-Za-z_][A-Za-z0-9_]{0,62}',database) is not None,'bootstrap_database_name')
    tag=_parent_pg_tag()
    # Stay in the installer's owned group so timeout/cancellation cannot orphan
    # a backend outside its original EX-held cleanup and exact-tag quiet proof.
    result=subprocess.run(['/usr/sbin/runuser','-u','postgres','--','/usr/bin/psql','-X','-qAt','-w','-v','ON_ERROR_STOP=1','--dbname',database],
        input=sql,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=75,check=False,start_new_session=False,
        env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C.UTF-8','LC_ALL':'C.UTF-8','HOME':'/var/lib/postgresql',
             'PGAPPNAME':tag,'PGCONNECT_TIMEOUT':'3',
             'PGOPTIONS':'-c statement_timeout=60000ms -c lock_timeout=5000ms -c idle_in_transaction_session_timeout=65000ms'})
    _need(result.returncode==0 and 0<len(result.stdout)<=16384,'bootstrap_database_failed')
    lines=[line for line in result.stdout.splitlines() if line.startswith(b'{')]
    _need(len(lines)==1,'bootstrap_database_readback')
    return _object(lines[0],16384)


def _render_first_records(original: types.ModuleType, namespace: dict[str,Any], request: dict[str,Any],
                          observation: dict[str,Any], source: Mapping[str,Any], artifacts: dict[str,str]) -> dict[str,object]:
    renderer=types.FunctionType(original.render_records.__code__,namespace)
    return _object(_canonical(renderer(request,observation,source,artifacts)),131072)


def _installation_manifest(previous: bytes | None, *, policy: Any, policy_sha: str,
                           evidence: bytes, head: Mapping[str, object]) -> bytes:
    predecessor=None if previous is None else parse_manifest(previous)
    if predecessor is not None:
        _need(predecessor.policy_sha256==policy_sha and predecessor.identity==policy.identity
              and predecessor.state=='ACTIVE','bootstrap_predecessor_binding')
    raw=_canonical({'version':1,'generation':1 if predecessor is None else predecessor.generation+1,
        'previous_sha256':None if previous is None else sha256(previous),'policy_sha256':policy_sha,'state':'ACTIVE',
        'evidence_sha256':sha256(evidence),'issued_at':head['issued_at'],'valid_until':head['valid_until'],
        'identity':asdict(policy.identity)})
    parse_manifest(raw)
    return raw


def _saved_installation_manifest(current: bytes | None, *, policy: Any, policy_sha: str,
                                 evidence: bytes, head: Mapping[str, object], receipt: Mapping[str, object]) -> bytes:
    _need(receipt['issued_at']==head['issued_at'] and receipt['valid_until']==head['valid_until'],
          'bootstrap_saved_window_binding')
    if current is not None and sha256(current)==receipt['manifest_sha256']:
        # CAS was already durable; reuse the exact saved receipt's manifest.
        manifest=parse_manifest(current)
        _need(manifest.policy_sha256==policy_sha and manifest.identity==policy.identity
              and manifest.state=='ACTIVE' and manifest.evidence_sha256==sha256(evidence),
              'bootstrap_recovery_manifest_binding')
        return current
    candidate=_installation_manifest(current,policy=policy,policy_sha=policy_sha,evidence=evidence,head=head)
    # Still on the original predecessor. The saved receipt binds its exact
    # bytes/generation/hash; a foreign current cannot silently become ancestry.
    _need(sha256(candidate)==receipt['manifest_sha256'],'bootstrap_recovery_manifest_cas')
    return candidate


def _read_database_control(database: str) -> dict[str, object]:
    return _psql(database,b"SELECT json_build_object('schema','qualification-db-control-v1','epoch',epoch,"
        b"'policy_sha256',policy_sha256,'state',state,'tenant_id',tenant_id::text,'protected_secret_ids',"
        b"ARRAY(SELECT x::text FROM unnest(protected_secret_ids) x ORDER BY x::text)) "
        b"FROM agent_hub_qualification.control WHERE singleton;\n")


def _activate_or_readback(database: str, *, policy_sha: str, epoch: int, tenant: object, ids: tuple[Any,...]) -> None:
    expected={'policy_sha256':policy_sha,'epoch':epoch,'tenant_id':str(tenant),'protected_secret_ids':sorted(str(item) for item in ids)}
    def validate(row: Mapping[str,object]) -> None:
        _need(all(row.get(key)==value for key,value in expected.items()),'bootstrap_database_control_binding')
    initial=_read_database_control(database)
    validate(initial)
    if initial.get('state')=='ACTIVE': return
    _need(initial.get('state')=='REQUALIFICATION_REQUIRED','bootstrap_database_activation_state')
    sql=render_activation_sql(policy_sha256=policy_sha,epoch=epoch,expected_state='REQUALIFICATION_REQUIRED',
        tenant_id=cast(Any,tenant),protected_secret_ids=cast(Any,ids))
    try:
        answer=_psql(database,sql)
        validate(answer)
        _need(answer.get('state')=='ACTIVE','bootstrap_database_activation')
    except Exception:  # noqa: BLE001 - exact readback only; never retry UPDATE after ambiguity.
        confirmed=_read_database_control(database)
        validate(confirmed)
        _need(confirmed.get('state')=='ACTIVE','bootstrap_database_activation_unknown')


def install_qualification(raw: bytes, *, issuer_fd: int, identity_fd: int, parent_pid: int | None = None) -> Mapping[str, object]:
    from uuid import UUID

    from .configuration import (
        full_configuration_snapshot,
        parse_installation_result,
        project_stable,
    )
    require_parent_deployment_fds(issuer_fd,identity_fd,parent_pid=parent_pid)
    _parent_pg_tag()  # Before packet parsing, recovery writes or original issuer.
    bundle=_object(raw,67_108_864)
    _need(set(bundle)==BUNDLE_FIELDS and bundle['schema']=='root-installed-qualification-material-v1','bootstrap_bundle_shape')
    request_document=cast(dict[str,object],bundle['request'])
    request_raw=_canonical(request_document)
    policy_raw=_decode(bundle['policy_base64'],33_554_432)
    old_raw=_decode(bundle['old_evidence_base64'],131072)
    policy=validate_installation_request(request_raw,policy_raw=policy_raw,old_evidence=old_raw)
    policy_sha=sha256(policy_raw); request_sha=sha256(request_raw)
    _need(type(bundle['epoch']) is int and 0<bundle['epoch']<=2**63-1,'bootstrap_epoch')
    epoch=cast(int,bundle['epoch'])
    for field in ('issuer_code_base64','proof_blobs_base64','catalog_document','system_settings'):
        _need(type(bundle[field]) is dict,'bootstrap_bundle_shape')
    codes={name:_decode(body,4_000_000) for name,body in cast(dict[str,object],bundle['issuer_code_base64']).items()}
    blobs={name:_decode(body,4_000_000) for name,body in cast(dict[str,object],bundle['proof_blobs_base64']).items()}
    _need({name:sha256(body) for name,body in codes.items()}==policy.issuer_code,'bootstrap_code_closure')
    _need(all(sha256(body)==name for name,body in blobs.items()),'bootstrap_proof_closure')
    repository=_Repository(codes,blobs)
    verifier=OriginalChainVerifier(repository,policy)
    ancestry=verifier.verify_native()  # New protocol prerequisite, never an old fresh-E3 grant.
    store=RootFileStore(); writer=_Writer(issuer_fd,identity_fd,parent_pid)
    writer.operation_id=request_sha
    def installation_census(owned: tuple[Any,...]) -> None:
        from .replacement_io import owned_replacement_view
        saved_now=_optional(store.control,'installation-result.json')
        if saved_now is not None:
            from .configuration import parse_installation_result
            repository.blobs.update(reconstruct_dynamic_proofs(parse_installation_result(saved_now),policy=policy,
                request_sha=request_sha,policy_sha=policy_sha,epoch=epoch))
        frame=full_configuration_snapshot()
        view=owned_replacement_view(frame,owned)
        _stable_installation_view(view,policy_raw=policy_raw,request_sha=request_sha,codes=repository.codes,blobs=repository.blobs)
    writer.census=installation_census
    writer.recover()
    writer.changes.clear()  # Recovery was independently checked against immutable original intents.
    existing_anchor=_optional(store.evidence,INSTALLATION_NAME)
    # Explicit new protocol first installation. Other policies require a future
    # separately reviewed transition, never overwriting an UNKNOWN installation.
    head_raw=_optional(store.control,'installation.json')
    head=None if head_raw is None else _object(head_raw,16384)
    _need(head is None or head.get('request_sha256')==request_sha,'bootstrap_existing_installation_requires_transition')
    saved_raw=_optional(store.control,'installation-result.json')
    saved=None if saved_raw is None else parse_installation_result(saved_raw)
    if head is not None:
        _need(head.get('policy_sha256')==policy_sha and head.get('epoch')==epoch,'bootstrap_result_binding')
        _need(saved is not None,'bootstrap_held_unknown_no_reissue')
        assert saved is not None
        _need(head.get('result_sha256') is None or head['result_sha256']==sha256(cast(bytes,saved_raw)), 'bootstrap_saved_result_digest')
        repository.blobs.update(reconstruct_dynamic_proofs(saved,policy=policy,request_sha=request_sha,policy_sha=policy_sha,epoch=epoch))
    else:
        _need(saved is None,'bootstrap_first_install_result_exists')
        prior_current=_optional(store.control,'current.json')
        if prior_current is not None:
            # Only an explicitly pinned, same-policy installed predecessor is
            # supported here. Different source/policy transitions remain closed.
            expected_anchor=_canonical({'version':1,'policy_sha256':policy_sha})
            prior_manifest=parse_manifest(prior_current)
            _need(existing_anchor==expected_anchor and bundle['expected_anchor_sha256']==sha256(expected_anchor)
                  and prior_manifest.policy_sha256==policy_sha and prior_manifest.identity==policy.identity
                  and prior_manifest.state=='ACTIVE','bootstrap_initial_current_binding')
    anchor_matches=(None if existing_anchor is None else sha256(existing_anchor))==bundle['expected_anchor_sha256']
    recovered_anchor=head is not None and existing_anchor==_canonical({'version':1,'policy_sha256':policy_sha})
    _need(anchor_matches or recovered_anchor,'bootstrap_anchor_cas')
    before=full_configuration_snapshot()
    configuration=_stable_installation_view(before,policy_raw=policy_raw,request_sha=request_sha,codes=repository.codes,blobs=repository.blobs)
    source=inventory(policy.release/'src/agent_hub')
    installed=inventory(policy.release/'.venv/lib/python3.12/site-packages/agent_hub')
    deps={root+'/'+name:digest for root in dependency_roots(policy.dependency_files) for name,digest in inventory(policy.release/root).items()}
    validate_inventories(policy,source,installed,deps,configuration)

    from agent_hub.config.schema import PlatformConfig
    from agent_hub.runtime.review_assembly import catalog_fingerprint, runtime_source_fingerprint

    _need(runtime_source_fingerprint()==policy.identity.runtime,'bootstrap_actual_runtime_changed')
    _require_current_release(policy)
    catalog=cast(dict[str,object],bundle['catalog_document']); settings=cast(dict[str,object],bundle['system_settings'])
    platform=PlatformConfig.model_validate(catalog)
    _need(catalog_fingerprint(platform)==policy.identity.catalog and sha256(_canonical(settings))==policy.identity.settings,'bootstrap_control_plane_changed')
    definition=platform.models['deepseek'].deployments[0]
    _need(matches_deepseek_flash_provider(definition.model, definition.api_base),'bootstrap_provider_changed')
    proof_namespace=writer.directory('proofs'); code_namespace=writer.directory('code')
    if head is None:
        now=datetime.now(UTC)
        head={'version':1,'request_sha256':request_sha,'policy_sha256':policy_sha,'epoch':epoch,'phase':'CLAIMED',
              'issued_at':now.isoformat(),'valid_until':(now+timedelta(seconds=policy.max_lifetime_seconds)).isoformat(),'result_sha256':None}
        writer.put(store.control,'installation.json',_canonical(head))
        observation={'schema':'review-activation-observation-v1','origin':'linux_readonly','frozen':False,
            'observed_at':now.isoformat(),'plan_candidate':{'tenant_id':str(policy.tenant_id),'release_path':str(policy.release),
                'source_sha256':policy.identity.runtime,'installed_package_sha256':policy.identity.resources},
            'root_control_plane':{'catalog_document':catalog,'system_settings':settings,
                'catalog_version':policy.catalog_version,'secret_fingerprints':dict(policy.secret_fingerprints)},
            'sections':{'catalog':{'status':'observed','metadata':{'official_endpoint':True,'metadata_patch_eligible':True,
                'catalog_after_sha256':policy.identity.catalog,'deployment_after_sha256':sha256(_canonical(definition.model_dump(mode='json')))}}}}
        actual_fs={'schema':'root-installed-filesystem-attestation-v1','request_sha256':request_sha,'policy_sha256':policy_sha,
                   'revision':policy.revision,'tree':policy.tree,'identity':asdict(policy.identity),'epoch':epoch,'observed_at':now.isoformat()}
        attestation_sha,_=repository.add(actual_fs)
        request=dict(ancestry.request)
        request['artifacts']=dict(request['artifacts'])
        release_receipt={'schema':'review-activation-installed-release-v1','issuer':request['issuer'],'revision':policy.revision,
            'release_path':str(policy.release),'source_sha256':policy.identity.runtime,'installed_package_sha256':policy.identity.resources,
            'installed':True,'installer_receipt_sha256':attestation_sha}
        release_sha,_=repository.add(release_receipt); observation_sha,_=repository.add(observation)
        for digest in (attestation_sha,release_sha,observation_sha): request['artifacts'][digest]=str(CONTROL_DIRECTORY/'proofs'/(digest+'.blob'))
        request.update(release_receipt={'sha256':release_sha},observation={'sha256':observation_sha},valid_until=head['valid_until'])
        old=_object(old_raw,131072)
        contracts=cast(list[dict[str,object]],old['billing_contracts'])
        _need(len(contracts)==1,'bootstrap_single_contract_required')
        request['provider_reference']=contracts[0]['evidence_reference']
        verifier.aliases=request['artifacts']
        original,normal=ancestry.original,ancestry.normal
        def current_proofs(req: dict[str,Any], src: dict[str,Any], artifacts: dict[str,str]) -> dict[str,Any]:
            base={key:value for key,value in req.items() if key!='coverage'}
            checked,_review,proofs=normal.chain(base,original)
            _need(checked==src==ancestry.source and proofs==ancestry.proofs,'bootstrap_native_changed')
            return cast(dict[str,Any],proofs)
        namespace=dict(vars(original),_issuance_proofs=current_proofs,read_pin=lambda spec:normal.value(spec,request['artifacts'],original))
        records=_render_first_records(original,namespace,dict(request,coverage=normal.mapping(ancestry.proofs)),observation,ancestry.source,request['artifacts'])
        evidence=_canonical(records['evidence'])
        _need(_object(evidence,131072)['billing_contracts']==old['billing_contracts'],'bootstrap_old_billing_changed')
        previous=store.read_manifest() if _optional(store.control,'current.json') is not None else None
        manifest=_installation_manifest(previous,policy=policy,policy_sha=policy_sha,evidence=evidence,head=head)
        receipt={'schema':'root-installed-qualification-receipt-v1','request_sha256':request_sha,'policy_sha256':policy_sha,
            'revision':policy.revision,'tree':policy.tree,'release_stamp':policy.release_stamp,'runtime_sha256':policy.identity.runtime,
            'epoch':epoch,'issued_at':head['issued_at'],'valid_until':head['valid_until'],'evidence_sha256':sha256(evidence),
            'manifest_sha256':sha256(manifest),'original_issuer_request_sha256':policy.provenance_files['issuer-request.json'],
            **{name:request_document[name] for name in ('source_index_sha256','review_index_sha256','native_index_sha256','native_receipt_sha256')}}
        result={'version':1,'request_sha256':request_sha,'policy_sha256':policy_sha,'epoch':epoch,
                'issued_request':request,'observation':observation,'records':records,'receipt':receipt}
        result_raw=_canonical(result)
        writer.put(store.control,'installation-result.json',result_raw)
        head.update(phase='RESULT_SAVED',result_sha256=sha256(result_raw))
        writer.put(store.control,'installation.json',_canonical(head),replace=True)
    else:
        saved_result_raw=_optional(store.control,'installation-result.json')
        _need(saved_result_raw is not None,'bootstrap_held_unknown_no_reissue')
        assert saved_result_raw is not None
        result=parse_installation_result(saved_result_raw)
        _need(result['request_sha256']==request_sha and result['policy_sha256']==policy_sha and result['epoch']==epoch,'bootstrap_result_binding')
        _need(head['phase'] in {'CLAIMED','RESULT_SAVED','COMMITTED'},'bootstrap_saved_phase')
        if head['phase']!='COMMITTED':
            head.update(phase='RESULT_SAVED',result_sha256=sha256(saved_result_raw))
            writer.put(store.control,'installation.json',_canonical(head),replace=True)
        evidence=_canonical(cast(dict[str,object],result['records'])['evidence'])
        receipt=cast(dict[str,object],result['receipt'])
        manifest=_saved_installation_manifest(_optional(store.control,'current.json'),policy=policy,
            policy_sha=policy_sha,evidence=evidence,head=head,receipt=receipt)
    # All dynamic proof blobs are explicitly linked by the issued request; no
    # unknown files or whole-directory exclusions are allowed by the census.
    for name,body in repository.codes.items(): writer.put(code_namespace,name,body)
    for digest,body in repository.blobs.items(): writer.put(proof_namespace,digest+'.blob',body)
    writer.put(store.evidence,'review-qualification-policy-'+policy_sha+'.json',policy_raw)
    writer.put(store.evidence,INSTALLATION_NAME,_canonical({'version':1,'policy_sha256':policy_sha}),replace=existing_anchor is not None)
    writer.put(store.evidence,'review-evidence-'+sha256(evidence)+'.json',evidence)
    writer.put(store.control,'current.json',manifest,replace=_optional(store.control,'current.json') is not None)
    head.update(phase='COMMITTED')
    writer.put(store.control,'installation.json',_canonical(head),replace=True)
    validate_installation_receipt(_canonical(receipt),request_raw=request_raw,evidence=evidence,manifest=manifest,now=datetime.now(UTC))
    # Before making the new identity enterable, reject any unknown change,
    # including valid-looking extra managed records not created by this write.
    after=full_configuration_snapshot()
    _need(project_stable(after)==policy.configuration_files,'bootstrap_configuration_changed')
    _assert_installation_delta(before,after,writer.changes)
    ids=tuple(sorted((UUID(ref.removeprefix('secret://')) for ref in policy.secret_fingerprints),key=str))
    _activate_or_readback(cast(str,bundle['database_name']),policy_sha=policy_sha,epoch=epoch,tenant=policy.tenant_id,ids=ids)
    # The actual parent retains the original two EX leases. It publishes FS
    # ACTIVE only after this child, its backend and group are quiet and the
    # original receipt is verified. This child never has an unsafe ACTIVE mode.
    writer.require()
    final=full_configuration_snapshot()
    _need(project_stable(final)==policy.configuration_files,'bootstrap_final_configuration_changed')
    _assert_installation_delta(before,final,writer.changes)
    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install',action='store_true')
    parser.add_argument('--issuer-fd',type=int,default=-1)
    parser.add_argument('--identity-fd',type=int,default=-1)
    parser.add_argument('--parent-pid',type=int)
    args=parser.parse_args(argv)
    if not args.install:
        print('{"schema":"qualification-bootstrap-result-v1","status":"INERT"}');return 0
    try:
        require_parent_deployment_fds(args.issuer_fd,args.identity_fd,parent_pid=args.parent_pid)
        _parent_pg_tag()  # Before the first stdin read in the actual Root CLI.
        import sys
        raw=sys.stdin.buffer.read(67_108_865)
        _need(len(raw)<=67_108_864,'bootstrap_bundle_size')
        receipt=install_qualification(raw,issuer_fd=args.issuer_fd,identity_fd=args.identity_fd,parent_pid=args.parent_pid)
        print(json.dumps(receipt,sort_keys=True));return 0
    except Exception:  # noqa: BLE001 - never output material, source, DB URL or private error.
        print('{"schema":"qualification-bootstrap-result-v1","status":"BLOCKED","code":"qualification_unavailable"}');return 1


if __name__=='__main__': raise SystemExit(main())
