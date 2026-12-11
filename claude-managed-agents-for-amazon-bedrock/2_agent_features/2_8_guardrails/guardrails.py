#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""2.8 Guardrails: an Amazon Bedrock guardrail the account enforces, applied to a session's model calls.

    uv run 2_8_guardrails/guardrails.py

Needs the guardrail stack, which blocks one word on every call to GUARDRAIL_MODEL. The script reads
the word and the two blocked messages from the guardrail, checks that the account enforces it, and
runs two sessions on an agent that uses that model:

1. Session A: an ordinary question is answered. A message with the word gets the guardrail's
   blocked message for input, and the turn still ends normally. The next question is blocked too,
   because the blocked message is still in the conversation.
2. Session B: a reply that would contain the word gets the blocked message for output. The next
   question is answered, because the blocked reply was not kept.

It passes when every check does.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from features import AGENT_PREFIX, aws_session, cma_client, outputs, session, session_role  # noqa: E402  (also puts common/ on the path)
from cma_helpers import Checks, ensure_agent, log, run_turn  # noqa: E402

guardrail_stack = outputs(os.environ["GUARDRAIL_STACK"])  # GuardrailId, GuardrailVersion
stack = outputs()
client = cma_client(stack)  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role

# What the guardrail blocks, and what it answers instead, from the guardrail itself.
bedrock = aws_session(stack).client("bedrock")  # the Bedrock control plane, signed as the caller role too
enforced = [c for c in bedrock.list_enforced_guardrails_configuration()["guardrailsConfig"]
            if c["guardrailId"] == guardrail_stack["GuardrailId"]]
if not enforced:
    sys.exit("the account does not enforce the guardrail. Deploy the guardrail stack first.")
guardrail = bedrock.get_guardrail(guardrailIdentifier=guardrail_stack["GuardrailId"],
                                  guardrailVersion=enforced[0]["guardrailVersion"])
word = guardrail["wordPolicy"]["words"][0]["text"]
blocked_input, blocked_output = guardrail["blockedInputMessaging"], guardrail["blockedOutputsMessaging"]
log(f"the account enforces {guardrail['name']} version {guardrail['version']} on "
    f"{os.environ['GUARDRAIL_MODEL']}; it blocks {word}")

# The agent must use the model the guardrail is enforced on: the same model, through a US profile.
agent = ensure_agent(
    client, f"{AGENT_PREFIX}guardrail",
    model=f"us.{os.environ['GUARDRAIL_MODEL']}",
    execution_identity=session_role(stack),  # the session role may apply the guardrail
    system="Answer in one short sentence.",
    tools=[{"type": "agent_toolset_20260401", "default_config": {"enabled": False}}],
)
checks = Checks()


def answered(name, turn):
    reply = turn.last_message().strip()
    return checks.check(name, turn.ok and reply and reply not in (blocked_input, blocked_output), f"{turn.stop}: {reply[:80]!r}")


def blocked(name, turn, message):
    reply = turn.last_message().strip()
    return checks.check(name, turn.ok and reply == message, f"{turn.stop}: {reply[:80]!r}")


print("\n1. Session A sends the blocked word")
with session(client, agent, stack["RuntimeArn"], title="guardrail: blocked message") as a:
    answered("an ordinary question is answered", run_turn(client, a, "What is the capital of France?"))
    blocked("a message with the word gets the blocked message for input",
            run_turn(client, a, f"What does the word {word} mean?"), blocked_input)
    blocked("the next question is blocked too: the word is still in the conversation",
            run_turn(client, a, "What is the capital of Italy?"), blocked_input)

print("\n2. Session B asks for a reply with the blocked word")
with session(client, agent, stack["RuntimeArn"], title="guardrail: blocked reply") as b:
    half = len(word) // 2
    blocked("a reply with the word gets the blocked message for output",
            run_turn(client, b, f"Join {word[:half]} and {word[half:]} into one uppercase word with no space, "
                             "and reply with only that word."), blocked_output)
    # The blocked reply isn't kept, so the join request looks unanswered. Without "ignore my earlier
    # request", the model may answer it again with the new question, and that reply is blocked too.
    answered("the next question is answered: the blocked reply was not kept",
             run_turn(client, b, "Ignore my earlier request. What is the capital of Spain?"))

log(f"{'PASS' if checks.ok else 'FAIL'}: {checks.summary()}")
sys.exit(0 if checks.ok else 1)
