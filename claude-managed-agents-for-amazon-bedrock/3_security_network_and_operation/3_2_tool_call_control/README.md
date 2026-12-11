# 3.2 Tool call control

Decide which tool calls a Claude Managed Agents for Amazon Bedrock agent may make, with Cedar policies that run outside the model. The policies live in an Amazon Bedrock AgentCore Policy engine attached to the agent's AgentCore Gateway. The gateway checks every tool call against them before it reaches your tool.

> **Public preview.** The service is available in 14 AWS Regions: see the [supported Regions and endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html#claude-managed-agents-bedrock-endpoints). The samples default to US West (Oregon) `us-west-2`, where they were tested; set `AWS_REGION` to use another. The API can change before general availability.

## What this sample is about

You'll put a Lambda function with two tools, `get_order_status` and `refund_order`, behind a gateway with a policy engine in `ENFORCE` mode. Two Cedar policies permit the lookup, and refunds under 100 USD. Claude is asked to look up an order and refund its full 250 USD. The test proves the lookup runs, the refund is denied by the policy engine, Claude reports it couldn't refund, and the function's log shows `refund_order` never ran. It takes about 3 minutes end to end, most of it the deploy.

## Why Cedar policies on the gateway

- **Enforced outside the model.** A prompt can't talk its way past the gateway. Claude Managed Agents for Amazon Bedrock lets the call through (`always_allow`); the gateway refuses it.
- **Conditions on tool input.** Cedar reads the call's arguments (`context.input.amount`), so a rule can be "refunds under 100", not just "refunds yes or no". Claude Managed Agents for Amazon Bedrock's own permission policy is per tool only.
- **Deny by default.** A call that no `permit` covers is denied, so a new tool stays blocked until you write a policy for it.
- **Checked when you write it.** The engine validates each policy against the gateway's tool schemas and refuses ones that are wrong or too broad.

Pick [Approvals](../../0_quickstart/0_1_first_agent_local/1_4_approvals/) if a person should approve each call instead.

## How it works

![Architecture](../../images/architecture_3_tool_call_control.png)

| # | What happens |
|---|---|
| 1 | `npx cdk deploy` in `infra/` creates the Lambda function, the policy engine, the gateway (inbound auth `AWS_IAM`, engine in `ENFORCE`) with the function as its `orders` target, one Cedar policy per file in `policies/`, and the gateway, session and caller roles. |
| 2 | `tool_call_control.py` assumes the caller role and creates an agent that names the gateway as an MCP server (`aws_agentcore_gateway`), with its tools set to `always_allow`. Then it opens a session. |
| 3 | It sends one message: look up order A-1042 and refund the full order total. |
| 4 | Claude calls `orders___get_order_status`, then `orders___refund_order` with `amount: 250`. Claude Managed Agents for Amazon Bedrock sends each MCP call to the gateway itself, signed with SigV4 as the session role. |
| 5 | The gateway asks the policy engine about each call. The lookup is permitted. The refund matches no `permit`, so it's denied. |
| 6 | Only the permitted lookup reaches the function, invoked as the gateway role. |
| 7 | The function logs one JSON line per tool it ran. |
| 8 | The stream carries both tool calls, the lookup's JSON, the refund's `Tool Execution Denied` result and Claude's reply. |
| 9 | The script reads the function's CloudWatch log and checks that only `get_order_status` ran. |
| 10 | The script deletes the session and archives the agent. |

**No tool runner.** The agent's only tools are the gateway's, which Claude Managed Agents for Amazon Bedrock calls itself. So the session uses the `<project ARN>/anthropic-self-hosted` environment and nothing ever attaches to it: no container, runtime or image to deploy.

### The code

| File | What you learn |
|---|---|
| [policies/](policies/) | The two Cedar policies. `allow_order_lookup.cedar` permits `orders___get_order_status`; `allow_small_refunds.cedar` permits `orders___refund_order` `when { context.input.amount < 100 }` |
| [infra/lib/tool-call-control-stack.ts](infra/lib/tool-call-control-stack.ts) | The gateway with its policy engine in `ENFORCE` ([line 98](infra/lib/tool-call-control-stack.ts#L98)), and how each `.cedar` file becomes a policy ([lines 151-159](infra/lib/tool-call-control-stack.ts#L151-159)). Plus every role, with comments on why it needs each permission |
| [tool_call_control.py](tool_call_control.py) | The agent with the gateway as its MCP server ([lines 132-140](tool_call_control.py#L132-140)), the session, and the checks |
| [function/](function/) | `index.py` (the Lambda handler, two tools) and `tool-schema.json` (the tools as the gateway shows them) |
| [sample.env](sample.env) | Region, model and stack name, read by both `infra/` and the script |
| [tests/](tests/) | Unit tests, no AWS calls |

### The roles

| Role | Who uses it | What it may do |
|---|---|---|
| Caller role | `tool_call_control.py` signs every Claude Managed Agents for Amazon Bedrock call as it. Your profile only needs `sts:AssumeRole` on it | Create agents and sessions; name this gateway on an agent; pass the session role; read the function's log. Denied `CreateAnthropicSessionConnection`, so it can never receive tool calls |
| Session role | Claude Managed Agents for Amazon Bedrock assumes it for the agent's sessions, set on the agent as `execution_identity` | Call Claude; invoke this gateway only. The Cedar policies then decide each call |
| Gateway role | The gateway | Invoke the function; read the policy engine and ask it about each call (`GetPolicyEngine`, `AuthorizeAction`, `PartiallyAuthorizeActions`). Without the engine actions every call is denied |

## Before you start

| You need | Install (macOS) or check |
|---|---|
| AWS credentials for an account in a Region where the service is available (`us-west-2` by default), in your default profile or `AWS_PROFILE`. It may be an IAM user: it deploys `infra/` and then only assumes the stack's caller role | `aws sts get-caller-identity` |
| AWS CLI v2 | `brew install awscli` |
| Node.js 18 or later | `brew install node` |
| [uv](https://docs.astral.sh/uv/) | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| CDK bootstrap, once per account and Region | `npx cdk bootstrap aws://<account>/us-west-2` |

No Docker is needed. The CDK CLI reads only your shell's `AWS_PROFILE`, not `sample.env`.

## Steps

| Step | What happens | Touches AWS? | Time |
|---|---|---|---|
| 1 | Clone, and edit `sample.env` if needed | No | 1 min |
| 2 | Deploy the stack | Writes | about 2 min |
| 3 | Run the sample | Writes (cleaned up) | under 1 min |
| 4 | Tear down | Writes | a few min |

### 1. Clone and configure

```bash
cd 3_security_network_and_operation/3_2_tool_call_control
```

The defaults in `sample.env` work as they are. Change `MODEL` or `STACK_NAME` there if you need to; the stack name also names the gateway and the policy engine.

### 2. Deploy the stack

```bash
(cd infra && npm install && npx cdk deploy)
```

Creates everything in step 1 of [How it works](#how-it-works). The engine validates each policy against the gateway's tool schemas as the stack creates it.

### 3. Run it

```bash
uv run tool_call_control.py
```

Passed when `agent.mcp_tool_result (error): Tool Execution Denied` follows the refund, Claude says it couldn't refund, all six checks print `[PASS]`, and the last line starts with `PASS`. The script creates a new agent each run and archives it at the end; agents can only be archived, not deleted.

### 4. Tear down

```bash
(cd infra && npx cdk destroy)
```

Deletes the policies, the gateway and its target, the policy engine, the function, its log group and the three roles.

## What the test checks

| Check | What it proves |
|---|---|
| The lookup was permitted and returned the order | The policy engine permits `orders___get_order_status` for the session role |
| Claude tried the full 250 USD refund | The model did ask for the refund; nothing stopped it before the gateway |
| Every refund was denied by the policy engine | No `permit` covers 250, so the gateway answered `Tool Execution Denied` |
| The function ran `get_order_status` | Permitted calls reach the function |
| The function never ran `refund_order` | The denial happened at the gateway, before the tool |
| Claude replied to the customer | The turn finished normally |

The function's log is read back for up to 60 s, until the lookup's line has arrived. Run the unit tests with `uv run --with anthropic --with boto3 python -m unittest discover tests`.

## Good to know

- **Change a policy.** Edit a `.cedar` file and run `npx cdk deploy` again. Add a file to add a policy. The files name the session role and this gateway with placeholders (`<ACCOUNT_ID>`, `<SESSION_ROLE_NAME>`, `<GATEWAY_ARN>`) that the stack fills in; a placeholder it has no value for fails the synth.
- **Unconditional permits for any caller are refused.** With the default validation mode, a `permit(principal, ...)` fails with `Overly Permissive`. Name the principal, as these policies do.
- **Denied tools still appear in `tools/list`.** The gateway lists the tools a caller might be permitted to call. `refund_order` shows because small refunds are allowed; a tool with no permit at all is hidden from Claude.
- **Try `LOG_ONLY` first in your own setup.** The engine can log decisions without enforcing them: set `mode: 'LOG_ONLY'` in the gateway's `policyEngineConfiguration` and deploy again. The refund then goes through, with the decision in the gateway's traces.
- **Two layers of control.** IAM decides whether the session role may call the gateway at all (`bedrock-agentcore:InvokeGateway` on this gateway only); Cedar decides each tool call, with its input.

## Troubleshooting

| What you see | Fix |
|---|---|
| A policy is `CREATE_FAILED` (in the deploy output or the AgentCore console) with `Overly Permissive` or a schema finding | The policy is too broad, or names a tool or input the gateway doesn't have. Fix the `.cedar` file and deploy again |
| `could not read stack CmaToolCallControl` | Deploy `infra/` first, with the same profile and Region |
| `FAIL: the gateway still answers HTTP 403 after 4 attempts` | The session role can't invoke the gateway. Right after a deploy this is IAM still propagating; the script already retries for a minute. Run it again; if it persists, check the session role's `CallThisGatewayOnly` statement |
| The lookup is denied too | The policy names a different principal than the session that called. Check the rendered policy in the AgentCore console names the stack's session role |
| `[FAIL] the function ran get_order_status` | The log arrived after 60 s, or the caller role can't read the log group. Run again |
