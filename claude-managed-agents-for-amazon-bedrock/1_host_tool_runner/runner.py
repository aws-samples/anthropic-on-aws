"""Section 1's own helper: a CMA session whose tool runner runs on a host you own.

The Anthropic SDK client and the turn loop come from common/cma_helpers.py. This file adds what every sample in
the section shares: settings from the sample's sample.env, its stack's outputs, the caller role,
and the session on the sample's host. A session's environment says where its tool runner runs:

  AgentCore Runtime (1.1)      the environment is the runtime's ARN. CMA, as the session role, asks
                               the runtime for a container for the session; nothing here talks to it.
                               See session(runtime_arn=...).

  Your own compute (1.3-1.5)   the environment is <project ARN>/anthropic-self-hosted. Your code gets
                               the session's one-time activation and hands it to a tool runner it
                               starts; that runner dials out to CMA. See session(start=..., stop=...).

Either way, the tool runner dials out to CMA and listens on nothing you expose, and the session is
deleted when the sample is done.
"""
import contextlib
import os
import sys

import boto3
from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "common"))
from cma_helpers import attachment, bedrock_client, delete_session, log, stack_outputs  # noqa: E402

# The session's working directory. The tool runner's file tools work here, and the model is told so.
WORKDIR = "/mnt/workspace"


def load_settings(sample_dir):
    """Settings from the sample's sample.env, unless the environment already sets them."""
    with open(os.path.join(sample_dir, "sample.env")) as f:
        for line in f:
            key, _, value = line.split("#", 1)[0].partition("=")
            if key.strip() and value.strip():
                os.environ.setdefault(key.strip(), value.strip().strip('"'))


def outputs(stack_name):
    """The stack's outputs, such as CallerRoleArn and SessionRoleArn."""
    try:
        return stack_outputs(stack_name, os.environ["AWS_REGION"])
    except ClientError as e:
        sys.exit(f"could not read stack {stack_name}: {e}. Deploy infra/ first.")


def session_role(stack):
    """The role CMA assumes for the agent's sessions. Set it on the agent; its sessions inherit it."""
    return {"type": "aws_role", "role_arn": stack["SessionRoleArn"]}


def caller(stack):
    """An anthropic.AnthropicBedrock client and a boto3 session, both signed as the stack's caller role. Where a sample starts
    its own tool runners, the caller role also holds the rights to start and stop them, so your own
    profile needs only sts:AssumeRole on it. CMA takes role credentials only, so your profile can be
    an IAM user."""
    region = os.environ["AWS_REGION"]
    c = boto3.Session(region_name=region).client("sts").assume_role(
        RoleArn=stack["CallerRoleArn"], RoleSessionName="cma-host-tool-runner")["Credentials"]
    aws = boto3.Session(aws_access_key_id=c["AccessKeyId"], aws_secret_access_key=c["SecretAccessKey"],
                        aws_session_token=c["SessionToken"], region_name=region)
    log(f"calling CMA and AWS as {stack['CallerRoleArn']}")
    return bedrock_client(c, region), aws


@contextlib.contextmanager
def session(client, agent, runtime_arn=None, start=None, stop=None):
    """A session whose tool runner runs on your host. Yields (session ID, host handle).

    AgentCore Runtime: pass runtime_arn. The runtime's ARN is the session's environment; CMA, as the
    session role, asks the runtime for a container, so there is nothing to start. The handle is None.

    Your own compute: pass start and stop instead. The environment is
    <project ARN>/anthropic-self-hosted, and the session goes:
      1. get its one-time activation (POST /sessions/{id}/bedrock/attachment)
      2. start(session, activation): hand the activation to a tool runner on your host, which dials
         out to CMA. Returns a handle for that runner once it is connected

    Either way, on exit (even on an error or Ctrl-C) the session is deleted, which stops an
    AgentCore container; then stop(handle) runs, because a self-hosted runner doesn't exit by itself.
    """
    if runtime_arn:
        environment = runtime_arn
    else:
        project_arn = agent.resource_arn.rsplit("/", 2)[0]  # the agent's ARN without its last two segments
        environment = f"{project_arn}/anthropic-self-hosted"
    created = client.beta.sessions.create(agent=agent.id, environment_id=environment)
    sid, host = created.id, None
    log(f"created session {sid}")
    try:
        if start:
            # The activation holds the one-time attachment_token. It is never printed.
            host = start(created, attachment(client, sid, WORKDIR))
        yield sid, host
    finally:
        delete_session(client, sid)
        log(f"deleted session {sid}")
        if host is not None:
            stop(host)


def archive_agents(client, prefix):
    """Archive this sample's agents. Agents can't be deleted, only archived."""
    for agent in client.beta.agents.list(limit=100):  # the SDK fetches every page
        if agent.name.startswith(prefix) and not agent.archived_at:
            client.beta.agents.archive(agent.id)
            log(f"archived {agent.name}: {agent.id}")


def checks(results):
    """Print each check and return True when all passed."""
    for name, passed in results.items():
        print(f"  {'PASS' if passed else 'FAIL'}  {name}", flush=True)
    return all(results.values())
