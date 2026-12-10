"""What apply.py, release_demo.py, inventory.py and cleanup.py share: the client, request IDs, the creation ledger.

Environment:
    AWS_PROFILE, AWS_REGION    a role with the CMA caller permissions (README, "What you need")
    CMA_LEDGER=<file>          the creation ledger (default: created.jsonl in this folder)
    CMA_TRACE=<file>           optional: append "time method path status request-id" for every call

The creation ledger is one JSON object per line, appended the moment a resource is created:
    {"type": "agent" | "session" | "memory_store", "id": "...", "name": "...", "project": "default",
     "created_at": "2026-12-07T05:04:06Z", "by": "apply.py"}
cleanup.py --apply acts only on IDs in a ledger. Keep the file: without it, cleanup can only report.
"""
import json
import os
import re
import sys
import time

import anthropic
from anthropic import AnthropicBedrock

REGION = os.environ.get("AWS_REGION", "us-east-1")
BETA = "managed-agents-2026-04-01"
_last_request_id = {"value": None}


def _on_response(response):
    _last_request_id["value"] = response.headers.get("x-amzn-requestid")
    if os.environ.get("CMA_TRACE"):
        r = response.request
        with open(os.environ["CMA_TRACE"], "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {r.method} {r.url.path} {response.status_code} "
                    f"{_last_request_id['value']}\n")


def client(project=None):
    """A client for one Amazon Bedrock project ("default" when project is None)."""
    headers = {"anthropic-workspace-id": project} if project else None
    # Bedrock sends its request ID as x-amzn-requestid, which the SDK's _request_id fields don't read.
    http = anthropic.DefaultHttpxClient(event_hooks={"response": [_on_response]})
    return AnthropicBedrock(aws_region=REGION, default_headers=headers, http_client=http)


def header(model=None):
    """The first line of every capture: UTC time, Region, model, SDK version."""
    print(f"# {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}, Region {REGION}, "
          f"model {model or 'n/a'}, anthropic {anthropic.__version__}", flush=True)


def redact(text):
    """Replaces 12-digit AWS account IDs with 111122223333, for files that may be committed to a public repo."""
    return re.sub(r"\b\d{12}\b", "111122223333", text)


def no_retries(c):
    """Creates, updates and sends are not idempotent: a retry can make a second agent or send twice."""
    return c.with_options(max_retries=0)


def request_id():
    """The x-amzn-requestid of the last response."""
    return _last_request_id["value"]


LEDGER = os.environ.get("CMA_LEDGER") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "created.jsonl")


def project_of(resource_arn):
    """'default' or the project ID, from an ARN such as arn:aws:bedrock:<region>:<account>:project/default/anthropic-agent/agent_..."""
    return resource_arn.split(":project/", 1)[1].split("/", 1)[0]


def record_created(kind, resource, name, **extra):
    """Appends one line to the creation ledger. Call it right after the create returns."""
    entry = {"type": kind, "id": resource.id, "name": name, "project": project_of(resource.resource_arn),
             "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "by": os.path.basename(sys.argv[0]),
             **extra}
    with open(LEDGER, "a") as f:
        f.write(json.dumps(entry) + "\n")


def bedrock_get(c, path):
    """GET a Bedrock-only route that the SDK has no method for, such as /v1/bedrock/encryption_configuration."""
    return c.get(path, cast_to=object,
                 options={"headers": {"anthropic-beta": BETA}, "qualifiers": {"bedrock": "true"}})
