from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from agent_hub.qualification.lifecycle import QualificationUnavailable, _canonical, sha256
from agent_hub.qualification.provenance import VerifiedAncestry
from agent_hub.qualification.store import InstallationPolicy


def test_complete_inventory_rejects_missing_extra_changed_and_python_subset() -> None:
    from agent_hub.qualification.collector import validate_inventories
    resources = {'a.py': 'a'*64, 'b.json':'b'*64}
    deps = {'.venv/lib/python3.12/site-packages/x.py':'c'*64}
    config = {'/etc/agent-hub/server.env':'d'*64}
    policy = SimpleNamespace(resource_files=resources, source_files={'a.py':'a'*64},
        dependency_files=deps, configuration_files=config,
        identity=SimpleNamespace(source=sha256(_canonical({'a.py':'a'*64})), resources=sha256(_canonical(resources)),
            dependencies=sha256(_canonical(deps)), configuration=sha256(_canonical(config))))
    validate_inventories(cast(InstallationPolicy, policy), resources, resources, deps, config)
    for wrong in ({}, {**resources,'extra.py':'e'*64}, {**resources,'a.py':'f'*64}):
        with pytest.raises(QualificationUnavailable):
            validate_inventories(cast(InstallationPolicy, policy), wrong, resources, deps, config)
    policy.source_files = {}
    with pytest.raises(QualificationUnavailable):
        validate_inventories(cast(InstallationPolicy, policy), resources, resources, deps, config)


@pytest.mark.asyncio
async def test_plain_dict_or_borrowed_frame_cannot_be_root_collector_permit() -> None:
    from agent_hub.qualification.collector import NativeLiveCollector
    with pytest.raises(QualificationUnavailable, match='collector_root_frame_required'):
        await NativeLiveCollector(cast(InstallationPolicy, SimpleNamespace()),
            cast(VerifiedAncestry, SimpleNamespace())).collect(SimpleNamespace(epoch=1, policy_sha256='a'*64))


def test_policy_cannot_hide_missing_whole_site_package_tree() -> None:
    from agent_hub.qualification.collector import dependency_roots
    expected = ('.venv/lib/python3.12/site-packages', '.litellm-venv/lib/python3.12/site-packages')
    pins = {name+'/x.py':'a'*64 for name in expected}
    assert dependency_roots(pins) == expected
    for bad in ({'random/path':'a'*64}, {expected[0]+'/x.py':'a'*64}):
        with pytest.raises(QualificationUnavailable): dependency_roots(bad)
