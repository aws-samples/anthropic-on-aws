---
name: cma-build-agent
description: "Create, run and debug a Claude Managed Agents (CMA) agent on Amazon Bedrock with the official Python SDK (AnthropicBedrock beta.agents and beta.sessions): define the agent, reuse it only if its settings match or create your own, run a session and stream its events, answer custom tools and tool confirmations, read the result and stop_details, clean up. Triggers on: build a CMA agent, Claude Managed Agents on Bedrock, AnthropicBedrock beta.agents, run a CMA session, custom tool for a CMA agent, why did my CMA session fail. Not for Amazon Bedrock Agents (bedrock-agent, InvokeAgent, action groups), OpenAI Managed Agents on Bedrock, or Converse API tool use (toolConfig): those are other products."
license: MIT-0
metadata:
  tags: bedrock, managed-agents, agents, sessions, custom-tools
---

# Build and run a CMA agent on Amazon Bedrock

CMA on Bedrock runs the agent loop in Amazon Bedrock. Built-in tools (`bash`, `read`, `write`, `edit`, `glob`,
`grep`) run in a tool runner: an AgentCore Runtime in the user's account, or a container the user starts.
Custom tools run in the user's application. Use this skill to write and run a script that creates an agent,
runs one session, and cleans up.

## Defaults

Use these unless the user says otherwise, and state each one you used in your reply.

| Setting | Default |
|---|---|
| Client | `anthropic[bedrock]==2.17.0`, class `AnthropicBedrock(aws_region=...)`. No base URL, no API key. |
| Region | `AWS_REGION`, else `us-east-1` |
| Model | `us.anthropic.claude-sonnet-5-5`. Always an inference profile ID with a geography prefix (`us.`, `eu.`, `global.`). Use `us.anthropic.claude-haiku-5-5` for cheap tests. |
| Permission policy | Set it explicitly, always. `always_allow` in `default_config` for an agent that only touches its sandbox; `always_ask` on any tool that changes another system. Never leave it unset: unset means `auto`, which adds hidden model calls. |
| Reply language | End the system prompt with "Reply in English." (or the user's language). |
| Environment | The AgentCore Runtime ARN in `RUNTIME_ARN`. Self-hosted only if the user asks: see [self-hosted.md](references/self-hosted.md). |
| Names | Prefix every agent name with the user's project prefix, such as `myteam-`, so cleanup can find them. |
| Retries | `once = client.with_options(max_retries=0)` for every create and send. The default client for reads. |

## Workflow

### 1. Check setup. STOP and report if any check fails.

Run every command with the project's `.venv/bin/python`. With no `.venv`, make one: `python3 -m venv .venv &&
.venv/bin/pip install "anthropic[bedrock]==2.17.0"` (it brings boto3). Each Bash call is a new shell, so with
settings in `.env` (step 2 of the samples' 0_quickstart/account-setup writes it) run `source .env && .venv/bin/python ...` as one command.
Run `0_quickstart/check-setup/check_setup.py` if the repo has it, else this check, which prints no IDs:

```python
import os, anthropic, boto3
region, arn = os.environ.get("AWS_REGION", "us-east-1"), boto3.client("sts").get_caller_identity()["Arn"]
print("1 assumed role:", ":assumed-role/" in arn)                 # IAM users and root get 403
print("2 anthropic 2.16.0 or later:", anthropic.__version__)
tags = boto3.client("iam").list_role_tags(RoleName=os.environ["SESSION_ROLE_ARN"].rsplit("/", 1)[1])["Tags"]
print("3 session role tagged:", {"Key": "ManagedAgentsExecutionRole", "Value": "enabled"} in tags)
runtime = boto3.client("bedrock-agentcore-control", region_name=region).get_agent_runtime(
    agentRuntimeId=os.environ["RUNTIME_ARN"].rsplit("/", 1)[1])
print("4 runtime in this Region is READY:", runtime["status"] == "READY")
anthropic.AnthropicBedrock(aws_region=region).beta.agents.list(limit=1)   # one page; list() reads them all
print("5 CMA API answers: True")
```

Checks 3 and 4 need `iam:ListRoleTags` and `bedrock-agentcore:GetAgentRuntime` (not CMA actions): report an
AccessDenied there as not checked, and ask before you go on. The values are the account stack's outputs
(`SessionRoleArn`, `RuntimeArn`); with no stack, have the user deploy the CMA user guide's account setup first.

### 2. Define the agent

Write one script. Steps 2 to 7 fill in this shape:

```python
import itertools, json, os, queue, secrets, threading, time
from anthropic import AnthropicBedrock, APIConnectionError

client = AnthropicBedrock(aws_region=os.environ.get("AWS_REGION", "us-east-1"))
once = client.with_options(max_retries=0)                 # creates and sends are not idempotent

def main():
    agent = ensure_agent("myteam-helper")                  # step 3
    session = once.beta.sessions.create(agent={"type": "agent", "id": agent.id, "version": agent.version},
                                        environment_id=os.environ["RUNTIME_ARN"], title="...")  # the checked version
    try:
        idle = run_turn(session.id, "the task", answer)    # steps 4 and 5
        report(session.id, idle)                           # step 6: read and save the results
    finally:
        clean_up(session.id)                               # step 7
```

Write the config as a dict. Shapes for tools, custom tools, MCP gateways, skills and subagents are in
[agent-config.md](references/agent-config.md). An agent that needs only custom tools can leave out
`agent_toolset_20260401`. Custom tools take no `permission_policy`: your code decides when to answer.

```python
CONFIG = dict(
    model="us.anthropic.claude-sonnet-5-5",
    system="You are ... Use your tools to check facts. Reply in English.",
    tools=[
        {"type": "agent_toolset_20260401",
         "default_config": {"permission_policy": {"type": "always_allow"}},
         "configs": [{"name": "bash", "permission_policy": {"type": "always_ask"}}]},
        {"type": "custom", "name": "get_rate", "description": "Exchange rate from one currency to another.",
         "input_schema": {"type": "object", "properties": {"base": {"type": "string"},
                          "quote": {"type": "string"}}, "required": ["base", "quote"]}},
    ],
)
```

### 3. Reuse the agent, or create your own

Agents can't be deleted, only archived: reuse one whose live settings match CONFIG. An agent with your name may
be someone else's, so update only one your code marked in `metadata` at create; otherwise create one with a suffix.

```python
MARK = {"managed_by": "myteam-helper-script"}              # set at create; update only agents that carry it

def plain(value, policy=None):  # drops what the live agent adds: defaults, and in each tool config a type
    if isinstance(value, dict):    # that repeats its name and the toolset's permission policy
        inherited = (value.get("default_config") or {}).get("permission_policy")
        return {k: plain(v, inherited if k == "configs" else None) for k, v in value.items()
                if v not in (None, [], {}) and (k, v) != ("enabled", True) and (k, v) != ("permission_policy", policy)
                and not (k == "type" and v == value.get("name"))}
    return [plain(v, policy) for v in value] if isinstance(value, list) else value

def same(agent):    # the live agent has CONFIG's settings, the session role, and nothing CONFIG leaves out
    live = agent.model_dump()
    return (agent.model.id == CONFIG["model"] and agent.execution_identity.role_arn == os.environ["SESSION_ROLE_ARN"]
            and all(plain(live.get(k)) == plain(v) for k, v in CONFIG.items() if k != "model")
            and not any(live.get(k) for k in ("mcp_servers", "skills", "multiagent") if k not in CONFIG))

def ensure_agent(name):
    taken = []
    for item in client.beta.agents.list(limit=100):
        if item.name == name or item.name.startswith(name + "-"):
            agent = client.beta.agents.retrieve(item.id)  # list items carry no settings
            if same(agent):
                return agent                              # same settings: nothing to change
            if (agent.metadata or {}).get("managed_by") == MARK["managed_by"]:
                once.beta.agents.update(agent.id, version=agent.version, **CONFIG)
                agent = client.beta.agents.retrieve(agent.id)
                if same(agent):   # an update keeps the role, and fields CONFIG leaves out: check, don't assume
                    return agent
            taken.append(agent.name)                      # someone else's, or still different: leave it alone
    new_name = name if name not in taken else f"{name}-{secrets.token_hex(3)}"
    return once.beta.agents.create(name=new_name, metadata=MARK, **CONFIG,
                                   execution_identity={"type": "aws_role", "role_arn": os.environ["SESSION_ROLE_ARN"]})
```

### 4. Run a session and stream it

Open the stream before you send, and answer every `requires_action` idle; any other `session.status_idle`
ends the turn. After a drop or a close, reopen the stream, list the events, and skip IDs you've seen (`seen`
starts with earlier turns' events, so their idle can't end this turn). A failed send is not a drop: resend only
once the list shows your event is missing. The service closes a stream after 10 minutes with no event, even
mid-turn. Keepalives (every 15 s) don't count, but they stop read timeouts: `events_until` holds the deadline.

```python
def send(session_id, events):
    try:
        once.beta.sessions.events.send(session_id, events=events)
    except APIConnectionError as error:   # the events may be stored: list them before you send again
        raise RuntimeError(f"send to {session_id} failed; list its events before you resend") from error

def events_until(stream, deadline):   # a thread reads; this waits on its queue, so the deadline holds
    q = queue.Queue()
    def read():
        try:
            for event in stream:
                q.put(event)
        except Exception as error:
            q.put(error)
        q.put(None)
    threading.Thread(target=read, daemon=True).start()
    while (left := deadline - time.monotonic()) > 0:
        try:
            item = q.get(timeout=left)
        except queue.Empty:
            break
        if item is None:
            return                                         # the stream ended: reconnect
        if isinstance(item, Exception):
            raise item
        yield item
    raise TimeoutError("the turn's deadline passed")       # then clean_up interrupts the session

CALLS = ("agent.custom_tool_use", "agent.tool_use", "agent.mcp_tool_use")

def run_turn(session_id, text, answer, timeout=600):
    history = list(client.beta.sessions.events.list(session_id))
    seen = {e.id for e in history}                         # earlier turns: the turn boundary
    waiting = {e.id: e for e in history if e.type in CALLS}
    answered, reconnecting, deadline = set(), False, time.monotonic() + timeout
    while time.monotonic() < deadline:
        stream = client.beta.sessions.events.stream(session_id)   # open before sending
        if not reconnecting:
            try:
                send(session_id, [{"type": "user.message", "content": [{"type": "text", "text": text}]}])
            except BaseException:
                stream.close()
                raise
        try:
            backlog = list(client.beta.sessions.events.list(session_id)) if reconnecting else []
            for event in itertools.chain(backlog, events_until(stream, deadline)):
                if event.id in seen:
                    continue
                seen.add(event.id)
                if event.type in CALLS:
                    waiting[event.id] = event
                if event.type == "session.status_idle":
                    if event.stop_reason.type != "requires_action":
                        return event
                    for event_id in event.stop_reason.event_ids:
                        call = waiting.get(event_id)
                        # A new requires_action idle follows each partial answer and lists the calls still
                        # waiting: answer each call once. An already-allowed call resumes by itself.
                        if call is None or event_id in answered or getattr(call, "evaluated_permission", None) == "allow":
                            continue
                        send(session_id, [answer(call)])
                        answered.add(event_id)                     # only after the send worked
                if event.type in ("session.status_terminated", "session.deleted"):
                    raise RuntimeError(f"session {session_id} ended")
        except APIConnectionError:
            pass                                   # the stream dropped
        finally:
            stream.close()
        reconnecting = True                        # reopen, then list, then skip what was seen
    raise TimeoutError(f"turn did not finish in {timeout} s")
```

### 5. Answer custom tools and confirmations

`answer(call)` returns one event. Custom tools run in your code; built-in and MCP calls under `always_ask` need a
decision. The model goes on only after every waiting call has its answer. `run_turn` sends one answer per send;
to save sends (60 a minute per account and Region), one send can carry several waiting custom tools' results.

```python
def answer(call):
    if call.type == "agent.custom_tool_use":
        result, ok = run_my_tool(call.name, call.input)            # your code
        return {"type": "user.custom_tool_result", "custom_tool_use_id": call.id,
                "content": [{"type": "text", "text": result}], "is_error": not ok}
    decision = "allow" if is_safe(call) else "deny"                # your policy, or ask the user
    return {"type": "user.tool_confirmation", "tool_use_id": call.id, "result": decision}
```

### 6. Read the result

1. Check `idle.stop_reason.type`: `end_turn` (done), `retries_exhausted` (a model request or S3 setup failed;
   read the `session.error` events), or `requires_action` (you stopped early).
2. Check `idle.stop_details`. A refusal ends `end_turn` with `stop_details.type == "refusal"`.
3. Read the last `agent.message` from `client.beta.sessions.events.list(session.id, types=["agent.message"])`
   whose `session_thread_id` is absent or `None`; a set value means a subagent wrote it. Its text is
   `"".join(b.text for b in message.content if b.type == "text")`.
4. Read the tool results (`is_error`) before you call the task done. An idle session is not proof it worked.
5. Report `client.beta.sessions.retrieve(session.id).usage`: input, output and cache-read tokens, `cache_creation` by
   TTL, and `active_seconds`. `list_cost` is a list-price estimate in whole cents (observed, not in the docs): price tokens yourself.

Event types and stop reasons: [events-and-stop-reasons.md](references/events-and-stop-reasons.md).

### 7. Clean up. Kill what you started; keep the evidence.

1. Save what you need first: the reply and the session ID. `clean_up` saves the events to `<session id>-events.json`.
2. A running session can't be deleted. Session `status` is `idle`, `running`, `rescheduling` or `terminated`:

   ```python
   def clean_up(session_id):
       with open(f"{session_id}-events.json", "w") as f:  # keep the evidence: the delete removes it
           json.dump([e.model_dump(mode="json") for e in client.beta.sessions.events.list(session_id)], f)
       if client.beta.sessions.retrieve(session_id).status in ("running", "rescheduling"):
           send(session_id, [{"type": "user.interrupt"}])
           for _ in range(30):                           # up to a minute
               if client.beta.sessions.retrieve(session_id).status not in ("running", "rescheduling"):
                   break
               time.sleep(2)
       once.beta.sessions.delete(session_id)
   ```
3. Call `clean_up` in a `finally:` block so a failed run cleans up too.
4. Archive the agent only if the user is done with it: `once.beta.agents.archive(agent.id)`. Archived agents stay
   in the account, hidden from `agents.list` unless you pass `include_archived=True`.
5. Self-hosted: stop the container you started.

## Error handling

| What you see | Do this |
|---|---|
| 403 on any call | Report the identity, action and resource from the message. Check the role is an assumed role. Don't retry with another role. See [permissions.md](references/permissions.md). |
| 400 `model must be an Amazon Bedrock inference profile ID` | Use `us.anthropic...` (with the prefix), not a bare model name. |
| 400 `unknown field` or `feature_unsupported_on_platform` | A field Bedrock refuses (such as `budget`, `vault_ids`, `web_search`, outcomes). See [api-on-bedrock.md](references/api-on-bedrock.md). |
| 400 `the role could not be assumed` | The session role's trust policy or `ManagedAgentsExecutionRole` tag is wrong. STOP and report. |
| 404 `no such session` / `no such agent` | Wrong project (`anthropic-workspace-id`), or the resource was deleted. |
| 429 `rate_limit_error` | Wait `retry-after` seconds, then retry with backoff. Creates and sends: 60 a minute per account and Region. |
| 503, 529, or 500 `overloaded` on a create | Nothing was created. List agents or sessions first, then retry once. |
| Every turn ends `retries_exhausted` with `model_request_failed_error` | The session role can't call the model, or its policy lacks the session's project. Fable needs the account in `aws_review` retention mode. STOP and report. |
| A tool call result says no sandbox was available | The runtime's container failed to start. Read the runtime's log group `/aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT`. |

Before you write anything else, read [gotchas.md](references/gotchas.md): the behaviors that break scripts.

## References

- [api-on-bedrock.md](references/api-on-bedrock.md): endpoint, headers, SDK quirks, differences from Anthropic's API.
- [agent-config.md](references/agent-config.md): agent and session shapes, tools, skills, subagents, limits.
- [events-and-stop-reasons.md](references/events-and-stop-reasons.md): every event you'll see, and what to do.
- [gotchas.md](references/gotchas.md): what will break a script, and the code that handles it.
- [permissions.md](references/permissions.md): the three identities and the IAM each one needs.
- [self-hosted.md](references/self-hosted.md): run the tool runner in Docker, with a connect-only role.
