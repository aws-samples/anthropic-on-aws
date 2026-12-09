# Agents as code

Keep each agent's definition in git and apply it the way you apply infrastructure. `apply.py` creates the agent, or
compares the live agent with the file field by field and updates it to a new version, and writes a release manifest
of what a version number doesn't pin: the role, the runtime image, the skills' content and the git commit.
`release_demo.py` shows a release, two kinds of rollback and the drift check on an agent it creates for itself.
`inventory.py` lists what exists in each project. `cleanup.py` cleans up the exact IDs a creation ledger names.

## Prerequisites

- The account setup in [account-setup](../../0_quickstart/account-setup/README.md): a caller role, `SESSION_ROLE_ARN`
  and `RUNTIME_ARN`. Region us-east-1, model `us.anthropic.claude-sonnet-5-5`, Python 3.10 or later.
- For a complete manifest, the caller also needs `bedrock-agentcore:GetAgentRuntime` on the runtime and
  `ecr:DescribeImages` on its repository. For `inventory.py` to see every project, it needs `bedrock:ListProjects`.
  The `ClaudeManagedAgentsCaller` policy grants none of these. Without them, the manifest records the error in place
  of the image digest, and the inventory shows only the default project.

## Run

```bash
pip install -r requirements.txt
export AWS_PROFILE=<caller role> AWS_REGION=us-east-1
export SESSION_ROLE_ARN=<SessionRoleArn> RUNTIME_ARN=<RuntimeArn>
python3 apply.py agents/cma-examples-agents-as-code-triage.json                     # in CI, on every merge
python3 apply.py agents/cma-examples-agents-as-code-triage.json --adopt agent_...   # an agent you didn't create here
python3 apply.py --from-release releases/default/<name>/<agent ID>-v1.json          # roll back by content
python3 release_demo.py                                                             # about 15 s, on its own agent
python3 inventory.py --json inventory.json          # read-only; hides other names and key IDs unless --show-names
python3 -m unittest test_offline -v                                                 # offline, no AWS calls
```

`apply.py` writes only an agent whose ID this checkout's `created.jsonl` (git-ignored) records for that project. A
committed manifest doesn't prove ownership, since every clone gets it. If the name resolves to an agent with no
ledger line, `apply.py` stops and changes nothing. To take over an agent that a colleague or the console made, pass
its ID with `--adopt agent_...`. It must be the agent the name resolves to. `cleanup.py` never archives an adopted
agent. `release_demo.py` never touches the agent your definition names. It applies a copy named
`<name>-demo-<6 hex digits>`, so two people in one account each change only their own agent.

## Expected output

```text
   0.1s  step 1: apply the definition in git, as this run's own agent
   1.5s  cma-examples-agents-as-code-triage-demo-ef811a: created, agent_0138... version 1, config af3ed3561de3, ...
   1.5s  step 2: a prompt change, applied as a new version
   1.9s  cma-examples-agents-as-code-triage-demo-ef811a: live agent differs from the file in: system, metadata.config_sha256
   2.7s  cma-examples-agents-as-code-triage-demo-ef811a: updated, agent_0138... version 2, config f39d2c73edc3, ...
   3.0s  session sesn_01n6... (v1): stored agent version 1, model us.anthropic.claude-sonnet-5-5 effort high
   3.3s  session sesn_01X6... (v2): stored agent version 2, model us.anthropic.claude-sonnet-5-5 effort high
   4.5s      v1 replied (end_turn): 'bug'
   6.0s      v2 replied (end_turn): 'bug\nP1'
   6.0s  step 4: roll back by content: apply v1's manifest again
   7.3s  cma-examples-agents-as-code-triage-demo-ef811a: updated, agent_0138... version 3, config af3ed3561de3, ...
   7.3s      version 3 config af3ed3561de3 == version 1 config af3ed3561de3: True
...
   9.6s  step 7: drift: change this run's agent outside apply.py, then apply again
   9.8s      outside apply.py: system += ' Be playful.', bash on, metadata owner=console-edit -> version 4
  10.3s  cma-examples-agents-as-code-triage-demo-ef811a: changed outside apply.py since its version 3: system, tools, metadata.owner
  13.2s  cma-examples-agents-as-code-triage-demo-ef811a: unchanged, agent_0138... version 7, config af3ed3561de3
```

From `release_demo.py`, run on 2026-12-07 in us-east-1 with `us.anthropic.claude-sonnet-5-5` and `anthropic[bedrock]==2.17.0`.

## Cost

The release demo's three sessions used 12 input, 15 output, 695 cache-read and 1,417 cache-write tokens, well under
1 cent at Bedrock's Sonnet 5.5 prices (see [prices.py](../cost-control/prices.py)). The other scripts make no model calls.

## Clean up

Every script here appends to `created.jsonl` the moment a create returns, and `cleanup.py` acts only on the IDs in the
ledgers you give it. Agents can't be deleted, only archived, and they stay in the account, hidden from default lists.

```bash
python3 cleanup.py                       # dry run: the plan for every ID in created.jsonl
python3 cleanup.py --apply               # interrupt running sessions, export, delete sessions and stores, archive agents
python3 cleanup.py --ledger created.jsonl --ledger ../cost-control/created.jsonl --ledger ../observe-a-session/created.jsonl
python3 cleanup.py --prefix cma-examples-   # also lists candidates that no ledger names (report only)
```

- It skips an ID whose live name differs from the ledger's, and waits up to 90 s for a running session to go idle
  after `user.interrupt`. If a step fails, the ID stays in the ledger: run it again.
- A prefix needs 6 or more characters ending in `-` or `_`. In a shared account, the candidates are often other
  people's.
- `exports/` and `created.jsonl` stay in this folder, git-ignored. No script cleans files the tools wrote to S3, tool
  runner log lines, model invocation logs, the ECR images or the stack (see the Cleanup page of the user guide).
- `releases/` is git-ignored here, because the demo's manifests name a demo agent's ID. In your own repo, commit
  `releases/` (remove it from `.gitignore`). A manifest is the only record of the role, image digest, skills hash
  and commit behind a version, `--from-release` reads it, and CI compares it across projects.

## How it works

- `apply.py` finds the agent by name. It creates it, or compares the fields the file sets with the live agent, in
  the shape the service returns, and `metadata` exactly. It writes `config_sha256` and `applied_version` into the
  metadata. If the live version isn't `applied_version`, someone wrote a version outside `apply.py`, and it names
  every field changed since, including settings the file doesn't set, such as the model's `effort`.
- A version pins the model, system prompt, tools with their permission policies, MCP servers, `multiagent` and
  metadata. It doesn't pin the role (a role-only update makes no new version), the runtime image (a tag can move),
  the skill files (it pins their paths) or custom tool code. The manifest records the role, the image URI and digest,
  a hash of the S3 skill listing and the git commit. Deploy the runtime by digest to pin it.
- Roll back by pinning callers to the old version, `{"type": "agent", "id": "agent_...", "version": 1}`, or by
  content with `--from-release`. Pinning changes nothing on the agent, and suits production and canaries. By
  content makes a new version with v1's hash, and takes the role from `SESSION_ROLE_ARN`, because the manifest's
  account ID is redacted. Neither rolls back the role, the image or the skill files.
- In CI, run `apply.py --project <dev>`, then your evals, then `--project <prod>`. Apps pin the version from the prod
  manifest. A fresh checkout has no `created.jsonl`, so point `CMA_LEDGER` at a file the pipeline keeps.

## Limits

- Not run: `--project` with a project other than `default` (the ledger's per-project match is tested offline only),
  and the CI flow with a ledger that the pipeline keeps.
- Not in the Bedrock API reference, observed 2026-12-07: `include_archived` on agent, session and memory store lists,
  `GET /agents/{id}?version=N`, and the session status `rescheduling`. The memories list with `view=full` takes at
  most `limit=20`, and 21 or more returns 400 "invalid pagination query parameters".
- `GET /bedrock/encryption_configuration` has no SDK method. `cma_admin.bedrock_get` uses
  `options={"qualifiers": ...}`, which is SDK internals, so pin the SDK version.
- That the role isn't pinned, and that an idle session picked up a new image after the idle timeout, come from earlier
  testing in 2026-12. They were not re-run, because a second tagged session role needs an IAM change.
- A manifest records `applied_by_role`, the caller's role name, not its session name.
