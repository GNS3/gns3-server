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
Token accounting for the copilot context budget.

The trimming itself lives in the agent middleware (see middleware.py,
``_trim_history``); this module provides the accurate token counting the
budget math is built on:

- Exact token counting using tiktoken (95%+ accuracy)
- Tool definition token estimation
- Context strategy ratios (conservative/balanced/aggressive)

Requirements:
- tiktoken>=0.8.0 (required)
"""

import json
import logging
import os
from pathlib import Path
from typing import Any

# Configure tiktoken cache directory (must be set before importing tiktoken)
_cache_dir = Path(__file__).parent.parent / "cache" / "tiktoken"
_cache_dir.mkdir(parents=True, exist_ok=True)
os.environ["TIKTOKEN_CACHE_DIR"] = str(_cache_dir)

import tiktoken
from langchain_core.messages import BaseMessage

logger = logging.getLogger(__name__)

# ============================================================================
# Token Counter Setup
# ============================================================================

# Initialize tiktoken encoding (required dependency)
import time

logger.debug("Initializing tiktoken encoding (cl100k_base)...")
logger.debug(f"Cache directory: {_cache_dir}")
logger.debug(
    "This may take a moment on first run (downloading ~1.6MB encoding file from openaipublic.blob.core.windows.net)"
)
start_time = time.time()
_tiktoken_encoding = tiktoken.get_encoding("cl100k_base")
elapsed = time.time() - start_time
logger.debug(f"✓ tiktoken encoding loaded successfully (took {elapsed:.2f}s)")

# ============================================================================
# Constants
# ============================================================================

# Context strategy ratios (percentage of context limit to use for input)
CONTEXT_STRATEGY_RATIOS = {
    "conservative": 0.60,
    "balanced": 0.75,
    "aggressive": 0.85,
}

DEFAULT_CONTEXT_STRATEGY = "balanced"

# Token unit conversion
TOKENS_PER_K = 1000


# ============================================================================
# Token Counting Functions
# ============================================================================


def count_tokens(text: str) -> int:
    """
    Count tokens in text using tiktoken.

    Uses cl100k_base encoding (GPT-4) which provides accurate counting
    for most modern LLMs (OpenAI, Anthropic, DeepSeek, etc.).

    Args:
        text: Text to count tokens for

    Returns:
        Exact token count (not estimated)
    """
    if not text:
        return 0

    return len(_tiktoken_encoding.encode(text))


def estimate_tool_tokens(tools: list[Any]) -> int:
    """
    Estimate token consumption for tool definitions.

    Tool definitions are serialized as JSON and sent to LLM with each request.
    This function estimates their token cost.

    Args:
        tools: List of LangChain tool objects

    Returns:
        Estimated token count for all tool definitions
    """
    if not tools:
        return 0

    total_tokens = 0

    for tool in tools:
        try:
            # Build tool schema in OpenAI format
            tool_schema: dict[str, Any] = {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                },
            }

            # Add parameters schema if available
            if hasattr(tool, "args_schema") and tool.args_schema:
                try:
                    # Try Pydantic v2 method (model_json_schema)
                    tool_schema["function"]["parameters"] = tool.args_schema.model_json_schema()
                except AttributeError:
                    # Fallback to Pydantic v1 method (schema)
                    try:
                        tool_schema["function"]["parameters"] = tool.args_schema.schema()
                    except Exception:
                        # Both methods failed, use empty schema
                        tool_name = getattr(tool, "name", "unknown")
                        logger.debug(
                            "Failed to get schema for tool %s, using empty parameters",
                            tool_name,
                        )
                        tool_schema["function"]["parameters"] = {}
                except Exception as e:
                    # model_json_schema() raised an exception
                    tool_name = getattr(tool, "name", "unknown")
                    logger.debug(
                        "model_json_schema() failed for tool %s: %s, trying v1 fallback",
                        tool_name,
                        e,
                    )
                    try:
                        tool_schema["function"]["parameters"] = tool.args_schema.schema()
                    except Exception:
                        tool_schema["function"]["parameters"] = {}

            # Serialize to JSON and count tokens
            schema_str = json.dumps(tool_schema, ensure_ascii=False)
            tokens = count_tokens(schema_str)
            total_tokens += tokens

        except Exception as e:
            tool_name = getattr(tool, "name", "unknown")
            logger.debug(
                "Failed to estimate tokens for tool %s: %s",
                tool_name,
                e,
            )
            # Rough fallback: 1000 tokens per tool
            total_tokens += 1000

    return total_tokens


def _count_tokens_for_message(message: BaseMessage) -> int:
    """
    Token counter for LangChain's trim_messages.

    This function is called by trim_messages for each message.

    Args:
        message: A single message (HumanMessage, AIMessage, SystemMessage,
                 etc.)

    Returns:
        Estimated token count for the message
    """
    content = ""
    if hasattr(message, "content") and message.content:
        content = str(message.content)

    return count_tokens(content)
