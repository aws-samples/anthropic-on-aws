# 2.7 Session overrides

A session starts with a copy of its agent's configuration. With **`agent_with_overrides`**, one session can change its copy, its model, system prompt, tools, MCP servers or skills, without changing the stored agent or any other session.

## How it works

Name the agent as an object instead of an ID when you create the session:

```json
POST /sessions
{
  "agent": {
    "type": "agent_with_overrides",
    "id": "agent_...",
    "model": "us.anthropic.claude-opus-5-5",
    "system": "You are a concise assistant. Always answer in French, in one sentence.",
    "tools": [{ "type": "agent_toolset_20260401", "default_config": { "enabled": false } }]
  },
  "environment_id": "arn:aws:bedrock-agentcore:...:runtime/..."
}
```

| Step | What the sample shows |
|---|---|
| 1. Session A uses the agent as stored | Its copy has the stored model, and it runs bash when asked |
| 2. Session B overrides three fields | `GET /sessions/{id}` shows the other model and the French prompt. Asked to run bash, it answers in French and runs no tool |
| 3. The stored agent | Still has its own model, system prompt and version |

## Run it

From `2_agent_features/`, with the main stack deployed:

```bash
uv run 2_7_session_overrides/session_overrides.py
```

It takes about 30 seconds and passes when its last line says `PASS: 7/7 checks passed`.

## What each override is checked against

| Override | Extra permission the caller needs |
|---|---|
| `model` | `bedrock:CreateAnthropicSession` on the model's inference profile, `arn:aws:bedrock:<region>:<account>:inference-profile/<model id>`. The main stack's caller role has it |
| `mcp_servers` | `bedrock:CreateAnthropicSession` on each AgentCore Gateway it names |
| `skills` with an `s3_mount` folder | `bedrock:CreateAnthropicSession` on the folder's S3 ARN |
| `system`, `tools` | None |

## Good to know

- **Overrides are set at create.** An update (`POST /sessions/{id}`) can replace the copy's tools or MCP servers, but not its skills, model or system prompt.
- **Another execution role.** A create can also name a different role in `execution_identity`. That needs `iam:PassRole` on it, associated with the new session's ARN, and the role needs the service trust and the `ManagedAgentsExecutionRole` tag.
- **Admins can forbid overrides.** Each overridden field sets a Bool condition key on the agent's ARN, such as `bedrock:AnthropicAgentsOverrideTools`, so a `Deny` on `CreateAnthropicSession` can refuse sessions that override it. A session can still pin an older version of its agent, which can bring other tools.
- **Use it for** per-tenant prompts, A/B tests of a model or prompt, and turning tools off for a read-only user, all on one stored agent.
