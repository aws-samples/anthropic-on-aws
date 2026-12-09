# Governance and access control

Six IAM policies for the people and programs around a Claude Managed Agents (CMA) deployment, and two scripts that check
them. `matrix.py` runs 82 allow and deny calls through the IAM policy simulator and IAM Access Analyzer. `live_checks.py`
makes the real calls that need no new IAM role: 403s under a session policy, and what the service accepts when
nothing denies it. Nothing here creates or changes an IAM role or policy: the account setup in
[0_quickstart/account-setup](../../0_quickstart/account-setup/) creates the roles. The policies use the `default`
project and `us-east-1`. Put your project ID in place of `default`.

## Prerequisites

- The account setup in [0_quickstart/account-setup](../../0_quickstart/account-setup/), for the stack outputs (`--stack`).
- Python 3.10 or later, and a profile for a caller role in `us-east-1`.
- For `matrix.py`: `iam:SimulateCustomPolicy`, `iam:GetContextKeysForCustomPolicy` and `access-analyzer:ValidatePolicy`.
  With `--contrast` also `iam:GetPolicy` and `iam:GetPolicyVersion`, and with `--stack` `cloudformation:DescribeStacks`.
  None of these change anything, and the Access Analyzer policy check needs no analyzer.
- For `live_checks.py`: `sts:AssumeRole` on the stack's `SelfHostedRoleArn` and, with `--overrides`, the stock caller policy.

## Run

```bash
pip install -r requirements.txt
export AWS_PROFILE=<caller role> AWS_REGION=us-east-1 STACK=claude-managed-agents   # your account stack's name
python3 matrix.py --stack "$STACK" --contrast --probes --json matrix.json   # about 1 minute
python3 matrix.py --no-validate          # without access-analyzer:ValidatePolicy
python3 live_checks.py --stack "$STACK"                # three 403s, nothing created
python3 live_checks.py --stack "$STACK" --overrides    # also 1 agent (kept) and 3 sessions (deleted)
```

`--stack` reads the runtime, session role and caller policy ARNs from the stack, and the script puts your account ID in
place of `111122223333` in memory. The files in `policies/` don't change. `--contrast` adds 8 rows for the stock
`ClaudeManagedAgentsCaller` policy and AWS's `ReadOnlyAccess` (v192, no CMA reads: its `bedrock:ListSessions` is for
Amazon Bedrock Agents). `--json` writes a git-ignored file. `matrix.py` exits 1 on a mismatch, an action name outside the
documented list, or an Access Analyzer finding. `live_checks.py` exits 1 if a narrowed call isn't refused.

## Expected output

```
matrix.py 2026-12-07 05:35:59 UTC, Region us-east-1, boto3 1.44.19, no model calls
policy         call                                                            expected  simulated  label      decided by
builder        create an agent that runs as another role                       deny      deny       simulated  implicitDeny: PassRole on role/SomeOtherRole (no statement allows it)
app            override tools (also tools: [] or null)                         deny      deny       simulated  explicitDeny: CreateAnthropicSession on anthropic-agent/agent_011CZkZAtmR3yMPDzynEDxu7 (NoOverrideTools)
app            start a session tagged needs-approval=true                      allow     -          not run    simulator can't decide TagResource on anthropic-session/*: ...
approver       send to an untagged session                                     deny      deny       simulated  implicitDeny: SendAnthropicSessionEvents on anthropic-session/sesn_... (no statement allows it)
...
82 rows: 76 simulated, 6 not run (the simulator can't decide them), 0 mismatches, 0 lint problems. 229 simulator calls.
Access Analyzer ValidatePolicy (IDENTITY_POLICY)
  control (made-up action and key): 2 findings
    ERROR INVALID_ACTION: The action bedrock:ApproveAnthropicToolUse does not exist.
  builder: 0 findings
  ...
L1 live  session policy observer.json allows the list; the role's own policy doesn't (implicit deny)
      ListAnthropicAgents -> 403 (request req_011ExampleRequest0212)
...
summary: 3 of 3 narrowed calls refused with 403, 3 sessions accepted and deleted, 0 model calls, 0 tokens
```

Run on 2026-12-07 in `us-east-1`, model `us.anthropic.claude-sonnet-5-5` (no model calls), `anthropic[bedrock]==2.17.0`.

## Cost

Nothing for `matrix.py`: the policy simulator and the Access Analyzer policy check are free. `live_checks.py` makes no
model calls, and its sessions get no events, so they use no tokens.

## Clean up

Without `--overrides`, nothing is created, and the assumed-role sessions expire after 15 minutes. With `--overrides`, the
three sessions are deleted in `finally`, and the agent `cma-examples-governance-pin-test` stays. The next run reuses it
unchanged if its live settings match, and otherwise creates its own and leaves the other agent alone. Agents can't be
deleted, only archived. Archive it only if you created it.

## How it works

| Policy | Who, and what it allows | What it refuses |
|---|---|---|
| [builder](policies/builder.json) | Agent developers and CI. Manages agents in the project on Sonnet 5.5 or Haiku 5.5, passes one session role to agents | Sessions, other models, roles or projects, tagging |
| [app](policies/app.json) | The backend that serves users. Starts sessions of one agent on one runtime, attaches memory stores read-only, tags a session `needs-approval=true`, sends events, streams, deletes | One `Deny` each for overriding `model`, `system`, `tools`, `skills`, `mcp_servers`; `PassRole`; listing sessions |
| [observer](policies/observer.json) | On-call and support. Lists and reads agents, sessions, events and threads, streams | Sending events, starting or deleting sessions, reading memories |
| [approver](policies/approver.json) | People who answer `always_ask` confirmations. Reads, streams and sends events on sessions tagged `needs-approval=true` | Other sessions, listing, tagging and untagging (an explicit `Deny`) |
| [auditor](policies/auditor.json) | Security and compliance. Every CMA read in every project, named one by one, plus tags and the encryption configuration | Any write. A wildcard such as `bedrock:*AnthropicMemory*` would also grant `RedactAnthropicMemoryVersion` and memory writes |
| [session-role](policies/session-role.json) | The role sessions run as, tagged `ManagedAgentsExecutionRole=enabled`. Calls Sonnet 5.5 and Haiku 5.5 through their inference profiles in the `default` project, and one tool runner | Other models, runtimes, the CMA API, other projects (every turn fails with `model_request_failed_error`) |

Reading a session returns its system prompt and tools, and events hold what users and tools wrote. Treat the observer,
approver and auditor roles as access to user data. A call is allowed only if every check in it is. CMA checks a session
create on the new session's ARN, its agent, its runtime, each memory store and, for a model override, the inference
profile, so `matrix.py` lists every check per call from the Security page. Before it trusts a check, it simulates `Allow`
and `Deny` on `*` for that action and ARN. If the simulator doesn't allow the first and refuse the second, the row is "not run".

## Limits

- The simulator can't decide `TagResource`, `UntagResource` or `ListTagsForResource` on CMA ARNs, so 6 rows are "not run".
  Tag statements need a live run, and tags take up to 15 minutes to apply, also on a new session. Lists aren't filtered
  by tags, which is why the approver can't list. Where a `Deny` must hold at once, name the ARN or principal.
- The simulator accepts any action name: `bedrock:ApproveAnthropicToolUse`, which doesn't exist, was `allowed` (`--probes`).
  `matrix.py` lints names against the documented list, and Access Analyzer flags the made-up one. Names are from the
  preview and can change. Not run: SCPs, permission boundaries, a live matrix with one role per policy (it needs new
  IAM roles), and a live tag `Deny`.
- No approve-only action exists. `SendAnthropicSessionEvents` carries confirmations, messages and interrupts, with no
  condition key to tell them apart. Keep the approve button in your app, send the event from there, and log who
  approved: CloudTrail has no data events for session events, and `sent_by` holds only the role.
- No per-user isolation inside a project: anyone with a grant on a project's sessions can use every session in it. Use
  one project per team or tenant.
- Observed 2026-12-07, live: on an agent with bash on in v1 and off in v2, a session pinned to v1 got bash on with no
  override field, and nothing in IAM refuses that. To retire a tool, create a new agent without it and move the app
  policy to its ARN. The app policy does refuse a `tools` or `model` override, which were also accepted with no `Deny`.
- Observed, not in the docs: the 403 for `ListAnthropicAgents` under a session policy says "no identity-based policy
  allows" the action, also when the session policy had an explicit `Deny`. Debug with the matrix, not the 403. These
  checks use the stack's self-hosted tool runner role, which trusts the account.
