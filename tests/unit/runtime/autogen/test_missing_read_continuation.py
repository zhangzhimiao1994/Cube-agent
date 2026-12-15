"""A scoped missing-file observation must not poison live or recovered discussion history."""

import pytest

from agent_hub.runtime.autogen.engineering_continuation import (
    ENGINEERING_CONTINUATION_POLICY,
    draft_action,
    writer_can_continue,
)
from agent_hub.runtime.contracts import JsonValue
from tests.unit.runtime.autogen.test_draft_action_progress import (
    ALLOWED,
    append,
    draft_case,
    result,
)

MISSING: dict[str, JsonValue] = {
    "path": "tests/ledger.test.cjs",
    "status": "not_found",
    "error_code": "workspace.file_not_found",
    "truncated": False,
}
READERS = ("workspace.read", "workspace_read", "read_context")
TOOLS = {"implementer": (*ALLOWED["implementer"], *READERS, "workspace.list")}


@pytest.mark.parametrize("reader", READERS)
def test_missing_file_survives_writer_selection_and_repair_replay(reader: str) -> None:
    ctx, rows, artifacts = draft_case()
    ctx = ctx.model_copy(update={"routing_decision": {
        **ctx.routing_decision, ENGINEERING_CONTINUATION_POLICY: 1,
    }})
    append(ctx, rows, artifacts, result(reader, MISSING))
    assert not writer_can_continue(ctx, "implementer", rows, artifacts, TOOLS)
    append(ctx, rows, artifacts, result(reader, {
        "path": "package.json", "text": "{}", "truncated": False,
    }))
    assert writer_can_continue(ctx, "implementer", rows, artifacts, TOOLS)
    assert draft_action(ctx, tuple(rows), tuple(artifacts), TOOLS) is None
    append(ctx, rows, artifacts, result("workspace.write_text", {
        "path": "tests/ledger.test.cjs", "sha256": "a" * 64, "size_bytes": 120,
    }))
    assert writer_can_continue(ctx, "implementer", rows, artifacts, TOOLS)


@pytest.mark.parametrize("malformed", [
    {**MISSING, "text": "pretend success"}, {**MISSING, "path": "../secret"},
    {**MISSING, "error_code": "workspace.denied"}, {**MISSING, "truncated": True},
    {"path": "missing.cjs"},
])
def test_invalid_read_still_blocks_continuation(malformed: dict[str, JsonValue]) -> None:
    ctx, rows, artifacts = draft_case()
    ctx = ctx.model_copy(update={"routing_decision": {
        **ctx.routing_decision, ENGINEERING_CONTINUATION_POLICY: 1,
    }})
    append(ctx, rows, artifacts, result("workspace.read", malformed))
    with pytest.raises(ValueError):
        draft_action(ctx, rows, artifacts, TOOLS)
