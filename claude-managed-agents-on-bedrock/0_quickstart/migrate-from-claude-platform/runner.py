"""The self-hosted tool runner in Docker for one session, and the host side of its mounts (Bedrock only; the
cookbook has no counterpart).

Follows "Run the tool runner in a self-hosted environment" in the Amazon Bedrock user guide:
- ask the attachment route for the session's activation, and pass it on stdin, so the token never
  touches disk;
- sign the runner's connection with CmaSelfHostedToolRunnerRole, narrowed by a session policy to
  `bedrock:CreateAnthropicSessionConnection` on this one session;
- mount only the folders named in `mounts`, never your home directory or ~/.aws.

The agent can write anything into a read-write mount, including symlinks. So the host never writes into
that folder, and reads from it only through copy_output(), which refuses symlinks and anything that is
not a regular file directly in the folder. Audit files go to a folder the runner never mounts (save()).
"""
import json
import os
import stat
import subprocess
import threading
from pathlib import Path

import boto3

MAX_OUTPUT_BYTES = 1_000_000


def start_tool_runner(client, session, image, role_arn, mounts=(), wait_s=60):
    """Returns the container name once the runner logs that it is connected."""
    activation = client.with_options(max_retries=0).post(  # the SDK has no method for this route
        f"/v1/sessions/{session.id}/bedrock/attachment",
        body={"workspace_directory": "/mnt/workspace"},
        cast_to=object,
        options={"headers": {"anthropic-beta": "managed-agents-2026-04-01"}, "qualifiers": {"bedrock": "true"}},
    )
    scope = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Resource": session.resource_arn,
             "Action": "bedrock:CreateAnthropicSessionConnection"}]}
    creds = boto3.client("sts", region_name=client.aws_region).assume_role(
        RoleArn=role_arn, RoleSessionName="cma-examples-migrate-runner", Policy=json.dumps(scope))["Credentials"]
    # Only the three -e variables below reach the container; the rest of this env is for the docker CLI.
    env = {**os.environ, "AWS_ACCESS_KEY_ID": creds["AccessKeyId"], "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"],
           "AWS_SESSION_TOKEN": creds["SessionToken"]}
    name = f"cma-runner-{session.id[-12:].lower()}"
    volumes = [arg for host, target, mode in mounts for arg in ("-v", f"{host}:{target}:{mode}")]
    runner = subprocess.Popen(
        ["docker", "run", "-i", "--rm", "--name", name, *volumes,
         "-e", "AWS_ACCESS_KEY_ID", "-e", "AWS_SECRET_ACCESS_KEY", "-e", "AWS_SESSION_TOKEN",
         "-e", f"AWS_REGION={client.aws_region}",
         "--entrypoint", "/opt/cma/bin/cma-tool-runner", image, "self-hosted"],
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    runner.stdin.write(json.dumps(activation))
    runner.stdin.close()
    connected, log = threading.Event(), []

    def watch():
        for line in runner.stdout:
            log.append(line.rstrip())
            if "connected to the relay" in line:
                connected.set()
        connected.set()  # the runner exited

    threading.Thread(target=watch, daemon=True).start()
    if not connected.wait(wait_s) or runner.poll() is not None:
        stop_tool_runner(name)
        raise SystemExit("the tool runner did not connect. Its log:\n" + "\n".join(log[-5:]))
    return name


def stop_tool_runner(name):
    """Stops the container. Returns True when no container of that name is left running."""
    subprocess.run(["docker", "stop", name], capture_output=True)
    left = subprocess.run(["docker", "ps", "-q", "--filter", f"name=^{name}$"], capture_output=True, text=True)
    return left.returncode == 0 and not left.stdout.strip()


def save(folder, name, data):
    """Writes a new file in `folder`, which the runner must not mount. Never follows a symlink or overwrites."""
    path = Path(folder) / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data.encode() if isinstance(data, str) else data)
    return path


def copy_output(outputs, name, folder):
    """Copies a file the agent wrote into `outputs` (a read-write mount) to `folder`, and returns the copy's path.

    Refuses a name that leaves `outputs`, a symlink, anything but a regular file, and files over 1 MB.
    Run checks on the copy: the agent can still change the original."""
    outputs = Path(outputs).resolve()
    path = outputs / name
    if path.parent.resolve() != outputs or path.name != name:
        raise ValueError(f"{name}: not a file directly in {outputs.name}/")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # O_NONBLOCK: a FIFO must not hang us
    except FileNotFoundError:
        raise ValueError(f"{name}: the agent wrote no such file") from None
    except OSError as e:  # ELOOP: the name is a symlink
        raise ValueError(f"{name}: refused, it is a symlink or can't be opened ({e.strerror})") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f"{name}: refused, not a regular file")
    with os.fdopen(fd, "rb") as f:
        data = f.read(MAX_OUTPUT_BYTES + 1)
    if len(data) > MAX_OUTPUT_BYTES:
        raise ValueError(f"{name}: refused, larger than {MAX_OUTPUT_BYTES} bytes")
    return save(folder, name, data)
