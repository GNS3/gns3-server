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
Conversation title generation for GNS3-Copilot.

Title generation used to be a graph node; it now runs in the agent service
after a turn completes, on the final state messages. The transcript goes
into a single trailing user message: the current Anthropic models reject
assistant-message prefill (the request must end with a user message), and
the stored message contents may be block lists rather than plain strings
(the .text property flattens both).

Never raises: on any failure a fallback title is returned.
"""

import logging

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from gns3server.agent.gns3_copilot.agent.model_factory import create_title_model
from gns3server.agent.gns3_copilot.skills.registry import get_prompt

logger = logging.getLogger(__name__)

DEFAULT_CONVERSATION_TITLE = "New Conversation"
UNTITLED_SESSION_FALLBACK = "Untitled Session"
TITLE_MAX_LENGTH = 40


async def generate_conversation_title(messages: list[BaseMessage], llm_config: dict) -> str:
    """Generate a conversation title from the final turn's transcript.

    Args:
        messages: The conversation messages of the thread (at least the
            opening user message and the assistant answer).
        llm_config: LLM model config driving the title model.

    Returns:
        A sanitized title string, or a fallback when generation fails.
    """
    if not messages:
        return UNTITLED_SESSION_FALLBACK

    # Load title prompt from external repository
    title_prompt = get_prompt("title")
    if not title_prompt:
        logger.error("Title prompt not found in external repository")
        return _fallback_title(messages)

    # Build the prompt for title generation. The transcript goes into a
    # single trailing user message (see module docstring).
    title_prompt_messages = [
        SystemMessage(content=title_prompt),
        HumanMessage(
            content=(f"User: {messages[0].text}\n\nAssistant: {messages[-1].text}\n\nGenerate the title now.")
        ),
    ]

    # Call the title generation model (create fresh instance for each call)
    try:
        title_model = create_title_model(llm_config=llm_config)
        response = await title_model.ainvoke(title_prompt_messages)
        raw_content = response.text

        new_title = raw_content.strip()

        # Validate the generated title
        if not new_title or len(new_title) < 3:
            raise ValueError(f"Generated title too short or empty: '{new_title}'")

        if new_title in [
            "New Conversation",
            "Untitled Session",
            "GNS3 Session",
        ]:
            raise ValueError(f"Generated title is a default value: '{new_title}'")

        # Safety: truncate long titles and avoid line breaks
        if len(new_title) > TITLE_MAX_LENGTH:
            new_title = new_title[: TITLE_MAX_LENGTH - 3] + "..."

        # Remove unwanted characters
        new_title = new_title.replace("\n", " ").replace('"', "").replace("'", "")

        logger.debug("Generated new title: %s", new_title)
        return new_title

    except Exception as e:
        logger.error(f"Title generation failed: {e}, using fallback")
        return _fallback_title(messages)


def _fallback_title(messages: list[BaseMessage]) -> str:
    """Derive a title from the user's first message, with a final fallback."""
    first_message = messages[0]
    if hasattr(first_message, "text"):
        fallback_title = first_message.text[:30].strip()
        # Remove newlines and extra spaces
        fallback_title = fallback_title.replace("\n", " ").strip()
        # Collapse multiple spaces
        while "  " in fallback_title:
            fallback_title = fallback_title.replace("  ", " ")

        # Truncate if needed
        if len(fallback_title) > 28:
            fallback_title = fallback_title[:28] + ".."

        if fallback_title:
            logger.info("Using fallback title from user message: '%s'", fallback_title)
            return fallback_title

    logger.info("Using final fallback title: '%s'", UNTITLED_SESSION_FALLBACK)
    return UNTITLED_SESSION_FALLBACK
