"""3.3 PrivateLink: runs the hello flow from inside a VPC that has no internet path.

run.py invokes this function. It checks that CMA's API host resolves to the VPC endpoint, creates an
agent and a session, sends one message, reads Claude's reply, deletes the session and archives the
agent. Then it tries a public HTTPS host, which must fail.

Its CMA calls use the Anthropic Python SDK, bundled with this function at deploy time (see
requirements.txt). anthropic.AnthropicBedrock signs them with SigV4 as this function's role. The
code is the same as outside a VPC: private DNS makes the usual host name resolve to the endpoint.

    {}                     the test
    {"action": "cleanup"}  archive the hello agents a killed run left
"""
import ipaddress
import os
import socket
import time

import anthropic

CMA_HOST = f"bedrock.{os.environ['AWS_REGION']}.amazonaws.com"  # the host AnthropicBedrock calls for CMA
AGENT_PREFIX = os.environ["AGENT_PREFIX"]
PROMPT = "Run `uname -m; id -u; pwd` in bash, then tell me in one sentence where you are running."
TURN_DEADLINE = 90  # seconds; the function's timeout is 150

# Created once per container and reused by later invocations. CMA creates are not idempotent, so no
# SDK retries: a retried create whose first answer was lost would make a second agent or session.
client = anthropic.AnthropicBedrock(timeout=30, max_retries=0)


def resolve(host):
    """The host's IPv4 addresses, sorted."""
    return sorted({a[4][0] for a in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)})


def all_private(ips, cidr):
    """True when every address is inside the VPC's CIDR, that is, on the endpoint's network interfaces."""
    net = ipaddress.ip_network(cidr)
    return bool(ips) and all(ipaddress.ip_address(ip) in net for ip in ips)


def text_of(content):
    if isinstance(content, str):
        return content
    return "".join(getattr(block, "text", None) or "" for block in content or [])


def ask(session_id, text):
    """Send one message and read the session's stream until Claude has answered.
    Returns (bash commands, bash output, reply)."""
    cmds, output, reply = [], [], None
    deadline = time.time() + TURN_DEADLINE
    # Open the stream first, then send, so the stream sees every event of the turn.
    with client.beta.sessions.events.stream(session_id) as stream:
        client.beta.sessions.events.send(session_id, events=[
            {"type": "user.message", "content": [{"type": "text", "text": text}]}])
        for event in stream:
            if event.type == "agent.tool_use":
                cmds.append(str((event.input or {}).get("command", event.input)))
            elif event.type in ("agent.tool_result", "user.tool_result"):
                output.append(text_of(event.content).strip())
            elif event.type == "agent.message":
                reply = text_of(event.content)
            elif event.type == "session.error":
                raise RuntimeError(f"session error: {str(event.error)[:300]}")
            elif event.type == "session.status_terminated":
                raise RuntimeError("the session ended before Claude answered")
            elif event.type == "session.status_idle" and reply is not None:
                return cmds, "\n".join(output), reply
            if time.time() > deadline:
                break
    raise RuntimeError(f"no reply after {TURN_DEADLINE} s")


def delete_session(session_id):
    for _ in range(10):  # a running session can't be deleted yet
        try:
            client.beta.sessions.delete(session_id)
            return True
        except anthropic.NotFoundError:
            return True
        except anthropic.APIStatusError:
            time.sleep(3)
    return False


def hello(out):
    """The hello flow: agent, session, one message, Claude's reply. Cleans up in any case."""
    agent_id = session_id = None
    started = time.time()
    try:
        agent_id = client.beta.agents.create(
            name=f"{AGENT_PREFIX}{int(time.time())}",
            model=os.environ["MODEL"],
            # CMA assumes this role to call Claude and start the tool runner. Sessions inherit it.
            execution_identity={"type": "aws_role", "role_arn": os.environ["SESSION_ROLE_ARN"]},
            system="You are a concise assistant with a Linux workspace. Use bash when asked.",
            tools=[{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}],
        ).id
        out["agent_id"] = agent_id
        # The environment is the AgentCore Runtime that runs the session's tool runner.
        session_id = client.beta.sessions.create(agent=agent_id, environment_id=os.environ["ENVIRONMENT_ID"]).id
        out["session_id"] = session_id
        out["bash"], out["bash_output"], out["reply"] = ask(session_id, PROMPT)
    except Exception as error:  # report it to run.py instead of failing the invoke
        out["error"] = str(error)[:500]
    finally:
        out["turn_seconds"] = round(time.time() - started, 1)
        started = time.time()
        if session_id:
            out["session_deleted"] = delete_session(session_id)
        if agent_id:  # agents can only be archived, not deleted
            try:
                client.beta.agents.archive(agent_id)
                out["agent_archived"] = True
            except anthropic.APIError:
                out["agent_archived"] = False
        out["cleanup_seconds"] = round(time.time() - started, 1)


def egress_probe(host, timeout=5):
    """Try a TCP connection to a public host on 443. Returns what happened, never raises."""
    started = time.time()
    try:
        ips = resolve(host)
    except OSError as error:
        return {"host": host, "connected": False, "reason": f"DNS failed: {error}",
                "seconds": round(time.time() - started, 1)}
    try:
        socket.create_connection((ips[0], 443), timeout=timeout).close()
        return {"host": host, "ip": ips[0], "connected": True, "seconds": round(time.time() - started, 1)}
    except socket.timeout:
        reason = f"timed out after {timeout} s"
    except OSError as error:
        reason = f"{type(error).__name__}: {error}"
    return {"host": host, "ip": ips[0], "connected": False, "reason": reason,
            "seconds": round(time.time() - started, 1)}


def archive_leftovers():
    archived = []
    for agent in client.beta.agents.list(limit=100):  # the SDK fetches every page
        if agent.name.startswith(AGENT_PREFIX) and not agent.archived_at:
            client.beta.agents.archive(agent.id)
            archived.append(agent.id)
    return {"archived": archived}


def handler(event, context):
    if (event or {}).get("action") == "cleanup":
        return archive_leftovers()
    started = time.time()
    ips = resolve(CMA_HOST)
    out = {"cma_host": CMA_HOST, "cma_ips": ips, "cma_private": all_private(ips, os.environ["VPC_CIDR"]),
           "dns_seconds": round(time.time() - started, 2)}
    hello(out)
    out["egress"] = egress_probe(os.environ["EGRESS_TEST_HOST"])
    print(out)
    return out
