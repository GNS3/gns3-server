# SPDX-License-Identifier: GPL-3.0-or-later
#
# GNS3-Copilot - AI-powered Network Lab Assistant for GNS3
#
# Copyright (C) 2025 Yue Guobin (岳国宾)
# Author: Yue Guobin (岳国宾)
#
# This file is part of GNS3-Copilot project.
#
# GNS3-Copilot is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.
#
# GNS3-Copilot is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY
# or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License
# for more details.
#
# You should have received a copy of the GNU General Public License
# along with GNS3-Copilot. If not, see <https://www.gnu.org/licenses/>.
#
# Project Home: https://github.com/yueguobin/gns3-copilot
#

# mypy: ignore-errors

"""
GNS3 Network Automation Assistant - LangChain Agent

This module assembles the GNS3-Copilot agent on the LangChain
``create_agent`` runtime: the stock model + tool loop, extended with the
copilot middleware (per-request model/tools/system prompt/trimming, step
budget wrap-up, abort handling, tool output formatting — see middleware.py).

The agent provides:
- LangChain agent loop with SQLite checkpoint persistence
- Mode-aware tool orchestration for GNS3 operations
- Context-aware conversation handling (topology injection + trimming)
- Integration with GNS3 topology management

Copilot Modes:
- "teaching_assistant" (default): Diagnostic tools only, no configuration
  changes
- "lab_automation_assistant": Full diagnostic and configuration tools

Title generation is NOT part of the graph: it runs in the agent service
after a turn completes (see title_generator.py).
"""

# Standard library imports
import logging
from typing import Any

# Third-party imports
from langchain.agents import create_agent
from langchain.agents.middleware import AgentState
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.base import BaseCheckpointSaver

# Local imports
from gns3server.agent.gns3_copilot.agent.middleware import (
    ALL_TOOLS,
    CopilotRequestMiddleware,
    ToolOutputMiddleware,
    TurnControlMiddleware,
)

# Set up logger for GNS3-Copilot
logger = logging.getLogger(__name__)

# LangGraph recursion limit per copilot mode: the hard cap on super-steps
# per user turn. One LLM call plus one tool execution costs two steps, so
# 25 is about 11 tool rounds; lab mode needs more room (topology build,
# configure, verify), fault injection more still.
MODE_RECURSION_LIMITS = {
    "teaching_assistant": 25,
    "lab_automation_assistant": 50,
    "troubleshooting_injection": 100,
}
DEFAULT_RECURSION_LIMIT = 25


def resolve_recursion_limit(llm_config: dict | None) -> int:
    """Resolve the LangGraph recursion limit for one user turn.

    ``max_steps`` in the LLM model config wins when set to a positive
    integer; otherwise the per-mode default applies. The value is a hard
    safety cap, not a quality target: without it a tool loop or a routing
    bug can spin forever and burn tokens.
    """
    config = llm_config or {}
    mode = (config.get("copilot_mode") or "teaching_assistant").lower()
    default = MODE_RECURSION_LIMITS.get(mode, DEFAULT_RECURSION_LIMIT)
    try:
        configured = int(config.get("max_steps"))
    except (TypeError, ValueError):
        return default
    return configured if configured > 0 else default


def graph_recursion_limit(budget: int) -> int:
    """LangGraph recursion limit matching a turn budget.

    ``budget`` is the user-facing value (1 LLM call + 1 tool run = 2 steps,
    per the max_steps config docs). The TurnControlMiddleware enforces that
    budget by counting model calls in state; this limit is only the
    safety net. It must be larger than the real node consumption because
    create_agent runs the middleware hooks as graph nodes: one tool round
    costs 2 hook steps + model + tools = 4 super-steps, the wrap-up round
    and the abort round cost a few more. budget*2 + 8 always leaves the
    wrap-up call reachable.
    """
    return budget * 2 + 8


# Conversation state: create_agent's AgentState (messages with the
# add_messages reducer) extended with the copilot fields.
class CopilotState(AgentState[Any]):
    """
    GNS3-Copilot conversation state.

    Attributes:
        messages: Conversation history (managed by create_agent).
        jump_to: Middleware routing control (managed by create_agent).
        budget_exhausted: True once the step budget ran out and the turn
                       switched to the final summary call (no tools bound).
                       Reset to False at the start of every user turn.
        model_calls: Model calls made this turn (budget bookkeeping by
                   TurnControlMiddleware). Reset to 0 at the start of
                   every user turn.
        model_call_budget: The turn budget in the user-facing unit (see
                         resolve_recursion_limit). Set at the start of
                         every user turn.
        session_id: Session identifier for abort tracking.
        project_id: Project whose topology is injected into the prompt.
    """

    budget_exhausted: bool

    model_calls: int

    model_call_budget: int

    session_id: str | None

    project_id: str | None


# Placeholder model passed to create_agent at construction time. It is
# never invoked: CopilotRequestMiddleware replaces ModelRequest.model with
# a fresh instance built from the request's LLM config on every call, and
# binds that request's (mode-filtered) tools.
_PLACEHOLDER_MODEL = ChatOpenAI(model="gpt-4o-mini", api_key="not-used-placeholder")


def build_copilot_agent(checkpointer: BaseCheckpointSaver | None = None):
    """Compile the GNS3-Copilot agent graph.

    Args:
        checkpointer: SQLite checkpointer persisting the conversation
            state; one per project.

    Returns:
        The compiled agent graph (model + tool loop with copilot
        middleware), used with astream_events/aget_state like before.
    """
    middleware = [
        CopilotRequestMiddleware(),
        TurnControlMiddleware(),
        ToolOutputMiddleware(),
    ]
    agent = create_agent(
        model=_PLACEHOLDER_MODEL,
        tools=ALL_TOOLS,
        middleware=middleware,
        state_schema=CopilotState,
        checkpointer=checkpointer,
    )
    logger.info(
        "GNS3-Copilot agent compiled (create_agent + %d middleware, %d tools)",
        len(middleware),
        len(ALL_TOOLS),
    )
    return agent
