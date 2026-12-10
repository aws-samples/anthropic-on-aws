# Agent and session configuration

Shapes as the CMA on Bedrock API takes them. Pass each top-level key as a keyword argument to
`beta.agents.create` / `update` or `beta.sessions.create`.

## Agent

| Field | Value |
|---|---|
| `name` | Up to 256 characters. Use it to find the agent again. |
| `model` | An inference profile ID, such as `us.anthropic.claude-sonnet-5-5`. |
| `system` | Up to 100,000 characters. Say the reply language here. A system prompt asks; it enforces nothing. |
| `execution_identity` | `{"type": "aws_role", "role_arn": "<session role ARN>"}`. Required on create. Needs `iam:PassRole`. |
| `tools` | A list of the entries below. |
| `mcp_servers` | `[{"type": "aws_agentcore_gateway", "name": "tickets", "gateway_arn": "<gateway ARN>"}]`, up to 20. |
| `skills` | Up to 20 paths. See Skills. |
| `multiagent` | `{"type": "coordinator", "agents": [{"type": "agent", "id": "agent_..."}, {"type": "self"}]}`, up to 20 agents, one level deep. |
| `description`, `metadata` | Free text, and up to 16 string pairs. |

`update` takes `version` (the version you read) plus the fields to change. A config change makes a new version;
an update that changes nothing, or only the role, does not.

## Tools

```python
{"type": "agent_toolset_20260401",                              # bash, read, write, edit, glob, grep
 "default_config": {"permission_policy": {"type": "always_allow"}},
 "configs": [{"name": "write", "enabled": False},
             {"name": "bash", "permission_policy": {"type": "always_ask"}}]}

{"type": "custom", "name": "get_rate", "description": "...",    # runs in your app
 "input_schema": {"type": "object", "properties": {...}, "required": [...]}}

{"type": "mcp_toolset", "mcp_server_name": "tickets",          # one per mcp_servers entry, same name
 "default_config": {"permission_policy": {"type": "always_ask"}},
 "configs": [{"name": "tickets___search_tickets", "permission_policy": {"type": "always_allow"}}]}

{"type": "memory_toolset_20261030"}                             # with a memory_store session resource
```

Permission policies: `always_allow` runs the call; `always_ask` stops the turn for a `user.tool_confirmation`;
`auto` (the default when unset) checks each call with another model, which costs tokens that no event shows.
`read`, `glob` and `grep` are not checked under `auto`. MCP tool names are `<target>___<tool>`.

## Skills

A skill is a folder with a `SKILL.md` whose front matter has `name` and `description`. One path can hold many
skill folders.

```python
skills=[{"type": "sandbox_path", "path": "/opt/skills"}]        # a folder inside the tool runner
```

- On AgentCore the folder must be in the image (rebuild and update the runtime to change it). Self-hosted, mount
  it into the container, read-only, under `/mnt/workspace` (such as `/mnt/workspace/skills`): `read` refuses
  paths outside the working directory (`path escapes the workspace`), and the model falls back to `bash cat`. An S3 folder works too, as `{"type": "s3_mount", ...}` on a V2 runtime.
- At session start the service lists each skill's name and description to the model when the agent has `bash`.
  The model reads `SKILL.md` with the `read` tool, so keep `read` on: a session with skills and `read` off fails
  to create (`Missing required tool`).
- At most 100 skills listed per session. The path can't be `/mnt/memory` or under it, and the session's
  `working_directory` can't be at or under a skills path.

## Session

```python
session = once.beta.sessions.create(
    agent=agent.id,                         # or {"type": "agent", "id": ..., "version": 2} to pin a version
    environment_id=os.environ["RUNTIME_ARN"],
    title="ticket 1234", metadata={"ticket": "1234"},
    resources=[{"type": "memory_store", "memory_store_id": "memstore_...", "access": "read_only"}],
)
```

| Field | Value |
|---|---|
| `environment_id` | Runtime ARN, runtime endpoint ARN, or `<project ARN>/anthropic-self-hosted`. The project ARN is the agent's `resource_arn` without its last two segments. |
| `working_directory` | Default `/mnt/workspace`. |
| `resources` | Memory stores, `sandbox_path` folders to tell the agent about, `s3_mount` and `s3_object` entries; 20 in all, plus 8 memory stores. Only at create. |
| `initial_events` | Up to 50 `user.message` events, so no separate send. |
| `agent` as `agent_with_overrides` | `{"type": "agent_with_overrides", "id": ..., "model": ..., "system": ..., "tools": ...}` changes only this session's copy. |
| `execution_identity` | Another session role, with `iam:PassRole`. Can't change later. |

The session's role, model and tools are fixed at create. An update can change `title`, `metadata`, and the
session's copy of `tools` and `mcp_servers` while idle.
