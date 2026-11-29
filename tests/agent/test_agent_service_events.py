"""
Tests for the AgentService SSE event conversion.

The create_agent ToolNode invokes tools with the full tool-call shape, so
langchain 1.x answers with a ToolMessage: the on_tool_end event output is
a message (content already JSON-serialized), not the raw tool result the
previous hand-written tool node produced. Regression: json.dumps on the
message object crashed the whole stream.
"""

import json

from langchain_core.messages import ToolMessage

from gns3server.agent.gns3_copilot.agent_service import AgentService


def _service() -> AgentService:
    return AgentService(project_path="/tmp/does-not-exist-for-tests")


def test_tool_end_unwraps_the_tool_message_output() -> None:
    event = {
        "event": "on_tool_end",
        "name": "echo_test",
        "data": {"output": ToolMessage(content='{"echo": 1, "ok": true}', tool_call_id="c1", name="echo_test")},
    }

    chunk = _service()._convert_event_to_chunk(event, "s1")

    assert chunk == {
        "type": "tool_end",
        "tool_name": "echo_test",
        "tool_output": '{"echo": 1, "ok": true}',
        "session_id": "s1",
    }


def test_tool_end_block_list_content_is_json_serialized() -> None:
    output = ToolMessage(
        content=[{"type": "text", "text": "partial output"}],
        tool_call_id="c1",
        name="echo_test",
    )
    event = {"event": "on_tool_end", "name": "echo_test", "data": {"output": output}}

    chunk = _service()._convert_event_to_chunk(event, "s1")

    assert json.loads(chunk["tool_output"]) == [{"type": "text", "text": "partial output"}]


def test_tool_end_raw_dict_output_still_serialized() -> None:
    """Direct tool invocation shape (no tool-call input): raw result."""
    event = {"event": "on_tool_end", "name": "echo_test", "data": {"output": {"echo": 1}}}

    chunk = _service()._convert_event_to_chunk(event, "s1")

    assert json.loads(chunk["tool_output"]) == {"echo": 1}


def test_tool_start_keeps_the_empty_tool_call_id() -> None:
    event = {
        "event": "on_tool_start",
        "name": "echo_test",
        "data": {},
        "metadata": {"tool_call_id": None},
    }

    chunk = _service()._convert_event_to_chunk(event, "s1")

    assert chunk["tool_call_id"] == ""
