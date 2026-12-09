# Production readiness: Claude Managed Agents (CMA) on Amazon Bedrock

A checklist for platform and security teams before a CMA agent goes to production. CMA on Bedrock is in preview, so
check items against the guide. Links mark documented behavior. "(observed, not in the docs)" marks what our runs showed.

## Identity and access
- Use IAM role credentials only ([Signing][sec-sign], [first-agent](../0_quickstart/first-agent/)).
- Give each team, tenant or environment its own project, session role and caller policy, and map users in your app
  ([Responsibility][sec-shared], [Projects][sec-projects], [governance-and-access](governance-and-access/)).
- Tag the session role `ManagedAgentsExecutionRole=enabled`, scope it to that project's models and runtimes, and treat
  `iam:TagRole` as a privilege ([Session role][sec-role]).
- Grant `iam:PassRole` when you name a role on an agent or session, and avoid wildcards ([Caller][sec-caller]).
- Limit session overrides with `bedrock:AnthropicAgentsOverride{Model,System,Skills,Tools,McpServers}` and memory with
  `bedrock:AnthropicMemoryStoreAccess` ([Overrides][sec-over], [governance-and-access](governance-and-access/)).
- Deny on ARNs, not tags, where a Deny must hold at once, since tag changes take up to 15 minutes. Add
  `bedrock:TagResource` to the setup's caller policy for tagged creates ([Tags][sec-tags], [Setup][setup]).

## Tool runner containment and prompt injection
- Treat what the runner can reach as reachable by the model and by anyone whose text reaches it ([Runner][sec-protect]).
- Assume any command can use the runner role's credentials, which outlive the session, and reach any host in public
  network mode ([Commands][sec-command]).
- Don't count on `always_ask`, turning `bash` off or the system prompt as limits ([Other limits][sec-other]).
- Put limits outside the container: a runner role with only `CreateAnthropicSessionConnection`, credentials behind
  Gateway or Lambda, a VPC egress allow list, and a runtime and role per trust level ([Outside][sec-outside]).
- Grant `bedrock-agentcore:InvokeAgentRuntime` to the session role only ([Runner][sec-protect]).
- Set `permission_policy` on every toolset: `always_allow` for sandbox work, `always_ask` for side effects
  ([Tools][tools], [approval-workflow](../2_features_and_patterns/approval-workflow/)).
- A toolset with no policy gets `auto` (observed, not in the docs), and its checks use model tokens
  ([Overview][overview], [migrate-from-claude-platform](../0_quickstart/migrate-from-claude-platform/)).
- Keep secrets out of prompts, messages, `metadata`, descriptions and the container ([Data][sec-data]).
- Run a self-hosted runner where your files and credentials are out of reach ([Self-hosted][sh]).
- Give each subagent only the tools it needs, since threads share one runner ([Tools][tools]).

## Data, encryption and residency
- Schedule deletion of sessions, memory stores, S3 outputs and logs, since archiving keeps the data. Delete sessions
  first, then memory stores, then archive agents, then delete logs and keys ([Data][sec-data], [Cleanup][clean]).
- Export events before you delete, and delete only IDs from a creation ledger ([agents-as-code](agents-as-code/)).
- Redact each memory version for a real deletion ([API][api]).
- Clean up tool-written files in the container, on your machine, in S3 and in systems they changed ([Data][sec-data]).
- Set retention on, or delete, the `/aws/bedrock-agentcore/runtimes/` log groups ([Cleanup][clean]).
- Use your own KMS key for control, and limit it with `kms:EncryptionContext:aws:bedrock:arn` ([Encryption][enc]).
- Model calls follow the account's data retention mode. Claude Fable runs only in `aws_review` mode, account-wide, so
  default to Sonnet or Opus ([Retention][retention], [Setup][setup]).
- Pick the model ID prefix for residency: `us.` serves US Regions, `eu.` EU Regions, `global.` any commercial Region.
  `inference_geo` is refused ([Setup][setup], [Data][sec-data]).
- Check where a call was served in CloudTrail's `additionalEventData.inferenceRegion`, since a `us.` call can run
  outside the calling Region (observed, not in the docs, [observe-a-session](observe-a-session/)).

## Cost
- Budget for Bedrock model prices (`us.` is 10% above `global.` for the 5.5 models), AgentCore Runtime time, and ECR and
  CloudWatch Logs storage, which bill with no session running ([Overview][overview]).
- Record each rate with its source and date, as `prices.py` does ([cost-control](cost-control/)).
- Add your own session guard, since `budget` is refused. Total each `span.model_request_end` and send `user.interrupt`
  past your threshold, as a best effort ([Limits][limits], [cost-control](cost-control/)).
- Expect a small overrun after an interrupt (observed, not in the docs), and record that you interrupted, since the turn
  ends `end_turn` ([cost-control](cost-control/)).
- Use AWS Budgets for account alerts. `AWS/Bedrock` token metrics have no session dimension (observed, not in the docs)
  ([Limits][limits], [observe-a-session](observe-a-session/)).
- Read a session's cost from `usage.list_cost` (global list price) or `session.usage`. With `always_allow`, compare span
  token totals with it, since a gap means missing usage (observed, not in the docs, [cost-control](cost-control/)).
- A pause past 5 minutes expires the prompt cache. Test a cheaper model on your own task first (observed, not in the
  docs, [cost-control](cost-control/)).
- Tag sessions for per-tenant reports, with a tagged session role per tenant as the documented path
  ([cost-control](cost-control/), [governance-and-access](governance-and-access/)).

## Reliability
- Turn SDK retries off for creates and sends, since creates aren't idempotent and the SDK retries timeouts too
  (observed, not in the docs) ([Sessions][sessions], [recover-a-session](recover-a-session/)).
- Put a run ID in `title` and `metadata` on every create, and list sessions for it before you resend. List events before
  you resend a send that got a 500 ([recover-a-session](recover-a-session/)).
- Retry with backoff only 503, 529, a 500 `overloaded, shedding load`, or `x-should-retry: true` ([Sessions][sessions]).
- Pace batch jobs to 60 writes a minute per group, account and Region, and 600 reads. Over it you get 429 with
  `Retry-After: 1` ([Reference][ref], [recover-a-session](recover-a-session/)).
- Reopen a dropped stream, then list events from the last one you saw and skip IDs you have. A stream with no event for
  10 minutes closes, and the session goes on ([Sessions][sessions], [recover-a-session](recover-a-session/)).
- Keep state in S3, a memory store or your app, since the setup template's 15-minute idle timeout can replace a
  container silently (observed, not in the docs) ([Overview][overview], [recover-a-session](recover-a-session/)).
- A session parked on `requires_action` keeps its container, and AgentCore bills that time up to the 8-hour lifetime
  ([Overview][overview], [approval-workflow](../2_features_and_patterns/approval-workflow/)).
- Make long commands safe to run twice, since a call running at the 8-hour container limit can rerun in a new container.
  `bash` stops after 2 minutes unless `timeout_ms` is set ([Reference][ref]).
- Re-attach a self-hosted runner after one hour on an assumed profile. A replacement reruns the pending call, so keep
  both logs (observed, not in the docs) ([Self-hosted][sh], [recover-a-session](recover-a-session/)).
- Don't treat an idle session as success. A refusal ends `end_turn` with `stop_details.type` `refusal`, and
  `retries_exhausted` leaves the session usable ([Sessions][sessions]).
- A coordinator can go idle with `requires_action`, so check `evaluated_permission` first ([Limits][limits]).
- Check refusals and the reply language in evals, not only the stop reason, and name the reply language in the system
  prompt ([evaluate-and-improve](../2_features_and_patterns/evaluate-and-improve/)).
- Log the request ID (`x-amzn-requestid`), status and raw body, as error bodies vary (observed, not in the docs,
  [first-agent](../0_quickstart/first-agent/)).

## Observability and audit
- Know what CloudTrail records: API calls as management events, plus the service's model, runtime and KMS calls with
  your roles. Event, thread and memory access are data events, not yet available ([Observability][obs]).
- Match CloudTrail to a session by role session name, the session ID (observed, not in the docs,
  [observe-a-session](observe-a-session/)).
- Read all thread events, not only the session's (observed, not in the docs, [observe-a-session](observe-a-session/)).
- Enable CloudWatch Transaction Search (per account and Region) and a trace delivery per project ([Observability][obs]).
- Keep your own record of who approved each tool call, since events record the sending role, not the person
  ([Signing][sec-sign], [API][api], [approval-workflow](../2_features_and_patterns/approval-workflow/)).
- One action, `SendAnthropicSessionEvents`, covers messages, approvals and interrupts, so a role that can approve can
  also send messages ([Caller][sec-caller]).

## Change management
- Define agents in git, apply them by name, and pin a version in each session with
  `{"type": "agent", "id": ..., "version": N}` ([API][api], [agents-as-code](agents-as-code/)).
- Record what a version doesn't pin: runtime image, skill folders, runner role, tool code and session role. A role-only
  update adds no version (observed, not in the docs) ([Role][sec-role], [agents-as-code](agents-as-code/)).
- Record the release in the session's own `metadata`, since its copy of the agent has none. Pin `effort` if evals must
  reproduce (observed, not in the docs, [agents-as-code](agents-as-code/)).
- Use `include_archived=true` to list archived items and `GET /agents/{id}?version=N` to read one version (observed, not
  in the docs, [agents-as-code](agents-as-code/)).
- When you upgrade the SDK, check that it doesn't send fields the API refuses ([Limits][limits]).

## Network and preview limits
- For a runner with no internet access, use VPC network mode and an interface endpoint for Amazon Bedrock. It still
  connects out to `bedrock.<region>.amazonaws.com` on port 443 ([Examples][ex], [Outside][sec-outside]).
- Let server-sent events pass a TLS-inspecting proxy unbuffered, call from inside AWS, or poll events ([Stream][ts]).
- Expect IAM action names to change before general availability. Customer audit rights don't apply in the preview, and
  an accepted field doesn't promise its feature works ([Limits][limits]).
- Plan without environments, files, skills and vaults APIs, outcomes, webhooks, scheduled deployments, `url` MCP servers
  or web tools ([Limits][limits], [migrate-from-claude-platform](../0_quickstart/migrate-from-claude-platform/)).
- Check your Region against the guide's list, since the examples ran in us-east-1 only ([Overview][overview]).

[api]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html
[clean]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-cleanup.html
[enc]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-encryption.html
[ex]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-examples.html
[limits]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-limitations.html
[obs]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-observability.html
[overview]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html
[ref]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-reference.html
[retention]: https://docs.aws.amazon.com/bedrock/latest/userguide/data-retention.html
[sessions]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-sessions.html
[setup]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-account-setup.html
[sh]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-self-hosted.html
[tools]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-tools.html
[ts]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-troubleshooting.html
[sec-caller]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-the-caller-s-permissions
[sec-command]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-what-a-command-can-do
[sec-data]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-data-protection
[sec-other]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-other-limits
[sec-outside]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-keep-the-limits-outside
[sec-over]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-limit-session-overrides
[sec-projects]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-projects
[sec-protect]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-protect-the-tool-runner
[sec-role]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-the-session-role
[sec-shared]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-shared-responsibility
[sec-sign]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-sign-requests
[sec-tags]: https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html#claude-managed-agents-bedrock-security-resource-tags
