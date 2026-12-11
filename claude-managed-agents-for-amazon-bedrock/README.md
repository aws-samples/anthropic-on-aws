# Welcome to Claude Managed Agents for Amazon Bedrock

This repository collects learning resources for **Claude Managed Agents for Amazon Bedrock**. We intend to show how to set up tool runners, how to use the agent features, and what to consider for security and operations. 

## What is Claude Managed Agents for Amazon Bedrock?
Claude Managed Agents for Amazon Bedrock helps you build applications that run stateful agents with
Claude models. You define an agent, create a session, and send the session messages. The service
runs the agent loop and calls the model. The agent's tools, such as bash and the file tools, run in an
environment that you control.

![Architecture: your terminal creates an agent and a session in Claude Managed Agents for Amazon Bedrock, which starts a tool runner container on AgentCore Runtime in your account, and the container runs bash](images/architecture_generic.png)

## Why use Claude Managed Agents for Amazon Bedrock? 

Claude Managed Agents for Amazon Bedrock optimizes Claude model usage and implements agent token economics best practices for you. With the way Claude Managed Agents for Amazon Bedrock manages prompt caching, uses thinking blocks, we've seen it use far fewer tokens and agent loops to achieve the goal compared to complex custom built agents. 

### Key benefits from Claude Managed Agents for Amazon Bedrock

- **Faster answers (less agent loops).** 
- **Lower token cost.** 
- **Prompt caching with no additional code.** 
- **Less infrastructure to run.** 


## Core concepts 
| Concept |  What it is |
|---|---|
| Agent | A versioned definition: the model, the system prompt, the tools, skills, and MCP servers, the IAM role its sessions run as. You create it once and reference it by ID from each session. |
| Tool Runner Environment | The docker container where a session's tools run. The docker container can be deployed to a wide variety of sandbox environments (see [1_host_tool_runner](1_host_tool_runner/)).  |
| Session|  A stateful conversation with one agent in one environment. A session names the agent and the environment (`environment_id`), and runs as the agent's IAM role unless it names another.|
| Events | What you send to a session, such as user.message, and what it reports as the agent works, such as the agent's response, tool calls, and status changes. You can list them or stream them. |
| Project | The Amazon Bedrock project that agents and sessions belong to. A request names it in the anthropic-workspace-id header. A request without the header uses the default project. | 
| Session role | An IAM role assumed by the service to call the model, to call your AgentCore Gateway, and to create, start and stop your AgentCore Runtime sandboxes. | 
| Runtime Role | An IAM role used by the runtime sandbox to pull the image, write logs | 
| Caller Role | An IAM role assumed by the caller to make cma calls. |  



## Where each part run 
![Where each part run](images/where_each_part_run.png)

## What's here

| Folder | What you'll do |
|---|---|
| [`0_quickstart/`](0_quickstart/) | Create your first agent, start a session and send a message. Run the tool runner in a container on your laptop, or on AgentCore Runtime. |
| [`1_host_tool_runner/`](1_host_tool_runner/) | Host the tool runner on AWS compute you own: AgentCore Runtime (with an AgentCore Gateway tool or a custom image), Lambda MicroVM, ECS Fargate, EKS or EC2 |
| [`2_agent_features/`](2_agent_features/) | Add memory, multi-agent, event and scheduled triggers, session storage, evaluation, session overrides, guardrails and S3 |
| [`3_security_network_and_operation/`](3_security_network_and_operation/) | IAM roles, Cedar policies on tool calls, PrivateLink, a no-egress runner, cost, monitoring, versions and rollout, and migration from the Claude Platform |
| [`4_build_industry_use_cases/`](4_build_industry_use_cases/) | End-to-end builds: common patterns and financial services |
| [`5_emerging_patterns/`](5_emerging_patterns/) | Newer agentic patterns (coming soon) |

Each folder's README will list its samples and their status.

## Before you start

- Authenticated to AWS account, with permission to create resources including **IAM roles**. 
- `uv` 
- Docker, Finch or Podman, running. 
- Node.js 18 or later. 
- The tool runner, downloaded once. From the repository root run `./common/get_tool_runner.sh`. It fetches the bundle that the Amazon Bedrock service team publishes in the user guide and unpacks it into `common/tool_runner/`.