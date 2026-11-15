"""Explicit external historical data; never production qualification."""
from __future__ import annotations

import os
from pathlib import Path

import pytest


def archive_directory() -> Path:
    value = os.environ.get("AGENT_HUB_TEST_QUALIFICATION_ARCHIVE")
    if not value:
        message = "external historical qualification archive is not configured"
        if os.environ.get("AGENT_HUB_REQUIRE_QUALIFICATION_ARCHIVE") == "1":
            pytest.fail(message)
        pytest.skip(message)
    root = Path(value)
    if not root.is_absolute() or not root.is_dir():
        pytest.fail("configured historical qualification archive must be an existing absolute directory")
    return root


class ArchiveDirectory:
    """Resolve only on use so unrelated pure tests remain collectible."""

    def __truediv__(self, child: str) -> Path:
        return archive_directory() / child


ARCHIVE = ArchiveDirectory()
