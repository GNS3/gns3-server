"""
Tests for the copilot agent middleware.

These test the middleware classes in isolation: budget wrap-up switching,
per-request model call preparation, abort routing, and tool output
formatting. The full agent loop is covered by test_copilot_agent.py.
"""

import json

import pytest
from langchain.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from gns3server.agent.gns3_copilot.agent import middleware as mw


def _handler(captured: list):
    def handler(request):
        captured.append(request)
        return "MODEL_RESULT"

    return handler


def _llm_config(**overrides):
    config = {
        "provider": "fake",
        "model": "fake-model",
        "context_limit": 8,
        "copilot_mode": "teaching_assistant",
    }
    config.update(overrides)
    return config


class TestTurnControlBudget:
    def test_wrapup_threshold_matches_the_documented_budget_unit(self):
        """Budget B = 2 steps per (model+tool) round: B-4 // 2 + 1 regular
        calls, then the tools-free wrap-up. Budget 25 → 11 regular calls."""
        assert mw._wrapup_after_calls(25) == 11
        assert mw._wrapup_after_calls(9) == 3
        assert mw._wrapup_after_calls(5) == 1
        assert mw._wrapup_after_calls(0) == 1

    def test_threshold_reached_flags_the_budget(self):
        state = {"model_calls": 11, "model_call_budget": 25}
        assert mw.TurnControlMiddleware().before_model(state, None) == {"budget_exhausted": True}

    def test_below_threshold_does_nothing(self):
        state = {"model_calls": 10, "model_call_budget": 25}
        assert mw.TurnControlMiddleware().before_model(state, None) is None

    def test_missing_budget_falls_back_to_the_default(self):
        state = {"model_calls": mw._wrapup_after_calls(mw.DEFAULT_MODEL_CALL_BUDGET)}
        assert mw.TurnControlMiddleware().before_model(state, None) == {"budget_exhausted": True}

    def test_after_model_counts_the_call(self):
        out = mw.TurnControlMiddleware().after_model({"model_calls": 2}, None)
        assert out == {"model_calls": 3}


class TestTurnControlAbort:
    def setup_method(self):
        mw.clear_abort_flag("s-abort")

    def teardown_method(self):
        mw.clear_abort_flag("s-abort")

    def _state(self, messages=None):
        return {"session_id": "s-abort", "messages": messages or [], "model_calls": 0}

    def test_before_model_jumps_to_end_when_aborted(self):
        mw.set_abort_flag("s-abort")
        out = mw.TurnControlMiddleware().before_model(self._state(), None)
        assert out == {"jump_to": "end"}

    def test_before_model_ignores_other_sessions(self):
        mw.set_abort_flag("other-session")
        try:
            assert mw.TurnControlMiddleware().before_model(self._state(), None) is None
        finally:
            mw.clear_abort_flag("other-session")

    def test_after_model_answers_pending_tool_calls(self):
        mw.set_abort_flag("s-abort")
        pending = AIMessage(
            content="",
            tool_calls=[{"id": "tc1", "name": "node_list", "args": {}}],
        )
        out = mw.TurnControlMiddleware().after_model(self._state([pending]), None)

        assert out["jump_to"] == "end"
        aborted = out["messages"]
        assert len(aborted) == 1
        assert isinstance(aborted[0], ToolMessage)
        assert aborted[0].tool_call_id == "tc1"
        assert aborted[0].metadata["aborted"] is True
        assert out["model_calls"] == 1

    def test_after_model_without_pending_tool_calls_only_jumps(self):
        mw.set_abort_flag("s-abort")
        out = mw.TurnControlMiddleware().after_model(self._state([AIMessage(content="hi")]), None)
        assert out["jump_to"] == "end"
        assert out["model_calls"] == 1
        assert "messages" not in out

    def test_no_flag_just_counts(self):
        out = mw.TurnControlMiddleware().after_model(self._state(), None)
        assert out == {"model_calls": 1}
        assert mw.TurnControlMiddleware().before_model(self._state(), None) is None


class TestToolOutputMiddleware:
    def _middleware(self):
        return mw.ToolOutputMiddleware()

    def test_block_list_output_is_json_serialized_and_stamped(self):
        """Non-string content must leave as a JSON string (the ToolNode
        already JSON-serializes plain dict outputs; this is the net for
        anything constructed with raw content)."""
        tool_msg = ToolMessage(content=[{"type": "text", "text": "partial"}], tool_call_id="tc1", name="echo")

        out = self._middleware().wrap_tool_call(None, lambda request: tool_msg)

        assert isinstance(out.content, str)
        assert json.loads(out.content) == [{"type": "text", "text": "partial"}]
        assert out.metadata["created_at"]

    def test_string_payload_kept_and_metadata_preserved(self):
        tool_msg = ToolMessage(
            content='{"plain": true}',
            tool_call_id="tc1",
            name="echo",
            metadata={"created_at": "2026-01-01T00:00:00"},
        )

        out = self._middleware().wrap_tool_call(None, lambda request: tool_msg)

        assert out.content == '{"plain": true}'
        assert out.metadata == {"created_at": "2026-01-01T00:00:00"}

    def test_non_tool_result_passes_through(self):
        sentinel = object()
        assert self._middleware().wrap_tool_call(None, lambda request: sentinel) is sentinel


class TestCopilotRequestMiddleware:
    _UNSET = object()

    def _run(self, monkeypatch, *, state=None, messages=None, llm_config=_UNSET, tools=None):
        captured: list = []
        monkeypatch.setattr(
            mw,
            "get_current_llm_config",
            lambda: _llm_config() if llm_config is self._UNSET else llm_config,
        )
        monkeypatch.setattr(mw, "load_system_prompt", lambda config: "You are copilot.\n\n{{topology_info}}")
        monkeypatch.setattr(mw, "create_base_model", lambda config: ("fake-model-instance", config))
        monkeypatch.setattr(mw, "bindable_tools", lambda mode_tools, visible: tools if tools is not None else [])
        monkeypatch.setattr(mw, "_fetch_topology", lambda project_id: None)

        request = mw.ModelRequest(
            model="placeholder",
            messages=messages if messages is not None else [HumanMessage(content="hello")],
            state=state if state is not None else {},
        )
        result = mw.CopilotRequestMiddleware().wrap_model_call(request, _handler(captured))
        return result, (captured[0] if captured else None)

    def test_no_llm_config_raises(self, monkeypatch):
        with pytest.raises(ValueError, match="LLM config not found"):
            self._run(monkeypatch, llm_config=None)

    def test_invalid_context_limit_raises(self, monkeypatch):
        with pytest.raises(ValueError, match="context_limit"):
            self._run(monkeypatch, llm_config=_llm_config(context_limit="big"))

    def test_normal_call_swaps_model_and_tools(self, monkeypatch):
        tool = object()
        result, request = self._run(monkeypatch, tools=[tool])

        assert result == "MODEL_RESULT"
        assert request.model == ("fake-model-instance", _llm_config())
        assert request.tools == [tool]
        # System message built from the prompt with the topology placeholder
        assert isinstance(request.system_message, SystemMessage)
        assert "(No topology information available)" in request.system_message.content

    def test_history_thinking_blocks_are_stripped(self, monkeypatch):
        replayed = AIMessage(
            content=[
                {"type": "thinking", "thinking": "plan", "signature": "sig"},
                {"type": "text", "text": "answer"},
            ]
        )
        _, request = self._run(monkeypatch, messages=[HumanMessage(content="hi"), replayed])

        contents = request.messages[-1].content
        assert contents == [{"type": "text", "text": "answer"}]

    def test_history_is_trimmed_to_the_context_budget(self, monkeypatch):
        messages = [HumanMessage(content=f"message {i}: {'x' * 200}") for i in range(30)]
        # 1K limit → ~750 tokens of budget for 30 messages of ~55 tokens.
        _, request = self._run(monkeypatch, messages=messages, llm_config=_llm_config(context_limit=1))

        assert len(request.messages) < 30
        # The latest message always survives trimming (strategy="last").
        assert request.messages[-1].content == messages[-1].content

    def test_budget_exhausted_binds_no_tools_and_appends_the_instruction(self, monkeypatch):
        tool = object()
        result, request = self._run(monkeypatch, tools=[tool], state={"budget_exhausted": True})

        assert request.tools == []
        assert request.messages[-1].content == mw.BUDGET_WRAPUP_INSTRUCTION

    @pytest.mark.asyncio
    async def test_async_preparation_runs_off_the_event_loop(self, monkeypatch):
        """The preparation fetches the topology with a synchronous loopback
        HTTP call to this very server: on the event loop it would deadlock
        the request it waits for (30s read timeout, seen in the field)."""
        import threading

        captured: dict = {}
        monkeypatch.setattr(mw, "get_current_llm_config", _llm_config)
        monkeypatch.setattr(mw, "load_system_prompt", lambda config: "system")
        monkeypatch.setattr(mw, "create_base_model", lambda config: "fake-model")
        monkeypatch.setattr(mw, "bindable_tools", lambda mode_tools, visible: [])
        monkeypatch.setattr(
            type(mw.CopilotRequestMiddleware()),
            "_prepare_request",
            lambda self, request: captured.update(thread=threading.get_ident()),
        )

        request = mw.ModelRequest(model="placeholder", messages=[HumanMessage(content="hi")], state={})

        async def handler(r):
            return "HANDLER_RESULT"

        result = await mw.CopilotRequestMiddleware().awrap_model_call(request, handler)

        assert result == "HANDLER_RESULT"
        assert captured["thread"] != threading.get_ident()  # not the event loop thread
