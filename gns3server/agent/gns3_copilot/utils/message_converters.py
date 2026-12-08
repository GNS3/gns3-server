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

"""

Message format converters for OpenAI-compatible message format.
Converts between LangChain messages and OpenAI-compatible format.
"""

import json
import uuid
from typing import Any, Dict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage


def _ensure_string(content: Any) -> str:
    """Ensure content is a string, converting dicts/lists to JSON if needed."""
    if isinstance(content, str):
        return content
    elif isinstance(content, (dict, list)):
        return json.dumps(content, ensure_ascii=False, indent=2)
    else:
        return str(content)


def _flatten_content(content: Any) -> str:
    """Flatten message content to plain display text.

    Current providers return content as a list of typed blocks instead of a
    string (Anthropic native content blocks, the OpenAI Responses API), and
    that shape is what gets stored in the checkpoints. The history API speaks
    OpenAI-compatible string content, so text blocks are joined in order and
    non-text blocks (tool_use, thinking, signatures) contribute nothing.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return _ensure_string(content)


def convert_langchain_to_openai(lc_message) -> Dict[str, Any]:
    """
    Convert LangChain message to OpenAI-compatible format.

    Args:
        lc_message: LangChain message (HumanMessage, AIMessage, SystemMessage,
                    ToolMessage)

    Returns:
        Dictionary in OpenAI-compatible format
    """
    # Generate message ID
    msg_id = getattr(lc_message, "id", None)
    if msg_id is None:
        msg_id = str(uuid.uuid4())

    # Get metadata from message (including created_at)
    metadata = getattr(lc_message, "metadata", None) or {}
    if not isinstance(metadata, dict):
        metadata = {}

    # Base message structure (no top-level created_at, only metadata)
    base_msg = {"id": msg_id, "metadata": metadata}

    # Convert based on message type
    if isinstance(lc_message, HumanMessage):
        return {**base_msg, "role": "user", "content": _flatten_content(lc_message.content)}

    elif isinstance(lc_message, AIMessage):
        msg = {**base_msg, "role": "assistant", "content": _flatten_content(lc_message.content)}

        # Handle tool calls - convert to OpenAI format
        if hasattr(lc_message, "tool_calls") and lc_message.tool_calls:
            tool_calls = []
            for tc in lc_message.tool_calls:
                # Convert to dict if it's an object
                tc_dict = tc
                tool_calls.append(
                    {
                        "id": tc_dict.get("id", str(uuid.uuid4())),
                        "type": "function",
                        "function": {
                            "name": tc_dict.get("name", ""),
                            "arguments": tc_dict.get("args", {}),
                        },
                    }
                )
            msg["tool_calls"] = tool_calls

        return msg

    elif isinstance(lc_message, ToolMessage):
        return {
            **base_msg,
            "role": "tool",
            "content": _ensure_string(lc_message.content),
            "name": getattr(lc_message, "name", ""),
            "tool_call_id": getattr(lc_message, "tool_call_id", ""),
        }

    elif isinstance(lc_message, SystemMessage):
        return {**base_msg, "role": "system", "content": _flatten_content(lc_message.content)}

    else:
        # Fallback for unknown message types
        return {**base_msg, "role": "unknown", "content": str(lc_message)}
