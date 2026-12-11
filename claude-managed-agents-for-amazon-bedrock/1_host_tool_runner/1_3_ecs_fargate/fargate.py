#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.35"]
# ///
"""1.3 ECS Fargate: Claude's tools run in a Fargate task that starts for one session, in private
subnets with no way in. The script passes when the tool output comes from that task.

    uv run fargate.py            # agent, session and task; one turn; clean up
    uv run fargate.py cleanup    # stop tasks a killed run left behind, and archive the agents

The session's activation (with its attachment_token) goes into a Secrets Manager secret that only
the task's execution role can read. ECS hands it to the container, and the script deletes the
secret as soon as the task runs. It is never printed.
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
AGENT_PREFIX = "cma-self-hosted-fargate"
PROBE = "fargate-probe-ok"
COMMAND = ("uname -m; id -u; pwd; hostname; echo \"meta=$ECS_CONTAINER_METADATA_URI_V4\"; "
           f"echo {PROBE} > probe.txt; cat probe.txt; "
           "echo \"env_names=$(env | cut -d= -f1 | sort | tr '\\n' ' ')\"")

stack = runner.outputs(os.environ["STACK_NAME"])
client, aws = runner.caller(stack)
ecs, secrets, logs = aws.client("ecs"), aws.client("secretsmanager"), aws.client("logs")
CLUSTER = stack["ClusterArn"]


def start(session, activation):
    """Put the activation in a secret, register this session's task definition, run the task, then
    delete the secret and wait for the tool runner to connect."""
    sid = session.id
    secret = secrets.create_secret(Name=f"{stack['SecretPrefix']}/{sid}", SecretString=json.dumps(activation),
                                   Description="One-time CMA tool runner activation; deleted once the task runs")["ARN"]
    try:
        task_def = ecs.register_task_definition(
            family=stack["TaskFamily"], networkMode="awsvpc", requiresCompatibilities=["FARGATE"],
            runtimePlatform={"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
            cpu=os.environ["TASK_CPU"], memory=os.environ["TASK_MEMORY"],
            taskRoleArn=stack["TaskRoleArn"], executionRoleArn=stack["ExecutionRoleArn"],
            containerDefinitions=[{
                "name": "runner", "image": stack["ImageUri"], "essential": True,  # no ports: nothing listens
                "secrets": [{"name": "CMA_ACTIVATION", "valueFrom": secret}],  # the image moves it to stdin
                "environment": [{"name": "AWS_REGION", "value": os.environ["AWS_REGION"]}],
                "logConfiguration": {"logDriver": "awslogs", "options": {
                    "awslogs-group": stack["LogGroup"], "awslogs-region": os.environ["AWS_REGION"],
                    "awslogs-stream-prefix": "runner"}},
            }])["taskDefinition"]["taskDefinitionArn"]
        task = ecs.run_task(cluster=CLUSTER, taskDefinition=task_def, launchType="FARGATE", startedBy=sid[-36:],
                            networkConfiguration={"awsvpcConfiguration": {
                                "subnets": stack["SubnetIds"].split(","),
                                "securityGroups": [stack["TaskSecurityGroupId"]], "assignPublicIp": "DISABLED"}},
                            )["tasks"][0]["taskArn"]
        log(f"started task {task.rsplit('/', 1)[-1]}; the first one in a new VPC takes 1 to 3 minutes")
        ecs.get_waiter("tasks_running").wait(cluster=CLUSTER, tasks=[task], WaiterConfig={"Delay": 5, "MaxAttempts": 60})
    finally:
        # ECS read the secret when it started the container; nothing needs it any more.
        secrets.delete_secret(SecretId=secret, ForceDeleteWithoutRecovery=True)
    log("task running; deleted the activation secret")
    wait_connected(task)
    return {"task": task, "task_def": task_def}


def wait_connected(task, timeout=120):
    """Start no turn until the runner logs that it is connected."""
    stream = f"runner/runner/{task.rsplit('/', 1)[-1]}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            events = logs.get_log_events(logGroupName=stack["LogGroup"], logStreamName=stream)["events"]
        except logs.exceptions.ResourceNotFoundException:
            events = []
        if any("connected to the relay" in e["message"] for e in events):
            log("tool runner connected (outbound only)")
            return
        time.sleep(3)
    sys.exit(f"the tool runner did not connect in {timeout}s; see log group {stack['LogGroup']}")


def stop(host):
    """The tool runner doesn't exit when its session ends, so stop the task."""
    ecs.stop_task(cluster=CLUSTER, task=host["task"], reason="CMA session ended")
    ecs.deregister_task_definition(taskDefinition=host["task_def"])
    ecs.delete_task_definitions(taskDefinitions=[host["task_def"]])
    log(f"stopped task {host['task'].rsplit('/', 1)[-1]} and deleted its task definition")


def cleanup():
    for task in ecs.list_tasks(cluster=CLUSTER, family=stack["TaskFamily"])["taskArns"]:
        ecs.stop_task(cluster=CLUSTER, task=task, reason="cleanup")
        log(f"stopped task {task.rsplit('/', 1)[-1]}")
    for status in ("ACTIVE", "INACTIVE"):
        for td in ecs.list_task_definitions(familyPrefix=stack["TaskFamily"], status=status)["taskDefinitionArns"]:
            if status == "ACTIVE":
                ecs.deregister_task_definition(taskDefinition=td)
            ecs.delete_task_definitions(taskDefinitions=[td])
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
with runner.session(client, agent, start=start, stop=stop) as (sid, host):
    turn = run_turn(client, sid, f"Run this once with bash: {COMMAND}")

# The checks: the output came from this task, and bash never saw the activation.
output = "\n".join(text_of(e.content) for e in turn.events if e.type.endswith("tool_result"))
env_names = output.split("env_names=", 1)[1] if "env_names=" in output else None
ok = runner.checks({
    "the turn ended normally": turn.ok,
    "ran on arm64 as uid 65534": "aarch64" in output and re.search(r"\b65534\b", output) is not None,
    "wrote and read back a file": PROBE in output,
    "ECS metadata names this task": f"/v4/{host['task'].rsplit('/', 1)[-1]}-" in output,
    "the activation is not in bash's environment": env_names is not None and "CMA_ACTIVATION" not in env_names,
})
log("PASS: the tool ran in this session's Fargate task" if ok else "FAIL: see the checks above")
sys.exit(0 if ok else 1)
