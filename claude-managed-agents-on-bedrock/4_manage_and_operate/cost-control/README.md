# Cost control

Claude Managed Agents (CMA) on Amazon Bedrock has no session budget: a create with `budget` fails with
`400 budget is not supported`. This example puts the threshold in your app. `budget.py` follows a session's events,
prices each model request, and sends `user.interrupt` once the total passes a USD or token cap. `report.py` sums
what the sessions cost by tenant and team. The guard is best effort, not a bound, and the run shows how far past
the cap a session goes.

## Prerequisites

- The account setup in [account-setup](../../0_quickstart/account-setup/README.md), with `SESSION_ROLE_ARN` and
  `RUNTIME_ARN` set, and a profile for a role with the `ClaudeManagedAgentsCaller` policy.
- For session tags, which `report.py` reads: `bedrock:TagResource`, `bedrock:UntagResource` and
  `bedrock:ListTagsForResource`, on `arn:aws:bedrock:<region>:<account>:project/*/anthropic-agent/*` and
  `.../anthropic-session/*`. `bedrock:*Anthropic*` doesn't grant them.
- Region us-east-1. Models `us.anthropic.claude-sonnet-5-5` (default) and `us.anthropic.claude-haiku-5-5`.

## Run

```bash
pip install -r requirements.txt
export AWS_PROFILE=<caller profile> AWS_REGION=us-east-1 SESSION_ROLE_ARN=<...> RUNTIME_ARN=<...>

python budget.py --task long --max-usd 0.05              # Sonnet 5.5, a 40-file task, interrupted past 5 cents
python budget.py --task long --max-usd 0.05 --stay-under # predicts the next request's cost, stops sooner
python budget.py --task long --model haiku --max-tokens 150000
python budget.py --task small --model haiku --tenant tenant-b --team support
python budget.py --task long --max-usd 0.05 --drop-stream-after 3   # test: drop the stream once, then resume
python budget.py --session sesn_... --max-usd 1.00       # price any session; watch it if it runs one agent
python budget.py --session sesn_... --max-usd 1.00 --message "Continue."   # interrupts an over-cap turn first
python report.py                                         # cost by tenant and team
python3 -m unittest test_budget -v                       # offline, no AWS calls
```

`budget.py` reuses an agent named `cma-examples-cost-control-sonnet` or `-haiku` only if its live settings match its
own, and never updates one. Otherwise it creates its own, with a random suffix. With `--session --message`, it first
checks the session. If a turn is running and the session is past the cap, it interrupts the turn, waits up to 90 s
for the session to stop, and sends nothing. Exit codes:

- 0: the turn ended with `end_turn` (finished, or interrupted at the cap), or there was nothing to watch.
- 1: a refusal, another stop reason, a lost session, or an interrupt it couldn't confirm.
- 2 or 3: nothing sent. 2 is a coordinator session without `--primary-thread-only`, 3 a session already past the cap.

## Expected output

```text
   0.9s  session sesn_016sDDncQTNhQ7FWmYsDT3Rh8yhm, agent agent_014HmpMSfP7Jt1UAEniGcH8v (us.anthropic.claude-sonnet-5-5); ...
   1.3s  attached    0 events already in the session: $0.0000 over 0 model requests, 0 tokens
   4.2s  model call  #1: +$0.0024, total $0.0024, 1,390 tokens
...
  16.5s  model call  #6: +$0.0120, total $0.0501, 36,749 tokens
  16.7s  INTERRUPT   cap passed: sent user.interrupt at $0.0501, 36,749 tokens
  16.9s  usage evt   service totals: 1519 output tokens, list_cost 5
...
by tag tenant:
  tenant-a      5 sessions  est. $0.3787  (list_cost sum 35c)
  tenant-b      5 sessions  est. $0.1019  (list_cost sum 11c)
```

Run on 2026-12-07 in us-east-1 with `us.anthropic.claude-sonnet-5-5` and `anthropic[bedrock]==2.17.0`. The last
three lines come from `report.py`.

## Cost

A `--task long --max-usd 0.05` run costs about 5 cents in model tokens, and the small task under 1 cent. The prices
in `prices.py` are us-east-1, from the AWS Price List API on 2026-12-06. Check them for your Region.

## Clean up

`budget.py` keeps its sessions so `report.py` can read them, unless you pass `--delete`. Agents can't be deleted,
only archived:

```bash
python report.py --delete       # deletes the sessions in created.jsonl, skips any still running
python ../agents-as-code/cleanup.py --ledger created.jsonl            # dry run: the plan
python ../agents-as-code/cleanup.py --ledger created.jsonl --apply    # archives the agents this folder created
```

If a step fails, the sessions and agents stay, and `created.jsonl` (git-ignored) still lists them: run it again.

## How it works

- `budget.py` prices each `span.model_request_end` with `prices.py` (it imports nothing, and other examples copy
  it), keeps a running total, and interrupts past `--max-usd` or `--max-tokens`. The token cap counts cache reads:
  in the Haiku run, 138,124 of 160,593 tokens.
- It opens the stream, then lists the events already in the session, and skips every event ID it has seen. It does
  the same on each reconnect. After `--max-reconnects` (5) failures in a row, or `--deadline` seconds (1800), it
  interrupts the session rather than leave it unwatched. Attached to a running session, it counts what the session
  already spent, and interrupts at once if that is past the cap.
- It follows the primary thread only. A coordinator's subagents report in their own threads, which the stream
  doesn't carry. On such a session, `--session` prices the subagents' recorded usage at each thread's model, then
  refuses to watch a turn or send a message unless you pass `--primary-thread-only`. A running coordinator past the
  cap is still interrupted, since an interrupt stops every thread.
- `report.py` reads the sessions in `created.jsonl`, or the IDs you pass, their tags (`GET /sessions/{id}/tags`;
  a get or list never returns tags), and their `usage`. A list item has only input and output tokens, so get each
  session. A deleted session's usage goes with it, so store it when the session ends. `--tenant` and `--team` set
  the tag values, and the defaults are made-up labels.

## Limits

- The cap is not a bound. A request's cost shows only when it ends, and it grows with the context, from $0.0120 at
  37k tokens to $0.0156 at 401k. In the $0.20 run, the service stored the interrupt 2.3 s after it was sent, and
  one more request ran in that time. In the other 6 interrupted runs, no tokens were spent after the interrupt
  (observed 2026-12-07, not in the docs). Set the cap below what you can afford by at least two of your largest
  requests. The stop reason is `end_turn`, as for a finished task, so record that you sent the interrupt.
- `--stay-under` interrupts when the next request, if it costs what the last did, would pass the cap. A request can
  cost more: a session resumed 6 minutes later wrote 13,739 tokens to the expired 5-minute prompt cache, and its
  first request cost $0.0418, against $0.0120 before.
- Not counted: AgentCore Runtime compute (billed separately, $0.1276 per vCPU-hour and $0.0169 per GB-hour for V2
  runtimes on consumption pricing, us-east-1), subagent spend after attach with `--primary-thread-only`, and the
  tokens the `auto` permission policy spends on each tool call. The last two were not run.
- `usage.list_cost` isn't documented. In 19 sessions it was in cents, at Anthropic's global list price rounded to
  the nearest cent, not Bedrock's `us.` price, which is 10% higher. The guard's tokens matched `usage` in all 19.
  Decide with your own running total, and treat the AWS bill as the authority.
- Cost allocation tags: the Bedrock docs name four sources, the calling principal's tags, role session tags, project
  tags and inference profile tags. CMA agent and session tags aren't among them. One tagged session role per team,
  set per session with `execution_identity`, should apply. Not run: the account had no access to the tags.
- Also not run: AWS Budgets (account-level; create a cost budget filtered to Amazon Bedrock), `global.` IDs, 1-hour
  cache writes, Opus 5.5, self-hosted sessions, a role with only the caller policy plus the tag actions, and a real
  network failure. `report.py` reads tags through SDK internals (`options={"qualifiers": ...}`), so pin the SDK.
