# Permissions

A session involves three identities. Give each only what it needs. The account setup in the CMA user guide
(CloudFormation template or console steps) creates all of them.

| Identity | What it does | Where it comes from |
|---|---|---|
| Caller | Your script. Signs every API request. | A role with the `ClaudeManagedAgentsCaller` policy from the setup |
| Session role | The service assumes it to call the model, AgentCore Gateways, and the runtime | Stack output `SessionRoleArn` |
| Tool runner role | On AgentCore, the container runs as it. Self-hosted, a connect-only role the runner signs with | `CmaToolRunnerRuntimeRole`; self-hosted `SelfHostedRoleArn` |

## Caller

- Only IAM role credentials. IAM users and root get 403.
- Actions are named `bedrock:<Verb>Anthropic<Noun>`, one per route: `CreateAnthropicAgent`,
  `UpdateAnthropicAgent`, `GetAnthropicAgent`, `ListAnthropicAgents`, `ArchiveAnthropicAgent`,
  `ListAnthropicAgentVersions`, `CreateAnthropicSession`, `GetAnthropicSession`, `ListAnthropicSessions`,
  `UpdateAnthropicSession`, `ArchiveAnthropicSession`, `DeleteAnthropicSession`, `GetAnthropicSessionEvents`,
  `SendAnthropicSessionEvents`, `GetAnthropicSessionEventsWithResponseStream`, the `...Thread...` actions, the
  memory store and memory actions, and `CreateAnthropicSessionAttachment` for self-hosted.
- Creating an agent, or a session that names a role, needs `iam:PassRole` on the session role, with
  `iam:PassedToService` = `bedrock.amazonaws.com`. A session that inherits the agent's role doesn't.
- `CreateAnthropicSession` is checked on the new session's ARN, the agent and each agent it calls, each memory
  store, and the runtime ARN (also when you name an endpoint) or the exact self-hosted ARN.
- Creates are checked on `<project ARN>/anthropic-<type>/*`. A policy that names only the project ARN doesn't
  allow them.
- Tags need `bedrock:TagResource` (and `UntagResource`, `ListTagsForResource`) on
  `arn:aws:bedrock:<region>:<account>:project/*/anthropic-agent/*` and the `anthropic-session/*` and
  `anthropic-memory-store/*` prefixes. `bedrock:*Anthropic*` doesn't grant them, and a tagged create fails without them.
- `SendAnthropicSessionEvents` covers messages, confirmations and interrupts alike: an approver can also send
  messages.
- The AWS managed `ReadOnlyAccess` policy doesn't cover the CMA read actions. Grant them by name.
- Setup checks also read the session role's tags (`iam:ListRoleTags`) and the runtime
  (`bedrock-agentcore:GetAgentRuntime`). These are not CMA actions; grant them if the checks need to run.
- Keep `bedrock:CreateAnthropicSessionConnection` away from callers. The setup's caller policy denies it.

## Session role

- Trusts `bedrock.amazonaws.com`, with `aws:SourceAccount` and `aws:SourceArn` conditions, in the caller's account.
- Tagged `ManagedAgentsExecutionRole=enabled`. The service assumes only tagged roles.
- `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` on the inference profiles, the
  `anthropic.*` foundation models in every Region the profile routes to, and the session's project
  (`project/*`, or a list that includes `project/default`).
- `bedrock-agentcore:InvokeAgentRuntime` and `bedrock-agentcore:StopRuntimeSession` on the runtime and
  `<runtime ARN>/runtime-endpoint/*`. Not needed for self-hosted sessions.
- `bedrock-agentcore:InvokeGateway` on each gateway an agent names in `mcp_servers`.
- Claude Fable also needs the account's data retention mode set to `aws_review`.
- A session's role can't change after create. An agent update can set a new role for future sessions.

## Tool runner role

- On AgentCore, every command in the container can read this role's credentials. Give it
  `bedrock:CreateAnthropicSessionConnection` and only the AWS access the agent's commands need. No IAM, network
  or runtime-invoke permissions.
- Self-hosted, assume the connect-only role with a session policy that allows only
  `bedrock:CreateAnthropicSessionConnection` on the one session's ARN. Your own profile must be allowed
  `sts:AssumeRole` on it; the caller policy doesn't grant that.

## Projects

- A resource is found only in its own project; the same ID in another project is a 404.
- Runtimes belong to the account, not a project. Any project's session can use a runtime that both its caller and
  session role may use.
- An archived project is read-only: you can read, archive and delete in it, not create.

## What a 403 tells you

The message names the identity that signed, the action, and the resource. Report those three to the user. A 403
`This service is not available for this account` is not a permissions problem: the account needs access from AWS.
