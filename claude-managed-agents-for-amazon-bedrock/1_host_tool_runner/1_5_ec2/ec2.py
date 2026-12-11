#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.5 EC2: Claude's tools run on an EC2 instance launched for one session, in a private subnet with
no way in. The script passes when the tool output comes from that instance, and Claude's bash can't
reach the instance metadata service or the instance role's credentials.

    uv run ec2.py            # agent, session and instance; one turn; clean up
    uv run ec2.py cleanup    # terminate instances a killed run left behind, and archive the agents

The session's activation (with its attachment_token) goes into a Secrets Manager secret that only
this instance can read: the instance role may read a secret only when its CmaInstanceArn tag names
the instance asking. The boot script (user-data.sh) reads it once, and this script deletes the
secret as soon as the runner connects. It is never printed and never in the user data.
"""
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import runner  # noqa: E402  (section 1's helper, ../runner.py; also puts common/ on the path)
from cma_helpers import ensure_agent, log, run_turn, text_of  # noqa: E402

runner.load_settings(HERE)
AGENT_PREFIX = "cma-self-hosted-ec2"
PROBE = "ec2-probe-ok"
# cma-isolation-check is a short script the boot script installs. It asks the metadata service for a
# token and the local credentials endpoint for credentials, and prints only the HTTP codes. Claude runs
# it like any command, so it gets the same limits as every command Claude runs.
COMMAND = ("uname -m; echo \"uid=$(id -u) user=$(id -un)\"; pwd; hostname; "
           f"echo {PROBE} > probe.txt; cat probe.txt; cma-isolation-check; "
           "echo \"env_names=$(env | cut -d= -f1 | sort | tr '\\n' ' ')\"")

stack = runner.outputs(os.environ["STACK_NAME"])
client, aws = runner.caller(stack)
ec2, secrets = aws.client("ec2"), aws.client("secretsmanager")
ACCOUNT = aws.client("sts").get_caller_identity()["Account"]


def user_data(secret_id):
    """The boot script with this session's settings filled in. It names the secret; it holds no token."""
    with open(os.path.join(HERE, "user-data.sh")) as f:
        script = f.read()
    with open(os.path.join(HERE, "credentials.py")) as f:
        script = script.replace("__CREDENTIALS_PY__", f.read().rstrip("\n"))
    for key, value in {"__REGION__": os.environ["AWS_REGION"], "__SECRET_ID__": secret_id,
                       "__RUNNER_URL__": stack["RunnerUrl"],
                       "__MAX_MINUTES__": os.environ["INSTANCE_MAX_MINUTES"]}.items():
        script = script.replace(key, value)
    return script


def runner_status(secret):
    """The CmaRunner tag the boot script puts on the secret: 'connected ...' or 'failed ...'."""
    tags = secrets.describe_secret(SecretId=secret).get("Tags", [])
    return next((t["Value"] for t in tags if t["Key"] == "CmaRunner"), None)


def start(session, activation):
    """Put the activation in a secret, launch the instance, bind the secret to it, and wait until the
    boot script reports that the runner connected. Then delete the secret."""
    sid = session.id
    secret = secrets.create_secret(Name=f"{stack['SecretPrefix']}/{sid}", SecretString=json.dumps(activation),
                                   Description="One-time CMA tool runner activation; deleted once the runner connects")["ARN"]
    try:
        tags = [{"Key": "Name", "Value": f"{os.environ['STACK_NAME']}-runner"},
                {"Key": "CmaSample", "Value": os.environ["STACK_NAME"]}, {"Key": "CmaSession", "Value": sid}]
        instance = ec2.run_instances(
            LaunchTemplate={"LaunchTemplateId": stack["LaunchTemplateId"]}, SubnetId=stack["SubnetId"],
            MinCount=1, MaxCount=1, UserData=user_data(secret),
            TagSpecifications=[{"ResourceType": "instance", "Tags": tags}, {"ResourceType": "volume", "Tags": tags}],
        )["Instances"][0]["InstanceId"]
        # Only now can the secret name its reader. Booting takes longer than this call.
        secrets.tag_resource(SecretId=secret, Tags=[{"Key": "CmaInstanceArn", "Value":
                             f"arn:aws:ec2:{os.environ['AWS_REGION']}:{ACCOUNT}:instance/{instance}"}])
        log(f"launched {instance}; its boot script downloads the runner and reads the activation")
        deadline = time.time() + 420  # right after a deploy, new endpoints can take minutes to carry traffic
        while (status := runner_status(secret)) is None and time.time() < deadline:
            time.sleep(2)
    finally:
        secrets.delete_secret(SecretId=secret, ForceDeleteWithoutRecovery=True)
    if not (status or "").startswith("connected"):
        print(ec2.get_console_output(InstanceId=instance, Latest=True).get("Output", "")[-3000:])
        stop(instance)
        sys.exit(f"the tool runner did not connect: {status or 'no report from the boot script'}")
    log(f"tool runner {status}; deleted the activation secret")
    return instance


def stop(instance):
    """The tool runner doesn't exit when its session ends, so terminate the instance."""
    ec2.terminate_instances(InstanceIds=[instance])
    log(f"terminating {instance}")


def cleanup():
    reservations = ec2.describe_instances(Filters=[
        {"Name": "tag:CmaSample", "Values": [os.environ["STACK_NAME"]]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "shutting-down", "stopping", "stopped"]}])["Reservations"]
    instances = [i["InstanceId"] for r in reservations for i in r["Instances"]]
    for instance in instances:
        stop(instance)
    if instances:  # so that `cdk destroy` finds no network interface left in the subnet
        ec2.get_waiter("instance_terminated").wait(InstanceIds=instances)
        log(f"terminated {len(instances)} instance(s)")
    for s in secrets.list_secrets(Filters=[{"Key": "name", "Values": [stack["SecretPrefix"] + "/"]}])["SecretList"]:
        secrets.delete_secret(SecretId=s["ARN"], ForceDeleteWithoutRecovery=True)
        log(f"deleted secret {s['Name']}")
    runner.archive_agents(client, AGENT_PREFIX)


if sys.argv[1:] == ["cleanup"]:
    cleanup()
    sys.exit(0)

agent = ensure_agent(
    client, AGENT_PREFIX,
    model=os.environ["MODEL"],
    execution_identity=runner.session_role(stack),
    system="You test a tool environment. Run exactly the command you are given with bash, once, and report its output.",
    tools=[{"type": "agent_toolset_20260401", "default_config": {"permission_policy": {"type": "always_allow"}}}],
)
with runner.session(client, agent, start=start, stop=stop) as (sid, instance):
    hostname = ec2.describe_instances(InstanceIds=[instance])["Reservations"][0]["Instances"][0]["PrivateDnsName"]
    turn = run_turn(client, sid, f"Run this once with bash: {COMMAND}")

# The checks: the output came from this instance, bash can't reach the metadata service or the
# runner's credentials, and it never saw the activation.
output = "\n".join(text_of(e.content) for e in turn.events if e.type.endswith("tool_result"))
env_names = output.split("env_names=", 1)[1] if "env_names=" in output else None
ok = runner.checks({
    "the turn ended normally": turn.ok,
    "ran on arm64 as cma-runner, not root": "aarch64" in output and bool(re.search(r"uid=[1-9]\d* user=cma-runner\b", output)),
    "wrote and read back a file": PROBE in output,
    "the hostname is this instance's": hostname.split(".")[0] in output,
    "bash can't reach the metadata service": "imds=000 role=none" in output,
    "bash gets no credentials from the local endpoint": "local=403" in output,
    "no activation or credentials in bash's environment": env_names is not None
        and not re.search(r"CMA_ACTIVATION|AWS_CONTAINER_|AWS_ACCESS_KEY|AWS_SESSION", env_names),
})
log("PASS: the tool ran on this session's instance, isolated from its role" if ok else "FAIL: see the checks above")
sys.exit(0 if ok else 1)
