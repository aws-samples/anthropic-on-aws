# 1. Host the tool runner

> **Public preview.** The service is available in 14 AWS Regions: see the [supported Regions and endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html#claude-managed-agents-bedrock-endpoints). The samples default to US West (Oregon) `us-west-2`, where they were tested; set `AWS_REGION` to use another. The API can change before general availability.

The tool runner is the process that runs Claude's built-in tools (bash, file read and write) for a Claude Managed Agents for Amazon Bedrock session. This section runs it on AWS compute you own: your own Amazon Bedrock AgentCore Runtime, or a Lambda MicroVM, ECS, EKS or EC2. Custom tools still run in your own code, and gateway tools run behind the gateway (see [1.1.1](#built-in-tools-in-the-container-gateway-tools-outside-it-111)).

## How it works

Wherever it is hosted, the tool runner **dials out** to Claude Managed Agents for Amazon Bedrock and listens on nothing. Claude's tool calls reach the tool runners through it, routed by session.

| | AgentCore Runtime (1.1) | Your own compute (1.2 to 1.5) |
|---|---|---|
| The session's environment | The runtime's ARN | `<project ARN>/anthropic-self-hosted` |
| Who starts the tool runner | Claude Managed Agents for Amazon Bedrock starts the session automatically once it calls `bedrock-agentcore:InvokeAgentRuntime` | You need to have the code to start the runner container. |
| Who stops it | Deleting the session stops its container | Your code, after deleting the session: the tool runner doesn't exit when its session ends |

[runner.py](runner.py) holds what the samples share: settings from `sample.env`, the stack's outputs, the caller role, and `session()`, which opens either kind of session. Pass `runtime_arn` for AgentCore, or `start` and `stop` for your own compute. The client and the turn loop come from [common/cma_helpers.py](../common/cma_helpers.py), built on the [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python): `anthropic.AnthropicBedrock` sends `client.beta.agents` and `client.beta.sessions` calls to `https://bedrock.<region>.amazonaws.com/anthropic` and signs them with SigV4 as the caller role. The one Bedrock-only route, `POST /sessions/{id}/bedrock/attachment`, has no SDK method, so [`attachment()`](../common/cma_helpers.py#L66) calls it with the client's `post()`.

Each stack creates the roles its sample needs:

| Role | Who uses it | What it may do |
|---|---|---|
| Caller role | The sample's script signs every Claude Managed Agents for Amazon Bedrock call as it. Your profile only needs `sts:AssumeRole` on it | Create agents and sessions; pass the session role; start and stop that sample's runners (1.2 to 1.5). Denied `CreateAnthropicSessionConnection`, so it can never receive tool calls |
| Session role | Claude Managed Agents for Amazon Bedrock assumes it for the agent's sessions, set on the agent as `execution_identity` | Call Claude; start the session's container (1.1); call the gateway (1.1.1) |
| Runner role | The tool runner's host | Connect to the session (`bedrock:CreateAnthropicSessionConnection`), pull its image, write its logs. Claude's bash can read these credentials, so they may do little else |

## Pick a host

| | [1.1 AgentCore Runtime](#11-agentcore-runtime) | [1.2 Lambda MicroVM](#12-lambda-microvm) | [1.3 ECS (Fargate)](#13-ecs-fargate) | [1.4 EKS](#14-eks) | [1.5 EC2](#15-ec2) |
|---|---|---|---|---|---|
| One per session | Runtime Session | MicroVM | Fargate task | Pod | Instance |
| Good fit when | You want a managed container per session and nothing to start or stop yourself | You want strong per-session isolation and nothing to manage | You already run on ECS | You already run on Kubernetes | You need a custom OS, instance type (GPUs) or long-lived state |
| You manage | The image | The image | VPC, cluster, task definition | VPC, cluster, pod launcher | VPC, instance boot script |
| Network | `PUBLIC` network mode (this sample) or `VPC` mode; inbound only through IAM-signed `InvokeAgentRuntime` | `NO_INGRESS` network connector | Private subnets and VPC endpoints | Private subnets, VPC endpoints, private-only Kubernetes API | Private subnet and VPC endpoints |


## Prerequisites

| Software | Install (macOS) |
|---|---|
| AWS CLI v2 | `brew install awscli` |
| Node.js 18 or later | `brew install node` |
| Tool runner binaries | Run `./common/get_tool_runner.sh` once from the repository root. It downloads them into `common/tool_runner/bin/`. |
| [uv](https://docs.astral.sh/uv/) | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| Docker, Finch or Podman, running | `brew install --cask docker` |
| CDK bootstrap, once per account and Region | `npx cdk bootstrap aws://<account>/us-west-2` |

You also need AWS credentials for an account in a Region where the service is available (`us-west-2` by default), in your default profile or `AWS_PROFILE` (check with `aws sts get-caller-identity`). Your profile deploys `infra/` and then only assumes the stack's caller role, so it can be an IAM user. The CDK CLI reads only your shell's `AWS_PROFILE`, not `sample.env`.

The tool runner images are Linux arm64. Building one with a `RUN` step on an x86-64 machine needs arm64 emulation in Docker (Docker Desktop has it; on Linux, install QEMU with `docker run --privileged --rm tonistiigi/binfmt --install arm64`).

## 1.1 AgentCore Runtime

![Architecture: your terminal creates an agent, Claude Managed Agents for Amazon Bedrock sends the tool call to the container hosted in Bedrock AgentCore.](../images/architecture_agentcore.png)

**When to use it.** You want each session in its own container, with no servers, cluster or VPC to run, and nothing to start or stop yourself.

- **Claude Managed Agents for Amazon Bedrock starts the container.** The session's environment is the runtime's ARN. As the session role, it invokes the runtime, and AgentCore starts one container for the session. There is no activation for your code to hand over.
- **Nothing can connect in.** AgentCore invokes the runtime only for callers with IAM rights on it, which here is the session role. The tool runner dials out to Claude Managed Agents for Amazon Bedrock.
- **Deleting the session stops the container.** AgentCore also stops it after 15 minutes without a tool call.

| Code | What you learn |
|---|---|
| [infra/](1_1_agentcore_runtime/infra/) | One CDK stack per sample: the image, the AgentCore Runtime, and the roles around it |
| [1.1.1 Default runner, with a gateway](1_1_agentcore_runtime/1_1_1_default_runner_with_gateway/) | Own the runtime: the stock tool runner image, its roles, and bash plus file tools in one session. Plus one tool that isn't in the container: a Lambda function behind an AgentCore Gateway |
| [1.1.2 Custom runner image](1_1_agentcore_runtime/1_1_2_custom_image/) | Add your own packages and files to the tool runner image |

### Built-in tools in the container, gateway tools outside it (1.1.1)

1.1.1's stack also deploys an AgentCore Gateway with inbound auth `AWS_IAM`, and a Lambda function, [check_inventory](1_1_agentcore_runtime/1_1_1_default_runner_with_gateway/function/index.py), as its target. The agent names the gateway as an MCP server (`aws_agentcore_gateway`):

- Claude's `bash`, `read` and `write` calls run in the container, as `user.tool_result` events.
- Claude's `inventory___check_inventory` call doesn't. Claude Managed Agents for Amazon Bedrock calls the gateway itself, signed with SigV4 as the session role, and the gateway invokes the function as its own role. The result comes back as an `agent.mcp_tool_result` event.
- The gateway must use `AWS_IAM`, because Claude Managed Agents for Amazon Bedrock can't send a JWT. The session role may invoke this gateway only, and the caller role needs `bedrock:CreateAnthropicAgent` on the gateway's ARN to create an agent that names it. The function has no URL; only the gateway role may invoke it.

### Default vs custom tool runner image

The [custom image](1_1_agentcore_runtime/1_1_2_custom_image/image/Dockerfile) is the [default image](1_1_agentcore_runtime/1_1_1_default_runner_with_gateway/image/Dockerfile) plus one block, [lines 13 to 22](1_1_agentcore_runtime/1_1_2_custom_image/image/Dockerfile#L13-L22):

```dockerfile
RUN apt-get update \
 && apt-get install -y --no-install-recommends jq \
 && rm -rf /var/lib/apt/lists/*
# A small company CLI and the data it reads
COPY --chmod=755 order-lookup /opt/acme/bin/order-lookup
COPY orders.json /opt/acme/data/orders.json
ENV PATH=/opt/acme/bin:$PATH
```

To customize the image, **install as root, run as 65534.** The Dockerfile installs as `root` and ends as the unprivileged user 65534, which the tools run as. Keep the last block (`ENV`, `USER`, `WORKDIR`, `ENTRYPOINT`) as it is, or the tool runner won't start. The images have a `RUN` step, so building them on an x86-64 machine needs arm64 emulation in Docker.

### Get started

```bash
cd 1_host_tool_runner/1_1_agentcore_runtime                  
(cd infra && npm install && npx cdk deploy CmaAgentCoreDefaultRunner)      
(cd infra && npx cdk deploy CmaAgentCoreCustomImage)        
uv run 1_1_1_default_runner_with_gateway/default_runner.py    
uv run 1_1_2_custom_image/custom_image.py
uv run cleanup.py                                           
(cd infra && npx cdk destroy CmaAgentCoreDefaultRunner CmaAgentCoreCustomImage)
```

## 1.2 Lambda MicroVM

![Architecture: cdk deploy builds the tool runner image in ECR and a MicroVM image from it; run.py creates a session, starts a NO_INGRESS MicroVM with the activation in its run hook, and the tool runner dials out to Claude Managed Agents for Amazon Bedrock](../images/architecture-self-hosted-lambda-microvm.png)

**When to use it.** You want every session isolated in its own VM, with no servers, cluster or VPC to run.

- **One VM per session.** Each session gets a fresh VM, so one session's files and processes never reach another's.
- **Fastest start.** Lambda starts the VM in seconds from a snapshot of the image.
- **Nothing can connect in, without a VPC.** The VM runs with the `NO_INGRESS` network connector.

### Get started

```bash
cd 1_host_tool_runner/1_2_lambda_microvm           
(cd infra && npm install && npx cdk deploy)        
uv run run.py "Run uname -a, hostname and pwd, then tell me where you are running"
uv run run.py                                      # interactive; empty line to quit
uv run run.py cleanup                              # archive the sample's agents
(cd infra && npx cdk destroy)
```

Like the other samples, `run.py` assumes the stack's caller role, which may also start, check and end this sample's MicroVMs and read their logs. Your profile needs only `sts:AssumeRole` on it, so it can be an IAM user.

- **The caller ends the VM.** The tool runner keeps running after its session ends, so `run.py` terminates the VM. If `run.py` was killed, the VM stops by itself after `MAX_DURATION_SECONDS` (30 minutes in `sample.env`, at most 8 hours), or end it with `aws lambda-microvms terminate-microvm`.
- **No idle policy.** Lambda measures idle time from inbound traffic. With `NO_INGRESS` there is none, so an idle policy would suspend the VM in the middle of a long tool call.
- **Change the image.** Edit `image/` and run `npx cdk deploy` again. Lambda builds a new MicroVM image version. A private ECR base needs `grantPull` for the build role, and gzip-compressed layers (Docker's default).


## 1.3 ECS (Fargate)

![Architecture: your code creates a Claude Managed Agents for Amazon Bedrock session, stores its activation in a secret and runs a Fargate task in private subnets; the tool runner in the task dials out to the Claude Managed Agents for Amazon Bedrock relay through the bedrock VPC endpoint](../images/architecture-self-hosted-ECS-Fargate.png)

**When to use it.** Your team already runs on ECS and wants agent tools in the same clusters, with the same roles, logs and network rules.

- **No servers.** Fargate runs the task; you manage no instances.
- **One task per session.** A fresh task with its own file system and network interface.
- **Nothing can connect in.** Private subnets, no public IP, a security group with no inbound rules, no internet gateway and no NAT.

### Get started

```bash
cd 1_host_tool_runner/1_3_ecs_fargate                 
(cd infra && npm install && npx cdk deploy)           
uv run fargate.py                                      
uv run fargate.py cleanup                              
(cd infra && npx cdk destroy)
```

## 1.4 EKS

![Architecture: your code creates a Claude Managed Agents for Amazon Bedrock session, then invokes a pod launcher Lambda function with IAM; the function in the private subnets calls the private Kubernetes API to create a Secret with the activation and a pod; the tool runner in the pod on an Auto Mode node dials out to the Claude Managed Agents for Amazon Bedrock relay through the bedrock VPC endpoint](../images/architecture-self-hosted-eks.png)

**When to use it.** Your team already runs on Kubernetes and wants agent tools with the same cluster, namespaces, RBAC and pod security settings.

- **The most locked-down API.** The Kubernetes API endpoint is private only. Your code never calls it; it invokes a pod launcher Lambda function with IAM, which can only start the sample's pod in one namespace.
- **No nodes to manage.** EKS Auto Mode starts a small Graviton node when a runner pod needs one, and removes it once it has been empty for 5 minutes.
- **One pod per session.** No Service, Ingress or port on the pod, no Kubernetes API token mounted, no public IP on the node.

### Get started

```bash
cd 1_host_tool_runner/1_4_eks                          
(cd infra && npm install && npx cdk deploy)           
uv run eks.py                                          
uv run eks.py cleanup                                 
(cd infra && npx cdk destroy)                         
```

## 1.5 EC2

![Architecture: your code creates a Claude Managed Agents for Amazon Bedrock session, stores its activation in a secret and launches an EC2 instance in a private subnet; the tool runner on the instance dials out to the Claude Managed Agents for Amazon Bedrock relay through the bedrock VPC endpoint](../images/architecture-self-hosted-ec2.png)

**When to use it.** The tools need a specific OS, instance type (GPUs included), disk or packages, or you want one machine that keeps state across sessions.

- **Your machine image.** Any AMI and instance type. The runner is a single Linux binary that the instance downloads at boot, so no container runtime is needed.
- **Hardened host.** Claude's bash can't reach the instance metadata service or the instance role's credentials. There is no key pair and no shell access.
- **Long-lived state if you want it.** Keep one instance running and start one runner process per session on it. This sample launches one instance per session.

### Get started

```bash
cd 1_host_tool_runner/1_5_ec2                         
(cd infra && npm install && npx cdk deploy)           
uv run ec2.py                                         
uv run ec2.py cleanup                                 
(cd infra && npx cdk destroy)
```
