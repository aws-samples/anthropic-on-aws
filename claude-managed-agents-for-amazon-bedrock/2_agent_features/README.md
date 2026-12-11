# 2. Agent features

Add memory, guardrails, multiple agents, event and schedule triggers, durable files, S3, evaluation and per-session overrides to a Claude Managed Agents for Amazon Bedrock agent. Every sample's tools run on an AgentCore Runtime in your account, as in [section 1.1](../1_host_tool_runner/1_1_agentcore_runtime/).

## Focus of this folder

Read the explanation of each feature using the links below.

| Code | What you learn |
|---|---|
| [infrastructure](infra/) | One CDK app: a main stack every sample uses, and two opt-in stacks (see [The stacks](#the-stacks)) |
| [**features**](features.py) | Shared by every sample: settings, stack outputs, the caller role, and a session that deletes itself |
| [2.1 Memory store](2_1_memory_store/README.md) | What an agent learns in one session, a later session knows |
| [2.2 Multi-agent](2_2_multi_agent/README.md) | A coordinator hands work to a researcher and a writer, each in its own thread |
| [2.3 Event-triggered sessions](2_3_event_triggered/README.md) | A file landing in S3 starts a session through EventBridge and Lambda |
| [2.4 Scheduled sessions](2_4_scheduled/README.md) | EventBridge Scheduler runs a session every minute; a memory store carries state |
| [2.5 Session storage](2_5_session_storage/README.md) | A session's files outlast its container |
| [2.6 Evaluation](2_6_evaluation/README.md) | Score a session with AgentCore Evaluations |
| [2.7 Session overrides](2_7_session_overrides/README.md) | One session changes its model, prompt and tools; the agent stays as it was |
| [2.8 Guardrails](2_8_guardrails/README.md) | An Amazon Bedrock guardrail enforced on a session's model calls. Needs its own stack |
| [2.9 S3](2_9_s3/README.md) | Read skills from S3 through S3 Files, and write to a session's own S3 folder. Needs its own stack |

Each sample folder's README explains its feature. This README covers the setup they share.

## The stacks

| Stack | Used by | What it holds | Cost while idle |
|---|---|---|---|
| `CmaAgentFeatures` (main) | Every sample, 2.1 to 2.9 | The tool runner image, two AgentCore Runtimes (one with session storage, one without for 2.5), the session role, the caller role, and 2.3's bucket, rule and function and 2.4's schedule (created off) and function | About nothing |
| `CmaAgentFeaturesGuardrail` | 2.8 | A guardrail the **account** enforces on every call to one model (`GUARDRAIL_MODEL`, Haiku 5.5) | About nothing, but see [2.8](2_8_guardrails/) before you deploy it |
| `CmaAgentFeaturesS3` | 2.9 | A VPC with a NAT gateway, a bucket with an S3 Files file system, and a runtime that can mount S3 | The NAT gateway, about USD 1 a day |

Agents, sessions and memory stores are made by the samples, not the stacks.

### IAM

The main stack's roles serve every sample, and the opt-in stacks reuse them:

| Role | Assumed by | What it may do |
|---|---|---|
| Caller role | You, from the samples (your profile needs only `sts:AssumeRole` on it) | The Claude Managed Agents for Amazon Bedrock API in this account's projects, except connecting a tool runner. Sessions on this section's runtimes only, and on the S3 folders and model profiles they name. Pass the session role to agents. Also the AWS calls the samples make around Claude Managed Agents for Amazon Bedrock: the section's buckets, the two SSM parameters, turning the schedule on and off, reading the functions' logs and the guardrail, and `bedrock-agentcore:Evaluate` on the built-in evaluators |
| Session role | Claude Managed Agents for Amazon Bedrock, for sessions in this account | Call Claude, apply guardrails, and start and stop containers on this section's runtimes |
| Runtime roles (main and S3 stacks) | AgentCore, for that stack's runtimes | Pull the image, write the runtime's logs, connect the tool runner to a session. The S3 stack's also mounts S3 Files read-only and reaches `outputs/<its own session ID>/` |

## Get started

### Prerequisites

| You need | Check |
|---|---|
| `uv` installed | `uv --version` |
| The tool runner downloaded | From the repository root, run `./common/get_tool_runner.sh` |
| Docker, Finch or Podman with BuildKit, running. For Podman or Finch, set `CDK_DOCKER=podman` (or `finch`) when you run `cdk` | `docker buildx version` |
| AWS credentials for an account in a Region where the service is available (`us-west-2` by default), in your default profile or `AWS_PROFILE` | `aws sts get-caller-identity` |
| Node.js 18 or later | `node --version` |
| The account and Region bootstrapped for CDK | `npx cdk bootstrap aws://<account>/us-west-2` from `infra/` |

Run every command from `2_agent_features/`. The samples and `infra/` use your default AWS credentials. To use a named profile, export `AWS_PROFILE`. The samples also read it from [`sample.env`](sample.env), but the CDK CLI doesn't.

### Step 1: Deploy the main stack

```bash
(cd infra && npm install && npx cdk deploy CmaAgentFeatures)   # review the IAM changes, then answer y
```

It takes about 5 minutes, most of it building and pushing the image.

### Step 2: Run 2.1 to 2.7

These need only the main stack. Run any of them, in any order:

```bash
uv run 2_1_memory_store/memory_store.py
uv run 2_2_multi_agent/multi_agent.py
uv run 2_3_event_triggered/event_triggered.py
uv run 2_4_scheduled/scheduled.py
uv run 2_5_session_storage/session_storage.py
uv run 2_6_evaluation/evaluation.py
uv run 2_7_session_overrides/session_overrides.py
```

Each prints one line per session event, and passes when its last line says `PASS`. Each sample's README lists what it checks.

### Step 3: Run 2.8 and 2.9

Each of these needs a stack of its own as well, deployed after the main one. Read the sample's README first: the guardrail stack enforces a guardrail on the whole account's calls to one model, and the S3 stack has a NAT gateway billed by the hour.

```bash
(cd infra && npx cdk deploy CmaAgentFeaturesGuardrail)   # about 1 minute
uv run 2_8_guardrails/guardrails.py

(cd infra && npx cdk deploy CmaAgentFeaturesS3)          # about 10 minutes
uv run 2_9_s3/s3_folders.py
```

### Step 4: Clean up

```bash
uv run cleanup.py                       # archive the cma-features-* agents
(cd infra && npx cdk destroy --all)
```

Run `cleanup.py` before `cdk destroy`, because it signs in as the main stack's caller role. The samples delete their own sessions and memory stores. Destroy `CmaAgentFeaturesGuardrail` as soon as you are done with 2.8, and `CmaAgentFeaturesS3` when you are done with 2.9, to stop the enforcement and the NAT gateway. The S3 stack's deletion can fail while AgentCore still holds the runtime's network interfaces; wait a few minutes and run `cdk destroy` again.

## Troubleshooting

| What you see | Fix |
|---|---|
| `could not read stack CmaAgentFeatures...` | Deploy that stack first, in the same account and Region as `sample.env` |
| `AccessDenied` on `sts:AssumeRole` | Give your profile `sts:AssumeRole` on the main stack's caller role |
| `404` on every call | `AWS_REGION` names a Region where the service isn't available |
| `403 ... bedrock:CreateAnthropicSession on resource: ...` | The caller role may not use that runtime, model or S3 folder. Redeploy the main stack |
| The turn hangs, or a tool call says `No sandbox was available` | The container didn't connect. Read the runtime's log group, `/aws/bedrock-agentcore/runtimes/<runtime ID>-DEFAULT` |
| `exec format error` while building an image | Docker can't run arm64 `RUN` steps. Turn on emulation, or build on an arm64 machine |
