"""Root-pinned original receipt chain; never run old collector/once entrypoints."""
from __future__ import annotations

import sys
import types
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, cast

from .lifecycle import QualificationUnavailable, _digest, _need, _object, sha256
from .store import CONTROL_DIRECTORY, InstallationPolicy, RootNamespace


class ProofRepository(Protocol):
    def code(self, name: str) -> bytes: ...
    def blob(self, digest: str) -> bytes: ...


class RootProofRepository:
    def __init__(self, policy: InstallationPolicy) -> None:
        self.policy = policy
        self.code_root = RootNamespace(CONTROL_DIRECTORY / "code")
        self.data_root = RootNamespace(CONTROL_DIRECTORY / "proofs")
    def code(self, name: str) -> bytes:
        _need(name in self.policy.issuer_code, "unapproved_issuer_code")
        return self.code_root.read(name, maximum=4_000_000, expected_sha256=self.policy.issuer_code[name])
    def blob(self, digest: str) -> bytes:
        _digest(digest)
        return self.data_root.read(digest + ".blob", maximum=4_000_000, expected_sha256=digest)


class _Leaf:
    def __init__(self, repository: ProofRepository, name: str) -> None:
        self.repository, self.name = repository, name
    def read_bytes(self) -> bytes:
        return self.repository.code(self.name)
    def __fspath__(self) -> str:
        return str(CONTROL_DIRECTORY / "code" / self.name)
    def __str__(self) -> str:
        return self.__fspath__()


class _CodeRoot:
    def __init__(self, repository: ProofRepository) -> None:
        self.repository = repository
    def __truediv__(self, name: str) -> _Leaf:
        _need(type(name) is str and "/" not in name and "\\" not in name and name.endswith(".py"), "issuer_code_name")
        return _Leaf(self.repository, name)


@dataclass(frozen=True, slots=True)
class VerifiedAncestry:
    request: Mapping[str, Any]
    source: Mapping[str, Any]
    proofs: Mapping[str, Any]
    observation: Mapping[str, Any]
    normal: types.ModuleType
    original: types.ModuleType


class OriginalChainVerifier:
    """Verify source/review/native actual facts without rendering qualification."""
    def __init__(self, repository: ProofRepository, policy: InstallationPolicy) -> None:
        self.repository, self.policy = repository, policy
        self.modules: dict[str, types.ModuleType] = {}
        self.aliases: Mapping[str, str] = {}

    def _pin_bytes(self, spec: Mapping[str, Any]) -> bytes:
        _need(type(spec) is dict and set(spec) == {"path", "sha256"}, "artifact_descriptor")
        digest = _digest(spec["sha256"])
        _need(digest in self.aliases and spec["path"] == self.aliases[digest], "artifact_alias")
        raw = self.repository.blob(digest)
        _need(0 < len(raw) <= 4_000_000 and sha256(raw) == digest, "artifact_digest")
        return raw

    def _module(self, path: Any, expected: str) -> types.ModuleType:
        name = path.name
        _need(name in self.policy.issuer_code and self.policy.issuer_code[name] == _digest(expected), "issuer_code_pin")
        if expected in self.modules:
            return self.modules[expected]
        raw = self.repository.code(name)
        _need(sha256(raw) == expected, "issuer_code_bytes")
        module = types.ModuleType("_approved_qualification_" + expected + "_" + format(id(self), "x"))
        module.__file__ = str(CONTROL_DIRECTORY / "code" / name)
        # The normal installation authorizes this CODE map. Data artifacts can
        # never select executable bytes. Only existing pure validator functions
        # are invoked; no server/main/once function is called.
        sys.modules[module.__name__] = module
        try:
            exec(compile(raw, module.__file__, "exec"), module.__dict__)  # noqa: S102
        except BaseException:
            sys.modules.pop(module.__name__, None)
            raise
        self.modules[expected] = module
        module.__dict__["ROOT"] = _CodeRoot(self.repository)
        module.__dict__["pinned_module"] = self._module
        if hasattr(module, "pin_bytes"):
            module.__dict__["pin_bytes"] = self._pin_bytes
        return module

    def verify(self) -> VerifiedAncestry:
        """Original immutable historical first-install chain, guards unchanged."""
        return self._verify(historical=True)

    def verify_native(self) -> VerifiedAncestry:
        """New Root installation protocol's native prerequisite, not authority.

        Actual installation FS/config/PG attestation and issuer publication are
        mandatory in bootstrap. This never treats old idle observations as live.
        """
        return self._verify(historical=False)

    def verify_installed(self) -> VerifiedAncestry:
        """Native template plus immutable actual Root installation result.

        Genesis expiry/idle observation is history, never current authority.
        Current admission still needs a fresh live collector, current manifest,
        actual locks, current DB epoch and a newly issued unexpired record.
        """
        from .configuration import MAX_INSTALLATION_RESULT_BYTES, parse_installation_result
        from .lifecycle import _canonical
        from .store import RootFileStore, validate_policy_derivation
        prerequisite=self.verify_native()
        store=RootFileStore()
        base,base_sha=store.installation()
        validate_policy_derivation(base,self.policy)
        head=_object(store.control.read('installation.json',maximum=16384),16384)
        raw=store.control.read('installation-result.json',maximum=MAX_INSTALLATION_RESULT_BYTES)
        result=parse_installation_result(raw)
        _need(head.get('phase')=='COMMITTED' and head.get('policy_sha256')==base_sha
              and head.get('result_sha256')==sha256(raw)
              and all(result.get(key)==head.get(key) for key in ('request_sha256','policy_sha256','epoch')),
              'root_installed_result_binding')
        request=cast(dict[str,Any],result['issued_request'])
        allowed={'artifacts','valid_until','observation','release_receipt','provider_reference'}
        _need(set(request)==set(prerequisite.request)
              and all(request[key]==prerequisite.request[key] for key in request if key not in allowed),
              'root_installed_native_template_changed')
        artifacts=request['artifacts']
        _need(type(artifacts) is dict,'root_installed_artifacts')
        self.aliases=cast(dict[str,str],artifacts)
        source,_review,proofs=prerequisite.normal.chain(request,prerequisite.original)
        _need(source==prerequisite.source and proofs==prerequisite.proofs,'root_installed_native_changed')
        observation=cast(dict[str,Any],result['observation'])
        prerequisite.original.require_field_observation(observation)
        _need(prerequisite.normal.value(request['observation'],artifacts,prerequisite.original)==observation,
              'root_installed_observation_digest')
        candidate=observation['plan_candidate']
        _need(candidate['source_sha256']==base.identity.runtime
              and candidate['installed_package_sha256']==base.identity.resources
              and candidate['tenant_id']==str(base.tenant_id) and candidate['release_path']==str(base.release),
              'root_installed_source_changed')
        records=cast(dict[str,Any],result['records'])
        contracts=records['evidence']['billing_contracts']
        ordered=sorted(contracts,key=lambda item:(item['tenant_id'],item['deployment_id']))
        _need(sha256(_canonical(ordered))==base.identity.provider_contracts,
              'root_installed_provider_envelope_changed')
        return VerifiedAncestry(request,source,proofs,observation,prerequisite.normal,prerequisite.original)

    def _verify(self, *, historical: bool) -> VerifiedAncestry:
        try:
            pins = self.policy.provenance_files
            request_digest = _digest(pins["issuer-request.json"])
            raw = self.repository.blob(request_digest)
            _need(sha256(raw) == request_digest, "issuer_request_digest")
            request = _object(raw, 4_000_000)
            aliases = request.get("artifacts")
            _need(type(aliases) is dict and 0 < len(aliases) <= 10000, "artifact_map")
            for digest, label in cast(dict[str, object], aliases).items():
                _digest(digest)
                _need(type(label) is str and 0 < len(label) <= 4096 and all(ord(c) >= 32 for c in label), "artifact_label")
            self.aliases = cast(Mapping[str, str], aliases)
            normal = self._module(_Leaf(self.repository, "normal_issuer.py"), self.policy.issuer_code["normal_issuer.py"])
            for key, name in (("source_index", "source-index.json"), ("review_index", "review-index.json"), ("native_index", "native-index.json")):
                _need(normal.BINDINGS[key] == pins[name] and request[key] == {"sha256": pins[name]}, "root_current_index")
            _need(normal.BINDINGS["revision"] == request["revision"] == self.policy.revision, "root_current_revision")
            original = self._module(_Leaf(self.repository, "review_activation_evidence.py"), normal.LEGACY_SHA)
            source, _review, proofs = normal.chain(request, original)
            _need(source["runtime_source_sha256"] == self.policy.identity.runtime, "root_current_runtime")
            checks = original.coverage_status(normal.mapping(proofs), proofs)
            modes = original.mode_review_coverage(proofs, source["runtime_source_sha256"])
            _need(all(row["status"] == "mapped" for row in checks.values())
                  and all(row["status"] == "observed" for row in modes.values()), "root_actual_native_incomplete")
            # This is immutable FIRST-INSTALL ANCESTRY, not a fresh online
            # observation. Its original idle gate is neither removed nor replayed.
            if historical:
                blockers, observation = normal.field_blockers(request, source, original)
                _need(not blockers and observation is not None, "root_bootstrap_unverified")
            else:
                _need(request['provider_contract_accepted'] is True
                      and request['official_research'] == {'sha256': normal.RESEARCH_SHA}, 'root_provider_contract_unverified')
                research = normal.value(request['official_research'], request['artifacts'], original)
                _need(research['official_base'] == 'https://api.deepseek.com'
                      and research['configured_model'] == 'deepseek-v4-flash'
                      and research['resolved_model'] == 'DeepSeek-V4.1-Flash-1017'
                      and research['conservative_context_ceiling'] == 1048576
                      and research['conservative_output_ceiling'] == 393216
                      and research['pricing_peak_usd_per_million'] == {'input_cache_miss':'0.3','output':'1.2'}
                      and research['total_context_includes_input_and_generated'] is True
                      and research['responses']['output_usage_includes_reasoning'] is True,
                      'root_provider_contract_unverified')
                observation = {}
            return VerifiedAncestry(request, source, proofs, observation, normal, original)
        except QualificationUnavailable:
            raise
        except Exception:  # noqa: BLE001 - finite projection, never expose receipt/source/message bodies.
            raise QualificationUnavailable("root_provenance_unverified") from None
