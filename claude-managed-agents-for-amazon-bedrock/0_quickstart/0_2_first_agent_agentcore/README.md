# 0.2 Quickstart: your first Claude Managed Agent on Amazon Bedrock

Two folders, one goal: a working Claude Managed Agents for Amazon Bedrock agent you can talk to in your terminal. Its tools (bash, file read and write) run in a container in **your** AWS account, on Amazon Bedrock AgentCore Runtime.

> **Public preview.** The service is available in 14 AWS Regions, each with its own endpoint, `https://bedrock.<region>.amazonaws.com/anthropic/v1`: see the [supported Regions and endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html#claude-managed-agents-bedrock-endpoints). The quickstart defaults to US West (Oregon) `us-west-2`, where it was tested. The API can change before general availability.

## What this quickstart is about

You'll set up the IAM roles, build a small tool runner image, create an AgentCore Runtime and an agent, then chat with the agent from your terminal. At the end, Claude runs bash and file tools in a container in your account and you can see the results.

## Why start here

- **It proves your account is ready.** Roles and model access are checked before you build anything bigger.
- **Nothing to run yourself.** AgentCore Runtime starts and stops the tool runner container for you, one per session.
- **Every other folder builds on it.** Later samples reuse its session role and tool runner binary.

## How it works

![Quickstart architecture: your terminal calls Claude Managed Agents for Amazon Bedrock, which starts a tool runner container on AgentCore Runtime in your account](architecture.png)

| # | What happens |
|---|---|
| 1 | The IAM stack `cma-quickstart-iam` creates the four roles (see the roles table below). |
| 2 | You build the tool runner image and push it to ECR, as `CmaAccountAdmin`. |
| 3 | The AgentCore Runtime is created and pulls the image. |
| 4 | Your terminal (`scripts/cma.py`, signed as `CmaAppCaller`) creates the agent and a session, and sends messages. |
| 5 | Claude Managed Agents for Amazon Bedrock, acting as the session role, starts a tool runner container for the session. |
| 6 | The tool runner dials **out** to the Claude Managed Agents for Amazon Bedrock tool runner relay. Nothing connects in. |
| 7 | When Claude calls a tool, the agent loop sends it through the relay. The container runs it (bash, files) and sends the result back. |

## Before you start

- An AWS account in a Region where the service is available. The quickstart defaults to `us-west-2`.
- An AWS CLI profile: admin rights for `0_1_admin/`, or the right to assume the two caller roles for `0_2_user/`. Not the root user.
- macOS or Linux (on Windows, use WSL 2), AWS CLI 2.31.9 or later, Python 3.9 or later.
- A container tool: Docker Desktop, Podman or Finch. The image is copy-only, so it builds on Intel and Apple silicon alike.

## Which folder do I need?

Both folders build exactly the same thing in your AWS account. The only difference is **who creates the IAM roles**, which takes admin rights:

| Folder | For | IAM roles (step 1) | Everything else (steps 2 to 7) |
|---|---|---|---|
| [`0_1_admin/`](0_1_admin/) | Someone who can create IAM roles | You deploy them yourself | You |
| [`0_2_user/`](0_2_user/) | A builder who can't create IAM roles | You ask your IAM admin to deploy them, once. Step 1 writes the request for you | You |

In both folders you deploy the ECR repository, tool runner image, AgentCore Runtime and agent yourself, through the roles the IAM stack creates. Your own profile never needs more than the right to assume those roles.

Not sure? If you can create IAM roles, use `0_1_admin/`. If you can't, use `0_2_user/`.

## Get started

Each folder has one `SETUP.md` that covers setup, chat, cleanup and troubleshooting. Open the folder in a coding agent (Claude Code or similar) and say **"Follow SETUP.md."** You can also run the commands yourself, in order.

```bash
git clone https://github.com/aws-samples/anthropic-on-aws.git
cd anthropic-on-aws/claude-managed-agents-for-amazon-bedrock
./common/get_tool_runner.sh                  # downloads the tool runner from the Amazon Bedrock user guide
cd 0_quickstart/0_2_first_agent_agentcore/0_1_admin    # or 0_2_user
```

## The steps

| Step | What happens | Touches AWS? |
|---|---|---|
| 0 | Plan and settings in `quickstart.env` | No |
| 1 | **0_1_admin:** deploy the IAM stack (`cma-quickstart-iam`, four roles). **0_2_user:** check whether the stack is in place and you can use it. If it isn't, print the request to send your IAM admin, with the deploy command filled in, then rerun once they've deployed it | **0_1_admin:** writes. **0_2_user:** reads (your admin does the write) |
| 2 | Python environment and AWS CLI profiles for the two roles | No (local only) |
| 3 | Preflight check, plus one model call | Read-only, plus one model call |
| 4 | Build the tool runner image and push it to ECR | Writes |
| 5 | Create the AgentCore Runtime | Writes |
| 6 | Create the agent and test it | Writes |
| 7 | Hand over: how to chat with your agent day to day | No |

Cleanup mirrors this. `scripts/cleanup.sh` removes what steps 4 to 6 created, and whoever deployed the IAM stack deletes it last.

The IAM stack (`infra/cma-quickstart-iam.yaml`) creates four least-privilege roles:

| Role | Used by | Can do |
|---|---|---|
| `CmaAccountAdmin` | You, during setup | Create one ECR repository and one AgentCore Runtime, and enable each Anthropic model with one call. No IAM writes, apart from the one service-linked role AgentCore creates for the first runtime in an account |
| `CmaAppCaller` | You, every day | Call the Claude Managed Agents API and pass the session role. No IAM, ECR or AgentCore rights |
| `ClaudeManagedAgentsPreviewInferenceServiceRole` | The service, per session | Call Anthropic models and start your runtime. No data access |
| `CmaToolRunnerRuntimeRole` | AgentCore, for the tool container | Pull the image, write its log and connect the tool runner to sessions in this account. Denied other runtimes and `iam:PassRole` |

Even admins go through these roles. The Claude Managed Agents for Amazon Bedrock API only accepts requests signed by a role: an IAM user or root gets `403`.

## What's inside each folder

```
SETUP.md                 the whole guide (follow it, or have a coding agent follow it)
quickstart.env           settings every script reads; edit before you start
infra/                   cma-quickstart-iam.yaml, the CloudFormation template for the four roles
scripts/                 01-06 step scripts, cleanup.sh, cma.py (chat client), lib.sh
bundle/tool-runner/      Dockerfile for the small tool container
```

The tool runner binary isn't in this folder. Download it once with `./common/get_tool_runner.sh` from the repository root; step 4 reads it from `common/tool_runner/bin/`.

The two folders differ in step 1 (`01_deploy_stack.sh` vs `01_access.sh`), in small admin-vs-user tweaks to `03_preflight.sh` and `cleanup.sh`, and in the wording of `SETUP.md` and `quickstart.env`. The IAM template, tool runner, chat client and steps 2, 4, 5 and 6 are identical.

The tool container is small on purpose. It has bash, coreutils, Python 3 and pip, runs as a non-root user, and has no AWS CLI, git or curl. `pip install --user <package>` works inside a session, because the runtime has internet access.

## Good to know

- **Running a second quickstart in the same account?** Set `NAME_SUFFIX` (for example `Qs2`) in `quickstart.env` *before* step 1, and give the profiles new names too.
- **First AgentCore Runtime in an account:** step 5 creates a service-linked role. Stacks from older quickstart versions don't allow that. Redeploy the IAM stack with this version's template.
- **Changed Nov 2026.** The preview renamed its IAM actions (for example the tool runner now needs `bedrock:CreateAnthropicSessionConnection`), agents name their session role in `execution_identity`, and `MODEL` must be an inference profile ID such as `us.anthropic.claude-sonnet-5-5`. With a v2.1 or older quickstart, rerun step 1 with this template and set `MODEL` in `quickstart.env`.
- **Cleaning up:** `scripts/cleanup.sh`, then delete the `cma-quickstart-iam` stack. See "Cleaning up" in `SETUP.md`.

## Tool runner

The tool runner comes from the zip that the Amazon Bedrock service team publishes. `./common/get_tool_runner.sh` downloads it and checks each binary against the `BUILD-INFO` in the zip.
