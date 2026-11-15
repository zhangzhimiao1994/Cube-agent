"""Root installer support-byte loader. Caller first validates its actual packet.

This file itself belongs in that packet's pinned support manifest. It imports
no current app, writes no sys.path and executes only the complete pinned byte
closure in a private module namespace. There is no callable/no-op fallback.
"""

from __future__ import annotations

import hashlib
import sys
import types
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from typing import cast

DEPLOYMENT_CLOSURE = (
    "lifecycle.py",
    "store.py",
    "barrier.py",
    "locking.py",
    "publication.py",
    "deployment.py",
)


def load_deployment_fence(
    sources: Mapping[str, bytes], expected_pins: Mapping[str, str]
) -> Callable[[], AbstractContextManager[object]]:
    if set(sources) != set(expected_pins) or set(sources) != set(DEPLOYMENT_CLOSURE):
        raise ValueError("qualification_support_closure")
    for name in DEPLOYMENT_CLOSURE:
        raw = sources[name]
        if (
            type(raw) is not bytes
            or not raw
            or len(raw) > 1_048_576
            or hashlib.sha256(raw).hexdigest() != expected_pins[name]
        ):
            raise ValueError("qualification_support_closure")
    digest = hashlib.sha256(
        b"".join(name.encode() + b"\0" + sources[name] for name in DEPLOYMENT_CLOSURE)
    ).hexdigest()
    package = "_root_qualification_support_" + digest
    # No ambient path import: every dependency is compiled from the checked
    # bytes above, including when a process has a different app installed.
    if package not in sys.modules:
        root = types.ModuleType(package)
        root.__path__ = []
        sys.modules[package] = root
        try:
            for name in DEPLOYMENT_CLOSURE:
                qualified = package + "." + name.removesuffix(".py")
                module = types.ModuleType(qualified)
                module.__package__ = package
                module.__file__ = "<root-reviewed-support:" + digest + "/" + name + ">"
                sys.modules[qualified] = module
                exec(compile(sources[name], module.__file__, "exec"), module.__dict__)  # noqa: S102
        except BaseException:
            for name in DEPLOYMENT_CLOSURE:
                sys.modules.pop(package + "." + name.removesuffix(".py"), None)
            sys.modules.pop(package, None)
            raise
    return cast(
        Callable[[], AbstractContextManager[object]],
        sys.modules[package + ".deployment"].__dict__["deployment_identity_fence"],
    )
