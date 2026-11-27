"""Private npm output admitted by a source-bound original-project verification."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_hub.runtime.contracts import JsonValue

_PATH = 'package-lock.json'
_MAX_BYTES = 128 * 1024
_ERROR = 'verified npm lockfile is invalid'


@dataclass(frozen=True, slots=True)
class NodeLockfile:
    data: bytes
    sha256: str

    @classmethod
    def from_payload(cls, value: object) -> NodeLockfile:
        if (not isinstance(value, Mapping) or set(value) != {'schema_version', 'sha256', 'data_base64'}
                or type(value['schema_version']) is not int or value['schema_version'] != 1):
            raise ValueError(_ERROR)
        encoded, digest = value['data_base64'], value['sha256']
        if (type(encoded) is not str or not 0 < len(encoded) <= ((_MAX_BYTES + 2) // 3) * 4
                or type(digest) is not str or re.fullmatch(r'[0-9a-f]{64}', digest) is None):
            raise ValueError(_ERROR)
        try:
            data = base64.b64decode(encoded, validate=True)
            lock = json.loads(data, object_pairs_hook=_unique_keys, parse_constant=_nonfinite_value)
        except (ValueError, binascii.Error, RecursionError) as error:
            raise ValueError(_ERROR) from error
        if (not 0 < len(data) <= _MAX_BYTES or base64.b64encode(data).decode('ascii') != encoded
                or hashlib.sha256(data).hexdigest() != digest or not isinstance(lock, dict)
                or type(lock.get('lockfileVersion')) is not int or lock['lockfileVersion'] != 3
                or not isinstance(lock.get('packages'), dict) or not isinstance(lock['packages'].get(''), dict)):
            raise ValueError(_ERROR)
        return cls(data, digest)

    def to_payload(self) -> Mapping[str, JsonValue]:
        return {'schema_version': 1, 'sha256': self.sha256, 'data_base64': base64.b64encode(self.data).decode('ascii')}

    def append_to(self, bundle: Path, *, max_file_bytes: int, max_bundle_bytes: int, max_bundle_files: int) -> None:
        with zipfile.ZipFile(bundle, 'a', compression=zipfile.ZIP_DEFLATED) as archive:
            entries = archive.infolist()
            if (any(entry.filename.casefold() in {_PATH, 'npm-shrinkwrap.json'} for entry in entries)
                    or len(entries) >= max_bundle_files or len(self.data) > max_file_bytes
                    or sum(entry.file_size for entry in entries) + len(self.data) > max_bundle_bytes):
                raise ValueError(_ERROR)
            archive.writestr(_PATH, self.data)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError(_ERROR)
    return values


def _nonfinite_value(_: str) -> None:
    raise ValueError(_ERROR)
