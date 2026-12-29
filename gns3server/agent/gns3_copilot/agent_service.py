# SPDX-License-Identifier: GPL-3.0-or-later
#
# GNS3-Copilot - AI-powered Network Lab Assistant for GNS3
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
# Copyright (C) 2025 Yue Guobin (岳国宾)
# Author: Yue Guobin (岳国宾)
#
# Project Home: https://github.com/yueguobin/gns3-copilot
#
"""

GNS3 Copilot Agent Service

Provides project-level Agent instances with SQLite checkpoint management.
Each project has its own AgentService with a dedicated checkpoint database
in the project directory.
"""

import asyncio
import json
import logging
import os
from datetime import datetime
from typing import Any, AsyncGenerator, Dict, List, Optional
from uuid import uuid4

import aiosqlite
from langchain_core.messages import BaseMessage, HumanMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from gns3server.agent.gns3_copilot.agent.gns3_copilot import (
    build_copilot_agent,
    graph_recursion_limit,
    resolve_recursion_limit,
)
from gns3server.agent.gns3_copilot.agent.middleware import (
    check_abort_flag,
    clear_abort_flag,
    set_abort_flag,
)
from gns3server.agent.gns3_copilot.agent.title_generator import (
    DEFAULT_CONVERSATION_TITLE,
    generate_conversation_title,
)
from gns3server.agent.gns3_copilot.chat_sessions_repository import (
    ChatSessionsRepository,
)
from gns3server.agent.gns3_copilot.gns3_client.context_helpers import (
    set_current_jwt_token,
    set_current_llm_config,
)
from gns3server.agent.gns3_copilot.utils.error_handler import format_error_message
from gns3server.agent.gns3_copilot.utils.message_converters import (
    convert_langchain_to_openai,
)
from gns3server.agent.gns3_copilot.utils.tool_call_stream import (
    ToolCallStreamAccumulator,
)

log = logging.getLogger(__name__)


class AgentService:
    """
    Project-level Agent Service with async checkpoint management.

    Manages a LangGraph agent instance with SQLite-based state persistence
    for a single GNS3 project.
    """

    def __init__(self, project_path: str):
        """
        Initialize AgentService for a project.

        Args:
            project_path: Path to the GNS3 project directory
        """
        self.project_path = project_path
        self._checkpointer: Optional[AsyncSqliteSaver] = None
        self._checkpointer_conn: Optional[aiosqlite.Connection] = None
        self._checkpointer_path: Optional[str] = None
        self._graph = None
        self._init_lock = asyncio.Lock()
        self._initialized = False

    def abort_session(self, session_id: str):
        """
        Signal abort for a session.

        Args:
            session_id: Session identifier
        """
        set_abort_flag(session_id)
        log.info("Abort signal set for session: %s", session_id)

    def _get_checkpoint_dir(self) -> str:
        """Get or create the checkpoint directory for this project."""
        checkpoint_dir = os.path.join(self.project_path, "gns3-copilot")
        os.makedirs(checkpoint_dir, exist_ok=True)
        return checkpoint_dir

    async def _get_checkpointer(self) -> AsyncSqliteSaver:
        """
        Get or create the SQLite checkpointer for this project.

        Returns:
            AsyncSqliteSaver instance
        """
        async with self._init_lock:
            if self._checkpointer is not None:
                return self._checkpointer

            checkpoint_dir = self._get_checkpoint_dir()
            checkpointer_path = os.path.join(checkpoint_dir, "copilot_checkpoints.db")

            log.debug("Creating checkpointer at: %s", checkpointer_path)

            # Close existing connection if switching projects
            if self._checkpointer_conn:
                try:
                    await self._checkpointer_conn.close()
                    log.debug("Closed previous checkpointer connection")
                except Exception as e:
                    log.warning("Error closing old checkpointer connection: %s", e)

            # Create new connection
            conn = await aiosqlite.connect(checkpointer_path)
            # Enable WAL mode for better concurrent performance
            await conn.execute("PRAGMA journal_mode=WAL;")
            self._checkpointer_conn = conn  # Save connection reference to prevent GC
            self._checkpointer = AsyncSqliteSaver(conn)

            # CRITICAL: Initialize database schema
            await self._checkpointer.setup()

            # Create chat_sessions table in the same database
            await self._create_chat_sessions_table(conn)

            self._checkpointer_path = checkpointer_path
            self._initialized = True

            log.info("Project checkpointer created at: %s", checkpointer_path)
            return self._checkpointer

    async def _create_chat_sessions_table(self, conn: aiosqlite.Connection):
        """
        Create the chat_sessions table in the checkpoint database.

        Args:
            conn: aiosqlite connection
        """
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT UNIQUE NOT NULL,
                user_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                title TEXT DEFAULT 'New Conversation',

                -- Statistics
                message_count INTEGER DEFAULT 0,
                llm_calls_count INTEGER DEFAULT 0,
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                total_tokens INTEGER DEFAULT 0,

                -- Timestamps
                last_message_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                -- Reserved fields (JSON strings)
                metadata TEXT DEFAULT '{}',
                stats TEXT DEFAULT '{}',

                -- Pin feature
                pinned BOOLEAN DEFAULT FALSE
            )
        """)

        # Create indexes
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_thread_id ON chat_sessions(thread_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_user_project ON chat_sessions(user_id, project_id)")

        # Check if pinned column exists, add it if not (migration for existing
        # databases)
        cursor = await conn.execute("PRAGMA table_info(chat_sessions)")
        columns = await cursor.fetchall()
        column_names = [col[1] for col in columns]

        if "pinned" not in column_names:
            log.debug("Adding pinned column to existing chat_sessions table")
            await conn.execute("ALTER TABLE chat_sessions ADD COLUMN pinned BOOLEAN DEFAULT FALSE")
            await conn.commit()

        # Create pinned index (after column is guaranteed to exist)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pinned_updated ON chat_sessions(pinned DESC, updated_at DESC)"
        )

        await conn.commit()
        log.debug("chat_sessions table created in checkpoint database")

    async def _get_graph(self):
        """Get or compile the LangGraph agent."""
        if self._graph is None:
            checkpointer = await self._get_checkpointer()
            self._graph = build_copilot_agent(checkpointer=checkpointer)
            log.info("LangGraph agent compiled for project: %s", self.project_path)
        return self._graph

    async def stream_chat(
        self,
        message: str,
        session_id: str,
        project_id: Optional[str] = None,
        user_id: Optional[str] = None,
        jwt_token: Optional[str] = None,
        mode: str = "text",
        llm_config: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Stream chat responses from the agent.

        Args:
            message: User message
            session_id: Session/thread ID for conversation continuity
            project_id: GNS3 project ID (optional, for context)
            user_id: User ID for metadata tracking
            jwt_token: JWT token for API authentication (optional)
            mode: Interaction mode (default: "text")
            llm_config: LLM configuration dict (provider, model, api_key,
                       etc.)

        Yields:
            Dict containing SSE-compatible response chunks
        """
        log.info(
            "Stream chat started: project_id=%s, user_id=%s, session_id=%s, mode=%s",
            project_id,
            user_id,
            session_id,
            mode,
        )

        # Ensure checkpointer is initialized
        checkpointer = await self._get_checkpointer()

        # Get or create chat session
        repo = ChatSessionsRepository(checkpointer.conn)
        session = await repo.get_session_by_thread(session_id)
        is_new_session = session is None

        if is_new_session:
            # Create new session
            copilot_mode = (llm_config or {}).get("copilot_mode", "teaching_assistant").lower()
            session = await repo.create_session(
                thread_id=session_id,
                user_id=user_id or "",
                project_id=project_id or "",
                title="New Conversation",
                copilot_mode=copilot_mode,
            )
            log.debug("Created new chat session: thread_id=%s, copilot_mode=%s", session_id, copilot_mode)

        # Set request-scoped context variables (memory-only, not persisted)
        if jwt_token:
            set_current_jwt_token(jwt_token)
            log.debug("JWT token set in context")
        if llm_config:
            set_current_llm_config(llm_config)
            log.debug(
                "LLM config set in context: provider=%s, model=%s",
                llm_config.get("provider"),
                llm_config.get("model"),
            )

        # Build config - only thread-safe identifiers
        # The turn budget is the per-mode default, or max_steps from the
        # LLM model config when set (1 LLM call + 1 tool run = 2 steps).
        # The middleware enforces it by counting model calls; the LangGraph
        # recursion limit is only the safety net and must be enlarged to
        # cover the middleware hook nodes (see graph_recursion_limit).
        copilot_mode = (llm_config or {}).get("copilot_mode", "teaching_assistant").lower()
        turn_budget = resolve_recursion_limit(llm_config)
        recursion_limit = graph_recursion_limit(turn_budget)
        log.debug(
            "Using turn budget %d (recursion_limit %d) for copilot_mode %s",
            turn_budget,
            recursion_limit,
            copilot_mode,
        )

        config = {
            "configurable": {
                "thread_id": session_id,
                "project_id": project_id,
            },
            "metadata": {
                "user_id": user_id,
                "copilot_mode": copilot_mode,  # Store mode in checkpoint metadata
            },
            "recursion_limit": recursion_limit,
        }

        # Build inputs. budget_exhausted is reset per user turn: the
        # checkpoint keeps it from a previous turn that ended on a summary.
        # session_id/project_id ride in state for the abort middleware and
        # the topology injection; model_calls/model_call_budget drive the
        # step budget bookkeeping.
        inputs = {
            "messages": [
                HumanMessage(
                    content=message,
                    id=str(uuid4()),
                    metadata={"created_at": datetime.utcnow().isoformat()},
                )
            ],
            "budget_exhausted": False,
            "model_calls": 0,
            "model_call_budget": turn_budget,
            "session_id": session_id,
            "project_id": project_id,
        }

        # Clear abort flag for this session at the start of stream
        clear_abort_flag(session_id)
        log.debug("Abort flag cleared for session: %s", session_id)

        # Get the compiled graph
        graph = await self._get_graph()
        log.debug("LangGraph graph obtained, starting stream")

        # Track statistics for session update
        message_count = 1  # User message
        llm_calls_count = 0
        input_tokens = 0
        output_tokens = 0
        last_message_at = datetime.utcnow().isoformat()

        # Track if we've counted the AI response for this turn
        ai_response_counted = False
        tool_messages_counted = 0

        # Initialize tool call stream accumulator for handling progressive
        # tool call arguments
        tool_call_accumulator = ToolCallStreamAccumulator()

        # Track if stream was aborted
        stream_aborted = False

        # Stream events
        try:
            async for event in graph.astream_events(inputs, config=config, version="v2"):
                event_type = event.get("event", "")
                data = event.get("data", {})

                # Track LLM calls and tokens
                if event_type == "on_chat_model_start":
                    llm_calls_count += 1
                    log.debug("LLM call started, count=%d", llm_calls_count)

                elif event_type == "on_chat_model_end":
                    # Extract token usage from response metadata
                    # Try multiple possible locations where token usage
                    # might be stored
                    token_info_found = False

                    # Method 1: response.usage_metadata
                    response = data.get("response", {})
                    if hasattr(response, "usage_metadata"):
                        usage = response.usage_metadata
                        if usage:
                            input_tokens += usage.get("input_tokens", 0)
                            output_tokens += usage.get("output_tokens", 0)
                            token_info_found = True

                    # Method 2: output.usage_metadata
                    if not token_info_found:
                        output_msg = data.get("output", {})
                        if hasattr(output_msg, "usage_metadata"):
                            usage = output_msg.usage_metadata
                            if usage:
                                input_tokens += usage.get("input_tokens", 0)
                                output_tokens += usage.get("output_tokens", 0)
                                token_info_found = True

                    # Method 3: Check data directly for token usage fields
                    if not token_info_found:
                        if "input_tokens" in data:
                            input_tokens += data.get("input_tokens", 0)
                        if "output_tokens" in data:
                            output_tokens += data.get("output_tokens", 0)
                        if "input_tokens" in data or "output_tokens" in data:
                            token_info_found = True

                    # Count AI response as one message (only once per turn)
                    if not ai_response_counted:
                        message_count += 1
                        ai_response_counted = True

                # Track tool messages
                elif event_type == "on_tool_end":
                    message_count += 1  # Tool result message
                    tool_messages_counted += 1
                    log.debug("Tool message counted, message_count=%d", message_count)

                # Convert event to chunk for SSE streaming
                # Use accumulator for on_chat_model_stream events to handle
                # progressive tool calls
                if event_type == "on_chat_model_stream":
                    chunks = tool_call_accumulator.process_event(event)
                    for chunk in chunks:
                        # Add session_id to each chunk
                        chunk["session_id"] = session_id
                        log.debug(
                            "Yielding accumulated chunk: type=%s",
                            chunk.get("type"),
                        )
                        yield chunk
                else:
                    # Use stateless converter for other events
                    converted = self._convert_event_to_chunk(event, session_id)
                    if converted:
                        # The ToolNode runtime does not surface the tool
                        # call id in the event metadata; recover it from the
                        # streamed tool call so the web UI can match the
                        # executing/completed state to the tool call card.
                        if converted.get("type") in ("tool_start", "tool_end"):
                            converted["tool_call_id"] = tool_call_accumulator.tool_call_id_for(
                                converted.get("tool_name", "")
                            )
                        log.debug("Yielding chunk: type=%s", converted.get("type"))
                        yield converted

            # Check if stream was aborted and yield tool_end events for aborted tools
            if check_abort_flag(session_id):
                log.info("Stream aborted, yielding tool_end events: session_id=%s", session_id)
                # Get final state to find aborted tool messages
                final_state = await graph.aget_state(config)
                if final_state and "messages" in final_state.values:
                    for msg in final_state.values["messages"]:
                        # Check if this is an aborted tool message
                        if hasattr(msg, "metadata") and msg.metadata.get("aborted"):
                            yield {
                                "type": "tool_end",
                                "tool_name": getattr(msg, "name", "unknown"),
                                "tool_output": msg.content if hasattr(msg, "content") else "",
                                "session_id": session_id,
                            }

            # Update session statistics after successful stream
            await repo.update_session(
                thread_id=session_id,
                message_count=message_count,
                llm_calls_count=llm_calls_count,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                last_message_at=last_message_at,
            )
            log.info(
                "Session statistics updated: thread_id=%s, messages=%d, llm_calls=%d, tokens=%d+%d=%d",
                session_id,
                message_count,
                llm_calls_count,
                input_tokens,
                output_tokens,
                input_tokens + output_tokens,
            )

            # Auto-generate the title on the first turn of a session. This
            # used to be a graph node; it runs after the turn now (see
            # title_generator.py) and writes straight to the session.
            current_session = await repo.get_session_by_thread(session_id)
            if current_session and current_session.title == DEFAULT_CONVERSATION_TITLE:
                try:
                    final_state = await graph.aget_state(config)
                    messages = final_state.values.get("messages", []) if final_state else []
                    if messages:
                        generated_title = await generate_conversation_title(messages, llm_config or {})
                        if generated_title and generated_title != current_session.title:
                            await repo.update_session(thread_id=session_id, title=generated_title)
                            log.info(
                                "Auto-generated title synced: thread_id=%s, title=%s",
                                session_id,
                                generated_title,
                            )
                except Exception as title_error:
                    log.warning("Title generation failed for %s: %s", session_id, title_error)

        except Exception as e:
            log.error("Error in stream_chat: %s", e, exc_info=True)
            yield {
                "type": "error",
                "error": format_error_message(e),
                "session_id": session_id,
            }

    def _convert_event_to_chunk(self, event: Dict[str, Any], session_id: str) -> Optional[Dict[str, Any]]:
        """
        Convert LangGraph event to API response chunk.

        Args:
            event: LangGraph event from astream_events
            session_id: Session ID for the response

        Returns:
            Dict for SSE response or None if event should be filtered

        Note:
            on_chat_model_stream events are handled by
            ToolCallStreamAccumulator before calling this method, so they are
            not processed here.
        """
        event_type = event.get("event", "")
        data = event.get("data", {})

        if event_type == "on_tool_start":
            # Tool execution started
            # Extract tool_call_id from event metadata to associate with
            # the tool_call event. The ToolNode runtime carries the id but
            # does not surface it in the event metadata, so the chunk keeps
            # the empty string the web UI has always received.
            tool_call_id = event.get("metadata", {}).get("tool_call_id") or ""
            return {
                "type": "tool_start",
                "tool_name": event.get("name", ""),
                "tool_call_id": tool_call_id,
                "session_id": session_id,
            }

        elif event_type == "on_tool_end":
            # Tool execution completed. The create_agent ToolNode invokes
            # tools with the full tool-call shape, and langchain 1.x answers
            # that input with a ToolMessage whose content is the tool result
            # already JSON-serialized. Unwrap it; raw dict/list outputs
            # (direct tool invocation shape) are JSON-serialized here.
            output = data.get("output", "")
            if isinstance(output, BaseMessage):
                output = output.content
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False, indent=2)
            return {
                "type": "tool_end",
                "tool_name": event.get("name", ""),
                "tool_output": output,
                "session_id": session_id,
            }

        return None

    async def get_history(self, session_id: str, limit: int = 100) -> Dict[str, Any]:
        """
        Get conversation history for a session.

        Args:
            session_id: Session/thread ID
            limit: Maximum number of messages to retrieve

        Returns:
            Dict containing thread_id, title, and messages
        """
        config = {"configurable": {"thread_id": session_id}}

        try:
            checkpointer = await self._get_checkpointer()
            repo = ChatSessionsRepository(checkpointer.conn)
            graph = await self._get_graph()
            state = await graph.aget_state(config)

            if state and "messages" in state.values:
                messages = []
                for msg in state.values["messages"][-limit:]:
                    messages.append(self._convert_message_to_dict(msg))

                # The title lives in the session row (it is generated by the
                # agent service after the first turn, not inside the graph).
                session = await repo.get_session_by_thread(session_id)
                title = session.title if session else DEFAULT_CONVERSATION_TITLE

                return {
                    "thread_id": session_id,
                    "title": title,
                    "messages": messages,
                }
        except Exception as e:
            log.error("Error getting history: %s", e, exc_info=True)

        return {
            "thread_id": session_id,
            "title": "New Conversation",
            "messages": [],
        }

    def _convert_message_to_dict(self, msg) -> Dict[str, Any]:
        """Convert a LangChain message to OpenAI-compatible dict format."""
        return convert_langchain_to_openai(msg)

    async def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """
        Get a chat session by thread ID.

        Args:
            session_id: Session/thread ID

        Returns:
            Session dictionary or None when the session does not exist
        """

        checkpointer = await self._get_checkpointer()
        repo = ChatSessionsRepository(checkpointer.conn)
        session = await repo.get_session_by_thread(session_id)
        return session.to_dict() if session else None

    async def list_sessions(
        self, user_id: Optional[str] = None, copilot_mode: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        """
        List chat sessions for this project.

        Args:
            user_id: Filter by user ID (optional)
            copilot_mode: Filter by copilot mode (optional)
            limit: Maximum number of sessions to return

        Returns:
            List of session dictionaries
        """
        checkpointer = await self._get_checkpointer()

        repo = ChatSessionsRepository(checkpointer.conn)
        sessions = await repo.list_sessions(user_id=user_id, copilot_mode=copilot_mode, limit=limit)
        return [s.to_dict() for s in sessions]

    async def delete_session(self, session_id: str) -> bool:
        """
        Delete a chat session and its checkpoints.

        Args:
            session_id: Thread ID to delete

        Returns:
            True if deleted, False if not found
        """
        checkpointer = await self._get_checkpointer()

        repo = ChatSessionsRepository(checkpointer.conn)
        return await repo.delete_session(session_id)

    async def rename_session(self, session_id: str, new_title: str) -> Optional[Dict[str, Any]]:
        """
        Rename a chat session.

        Args:
            session_id: Thread ID
            new_title: New title

        Returns:
            Updated session dictionary or None
        """
        checkpointer = await self._get_checkpointer()

        repo = ChatSessionsRepository(checkpointer.conn)
        session = await repo.update_session(thread_id=session_id, title=new_title)
        return session.to_dict() if session else None

    async def pin_session(self, session_id: str, pinned: bool = True) -> Optional[Dict[str, Any]]:
        """
        Pin or unpin a chat session.

        Args:
            session_id: Thread ID
            pinned: True to pin, False to unpin

        Returns:
            Updated session dictionary or None
        """
        checkpointer = await self._get_checkpointer()

        repo = ChatSessionsRepository(checkpointer.conn)
        session = await repo.pin_session(thread_id=session_id, pinned=pinned)
        return session.to_dict() if session else None

    async def close(self):
        """
        Close the checkpointer connection and cleanup resources.
        """
        async with self._init_lock:
            if self._checkpointer_conn:
                try:
                    # Add timeout to prevent blocking on database close
                    await asyncio.wait_for(self._checkpointer_conn.close(), timeout=5.0)
                    log.debug(
                        "Checkpointer connection closed for: %s",
                        self.project_path,
                    )
                except TimeoutError:
                    log.warning(
                        "Checkpointer connection close timeout for: %s (forcing cleanup)",
                        self.project_path,
                    )
                except Exception as e:
                    log.warning("Error closing checkpointer connection: %s", e)
                finally:
                    self._checkpointer_conn = None
                    self._checkpointer = None
                    self._graph = None
                    self._initialized = False
