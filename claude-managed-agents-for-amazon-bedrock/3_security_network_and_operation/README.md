# 3. Security, network and operation

IAM roles, Cedar policies on tool calls, PrivateLink, a no-egress runner, cost, monitoring, versions and rollout, and migration from the Claude Platform.

The service is in public preview. The API can change before general availability. The samples default to US West (Oregon) `us-west-2`, where they were tested.

| Sample | What it shows | Status |
|---|---|---|
| [3_1_iam_roles](3_1_iam_roles/) | The IAM roles a deployment needs (operator, session, tool runner, auditor), tested with calls that must pass and calls that must fail | Ready |
| [3_2_tool_call_control](3_2_tool_call_control/) | Cedar policies on an AgentCore Gateway that allow or deny each tool call | Ready |
| [3_3_privatelink](3_3_privatelink/) | Call the Claude Managed Agents for Amazon Bedrock API from a VPC with no internet path, through an interface VPC endpoint | Ready |
| [3_4_no_egress_runner](3_4_no_egress_runner/) | A tool runner on AgentCore Runtime in private subnets with no internet egress | Ready |
| [3_5_cost](3_5_cost/) | Understand and control what agents cost | Coming soon |
| [3_6_monitoring](3_6_monitoring/) | Monitor agents and sessions | Coming soon |
| [3_7_versions_rollout](3_7_versions_rollout/) | Agent versions and rollout | Coming soon |
| [3_8_migrate_agent_from_claude_platform](3_8_migrate_agent_from_claude_platform/) | Move an agent step by step | Coming soon |

Samples that need a session role, an AgentCore Runtime or a tool runner image (3.1 and 3.4) read their names from `sample.env`. If your quickstart used a `NAME_SUFFIX`, set those names there. Download the tool runner once with `./common/get_tool_runner.sh` from the repository root.
