"""Lists what Claude Managed Agents on Amazon Bedrock refuses or treats differently in a request body that
was written for Anthropic's API, with the replacement and the Amazon Bedrock user guide section.

    python port_check.py examples/agent_anthropic.json          # an agent body (POST /v1/agents)
    python port_check.py examples/session_anthropic.json        # a session body (POST /v1/sessions)
    python port_check.py events.json                            # an events body ({"events": [...]})
    python port_check.py body.json --json                       # the same findings as JSON

The check reads the file only. It makes no AWS calls.

    python port_check.py --prove                                # send each unported field to Bedrock

--prove sends one request per row, with a body that is valid for Bedrock except for that one field, and
records the HTTP status, the error type and message, and the x-amzn-requestid. Refused creates make nothing
and use no tokens. It creates one agent for the session rows and one for the default-policy row, archives
both, and deletes any session that gets made. It needs AWS_PROFILE, AWS_REGION and SESSION_ROLE_ARN.
"""
import argparse
import json
import os
import re
import sys
import time

GUIDE = "https://docs.aws.amazon.com/bedrock/latest/userguide/"
DIFF = GUIDE + "claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-differences"
CREATE_AGENT = GUIDE + "claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-create-agent-request"
CREATE_SESSION = GUIDE + "claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-create-session-request"
RESOURCES = GUIDE + "claude-managed-agents-bedrock-api-reference.html#claude-managed-agents-bedrock-api-reference-session-resources"
COMPARED = GUIDE + "claude-managed-agents-bedrock-limitations.html#claude-managed-agents-bedrock-limitations-compared-with-anthropic-s-api"
BOUNDARIES = GUIDE + "claude-managed-agents-bedrock-limitations.html#claude-managed-agents-bedrock-limitations-preview-boundaries"
POLICY = "https://platform.claude.com/docs/en/managed-agents/amazon-bedrock#permission-policy-defaults"

# What each finding means on Bedrock, what to use instead, and where the guide says so.
RULES = {
    "model-name": ("Claude model names, IDs with no geography prefix and inference profile ARNs are refused",
                   "an inference profile ID, such as us.anthropic.claude-sonnet-5-5", DIFF),
    "inference-geo": ("model.inference_geo is refused", "pick the geography with the model ID's prefix (us., eu., global.)", DIFF),
    "model-speed": ("model.speed accepts only standard", "leave speed out, or send standard", CREATE_AGENT),
    "execution-identity": ("an agent needs an IAM role that its sessions run as", 'execution_identity: {"type": "aws_role", '
                           '"role_arn": <session role>}; the caller needs iam:PassRole on it', CREATE_AGENT),
    "allowed-role-arns": ("allowed_role_arns is refused", "one role per agent; a session create may name another role", DIFF),
    "web-tools": ("a configs entry naming web_fetch or web_search is refused, even with enabled false",
                  "drop the entry; for search, the AgentCore Gateway Web Search Tool as an MCP toolset", DIFF),
    "toolset-no-web": ("the agent toolset has bash, read, write, edit, glob and grep, and no web tools",
                       "nothing to change in the body; check that the prompt doesn't count on web access", BOUNDARIES),
    "default-policy": ("a toolset with no permission policy gets auto (or always_ask), where Anthropic's API gives "
                       "the agent toolset always_allow and MCP toolsets always_ask", "set default_config.permission_policy", POLICY),
    "url-mcp": ("url MCP servers are refused", 'an AgentCore Gateway: {"type": "aws_agentcore_gateway", "name": ..., '
                '"gateway_arn": ...}', DIFF),
    "skills-api": ("stored skills (anthropic and custom) are refused", "a sandbox_path folder in the tool runner, or an "
                   "s3_mount folder of skills", DIFF),
    "multiagent": ("only the coordinator multi-agent type is available", '{"type": "coordinator", "agents": [...]}', COMPARED),
    "environment": ("there is no environments API; environment_id must name where the tools run",
                    "an AgentCore Runtime ARN, a runtime endpoint ARN, or <project ARN>/anthropic-self-hosted", DIFF),
    "vaults": ("vault_ids is refused; there is no vaults API", "AWS Secrets Manager and a tool that fetches short-lived "
               "tokens; for MCP tools, the AgentCore Gateway holds the credentials", COMPARED),
    "budget": ("budget is refused", "total span.model_request_end usage in your app and send user.interrupt at your "
               "limit; AWS Budgets for the account", COMPARED),
    "file-resource": ("file session resources are refused; there is no files API", "s3_object or s3_mount (AgentCore "
                      "Runtime), or a sandbox_path folder the tool runner already holds", RESOURCES),
    "github-resource": ("github_repository session resources are refused", "have the agent clone the repository with a "
                        "short-lived token fetched by a tool", RESOURCES),
    "file-block": ("a content block that names a file ID is refused", "base64 or plain-text document blocks (2 MiB body "
                   "limit), or s3_object resources", COMPARED),
    "outcome": ("user.define_outcome is refused, sent or in initial_events", "state the goal and how to judge it in a "
                "user.message, and check the result in your app", DIFF),
    "unknown-field": ("unknown fields are refused, where Anthropic's API may ignore them", "remove the field", DIFF),
}
APIS = ("Code that calls these routes needs changes too. Each answers 404 on Bedrock: /v1/environments, /v1/files, "
        "/v1/skills, /v1/vaults, /v1/deployments, /v1/webhooks and /v1/sessions/{id}/resources.")
AGENT_FIELDS = {"name", "model", "execution_identity", "role_arn", "system", "description", "tools", "mcp_servers",
                "skills", "multiagent", "metadata", "tags"}
SESSION_FIELDS = {"agent", "environment_id", "execution_identity", "role_arn", "working_directory", "title", "metadata",
                  "resources", "initial_events", "tags"}
PROFILE_ID = re.compile(r"^[a-z]+(-[a-z]+)?\.anthropic\.")


def check_agent(body, where=""):
    found = []
    model = body.get("model")
    model_id = model.get("id") if isinstance(model, dict) else model
    if model_id is not None and not PROFILE_ID.match(str(model_id)):
        found.append(("model-name", f"{where}model", model_id))
    if isinstance(model, dict):
        if "inference_geo" in model:
            found.append(("inference-geo", f"{where}model.inference_geo", model["inference_geo"]))
        if model.get("speed") not in (None, "standard"):
            found.append(("model-speed", f"{where}model.speed", model["speed"]))
    if not where and not ({"execution_identity", "role_arn"} & body.keys()):
        found.append(("execution-identity", "execution_identity", "(missing)"))
    if "allowed_role_arns" in body:
        found.append(("allowed-role-arns", "allowed_role_arns", body["allowed_role_arns"]))
    for i, tool in enumerate(body.get("tools") or []):
        kind = tool.get("type", "")
        if kind.startswith("agent_toolset"):
            found.append(("toolset-no-web", f"{where}tools[{i}]", kind))
        if kind.startswith("agent_toolset") or kind == "mcp_toolset":
            if not (tool.get("default_config") or {}).get("permission_policy"):
                found.append(("default-policy", f"{where}tools[{i}].default_config.permission_policy", "(not set)"))
        for j, cfg in enumerate(tool.get("configs") or []):
            if cfg.get("name") in ("web_fetch", "web_search"):
                found.append(("web-tools", f"{where}tools[{i}].configs[{j}]", cfg["name"]))
    for i, server in enumerate(body.get("mcp_servers") or []):
        if server.get("type") != "aws_agentcore_gateway":
            found.append(("url-mcp", f"{where}mcp_servers[{i}]", server.get("type")))
    for i, skill in enumerate(body.get("skills") or []):
        if skill.get("type") in ("anthropic", "custom"):
            found.append(("skills-api", f"{where}skills[{i}]", f"{skill['type']}:{skill.get('skill_id')}"))
    multi = body.get("multiagent")
    if isinstance(multi, dict) and multi.get("type") != "coordinator":
        found.append(("multiagent", f"{where}multiagent.type", multi.get("type")))
    if not where:
        found += [("unknown-field", key, "") for key in body.keys() - AGENT_FIELDS - {"allowed_role_arns"}]
    return found


def check_events(events, where):
    found = []
    for i, event in enumerate(events or []):
        if event.get("type") == "user.define_outcome":
            found.append(("outcome", f"{where}[{i}]", "user.define_outcome"))
        for j, block in enumerate(event.get("content") or []):
            if (block.get("source") or {}).get("type") == "file" or "file_id" in block:
                found.append(("file-block", f"{where}[{i}].content[{j}]", block.get("type")))
    return found


def check_session(body):
    found = []
    env = body.get("environment_id", "")
    if not str(env).startswith("arn:"):
        found.append(("environment", "environment_id", env or "(missing)"))
    if "vault_ids" in body:
        found.append(("vaults", "vault_ids", body["vault_ids"]))
    if "budget" in body:
        found.append(("budget", "budget", json.dumps(body["budget"])))
    for i, res in enumerate(body.get("resources") or []):
        if res.get("type") == "file":
            found.append(("file-resource", f"resources[{i}]", res.get("file_id")))
        if res.get("type") == "github_repository":
            found.append(("github-resource", f"resources[{i}]", res.get("url")))
    found += check_events(body.get("initial_events"), "initial_events")
    if isinstance(body.get("agent"), dict):
        found += check_agent(body["agent"], where="agent.")
    found += [("unknown-field", key, "") for key in body.keys() - SESSION_FIELDS - {"vault_ids", "budget"}]
    return found


def check(body):
    if "events" in body:
        return "events", check_events(body["events"], "events")
    if "environment_id" in body or "agent" in body:
        return "session", check_session(body)
    return "agent", check_agent(body)


def report(path, as_json):
    kind, found = check(json.load(open(path)))
    rows = [{"rule": rule, "field": field, "value": value, "on_bedrock": RULES[rule][0], "use_instead": RULES[rule][1],
             "docs": RULES[rule][2]} for rule, field, value in found]
    if as_json:
        print(json.dumps({"kind": kind, "findings": rows}, indent=1))
        return
    print(f"{path}: {kind} body, {len(rows)} findings\n")
    print("| Field | Value | On Bedrock | Use instead | Docs |\n|---|---|---|---|---|")
    for r in rows:
        print(f"| `{r['field']}` | `{r['value']}` | {r['on_bedrock']} | {r['use_instead']} | [{r['rule']}]({r['docs']}) |")
    print(f"\n{APIS}")


# --prove ---------------------------------------------------------------------------------------------------

def prove():
    from anthropic import AnthropicBedrock, APIStatusError, DefaultHttpxClient

    ids = []
    client = AnthropicBedrock(max_retries=0, http_client=DefaultHttpxClient(
        event_hooks={"response": [lambda r: ids.append(r.headers.get("x-amzn-requestid"))]}))
    opts = {"headers": {"anthropic-beta": "managed-agents-2026-04-01"}, "qualifiers": {"bedrock": "true"}}
    role = {"type": "aws_role", "role_arn": os.environ["SESSION_ROLE_ARN"]}
    stamp = time.strftime("%H%M%S")

    def agent_body(**extra):
        body = {"name": f"cma-examples-migrate-portcheck-{stamp}", "model": "us.anthropic.claude-sonnet-5-5",
                "execution_identity": role, "system": "Reply in English.",
                "tools": [{"type": "agent_toolset_20260401",
                           "default_config": {"permission_policy": {"type": "always_allow"}}}]}
        body.update(extra)
        return {k: v for k, v in body.items() if v is not None}

    def call(method, path, body=None, files=None):
        try:
            if method == "GET":
                out = client.get(path, cast_to=object, options=opts)
            elif files:  # multipart, as Anthropic's SDK uploads a file
                out = client.post(path, body={}, files=files, cast_to=object,
                                  options={**opts, "headers": {**opts["headers"], "Content-Type": "multipart/form-data"}})
            else:
                out = client.post(path, body=body, cast_to=object, options=opts)
            return 200, None, None, None, out, ids[-1]
        except APIStatusError as e:
            err = e.body.get("error", e.body) if isinstance(e.body, dict) else {"message": str(e.body)}
            code = (err.get("details") or {}).get("error_code") if isinstance(err, dict) else None
            return e.status_code, err.get("type"), code, err.get("message"), None, ids[-1] if ids else None

    rows = []

    def record(rule, method, path, body, expect, note="", files=None):
        """expect: (status, error type, details.error_code) as the guide documents them; None means not documented."""
        status, etype, code, message, out, rid = call(method, path, body, files)
        expect = expect if isinstance(expect, tuple) else (expect, None, None)
        documented = all(want is None or want == got for want, got in zip(expect, (status, etype, code)))
        row = {"rule": rule, "request": f"{method} {path}", "sent": body if not files else "(multipart file)",
               "status": status, "error_type": etype, "error_code": code, "message": message, "request_id": rid,
               "expected": expect, "as_documented": documented, "note": note}
        if status == 200 and isinstance(out, dict) and out.get("id"):
            row["created"] = out["id"]
            print(f"created {out['id']} at {time.strftime('%H:%M:%S')} ({rule})", flush=True)
            if out["id"].startswith("agent_"):
                row["stored_permission_policy"] = out["tools"][0].get("default_config", {}).get("permission_policy")
                call("POST", f"/v1/agents/{out['id']}/archive", {})
                print(f"archived {out['id']}", flush=True)
            elif out["id"].startswith("sesn_"):
                client.delete(f"/v1/sessions/{out['id']}", cast_to=object, options=opts)
                print(f"deleted {out['id']}", flush=True)
        rows.append(row)
        print(f"{rule:20} {status} {etype} {code} {(message or '')[:100]}", flush=True)
        return out

    # Agent bodies: each is valid for Bedrock except for the one field under test.
    UNSUPPORTED = "feature_unsupported_on_platform"
    record("model-name", "POST", "/v1/agents", agent_body(model="claude-sonnet-5-5"), 400)
    record("model-name", "POST", "/v1/agents", agent_body(model="anthropic.claude-sonnet-5-5"), 400, "no geography prefix")
    record("inference-geo", "POST", "/v1/agents",
           agent_body(model={"id": "us.anthropic.claude-sonnet-5-5", "inference_geo": "us"}), 400)
    record("model-speed", "POST", "/v1/agents", agent_body(model={"id": "us.anthropic.claude-sonnet-5-5", "speed": "fast"}), 400)
    record("execution-identity", "POST", "/v1/agents", agent_body(execution_identity=None), 400)
    record("allowed-role-arns", "POST", "/v1/agents", agent_body(allowed_role_arns=[role["role_arn"]]), 400)
    for enabled in (True, False):
        record("web-tools", "POST", "/v1/agents", agent_body(tools=[{
            "type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}},
            "configs": [{"name": "web_search", "enabled": enabled}]}]), (400, None, UNSUPPORTED), f"enabled {enabled}")
    record("url-mcp", "POST", "/v1/agents", agent_body(
        mcp_servers=[{"type": "url", "name": "docs", "url": "https://example.com/mcp"}],
        tools=[{"type": "mcp_toolset", "mcp_server_name": "docs",
                "default_config": {"permission_policy": {"type": "always_ask"}}}]), 400)
    record("skills-api", "POST", "/v1/agents", agent_body(skills=[{"type": "anthropic", "skill_id": "xlsx"}]), 400)
    record("skills-api", "POST", "/v1/agents", agent_body(skills=[{"type": "custom", "skill_id": "skill_01AbCdEfGhJkLmNoPqRsTuVw"}]), 400)
    record("unknown-field", "POST", "/v1/agents", agent_body(not_a_field=True), 400)
    record("default-policy", "POST", "/v1/agents", agent_body(tools=[{"type": "agent_toolset_20260401"}]), 200,
           "creates an agent (archived at once); stored_permission_policy is what Bedrock filled in")

    # Session bodies need a real agent, on the project's self-hosted ID (nothing starts until a message is sent).
    base_agent = client.post("/v1/agents", body=agent_body(), cast_to=object, options=opts)
    print(f"created {base_agent['id']} at {time.strftime('%H:%M:%S')} (session rows)", flush=True)
    self_hosted = base_agent["resource_arn"].rsplit("/", 2)[0] + "/anthropic-self-hosted"

    def session_body(**extra):
        return {"agent": base_agent["id"], "environment_id": self_hosted, "title": "cma-examples-migrate-portcheck", **extra}

    try:
        record("environment", "POST", "/v1/sessions", session_body(environment_id="env_011CZkZAtmR3yMPDzynEDxu7"), 400)
        record("vaults", "POST", "/v1/sessions", session_body(vault_ids=["vlt_011CZkZAtmR3yMPDzynEDxu7"]), 400)
        record("budget", "POST", "/v1/sessions",
               session_body(budget={"type": "limit", "max_list_cost": {"currency": "USD", "amount": "10"}}), 400)
        record("file-resource", "POST", "/v1/sessions", session_body(resources=[
            {"type": "file", "file_id": "file_011CZkZAtmR3yMPDzynEDxu7", "mount_path": "calc.py"}]), 400)
        record("github-resource", "POST", "/v1/sessions", session_body(resources=[
            {"type": "github_repository", "url": "https://github.com/octocat/Hello-World",
             "authorization_token": "placeholder-not-a-token", "mount_path": "/mnt/workspace/repo"}]), 400)
        record("file-block", "POST", "/v1/sessions", session_body(initial_events=[{"type": "user.message", "content": [
            {"type": "document", "source": {"type": "file", "file_id": "file_011CZkZAtmR3yMPDzynEDxu7"}}]}]), 400)
        record("outcome", "POST", "/v1/sessions", session_body(initial_events=[{
            "type": "user.define_outcome", "description": "A fixed calc.py",
            "rubric": {"type": "text", "content": "Every test in test_calc.py passes."}}]), (400, None, UNSUPPORTED))
        # Routes that Anthropic's API has and Bedrock doesn't.
        # The guide: "Files, skills, vaults, and deployments APIs ... answer 404 with not_found_error".
        for route in ("files", "skills", "vaults", "deployments"):
            record("route", "GET", f"/v1/{route}", None, (404, "not_found_error", None))
        record("route", "POST", "/v1/files", None, (404, "not_found_error", None), "multipart upload, as files.upload sends",
               files=[("file", ("calc.py", b"def add(a, b):\n    return a + b\n", "text/x-python"))])
        for route in ("environments", "webhooks"):
            record("route", "GET", f"/v1/{route}", None, 404)
        record("route", "POST", "/v1/environments",
               {"name": "cookbook-iterate-env", "config": {"type": "cloud", "networking": {"type": "limited"}}}, 404)
        # The session resources routes need a real session: one that never gets a message, deleted right after.
        session = client.post("/v1/sessions", body=session_body(), cast_to=object, options=opts)
        print(f"created {session['id']} at {time.strftime('%H:%M:%S')} (resources route)", flush=True)
        try:
            record("route", "GET", f"/v1/sessions/{session['id']}/resources", None, 404)
            record("route", "POST", f"/v1/sessions/{session['id']}/resources",
                   {"type": "file", "file_id": "file_011CZkZAtmR3yMPDzynEDxu7"}, 404)
        finally:
            client.delete(f"/v1/sessions/{session['id']}", cast_to=object, options=opts)
            print(f"deleted {session['id']}", flush=True)
    finally:
        client.post(f"/v1/agents/{base_agent['id']}/archive", body={}, cast_to=object, options=opts)
        print(f"archived {base_agent['id']}", flush=True)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("body", nargs="?", help="a JSON request body written for Anthropic's API")
    parser.add_argument("--json", action="store_true", help="print the findings as JSON")
    parser.add_argument("--prove", action="store_true", help="send each unported field to Bedrock and record the answer")
    parser.add_argument("--out", default="port_check_evidence.json", help="where --prove writes its evidence")
    args = parser.parse_args()
    if args.prove:
        import anthropic
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC, region {os.environ.get('AWS_REGION')}, "
              f"model us.anthropic.claude-sonnet-5-5 (agent bodies only, no model calls), anthropic {anthropic.__version__}",
              flush=True)
        rows = prove()
        json.dump(rows, open(args.out, "w"), indent=1)
        print("\n| Rule | Request | Status | Error type (details.error_code) | Message | As documented | x-amzn-requestid |"
              "\n|---|---|---|---|---|---|---|")
        for r in rows:
            msg = (r["message"] or (f"stored permission_policy: {json.dumps(r.get('stored_permission_policy'))}"
                                    if r.get("stored_permission_policy") else "")).replace("|", "\\|")
            etype = (r["error_type"] or "") + (f" ({r['error_code']})" if r["error_code"] else "")
            print(f"| {r['rule']}{' (' + r['note'] + ')' if r['note'] and r['status'] != 200 else ''} | "
                  f"`{r['request']}` | {r['status']} | {etype} | {msg[:160]} | {'yes' if r['as_documented'] else 'NO'} | "
                  f"{r['request_id']} |")
        unexpected = [r for r in rows if not r["as_documented"]]
        print(f"\n{len(rows)} calls, {len(unexpected)} not as documented. Evidence: {args.out}")
        sys.exit(1 if unexpected else 0)
    if not args.body:
        parser.error("give a JSON body, or --prove")
    report(args.body, args.json)


if __name__ == "__main__":
    main()
