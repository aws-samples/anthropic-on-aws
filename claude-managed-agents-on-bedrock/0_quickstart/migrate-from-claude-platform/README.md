# Move a Managed Agents app from Anthropic's API to Amazon Bedrock

You run Claude Managed Agents (CMA) on Anthropic's API and want the same agents in your own AWS account, signed with IAM
roles. This example ports one of Anthropic's Managed Agents cookbooks to CMA on Amazon Bedrock and shows every change
and why. The port passes the cookbook's check on Bedrock.

- `before_anthropic.py`: the app on Anthropic's API, from the MIT-licensed [claude-cookbooks](https://github.com/anthropics/claude-cookbooks/blob/main/managed_agents/CMA_iterate_fix_failing_tests.ipynb)
  (`LICENSE-claude-cookbooks`). Not run here: it needs an Anthropic API key.
- `after_bedrock.py`: the same app on Bedrock. Each changed block starts with a `BEDROCK:` comment that names the
  user guide section behind it.
- `port_check.py`: lists each field in an Anthropic-API agent or session body that Bedrock refuses or treats
  differently, with the replacement and the docs link. Sample bodies are in `examples/`.
- `runner.py`, `Dockerfile`: the self-hosted tool runner image with `python3` added, and the host side of its mounts.
  `test_offline.py` needs no AWS and no Docker.

The task: `calc.py` has two planted bugs and `test_calc.py` has three tests that catch them. The agent must make the
tests pass without editing `mean()`. The check runs the original `test_calc.py` with pytest against the agent's
`calc.py`, in a fresh container.

## Prerequisites

- The [account setup](../account-setup/README.md), deployed with `CreateSelfHostedRole=true`, and a profile for a role
  with the `ClaudeManagedAgentsCaller` policy plus `sts:AssumeRole` on `CmaSelfHostedToolRunnerRole`, which the
  caller policy doesn't grant. Note the stack's `SessionRoleArn` and `SelfHostedRoleArn` outputs.
- Python 3.10 or later, and Docker with the image `cma-tool-runner-local`, built as in
  [Build the image](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-self-hosted.html#claude-managed-agents-bedrock-self-hosted-build-the-image).
  The tools run here because the cookbook's tests need `python3`, which that image lacks.

## Run

```bash
docker build --target runner -t cma-examples-migrate-runner .
docker build --target check  -t cma-examples-migrate-check  .
python -m venv .venv && .venv/bin/pip install -r requirements.txt
export AWS_PROFILE=<your profile> AWS_REGION=us-east-1 SESSION_ROLE_ARN=<SessionRoleArn> SELF_HOSTED_ROLE_ARN=<SelfHostedRoleArn>
.venv/bin/python -m unittest test_offline   # no AWS calls
.venv/bin/python after_bedrock.py           # exit 0 only if both turns, the check and cleanup worked
diff before_anthropic.py after_bedrock.py   # every change
.venv/bin/python port_check.py examples/agent_anthropic.json   # no AWS calls; 12 findings. Also session_anthropic.json (7)
.venv/bin/python port_check.py --prove      # sends each unported field to Bedrock; no model calls
```

## Expected output

```text
2026-12-07 06:03:42 UTC, region us-east-1, model us.anthropic.claude-sonnet-5-5, anthropic 2.17.0
[bash]
...
All the assertions from `test_calc.py` pass against `/mnt/workspace/outputs/calc.py`. ...
--- check: pytest test_calc.py on runs/20261206-220342/calc.py ---
3 passed in 0.00s
CHECK PASSED
deleted session sesn_01EgfVh8GhUuzBcdoQCnfUSZHses (31 events saved to runs/20261206-220342/events.json)
archived agent agent_01ESi8psPqkx1f1a6FUaVpTQ
cleaned up
```

Run on 2026-12-07 in us-east-1 with `us.anthropic.claude-sonnet-5-5` and `anthropic[bedrock]==2.17.0`, the tools in
Docker on an Apple silicon Mac. The agent fixed `add()` and `divide()` in 3 bash calls and left `mean()` alone. After
Ctrl-C, cleanup interrupted the running session, deleted it, stopped the runner and archived the agent.

## What changes

| Anthropic's API | Amazon Bedrock | Docs |
|---|---|---|
| `Anthropic()` with `ANTHROPIC_API_KEY`; `client.beta.environments`, `.files`, `.skills`, `.vaults` | `AnthropicBedrock()` from `anthropic[bedrock]` 2.16.0 or later. It signs with SigV4 from an IAM role (not an IAM user), Region from `AWS_REGION`. `.beta` has `agents`, `sessions`, `memory_stores` and `messages` only | [SDKs](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-sdks), [signing](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-endpoint) |
| `model="claude-sonnet-5-5"`, `inference_geo`, `speed: "fast"`; no identity on the agent | An inference profile ID such as `us.anthropic.claude-sonnet-5-5`, whose prefix picks the geography; the other two are refused. `execution_identity` names the IAM role sessions run as, and the caller needs `iam:PassRole` on it | [differences](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-differences), [create an agent](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-create-agent-request) |
| `environments.create(...)`, `environment_id=env.id`; the sandbox has `python3` | No environments API. `environment_id` is an AgentCore Runtime ARN, a runtime endpoint ARN, or `<project ARN>/anthropic-self-hosted`. The guide's image has no `python3`, so the `Dockerfile` adds it | [differences](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-differences), [build the image](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-self-hosted.html#claude-managed-agents-bedrock-self-hosted-build-the-image) |
| `files.upload`, `file` resources at `/mnt/session/uploads/`, outputs in `/mnt/session/outputs/`; work in `/mnt/user` | No files API. A `sandbox_path` resource names a folder the runner holds (a read-only Docker mount for the inputs here), and `is_output: true` marks the output folder (read-write here). On an AgentCore Runtime, use `s3_object` or `s3_mount`. Work in `/mnt/workspace`, where bash starts | [compared](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-limitations.html#claude-managed-agents-bedrock-limitations-compared-with-anthropic-s-api), [resources](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-session-resources), [session](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-self-hosted.html#claude-managed-agents-bedrock-self-hosted-create-the-session-and-its-activation) |
| No policy set: agent toolset `always_allow`, MCP toolsets `always_ask` | Both `auto` (stored as `{"type": "auto", "fallback": {"type": "ask"}}`) or `always_ask`. Set `permission_policy` yourself, as the cookbook does | [Anthropic's page](https://platform.claude.com/docs/en/managed-agents/amazon-bedrock#permission-policy-defaults) |
| `web_fetch`, `web_search`, `url` MCP servers, the Skills API, webhooks, scheduled deployments | Not available. A `configs` entry naming a web tool is refused, even with `enabled: false`. Use `aws_agentcore_gateway` MCP servers and `sandbox_path` or `s3_mount` skill folders. Stream or list events, and start sessions with Amazon EventBridge Scheduler | [differences](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-differences), [compared](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-limitations.html#claude-managed-agents-bedrock-limitations-compared-with-anthropic-s-api) |
| `vault_ids`, `budget`, `user.define_outcome`, `github_repository` resources, `sessions.resources.add` | Refused (`/sessions/{id}/resources` answers 404, so name every resource at create). Use AWS Secrets Manager and a tool that fetches short-lived tokens; total `span.model_request_end` usage and send `user.interrupt`; put the goal in a `user.message` and check the work in your app (pytest here); have the agent clone with a short-lived token | [compared](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-limitations.html#claude-managed-agents-bedrock-limitations-compared-with-anthropic-s-api), [resources](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-session-resources) |
| Unknown fields ignored; the SDK retries twice; `obj._request_id` | Unknown fields get `400`. Creates and sends aren't idempotent, so use `client.with_options(max_retries=0)`. `_request_id` is `None`, because Bedrock sends no `request-id` header. Read `x-amzn-requestid` (an httpx response hook here) | [retries](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-errors-and-retries), [signing](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-endpoint) |

## Cost

The run above used 14 input, 1,020 output, 8,726 cache-read and 1,794 cache-write tokens: about $0.017 at the `us.`
Sonnet 5.5 prices in [prices.py](../../4_manage_and_operate/cost-control/prices.py). The tools run on your machine, so
there is no AgentCore Runtime charge.

## Clean up

The script cleans up on success, on failure and on Ctrl-C: it interrupts a running session and waits up to 60 s for
idle, saves the events (kept until you delete the session), deletes the session, stops the runner container and
archives the agent. If a step fails, it prints `CLEANUP INCOMPLETE. Left:` with the session ID, the agent ID or the
container name, and exits 1. Finish by hand: `docker stop <container>`, delete the session once it is idle, then
archive the agent. `port_check.py --prove` archives the two agents it makes and deletes its one session.

What stays: the archived agent `cma-examples-migrate-iterate` (one per run; agents can't be deleted), `outputs/<time>/`
and `runs/<time>/` on your machine (git ignores both), and the Docker images (remove them with `docker image rm`).

## How it works

- A new agent each run, as in the cookbook, keeps the diff one-to-one. A real app creates its agent once and reuses it
  after checking that its live settings match its own.
- The runner container gets credentials narrowed to the one session and two mounts: `example_data/iterate` read-only
  and `outputs/<time>/` read-write. The agent controls `outputs/<time>/`, symlinks included, so the script never
  writes there. It saves the events, usage, request IDs and a checked copy of `calc.py` to `runs/<time>/`, which
  nothing mounts, and pytest runs on that copy.
- The script exits 1 if a turn ends any way but `end_turn` with no refusal, a turn passes its 15-minute deadline (it
  holds while the stream is quiet, using `events_until` from [first_agent.py](../first-agent/first_agent.py)), the
  check fails, or cleanup leaves anything behind. pytest runs with a two-minute timeout, and the script removes a
  timed-out container by name.
- The table is the API changes. The rest of the diff is what a port needs around the
  same calls: the turn helper, the bounded check, a cleanup that waits before it deletes, and host-side file handling.

## Limits

- Not run: `before_anthropic.py` (it matches cookbook commit 8ad5de6, and every Anthropic-side claim comes from
  Anthropic's docs or the cookbook), an AgentCore Runtime variant, a caller with only the caller policy (an
  administrator role was used), a clean account, an x86-64 host, and apps built on the Claude Agent SDK. Failure
  paths other than Ctrl-C are tested offline only, in `test_offline.py`.
- `port_check.py --prove` sent 30 calls on 2026-12-07 and 3 differ from the guide. The files and skills routes answer
  404 with the bare XML body `<UnknownOperationException/>`, not the documented JSON `not_found_error`.
- `list_cost.amount` read "0", "1" or "2" in our runs. Anthropic's `CMA_cap_session_spend` cookbook reads it in cents,
  and the Bedrock guide names no unit.
- "Write your replies in English." in the system prompt isn't a docs rule. Some Bedrock sessions in our tests replied
  in other languages.
- `runner.py` calls the attachment route with `client.post(..., options={"qualifiers": {"bedrock": "true"}})`, which
  depends on SDK internals.
