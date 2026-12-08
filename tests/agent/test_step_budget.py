"""
Tests for the copilot step budget.

The budget is the per-turn cap derived from the copilot mode. It defaults
per mode and can be overridden with max_steps in the LLM model config.
The TurnControlMiddleware converts it into a wrap-up threshold (see
test_copilot_middleware.py) and agent_service enlarges the LangGraph
recursion limit to cover the middleware hook nodes.
"""

import pytest

from gns3server.agent.gns3_copilot.agent import gns3_copilot as mod


class TestResolveRecursionLimit:
    def test_mode_defaults(self):
        assert mod.resolve_recursion_limit(None) == 25
        assert mod.resolve_recursion_limit({}) == 25
        assert mod.resolve_recursion_limit({"copilot_mode": "teaching_assistant"}) == 25
        assert mod.resolve_recursion_limit({"copilot_mode": "lab_automation_assistant"}) == 50
        assert mod.resolve_recursion_limit({"copilot_mode": "troubleshooting_injection"}) == 100

    def test_unknown_mode_falls_back(self):
        assert mod.resolve_recursion_limit({"copilot_mode": "something_new"}) == 25

    def test_max_steps_overrides_the_mode_default(self):
        assert mod.resolve_recursion_limit({"copilot_mode": "lab_automation_assistant", "max_steps": 40}) == 40
        assert mod.resolve_recursion_limit({"copilot_mode": "teaching_assistant", "max_steps": "60"}) == 60

    @pytest.mark.parametrize("value", [0, -5, "abc", None, [1]])
    def test_invalid_max_steps_falls_back_to_the_default(self, value):
        assert mod.resolve_recursion_limit({"copilot_mode": "lab_automation_assistant", "max_steps": value}) == 50


class TestGraphRecursionLimit:
    def test_leaves_room_for_the_middleware_hook_nodes(self):
        """create_agent runs the middleware hooks as graph nodes, so the
        LangGraph limit must be strictly larger than the budget's 2-steps-
        per-round consumption — the wrap-up call must stay reachable."""
        for budget in (5, 25, 50, 100):
            assert mod.graph_recursion_limit(budget) > budget * 2


def test_stream_inputs_do_not_carry_the_dead_remaining_steps():
    """LangGraph managed values are derived from the run config, not from
    inputs; and the runtime budget bookkeeping lives in model_calls/
    model_call_budget instead (set every turn below)."""
    from pathlib import Path

    source = Path(mod.__file__).parent.parent / "agent_service.py"
    text = source.read_text()
    assert '"remaining_steps"' not in text
    assert '"model_calls"' in text
    assert '"model_call_budget"' in text
