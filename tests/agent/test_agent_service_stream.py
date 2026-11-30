"""
End-to-end test for the stream_chat SSE chunk pipeline.

A streaming fake chat model drives the real agent graph through the real
AgentService.stream_chat: the tool_call id from the streamed arguments must
land on the tool_start/tool_end chunks (the web UI matches tool execution
state to the tool call card by this id; the ToolNode runtime does not put
it in the event metadata).
"""

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import StructuredTool
from pydantic import Field

from gns3server.agent.gns3_copilot.agent import gns3_copilot as mod
from gns3server.agent.gns3_copilot.agent import middleware as mw
from gns3server.agent.gns3_copilot.agent import title_generator
from gns3server.agent.gns3_copilot.agent_service import AgentService
from gns3server.agent.gns3_copilot.gns3_client.context_helpers import set_current_llm_config

pytestmark = pytest.mark.asyncio


class StreamingToolModel(BaseChatModel):
    """Streams content tokens, then a tool call in fragments."""

    bound_tool_names: list[str] = Field(default_factory=list)
    finished: bool = False

    @property
    def _llm_type(self) -> str:
        return "streaming-fake"

    def _llm_should_stream(self, *args, **kwargs) -> bool:
        return True

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"bound_tool_names": [t.name for t in tools]})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if self.bound_tool_names:
            message = AIMessage(
                content="",
                tool_calls=[{"name": self.bound_tool_names[0], "args": {"x": 1}, "id": "call_1", "type": "tool_call"}],
            )
        else:
            message = AIMessage(content="Summary: all done.")
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        if self.bound_tool_names:
            yield ChatGenerationChunk(message=AIMessageChunk(content="Checking"))
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": self.bound_tool_names[0],
                            "args": "",
                            "id": "call_1",
                            "index": 0,
                            "type": "tool_call_chunk",
                        }
                    ],
                )
            )
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {"name": None, "args": '{"x": 1}', "id": None, "index": 0, "type": "tool_call_chunk"}
                    ],
                )
            )
            # The accumulator clears its state on the finish_reason chunk;
            # without it the next call's content would be swallowed.
            yield ChatGenerationChunk(
                message=AIMessageChunk(content="", response_metadata={"finish_reason": "tool_calls"})
            )
        else:
            for tok in ["Summary", ":", " all", " done."]:
                yield ChatGenerationChunk(message=AIMessageChunk(content=tok))


def _echo(x: int) -> dict:
    return {"echo": x, "ok": True}


@pytest.fixture
def _agent_env(monkeypatch, tmp_path):
    set_current_llm_config(
        {"provider": "fake", "model": "fake-model", "context_limit": 8, "copilot_mode": "teaching_assistant"}
    )
    monkeypatch.setattr(mw, "create_base_model", lambda config: StreamingToolModel())
    monkeypatch.setattr(mw, "load_system_prompt", lambda config: "You are copilot.\n\n{{topology_info}}")
    monkeypatch.setattr(mw, "bindable_tools", lambda mode_tools, visible: [])
    monkeypatch.setattr(mw, "_fetch_topology", lambda project_id: None)
    # The end-of-turn title generation must not touch the skills manager
    # (it would try to initialize the external skills repository).
    monkeypatch.setattr(title_generator, "get_prompt", lambda name: "")
    yield
    set_current_llm_config({})


async def test_tool_start_and_end_carry_the_streamed_tool_call_id(monkeypatch, tmp_path, _agent_env):
    tool = StructuredTool.from_function(func=_echo, name="echo_test", description="Echo.")
    monkeypatch.setattr(mw, "bindable_tools", lambda mode_tools, visible: [tool])
    monkeypatch.setattr(mod, "ALL_TOOLS", [tool])

    service = AgentService(project_path=str(tmp_path))
    graph = mod.build_copilot_agent()

    async def _get_graph():
        return graph

    monkeypatch.setattr(service, "_get_graph", _get_graph)

    chunks = []
    async for chunk in service.stream_chat(
        message="run the echo",
        session_id="stream-test-1",
        project_id=None,
        llm_config={
            "provider": "fake",
            "model": "fake-model",
            "context_limit": 8,
            "copilot_mode": "teaching_assistant",
        },
    ):
        chunks.append(chunk)

    types = [c.get("type") for c in chunks]
    assert "tool_call" in types
    starts = [c for c in chunks if c.get("type") == "tool_start"]
    ends = [c for c in chunks if c.get("type") == "tool_end"]
    assert starts and starts[0]["tool_call_id"] == "call_1"
    assert ends and ends[0]["tool_call_id"] == "call_1"
    assert ends[0]["tool_output"]  # JSON string of the tool result
    # The final text answer streamed after the wrap-up call (the "done"
    # chunk is added by the HTTP route, not by stream_chat).
    assert types[-1] == "content"
