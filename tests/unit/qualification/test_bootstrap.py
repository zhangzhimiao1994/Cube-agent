from __future__ import annotations

import pytest

from agent_hub.qualification.lifecycle import QualificationUnavailable


def test_bootstrap_requires_actual_parent_kernel_fds_before_any_packet_or_secret_read() -> None:
    from agent_hub.qualification.bootstrap import install_qualification
    with pytest.raises(QualificationUnavailable):
        install_qualification(b'not even parsed', issuer_fd=-1, identity_fd=-1)


def test_kernel_fence_is_not_a_json_boolean_or_descriptor_number() -> None:
    from agent_hub.qualification.bootstrap import require_parent_deployment_fds
    with pytest.raises(QualificationUnavailable):
        require_parent_deployment_fds(-1, -1)
