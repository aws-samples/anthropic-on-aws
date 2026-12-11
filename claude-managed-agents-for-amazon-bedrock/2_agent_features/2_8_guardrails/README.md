# 2.8 Guardrails

Claude Managed Agents for Amazon Bedrock has no field that names a guardrail for one agent or one session. But the model calls it makes for your sessions are Amazon Bedrock calls in your account, made as the session role, so an **account-enforced guardrail** applies to them. This sample enforces a guardrail that blocks one word, and shows what a session sees when it blocks a message and when it blocks a reply.

> **Enforcement covers the whole account and Region, not only Claude Managed Agents for Amazon Bedrock.** The guardrail stack limits it to one model, `GUARDRAIL_MODEL` in `sample.env` (Haiku 5.5), and 2.8's agent uses that model. While the stack is deployed, **every** call to that model in the account is checked, and any role that calls it without `bedrock:ApplyGuardrail` on the guardrail is denied, even for calls the guardrail would let through. Check who else in the account uses the model before you deploy.

## How it works

The guardrail stack ([`infra/lib/guardrail-stack.ts`](../infra/lib/guardrail-stack.ts)) creates three things:

| Resource | What it is |
|---|---|
| `AWS::Bedrock::Guardrail` | A word filter for `NIGHTJAR`, with a blocked message for input and one for output |
| `AWS::Bedrock::GuardrailVersion` | Enforcement needs a numbered version, not `DRAFT` |
| `AWS::Bedrock::EnforcedGuardrailConfiguration` | Enforces that version on the account's calls, limited with `modelEnforcement.includedModels` |

The main stack's session role has `bedrock:ApplyGuardrail`. Bedrock checks it as the caller of every call the guardrail applies to.

A blocked turn is not an error. The turn ends with `end_turn`, and the agent's message is the guardrail's blocked message:

| What was blocked | The agent's message | The next turn in the same session |
|---|---|---|
| A message you sent | The blocked message for input | Blocked as well. Each model call sends the whole conversation, and the blocked message is still in it. Start a new session |
| The model's reply | The blocked message for output | Runs normally. The blocked reply isn't kept in the conversation, so your earlier request looks unanswered, and the model may answer it again in its next reply, which is then blocked too. The sample's next question starts with "Ignore my earlier request" |

## Run it

From `2_agent_features/`, with the main stack deployed:

```bash
(cd infra && npx cdk deploy CmaAgentFeaturesGuardrail)
uv run 2_8_guardrails/guardrails.py
```

It takes about 30 seconds and passes when its last line says `PASS: 5/5 checks passed`:

```
  [PASS] an ordinary question is answered: end_turn: 'The capital of France is Paris.'
  [PASS] a message with the word gets the blocked message for input: end_turn: "Your message was blocked by this account's guardrail."
  [PASS] the next question is blocked too: the word is still in the conversation: end_turn: "Your message was blocked by this account's guardrail."
  [PASS] a reply with the word gets the blocked message for output: end_turn: "The reply was blocked by this account's guardrail."
  [PASS] the next question is answered: the blocked reply was not kept: end_turn: 'The capital of Spain is Madrid.'
```

## Good to know

- **Use any guardrail policy.** The word filter keeps the sample predictable. Content filters, denied topics, PII and contextual grounding work the same way.
- **Cost grows with the session.** Each model call sends the whole conversation, so the guardrail checks all of it on every call.
- **A missing permission looks like a model failure.** A session role without `bedrock:ApplyGuardrail` fails each turn with `model_request_failed_error` ("Permission denied for this operation") and goes idle with `retries_exhausted`.
- **`selectiveContentGuarding` makes no difference** for sessions. Claude Managed Agents for Amazon Bedrock marks no part of a request for the guardrail, so the guardrail checks all of it.
- **To change the word,** edit `blockedWord` in [`infra/bin/app.ts`](../infra/bin/app.ts) and deploy again. The version's description names the word, so CloudFormation publishes a new version.
- **To remove the enforcement,** run `npx cdk destroy CmaAgentFeaturesGuardrail` from `infra/`.
