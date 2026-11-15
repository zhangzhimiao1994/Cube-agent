"""The installed fingerprint must name its complete frozen product closure."""
from __future__ import annotations

import ast
import hashlib
import inspect
import textwrap
from pathlib import Path

from agent_hub.runtime import review_assembly


def test_runtime_fingerprint_has_literal_complete_qualification_inventory() -> None:
    function = ast.parse(textwrap.dedent(inspect.getsource(review_assembly.runtime_source_fingerprint)))
    assignment = next(node for node in ast.walk(function) if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == 'files' for target in node.targets))
    files = ast.literal_eval(assignment.value)
    assert isinstance(files, tuple) and len(files) == len(set(files))
    root = Path(review_assembly.__file__).parent.parent
    actual = {path.relative_to(root).as_posix() for path in (root / 'qualification').glob('*.py')}
    assert {name for name in files if name.startswith('qualification/')} == actual
    assert len(files) - len(actual) == 97
    assert not any(isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name)
        and node.target.id == 'files' for node in ast.walk(function))
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode() + b'\0' + hashlib.sha256((root / name).read_bytes()).digest())
    assert review_assembly.runtime_source_fingerprint() == digest.hexdigest()
