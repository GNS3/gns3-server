"""
Tests for the tool call streaming accumulator content handling.

Anthropic streaming chunks carry text as a list of content blocks instead
of a plain string; the chunks yielded to the SSE layer must contain str
content or the route drops them (ChatResponse.content is Optional[str]).
"""

from typing import Any

from langchain_core.messages import AIMessageChunk

from gns3server.agent.gns3_copilot.utils.tool_call_stream import ToolCallStreamAccumulator


def _stream_event(chunk: AIMessageChunk) -> dict[str, Any]:
    return {"event": "on_chat_model_stream", "data": {"chunk": chunk}, "metadata": {}}


def test_plain_text_content_passes_through() -> None:
    accumulator = ToolCallStreamAccumulator()
    chunks = accumulator.process_event(_stream_event(AIMessageChunk(content="hello")))

    assert chunks == [{"type": "content", "content": "hello", "message_id": None}]


def test_content_block_list_is_flattened_to_text() -> None:
    """The langchain block format must not leak into the str-typed chunk."""
    accumulator = ToolCallStreamAccumulator()
    chunk = AIMessageChunk(
        content=[
            {"text": "Hello ", "type": "text", "index": 0},
            {"text": "world", "type": "text", "index": 0},
        ]
    )
    chunks = accumulator.process_event(_stream_event(chunk))

    assert chunks == [{"type": "content", "content": "Hello world", "message_id": None}]


def test_chunk_without_text_emits_nothing() -> None:
    """Empty text blocks (e.g. thinking with display omitted) stay hidden."""
    accumulator = ToolCallStreamAccumulator()
    chunk = AIMessageChunk(content=[{"text": "", "type": "text", "index": 0}])
    chunks = accumulator.process_event(_stream_event(chunk))

    assert chunks == []


def test_tool_call_id_is_tracked_per_tool_name() -> None:
    """The tool_call id is only in the streamed chunks, not in the
    on_tool_start/end event metadata — stream_chat recovers it from here to
    put the real id on the tool_start/tool_end SSE chunks."""
    accumulator = ToolCallStreamAccumulator()

    start = AIMessageChunk(
        content="",
        tool_calls=[{"name": "node_start", "args": {}, "id": "call_1", "type": "tool_call"}],
        tool_call_chunks=[{"name": "node_start", "args": "", "id": "call_1", "index": 0, "type": "tool_call_chunk"}],
    )
    accumulator.process_event(_stream_event(start))

    assert accumulator.tool_call_id_for("node_start") == "call_1"
    assert accumulator.tool_call_id_for("node_list") == ""  # unknown tool name


def test_latest_id_wins_for_repeated_tool_name() -> None:
    accumulator = ToolCallStreamAccumulator()
    for call_id in ("call_1", "call_2"):
        chunk = AIMessageChunk(
            content="",
            tool_calls=[{"name": "node_start", "args": {}, "id": call_id, "type": "tool_call"}],
            tool_call_chunks=[{"name": "node_start", "args": "", "id": call_id, "index": 0, "type": "tool_call_chunk"}],
        )
        accumulator.process_event(_stream_event(chunk))

    assert accumulator.tool_call_id_for("node_start") == "call_2"


def test_reset_clears_the_id_registry() -> None:
    accumulator = ToolCallStreamAccumulator()
    chunk = AIMessageChunk(
        content="",
        tool_calls=[{"name": "node_start", "args": {}, "id": "call_1", "type": "tool_call"}],
        tool_call_chunks=[{"name": "node_start", "args": "", "id": "call_1", "index": 0, "type": "tool_call_chunk"}],
    )
    accumulator.process_event(_stream_event(chunk))
    accumulator.reset()

    assert accumulator.tool_call_id_for("node_start") == ""
