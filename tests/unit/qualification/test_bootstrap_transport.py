"""Fixed installer transport ABI, synthetic subprocess only; never Root calls."""
from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from agent_hub.qualification import bootstrap, database_packet
from agent_hub.qualification.lifecycle import QualificationUnavailable


def test_inner_psql_inherits_exact_parent_tag_timeouts_and_process_group(monkeypatch: pytest.MonkeyPatch) -> None:
    tag = 'ah-install-bootstrap-' + str(os.getppid()) + '-' + 'a' * 24
    monkeypatch.setenv('PGAPPNAME', tag)
    calls: list[dict[str, Any]] = []

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append({'args': args, **kwargs})
        return SimpleNamespace(returncode=0, stdout=b'{"state":"ACTIVE"}\n')

    monkeypatch.setattr(subprocess, 'run', run)
    assert bootstrap._psql('agent_hub', b'SELECT 1;') == {'state': 'ACTIVE'}
    assert calls[0]['env']['PGAPPNAME'] == tag
    assert calls[0]['env']['PGCONNECT_TIMEOUT'] == '3'
    assert calls[0]['env']['PGOPTIONS'] == (
        '-c statement_timeout=60000ms -c lock_timeout=5000ms -c idle_in_transaction_session_timeout=65000ms')
    assert calls[0]['timeout'] == 75 and calls[0]['start_new_session'] is False
    assert '-w' in calls[0]['args']


@pytest.mark.parametrize('tag', ['', 'unowned', 'ah-install-bootstrap-999999999-' + 'a' * 24,
    'ah-install-setup-' + str(os.getppid()) + '-' + 'a' * 24])
def test_wrong_parent_tag_never_spawns(tag: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('PGAPPNAME', tag)
    calls: list[object] = []
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: calls.append(a))
    with pytest.raises(QualificationUnavailable, match='bootstrap_parent_pg_tag'):
        bootstrap._psql('agent_hub', b'SELECT 1;')
    assert not calls


def test_privileged_packet_timeouts_are_set_before_the_first_lock() -> None:
    sql = database_packet._begin('postgres')
    for setting in ("SET LOCAL statement_timeout='60000ms';",
        "SET LOCAL lock_timeout='5000ms';", "SET LOCAL idle_in_transaction_session_timeout='65000ms';"):
        assert setting in sql
        assert sql.index(setting) < sql.index('pg_advisory_xact_lock')


def test_bad_tag_rejected_before_packet_parse_recovery_or_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('PGAPPNAME', 'wrong')
    monkeypatch.setattr(bootstrap, 'require_parent_deployment_fds', lambda *a, **kw: None)
    with pytest.raises(QualificationUnavailable, match='bootstrap_parent_pg_tag'):
        bootstrap.install_qualification(b'invalid packet must not be parsed', issuer_fd=1, identity_fd=2)
