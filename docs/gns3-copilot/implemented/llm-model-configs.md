<!--
SPDX-License-Identifier: CC-BY-SA-4.0
See LICENSE file for licensing information.
-->

> This documentation is organized by AI with reference to actual code. AI can make mistakes — please verify against the source code when in doubt.


# LLM Model Configurations API

## Overview

This API provides LLM model configuration management for users and user groups with inheritance support, plus two helper endpoints that let the web UI render a dynamic provider form and fetch each provider's live model catalog.

### Key Features

- **User-level configurations**: Each user can have their own LLM model configurations
- **Group-level configurations**: User groups can share LLM model configurations
- **Inheritance**: Users automatically inherit configurations from their groups (when they have no own configs)
- **Default configuration**: Both users and groups can set a default configuration
- **API Key Encryption**: API keys are automatically encrypted in the database
- **Optimistic Locking**: Prevents concurrent modification conflicts using version tracking
- **Provider schema endpoint**: Declares, per provider, which form fields to render and which capabilities the provider has
- **Live model catalog**: Fetches model names directly from the provider's models API — model names are never hardcoded server-side
- **No sampling parameters**: Requests never carry temperature/top_p; the Anthropic API rejects them on every model and the OpenAI reasoning models reject temperature, so every provider runs at its default temperature

### Inheritance Logic

```
User requests configs:
  ├─ Always return user's own configs (if any)
  └─ Always return inherited group configs (if any)
```

**Note:** Users can see both their own configurations AND configurations inherited from their groups. The `source` field in the response indicates the origin of each configuration.

### Configuration Priority

```
User's own config > User's group config
```

---

## Database Schema

### Table: `llm_model_configs`

| Column | Type | Description |
|--------|------|-------------|
| `config_id` | UUID | Primary key |
| `name` | VARCHAR(100) | Configuration name (table-level for indexing) |
| `model_type` | VARCHAR(50) | Model type (table-level for filtering) |
| `config` | JSON (JSONB on PostgreSQL) | Configuration data (provider, base_url, model, api_key, etc.) |
| `user_id` | UUID (nullable) | Foreign key to users table |
| `group_id` | UUID (nullable) | Foreign key to user_groups table |
| `is_default` | BOOLEAN | Default configuration flag |
| `version` | INTEGER | Optimistic locking version (starts at 0, increments on each update) |
| `created_at` | TIMESTAMP | Creation timestamp |
| `updated_at` | TIMESTAMP | Last update timestamp |

### Model Types

The `model_type` field accepts the following values:
- `text` - Text generation models
- `vision` - Vision/image understanding models
- `stt` - Speech-to-Text models
- `tts` - Text-to-Speech models
- `multimodal` - Multimodal models supporting multiple input types
- `embedding` - Text embedding models
- `reranking` - Reranking models
- `other` - Other model types

### Constraints

- Each config belongs to **either** a user **or** a group (not both)
- Each user can have **at most one** default configuration
- Each group can have **at most one** default configuration
- `version` field is automatically incremented on each update

---

## Supported Providers

Providers are declared in a registry (`gns3server/agent/gns3_copilot/provider_schema.py`) as metadata: fields, capabilities, base_url semantics and defaults. A provider is offered to clients only when it is **declared AND its LangChain integration package is installed**. Adding a provider means declaring metadata + adding the integration package to `ai-requirements.txt` — no hardcoded model names anywhere; model names always come live from the provider's models API.

### Declared Providers

| Provider Value | Integration Package | base_url Default | base_url Format | Notes |
|----------|---------------|------------------|-------------------|-------|
| `deepseek` | `langchain-deepseek` | `https://api.deepseek.com/v1` | URL with `/v1` | |
| `anthropic` | `langchain-anthropic` | `https://api.anthropic.com` | **Bare origin only** — the SDK appends the API path (e.g. `/v1/messages`) | The API rejects sampling parameters on every model |
| `openai` | `langchain-openai` | `https://api.openai.com/v1` | URL with `/v1` | Reasoning models reject `temperature` |
| `google_genai` | `langchain-google-genai` | `https://generativelanguage.googleapis.com` | Bare origin | The SDK sets no HTTP read timeout by itself; the server always sends `timeout`/`max_retries` |

Legacy configurations with an unknown provider (e.g. `ollama`) keep working at runtime if the integration package is present, but they cannot be re-saved to another unknown provider, and they get no entry in the provider schema endpoint.

### Provider Capabilities

Each declared provider carries capability flags that drive which form blocks the web UI renders:

| Capability | Meaning |
|------------|---------|
| `request_controls` | The provider's chat model accepts `timeout`/`max_retries`; when false the `request_timeout` field is hidden |
| `reasoning_toggle` | The provider has a reasoning/thinking mode toggle (reserved) |

All four declared providers currently have `request_controls: true`. There is no `sampling` capability and no temperature field for any provider — see the overview.

### When to Customize `base_url`

The `base_url` field is required in the API schema. The provider schema endpoint supplies each provider's default so the web UI can pre-fill it; you only need to change it when:

1. **Using Ollama or a local endpoint**: e.g., `http://localhost:11434`
2. **Using a proxy or custom endpoint**: If you're accessing the provider through a proxy
3. **Using OpenAI-compatible services**: Such as Azure OpenAI, local deployments, or third-party APIs
4. **Self-hosted or custom deployments**: When running your own model server

### Example Configurations by Provider

#### DeepSeek
```json
{
  "name": "DeepSeek Flash",
  "model_type": "text",
  "provider": "deepseek",
  "model": "deepseek-flash",
  "base_url": "https://api.deepseek.com/v1",
  "context_limit": 128,
  "api_key": "sk-..."
}
```

#### Anthropic
```json
{
  "name": "Claude Opus",
  "model_type": "text",
  "provider": "anthropic",
  "model": "claude-opus-5-5",
  "base_url": "https://api.anthropic.com",
  "context_limit": 1000,
  "api_key": "sk-ant-..."
}
```

#### OpenAI
```json
{
  "name": "GPT-6",
  "model_type": "text",
  "provider": "openai",
  "model": "gpt-6.2-sol",
  "base_url": "https://api.openai.com/v1",
  "context_limit": 1000,
  "api_key": "sk-..."
}
```

#### Google Gemini
```json
{
  "name": "Gemini 4",
  "model_type": "text",
  "provider": "google_genai",
  "model": "gemini-4-hydrogen",
  "base_url": "https://generativelanguage.googleapis.com",
  "context_limit": 1000,
  "api_key": "..."
}
```

> **Note:** Model names in these examples are illustrative. Catalogs change frequently; fetch the current names from the provider models endpoint instead of copying them from documentation.

---

## API Endpoints

### User Configuration Endpoints

| Method | Path | Description | Privilege |
|--------|------|-------------|-----------|
| GET | `/v3/access/llm-model-configs/provider-schema` | Declared provider form schemas (fields + capabilities) | LLMConfig.Audit |
| POST | `/v3/access/llm-model-configs/provider-models` | Fetch one provider's live model catalog | LLMConfig.Audit |
| GET | `/v3/access/users/{user_id}/llm-model-configs` | Get user's effective configs (own + inherited) | LLMConfig.Audit |
| GET | `/v3/access/users/{user_id}/llm-model-configs/own` | Get user's own configs only (returns `List[LLMModelConfigResponse]`, a plain array) | LLMConfig.Audit |
| GET | `/v3/access/users/{user_id}/llm-model-configs/default` | Get user's default configuration | LLMConfig.Audit |
| POST | `/v3/access/users/{user_id}/llm-model-configs` | Create a new configuration | LLMConfig.Modify |
| PUT | `/v3/access/users/{user_id}/llm-model-configs/{config_id}` | Update a configuration | LLMConfig.Modify |
| DELETE | `/v3/access/users/{user_id}/llm-model-configs/{config_id}` | Delete a configuration | LLMConfig.Modify |
| PUT | `/v3/access/users/{user_id}/llm-model-configs/default/{config_id}` | Set default configuration | LLMConfig.Modify |

### Group Configuration Endpoints

| Method | Path | Description | Privilege |
|--------|------|-------------|-----------|
| GET | `/v3/access/groups/{group_id}/llm-model-configs` | Get all group configurations | Group.Audit |
| GET | `/v3/access/groups/{group_id}/llm-model-configs/default` | Get group's default configuration | Group.Audit |
| POST | `/v3/access/groups/{group_id}/llm-model-configs` | Create a new configuration | Group.Modify |
| PUT | `/v3/access/groups/{group_id}/llm-model-configs/{config_id}` | Update a configuration | Group.Modify |
| DELETE | `/v3/access/groups/{group_id}/llm-model-configs/{config_id}` | Delete a configuration | Group.Modify |
| PUT | `/v3/access/groups/{group_id}/llm-model-configs/default/{config_id}` | Set default configuration | Group.Modify |

**Note:** The GET endpoints for groups return the same structure as user endpoints: `configs`, `default_config`, and `total`.

---

## Provider Schema Endpoint

`GET /v3/access/llm-model-configs/provider-schema` returns the renderable form schema for every declared+installed provider, optionally filtered with `?provider=<value>`.

**Response:**

```json
{
  "providers": [
    {
      "provider": "deepseek",
      "display_name": "DeepSeek",
      "integration_module": "langchain_deepseek",
      "capabilities": {"request_controls": true, "reasoning_toggle": true},
      "fields": [
        {
          "name": "model",
          "type": "string",
          "required": true,
          "label": "Model",
          "help": "Model name as spelled by the provider, e.g. deepseek-flash, claude-opus-5-5",
          "placeholder": "deepseek-flash"
        },
        {
          "name": "base_url",
          "type": "string",
          "required": true,
          "label": "Base URL",
          "placeholder": "https://api.deepseek.com/v1",
          "default": "https://api.deepseek.com/v1"
        },
        {
          "name": "context_limit",
          "type": "int",
          "required": true,
          "label": "Context limit (K tokens)",
          "help": "Model context window in K tokens (1000 = 1,000,000 tokens). Check the provider docs for the current value.",
          "default": 1000
        }
      ]
    }
  ],
  "total": 4
}
```

**Field descriptor keys:** `name`, `type` (`string`/`int`/`float`/`bool`/`secret`/`select`), `required`, `label`, `help`, `placeholder`, `default`, `options` (for select), `advanced` (fold into the advanced section of the form).

**`default` vs `placeholder`:** `default` is a real pre-fill value the web UI should put into the form (e.g. the provider's base URL, `context_limit: 1000`); `placeholder` is greyed hint text only, never data. Every declared provider currently ships a base_url default, and `context_limit` defaults to 1000 (= 1,000,000 tokens, the current flagship standard).

---

## Provider Models Endpoint

`POST /v3/access/llm-model-configs/provider-models` fetches one provider's live model catalog, so the web UI can offer a model dropdown instead of free-text input. Model names are never hardcoded server-side; this endpoint is the single source of truth.

**Request:**

| Field | Type | Description |
|-------|------|-------------|
| `provider` | string | Required. One of the declared provider values |
| `base_url` | string (optional) | Overrides the provider's default origin (e.g. a proxy) |
| `api_key` | string (optional) | Provider API key. **Request-scoped**: forwarded to the provider for this one call, never stored or logged |
| `config_id` | UUID (optional) | Edit flow: use the API key stored in this saved configuration when `api_key` is omitted |

```bash
curl -X POST http://localhost:3080/v3/access/llm-model-configs/provider-models \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"provider": "deepseek", "api_key": "sk-..."}'
```

**Response:**

```json
{
  "provider": "deepseek",
  "models": [
    {"id": "deepseek-flash", "display_name": "DeepSeek Flash", "max_input_tokens": 131072},
    {"id": "deepseek-v4-pro", "display_name": "DeepSeek V4 Pro", "max_input_tokens": 131072}
  ],
  "total": 2
}
```

`max_input_tokens` is present only when the provider reports it (Anthropic and Google do; OpenAI-style catalogs list bare ids). For Google the value can be fed straight into `context_limit` after converting to K (`1000000 → 1000`).

**Edit flow (stored key fallback):** when editing an existing configuration the client no longer needs to re-paste the API key — pass `config_id` and omit `api_key`. The server decrypts the stored key of that configuration and uses it. The fallback is **strictly owner-only**: a configuration that belongs to another user is rejected with 400, and there is no superadmin bypass — decrypting and replaying a stored key is an owner-only operation by design. The stored key is also only used when the saved configuration's provider matches the requested `provider`.

**Error mapping:**

| Situation | Result |
|-----------|--------|
| Provider answers 401/403 | 400 with "the provider rejected the API key" |
| Provider answers other non-200 (e.g. 404 for a retired base URL) | 400 carrying the provider's HTTP status; Google's message for retired models names the replacement model |
| Provider unreachable / slower than 10s | 400 "Could not reach ..." |
| No key available (no `api_key`, no usable `config_id`) | 400 "An API key is required to fetch the provider's model list" |
| Unknown `config_id` | 404 |
| Unknown `provider` | 400 |

Surface these messages to the user verbatim — for a retired model name Google's response includes the replacement model, which is exactly what the user needs to fix the configuration.

---

## Request/Response Schemas

### LLMModelConfigCreate

**Required Fields:**

| Field | Type | Description |
|-------|------|-------------|
| `name` | string | Configuration name (1-100 chars) |
| `model_type` | string | Model type (text, vision, stt, tts, multimodal, embedding, reranking, other) |
| `provider` | string | LLM provider (deepseek, anthropic, openai, google_genai). See [Supported Providers](#supported-providers) |
| `base_url` | string | API base URL. The provider schema endpoint supplies the default value to pre-fill |
| `model` | string | Model name — fetch live candidates from the [provider models endpoint](#provider-models-endpoint) |
| `context_limit` | integer | **Model context window limit in K tokens** (e.g., 128 = 128K = 128,000 tokens) |

**Optional Fields:**

| Field | Type | Description |
|-------|------|-------------|
| `api_key` | string | API key (auto-encrypted) |
| `max_tokens` | integer | **⚠️ Reserved for future use, not currently implemented** |
| `context_strategy` | string | Context trimming strategy: "conservative" (60%), "balanced" (75%), "aggressive" (85%). Default: "balanced" |
| `copilot_mode` | string | GNS3-Copilot mode: "teaching_assistant" (diagnostics only, default), "lab_automation_assistant" (full configuration access) or "troubleshooting_injection" (fault injection for training) |
| `max_steps` | integer | Step budget of one copilot turn, counted in model calls (1 LLM call + 1 tool run = 2 steps). The LangGraph recursion limit is derived from it as a safety net. Defaults: 25 teaching_assistant, 50 lab_automation_assistant, 100 troubleshooting_injection |
| `request_timeout` | number | LLM request timeout in seconds (all four declared providers). Default 120. A silent connection fails fast instead of waiting for the SDK default of 600s. Transient transport failures (timeouts, connection cuts, 429/5xx) are retried up to 4 times with exponential backoff |
| `is_default` | boolean | Set as default (default: false) |

**Important Notes:**

- **No temperature field.** Sampling parameters were removed: Anthropic rejects them on every model and OpenAI reasoning models reject temperature. Requests run at each provider's default temperature. A `temperature` key still present in legacy stored configurations is ignored.
- **`context_limit` is required**: You must specify the model's context window limit. Refer to the model provider's official documentation for the current value.
- **Unit is K tokens**: The value is in thousands of tokens (1 K = 1,000 tokens).

**Extra Fields:** Any custom fields are supported for future extensibility.

### LLMModelConfigUpdate

| Field | Type | Description |
|-------|------|-------------|
| `name` | string (optional) | Configuration name |
| `model_type` | string (optional) | Model type |
| `provider` | string (optional) | LLM provider |
| `base_url` | string (optional) | API base URL |
| `model` | string (optional) | Model name |
| `api_key` | string (optional) | API key |
| `max_tokens` | integer or string (optional) | **⚠️ Reserved for future use, not currently implemented**. Accepts integers, null, or the string "null" (which will be converted to null) |
| `context_limit` | integer (optional) | Model context window limit in K tokens |
| `context_strategy` | string (optional) | Context trimming strategy |
| `is_default` | boolean (optional) | Default flag |
| `copilot_mode` | string (optional) | GNS3-Copilot mode: "teaching_assistant" or "lab_automation_assistant" |
| `max_steps` | integer (optional) | Step budget of one copilot turn (LangGraph recursion limit). Leave empty for the per-mode default |
| `request_timeout` | number (optional) | LLM request timeout in seconds. Leave empty for the 120s default |
| `expected_version` | integer (optional) | **Optimistic locking version** |

**Note:** When using `expected_version`, the API will verify the version hasn't changed since you read the data. If it has, you'll receive a 409 Conflict error.

**Reserved Fields:**
- `max_tokens`: Reserved for future implementation. Currently not used by the system. The maximum output tokens are controlled automatically by the LLM provider based on the model and input size.

**Update Limitations:**
- `context_strategy`, `copilot_mode` and `max_steps` can be set to new values but **cannot be cleared to null** via update. This is because the API filters out null values before processing.

### LLMModelConfigResponse

| Field | Type | Description |
|-------|------|-------------|
| `config_id` | UUID | Configuration ID |
| `name` | string | Configuration name |
| `model_type` | string | Model type |
| `config` | LLMModelConfigData | Configuration data (provider, base_url, model, api_key-hidden, etc.) |
| `user_id` | UUID (nullable) | Owner user ID |
| `group_id` | UUID (nullable) | Owner group ID |
| `is_default` | boolean | Default flag |
| `version` | integer | **Current version number** (for optimistic locking) |
| `created_at` | TIMESTAMP | Creation time |
| `updated_at` | TIMESTAMP | Last update time |

### LLMModelConfigInheritedResponse

| Field | Type | Description |
|-------|------|-------------|
| `configs` | list[LLMModelConfigWithSource] | Effective configurations |
| `default_config` | LLMModelConfigWithSource (nullable) | Default configuration (never null if configs list is not empty) |
| `total` | integer | Total count |

**Default Configuration Selection Logic:**
1. User's config marked with `is_default: true` (highest priority)
2. Group's config marked with `is_default: true`
3. First config in the list (user configs come before group configs)

### LLMModelConfigListResponse

| Field | Type | Description |
|-------|------|-------------|
| `configs` | list[LLMModelConfigResponse] | Configuration list |
| `default_config` | LLMModelConfigResponse (nullable) | Default configuration (never null if configs list is not empty) |
| `total` | integer | Total count |

**Default Configuration Selection Logic:**
1. Config marked with `is_default: true`
2. First config in the list (fallback if no default is marked)

**Usage:** This schema is used for group configuration endpoints (e.g., `GET /groups/{group_id}/llm-model-configs`).

### LLMModelConfigWithSource

| Field | Type | Description |
|-------|------|-------------|
| `config_id` | UUID | Configuration ID |
| `name` | string | Configuration name |
| `model_type` | string | Model type |
| `config` | LLMModelConfigData | Configuration data (provider, base_url, model, etc.) |
| `user_id` | UUID (nullable) | Owner user ID |
| `group_id` | UUID (nullable) | Owner group ID |
| `is_default` | boolean | Default flag |
| `version` | integer | Optimistic locking version |
| `created_at` | TIMESTAMP | Creation time |
| `updated_at` | TIMESTAMP | Last update time |
| `source` | string | Source: "user" or "group" |
| `group_name` | string (nullable) | Group name if source is "group" |

---

## Usage Examples

### 1. Create a user configuration

```bash
curl -X POST http://localhost:3080/v3/access/users/{user_id}/llm-model-configs \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "DeepSeek Flash",
    "model_type": "text",
    "provider": "deepseek",
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-flash",
    "context_limit": 128,
    "context_strategy": "balanced",
    "api_key": "sk-xxx",
    "copilot_mode": "teaching_assistant",
    "is_default": true
  }'
```

**Important:**
- `context_limit` is **required** and specified in K tokens (e.g., 128 = 128K = 128,000 tokens)
- Refer to the model provider's official documentation for the current context window size
- **`base_url` is required** - use the provider's default from the schema endpoint, or your own proxy endpoint

**Response:**
```json
{
  "config_id": "uuid-1",
  "name": "DeepSeek Flash",
  "model_type": "text",
  "config": {
    "provider": "deepseek",
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-flash",
    "context_limit": 128,
    "context_strategy": "balanced",
    "api_key": null,
    "copilot_mode": "teaching_assistant"
  },
  "user_id": "uuid-user",
  "group_id": null,
  "is_default": true,
  "version": 0,
  "created_at": "2026-11-29T12:00:00Z",
  "updated_at": "2026-11-29T12:00:00Z"
}
```

**Note:** The `api_key` field is always `null` in responses for security. The API key is encrypted and stored in the database, but never returned via the API.

### 2. Create a group configuration

```bash
curl -X POST http://localhost:3080/v3/access/groups/{group_id}/llm-model-configs \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Claude Opus",
    "model_type": "text",
    "provider": "anthropic",
    "base_url": "https://api.anthropic.com",
    "model": "claude-opus-5-5",
    "context_limit": 1000,
    "context_strategy": "balanced",
    "api_key": "sk-ant-xxx",
    "copilot_mode": "lab_automation_assistant",
    "is_default": true
  }'
```

### 3. Get user's effective configurations (with inheritance)

```bash
curl -X GET http://localhost:3080/v3/access/users/{user_id}/llm-model-configs \
  -H "Authorization: Bearer <token>"
```

**Response (user has both own configs and inherited group configs):**
```json
{
  "configs": [
    {
      "config_id": "uuid-1",
      "name": "DeepSeek Flash",
      "model_type": "text",
      "config": {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "context_limit": 128,
        "context_strategy": "balanced",
        "api_key": null,
        "copilot_mode": "lab_automation_assistant"
      },
      "user_id": "uuid-user",
      "group_id": null,
      "is_default": true,
      "version": 0,
      "created_at": "2026-11-29T14:32:48.158880Z",
      "updated_at": "2026-11-29T14:32:48.158880Z",
      "source": "user",
      "group_name": null
    },
    {
      "config_id": "uuid-2",
      "name": "Claude Opus",
      "model_type": "text",
      "config": {
        "provider": "anthropic",
        "base_url": "https://api.anthropic.com",
        "model": "claude-opus-5-5",
        "context_limit": 1000,
        "context_strategy": "balanced",
        "api_key": null,
        "copilot_mode": null
      },
      "user_id": null,
      "group_id": "uuid-group",
      "is_default": true,
      "version": 0,
      "created_at": "2026-11-29T14:32:48.158880Z",
      "updated_at": "2026-11-29T14:32:48.158880Z",
      "source": "group",
      "group_name": "Developers"
    }
  ],
  "default_config": {
    "config_id": "uuid-1",
    "name": "DeepSeek Flash",
    "model_type": "text",
    "config": { "..." : "..." },
    "user_id": "uuid-user",
    "group_id": null,
    "is_default": true,
    "version": 0,
    "...": "..."
  },
  "total": 2
}
```

**Note:**
- All configs show `config.api_key: null` (always hidden for security)
- `source: "user"` indicates the config belongs to the user
- `source: "group"` indicates the config is inherited from a group
- Configuration fields are nested in the `config` object (same structure as group endpoints)
- `context_limit` is in K tokens (128 = 128K = 128,000 tokens)

### 4. Get group configurations

```bash
curl -X GET http://localhost:3080/v3/access/groups/{group_id}/llm-model-configs \
  -H "Authorization: Bearer <token>"
```

The response structure is the same as user endpoints, with `configs`, `default_config`, and `total` fields. All `api_key` values are `null` for security.

### 5. Update a configuration (without optimistic locking)

```bash
curl -X PUT http://localhost:3080/v3/access/users/{user_id}/llm-model-configs/{config_id} \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v4-pro",
    "context_strategy": "aggressive"
  }'
```

### 6. Update a configuration (WITH optimistic locking)

**Best practice for avoiding concurrent modification conflicts:**

```bash
# Step 1: Read the config (get the current version)
curl -X GET http://localhost:3080/v3/access/users/{user_id}/llm-model-configs/own \
  -H "Authorization: Bearer <token>"

# Response includes "version": 5

# Step 2: Update with expected_version
curl -X PUT http://localhost:3080/v3/access/users/{user_id}/llm-model-configs/{config_id} \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v4-pro",
    "expected_version": 5
  }'

# Response includes incremented "version": 6
```

**If someone else modified the config before you:**

```json
HTTP 409 Conflict
{
  "detail": "Concurrent modification detected. Expected version 5, but current version is 6. Please retry."
}
```

**Client retry flow:**
1. Receive 409 Conflict error
2. Re-fetch the config to get the latest version
3. Apply your changes on top of the latest data
4. Retry the update with the new `expected_version`

### 7. Set default configuration

```bash
curl -X PUT http://localhost:3080/v3/access/users/{user_id}/llm-model-configs/default/{config_id} \
  -H "Authorization: Bearer <token>"
```

### 8. Get default configuration

Get the user's default configuration:

```bash
curl -X GET http://localhost:3080/v3/access/users/{user_id}/llm-model-configs/default \
  -H "Authorization: Bearer <token>"
```

**Note:** This endpoint only returns configurations explicitly marked with `is_default: true`. If no configuration is marked as default, it returns 404.

**If no default configuration is set:**

```json
HTTP 404 Not Found
{
  "detail": "No default LLM model configuration found for user '{user_id}'"
}
```

Get the group's default configuration:

```bash
curl -X GET http://localhost:3080/v3/access/groups/{group_id}/llm-model-configs/default \
  -H "Authorization: Bearer <token>"
```

The response format is the same as for users.

---

**Important Note:** This dedicated `/default` endpoint is different from the `default_config` field in the list response:
- `/default` endpoint: Requires explicit `is_default: true` flag, returns 404 if not found
- `default_config` field in list: Falls back to first config if no explicit default is marked

### 9. Delete a configuration

```bash
curl -X DELETE http://localhost:3080/v3/access/users/{user_id}/llm-model-configs/{config_id} \
  -H "Authorization: Bearer <token>"
```

---

## Error Codes

| Status | Description |
|--------|-------------|
| 200 | Success |
| 201 | Created |
| 204 | Deleted (no content) |
| 400 | Bad request |
| 401 | Unauthorized |
| 404 | Not found |
| **409** | **Conflict (optimistic lock violation)** |
| 500 | Server error |

### 409 Conflict Response

```json
{
  "detail": "Concurrent modification detected. Expected version 5, but current version is 6. Please retry."
}
```

---

## Concurrency Control

### Optimistic Locking

This API uses **optimistic locking** to prevent concurrent modification conflicts:

1. **Version Tracking**: Each configuration has a `version` field that starts at 0 and increments on each update
2. **Read-Modify-Write**: When updating, clients should include the `expected_version` from their last read
3. **Conflict Detection**: If the provided version doesn't match the current version, the update is rejected with HTTP 409

### When to Use Optimistic Locking

**Use `expected_version` when:**
- Multiple users/admins might modify the same configuration
- You want to prevent accidental overwrites of concurrent changes
- Building interactive UIs that display and edit configurations

**Skip `expected_version` when:**
- You're sure no one else is modifying the config

---

## Security Notes

### API Key Encryption

All API keys are encrypted using Fernet symmetric encryption (AES-128-CBC). Encryption keys are stored in `{secrets_dir}/gns3_encryption_key` with 0600 permissions.

### Access Control

All endpoints require appropriate privileges:
- **LLMConfig.Audit**: View configurations, fetch provider schemas and provider model catalogs
- **LLMConfig.Modify**: Create, update, delete user configurations
- **Group.Audit**: View group configurations
- **Group.Modify**: Create, update, delete group configurations

### API Key Visibility

The API implements strict API key visibility controls to protect sensitive credentials:

**Security Policy: API keys are NEVER returned via API endpoints**

| Scenario | User Configs | Group Configs |
|----------|-------------|---------------|
| User viewing own configs | **Hidden (null)** | N/A |
| User viewing inherited group configs | N/A | **Hidden (null)** |
| Admin viewing other users' configs | **Hidden (null)** | N/A |
| Viewing group configs directly (with `Group.Audit`) | N/A | **Hidden (null)** |

**Rules:**
1. **All API responses**: `api_key` field is **always set to `null`** in all API responses
2. **Database storage**: API keys are encrypted using Fernet symmetric encryption before storage
3. **Internal use only**: API keys are only decrypted internally by the system (e.g., when the Copilot Agent makes LLM API calls, or the owner's provider-models fetch reuses their stored key)
4. **Super admins**: Can access the database directly and decrypt any API key using the encryption key - this is by design as super admins have system-level access. Note this does **not** extend to the stored-key fallback of the provider models endpoint, which is strictly owner-only (see below)

**Stored-key fallback is owner-only:** the edit flow of the provider models endpoint decrypts and replays a stored key only when the configuration belongs to the requesting user. A superadmin editing another user's configuration must paste an API key like anyone else — there is no bypass, by design.

**⚠️ Security First Design**
> **API keys are never exposed through the application API.**
>
> - All GET endpoints return `api_key: null`
> - POST/PUT endpoints accept API keys for storage, but responses still return `api_key: null`
> - The provider-models endpoint accepts an `api_key` per request and forwards it to the provider for that single call — it is never stored or logged
> - This prevents API keys from being leaked through logs, browser devtools, or network monitoring
>
> **Design Rationale**: This defense-in-depth approach ensures that even if someone gains access to API logs or responses, they will never find valid API keys.

---

## Migration from Old User Settings API

The old user settings API (`/v3/access/users/{user_id}/profiles`) stored configurations in the `users.model_configs` JSON column. This new API uses a dedicated table with better inheritance support and optimistic locking.

**Migration strategy:**
1. Run the database migration to create the `llm_model_configs` table
2. Optionally migrate existing data from `users.model_configs` to the new table
3. Update clients to use the new API endpoints
4. Update clients to handle `version` field and 409 Conflict errors
5. Deprecate the old `/profiles` endpoints

**Key differences:**
- **Inheritance**: Users without configs inherit from groups (automatic fallback)
- **Optimistic locking**: New `version` field and `expected_version` parameter
- **Dedicated table**: Better query performance and data integrity
- **Transparent encryption**: API keys auto-encrypted/decrypted by the API
- **Model type support**: New `model_type` field for categorizing models (text, vision, stt, tts, multimodal, embedding, reranking, other)
- **Table-level indexing**: `name` and `model_type` stored as table columns for efficient filtering and querying
- **Removed parameters**: `temperature` is no longer accepted or used (providers reject sampling parameters); legacy stored values are ignored

---

## Model Type Filtering

The `model_type` table column enables efficient filtering and querying of configurations by model type:

### Common Use Cases

1. **Filter by model type**: Retrieve only text generation models for chat features
2. **Multi-model applications**: Select appropriate model based on task type (text vs vision vs embedding)
3. **Model type analytics**: Query and analyze usage patterns by model type
4. **Type-specific defaults**: Set different default models for different model types

### Example: Filter text models (client-side)

```python
# After fetching configs, filter by model_type
configs = get_user_configs(user_id)
text_models = [c for c in configs if c["model_type"] == "text"]
vision_models = [c for c in configs if c["model_type"] == "vision"]
```

### Database Index

The `model_type` column is indexed for efficient queries:
```sql
CREATE INDEX idx_llm_model_configs_model_type ON llm_model_configs(model_type);
```

This enables fast lookups when filtering by model type, even with large datasets.

---

## Context Limit Configuration

### What is `context_limit`?

The `context_limit` field specifies the maximum context window size for an LLM model. This is a **required field** for all model configurations.

### Why is it required?

Model providers frequently update their models and change context window sizes. Hardcoding these values in the system would quickly become outdated. Requiring users to configure this field ensures that the system always uses the correct, up-to-date values. The provider schema endpoint pre-fills the form with 1000 (1,000,000 tokens), the current flagship standard, but check the catalog for the model you picked.

### Unit: K tokens

The `context_limit` value is specified in **K tokens** (thousands of tokens) to make it easier to read and write:

| Official Documentation | API Configuration |
|---------------------|-------------------|
| 128,000 tokens | `"context_limit": 128` |
| 1,000,000 tokens | `"context_limit": 1000` |

### How to find the correct value

1. **Check the official documentation** for your model, or fetch the provider's catalog via the provider models endpoint — Anthropic and Google entries carry `max_input_tokens` when reported:
   - OpenAI: https://platform.openai.com/docs/models
   - Anthropic: https://platform.claude.com/docs/en/api/models/list
   - Google: https://ai.google.dev/gemini-api/docs/models
   - DeepSeek: https://api-docs.deepseek.com/

2. **Convert from tokens to K**:
   ```
   context_limit = official_value_in_tokens / 1000

   Example:
   1,000,000 tokens / 1000 = 1000
   ```

### Context Strategy

The optional `context_strategy` field controls how aggressively the system uses the available context window:

| Strategy | Usage | Best For |
|----------|-------|----------|
| `conservative` | 60% of limit | Long outputs, complex tasks, uncertain output size |
| `balanced` (default) | 75% of limit | Most conversations, general use |
| `aggressive` | 85% of limit | Short outputs, analysis tasks, predictable output size |

### Error Handling

If `context_limit` is missing or invalid, the API will return:

```json
HTTP 400 Bad Request
{
  "detail": "context_limit is required (unit: K tokens, e.g., 128 = 128K = 128,000 tokens). Please check your model provider's documentation for the current context window size and specify it in the configuration."
}
```
