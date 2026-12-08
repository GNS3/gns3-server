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
Copilot agent middleware for the LangChain ``create_agent`` runtime.

Everything that used to live in the hand-built LangGraph graph is expressed
here as middleware:

- ``CopilotRequestMiddleware`` prepares every model call: mode-specific tool
  selection with per-user visibility filtering, a fresh topology snapshot,
  the mode system prompt, replayed-thinking stripping, and context trimming.
  It also swaps in the request-scoped model built from the LLM model config
  (``ModelRequest.model``/``ModelRequest.tools`` are per-call fields, so the
  placeholder model ``create_agent`` was built with is never invoked).
- ``TurnControlMiddleware`` ends the turn: it counts model calls and
  switches to the tools-free summary call when the step budget runs out,
  and it honors the user abort (patching the checkpoint with tool results
  for pending tool calls).
- ``ToolOutputMiddleware`` stamps ``created_at`` metadata on tool results and
  JSON-serializes structured output, keeping the tool history format the
  previous hand-written tool node produced.

The stock ``create_agent`` tool loop (model node + ToolNode) is used as-is.
"""

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Callable

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ToolCallRequest, hook_config
from langchain.messages import AnyMessage, SystemMessage, ToolMessage
from langchain_core.messages import trim_messages

from gns3server.agent.gns3_copilot.agent.context_manager import (
    CONTEXT_STRATEGY_RATIOS,
    DEFAULT_CONTEXT_STRATEGY,
    TOKENS_PER_K,
    _count_tokens_for_message,
    estimate_tool_tokens,
)
from gns3server.agent.gns3_copilot.agent.model_factory import create_base_model
from gns3server.agent.gns3_copilot.gns3_client import GNS3TopologyTool
from gns3server.agent.gns3_copilot.gns3_client.context_helpers import (
    get_current_llm_config,
)
from gns3server.agent.gns3_copilot.prompts import load_system_prompt
from gns3server.agent.gns3_copilot.skills import PacketAnalysisSkillsTool
from gns3server.agent.gns3_copilot.tools_v2 import (
    GNS3LinkTool,
    GNS3WaitTool,
    PacketAnalysisTool,
    adapted_mcp_tools,
    bindable_tools,
)

logger = logging.getLogger(__name__)

# Define tools for different copilot modes.
#
# MCP-backed tools are adapted from the MCP server registration (single
# source of truth for names, descriptions and argument schemas — see
# tools_v2/mcp_bridge.py). Only project-scoped tools are eligible: the
# copilot runs inside one open project, so project management and server
# administration tools are filtered out by the bridge.
#
# Copilot-native tools remain where they add value over the MCP version:
# - GNS3LinkTool ("link_create"): resolves port NAMES to adapter/port
#   numbers so the model does not need a node_get round-trip per link
# - GNS3WaitTool ("wait_seconds"): boot wait timer, pairs with node_start
# - PacketAnalysisTool/PacketAnalysisSkillsTool: tshark analysis, no MCP
#   counterpart by design (server-side pcap analysis was rejected)
# - GNS3TopologyTool: aggregated nodes+links+ports view in one call

# Teaching assistant mode: read-only diagnostics, topology building and
# traffic-insight visibility (markers highlight packets on links)
TEACHING_ASSISTANT_MODE_TOOLS = [
    *adapted_mcp_tools(
        names=[
            "template_list",
            "template_get",
            "node_create",
            "node_update",
            "node_list",
            "node_get",
            "drawing_create_text",
            "drawing_create_rectangle",
            "drawing_create_ellipse",
            "node_start",
            "link_list",
            "link_marker",
            "device_show_run",
            "device_skill_get",
        ]
    ),
    GNS3LinkTool(),  # native: port-name resolution
    GNS3WaitTool(),  # wait for nodes to boot (pairs with node_start)
    PacketAnalysisTool(),  # protocol-oriented packet analysis with tshark
    PacketAnalysisSkillsTool(),  # query packet analysis protocol definitions
]

# Lab automation assistant mode: full diagnostic AND configuration tools,
# plus generic console access (node_console_exec works without a Netmiko
# device type — Docker/Linux/VPCS nodes) and project snapshots
LAB_AUTOMATION_ASSISTANT_MODE_TOOLS = [
    *adapted_mcp_tools(
        names=[
            "template_list",
            "template_get",
            "node_create",
            "node_update",
            "node_list",
            "link_list",
            "node_start",
            "node_stop",
            "node_suspend",
            "node_console_exec",
            "drawing_create_text",
            "drawing_create_rectangle",
            "drawing_create_ellipse",
            "device_show_run",
            "device_config_send",
            "vpcs_config_set",
            "device_skill_get",
            "snapshot_list",
            "snapshot_create",
            "snapshot_delete",
            "snapshot_restore",
        ]
    ),
    GNS3LinkTool(),  # native: port-name resolution
    GNS3WaitTool(),  # wait for nodes to boot (pairs with node_start)
    PacketAnalysisTool(),  # protocol-oriented packet analysis with tshark
    PacketAnalysisSkillsTool(),  # query packet analysis protocol definitions
]

# Troubleshooting injection mode: fault injection plus the capture loop
# (inject → capture the link → verify with the downloaded pcap). link_list/
# link_get let the model read back the filters and suspend state already on
# a link — otherwise impairments set outside the current conversation
# (Web UI, a previous session) are invisible to it.
TROUBLESHOOTING_INJECTION_MODE_TOOLS = [
    *adapted_mcp_tools(
        names=[
            "device_show_run",
            "device_config_send",
            "link_list",
            "link_get",
            "link_update",
            "link_available_filters",
            "link_capture_start",
            "link_capture_stop",
            "link_capture_download",
            "marker_definition",
            "injection_skill_get",
        ]
    ),
    GNS3TopologyTool(),  # aggregated topology view (nodes + links + ports)
]

MODE_TOOLS_BY_MODE = {
    "teaching_assistant": TEACHING_ASSISTANT_MODE_TOOLS,
    "lab_automation_assistant": LAB_AUTOMATION_ASSISTANT_MODE_TOOLS,
    "troubleshooting_injection": TROUBLESHOOTING_INJECTION_MODE_TOOLS,
}

# The full registry every request may draw from: create_agent builds its
# ToolNode from this list, so a tool bound to the model but missing here
# would raise KeyError when the LLM calls it. Deduplicated by tool name
# (the modes share most of their tools).
ALL_TOOLS: list[Any] = []
for _tool in [
    *LAB_AUTOMATION_ASSISTANT_MODE_TOOLS,
    *TEACHING_ASSISTANT_MODE_TOOLS,
    *TROUBLESHOOTING_INJECTION_MODE_TOOLS,
]:
    if all(_tool.name != t.name for t in ALL_TOOLS):
        ALL_TOOLS.append(_tool)

# Injected before the final LLM call when the step budget runs out. The
# model gets no tools in that call, so it can only produce text.
BUDGET_WRAPUP_INSTRUCTION = (
    "The tool-step budget for this turn is exhausted. Do not call any tools. "
    "Reply with a short summary: what you completed, what is still unfinished, "
    "and what the user should do next (for example, ask to continue)."
)

# Turn budget arithmetic. The documented budget unit is the super-step of
# the old hand-built graph (1 LLM call + 1 tool run = 2 steps), so a budget
# of B allows (B - 4) // 2 + 1 regular model calls, with call N+1 being the
# tools-free wrap-up. create_agent does not expose LangGraph's
# remaining_steps managed value, so the middleware counts model calls in
# state instead; agent_service passes the budget per turn and enlarges the
# LangGraph recursion_limit to leave room for the middleware hook nodes.
DEFAULT_MODEL_CALL_BUDGET = 25


def _wrapup_after_calls(budget: int) -> int:
    """Number of regular (with-tools) model calls before the wrap-up call."""
    return max((budget - 4) // 2 + 1, 1)


# Session-level abort flags, checked by the routing middleware to stop the
# graph. Keyed by session id, set from the API layer via abort_session().
_abort_flags: dict[str, bool] = {}


def check_abort_flag(session_id: str) -> bool:
    """Return True if abort is requested for the session."""
    return _abort_flags.get(session_id, False)


def set_abort_flag(session_id: str):
    """Set the abort flag for a session."""
    _abort_flags[session_id] = True
    logger.debug("Abort flag set for session: %s", session_id)


def clear_abort_flag(session_id: str):
    """Clear the abort flag for a session."""
    _abort_flags[session_id] = False
    logger.debug("Abort flag cleared for session: %s", session_id)


def _strip_replayed_thinking(messages: list[AnyMessage]) -> list[AnyMessage]:
    """
    Drop thinking blocks from replayed history.

    Claude 5.x thinking blocks carry a signature bound to the exact
    conversation prefix (system prompt included) they were produced with.
    This agent re-injects a live topology snapshot into the system prompt
    on every call, so that prefix always drifts and replayed thinking
    blocks fail signature validation with a 400. Removing the blocks is
    the API's own sanctioned remedy; the model re-thinks when none are
    present. Providers without block-style thinking are unaffected.
    """
    stripped: list[AnyMessage] = []
    for message in messages:
        content = message.content
        if isinstance(content, list):
            kept = [
                block
                for block in content
                if not (isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking"))
            ]
            if len(kept) != len(content):
                if not kept:
                    kept = [{"type": "text", "text": ""}]
                message = message.model_copy(update={"content": kept})
        stripped.append(message)
    return stripped


def _build_system_message(system_prompt: str, topology_info: dict | None) -> SystemMessage:
    """Build the system message with the live topology snapshot injected.

    The mode prompt template carries a ``{{topology_info}}`` placeholder;
    every model call gets a fresh snapshot because the topology changes
    between the calls of one turn.
    """
    if "{{topology_info}}" not in system_prompt:
        logger.warning("system_prompt missing {{topology_info}} placeholder")
        return SystemMessage(content=system_prompt)

    if topology_info:
        topology_str = str(topology_info)
        formatted = system_prompt.replace("{{topology_info}}", f"\n\n## Current Topology\n{topology_str}")
        logger.info(
            "Topology injected: %d chars, nodes: %s",
            len(topology_str),
            list(topology_info.get("nodes", {}).keys())[:5],
        )
    else:
        formatted = system_prompt.replace("{{topology_info}}", "(No topology information available)")
        logger.warning("Topology data is None, injecting placeholder")
    return SystemMessage(content=formatted)


def _trim_history(
    messages: list[AnyMessage],
    system_message: SystemMessage,
    tools: list[Any],
    llm_config: dict[str, Any],
) -> list[AnyMessage]:
    """Trim conversation history to the configured context budget.

    The budget is the strategy ratio of the model context window minus the
    tool definitions and the system prompt. Only history is trimmed; the
    system message and tool definitions always stay whole. On any trimming
    failure the original history is returned (fail-open, like before).
    """
    limit_k = llm_config["context_limit"]
    strategy = llm_config.get("context_strategy", DEFAULT_CONTEXT_STRATEGY)
    if strategy not in CONTEXT_STRATEGY_RATIOS:
        logger.warning("Invalid context_strategy '%s', using '%s'", strategy, DEFAULT_CONTEXT_STRATEGY)
        strategy = DEFAULT_CONTEXT_STRATEGY

    tool_tokens = estimate_tool_tokens(tools)
    system_tokens = _count_tokens_for_message(system_message)
    model_limit_tokens = limit_k * TOKENS_PER_K
    max_input_tokens = int(model_limit_tokens * CONTEXT_STRATEGY_RATIOS[strategy])
    history_budget = max_input_tokens - tool_tokens - system_tokens

    if system_tokens + tool_tokens > max_input_tokens:
        logger.error(
            "System prompt (%d tokens) + tools (%d tokens) EXCEED input budget (%d tokens). "
            "Reduce the system prompt or the number of tools, or switch to a larger context window.",
            system_tokens,
            tool_tokens,
            max_input_tokens,
        )

    try:
        trimmed = trim_messages(
            messages=messages,
            max_tokens=max(history_budget, 1),
            strategy="last",
            token_counter=_count_tokens_for_message,
        )
        final_total = sum(_count_tokens_for_message(m) for m in trimmed)
        usage_percent = (final_total + tool_tokens + system_tokens) / model_limit_tokens * 100
        if len(trimmed) < len(messages):
            logger.info(
                "Messages trimmed: %d → %d msgs. Total: ~%d tokens + %d tools + %d system = %d / %dK (%.1f%%), strategy=%s",
                len(messages),
                len(trimmed),
                final_total,
                tool_tokens,
                system_tokens,
                final_total + tool_tokens + system_tokens,
                limit_k,
                usage_percent,
                strategy,
            )
        else:
            logger.info(
                "Context ready: %d msgs, ~%d tokens + %d tools + %d system = %d / %dK (%.1f%%), strategy=%s",
                len(trimmed),
                final_total,
                tool_tokens,
                system_tokens,
                final_total + tool_tokens + system_tokens,
                limit_k,
                usage_percent,
                strategy,
            )
        return trimmed
    except Exception as e:
        logger.error("Failed to trim messages: %s", e)
        logger.warning("Returning original messages due to trimming error")
        return messages


def _fetch_topology(project_id: str | None) -> dict | None:
    """Fetch a fresh topology snapshot for the project, or None."""
    if not project_id:
        return None
    try:
        topology = GNS3TopologyTool()._run(project_id=project_id)
    except Exception as e:
        logger.warning("Error retrieving topology for project_id %s: %s", project_id, e)
        return None
    if topology and "error" not in topology:
        logger.info(
            "Successfully retrieved topology for project_id: %s, name: %s",
            project_id,
            topology.get("name"),
        )
        return topology
    logger.warning(
        "Failed to retrieve topology for project_id %s: %s",
        project_id,
        topology.get("error", "Unknown error") if topology else "No result",
    )
    return None


class CopilotRequestMiddleware(AgentMiddleware):
    """Prepare every model call: config, tools, system prompt, history.

    The agent graph is compiled once per project, but every value that
    varies per request comes from the request-scoped LLM config (a
    contextvar): the mode tool list filtered to the user's visible MCP
    tools, the fresh model instance, the system prompt with a live
    topology snapshot, and the trimming budget.

    Both the sync and async hooks are implemented: the copilot is only
    ever driven asynchronously (astream_events), and a sync-only
    wrap_model_call is not callable from the async runtime.
    """

    def _prepare_request(self, request: ModelRequest) -> ModelRequest:
        llm_config = get_current_llm_config()
        if not llm_config:
            logger.error("LLM config not found in request context")
            raise ValueError("LLM config not found. A model configuration is required.")

        limit = llm_config.get("context_limit")
        if not isinstance(limit, int) or limit <= 0:
            logger.error("Invalid context_limit: %s", limit)
            raise ValueError("context_limit is required in LLM config (model context window in K tokens)")

        # Tools for the copilot mode of this request, narrowed to the MCP
        # tools the request user may see (privileges and per-group tool
        # whitelist resolved by the chat route).
        copilot_mode = (llm_config.get("copilot_mode") or "teaching_assistant").lower()
        mode_tools = bindable_tools(
            MODE_TOOLS_BY_MODE.get(copilot_mode, TEACHING_ASSISTANT_MODE_TOOLS),
            llm_config.get("visible_mcp_tools"),
        )
        logger.info("Using %s mode tools (%d after visibility filtering)", copilot_mode, len(mode_tools))

        # When the step budget ran out this is the final summary call: no
        # tools are bound, so the model can only answer in text.
        budget_exhausted = bool(request.state.get("budget_exhausted"))
        if budget_exhausted:
            logger.warning(
                "Step budget exhausted; making the final summary call without tools (provider=%s, model=%s)",
                llm_config.get("provider"),
                llm_config.get("model"),
            )

        # System prompt with a fresh topology snapshot; replayed thinking
        # blocks dropped; history trimmed to the context budget. The budget
        # instruction is appended after trimming so it is never cut.
        topology_info = _fetch_topology(request.state.get("project_id"))
        system_message = _build_system_message(load_system_prompt(llm_config), topology_info)
        prepared = _strip_replayed_thinking(list(request.messages))
        prepared = [m for m in prepared if not isinstance(m, SystemMessage)]
        prepared = _trim_history(prepared, system_message, mode_tools, llm_config)
        logger.info("Messages prepared: %d → %d", len(request.messages), len(prepared))
        if budget_exhausted:
            prepared.append(SystemMessage(content=BUDGET_WRAPUP_INSTRUCTION))

        # ModelRequest is immutable by contract: direct attribute assignment
        # is deprecated (and warns) in langchain 1.5 — override() returns the
        # replacement the hooks hand to the handler. The model instance is
        # fresh from the database config on every call; the factory binds
        # nothing, the executor binds override tools to it.
        return request.override(
            model=create_base_model(llm_config),
            tools=[] if budget_exhausted else mode_tools,
            messages=prepared,
            system_message=system_message,
        )

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], Any]) -> Any:
        return handler(self._prepare_request(request))

    async def awrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], Any]) -> Any:
        # The preparation does blocking work: the topology fetch is a
        # synchronous loopback HTTP call to this very server, so running it
        # on the event loop would deadlock the request it waits for (30s
        # read timeout, seen in the field). Run it in a worker thread like
        # the old sync graph node was. asyncio.to_thread copies the
        # contextvars, so the request-scoped LLM config and JWT stay
        # reachable from the thread.
        prepared = await asyncio.to_thread(self._prepare_request, request)
        return await handler(prepared)


class TurnControlMiddleware(AgentMiddleware):
    """Loop control: the step budget and the user abort.

    One middleware owns both turn-end decisions so they share the two hook
    nodes (each hook node costs a LangGraph super-step):

    - Budget: model calls are counted in state. Once the count reaches the
      wrap-up threshold derived from the per-turn budget, the next model
      call gets no tools (see ``CopilotRequestMiddleware``) and the turn
      ends with a text answer instead of ending silently on a tool result.
    - Abort: checked after every model response (pending tool calls must
      get abort ToolMessage answers, otherwise the checkpoint is left with
      unanswered tool calls) and before each further model call.
    """

    def before_model(self, state: dict, runtime: Any) -> dict[str, Any] | None:
        session_id = state.get("session_id")
        if session_id and check_abort_flag(session_id):
            return {"jump_to": "end"}

        budget = state.get("model_call_budget") or DEFAULT_MODEL_CALL_BUDGET
        if state.get("model_calls", 0) >= _wrapup_after_calls(budget):
            logger.warning(
                "Step budget nearly exhausted (model_calls=%d, budget=%d); switching to the summary call",
                state.get("model_calls", 0),
                budget,
            )
            return {"budget_exhausted": True}
        return None

    @hook_config(can_jump_to=["end"])
    def after_model(self, state: dict, runtime: Any) -> dict[str, Any] | None:
        updates: dict[str, Any] = {"model_calls": state.get("model_calls", 0) + 1}

        session_id = state.get("session_id")
        if session_id and check_abort_flag(session_id):
            updates["jump_to"] = "end"
            messages = state.get("messages") or []
            if messages:
                last = messages[-1]
                tool_calls = getattr(last, "tool_calls", None)
                if tool_calls:
                    updates["messages"] = [self._aborted_tool_message(tc) for tc in tool_calls]
                    logger.info("Abort handler: generated %d aborted tool messages", len(tool_calls))
        return updates

    @staticmethod
    def _aborted_tool_message(tool_call: dict) -> ToolMessage:
        """Tool result answering an aborted tool call, keeping the message
        history consistent (every tool call must be answered)."""
        return ToolMessage(
            content=json.dumps(
                {
                    "status": "aborted",
                    "message": "Tool execution was aborted by user",
                    "tool_call_id": tool_call["id"],
                }
            ),
            tool_call_id=tool_call["id"],
            name=tool_call["name"],
            metadata={"created_at": datetime.utcnow().isoformat(), "aborted": True},
        )


class ToolOutputMiddleware(AgentMiddleware):
    """Keep the tool result format of the previous hand-written tool node.

    Structured tool output is JSON-serialized (not Python-repr'd) and every
    tool result carries a ``created_at`` timestamp in its metadata, which
    the history endpoint forwards to the web UI. Sync and async hooks are
    both implemented (the runtime requires the async variant).
    """

    @staticmethod
    def _format_result(result: Any) -> Any:
        if not isinstance(result, ToolMessage):
            return result
        updates: dict[str, Any] = {}
        if not isinstance(result.content, str):
            updates["content"] = json.dumps(result.content, ensure_ascii=False, indent=2)
        metadata = dict(getattr(result, "metadata", None) or {})
        if "created_at" not in metadata:
            metadata["created_at"] = datetime.utcnow().isoformat()
            updates["metadata"] = metadata
        if updates:
            return result.model_copy(update=updates)
        return result

    def wrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Any]) -> Any:
        return self._format_result(handler(request))

    async def awrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Any]) -> Any:
        return self._format_result(await handler(request))
