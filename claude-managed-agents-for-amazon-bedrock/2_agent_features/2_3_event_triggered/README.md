# 2.3 Event-triggered sessions

Claude Managed Agents for Amazon Bedrock doesn't call you, and nothing starts a session for you. To run an agent when something happens, have the event invoke a small function that creates the session. In this sample a ticket landing in an S3 bucket starts a session through Amazon EventBridge and AWS Lambda, and Claude's answer lands back in the bucket. Nothing on your machine takes part once the file is uploaded.

## How it works

![Architecture: a ticket uploaded to S3 sends Object Created to EventBridge, which invokes a Lambda function that runs a Claude Managed Agents for Amazon Bedrock session and writes the answer back to the bucket](../../images/architecture_2_event_triggered.png)

| Step | What happens |
|---|---|
| 1 | `event_triggered.py` creates the triage agent and writes its ID to the SSM parameter `/CmaAgentFeatures/event-triggered/agent` |
| 2 | It uploads `tickets/ticket-1042.txt` to `inbox/` in the main stack's bucket. That is all it does to start the work |
| 3 | The bucket sends `Object Created` to EventBridge. A rule matches new objects under `inbox/` and invokes the function |
| 4 | The function ([`function/index.py`](function/index.py)) reads the ticket and the agent ID, creates a session, sends the ticket with a request for a JSON triage, and reads the events until Claude answers |
| 5 | It deletes the session and writes the answer to `outbox/ticket-1042.json`. The rule ignores `outbox/`, so this starts nothing |

The function is a Claude Managed Agents for Amazon Bedrock caller of its own. It signs its calls with SigV4 as its role, which may create, send to, read and delete sessions on the section's runtime, and nothing else in the API. Sessions inherit the agent's execution role, so the function needs no `iam:PassRole`.

## Run it

From `2_agent_features/`, with the main stack deployed:

```bash
uv run 2_3_event_triggered/event_triggered.py
```

It takes about 15 seconds. It passes when the answer names order `B-58213`, which only the ticket holds, with an urgency of low, medium or high, and `GET` on the function's session answers 404.

## Good to know

- **Any EventBridge event works.** This sample uses S3 `Object Created`. The same function works for a ticket system, a CloudWatch alarm or a partner event bus. Change the rule's `eventPattern` in [`infra/lib/features-stack.ts`](../infra/lib/features-stack.ts) and how the handler reads the event.
- **No retries, on purpose.** Creating a session isn't idempotent, so a retried invocation would run a second session. The rule's target and the function both have retries set to 0. A failure is written to the outbox file as `{"error": ...}`. If your source can deliver the same event twice, add a DynamoDB conditional write before the create.
- **Nothing is reachable from outside.** There is no API Gateway and no function URL. Only the rule may invoke the function, and the bucket blocks public access and refuses non-TLS requests.
- **The agent ID lives in SSM.** The function reads it on every run, so pointing it at a new agent needs no redeploy.
- **When the answer doesn't arrive,** read the function's log group, the stack output `TicketFunctionLogs`.
