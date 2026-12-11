# 2.2 Multi-agent

An agent can call other agents. A **coordinator** hands work to the agents in its `multiagent` list, and each of them runs in its own thread of the same session, with its own model, system prompt, tools and skills. In this sample a coordinator writes this week's support update for customer Acme with the help of a researcher and a writer.

| Agent | Tools | What it does |
|---|---|---|
| coordinator | none | Asks the researcher for the facts, gives them to the writer, and replies with the writer's update |
| researcher | bash and file tools | Holds this week's ticket log (only its system prompt has it) and computes the facts with bash |
| writer | none | Turns the facts into a two-line customer update |

## How it works

![Architecture: your terminal creates a coordinator and two specialist agents; the coordinator asks the researcher for facts, the researcher runs bash in the session's tool runner container on your AgentCore Runtime, and the writer turns the facts into an update](../../images/architecture_2_multi_agent.png)

Create the called agents first, then the coordinator, whose `multiagent` list names them:

```json
"multiagent": {
  "type": "coordinator",
  "agents": [{ "type": "agent", "id": "agent_...researcher" }, { "type": "agent", "id": "agent_...writer" }]
}
```

The coordinator addresses an agent by its name, and reads each agent's `description` to decide what to send it. Open the session on the coordinator. Its stream carries the coordinator's own events, plus `session.thread_created`, `agent.thread_message_sent` and `agent.thread_message_received` for each hand-off. A called agent's tool calls and messages are in its thread:

```
GET /sessions/{id}/threads                        the threads, each with its agent and its token usage
GET /sessions/{id}/threads/{thread_id}/events     one thread's events
```

## Run it

From `2_agent_features/`, with the main stack deployed:

```bash
uv run 2_2_multi_agent/multi_agent.py
```

It takes about 30 seconds. It prints the coordinator's events, then each specialist's thread, and passes when its last line says `PASS: 4/4 checks passed`: the researcher ran a tool, the writer answered, and the reply holds the average resolution time only the researcher computed.

The ticket log is new each run, so the coordinator and the writer can't produce the numbers themselves. Because the researcher's system prompt holds the log, each run makes three new agents, and the script archives them at the end.

## Good to know

- **The turn is over when the coordinator's thread is.** The coordinator goes idle while a called agent works. The turn ends when `session.status_idle` arrives without a `session_thread_id`. `run_turn` in [common/cma_helpers.py](../../common/cma_helpers.py#L116) handles this.
- **A coordinator can be idle with `requires_action` for a call that needs no answer.** This happens while a called agent runs a built-in tool. If every call in `stop_reason.event_ids` has `evaluated_permission` `allow`, keep reading. `run_turn` does that too.
- **One tool runner for all threads.** Every thread runs on the session's container, so a file one agent writes can be read, or overwritten, by another. Every thread can also read every agent's skills folders, but each is told only of its own.
- **Limits.** A coordinator can list up to 20 agents. An agent it lists can't have a `multiagent` list of its own. The list can include `{"type": "self"}`.
- **Agents are versioned.** The list pins each agent's version when the session is created, so changing a called agent affects new sessions only.
