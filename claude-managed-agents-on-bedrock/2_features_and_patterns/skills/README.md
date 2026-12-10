# Give a CMA agent a skill

A skill is a folder with a `SKILL.md` and reference files. This example mounts one, `agent-skills/cma-build-agent/`,
into a self-hosted tool runner on your machine and gives it to a Claude Managed Agents (CMA) agent as a `sandbox_path`
skill. Run it to see an agent read the skill and answer a question that only the skill answers. The session's own
events show the call that read the skill file and its result.

## Prerequisites

- The account setup from [0_quickstart/account-setup](../../0_quickstart/account-setup/README.md), deployed with
  `CreateSelfHostedRole=true`. Set `AWS_PROFILE`, `AWS_REGION`, `SESSION_ROLE_ARN` and `SELF_HOSTED_ROLE_ARN` from its
  outputs. Your profile must be allowed `sts:AssumeRole` on the self-hosted role, and `access-analyzer:ValidatePolicy`
  for part 3 of `check_broker.py`.
- Docker, and the tool runner image `cma-tool-runner-local`, built as the CMA user guide shows ("Run it in a
  container", "Build the image").
- `pip install -r ../../requirements.txt`. Set `CMA_MODEL` to use another model ID, such as
  `eu.anthropic.claude-sonnet-5-5` in the EU Regions.

## Run

```bash
python3 0_quickstart/check-setup/check_setup.py     # from claude-managed-agents-on-bedrock/
cd 2_features_and_patterns/skills
python3 run.py                                      # skills at /mnt/workspace/skills
python3 run.py --skills-path /opt/skills            # the same, outside the working directory
```

`run.py` exits 1 if a check fails or the turn doesn't end well (a refusal, `retries_exhausted`, a terminated session).

`build.py` is experimental. The agent follows the skill to create a child agent, run one session on it and clean up,
through a signing broker (`broker.py`) in a second container. The broker holds the real credentials and allows only a
short list of calls: agents with the run's name prefix, the child's model, 3 agent and 3 session creates, 2 messages a
session. It also needs `RUNTIME_ARN`, an image built from this folder's `Dockerfile` on top of
[custom-tool-runner-image](../../1_infrastructure/custom-tool-runner-image/README.md), and `BUILDER_ROLE_ARN` or
`--broker-profile`. It spends money: about 8 cents a run, stopped at `--max-usd` (default 3, best effort).
`check_broker.py` tests the broker's rules with no model.

```bash
docker build --build-arg BASE=cma-tool-runner-python -t cma-tool-runner-builder .
BUILDER_ROLE_ARN=<role> python3 build.py            # or: python3 build.py --broker-profile <profile>
python3 check_broker.py
```

## Expected output

```
# 2026-12-07 18:49:16 UTC, us-east-1, us.anthropic.claude-sonnet-5-5, anthropic 2.17.0, self-hosted, skills at /mnt/workspace/skills
   0.6s  reusing agent agent_016TdQ1BBmwS9KXViqH6cgf7 cma-examples-skills-reader (version 1): its settings match
   0.9s  created session sesn_0138tGZg7i2vVC6FppM64KYMhPv8
   3.6s  tool call   read: /mnt/workspace/skills/cma-build-agent/SKILL.md
   4.8s  tool call   read: /mnt/workspace/skills/cma-build-agent/references/self-hosted.md
   8.6s  agent       Pass `workspace_directory` as `/mnt/workspace`. This comes from `references/self-hosted.md`, which b
   8.6s  session idle (end_turn)
...
PASS  turn ended well (end_turn, no refusal): end_turn
PASS  agent got the text of cma-build-agent/SKILL.md: read sevt_011ChnsCM7q3m2ek9EQrXXMj
PASS  answer names /mnt/workspace

3/3 checks passed. tokens: 8 input, 699 output, 10631 cache read, 10542 cache write; 6.4 s active
```

Run on 2026-12-07, us-east-1, `us.anthropic.claude-sonnet-5-5`, anthropic[bedrock]==2.17.0.

## Cost

`run.py`: one short turn, about 1 to 4 US cents at the prices in `prices.py`. The tool runner runs on your machine.
`build.py`: about 8 cents a run (see Run).

## Clean up

`run.py` deletes its session and stops its container in `finally`. `build.py` also removes its Docker network, and
checks that the parent archived its child agent by the IDs the broker's creates returned. It deletes only the sessions
and archives only the agents with those IDs. It lists, and doesn't touch, an agent with the run's prefix that the
broker didn't record and any session on a child agent that the broker didn't create. Check those by hand. Agents can't
be deleted, so each `build.py` run leaves one archived child agent. The scripts keep `cma-examples-skills-reader` and
`cma-examples-skills-builder` and reuse them only while their live settings match. When you are done, archive them:
`client.beta.agents.archive("<agent id>")`.

## How it works

- `run.py` gives the agent `skills=[{"type": "sandbox_path", "path": "/mnt/workspace/skills"}]` and the built-in
  toolset with `always_allow`, `write` and `edit` off. The service lists each skill to the model when the agent has
  `bash`, and a session with skills needs `read`. The runner mounts `agent-skills/` read-only and gets the activation
  on stdin, with connect-only credentials scoped to the one session.
- The `read` tool refuses paths outside the working directory (`/mnt/workspace`). At `/opt/skills` it fails with
  `path escapes the workspace` and the agent falls back to `bash cat`. In an earlier `/opt/skills` run the agent never
  opened `SKILL.md`, and `run.py` exited 1. Mount skills under `/mnt/workspace`.
- The tool runner removes `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` from each command's
  environment and passes the rest. A probe saw `AWS_REGION`, `AWS_SHARED_CREDENTIALS_FILE`,
  `ANTHROPIC_BEDROCK_BASE_URL` and `HOME=/workspace`. To give commands credentials, use a profile file. Anything in it
  is the model's.
- That doesn't hide the runner's own keys. A command (uid 65534) can read `/proc/1/environ`, which holds the
  connect-only keys. They allow only `CreateAnthropicSessionConnection` on this one session, for up to an hour. Treat
  them as the model's.

## Limits

- Observed 2026-12-06, not in the docs: the `read` refusal outside `/mnt/workspace` and the list of variables the
  runner passes on. The CMA user guide states the removal, not the list.
- `build.py` with `BUILDER_ROLE_ARN` was not run. The captured runs used `--broker-profile` with broader sandbox
  credentials, so the broker's rules were the only limit on the model.
- Text that steers the build agent, such as a file it reads, can make it create child agents up to the broker's caps.
  Each child session costs money and uses the session role. Other agents, other roles and other AWS calls stay out of
  its reach.
- We showed that the runner's own keys are readable, not that the broker's keys are safe from every path.
- Not run: the `--max-usd` stop live (fake clients only), the same skills on AgentCore Runtime or from S3
  (`s3_mount`), and a child with subagents, MCP servers or skills (the broker refuses them).
