# Check that your account is ready

`check_setup.py` catches, in a few seconds, the mistakes that otherwise fail a Claude Managed Agents (CMA) agent's
first turn, often with an error that points somewhere else. Each check prints PASS, FAIL or SKIPPED with the reason and, for a FAIL, the fix.
The script only reads and lists. It exits 1 if any check fails.

## Prerequisites

Python 3.10 or later with the repo's `requirements.txt`, and the environment variables from
[account-setup](../account-setup/README.md). The check reads `CMA_MODEL` too, or takes `--model`.

## Run

```bash
python3 check_setup.py                  # add --self-hosted to check the Docker tool runner path too
python3 check_setup.py --self-hosted --image <your tool runner image tag>    # if you built your own tag
```

## Expected output

A ready account, signed as an administrator role:

```text
CMA on Bedrock readiness check, 2026-12-07 05:15 UTC

PASS     settings       Region us-east-1; RUNTIME_ARN, SELF_HOSTED_ROLE_ARN, SESSION_ROLE_ARN set
PASS     credentials    an assumed role (Admin)
PASS     sdk            anthropic 2.17.0 (2.16.0 or later needed)
PASS     session role   cma-examples-session-role has the tag ManagedAgentsExecutionRole=enabled
PASS     runtime        cma_examples_tool_runner-... is READY
PASS     model          us.anthropic.claude-sonnet-5-5: geography us, offered in us-east-1
PASS     api            GET /agents answered 200 (request req_011ExampleRequest0001)
PASS     docker image   local image cma-tool-runner-local exists
PASS     runner role    you may assume CmaSelfHostedToolRunnerRole (checked with a deny-all session policy)

9 passed, 0 failed, 0 skipped
Ready. Next: python3 0_quickstart/first-agent/first_agent.py --self-hosted
```

With `RUNTIME_ARN` unset, a session role without the tag, a model ID with no geography and `anthropic` 2.15.0:

```text
FAIL     settings       not set: RUNTIME_ARN. They are outputs of the account stack (0_quickstart/account-setup/README.md)
FAIL     sdk            anthropic 2.15.0 is older than 2.16.0, the first release that reaches CMA on Bedrock. Run: pip install -r requirements.txt
FAIL     model          anthropic.claude-sonnet-5-5 has no geography prefix, so CMA refuses it. Add the prefix your Region offers, such as us., eu. or global.
```

Captured 2026-12-07 in us-east-1, with `anthropic[bedrock]==2.17.0` (2.15.0 for the SDK failure) and account IDs
replaced by `111122223333`.

Signed as a role with only the `ClaudeManagedAgentsCaller` policy, the check printed 5 passed, 0 failed, 2 skipped
(session role and runtime) and "Ready". The caller policy grants no `iam:GetRole`,
`bedrock-agentcore:GetAgentRuntime` or `bedrock:GetInferenceProfile`, so those checks print SKIPPED and the model
check confirms only the ID's form. Run the check once as the identity that deployed the stack to see every check.

## Cost

Nothing. It makes read and list calls, and `--self-hosted` assumes a role once. There is nothing to clean up.

## How it works

Each check is one function that returns a status and a reason, and `run()` prints the line. A check that hits an
error it doesn't expect reports FAIL with the error, so the script never stops with a traceback. Checks that need
credentials or a recent SDK are SKIPPED when those fail. The checks, and what a FAIL means:

- settings: `AWS_REGION`, `SESSION_ROLE_ARN` or `RUNTIME_ARN` is missing, isn't an ARN, or names another Region.
- credentials: they belong to an IAM user or the root user. The API accepts only IAM role sessions and returns 403.
- sdk: `anthropic` is missing or older than 2.16.0, which can't reach CMA on Bedrock.
- session role: it doesn't exist, is in another account, or lacks the tag `ManagedAgentsExecutionRole=enabled`. The
  API accepts an untagged role when you create an agent, then refuses its sessions.
- runtime: the AgentCore Runtime isn't `READY`. The stack's second deploy creates it, and it takes a few minutes.
- model: the ID is a Claude model name, has no geography prefix, is an ARN, or isn't offered in the Region.
- api: `GET /agents` doesn't answer 200. A 403 means the role lacks the `ClaudeManagedAgentsCaller` policy.
- docker image, runner role (`--self-hosted` only): no local tool runner image, or you may not assume
  `SELF_HOSTED_ROLE_ARN`. The role check calls `sts:AssumeRole` with a session policy that denies every action.

## Limits

- IAM user and root user credentials weren't run (the test account has no IAM user). The check reads the ARN that
  `sts:GetCallerIdentity` returns, so it doesn't call the CMA API to find out.
