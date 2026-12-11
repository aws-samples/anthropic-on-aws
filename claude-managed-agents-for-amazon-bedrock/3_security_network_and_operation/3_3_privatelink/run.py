#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["boto3>=1.35"]
# ///
"""3.3 PrivateLink: invoke the function in the private VPC and check what it found.

    uv run run.py            # the test
    uv run run.py cleanup    # archive the hello agents a killed run left

Needs the CDK stack (infra/) deployed. Settings come from sample.env. This script makes no CMA call
itself: the function calls CMA from inside the VPC, through the endpoint, as its own role.
"""
import ipaddress
import json
import os
import sys
import time

import boto3
from botocore.config import Config

HERE = os.path.dirname(os.path.abspath(__file__))


def load_settings():
    """sample.env, under anything already set in the shell."""
    with open(os.path.join(HERE, "sample.env")) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                key, value = (part.strip() for part in line.split("=", 1))
                if value and not os.environ.get(key):
                    os.environ[key] = value


load_settings()
aws = boto3.Session(profile_name=os.environ.get("AWS_PROFILE") or None, region_name=os.environ["AWS_REGION"])
stack = {o["OutputKey"]: o["OutputValue"] for o in aws.client("cloudformation").describe_stacks(
    StackName=os.environ["STACK_NAME"])["Stacks"][0]["Outputs"]}
# One invoke runs the whole flow; never retry it, or it would run a second session.
lam = aws.client("lambda", config=Config(read_timeout=200, retries={"max_attempts": 0}))


def invoke(payload):
    resp = lam.invoke(FunctionName=stack["FunctionName"], Payload=json.dumps(payload).encode())
    out = json.loads(resp["Payload"].read() or b"{}")
    if resp.get("FunctionError"):
        sys.exit(f"FAIL: the function raised: {json.dumps(out)[:500]}")
    return out


def checks(out, cidr):
    """(name, passed, detail) for each check, from the function's result."""
    ips = out.get("cma_ips") or []
    net = ipaddress.ip_network(cidr)
    egress = out.get("egress") or {}
    return [
        ("CMA host resolves to the endpoint", bool(ips) and all(ipaddress.ip_address(ip) in net for ip in ips),
         f"{out.get('dns_seconds')} s, {out.get('cma_host')} -> {', '.join(ips) or 'nothing'}"),
        ("hello flow through the endpoint", bool(out.get("reply")) and "error" not in out,
         out.get("error") or f"{out.get('turn_seconds')} s, bash: {'; '.join(out.get('bash') or []) or 'none'}"),
        ("session deleted, agent archived", bool(out.get("session_deleted") and out.get("agent_archived")),
         f"{out.get('cleanup_seconds')} s, {out.get('session_id')}, {out.get('agent_id')}"),
        ("no internet egress", egress.get("connected") is False,
         f"{egress.get('seconds')} s, {egress.get('host')} ({egress.get('ip', '?')}): {egress.get('reason', 'CONNECTED')}"),
    ]


if sys.argv[1:] == ["cleanup"]:
    archived = invoke({"action": "cleanup"})["archived"]
    print(f"archived {len(archived)} agent(s){': ' + ', '.join(archived) if archived else ''}")
    sys.exit(0)

started = time.time()
print(f"* invoking {stack['FunctionName']}; it runs the whole flow inside the VPC (about 20 s)")
out = invoke({})
print(f"* the function returned in {time.time() - started:.1f} s\n")
results = checks(out, stack["VpcCidr"])
for i, (name, passed, detail) in enumerate(results, 1):
    print(f"[{i}/{len(results)}] {'PASS' if passed else 'FAIL'} {name}: {detail}")
if out.get("reply"):
    if out.get("bash_output"):
        print("\n[bash] " + "\n       ".join(out["bash_output"].splitlines()[:5]))
    print(f"\nclaude> {out['reply']}\n")
if not all(passed for _, passed, _ in results):
    sys.exit("FAIL")
print("PASS: CMA answered through the VPC endpoint, and the function has no internet path.")
