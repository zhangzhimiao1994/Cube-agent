"""Read-only broker-compatible consumer using the ORIGINAL evidence validator.

A production root-anchored store/factory must be independently reviewed and
installed before wiring this into build_review_broker. No environment fallback,
file writer, issuer, credential reader or process restart exists here.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from agent_hub.runtime.review_assembly import (
    VerifiedReviewActivation,
    _parse_verified_server_review_evidence,
)

from .lifecycle import (
    Identity,
    QualificationUnavailable,
    ReloadingSource,
    _digest,
    _need,
    _utc,
    sha256,
)


class PinnedFileStore(Protocol):
    """Root-only namespace; anchored bounded reads and immutable digest leaves.

    Root ownership, non-writable ancestors, O_NOFOLLOW/dirfd, identity/race and
    size checks are required of the store. An arbitrary application Path reader
    does NOT implement this security contract even if its method names match.
    """

    evidence_directory: Path

    def read_manifest(self) -> bytes: ...
    def read_evidence(self, sha256: str) -> bytes: ...
    def evidence_path(self, sha256: str) -> Path: ...


class BrokerEvidenceSource:
    def __init__(
        self,
        store: PinnedFileStore,
        *,
        policy_sha256: str,
        identity: Identity,
        max_lifetime_seconds: int,
    ) -> None:
        self._store, self._identity = store, identity
        self._reader = ReloadingSource(
            store,
            policy_sha256=policy_sha256,
            identity=identity,
            max_lifetime_seconds=max_lifetime_seconds,
            verify_evidence=self._verify_at,
        )

    def _path(self, digest: str) -> Path:
        _digest(digest)
        path = self._store.evidence_path(digest)
        root = self._store.evidence_directory
        _need(
            root.is_absolute()
            and ".." not in root.parts
            and path.parent == root
            and path.name == "review-evidence-" + digest + ".json",
            "evidence_namespace",
        )
        return path

    def _verify_at(self, raw: bytes, valid_at: datetime) -> VerifiedReviewActivation:
        digest = sha256(raw)
        # Parse the exact bytes already read through the root-anchored fd.
        # Never reopen a full path between owner checks and proof parsing.
        result = _parse_verified_server_review_evidence(
            raw, self._path(digest), expected_sha256=digest, valid_at=valid_at
        )
        _need(
            result.source_sha256 == self._identity.runtime
            and result.contracts_sha256 == self._identity.provider_contracts,
            "qualification_identity_changed",
        )
        return result

    def current(self) -> VerifiedReviewActivation:
        return (
            self._reader.current()
        )  # Real UTC is internal; callers cannot backdate it.

    def admitted(
        self, binding: Mapping[str, object], *, admitted_at: datetime
    ) -> VerifiedReviewActivation:
        # This historical path MUST only be called after the broker has verified
        # the immutable original pool/profile seal, exactly as the current broker.
        _utc(admitted_at)
        _need(admitted_at <= datetime.now(UTC), "admitted_time")
        _need(
            set(binding)
            == {
                "record_reference",
                "evidence_sha256",
                "valid_until",
                "source_sha256",
                "contracts_sha256",
            },
            "admitted_binding",
        )
        try:
            digest = _digest(binding["evidence_sha256"])
            _need(
                binding["record_reference"] == str(self._path(digest)),
                "admitted_namespace",
            )
            raw = self._store.read_evidence(digest)
            _need(
                type(raw) is bytes and 0 < len(raw) <= 131072 and sha256(raw) == digest,
                "admitted_digest",
            )
            result = self._verify_at(raw, admitted_at)
            _need(result.binding() == binding, "admitted_binding_changed")
            return result
        except QualificationUnavailable:
            raise
        except Exception:  # noqa: BLE001 - finite projection; original error bodies are private.
            raise QualificationUnavailable("admitted_evidence_invalid") from None
