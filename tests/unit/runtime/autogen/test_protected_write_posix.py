"""A frozen check is a tool rejection, not an implementation edit or a lost run."""
import json
import os
from pathlib import Path

import pytest
from autogen_core import CancellationToken

from agent_hub.runtime.autogen.adapter import _ExecutionObservationError
from agent_hub.runtime.autogen.engineering_delivery import (
    engineering_progress,
    engineering_work_progress,
)
from tests.unit.runtime.autogen.test_original_python_failure_continuation_c6 import (
    TOOLS,
    actual_chain,
)


@pytest.mark.skipif(os.name != 'posix', reason='project baseline requires POSIX directory descriptors')
async def test_rejected_write_keeps_failed_verification_and_replays_without_a_write(tmp_path: Path) -> None:
    context, durable, failure, executor, tool = await actual_chain(tmp_path)
    writer = tool('workspace.write_text')
    arguments = {'path': 'pyproject.toml', 'content': 'never store this text'}
    checks = len(executor.calls)
    credits = engineering_work_progress(context, tool_entries=durable.tool_entries,
        artifacts=durable.artifacts, allowed_tools=TOOLS)
    with pytest.raises(_ExecutionObservationError) as error:
        await writer.run_json(arguments, CancellationToken(), call_id='protected')
    observation = json.loads(str(error.value))
    assert observation['protected_write_rejection'] == str(failure.id)
    assert 'editable_paths' in observation['message']
    assert arguments['content'] not in str(error.value)
    assert durable.tool_entries[-1]['status'] == 'failed'
    progress = engineering_progress(context, tool_entries=durable.tool_entries,
        artifacts=durable.artifacts, allowed_tools=TOOLS)
    assert not progress.uncertain and progress.verification_failed_current and not progress.has_writes
    assert credits == engineering_work_progress(context, tool_entries=durable.tool_entries,
        artifacts=durable.artifacts, allowed_tools=TOOLS)
    before = len(durable.artifacts)
    durable._tool_cursor -= 1
    with pytest.raises(_ExecutionObservationError) as replayed:
        await writer.run_json(arguments, CancellationToken(), call_id='protected')
    assert str(replayed.value) == str(error.value)
    assert len(durable.artifacts) == before and len(executor.calls) == checks
