# Run the tool runner yourself, in Docker

Use this when the user wants the built-in tools on their own machine instead of an AgentCore Runtime. The
model's commands run as the container's user, with whatever the container can reach, so mount nothing you
wouldn't hand to the model, and pass only a connect-only role's credentials.

## What you need

- Docker, and the tool runner image built from the bundle the CMA user guide links to (section "Run it in a
  container", "Build the image"). The guide's tag is `cma-tool-runner-local`.
- `SELF_HOSTED_ROLE_ARN`: the setup stack's `SelfHostedRoleArn` output (deployed with `CreateSelfHostedRole=true`).
  Your profile must be allowed `sts:AssumeRole` on it.
- `bedrock:CreateAnthropicSessionAttachment` on the session, for the caller.

## Steps

1. Find the project ARN: the agent's `resource_arn` without its last two segments
   (`agent.resource_arn.rsplit("/", 2)[0]`).
2. Create the session with `environment_id=f"{project_arn}/anthropic-self-hosted"`.
3. Ask for the activation. It holds a one-time `attachment_token` (`cmat_...`), so keep it in memory and never
   write it where the model's commands can read it.

   ```python
   activation = once.post(f"/v1/sessions/{session.id}/bedrock/attachment",
                          body={"workspace_directory": "/mnt/workspace"}, cast_to=object,
                          options={"headers": {"anthropic-beta": "managed-agents-2026-04-01"},
                                   "qualifiers": {"bedrock": "true"}})
   ```
   Always pass `workspace_directory: /mnt/workspace`. Without it the tools start in `/workspace` while the model
   is told `/mnt/workspace`.
4. Assume the connect-only role with a session policy for this one session:

   ```python
   scope = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Resource": session.resource_arn,
            "Action": "bedrock:CreateAnthropicSessionConnection"}]}
   creds = boto3.client("sts").assume_role(RoleArn=os.environ["SELF_HOSTED_ROLE_ARN"],
       RoleSessionName="cma-runner", Policy=json.dumps(scope))["Credentials"]
   ```
5. Start the container with only those credentials, and pass the activation on stdin. Add the `-v` line only
   if the agent's skills live in a host folder, and mount it under `/mnt/workspace`, where `read` can reach it:

   ```bash
   docker run -i --rm --name cma-runner-<suffix> \
     -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_REGION=<region> \
     -v <host skills folder>:/mnt/workspace/skills:ro \
     --entrypoint /opt/cma/bin/cma-tool-runner cma-tool-runner-local self-hosted
   ```
   From Python, use `subprocess.Popen([...], stdin=PIPE, stdout=PIPE, stderr=STDOUT, text=True, env=...)`, write
   `json.dumps(activation)` to stdin and close it. Set the three credential variables in `env`, not on the command
   line.
6. Wait for the log line `connected to the relay` (seconds, usually) before you send the first message. If it
   doesn't come within 60 seconds, stop the container and report its last log lines.
7. Run the session as on AgentCore. Stop the container (`docker stop cma-runner-<suffix>`) in your `finally:`.

## Rules

- One runner per session, and one runner per activation. A second runner on the same activation can take over
  mid-call; a new activation makes the old runner stop.
- Never mount `~/.aws`, your home folder, or the Docker socket. Never start the runner with your own profile or
  your shell's environment: the model's commands can read them. Mount skill folders read-only.
- The assumed role's credentials last one hour. Keep sessions shorter, or get a new activation and start a new
  runner.
- A replacement runner reruns a command that was in flight when the old one died, and the history shows one clean
  result. Make commands safe to run twice.
- On an EC2 host, require IMDSv2 with a hop limit of 1, so containers can't take the instance role.
- S3 folders and files (`s3_mount`, `s3_object`) need an AgentCore Runtime; self-hosted sessions refuse them.
- The runner's log goes to the container's output, not to CloudWatch.
