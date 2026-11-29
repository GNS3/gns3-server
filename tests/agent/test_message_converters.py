"""
Tests for the OpenAI-compatible message converters.

Current providers return message content as a list of typed blocks
(Anthropic native content blocks, the OpenAI Responses API), and that
shape is stored in the checkpoints. The history endpoint validates
content as a plain string, so the converter must flatten block lists
to display text.
"""

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from gns3server.agent.gns3_copilot.utils.message_converters import (
    convert_langchain_to_openai,
)


def test_string_content_passes_through() -> None:
    converted = convert_langchain_to_openai(HumanMessage(content="hello"))

    assert converted["role"] == "user"
    assert converted["content"] == "hello"


def test_assistant_block_list_content_is_flattened() -> None:
    """The exact shape seen in production: text + thinking blocks."""
    msg = AIMessage(
        content=[
            {"type": "text", "text": "Part one."},
            {"type": "thinking", "thinking": "internal reasoning", "signature": "sig"},
            {"type": "text", "text": " Part two."},
        ]
    )

    converted = convert_langchain_to_openai(msg)

    assert converted["role"] == "assistant"
    assert converted["content"] == "Part one. Part two."


def test_assistant_blocks_with_tool_calls_flatten_to_text() -> None:
    """tool_use blocks carry no text key; the visible text is what remains."""
    msg = AIMessage(
        content=[
            {"type": "text", "text": "Checking the topology."},
            {"type": "tool_use", "id": "tc1", "name": "node_start", "input": {}},
        ],
        tool_calls=[{"id": "tc1", "name": "node_start", "args": {}}],
    )

    converted = convert_langchain_to_openai(msg)

    assert converted["content"] == "Checking the topology."
    assert converted["tool_calls"][0]["function"]["name"] == "node_start"


def test_system_block_list_content_is_flattened() -> None:
    converted = convert_langchain_to_openai(SystemMessage(content=[{"type": "text", "text": "You are helpful."}]))

    assert converted["role"] == "system"
    assert converted["content"] == "You are helpful."


def test_tool_message_keeps_string_payload() -> None:
    """Tool output is data, not prose: it passes through as the string it
    arrived as (langchain stringifies non-string tool content itself)."""
    converted = convert_langchain_to_openai(
        ToolMessage(content='{"nodes": ["R1"]}', name="node_list", tool_call_id="tc1")
    )

    assert converted["role"] == "tool"
    assert '"nodes"' in converted["content"]


def test_flattened_history_satisfies_the_history_schema() -> None:
    """Regression: the history endpoint crashed on block-list content
    (pydantic string_type errors for every assistant message)."""
    from gns3server.schemas.controller.chat import ConversationHistory

    messages = [
        convert_langchain_to_openai(HumanMessage(content="block the pppoe session")),
        convert_langchain_to_openai(
            AIMessage(
                content=[
                    {"type": "text", "text": "I'll inject 1 rule.", "index": 0},
                ]
            )
        ),
    ]
    history = ConversationHistory(
        thread_id="t1",
        title="PPPoE",
        messages=messages,
    )

    assert history.messages[1].content == "I'll inject 1 rule."
