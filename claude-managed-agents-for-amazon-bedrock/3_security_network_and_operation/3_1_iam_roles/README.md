# 3.1 IAM roles

This sample explains the 3 IAM roles a Claude Managed Agents for Amazon Bedrock deployment needs, and one optional role. Every role is tested as a role that has only its own policy, with calls that must succeed and calls that must fail.

> **Public preview.** The service is available in 14 AWS Regions: see the [supported Regions and endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html#claude-managed-agents-bedrock-endpoints). The samples default to US West (Oregon) `us-west-2`, where they were tested; set `AWS_REGION` to use another. The API can change before general availability.

## What this sample is about

You create three test roles (operator, tool runner, auditor) that only your own role can assume, plus a fourth that holds only the old action names. A script signs in as each one and tries allowed and forbidden calls against the Claude Managed Agents for Amazon Bedrock API. The session role is the deployment's fourth role. The service assumes it, never you, so the script checks its trust policy and tag and uses the IAM policy simulator for its permissions. It takes about 5 minutes end to end.


## How it works

![Architecture: you assume the operator role to create an agent and session and pass the session role; Claude Managed Agents for Amazon Bedrock assumes the session role, which calls the model and one runtime; the tool runner connects with its own role; you assume the auditor role to read](../../images/architecture_3_iam_roles.png)

| # | What happens |
|---|---|
| 1 | You sign in as the role in `AWS_PROFILE` and assume the operator role. Its trust policy names only your role. |
| 2 | The operator creates an agent with `role_arn` = the session role, then a session that inherits it. Claude Managed Agents for Amazon Bedrock checks `iam:PassRole` on the session role, which the operator holds for that one role and only for `bedrock.amazonaws.com`. |
| 3 | Claude Managed Agents for Amazon Bedrock assumes the session role for the session. Its trust policy allows only `bedrock.amazonaws.com`, only from this account and only for this account's sessions, and the role must carry the tag `CMAExecutionRole=enabled` or `ManagedAgentsExecutionRole=enabled`. |
| 4 | The session role calls the Claude model and starts the one AgentCore Runtime it is allowed to. |
| 5 | The tool runner in that runtime runs as the tool runner role. Its only permission is `bedrock:CreateAnthropicSessionConnection`, and it dials out to the Claude Managed Agents for Amazon Bedrock relay with it. |
| 6 | You assume the auditor test role. |
| 7 | The auditor lists and reads agents, sessions and events. Every write is refused. |

## The four roles

All ARNs below are in `arn:aws:bedrock:<REGION>:<ACCOUNT_ID>:` form. The templates are in `iam/`.

### 1. Operator (`iam/operator-policy.json`)

| | |
|---|---|
| Who uses it | A developer, CI job or application that creates agents and runs sessions |
| Trust | Your own identity. In a real deployment this is the role your people or pipeline already sign in as, and you attach the policy to it. The test role trusts exactly one role ARN in this account |
| Can | Create, list, get, update and archive agents that use an Anthropic inference profile. Create and list sessions on its agents and the one runtime. Get, delete, send events to, list events of and stream a session. Request an `attachment_token` for a self-hosted runner. Pass the one session role to Claude Managed Agents for Amazon Bedrock |
| Resources | `project/default` (list), `project/default/anthropic-agent/*`, `project/default/anthropic-session/*`, `inference-profile/*.anthropic.*` and `foundation-model/anthropic.*` (create and update agents), the runtime ARN (create sessions). `iam:PassRole` only on the session role, only to `bedrock.amazonaws.com`, only with `iam:AssociatedResourceArn` = an agent or a session in `project/default` |
| Can't | Connect to a session (`CreateAnthropicSessionConnection`: a caller that connects would receive the session's tool calls instead of its runner). Pass any other role. Assume the session role. Create or edit IAM. Call the model or AgentCore directly. Use memory stores or read threads (add them, see below) |

### 2. Session role (`iam/session-role-trust.json`, `iam/session-role-policy.json`)

| | |
|---|---|
| Who uses it | The Claude Managed Agents for Amazon Bedrock service, once per session. No person or program assumes it |
| Trust | `bedrock.amazonaws.com` only, with `aws:SourceAccount` = your account and `aws:SourceArn` like `project/*/anthropic-session/*` in your account and region. Tag `CMAExecutionRole=enabled` or `ManagedAgentsExecutionRole=enabled` |
| Can | `bedrock:InvokeModel` and `InvokeModelWithResponseStream` on Anthropic models. `bedrock-agentcore:InvokeAgentRuntime` and `StopRuntimeSession` on one runtime and its endpoints |
| Can't | Call any other runtime or any non-Anthropic model. Read S3 or any data. Call IAM or the Claude Managed Agents for Amazon Bedrock API. Be assumed by a person (the operator tries and is refused) |
| Add when you use it | A gateway tool: `bedrock-agentcore:InvokeGateway` on that gateway's ARN. Nothing else |

The sample reuses the session role and runtime that the [quickstart](../../0_quickstart/0_2_first_agent_agentcore/0_1_admin/SETUP.md) created and never changes them. The quickstart scopes the runtime by name prefix (`<runtime name>-*`) because AgentCore adds a random suffix after the role exists. The template here uses the exact runtime ARN, which you can do once the runtime exists.

### 3. Tool runner role (`iam/runner-role-policy.json`)

| | |
|---|---|
| Who uses it | The process that runs the Claude Managed Agents for Amazon Bedrock tool runner: an AgentCore Runtime container, a Lambda MicroVM or your own server |
| Trust | The compute service that hosts the runner, limited to your account (and to the one runtime or function when the service supports it). The test role trusts your role instead, because a test cannot run as the service |
| Can | `bedrock:CreateAnthropicSessionConnection` on `project/default/anthropic-session/*` |
| Can't | Everything else in Claude Managed Agents for Amazon Bedrock: create or list agents, read or send session events, request an attachment. Connect to a session in another project |
| Add for the host | What the host needs to run, such as ECR pull and CloudWatch Logs. Keep it narrow: the model's commands run as this role |

### 4. Auditor (`iam/auditor-policy.json`)

| | |
|---|---|
| Who uses it | A security or operations reviewer |
| Trust | Your reviewers' identity. The test role trusts one role ARN in this account |
| Can | List agents and sessions, get an agent and its versions, get a session and list its events |
| Can't | Create, update, archive or delete anything. Send events. Stream events. Request an attachment. Pass a role |

## Get Started

### Prerequisites

| You need | Check |
|---|---|
| The quickstart done in this account: it creates the session role and the AgentCore Runtime this sample reads | `aws bedrock-agentcore-control list-agent-runtimes` lists your runtime |
| A profile that signs as an IAM role (Claude Managed Agents for Amazon Bedrock rejects IAM users) and may create IAM roles and read IAM | `aws sts get-caller-identity` shows `assumed-role` |
| Python 3.9 or later and the AWS CLI | `python3 --version; aws --version` |

Run every command from `3_security_network_and_operation/3_1_iam_roles/`. The scripts read the profile from [`sample.env`](sample.env).


### 1. Clone and configure

```bash
cd 3_security_network_and_operation/3_1_iam_roles
```

In `sample.env`, set `AWS_PROFILE`. The sample finds the session role and the runtime by name, so also set `SESSION_ROLE_ARN` and `RUNTIME_NAME` to what your quickstart created. With the quickstart defaults (no `NAME_SUFFIX`) the defaults in `sample.env` already match. With a suffix such as `Qs2`, the values are `SESSION_ROLE_ARN=arn:aws:iam::123456789012:role/ClaudeManagedAgentsPreviewInferenceServiceRoleQs2` and `RUNTIME_NAME=cma_tool_runner_Qs2`. The quickstart's `.state.json` and `aws bedrock-agentcore-control list-agent-runtimes` show the exact names.

### 2. Set up Python

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r scripts/requirements.txt
```

### 3. Create the test roles

```bash
bash scripts/setup.sh
```

Creates `CmaIamSampleOperator`, `CmaIamSampleToolRunner`, `CmaIamSampleAuditor` and `CmaIamSampleOldNames`. Each trusts only the role in `AWS_PROFILE` and has one inline policy. Safe to rerun.

### 4. Run the matrix

```bash
python3 scripts/matrix.py
```

Signs in as each test role and makes the calls in the matrix below. Passed when it prints `45/45 checks passed`. The agent, the sessions and the one bash turn it creates are deleted or archived at the end. If a run was interrupted: `python3 scripts/matrix.py cleanup`.

### 5. Tear down

```bash
bash scripts/teardown.sh
```

Ends anything an interrupted run left behind and deletes the four test roles. Type `yes` to confirm. Agents can only be archived, so archived agents stay in the project.

## What the test checks

`matrix.py` prints `[n/7]` before each check and `PASS` or `FAIL` for every call. An allowed call must return 2xx. A forbidden call must return 403 with "not authorized" (or `AccessDenied` for IAM and STS calls), so a bad request or a throttle never counts as a denial. Timings are from our test runs.

| Check | What it proves | Time |
|---|---|---|
| 1. Operator allowed calls | Create agent and session, pass the session role, run one bash turn as the session role, open the stream, request an attachment, clean up | about 15 s |
| 2. Operator denied calls | PassRole of any other role (on the agent and on the session), a runner's connection and IAM writes are refused | about 3 s |
| 3. Session role | Trust, tag and permissions are as tight as the table says | about 3 s |
| 4. Tool runner role | It may connect and nothing else | about 2 s |
| 5. Auditor | It reads everything it should, can't stream and writes nothing | about 2 s |
| 6. Old action names | A role with only the pre-Nov 2026 names is refused everywhere | about 2 s |
| 7. Clean up | The operator deletes the session and archives the agent | about 2 s |

The matrix, from the last run (45 of 45 passed). "Real" means the call went to the Claude Managed Agents for Amazon Bedrock or IAM API signed as that role. "Simulated" means IAM's policy simulator evaluated the role's policy, which is the only way to test a role that no person can assume or a call that needs a live connection.

| Role | Call | Expected | Checked by |
|---|---|---|---|
| Operator | Create an agent with `role_arn` = the session role | allow | real |
| Operator | Create a session with `role_arn` = the session role | allow | real |
| Operator | Send a message and read events: bash ran as the session role | allow | real |
| Operator | Open the session's event stream | allow | real |
| Operator | Create a self-hosted session and its `attachment_token` | allow | real |
| Operator | Delete the session, archive the agent | allow | real |
| Operator | Create an agent or a session with `role_arn` = a role that is not the session role | deny (`iam:PassRole`) | real |
| Operator | `CreateAnthropicSessionConnection` | deny | simulated |
| Operator | `iam:CreateRole` | deny | real |
| Operator | Assume the session role | deny | real |
| Session role | Trust is only `bedrock.amazonaws.com`, this account, this account's sessions | pass | read from IAM |
| Session role | Tag `CMAExecutionRole=enabled` or `ManagedAgentsExecutionRole=enabled` | pass | read from IAM |
| Session role | `InvokeModelWithResponseStream` on an Anthropic model | allow | simulated |
| Session role | `InvokeAgentRuntime` on the sample's runtime | allow | simulated |
| Session role | `InvokeAgentRuntime` on any other runtime | deny | simulated |
| Session role | `InvokeModel` on a non-Anthropic model | deny | simulated |
| Session role | `s3:GetObject`, create an agent, `iam:PassRole` | deny | simulated |
| Tool runner | `CreateAnthropicSessionConnection` on a session in `project/default` | allow | simulated |
| Tool runner | `CreateAnthropicSessionConnection` on a session in another project | deny | simulated |
| Tool runner | Create an agent, list agents, read or send session events | deny | real |
| Auditor | List agents, get an agent, list its versions, list sessions, get a session, list its events | allow | real |
| Auditor | Open the event stream, create an agent, archive an agent, send events, delete a session, request an attachment | deny | real |
| Old names | List agents, get an agent, create a session, get a session, list its events | deny | real |
| Old names | `CreateAnthropicSessionConnection` with only `AnthropicAgentsConnectSession` | deny | simulated |

## Good to know

- **Streaming is its own permission.** `GetAnthropicSessionEventsWithResponseStream` is separate from `GetAnthropicSessionEvents`. A role that lists events but not streams gets a 403 on `events/stream`.
- **Authorization runs before the lookup.** A role without permission gets 403 even for an ID that doesn't exist, so a 403 never reveals whether an agent or session exists.
- **Other actions you may need.** Multi-agent sessions read threads with `GetAnthropicSessionThreads` and `GetAnthropicSessionThreadEvents` on the session. Memory stores use `ListAnthropicMemoryStores` on `project/default`, and `Create`, `Get`, `Update`, `Delete` and `ArchiveAnthropicMemoryStore`, `GetAnthropicMemories`, `GetAnthropicMemory`, `CreateAnthropicMemory`, `UpdateAnthropicMemory` and `DeleteAnthropicMemory` on the store. A session with a store attached also checks `CreateAnthropicSession` on the store's ARN. Add them to the operator only when you use those features.
- **Which role an error names.** The 403 message names the role that signed the call and the exact action and resource, so you can paste it into a policy. A `PassRole` refusal names `iam:PassRole` and the role.
- **IAM is eventually consistent.** A role created a few seconds ago can take up to a minute to be assumable or usable by the service. `matrix.py` waits for it.
- **Monitoring.** In our tests Claude Managed Agents for Amazon Bedrock API calls did not appear in CloudTrail. Model calls appear under the session role as `InvokeModelWithResponseStream`.

## Troubleshooting

| What you see | Fix |
|---|---|
| `AWS_PROFILE must sign as an IAM role` | Claude Managed Agents for Amazon Bedrock rejects IAM users. Use a profile that assumes a role |
| `... is not tagged CMAExecutionRole=enabled or ManagedAgentsExecutionRole=enabled` | Use the quickstart's session role, or tag yours: `aws iam tag-role --role-name <role> --tags Key=ManagedAgentsExecutionRole,Value=enabled` |
| `runtime ... not found` | Set `RUNTIME_NAME` in `sample.env` to the runtime your quickstart created (`aws bedrock-agentcore-control list-agent-runtimes`) |
| `cannot assume CmaIamSample...` after 90 s | Your profile's role changed since `setup.sh`. Rerun `setup.sh` to refresh the trust policy |
| A FAIL on an allowed call with 403 right after `setup.sh` | IAM hasn't caught up. Rerun `matrix.py` after a minute |
| `session role ... could not be assumed` | The session role isn't tagged or its trust policy is wrong. Check the session role rows of the matrix |

## What's inside

```
sample.env               settings every script reads; edit before you start
scripts/                 setup.sh, matrix.py (run and cleanup), teardown.sh, lib.sh
iam/                     test role trust, operator, tool runner, auditor, old-names and session role templates
tests/                   unit tests, no AWS calls: python3 -m unittest discover tests
```
