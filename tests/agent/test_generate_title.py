"""
Tests for copilot conversation title generation.

Title generation runs in the agent service after a turn completes (see
title_generator.py). The title request must end with a user message: the
current Anthropic models reject assistant-message prefill (400 "The
conversation must end with a user message"). The transcript is therefore
folded into one user message instead of replaying the raw thread messages.
"""

from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from gns3server.agent.gns3_copilot.agent import title_generator as mod


class _FakeTitleModel:
    """Records the messages and returns a fixed title."""

    def __init__(self, calls: list[tuple[list[BaseMessage], Any]]) -> None:
        self._calls = calls

    async def ainvoke(self, messages: list[BaseMessage], config: Any = None) -> SimpleNamespace:
        self._calls.append((messages, config))
        return SimpleNamespace(text="QinQ Topology Overview")


@pytest.mark.asyncio
async def test_title_request_ends_with_user_message(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(mod, "get_prompt", lambda name: "Generate a concise title.")
    monkeypatch.setattr(mod, "create_title_model", lambda llm_config: _FakeTitleModel(calls))

    title = await mod.generate_conversation_title(
        [
            HumanMessage(content="hello"),
            AIMessage(content=[{"text": "Hi there, how can I help?", "type": "text", "index": 0}]),
        ],
        {"provider": "anthropic", "model": "claude-opus-5-5"},
    )

    assert title == "QinQ Topology Overview"
    messages, config = calls[0]
    # System prompt first, transcript second - and the transcript is a user
    # message so no provider sees an assistant turn at the end.
    assert isinstance(messages[0], SystemMessage)
    assert isinstance(messages[-1], HumanMessage)
    # Both sides of the conversation made it into the transcript, blocks
    # flattened to text.
    assert "User: hello" in messages[-1].content
    assert "Assistant: Hi there, how can I help?" in messages[-1].content
    # No runtime sampling override is passed anymore (none at all is sent).
    assert config is None


@pytest.mark.asyncio
async def test_model_failure_falls_back_to_the_first_user_message(monkeypatch) -> None:
    class _Broken:
        async def ainvoke(self, messages, config=None):
            raise RuntimeError("provider down")

    monkeypatch.setattr(mod, "get_prompt", lambda name: "Generate a concise title.")
    monkeypatch.setattr(mod, "create_title_model", lambda llm_config: _Broken())

    title = await mod.generate_conversation_title(
        [HumanMessage(content="block the pppoe session on R1 please"), AIMessage(content="Done.")],
        {"provider": "deepseek"},
    )

    assert title.startswith("block the pppoe session")


@pytest.mark.asyncio
async def test_empty_messages_use_the_untitled_fallback(monkeypatch) -> None:
    assert await mod.generate_conversation_title([], {"provider": "openai"}) == mod.UNTITLED_SESSION_FALLBACK


@pytest.mark.asyncio
async def test_missing_prompt_falls_back(monkeypatch) -> None:
    monkeypatch.setattr(mod, "get_prompt", lambda name: "")

    title = await mod.generate_conversation_title(
        [HumanMessage(content="configure ospf area 0"), AIMessage(content="Done.")],
        {"provider": "openai"},
    )

    assert title.startswith("configure ospf area 0")


@pytest.mark.asyncio
async def test_long_titles_are_truncated_and_sanitized(monkeypatch) -> None:
    class _Long:
        async def ainvoke(self, messages, config=None):
            return SimpleNamespace(text="A" * 60 + "\nwith a newline")

    monkeypatch.setattr(mod, "get_prompt", lambda name: "Generate a concise title.")
    monkeypatch.setattr(mod, "create_title_model", lambda llm_config: _Long())

    title = await mod.generate_conversation_title(
        [HumanMessage(content="hello"), AIMessage(content="hi")],
        {"provider": "openai"},
    )

    assert len(title) <= 40
    assert "\n" not in title
    assert title.endswith("...")
