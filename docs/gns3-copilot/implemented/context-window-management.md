<!--
SPDX-License-Identifier: CC-BY-SA-4.0
See LICENSE file for licensing information.
-->

> This documentation is organized by AI with reference to actual code. AI can make mistakes — please verify against the source code when in doubt.


# LLM Context Window Management

## Overview

GNS3 Copilot's context window management prevents LLM context overflow by trimming conversation history to fit within configured token limits. It uses tiktoken for accurate token counting, supports three context strategies (conservative/balanced/aggressive), and automatically injects GNS3 topology information into the system prompt before each LLM call.

The trimming runs inside the copilot agent middleware (`CopilotRequestMiddleware`), which prepares every model call of the `create_agent` runtime.

## Architecture

```mermaid
graph TD
    subgraph "context_manager.py"
        E[count_tokens via tiktoken]
        E --> C[estimate_tool_tokens]
        E --> F[_count_tokens_for_message]
        F --> D[trim_messages via LangChain]
    end

    subgraph "middleware.py"
        A[CopilotRequestMiddleware] --> B[_build_system_message]
        A --> H[Fetch topology via GNS3TopologyTool]
        A --> D
    end

    subgraph "gns3_copilot.py"
        G[model node] --> A
        A --> I[handler request.model.bind_tools]
    end

    style A fill:#4a9eff,color:#fff
    style D fill:#ff6b6b,color:#fff
    style E fill:#51cf66,color:#fff
```

## Key Components

| Function | File | Purpose |
|----------|------|---------|
| `CopilotRequestMiddleware` | `middleware.py` | Prepares every model call: tools, model, system prompt, trimming |
| `_build_system_message()` | `middleware.py` | Injects topology into system prompt via `{{topology_info}}` placeholder |
| `_trim_history()` | `middleware.py` | Budget calculation and `trim_messages` call |
| `count_tokens()` | `context_manager.py` | Accurate token counting using tiktoken (`cl100k_base`) |
| `estimate_tool_tokens()` | `context_manager.py` | Estimates token cost of tool definitions (JSON serialization) |
| `_count_tokens_for_message()` | `context_manager.py` | Token counter adapter for LangChain's `trim_messages` |
| `create_base_model()` | `model_factory.py` | Fresh request-scoped model instance from the DB config |

**Token Counting**: Uses tiktoken `cl100k_base` encoding (GPT-4 compatible, 95%+ accuracy for most modern LLMs).

**tiktoken Cache**: Encoding files are cached locally at `<agent_package>/cache/tiktoken/` to avoid repeated downloads. This is configured before tiktoken import via `TIKTOKEN_CACHE_DIR` environment variable.

**Required Dependency**: `tiktoken>=0.8.0` — if not installed, `ModuleNotFoundError` is raised at startup.

## Trimming Process

```mermaid
flowchart TD
    A[Model call starts] --> B[Get llm_config from request context]
    B --> C[Select mode tools + filter by user-visible MCP tools]
    C --> D[Fetch topology via GNS3TopologyTool]
    D --> E{topology data available?}
    E -->|Yes| F[Replace placeholder with topology content]
    E -->|No| G[Replace placeholder with 'No topology information available']
    F --> H[Estimate tool definition tokens]
    G --> H
    H --> I[Calculate history budget]
    I --> J[trim_messages with strategy='last']
    J --> K[request.messages = trimmed history]
    K --> L[handler binds request.tools to request.model]
```

### Token Budget Calculation

```mermaid
flowchart LR
    A["context_limit<br/>(e.g. 128K)"] -->|"× strategy_ratio"| B["Input Budget<br/>(e.g. 96K @ balanced)"]
    B -->|"− tool_tokens"| C["History Budget"]
    C -->|"− system_tokens"| D["trim_messages<br/>max_tokens parameter"]
```

**Key**: The system message is no longer part of the trimmed list — `ModelRequest.system_message` carries it separately, so the budget for history explicitly subtracts both the tool definitions and the system prompt. The resulting arithmetic is identical to the previous behavior (where `trim_messages` counted the system message inside its budget via `include_system=True`).

### Budget Calculation Example

| Step | Calculation | Result |
|------|------------|--------|
| Context limit | 128 (configured) | 128K tokens |
| Strategy ratio | balanced = 0.75 | 128 × 1000 × 0.75 = 96,000 |
| Tool definitions | estimated from JSON schema | ~1,725 tokens |
| System prompt + topology | measured with tiktoken | ~2,000 tokens |
| History budget | 96,000 − 1,725 − 2,000 | **92,275 tokens** |

### Trimming Priority

| Priority | Content | Behavior |
|----------|---------|----------|
| 1 | System message (system prompt + topology) | Always kept — separate `ModelRequest.system_message` field |
| 2 | Tool definitions | Always bound whole (not trimmable) |
| 3 | Latest conversation messages | Kept from newest to oldest |
| 4 | Older conversation history | Discarded first when exceeding budget |

### Edge Case Handling

| Scenario | Behavior |
|----------|----------|
| System + tools > input budget | ERROR log with recommendations (reduce prompt/tools, use larger model, switch to conservative). `trim_messages` is still called — the system message is kept separately, so effectively no history messages will fit. |
| Invalid context_strategy | Falls back to `balanced` with WARNING log |
| `trim_messages` throws exception | Returns untrimmed messages (graceful degradation) |
| Missing `{{topology_info}}` placeholder | System message kept as-is, WARNING log |
| Topology retrieval fails | Injects `"(No topology information available)"` placeholder |
| `llm_config` missing from request context | `ValueError` — the turn ends with an error chunk instead of a silent empty reply |
| `context_limit` missing or invalid | `ValueError` — `context_limit` is required in every LLM config |

## Integration with GNS3 Copilot

**File**: `gns3server/agent/gns3_copilot/agent/middleware.py`

### Why Middleware?

The agent is built with LangChain's `create_agent` runtime. Per-request values (mode tools, model, system prompt, trim budget) are applied in `wrap_model_call`/`awrap_model_call`: the middleware mutates `ModelRequest` (`model`, `tools`, `messages`, `system_message`) before the executor binds the tools and invokes the model. The graph itself is compiled once per project; every value that varies per request comes from the request-scoped LLM config (a contextvar).

### Execution Flow

In `CopilotRequestMiddleware._prepare_request` (sync and async variants share it):

1. Get `llm_config` from request-scoped context variable
2. Select tools based on `copilot_mode` and narrow them to the user's visible MCP tools
3. Retrieve topology via `GNS3TopologyTool._run(project_id)` (project_id rides in state)
4. Build the system prompt with the live topology snapshot → `request.system_message`
5. Strip replayed thinking blocks, trim history → `request.messages`
6. Swap in a fresh model instance → `request.model`, set `request.tools`
7. Call the handler: the executor binds `request.tools` to `request.model` and invokes it

> **Note**: When the step budget ran out (`state.budget_exhausted`, see `TurnControlMiddleware`), `request.tools` is left empty and the budget wrap-up instruction is appended, so the turn ends with a text summary.

## Strategy Implementation

### Context Strategy Ratios

Defined as `CONTEXT_STRATEGY_RATIOS` in `context_manager.py`, with default `DEFAULT_CONTEXT_STRATEGY = "balanced"`.

| Strategy | Input Ratio | Output Reserved | Calculation |
|----------|-------------|-----------------|-------------|
| Conservative | 60% | 40% | `context_limit × 1000 × 0.60` |
| Balanced | 75% | 25% | `context_limit × 1000 × 0.75` |
| Aggressive | 85% | 15% | `context_limit × 1000 × 0.85` |

## Log Output

### Normal Case (topology injected)

```
INFO: Using teaching_assistant mode tools (18 after visibility filtering)
INFO: Topology injected: 7722 chars, nodes: ['netshoot-1', 'R1', 'R2', 'IOU-L3-1', 'IOU-L3-2']
INFO: Context ready: 2 msgs, ~3815 tokens + 1725 tools + 2000 system = 7540 / 128K (5.9%), strategy=conservative
INFO: Messages prepared: 1 → 2
```

### When Trimming Occurs

```
INFO: Using lab_automation_assistant mode tools (24 after visibility filtering)
INFO: Topology injected: 8500 chars, nodes: ['R1', 'R2', ...]
INFO: Messages trimmed: 50 → 25 msgs. Total: ~82000 tokens + 1725 tools + 2000 system = 85725 / 128K (67.0%), strategy=balanced
INFO: Messages prepared: 50 → 25
```

### When Topology is None

```
WARNING: Topology data is None, injecting placeholder
INFO: Context ready: 2 msgs, ~800 tokens + 1725 tools + 2000 system = 4525 / 128K (3.5%), strategy=balanced
```

## Error Handling

| Error | Behavior | Resolution |
|-------|----------|------------|
| tiktoken not installed | `ModuleNotFoundError` at startup | `pip install tiktoken>=0.8.0` |
| `llm_config` missing | `ValueError`, turn ends with an error chunk | A model configuration is required to chat |
| `context_limit` missing | `ValueError` raised | Add `context_limit` to LLM config |
| Invalid `context_limit` | `ValueError` raised | Must be positive integer |
| Invalid `context_strategy` | WARNING, fallback to `balanced` | Use `conservative`/`balanced`/`aggressive` |
| `trim_messages` failure | ERROR log, returns untrimmed messages | Check message format compatibility |

## Related Source Files

- `gns3server/agent/gns3_copilot/agent/middleware.py` — Copilot middleware (request prep, budget, abort, tool output)
- `gns3server/agent/gns3_copilot/agent/context_manager.py` — Token counting helpers
- `gns3server/agent/gns3_copilot/agent/gns3_copilot.py` — Agent assembly on `create_agent`
- `gns3server/agent/gns3_copilot/agent/model_factory.py` — Model creation
