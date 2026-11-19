"""Actual fixed Root dirfd adapter for the reviewed replacement engine.

The two production callers supply their existing native-lock and complete census
checks. No path/UID/trust override is accepted from a CLI, settings or app input.
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable
from typing import Protocol, cast

from .lifecycle import _need
from .publication import _Groups, _PosixPublication, harden_root_process
from .replacement import MAX_INTENT_BYTES, ReplacementIntent, parse_intent
from .store import RootFileStore, RootNamespace, _name, stamp

_RECORD = re.compile(r'replacement-[a-f0-9]{64}(?:\.done)?\.json')
_TEMP = re.compile(r'\.qualification-[a-f0-9]{32}')
_ALLOWED = {'control':frozenset({'current.json','transaction.json','issuance.json','installation.json','identity.json'}),
            'evidence':frozenset({'review-qualification-installation.json'})}


class _Census(Protocol):
    def __call__(self, owned: tuple[ReplacementIntent,...]) -> object: ...


def validate_replacement_records(snapshot: object) -> set[str]:
    from .configuration import ConfigurationSnapshot
    assert isinstance(snapshot,ConfigurationSnapshot)
    result:set[str]=set()
    root=RootFileStore().control.path
    for path,node in snapshot.control.items():
        if _RECORD.fullmatch(root.joinpath(path).name) is None: continue
        _need(node.kind=='regular' and node.mode==0o640 and node.uid==0
              and node.gid==snapshot.managed_gid,'replacement_record_metadata')
        raw=snapshot.managed_contents.get(path)
        _need(raw is not None,'replacement_record_body')
        assert raw is not None
        name=root.joinpath(path).name
        if name.endswith('.done.json'):
            owner_name=name.removesuffix('.done.json')+'.json'
            owner=snapshot.managed_contents.get((root/owner_name).as_posix())
            _need(owner is not None,'replacement_owner_missing')
            assert owner is not None
            _need(raw==parse_intent(owner_name,owner).completion_raw,'replacement_completion_digest')
        else: parse_intent(name,raw)
        result.add(path)
    return result


def owned_replacement_view(snapshot: object, owned: tuple[ReplacementIntent,...]) -> object:
    """Remove only verified immutable-intent-owned transient nodes for projection."""
    from .configuration import ConfigurationSnapshot
    from .lifecycle import sha256
    _need(isinstance(snapshot,ConfigurationSnapshot),'replacement_snapshot')
    assert isinstance(snapshot,ConfigurationSnapshot)
    configuration,control,contents=dict(snapshot.configuration),dict(snapshot.control),dict(snapshot.managed_contents)
    for intent in owned:
        root=RootFileStore().control.path if intent.namespace=='control' else RootFileStore().evidence.path
        path=(root/intent.temporary).as_posix()
        nodes=control if intent.namespace=='control' else configuration
        node=nodes.get(path)
        _need(node is not None and node.kind=='regular' and node.mode==0o640 and node.uid==0
              and node.gid==snapshot.managed_gid and node.sha256==sha256(intent.new),'replacement_owned_inventory')
        if path in contents: _need(contents[path]==intent.new,'replacement_owned_inventory')
        nodes.pop(path);contents.pop(path,None)
    return ConfigurationSnapshot(configuration,control,contents,snapshot.units,snapshot.managed_gid)


def assert_replacement_delta(before: object, after: object, intent: ReplacementIntent) -> None:
    from .configuration import ConfigurationNode, ConfigurationSnapshot
    from .lifecycle import sha256
    assert isinstance(before,ConfigurationSnapshot) and isinstance(after,ConfigurationSnapshot)
    store=RootFileStore()
    root=store.control.path if intent.namespace=='control' else store.evidence.path
    wanted={(root/intent.target_leaf).as_posix():intent.new,
            (store.control.path/intent.name).as_posix():intent.raw,
            (store.control.path/intent.completion_name).as_posix():intent.completion_raw}
    old={**before.configuration,**before.control,**before.units}
    new={**after.configuration,**after.control,**after.units}
    for path,raw in wanted.items():
        expected=ConfigurationNode('regular',0o640,0,after.managed_gid,sha256(raw))
        _need(new.get(path)==expected,'replacement_publication_expected')
    changed={path for path in old.keys()|new.keys() if old.get(path)!=new.get(path)}
    _need(changed <= wanted.keys(),'replacement_publication_unexpected_delta')


class RootReplacementIO:
    def __init__(self, namespace: str, require_bound: Callable[[],None], census: _Census) -> None:
        _need(namespace in _ALLOWED,'replacement_namespace')
        self.namespace,self._require_bound,self._census = namespace,require_bound,census
        self.store=RootFileStore()
        self.target=self.store.control if namespace=='control' else self.store.evidence

    def require_held(self) -> None:
        harden_root_process()
        self._require_bound()  # Actual issuer or inherited parent two-lock validation.

    def validate_inventory(self, owned: tuple[ReplacementIntent,...]) -> object:
        self.require_held()
        return self._census(owned)

    def _read(self, root: RootNamespace, leaf: str, maximum: int) -> bytes | None:
        self.require_held()
        return root.read_optional(leaf, maximum=maximum)

    def read_records(self) -> tuple[tuple[str, bytes], ...]:
        """Read the immutable record set through one verified control directory."""
        self.require_held()
        control = self.store.control
        with control.held() as parent:
            names = sorted(name for name in os.listdir(parent) if _RECORD.fullmatch(name))
            records: list[tuple[str, bytes]] = []
            identities = {}
            for name in names:
                with control._leaf_at(parent, name, MAX_INTENT_BYTES) as fd:
                    records.append((name, control._read_bytes(fd, MAX_INTENT_BYTES)))
                    identities[name] = stamp(os.fstat(fd))
            _need(
                names == sorted(name for name in os.listdir(parent) if _RECORD.fullmatch(name))
                and all(identities[name] == stamp(os.stat(name, dir_fd=parent, follow_symlinks=False))
                        for name in names),
                'replacement_record_inventory_changed',
            )
            return tuple(records)

    def read_record(self, name: str) -> bytes | None:
        _need(_RECORD.fullmatch(name) is not None,'replacement_record_name')
        return self._read(self.store.control,name,MAX_INTENT_BYTES)

    def _create(self, root: RootNamespace, name: str, raw: bytes, *, identical: bool) -> None:
        self.require_held();_name(name)
        _need(0<len(raw)<=MAX_INTENT_BYTES,'replacement_write_size')
        import grp
        posix=cast(_PosixPublication,os)
        with root.held() as parent:
            fd=-1
            try:
                fd=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|posix.O_NOFOLLOW|posix.O_CLOEXEC,0o600,dir_fd=parent)
                posix.fchown(fd,0,cast(_Groups,grp).getgrnam('agent-hub').gr_gid);posix.fchmod(fd,0o640)
                offset=0
                while offset<len(raw):
                    count=os.write(fd,raw[offset:]);_need(count>0,'replacement_short_write');offset+=count
                os.fsync(fd)
            except FileExistsError:
                _need(identical and root.read(name,maximum=MAX_INTENT_BYTES)==raw,'replacement_record_conflict')
            finally:
                if fd>=0: os.close(fd)
            os.fsync(parent)

    def create_record(self, name: str, raw: bytes) -> None:
        _need(_RECORD.fullmatch(name) is not None,'replacement_record_name')
        if name.endswith('.done.json'):
            owner_name=name.removesuffix('.done.json')+'.json'
            owner_raw=self.read_record(owner_name)
            _need(owner_raw is not None,'replacement_owner_missing')
            assert owner_raw is not None
            intent=parse_intent(owner_name,owner_raw)
            _need(raw==intent.completion_raw,'replacement_completion_digest')
            _need(intent.namespace==self.namespace and self.read_target(intent.target_leaf)==intent.new
                  and self.read_temporary(intent.temporary) is None,'replacement_completed_target')
            # A restart-visible rename alone does not prove the target and its
            # directory survived a crash. Establish both before durable done.
            self._durable_leaf(self.store.control,intent.name,intent.raw,MAX_INTENT_BYTES)
            self._durable_leaf(self.target,intent.target_leaf,intent.new,131072)
        else: parse_intent(name,raw)
        self._create(self.store.control,name,raw,identical=True)
        self._audit()

    def read_target(self, leaf: str) -> bytes | None:
        _need(leaf in _ALLOWED[self.namespace],'replacement_target')
        return self._read(self.target,leaf,131072)

    def read_temporary(self, leaf: str) -> bytes | None:
        _need(_TEMP.fullmatch(leaf) is not None,'replacement_temporary_name')
        return self._read(self.target,leaf,131072)

    def has_temporary(self, leaves: tuple[str, ...]) -> bool:
        """Check completed names for absence without reopening their ancestors."""
        self.require_held()
        _need(all(_TEMP.fullmatch(leaf) is not None for leaf in leaves), 'replacement_temporary_name')
        with self.target.held() as parent:
            for leaf in leaves:
                try:
                    os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                return True
        return False

    def create_temporary(self, leaf: str, raw: bytes) -> None:
        _need(_TEMP.fullmatch(leaf) is not None,'replacement_temporary_name')
        owners=[]
        for name, owner_raw in self.read_records():
            if name.endswith('.done.json'): continue
            intent=parse_intent(name,owner_raw)
            if intent.namespace==self.namespace and intent.temporary==leaf:
                owners.append(intent)
        _need(len(owners)==1 and owners[0].new==raw,'replacement_temporary_owner')
        intent=owners[0]
        _need(self.read_record(intent.completion_name) is None,'replacement_completed_temporary')
        self._durable_leaf(self.store.control,intent.name,intent.raw,MAX_INTENT_BYTES)
        self._create(self.target,leaf,raw,identical=False)
        self._audit()

    def _audit(self) -> None:
        from .replacement import DurableReplacement
        self.validate_inventory(DurableReplacement(self).owned_temporaries())

    def _durable_leaf(self, root: RootNamespace, name: str, raw: bytes, maximum: int) -> None:
        with root.leaf(name,maximum=maximum) as fd:
            chunks=[]
            while part:=os.read(fd,65536): chunks.append(part)
            _need(b''.join(chunks)==raw,'replacement_durable_binding')
            os.fsync(fd)
        with root.held() as parent: os.fsync(parent)

    def commit_temporary(self, temporary: str, target: str, expected: bytes | None) -> None:
        self.require_held()
        _need(target in _ALLOWED[self.namespace] and _TEMP.fullmatch(temporary) is not None,'replacement_target')
        candidates=[]
        for name, raw in self.read_records():
            if name.endswith('.done.json'): continue
            intent=parse_intent(name,raw)
            if intent.namespace==self.namespace and intent.temporary==temporary and intent.target_leaf==target:
                candidates.append(intent)
        _need(len(candidates)==1,'replacement_temporary_owner')
        intent=candidates[0]
        _need(intent.expected==expected and self.read_temporary(temporary)==intent.new
              and self.read_target(target)==expected,'replacement_final_cas')
        self.require_held()
        with self.target.held() as parent:
            # Re-establish file+directory durability of a restart-visible intent
            # and temp, then recheck bytes/CAS inside the final pinned frame.
            self._durable_leaf(self.store.control,intent.name,intent.raw,MAX_INTENT_BYTES)
            self._durable_leaf(self.target,temporary,intent.new,131072)
            _need(self.read_target(target)==expected and self.read_temporary(temporary)==intent.new,'replacement_final_cas')
            os.replace(temporary,target,src_dir_fd=parent,dst_dir_fd=parent)
            os.fsync(parent)
        _need(self.read_target(target)==intent.new and self.read_temporary(temporary) is None,'replacement_final_readback')
        self._audit()
