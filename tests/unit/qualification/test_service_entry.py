from __future__ import annotations

import pytest

from agent_hub.qualification.lifecycle import QualificationUnavailable


def test_secret_parser_returns_only_single_database_url_and_never_executes_shell() -> None:
    from agent_hub.qualification.service import database_url
    secret = b'OTHER_TOKEN="do-not-project"\nAGENT_HUB_DATABASE_URL="postgresql+asyncpg://app:hidden@127.0.0.1/db"\n'
    url = database_url(secret)
    assert url.username == 'app' and url.host == '127.0.0.1'
    assert 'OTHER_TOKEN' not in str(url)
    for raw in (b'', secret+secret, b'AGENT_HUB_DATABASE_URL=$(cat /secret)', b'AGENT_HUB_DATABASE_URL=https://external/'):
        with pytest.raises(QualificationUnavailable): database_url(raw)


def test_entry_is_inert_by_default_and_never_accepts_scope_or_expiry_override(capsys: pytest.CaptureFixture[str]) -> None:
    from agent_hub.qualification.service import main
    assert main([]) == 0
    assert 'INERT' in capsys.readouterr().out
    for args in (['--nonce','new'], ['--expiry','tomorrow'], ['--root-once']):
        with pytest.raises(SystemExit): main(args)


def test_unit_does_not_read_secret_environment_before_nondump() -> None:
    from agent_hub.qualification.service import SERVICE_UNIT, TIMER_UNIT
    assert 'EnvironmentFile' not in SERVICE_UNIT
    assert '--maintain' in SERVICE_UNIT and 'User=root' in SERVICE_UNIT
    assert 'OnUnitActiveSec=60s' in TIMER_UNIT
