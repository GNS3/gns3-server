<!--
SPDX-License-Identifier: CC-BY-SA-4.0
See LICENSE file for licensing information.
-->

# GNS3-Copilot AI Assistant Overview

## Overall Architecture

```mermaid
flowchart TB
    subgraph "Client"
        A["Web UI"] --> B["SSE Streaming"]
    end

    subgraph "FastAPI Route Layer"
        B --> C["POST /chat/stream\nPOST /chat/inject"]
        C --> D["Auth + LLM Config Loading\nSet ContextVars"]
    end

    subgraph "AgentService (Project-level)"
        D --> E["LangChain Agent\ncreate_agent + middleware"]
        E --> F["SQLite Checkpointer\ncopilot_checkpoints.db"]
    end

    subgraph "Agent Loop"
        E --> G["model node\nmodel invocation"]
        E --> H["tools node\ntool execution (ToolNode)"]
        E --> I["Copilot middleware\nrequest prep / budget / abort"]
    end

    subgraph "Three Copilot Modes"
        G --> K["teaching_assistant\ndiagnostic read-only"]
        G --> L["lab_automation_assistant\nfull control"]
        G --> M["troubleshooting_injection\nfault injection"]
    end

    subgraph "LLM Config System"
        D --> N["User configs\nGroup config inheritance\nAPI key encryption"]
    end
```

## API Endpoints

| Endpoint | Function |
|---|---|
| `POST /v3/projects/{pid}/chat/stream` | Streaming conversation (SSE), supports three copilot modes |
| `POST /v3/projects/{pid}/chat/inject` | Fault injection entry, auto-switches to `troubleshooting_injection` mode |
| `GET /v3/projects/{pid}/chat/sessions` | List sessions (supports filtering, pagination) |
| `DELETE /v3/projects/{pid}/chat/sessions/{sid}` | Delete session |
| `PATCH /v3/projects/{pid}/chat/sessions/{sid}` | Update session (rename, pin) |
| `POST /v3/projects/{pid}/chat/sessions/{sid}/abort` | Abort an active session |

## LangGraph Agent Workflow

```mermaid
sequenceDiagram
    participant U as User
    participant API as FastAPI
    participant AS as AgentService
    participant MW as Copilot Middleware
    participant LLM as Model Node
    participant Tool as Tools Node

    U->>API: send message
    API->>AS: stream_chat()
    AS->>AS: set ContextVars<br/>(jwt_token, llm_config)

    Note over MW,LLM: every model call
    AS->>MW: wrap_model_call
    MW->>MW: fresh model + mode tools<br/>topology + system prompt + trim
    MW->>LLM: invoke prepared request
    LLM-->>AS: AI reply (may include tool_calls)

    opt has tool calls
        AS->>Tool: execute tools (ToolNode)
        Tool-->>AS: tool results
        AS->>LLM: continue model call
    end

    opt first turn
        AS->>AS: generate title after the turn<br/>(title_generator.py)
    end

    AS-->>API: SSE streaming response
    API-->>U: stream output
```

## Three Copilot Modes

### Mode Comparison

| Mode | Tool Scope | Use Case |
|---|---|---|
| `teaching_assistant` (default) | Diagnostic read-only + packet analysis + node management | Teaching demos, troubleshooting guidance |
| `lab_automation_assistant` | All tools (including config changes) | Lab automation, device configuration |
| `troubleshooting_injection` | Fault injection tool set | Troubleshooting practice, fault simulation |

### Tool Binding Details

| Tool | teaching_assistant | lab_automation_assistant | troubleshooting_injection |
|---|---|---|---|
| `template_list` / `template_get` templates | ✓ | ✓ | |
| `node_create` create nodes | ✓ | ✓ | |
| `node_list` / `node_get` inspect nodes | ✓ | ✓ | |
| `node_update` rename | ✓ | ✓ | |
| `node_start` start nodes | ✓ | ✓ | |
| `node_stop` / `node_suspend` stop/suspend | | ✓ | |
| `node_console_exec` raw console access | | ✓ | |
| `link_create` create links (native, port names) | ✓ | ✓ | |
| `link_list` inspect links | ✓ | | |
| `link_marker` traffic-insight markers | ✓ | | |
| `drawing_create_*` canvas annotations | ✓ | ✓ | |
| `device_show_run` read-only commands | ✓ | ✓ | ✓ |
| `device_config_send` config commands | | ✓ | ✓ |
| `vpcs_config_set` VPCS commands | | ✓ | |
| `device_skill_get` device skills | ✓ | ✓ | |
| `snapshot_list` / `snapshot_create` / `snapshot_delete` / `snapshot_restore` snapshots | | ✓ | |
| `link_update` / `link_available_filters` fault filters | | | ✓ |
| `link_capture_start` / `link_capture_stop` / `link_capture_download` capture | | | ✓ |
| `marker_definition` project-wide markers | | | ✓ |
| `injection_skill_get` fault injection skills | | | ✓ |
| `wait_seconds` boot wait (native) | ✓ | ✓ | |
| `packet_analysis` live packet analysis (native) | ✓ | ✓ | |
| `packet_analysis_skills` protocol knowledge (native) | ✓ | ✓ | |
| `gns3_topology_reader` topology info (native) | | | ✓ |

The mode is selected per request via `copilot_mode` in `CopilotRequestMiddleware` (see `middleware.py`), which picks the corresponding tool list, narrows it to the user's visible MCP tools, and sets `request.tools` — the executor binds them to the fresh model instance built by `create_base_model(llm_config)`.

## Context Window Management

```mermaid
flowchart LR
    A["Model call triggered"] --> B["CopilotRequestMiddleware"]
    B --> C["Inject topology\ninto System Prompt"]
    B --> D["Estimate tool definition\ntoken cost"]
    B --> E["trim_messages\nby strategy"]
    E --> F["conservative 60%\nbalanced 75%\naggressive 85%"]
    F --> G["Invoke LLM"]
```

- Accurate token counting via tiktoken (`cl100k_base`)
- Three trimming strategies: conservative / balanced / aggressive
- Auto-injects `{{topology_info}}` into System Prompt

## Session Management

- Per-project independent SQLite database (`gns3-copilot/copilot_checkpoints.db`)
- Supports pin, rename, delete, history query
- Auto-records token usage, message count, LLM call count

## LLM Config System

| Feature | Description |
|---|---|
| User-level configs | Each user can independently configure provider / model / api_key |
| Group inheritance | Users auto-inherit group config when no personal config is set |
| API key encryption | Auto-encrypted at database storage |
| Optimistic locking | `version` field prevents concurrent modification conflicts |

## Key Design Points

1. **Project-level Isolation** — Each GNS3 project has its own Agent instance and SQLite storage
2. **ContextVars Safe Passing** — JWT token, API key exist only in memory, auto-cleared when request ends
3. **LangChain create_agent Runtime** — Stock model + tool loop with copilot middleware (per-request model/tools/prompt/trimming, step budget wrap-up, abort, tool output formatting)
4. **SSE Streaming** — Real-time push of content / tool_call / tool_start / tool_end / error / done events
5. **Hot Reload** — System Prompt, Skills, Protocols all support runtime reload
6. **Mode-based Tool Sets** — Three copilot modes bind different tools, safely isolated by scenario
