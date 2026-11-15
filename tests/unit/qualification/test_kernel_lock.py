from __future__ import annotations

import importlib
import multiprocessing
import os
from pathlib import Path
from typing import Any

import pytest


def api() -> Any:
    try:
        return importlib.import_module("agent_hub.qualification.locking")
    except ModuleNotFoundError:
        pytest.fail("cross-process kernel fence is missing")


def contender(path: str, exclusive: bool, output: Any) -> None:
    from agent_hub.qualification.locking import KernelLease

    fd = os.open(path, os.O_RDONLY)
    try:
        lease = KernelLease(fd, exclusive=exclusive, timeout_seconds=0.15)
        try:
            lease.acquire()
            output.put("acquired")
            lease.release()
        except ValueError:
            output.put("blocked")
    finally:
        os.close(fd)


@pytest.mark.parametrize(
    "held_exclusive,other_exclusive,expected",
    [
        (False, False, "acquired"),
        (False, True, "blocked"),
        (True, False, "blocked"),
        (True, True, "blocked"),
    ],
)
def test_actual_processes_share_or_exclude_same_inode(
    tmp_path: Path,
    held_exclusive: bool,
    other_exclusive: bool,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = api()
    path = tmp_path / "kernel.lock"
    path.write_bytes(b"1")
    # spawn restores the parent's sys.path before unpickling this target. Use
    # the actual pytest module name, which can differ across collection modes.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[len(__name__.split(".")) - 1]))
    monkeypatch.syspath_prepend(str(Path(q.__file__).resolve().parents[2]))
    fd = os.open(path, os.O_RDONLY)
    lease = q.KernelLease(fd, exclusive=held_exclusive, timeout_seconds=0.5)
    lease.acquire()
    ctx = multiprocessing.get_context("spawn")
    output = ctx.Queue()
    child = ctx.Process(target=contender, args=(str(path), other_exclusive, output))
    try:
        child.start()
        child.join(8)
        assert not child.is_alive()
        assert child.exitcode == 0 and output.get(timeout=1) == expected
    finally:
        if child.is_alive():
            child.terminate()
            child.join(2)
        lease.release()
        os.close(fd)
        output.close()
    # A completed holder releases the native lock, not only a Python flag.
    output = ctx.Queue()
    child = ctx.Process(target=contender, args=(str(path), True, output))
    child.start()
    child.join(8)
    try:
        assert not child.is_alive() and child.exitcode == 0 and output.get(timeout=1) == "acquired"
    finally:
        if child.is_alive():
            child.terminate()
            child.join(2)
        output.close()


def test_fence_timeout_is_finite_and_has_no_private_error_body(tmp_path: Path) -> None:
    q = api()
    path = tmp_path / "kernel.lock"
    path.write_bytes(b"1")
    for timeout in [True, 0, -1, float("inf")]:
        with pytest.raises(ValueError):
            q.KernelLease(0, exclusive=True, timeout_seconds=timeout)
