# 2.4 Scheduled sessions

Run an agent on a schedule, with no one at the keyboard. Amazon EventBridge Scheduler invokes an AWS Lambda function, the function creates a session and sends it one message, and a memory store carries state from one run to the next.

EventBridge can't call the Claude Managed Agents for Amazon Bedrock API itself: the API needs SigV4 signing, and EventBridge API destinations support only Basic, API key and OAuth authorization. The function does the signing.

## How it works

![Architecture: EventBridge Scheduler invokes a Lambda function every minute; the function runs a Claude Managed Agents for Amazon Bedrock session with a memory store attached, and logs the result](../../images/architecture_2_scheduled.png)

| Step | What happens |
|---|---|
| 1 | `scheduled.py` creates a memory store and the counter agent, and writes both IDs to the SSM parameter `/CmaAgentFeatures/scheduled/agent` |
| 2 | It turns the schedule `CmaAgentFeatures-counter` (`rate(1 minute)`) on. From here on, nobody starts a session |
| 3 | Every minute the schedule invokes the function ([`function/index.py`](function/index.py)), as the scheduler role |
| 4 | The function creates a session with the store attached and asks Claude to read `/runs/count.md`, add 1 and write it back |
| 5 | It logs a `RUN_RESULT` line with the new count, and deletes the session |
| 6 | After two runs, `scheduled.py` turns the schedule off (also if you press Ctrl-C), reads the store and deletes it |

Each run is a new session. The memory store is the only thing that carries over, so a daily report or a recurring check can build on its last result.

## Run it

From `2_agent_features/`, with the main stack deployed:

```bash
uv run 2_4_scheduled/scheduled.py
```

It takes about two minutes and passes when its last line says `PASS: 3/3 checks passed`:

```
* schedule CmaAgentFeatures-counter is ENABLED
  run: count 1 in 5.6 s (sesn_01...)
  run: count 2 in 5.3 s (sesn_01...)
* schedule CmaAgentFeatures-counter is DISABLED
  [PASS] the schedule started two runs by itself: 2 runs in 200 s
  [PASS] the count went 1, then 2: the second run read what the first wrote: [1, 2]
  [PASS] the store holds the count: /runs/count.md: 2
```

**Why two minutes:** a `rate` schedule runs at most once a minute, and its first run can start up to a minute after you turn it on.

## Good to know

- **The schedule is created off.** Nothing runs, and no model is called, until you turn it on. `aws scheduler update-schedule` replaces the whole schedule, so read it with `get-schedule` and send its fields back with the new `State`. `set_schedule` in `scheduled.py` shows how.
- **No retries, on purpose.** A retried run would add 1 twice. The schedule has `MaximumRetryAttempts` 0 and the function's async retries are 0. A failed run is logged, and the next run tries again.
- **Make it real.** Change `PROMPT` in the function, and `scheduleExpression` (such as `cron(0 9 ? * MON-FRI *)` with a time zone) in [`infra/lib/features-stack.ts`](../infra/lib/features-stack.ts).
- **Least privilege.** The function's role may run sessions on the section's runtime, and read its SSM parameter. The scheduler role may invoke this one function. Neither may create agents or pass roles.
- **When no `run` lines appear,** read the function's log group, the stack output `CounterFunctionLogs`.
