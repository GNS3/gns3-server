"""
Integration tests for the copilot agent built on create_agent.

The graph is exercised end-to-end with a scripted fake chat model: the
per-request middleware chain (model swap, system prompt, trimming), the
tool loop with the ToolNode, the step budget wrap-up, and the abort path.
"""

import json
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from pydantic import Field

from gns3server.agent.gns3_copilot.agent import gns3_copilot as mod
from gns3server.agent.gns3_copilot.agent import middleware as mw
from gns3server.agent.gns3_copilot.gns3_client.context_helpers import (
    set_current_llm_config,
)

pytestmark = pytest.mark.asyncio

# Recorded (bound_tools, n_messages) of every model invocation, newest last.
CALL_LOG: list[dict[str, Any]] = []


class ScriptedChatModel(BaseChatModel):
    """Tool-bound instances answer with a tool call; unbound ones wrap up.

    ``always_call_tools`` keeps requesting a tool call on every bound call
    (a looping model); the default stops after the first tool round and
    answers in text, like a model that got what it needed.
    """

    bound_tool_names: list[str] = Field(default_factory=list)
    wrapup_text: str = "Summary: all done."
    always_call_tools: bool = False

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"bound_tool_names": [t.name for t in tools]})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        CALL_LOG.append(
            {
                "tools": list(self.bound_tool_names),
                "n_messages": len(messages),
                "first_content": messages[0].content if messages else None,
            }
        )
        wants_tool = self.bound_tool_names and (self.always_call_tools or len(CALL_LOG) == 1)
        if wants_tool:
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": self.bound_tool_names[0],
                        "args": {"x": 1},
                        "id": f"call_{len(CALL_LOG)}",
                        "type": "tool_call",
                    }
                ],
            )
        else:
            message = AIMessage(content=self.wrapup_text)
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _llm_should_stream(self, *args, **kwargs) -> bool:
        return False


def _echo(x: int) -> dict:
    """Toy tool for the scripted loop."""
    return {"echo": x, "ok": True}


ECHO_TOOL = StructuredTool.from_function(func=_echo, name="echo_test", description="Echo the input integer.")


def _llm_config(**overrides):
    config = {
        "provider": "fake",
        "model": "fake-model",
        "context_limit": 8,
        "copilot_mode": "teaching_assistant",
    }
    config.update(overrides)
    return config


@pytest.fixture(autouse=True)
def _agent_env(monkeypatch):
    """Patch the agent for offline execution with the scripted model."""
    CALL_LOG.clear()
    monkeypatch.setattr(mod, "ALL_TOOLS", [ECHO_TOOL])
    monkeypatch.setattr(mw, "create_base_model", lambda config: ScriptedChatModel())
    monkeypatch.setattr(mw, "load_system_prompt", lambda config: "You are copilot.\n\n{{topology_info}}")
    monkeypatch.setattr(mw, "bindable_tools", lambda mode_tools, visible: [ECHO_TOOL])
    set_current_llm_config(_llm_config())
    yield
    # An empty dict clears the context (get_current_llm_config treats
    # falsy configs as unset); the setter does not accept None.
    set_current_llm_config({})


def _inputs(**overrides):
    inputs = {
        "messages": [HumanMessage(content="run the echo")],
        "budget_exhausted": False,
        "model_calls": 0,
        "model_call_budget": 25,
        "session_id": None,
        "project_id": None,
    }
    inputs.update(overrides)
    return inputs


async def test_full_tool_round_trip():
    graph = mod.build_copilot_agent()

    result = await graph.ainvoke(
        _inputs(session_id="s1", project_id=None),
        config={"recursion_limit": mod.graph_recursion_limit(25)},
    )

    messages: list[BaseMessage] = result["messages"]
    assert messages[-1].content == "Summary: all done."
    # Human → AI (tool call) → Tool → AI (wrap-up)
    assert isinstance(messages[1], AIMessage) and messages[1].tool_calls
    tool_message = messages[2]
    assert isinstance(tool_message, ToolMessage)
    # ToolOutputMiddleware: JSON-serialized payload and created_at metadata.
    assert json.loads(tool_message.content) == {"echo": 1, "ok": True}
    assert tool_message.metadata["created_at"]
    assert result["budget_exhausted"] is False
    assert result["model_calls"] == 2  # regular call + wrap-up call


async def test_system_prompt_and_trimmed_history_reach_the_model():
    graph = mod.build_copilot_agent()

    await graph.ainvoke(_inputs(), config={"recursion_limit": mod.graph_recursion_limit(25)})

    first_call = CALL_LOG[0]
    # The system message is the first content the model sees, with the
    # topology placeholder filled.
    assert "You are copilot." in first_call["first_content"]
    assert "No topology information available" in first_call["first_content"]


async def test_step_budget_switches_to_the_wrapup_call(monkeypatch):
    graph = mod.build_copilot_agent()

    # Budget 9 → 3 regular calls, the 4th is the tools-free wrap-up. The
    # LangGraph limit must leave room for the middleware hook nodes.
    looping = ScriptedChatModel(always_call_tools=True)
    monkeypatch.setattr(mw, "create_base_model", lambda config: looping)

    result = await graph.ainvoke(
        _inputs(model_call_budget=9),
        config={"recursion_limit": mod.graph_recursion_limit(9)},
    )

    assert result["budget_exhausted"] is True
    assert result["messages"][-1].content == "Summary: all done."
    # 3 regular calls with tools, then the wrap-up call without tools.
    assert [entry["tools"] for entry in CALL_LOG] == [["echo_test"], ["echo_test"], ["echo_test"], []]


async def test_abort_answers_pending_tool_calls_and_ends(monkeypatch):
    """The user cancels while the first model call is streaming: the
    pending tool call gets an aborted ToolMessage answer and the turn ends
    without running any tool."""
    graph = mod.build_copilot_agent()

    class AbortWhileStreaming(ScriptedChatModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            mw.set_abort_flag("abort-s")
            return super()._generate(messages, stop, run_manager, **kwargs)

    monkeypatch.setattr(mw, "create_base_model", lambda config: AbortWhileStreaming())

    try:
        result = await graph.ainvoke(
            _inputs(session_id="abort-s"),
            config={"recursion_limit": mod.graph_recursion_limit(25)},
        )
    finally:
        mw.clear_abort_flag("abort-s")

    messages: list[BaseMessage] = result["messages"]
    # Human → AI (tool call) → aborted Tool → end
    assert messages[1].tool_calls
    assert isinstance(messages[-1], ToolMessage)
    assert messages[-1].metadata["aborted"] is True
    # The turn ended right after the first model call: no tool run, no
    # second model call.
    assert len(CALL_LOG) == 1
