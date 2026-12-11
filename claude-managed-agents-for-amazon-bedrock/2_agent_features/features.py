"""Section 2's own helper: settings, the stacks' outputs, the caller role, and a session that cleans
up after itself.

The Anthropic SDK client and the turn loop come from common/cma_helpers.py. This file adds only what
every sample in section 2 needs on top of it.
"""
import contextlib
import os
import sys

import boto3
from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "common"))
from cma_helpers import bedrock_client, delete_session, log, stack_outputs  # noqa: E402

# Settings from sample.env, unless the environment already sets them.
with open(os.path.join(HERE, "sample.env")) as f:
    for line in f:
        key, _, value = line.split("#", 1)[0].partition("=")
        if key.strip() and value.strip():
            os.environ.setdefault(key.strip(), value.strip())

REGION, MODEL = os.environ["AWS_REGION"], os.environ["MODEL"]
# Every agent the samples make starts with this, so cleanup.py can find them.
AGENT_PREFIX = "cma-features-"
# A tool runner with the built-in tools, which run without asking.
TOOLSET = {"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}


def outputs(stack_name=None):
    """A stack's outputs, read with your own profile. The main stack's by default: RuntimeArn,
    ControlRuntimeArn, SessionRoleArn, CallerRoleArn, TicketBucket, ..."""
    stack_name = stack_name or os.environ["MAIN_STACK"]
    try:
        return stack_outputs(stack_name, REGION)
    except ClientError as e:
        sys.exit(f"could not read stack {stack_name}: {e}. Deploy it first (see the section README).")


def session_role(stack):
    """The role CMA assumes for the agent's sessions. Set it on the agent; its sessions inherit it."""
    return {"type": "aws_role", "role_arn": stack["SessionRoleArn"]}


def _caller_credentials(stack):
    """Temporary credentials for the main stack's caller role, assumed with your own profile."""
    return boto3.Session(region_name=REGION).client("sts").assume_role(
        RoleArn=stack["CallerRoleArn"], RoleSessionName="cma-agent-features")["Credentials"]


def cma_client(stack):
    """An anthropic.AnthropicBedrock client, signed as the main stack's caller role. CMA takes role
    credentials only, so this also works when your profile is an IAM user."""
    log(f"calling CMA as {stack['CallerRoleArn']}")
    return bedrock_client(_caller_credentials(stack), REGION)


def aws_session(stack):
    """A boto3 session for the same caller role, for the samples' other AWS calls (S3, SSM, ...)."""
    c = _caller_credentials(stack)
    return boto3.Session(aws_access_key_id=c["AccessKeyId"], aws_secret_access_key=c["SecretAccessKey"],
                         aws_session_token=c["SessionToken"], region_name=REGION)


@contextlib.contextmanager
def session(client, agent, environment_id, **create):
    """A session on the runtime whose ARN is environment_id. Deletes the session on exit, which
    stops its container. create takes sessions.create's other arguments: title, resources, metadata."""
    # client.beta.sessions.create: the session inherits the agent's execution_identity.
    sid = client.beta.sessions.create(agent=agent.id, environment_id=environment_id, **create).id
    log(f"created session {sid}")
    try:
        yield sid
    finally:
        delete_session(client, sid)
        log(f"deleted session {sid}")


def tool_results(turn):
    """The turn's tool results: built-in tools' and memory tools' alike, whatever their event type."""
    return [e for e in turn.events if e.type.endswith("tool_result")]
