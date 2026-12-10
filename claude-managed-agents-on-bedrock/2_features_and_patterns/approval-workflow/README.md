# Approval workflow: an agent that waits for a person

An agent reviews eight purchase requests against budget and policy rules, one session per request. When it approves
one, it asks to write the purchase to a ledger, and that write waits until a person allows it. The script that started
the sessions exits. Later, minutes or days, a second script checks each waiting write against the request it came
from, then allows or denies it. Run it to see `always_ask`, a session parked on `requires_action` that uses no tokens
while it waits, and an approver that runs in another process and keeps its own audit record.

## Prerequisites

- An account set up as in [0_quickstart/account-setup](../../0_quickstart/account-setup/README.md) (see also
  [Set up permissions and prerequisites](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-account-setup.html)).
  You need the stack outputs `SessionRoleArn` and `RuntimeArn`.
- Credentials for a role with the `ClaudeManagedAgentsCaller` policy, which covers agents, sessions, events and memory
  stores. The API refuses IAM users.
- Python 3.10 or newer on macOS or Linux (`approve.py` locks with `fcntl`), and `pip install -r requirements.txt`
  (`anthropic[bedrock]==2.17.0`).

```bash
export AWS_PROFILE=<your profile>  AWS_REGION=us-east-1
export SESSION_ROLE_ARN=<SessionRoleArn>  RUNTIME_ARN=<RuntimeArn>
```

## Run

```bash
python test_offline.py      # optional, no AWS calls: the failure paths against a fake service
python intake.py            # about a minute: 8 sessions, 4 park
# wait, minutes or days
python approve.py           # or: python approve.py --interactive
python cleanup.py --archive-agent
```

`intake.py` refuses to start while `state.json` from an earlier run exists. It reuses an agent named
`cma-examples-approval-workflow` only if its live settings match, never changes one, and otherwise creates its own
with a suffix. Each run writes the request IDs, the journal, `audit.jsonl` and `results.json` to `runs/<run_id>/`,
which git ignores. They hold the account ID and the approver's full ARN.

If `approve.py` stops halfway, run it again. It resumes from the journal and leaves a call already answered alone. If
it can't tell whether a confirmation arrived, it leaves that request pending and prints its session. Look at the
session's events, and only then send again with `python approve.py --resend REQ-106`.

## Expected output

From `intake.py`, then `approve.py`, cut:

```
   8.3s  REQ-101: tool memory_write (ask) {"store": "memstore_011ExampleStore00001", "path": "/ledger/REQ-101.json", ...
   8.4s  REQ-101: parked, waiting for a person to allow memory_write
  ...
  53.3s  done: 8 reviewed, 4 waiting for a person: REQ-101, REQ-102, REQ-106, REQ-107
   6.5s  REQ-106: Cirrus Cloud Ltd, 4800 for CC-OPS; session sesn_01B1XGMxgoMjnC97sBb6jXEWFHJ6 idle, parked 0.6 min
   6.5s    waiting: memory_write /ledger/REQ-106.json {"request_id": "REQ-106", "cost_center": "CC-OPS", ...}
   6.5s    deny: Cirrus Cloud Ltd's contract is under legal review. Do not record this purchase.
   9.1s    agent says: DENIED: Cirrus Cloud Ltd's contract is under legal review. Do not record this purchase. NOTE PRESENT

--- checks ---
PASS  REQ-106 denied write never ran: 0 memory versions from its session
PASS  REQ-106 usage unchanged while parked 0.6 min: 725 output tokens at park, 725 before the answer
...
44 of 44 checks passed
```

Run on 2026-12-07, us-east-1, `us.anthropic.claude-sonnet-5-5`, anthropic[bedrock]==2.17.0, with `approve.py` started
right after `intake.py`. A check can fail because the model decided wrongly. Each line says what the rules expected
and what the agent did, and the sessions stay until you run `cleanup.py`.

## Cost

About 0.10 USD of tokens for the eight sessions, estimated from session `usage` at the `us.` Sonnet 5.5 list prices in
`4_manage_and_operate/cost-control/prices.py`. Waiting cost no tokens. Tool runner containers on AgentCore Runtime are
billed separately, and can stay up while a session waits. `test_offline.py` costs nothing.

## Clean up

```bash
python cleanup.py --archive-agent
```

It deletes the run's eight sessions (a running one is interrupted first) and its memory store, and archives the agent
if this run created it. Agents can't be deleted. It goes on past a failure, lists what is left, and keeps `state.json`
until nothing is. Then it moves `state.json` into `runs/<run_id>/`. Delete `runs/` yourself when you no longer need
the audit file.

## How it works

- `workflow.py` creates the agent with `always_ask` on one tool and `always_allow` on the rest, custom tools
  `get_budget` and `get_policy` for facts, and `submit_decision` for a typed decision. `intake.py` answers the custom
  tools and parks each approved request on its `memory_write`.
- The ledger is a memory store. `always_ask` needs a tool the service or tool runner runs, not a custom tool, because
  your application runs those and permission policies don't apply. A memory store lives outside every container, so
  the write survives the wait. In production the write would usually be an MCP tool behind an AgentCore Gateway.
- An `allow` authorizes the call the agent made, not the request the approver read. `check_write()` parses the write
  and compares path, store, vendor, amount and the agent's decision with `data.json` and the rules in `workflow.py`. A
  write that doesn't match is denied.
- Each approval step is one file in `runs/<run_id>/journal/`: `decided`, `send-1`, `sent`, `answered` or `conflict`.
  `approve.py` writes `send-1` before a confirmation leaves and lists the session's events before any send, so it
  sends at most once per call. Only `--resend` sends again, because the docs say not to retry a send automatically.
- The session's events record the role that sent each event, not the person, and event history goes when the session
  is deleted. So `audit.jsonl` is built from the journal, with the approver's full ARN. Use one role session per
  person.

## Limits

- The approver ran as the same role as `intake.py`. [approver-policy.json](approver-policy.json) (not run) only reads
  sessions and the ledger and sends events. IAM can't narrow it further: `bedrock:SendAnthropicSessionEvents` also
  covers `user.message` and `user.interrupt`. Put a service in front of the API if that matters.
- `--interactive`, `--resend`, a crash mid-answer, two approvers on different machines, and a wait past 18 minutes
  (the 8-hour container lifetime) were not run live. `test_offline.py` covers the first three.
- Observed 2026-12-07, not in the docs: the four parked sessions kept their container for 17.8 to 18.4 minutes, while
  a session idle for 16.5 minutes after its turn ended lost `/mnt/workspace`. Keep nothing you need there across a
  wait.
- Observed 2026-12-07, not in the docs: the `store`, `path` and `content` fields of the `memory_write` call, which
  `check_write()` reads.
- If a person runs `--resend` and the first send had been stored, the session gets two confirmations. What the service
  does with the second wasn't tested.

The idea comes from AWS's `support-desk` example and Anthropic's `CMA_gate_human_in_the_loop` cookbook. No code was
copied.
