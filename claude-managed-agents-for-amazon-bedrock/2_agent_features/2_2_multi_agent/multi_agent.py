#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""2.2 Multi-agent: a coordinator hands work to two specialist agents, in one session.

    uv run 2_2_multi_agent/multi_agent.py

    coordinator   no tools. Asks the researcher for the facts, gives them to the writer, and
                  replies with the writer's update
    researcher    bash and file tools, and this week's ticket log for customer Acme, which only it holds
    writer        no tools. Turns the facts into a two-line customer update

The ticket log is new each run and only the researcher's system prompt holds it, so the coordinator
and the writer can't produce the numbers themselves. Each called agent runs in its own thread of the
session, on the session's one tool runner container. After the turn, the script reads each
specialist's thread. It passes when the researcher ran a tool, the writer answered, and the reply
holds the average only the researcher computed. It archives the three agents at the end, because
the ticket log, and with it the researcher, is new each run.
"""
import os
import random
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from features import AGENT_PREFIX, MODEL, TOOLSET, cma_client, outputs, session, session_role  # noqa: E402  (also puts common/ on the path)
from cma_helpers import Checks, ensure_agent, log, run_turn, text_of  # noqa: E402

PROMPT = ("Write this week's support update for customer Acme: the number of tickets closed, "
          "the average resolution time in hours, and how many tickets took longer than 24 hours.")


def make_tickets():
    """A fresh ticket log each run, so the numbers can't be guessed. Returns (csv, facts)."""
    hours = [round(random.uniform(1, 48), 1) for _ in range(12)]
    csv = "ticket_id,resolution_hours\n" + "".join(f"T-{100 + i},{h}\n" for i, h in enumerate(hours))
    return csv, {"closed": len(hours), "average": f"{statistics.mean(hours):.1f}", "over_24h": sum(h > 24 for h in hours)}


tickets, facts = make_tickets()
log(f"the researcher's ticket log gives: {facts}")

stack = outputs()  # RuntimeArn, CallerRoleArn, SessionRoleArn, ...
client = cma_client(stack)  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
common = {"model": MODEL, "execution_identity": session_role(stack)}
# A called agent's description tells the coordinator what it is for.
researcher = ensure_agent(
    client, f"{AGENT_PREFIX}researcher", **common,
    description="Computes facts from Acme's support ticket log with bash.",
    system=("You hold Acme's ticket log for this week. When asked for facts, write it to "
            "/mnt/workspace/tickets.csv and compute the answer with bash; never do the arithmetic in your "
            "head. Round averages to one decimal. Reply with the numbers only.\n\n" + tickets),
    tools=[TOOLSET],
)
writer = ensure_agent(
    client, f"{AGENT_PREFIX}writer", **common,
    description="Turns facts into a short, friendly customer update.",
    system="You write customer updates. Given facts, write exactly two lines. Keep every number as given.",
    tools=[],
)
coordinator = ensure_agent(
    client, f"{AGENT_PREFIX}coordinator", **common,
    # Agents are addressed by name.
    system=(f"You lead a support team. You have no data and no tools. Ask {researcher.name} for the "
            f"facts, then give them to {writer.name}, and reply with the writer's update exactly. "
            "Do not compute or write the update yourself."),
    tools=[],
    # The agents this one may call. Each runs in its own thread of the session. On Bedrock the
    # multiagent block takes only the coordinator type.
    multiagent={"type": "coordinator", "agents": [{"type": "agent", "id": researcher.id},
                                                  {"type": "agent", "id": writer.id}]},
)
labels = {researcher.name: "researcher", writer.name: "writer", coordinator.name: "coordinator"}

checks = Checks()
try:
    with session(client, coordinator, stack["RuntimeArn"], title="multi-agent: Acme support update") as sid:
        # The session's stream carries the coordinator's events, and one line for each thread's
        # lifecycle and each hand-off.
        turn = run_turn(client, sid, PROMPT)
        reply = turn.last_message()

        # Each specialist's own tool calls and messages are in its thread. The coordinator's has no parent.
        print("\nThe specialists' threads:")
        threads = {}
        for t in client.beta.sessions.threads.list(sid):
            if not t.parent_thread_id:
                continue
            who = labels.get(getattr(t.agent, "name", None), "?")
            events = list(client.beta.sessions.threads.events.list(t.id, session_id=sid, limit=1000))
            tools = [e for e in events if e.type == "agent.tool_use"]
            said = [e for e in events if e.type == "agent.message"]
            threads[who] = (tools, said)
            for e in tools:
                command = e.input.get("command", e.input)
                print(f"  {who:<10} | [{e.name}] {' '.join(str(command).split())[:120]}")
            for e in said:
                print(f"  {who:<10} | says: {' '.join(text_of(e.content).split())[:160]}")

    print(f"\ncoordinator> {reply}\n")
    checks.check("the turn ended normally", turn.ok, turn.stop or "")
    checks.check("the researcher's thread ran a tool", threads.get("researcher", ([], []))[0])
    checks.check("the writer's thread answered", threads.get("writer", ([], []))[1])
    checks.check(f"the reply holds the average only the researcher computed, {facts['average']}", facts["average"] in reply)
finally:
    # The ticket log is new each run, so each run makes a new researcher (and, as the coordinator
    # names it, a new coordinator). Agents can't be deleted, only archived.
    for agent in (coordinator, researcher, writer):
        client.beta.agents.archive(agent.id)
        log(f"archived {agent.name}")

log(f"{'PASS' if checks.ok else 'FAIL'}: {checks.summary()}")
sys.exit(0 if checks.ok else 1)
