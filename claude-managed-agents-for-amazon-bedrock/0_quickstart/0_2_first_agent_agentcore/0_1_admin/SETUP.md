# SETUP.md: set up a first Claude Managed Agent on Amazon Bedrock (for account admins)

This one file is the whole setup: deploy, chat, cleanup, and troubleshooting. It is for someone with **admin rights** in the AWS account (you can create IAM roles). A coding agent (Claude Code or similar) follows it for you when you say **"Follow SETUP.md."** You can also run the commands yourself, in order.

When it's done, you have an agent you can talk to in your terminal. Its tools (bash, file read and write) run in a container in **your** AWS account, on Amazon Bedrock AgentCore Runtime.

Public preview: the service is available in 14 AWS Regions, each with its own endpoint, `https://bedrock.<region>.amazonaws.com/anthropic/v1` (see the [supported Regions and endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html#claude-managed-agents-bedrock-endpoints)). This quickstart defaults to US West (Oregon) `us-west-2`, where it was tested. The API can change before general availability.

## How it works

You do every step yourself. Step 1 deploys `infra/cma-quickstart-iam.yaml`, which creates four IAM roles and lets your own identity assume two of them. You still go through those roles, even as admin, for two reasons: the Claude Managed Agents API only accepts requests signed by a role (an IAM user or root gets `403`), and each command then runs with only the rights it needs.

| Role | Used by | Can do |
|---|---|---|
| `CmaAccountAdmin` | You, during setup | Create one ECR repository and one AgentCore Runtime; call each Anthropic model once to enable it. No IAM writes, except the one service-linked role AgentCore creates on its first runtime in an account. |
| `CmaAppCaller` | You, every day | Call the Claude Managed Agents API and pass the session role. No IAM, ECR, or AgentCore rights. |
| `ClaudeManagedAgentsPreviewInferenceServiceRole` | The service, per session | Call Anthropic models and start your runtime. No data access. |
| `CmaToolRunnerRuntimeRole` | AgentCore, for the tool container | Pull the image, write its log, and connect the tool runner to sessions in this account. Denied other runtimes and `iam:PassRole`. |

## What you need

- An AWS account in a Region where the service is available. The quickstart defaults to `us-west-2`.
- An AWS CLI profile with admin rights in that account: an IAM user, or a role such as an SSO admin role. Not the root user.
- macOS or Linux (on Windows, use WSL 2), with AWS CLI 2.31.9 or later and Python 3.9 or later.
- One container tool: **Docker Desktop, Podman, or Finch**. Any of them works; the image is copy-only, so it builds on Intel and Apple silicon alike. Step 3 tells you if yours isn't running, and offers to install Podman (free) if you have none.

---

## Instructions for the coding agent

### Rules

1. **Explain every step, briefly.** Before each step, tell the user in one or two plain sentences what it does and why (each step below has a **Say** line to start from). After it, say in one sentence what happened. No walls of text.
2. **Work from this folder.** Run every command from the folder that holds this file.
3. **Ask before each write to AWS.** Steps 1, 4, 5 and 6 create resources. Say what it creates and wait for the user's yes. Every other step only reads, or writes locally.
4. **Never print, echo, or ask for credentials.** The scripts get credentials from AWS CLI profiles. Don't read `~/.aws/credentials` or `~/.aws/cli/cache`. ARNs and account IDs are fine to show.
5. **Region is `us-west-2`.** Don't change it.
6. **Don't retry a failed create blindly.** Creates aren't idempotent. Every script checks for an existing resource first, so rerunning a script is safe. Rerunning a raw `aws ... create-*` command is not.
7. **On an error, stop.** Quote the error line, find it under Troubleshooting at the end of this file, and tell the user what it means and how to fix it. Don't change IAM yourself beyond deploying the quickstart stack in step 1.
8. **Don't edit the scripts or the template** to get past an error, unless the user asks.
9. If `AWS_PROFILE` is set in the environment, mention it: the scripts use the profiles in `quickstart.env`, not `AWS_PROFILE`.

### Step 0: plan and settings (local)

**Say:** "I'll set up Claude Managed Agents in your AWS account in seven short steps: create the IAM roles, make two CLI profiles, check your tools, then build one container image, create one runtime and one agent, and test it. I'll ask before anything is created in AWS, and two commands remove it all at the end."

Then check `quickstart.env`:
- If `SOURCE_PROFILE` is still `default`, ask which AWS CLI profile has admin rights in the account (`aws configure list-profiles` lists them) and set it.
- Keep `NAME_SUFFIX` empty, unless this account already has quickstart roles (for example from an earlier quickstart) or the user says the names exist. Then set a short suffix such as `Qs2`. It renames the stack, the four roles, the runtime, the repository and the agent. Also set `ADMIN_PROFILE=cma-admin-<suffix>` and `APP_PROFILE=cma-app-<suffix>` (for example `cma-admin-qs2`), so the two setups don't share profiles.
- **If `NAME_SUFFIX` or any name is set, use the configured names in place of the defaults in every Say line and command below:** stack `cma-quickstart-iam<suffix>`, roles such as `CmaAccountAdmin<suffix>`, runtime `cma_tool_runner_<suffix>`, repository `cma-tool-runner-<suffix>` (lowercase), agent `cma-quickstart-agent<suffix>`, and the `ADMIN_PROFILE`/`APP_PROFILE` values in place of `cma-admin`/`cma-app`.
- Leave `MODEL` as it is unless the user asks.

### Step 1: deploy the IAM roles (writes to AWS)

**Say, and ask:** "First I'll create the four IAM roles this needs, as a CloudFormation stack named `cma-quickstart-iam` in `us-west-2`, and let your own identity use two of them. It grants no rights on your data and takes about a minute. Go ahead?"

```bash
scripts/01_deploy_stack.sh
```

It reads your identity, deploys the stack trusting that identity, and checks that you can assume `CmaAccountAdmin` and `CmaAppCaller` (it retries for up to a minute while new roles become usable). Every line should say OK. Rerunning it is safe: an unchanged stack is left as it is.

### Step 2: Python environment and CLI profiles (local only)

**Say:** "Now I'll set up a small Python environment for the chat client, and add two AWS CLI profiles, one per role, so each command runs with only the rights it needs."

```bash
python3 -m venv .venv && .venv/bin/pip install -q --disable-pip-version-check -r scripts/requirements.txt
scripts/02_profiles.sh
```

This adds the `cma-admin` and `cma-app` profiles to `~/.aws/config`. Each assumes one of the stack's roles from your admin profile and refreshes on its own.

### Step 3: preflight (read-only, plus one model call)

**Say:** "Next, a quick check of your tools and your account: the container tool, both roles, that a Claude model answers, and that the account can call Claude Managed Agents."

```bash
scripts/03_preflight.sh
```

Every line should say OK. If one says FAIL, stop and explain it (rule 7). The container tool line needs care:
- `container tool installed but not running: ...`: the line lists what's installed and how to start each. Ask which one the user wants. For Podman or Finch, offer to start it ("Podman is installed but its VM is stopped. Shall I start it?") and on yes run `podman machine start` (or `finch vm start`); if the machine doesn't exist, it's `podman machine init` first. For Docker, ask the user to open Docker Desktop and wait until it's running. Then rerun step 3.
- `no container tool found` (common on a new laptop): offer to install Podman, which is free. Ask: "No container tool is installed. Shall I install Podman? It downloads a small Linux VM, a few hundred MB." On yes:
  - macOS with Homebrew (`command -v brew` finds it): `brew install podman && podman machine init && podman machine start`
  - Linux: `sudo apt-get install -y podman` or `sudo dnf install -y podman` (no machine step on Linux)
  - macOS without Homebrew: don't install a package manager. Point the user to the Podman installer at https://podman.io (or Docker Desktop) and wait until they say it's installed.

  Then rerun step 3. If the user prefers Docker Desktop or Finch, they install it themselves; then rerun step 3. Never install software without the user's yes.
- If more than one is installed, the first running one of docker, podman, finch is used. `CONTAINER_TOOL` in `quickstart.env` forces one.

Other common ones:
- `cannot assume the role behind 'cma-admin'`: rerun step 1.
- `uses a stale cached session`: access is fine; the AWS CLI is reusing a session from an older copy of the role. Ask the user to run `rm ~/.aws/cli/cache/*.json` in their own terminal (it only holds cached sessions; the CLI assumes the roles again), then rerun step 3. Don't open or read that folder yourself (rule 4).
- `the model did not answer` about a use case form: the user submits the Anthropic use case form once in the Amazon Bedrock console.
- `404`: the agent API wasn't found. Check that `AWS_REGION` is `us-west-2`.

### Step 4: build and push the tool runner image (writes to AWS)

**Say, and ask:** "Now I'll package the tool runner, the small program that runs the agent's commands, into a container image, and upload it to your account. This creates an ECR repository named `cma-tool-runner` and pushes an image of about 55 MB to it. Go ahead?"

```bash
scripts/04_build_image.sh
```

It builds a Linux ARM64 image from `bundle/` with the container tool from step 3 and pushes it as `cma-admin`.

### Step 5: create the AgentCore Runtime (writes to AWS)

**Say, and ask:** "Next I'll register that image as an AgentCore Runtime, the place in your account where the agent's commands run. This creates a runtime named `cma_tool_runner`. It costs nothing while idle; each session starts a container that stops 15 minutes after its last use. Go ahead?"

```bash
scripts/05_runtime.sh
```

It waits until the runtime is READY (usually under a minute, at most about 5) and saves its ARN in `.state.json`.

### Step 6: create the agent and test it (writes to AWS)

**Say, and ask:** "Last, I'll create the agent itself and ask it one test question, so we see it run a command in your runtime. This creates an agent named `cma-quickstart-agent` with bash and file tools, using the model in `quickstart.env`. Go ahead?"

```bash
scripts/06_agent_and_test.sh
```

The first answer can take up to a minute or two while the session's container starts; often it's a few seconds. Success looks like: the agent runs the command, and the tool output (the lines marked `|`) shows `aarch64`, user id `65534`, and `/mnt/workspace`. The script deletes the test session when it's done.

### Step 7: hand over

Tell the user setup is done, and show them how to chat:

```bash
.venv/bin/python scripts/cma.py chat
```

Explain briefly:
- Each `chat` opens a new session (a new, empty workspace) and deletes it when they quit (empty line or Ctrl-D).
- The agent runs bash and file tools in a container in their account, as `CmaToolRunnerRuntimeRole`, which has no access to their data. To let it reach S3 or other AWS data, add permissions to that role and give the agent a client: it can `pip install --user boto3` in a session, since the image has no AWS CLI.
- Model calls show up in their CloudTrail as `InvokeModelWithResponseStream` under the session role.
- Cleanup is two commands, below.

Don't start a chat session on the user's behalf beyond the smoke test.

---

## Cleaning up

Ask first; this deletes what steps 4 to 6 created: sessions, the agent (archived; agents can't be deleted), the runtime and its log group, and the image repository. It takes about 5 minutes, mostly waiting for the runtime to be deleted.

```bash
scripts/cleanup.sh
```

Then delete the IAM stack, last, with your admin profile. `cleanup.sh` prints this command with your stack name and profile filled in; with a `NAME_SUFFIX`, the stack name ends with it:

```bash
aws cloudformation delete-stack --stack-name cma-quickstart-iam --region us-west-2 --profile <your admin profile>
```

The `cma-admin` and `cma-app` profiles stay in `~/.aws/config`; they stop working once the stack is gone. If you set up again later with the same names, step 3 may report a stale cached session (see Troubleshooting).

## What's in the folder

```
SETUP.md               this file: setup, cleanup, troubleshooting
quickstart.env         your settings
infra/                 the IAM stack step 1 deploys
scripts/               one script per step (01 to 06), cleanup.sh, and cma.py (the API client and chat)
bundle/                the tool runner binary (Linux ARM64) and its Dockerfile
```

## Troubleshooting

| What you see | Where | Usual cause | Fix |
|---|---|---|---|
| `Parameter TrustedPrincipalArn failed to satisfy constraint` | Step 1 (admin) | The trusted principal is still `REPLACE_WITH_ROLE_ARN`, or isn't a full user or role ARN. Nothing was created. | Fill in the full ARN and rerun |
| `... is in ROLLBACK_COMPLETE state and can not be updated` | Step 1 (admin) | An earlier deploy of this stack failed and rolled back. | Delete the stack (`aws cloudformation delete-stack --stack-name <name>`), wait until it's gone, then rerun |
| `... is too old for step 5; install AWS CLI 2.31.9 or later` | Step 3 | Step 5 uses `--lifecycle-configuration`, which older AWS CLIs don't have. | Update the AWS CLI, then rerun step 3 |
| `Cannot connect to the Docker daemon` in step 4, after step 3 passed | Step 4 | `DOCKER_HOST` is set to a daemon that isn't running. | Unset or fix `DOCKER_HOST` (`docker context ls` shows the daemons), rerun step 4. A remote TCP context with TLS also needs `DOCKER_TLS_VERIFY=1` and `DOCKER_CERT_PATH` exported |
| `runtime ... already exists but runs as ...` | Step 5 | A runtime with this name belongs to another setup, often an earlier quickstart. The script stops rather than use it. | Set `NAME_SUFFIX` to new names in `quickstart.env` and start again from step 1 |
| Everyone with your SSO permission set can use the quickstart roles, or step 1 stops passing after the permission set changed | Any | The stack trusts the permission set's role, which all its users share. Re-provisioning the permission set replaces that role, and the trust no longer matches. | Redeploy the stack to trust the new role. If the roles shouldn't be shared, trust a role only you use |
| `profile '...' has no working credentials` | Step 1 or 2 | `SOURCE_PROFILE` in `quickstart.env` is wrong, or its SSO session expired. | Fix the profile, or `aws sso login --profile ...` |
| `signed in as the account root user` | Step 1 | Root can't be trusted by the stack or call the agent API. | Use an IAM user or admin role |
| `can't read the full ARN of your role` | Step 1 | The profile can't call `iam:GetRole`, so it isn't an admin profile. | Use a profile with IAM admin rights |
| `the stack did not deploy` with `AccessDenied` or `not authorized to perform: iam:CreateRole` | Step 1 | The profile can't create IAM roles. | Use a profile with IAM admin rights |
| `the stack did not deploy` with `AWS::EarlyValidation::ResourceExistenceCheck` | Step 1 | Roles with these names already exist in the account (from another deployment). It can leave an empty stack in `REVIEW_IN_PROGRESS`. | Delete that empty stack, set `NAME_SUFFIX` in `quickstart.env` (it renames the runtime and repository too), rerun step 1 |
| `can't assume ... a minute after the deploy` | Step 1 | Unusual; IAM is slow to propagate, or an SCP blocks `sts:AssumeRole`. | Wait a minute and rerun step 1; check SCPs |
| `uses a stale cached session` / `InvalidClientTokenId` on `cma-admin` or `cma-app`, while step 1 passes | Step 3 | The roles were recreated with the same names (cleanup, then a redeploy) and the AWS CLI still holds a cached session for the old ones. | `rm ~/.aws/cli/cache/*.json` (it clears every cached CLI session, so MFA profiles ask for a code again), or wait up to an hour |
| `cannot assume the role behind 'cma-admin'` / `AccessDenied ... sts:AssumeRole` | Step 3 | The stack trusts a different identity than `SOURCE_PROFILE`. | Rerun step 1 with the right `SOURCE_PROFILE` |
| `container tool installed but not running` | Step 3 | Docker Desktop isn't open, or the Podman/Finch VM is stopped (common after a restart). | Docker Desktop, `podman machine start`, or `finch vm start` |
| `no container tool found` | Step 3 | No Docker, Podman, or Finch on this machine (common on a new laptop). | Step 3 offers to install Podman: `brew install podman`, `podman machine init`, `podman machine start`. Or install Docker Desktop or Finch. |
| `the model did not answer`, mentioning a use case | Step 3 | Anthropic models need a one-time use case form per account. | Submit it in the Amazon Bedrock console |
| `404` from the agent API | Step 3 | The Region is wrong. | Set `AWS_REGION=us-west-2` |
| `403` from the agent API | Step 3 or 6 | The request was signed by an IAM user or root instead of a role (use the `cma-app` profile), or the `CmaAppCaller` policy is missing. A policy change can take a few minutes to reach existing credentials. | Use `cma-app`; rerun step 1 |
| `create-agent-runtime` refused with `iam:CreateServiceLinkedRole` or `AWSServiceRoleForBedrockAgentCoreRuntimeIdentity` | Step 5 | The first AgentCore Runtime in an account creates this service-linked role. Stacks deployed before this quickstart version don't let `CmaAccountAdmin` do that. Redeploy the IAM stack with the current template, or create the role once: `aws iam create-service-linked-role --aws-service-name runtime-identity.bedrock-agentcore.amazonaws.com`. Then rerun step 5. | You, once |
| `create-agent-runtime: ValidationException: Role validation failed` | Step 5 | `RUNTIME_NAME` doesn't match the `RuntimeName` the stack was deployed with, or the role is brand new. | Wait a minute and rerun; keep names in step with the stack |
| `ConflictException ... name already exists` | Step 5 | A runtime with that name exists, perhaps in `DELETE_FAILED`. | Rerun cleanup, or change `RUNTIME_NAME` and rerun step 1 |
| `400 the role could not be assumed` on session create | Step 6 | The session role's trust doesn't allow the service, the role is missing the tag `ManagedAgentsExecutionRole=enabled` (or the older `CMAExecutionRole=enabled`), or an organization policy (RCP/SCP) blocks the service principal `bedrock.amazonaws.com`. | Check RCPs/SCPs |
| `400 'this agent does not allow its sessions to use this role'` | Step 6 | The agent was created with a different `NAME_SUFFIX`. | Keep `NAME_SUFFIX` consistent |
| First event: `400 ... not authorized to invoke the AgentCore Runtime` | Step 6 | The runtime's name doesn't match the stack's `RuntimeName`, so the session role can't invoke it. | Keep names in step with the stack |
| `504` on the first message | Step 6 | The container was still starting. The script keeps reading; the turn usually completes. | Don't resend |
| `model_request_failed_error` on every turn | Step 6 | The model isn't enabled (step 3), or a Region SCP blocks cross-Region inference in US Regions. | Enable the model; check SCPs |
| `No sandbox was available to run this tool` after ~2 minutes | Step 6 | The image isn't the tool runner, or it can't connect out. | Read the log group `/aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT` |
| A command in a session gets `AccessDenied`, or `command not found` for `aws`, `git`, or `curl` | Chat | By design: the runtime role has no data access, and the image has only bash, coreutils, Python 3 and pip. | Add permissions to `CmaToolRunnerRuntimeRole` if the agent should have them |

### Good to know

- **Creates aren't idempotent.** Two identical `POST /agents` make two agents. The scripts look before they create; when an answer is lost, list before you resend.
- **Agents can only be archived**, not deleted. Sessions can be deleted.
- **Built-in `web_fetch` and `web_search` aren't offered to the model in this preview.** For web search, add an AgentCore Gateway with the managed web search connector.
- **The workspace is `/mnt/workspace`.** Commands start there, and the file tools take absolute or relative paths. `$HOME` is `/workspace`, a different empty folder, so `cd ~` leaves the workspace. (A self-hosted tool runner works differently; there, use relative paths.)
- **A session's container runs for at most 8 hours** (the runtime's default maximum lifetime), and stops after 15 idle minutes.
- **The tool container is small on purpose.** It has bash, coreutils, Python 3 and pip, runs as a non-root user, and has no AWS CLI, git, or curl. `pip install --user <package>` works in a session, because the runtime has internet access. For other tools, build your own image.
- **The model can read the runtime role's credentials** through bash. Grant that role only what the agent's commands should be able to do.
