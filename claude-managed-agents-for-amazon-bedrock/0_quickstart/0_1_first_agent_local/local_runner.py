"""This section's helper: a CMA session whose tool runner is a container on this laptop.

The Anthropic SDK client and the turn loop come from common/cma_helpers.py. This file adds only what this
section needs on top: settings from sample.env, the roles from infra/, and the local tool runner.
"""
import contextlib
import json
import os
import platform
import subprocess
import sys
import threading
import time

import boto3
from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "common"))
from cma_helpers import attachment, bedrock_client, delete_session, log, stack_outputs  # noqa: E402

# Settings from sample.env, unless the environment already sets them.
with open(os.path.join(HERE, "sample.env")) as f:
    for line in f:
        key, _, value = line.split("#", 1)[0].partition("=")
        if key.strip() and value.strip():
            os.environ.setdefault(key.strip(), value.strip())

REGION, MODEL = os.environ["AWS_REGION"], os.environ["MODEL"]
try:
    ROLES = stack_outputs(os.environ["STACK_NAME"], REGION)  # CallerRoleArn, SessionRoleArn, ToolRunnerRoleArn
except ClientError as e:
    sys.exit(f"could not read stack {os.environ['STACK_NAME']}: {e}. Deploy infra/ first (README, Step 1).")
# The role CMA assumes to call Claude. Set it on the agent; its sessions inherit it.
SESSION_ROLE = {"type": "aws_role", "role_arn": ROLES["SessionRoleArn"]}


def assume(role_arn, name, policy=None):
    """Temporary credentials for one of the stack's roles, assumed with your own profile."""
    args = {"RoleArn": role_arn, "RoleSessionName": name, **({"Policy": json.dumps(policy)} if policy else {})}
    return boto3.Session(region_name=REGION).client("sts").assume_role(**args)["Credentials"]


def cma_client():
    """An anthropic.AnthropicBedrock client, signed as the caller role. CMA takes role credentials only,
    so this also works when your profile is an IAM user."""
    log(f"calling CMA as {ROLES['CallerRoleArn']}")
    return bedrock_client(assume(ROLES["CallerRoleArn"], "cma-first-agent"), REGION)


# ---------- the tool runner: a container on this machine that dials out to CMA ----------

ARCH = "arm64" if platform.machine() in ("arm64", "aarch64") else "x86_64"  # native on both, no emulation
DOCKER_PLATFORM = {"arm64": "linux/arm64", "x86_64": "linux/amd64"}[ARCH]
WORKDIR = "/mnt/workspace"  # the session's default working_directory, so the model is told the same folder


def start_runner(session, activation, mounts=None):
    """Run `cma-tool-runner self-hosted` in a container, and return once it is connected.

    mounts maps host folders to read-only paths in the container, such as a skills folder.
    """
    sid, tool = session.id, os.environ["CONTAINER_TOOL"]
    binary = os.path.join(HERE, os.environ["RUNNER_BIN_DIR"], f"cma-tool-runner-linux-{ARCH}")
    workspace, log_file = os.path.join(HERE, "workspace", sid), os.path.join(HERE, "logs", f"{sid}.log")
    os.makedirs(workspace, exist_ok=True)
    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    # The model's bash can read the runner's credentials. So they are the tool runner role's, which
    # may only connect a runner, narrowed here to this one session.
    only_this_session = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Action": "bedrock:CreateAnthropicSessionConnection", "Resource": session.resource_arn}]}
    c = assume(ROLES["ToolRunnerRoleArn"], sid, only_this_session)
    creds = {"AWS_ACCESS_KEY_ID": c["AccessKeyId"], "AWS_SECRET_ACCESS_KEY": c["SecretAccessKey"],
             "AWS_SESSION_TOKEN": c["SessionToken"]}

    extra = [a for host, path in (mounts or {}).items() for a in ("-v", f"{os.path.abspath(host)}:{path}:ro")]
    cmd = [tool, "run", "--rm", "-i", "--name", f"cma-{sid}", "--platform", DOCKER_PLATFORM,
           "--user", f"{os.getuid()}:{os.getgid()}",  # files in workspace/ stay yours
           "-v", f"{binary}:/opt/cma/cma-tool-runner:ro",
           "-v", f"{workspace}:{WORKDIR}", "-w", WORKDIR, "-e", f"HOME={WORKDIR}",
           *[a for name in creds for a in ("-e", name)],  # by name only, so they never show in a process list
           "-e", f"AWS_REGION={REGION}", *extra,
           os.environ["RUNNER_IMAGE"], "/opt/cma/cma-tool-runner", "self-hosted"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env={**os.environ, **creds})
    # Tools may read only the workspace and the activation's capability_directories. A self-hosted
    # activation lists none, so add the folders this container mounts, such as the skills folder.
    activation["workspace"]["capability_directories"] += list((mounts or {}).values())
    proc.stdin.write(json.dumps(activation).encode())  # holds the one-time attachment_token; never printed
    proc.stdin.close()

    connected = threading.Event()

    def copy_log():
        with open(log_file, "a") as f:
            for line in proc.stdout:
                f.write(line.decode(errors="replace"))
                f.flush()
                if b"connected to the relay" in line:
                    connected.set()

    threading.Thread(target=copy_log, daemon=True).start()
    deadline = time.time() + 180  # the first run pulls the container image
    while not connected.wait(1):
        if proc.poll() is not None or time.time() > deadline:
            raise RuntimeError(f"the tool runner did not connect; see logs/{sid}.log")
    log(f"tool runner connected (container cma-{sid}, log in logs/{sid}.log)")


@contextlib.contextmanager
def local_session(client, agent, mounts=None):
    """A session whose tools run in a container here. Deletes the session and stops the container on exit."""
    project_arn = agent.resource_arn.rsplit("/", 2)[0]  # the agent's ARN without its last two segments
    # The self-hosted environment: CMA runs the agent loop, and sends tool calls to a runner you start.
    session = client.beta.sessions.create(agent=agent.id, environment_id=f"{project_arn}/anthropic-self-hosted")
    sid = session.id
    log(f"created session {sid}")
    try:
        start_runner(session, attachment(client, sid, WORKDIR), mounts)
        yield sid
    finally:
        delete_session(client, sid)
        subprocess.run([os.environ["CONTAINER_TOOL"], "rm", "-f", f"cma-{sid}"], capture_output=True)
        log(f"deleted session {sid} and stopped its tool runner; its files stay in workspace/{sid}/")
