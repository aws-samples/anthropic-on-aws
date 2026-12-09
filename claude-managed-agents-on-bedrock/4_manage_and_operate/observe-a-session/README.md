# Observe a session

One command shows what happened in a Claude Managed Agents session, from every source AWS gives you: the session's
events, a span tree built from them, CloudWatch token metrics, CloudTrail records and the tool runner's log. Point
it at any session ID, such as one from the improvement loop, or let it run a short demo session first.

## Prerequisites

- The account setup in [account-setup](../../0_quickstart/account-setup/README.md), Python 3.10 or later, and Region
  us-east-1. For `--demo`, also `SESSION_ROLE_ARN` and `RUNTIME_ARN` from the stack outputs.
- A role, not an IAM user, with the `ClaudeManagedAgentsCaller` policy plus these reads:

```json
{"Effect": "Allow", "Resource": "*", "Action": [
  "cloudwatch:ListMetrics", "cloudwatch:GetMetricData", "cloudtrail:LookupEvents",
  "logs:GetLogEvents", "pricing:GetProducts", "sts:GetCallerIdentity"]}
```

Scope `logs:GetLogEvents` to your runtime's log group if you can. A source the role can't read is reported as "not
read", and the rest still runs. Without `pricing:GetProducts`, the costs are left out.

## Run

```bash
pip install -r requirements.txt
export AWS_PROFILE=<that role>  AWS_REGION=us-east-1
python observe.py sesn_...                     # any session in the project; add --wait 300 for one that just ran
export SESSION_ROLE_ARN=<SessionRoleArn>  RUNTIME_ARN=<RuntimeArn>
python observe.py --demo                       # runs a 2-turn session with a called agent, observes it, deletes it
python observe.py sesn_... --events events.jsonl --model us.anthropic.claude-haiku-5-5   # a deleted session
python3 -m unittest test_cma_trace -v          # offline, no AWS calls
```

- `--wait SECONDS` polls CloudTrail and the metrics until they hold as many model calls as there are model request
  spans, or the time runs out. The default is 300 with `--demo`, else 0.
- `--events FILE --model ID` rebuilds a deleted session from a saved event list. CloudTrail, the metrics and the
  runner log outlive the session, and the log needs `RUNTIME_ARN`. Without the threads, a called agent's tool calls
  are missing.
- `--keep` keeps the demo session. `--delete` deletes the session afterwards.

`--demo` creates `cma-examples-observe-coordinator` (Sonnet 5.5) and `cma-examples-observe-checker` (Haiku 5.5) the
first time. After that it reuses an agent of that name only if its live settings match the script's, and never
updates one, since it may be someone else's. With other settings it creates its own, with a random suffix, and starts
the session on the coordinator version it checked. The session reads a file that doesn't exist (an intended tool
error), sums four numbers, and asks the checker to confirm. A second turn appends a number.

## Expected output

```text
session sesn_01RQV1NCxSP22rUSDApWMvCKsgos  status idle  13.9 s wall, 11.6 s active, 2 turns, 2 threads
slowest steps:
    1.38 s  chat us.anthropic.claude-haiku-5-5
errors: 1
  execute_tool read: tool returned an error: read: /mnt/workspace/config.yaml: No such file or directory (os error 2)
tool calls: 5, error rate 20%  read 2 (1 failed), bash 3 (0 failed)
tokens and cost by model (from the model request spans):
  us.anthropic.claude-sonnet-5-5: 7 requests, 20 in, 699 out, 12530 cache read, 2669 cache write, $0.0165
  us.anthropic.claude-haiku-5-5: 4 requests, 10 in, 445 out, 4358 cache read, 1742 cache write, $0.0005
session usage vs spans: they match
service list_cost: {'amount': '2', 'currency': 'USD'} (undocumented; it reads as whole cents)
...
CloudTrail: 11 model calls as the session role (22 records), against 11 model request spans; served in us-west-2
tool runner log runtime-logs-sesn_01RQV1NCxSP22rUSDApWMvCKsgos: 6 lines, 1 connections, 5 of 5 built-in tool calls matched ...
```

Run on 2026-12-07 in us-east-1 with `us.anthropic.claude-sonnet-5-5`, `us.anthropic.claude-haiku-5-5` and
`anthropic[bedrock]==2.17.0`.

## Cost

One `--demo` run costs about 0.02 USD in model tokens at Price List rates. Reading CloudWatch, CloudTrail and the log
costs nothing extra at these volumes. Project traces are charged at CloudWatch prices.

## Clean up

`--demo` deletes its session at the end, also when observing fails, unless you pass `--keep`. It keeps the two
agents, `runs/<session id>/` and `created.jsonl` (both git-ignored), and everything the AWS sources hold. Agents can't
be deleted, only archived. This archives the agents the demo created, and deletes any session it kept, by exact ID:

```bash
python ../agents-as-code/cleanup.py --ledger created.jsonl            # dry run: prints the plan
python ../agents-as-code/cleanup.py --ledger created.jsonl --apply
```

Cleanup leaves alone any agent the demo reused, since it isn't in the ledger. If a step fails, its ID stays there.

## How it works

- `observe.py` reads `GET /sessions/{id}/events`, and each called agent's thread with `GET /sessions/{id}/threads`,
  since its tool calls are only in that thread. `agent.thinking` marks that thinking happened, with no text.
- `cma_trace.py` builds the span tree: session, turn, called-agent run, model request, tool call, each with
  duration, tokens, estimated cost and error status, named as the OpenTelemetry GenAI conventions do. It needs only
  the standard library and an `anthropic` client: `cma_trace.fetch_session(client, "sesn_...")`, then `spans(data)`.
- CloudWatch `AWS/Bedrock` metrics have no session dimension, so other traffic in the project counts too. They
  matched the spans exactly in a quiet minute, and are an upper bound otherwise.
- CloudTrail shows each model call as the session role, with the inference profile and serving Region. Sends and
  event reads are data events, which it doesn't record for this service. Records arrive 2 to 3 minutes late.
- The runner log, stream `runtime-logs-<session id>` in `/aws/bedrock-agentcore/runtimes/<runtime>-DEFAULT`, has
  start lines for built-in tool calls, matched to the span by `tool_use_id`. Custom and MCP tools never reach it.
- `runs/<session id>/` holds `session.json`, `transcript.jsonl`, `timeline.txt`, `spans.json`, `sources.json` and
  `report.txt`. They contain prompts, tool results and the caller's role session name, so they are git-ignored.
  Redact account IDs, the role session name and role unique IDs before you share one.

## Limits

- Not run: `--project ID`, for a session outside the `default` project, and project traces. The service can send a
  trace of each session to AWS X-Ray, viewed in CloudWatch GenAI Observability. That needs CloudWatch Transaction
  Search, an account setting, and the steps in
  [Monitor agents with Amazon CloudWatch and AWS CloudTrail](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-observability.html).
- `list_cost` on a session or thread isn't documented. Demo sessions costing 0.0146 and 0.0188 USD showed `"1"` and
  `"2"`, and a thread at 0.0005 USD showed `"0"`, so it reads as whole cents (observed 2026-12-06).
- The CloudTrail match uses the session role's role session name, which was the session ID on every model call we
  saw. Each call left two records, and our `us.` calls from us-east-1 were served in us-west-2. The runner log's
  stream name and JSON line format are not documented either.
- Prices map a `global.` profile to the Price List API's `global_standard` rates and other geography profiles to
  `standard` (our reading of the usage types). Long-context rates are ignored, and cache writes are priced at the
  5-minute rate, since a span reports one number.
- No docs page names the events `session.usage`, `span.model_request_start`, `agent.thread_message_sent` and
  `agent.thread_message_received`.
