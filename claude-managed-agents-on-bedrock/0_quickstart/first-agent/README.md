# Your first agent

Create an agent, run one session, and watch each step as it happens. The agent uses bash to look at the machine its
tools run on, writes the result to `report.md`, reads the file back, and replies. You meet the four things every Claude Managed Agents (CMA)
app uses: an agent, a session, its event stream, and its token usage. The same script runs the tools on Amazon
Bedrock AgentCore Runtime (the default) or in Docker on your machine (`--self-hosted`). It never changes an agent it
didn't create, survives a dropped stream, cleans up when it fails, and exits 1 when the turn didn't end well.

## Prerequisites

- The account setup in [account-setup](../account-setup/README.md), with `SESSION_ROLE_ARN` and `RUNTIME_ARN` set, and
  the repo's `requirements.txt` installed (`anthropic[bedrock]==2.17.0`; 2.16.0 is the first release that reaches
  CMA on Bedrock). A role with only the `ClaudeManagedAgentsCaller` policy is enough.
- `python3 ../check-setup/check_setup.py` first. It catches the mistakes that would fail the first turn.
- For `--self-hosted` only: Docker; the tool runner image, built from the unzipped
  [tool runner bundle](https://docs.aws.amazon.com/bedrock/latest/userguide/samples/claude-managed-agents-tool-runner.zip)
  as in "Build the image" of [Run the tool runner in a self-hosted environment](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-self-hosted.html);
  the stack deployed with `CreateSelfHostedRole=true` and `SELF_HOSTED_ROLE_ARN` set to its `SelfHostedRoleArn`
  output; and `sts:AssumeRole` on that role, which the caller policy does not grant. On a shared machine the docs'
  tag `cma-tool-runner-local` (the default) may belong to someone else. Build with your own tag and pass `--image`.

## Run

```bash
source ../../.env                       # step 2 of 0_quickstart/account-setup wrote .env in claude-managed-agents-on-bedrock/
python3 first_agent.py                  # the tools run on AgentCore Runtime
python3 first_agent.py --self-hosted    # the tools run in Docker on this machine, image cma-tool-runner-local

# Self-hosted with your own image tag (the docs' build command with only -t changed), checked first:
(cd /path/to/bundle/build && docker build --pull -t cma-tool-runner-$USER .)   # the docs' build folder
python3 ../check-setup/check_setup.py --self-hosted --image cma-tool-runner-$USER
python3 first_agent.py --self-hosted --image cma-tool-runner-$USER
```

Set `CMA_MODEL` for another model, such as `eu.anthropic.claude-sonnet-5-5` in an EU Region. The ID needs a geography
prefix (`us.`, `eu.`, `global.`). `log_request_ids.py [--self-hosted]` runs the script and prints each call's
`x-amzn-requestid` (the SDK's `_request_id` is empty on Bedrock). To watch it recover, break it on purpose, with the
same options:

```bash
python3 recovery_drills.py drop-stream      # the stream drops before its first event: it reconnects, prints each event once
python3 recovery_drills.py stop-mid-turn    # the app fails mid-turn: cleanup interrupts, deletes the session, stops the container
```

## Expected output

```text
# 2026-12-07 05:33:23 UTC, us-east-1, us.anthropic.claude-sonnet-5-5, anthropic 2.17.0, AgentCore Runtime
   0.5s  reusing agent agent_013JmXeiRz9MgtgPRmFbRku9 cma-examples-start-first-agent (version 2): its settings match
   1.1s  created session sesn_01NfM5MuKCUdWgG59b5LeHvPiMzd
   3.2s  session running
   4.1s  tool call   bash: cat /etc/os-release; uname -r; uname -m; nproc
   4.3s  tool result PRETTY_NAME="Debian GNU/Linux 12 (bookworm)" NAME="Debian GNU/Linux" VERSION_ID="12" VERSION="12 (bo
   5.5s  tool call   write: /mnt/workspace/report.md
   ...
   7.8s  session idle (end_turn)
   7.8s  turn ended: end_turn

--- final answer ---
I wrote `report.md` and read it back. It contains:
- **OS:** Debian GNU/Linux 12 (bookworm)
- **Kernel:** 6.1.189-236.400.amzn2023.aarch64.microvm
...
tokens: 10 input, 396 output, 4089 cache read, 1728 cache write; 4.7 s active
   8.5s  deleted session sesn_01NfM5MuKCUdWgG59b5LeHvPiMzd
```

Run on 2026-12-07 in us-east-1 with `us.anthropic.claude-sonnet-5-5` and `anthropic[bedrock]==2.17.0`. The kernel name
shows where the tools ran: a microVM with 2 CPUs on AgentCore Runtime. The first send waits 2 to 3 seconds while
AgentCore starts the container. With `--self-hosted` the task reports your machine (kernel `6.12.67-linuxkit`, 14 CPUs
on a Mac with Docker), and the runner connected 1 to 2.5 seconds after the session was created.

## Cost

One run used about 400 output tokens, 4,000 to 5,500 cache-read tokens and up to 1,700 cache-write tokens: about one
cent or less at the `us.anthropic.claude-sonnet-5-5` prices in
[`prices.py`](../../4_manage_and_operate/cost-control/prices.py) (read 2026-12-06; check the
[Bedrock pricing page](https://aws.amazon.com/bedrock/pricing/)). AgentCore Runtime bills the seconds the container
uses, under a tenth of a cent here. Self-hosted runs have no AgentCore charge. The preview adds no CMA charge.

## Clean up

The script deletes its session, even when it fails, and stops the Docker container. If a step fails, the others still
run and it prints what is left, such as `cleanup failed; still there: session sesn_...`. It keeps the agent, so the
next run reuses it. Agents can't be deleted, only archived, and you should archive this one only if you created it: a
run says `created agent` or `reusing agent`, and in a shared account other people's runs reuse a matching agent too.

```bash
python3 -c "from anthropic import AnthropicBedrock as A; A().beta.agents.archive('<agent ID>')"
docker rmi cma-tool-runner-$USER        # only the tag you built
```

## How it works

1. It reuses the first agent named `cma-examples-start-first-agent` (plus a suffix) whose live model, system prompt,
   tools, permission policy and session role match its own. It never updates an agent, because someone else may own
   it. If none matches, it creates one.
2. It creates a session on `RUNTIME_ARN` (`<project ARN>/anthropic-self-hosted` with `--self-hosted`) that names the
   agent's ID and the version it checked. A version doesn't pin the role, so it compares
   `session.execution_identity.role_arn` with `SESSION_ROLE_ARN` before sending, and on a mismatch deletes the session.
3. It opens the event stream, then sends the task once. A failed send stops the run, since the message may have
   arrived. If the stream drops, closes or is silent for 60 seconds, it reopens it, lists the session's events and
   skips the IDs it has seen. A thread reads the stream, so the 10-minute turn deadline holds while it is quiet.
4. `end_turn` with no refusal in `stop_details` succeeds. A refusal, `retries_exhausted`, a terminated session or the
   deadline exits 1. A running session can't be deleted, so cleanup sends `user.interrupt` and polls up to 60 seconds.
5. `--self-hosted` gets the activation from `POST /sessions/{id}/bedrock/attachment` and assumes `SELF_HOSTED_ROLE_ARN`
   with a session policy that allows only `bedrock:CreateAnthropicSessionConnection` on this session. The container
   (`docker run -i --rm`) gets only those credentials, no mounts, and the activation on stdin.

Set `permission_policy` on the toolset. With none it is `auto`, a paid model check on each call that events don't show.

## Limits

- Not run: a runner that never connects, a failed send, a failed delete, a refusal, `retries_exhausted`, a terminated
  session, a stream that drops mid-turn (the drill drops it before the first event), a clean account, and creating
  an agent as a caller-only role (that run, 2026-12-07, reused an agent).
- The system prompt names the reply language, because Sonnet 5.5 answered short English tasks in another language
  through CMA (observed, not in the docs).
- `--self-hosted` calls the attachment route with `client.post(..., options={"qualifiers": {"bedrock": "true"}})`. The
  SDK has no method for it, so this depends on SDK internals. The SDK version is pinned.
