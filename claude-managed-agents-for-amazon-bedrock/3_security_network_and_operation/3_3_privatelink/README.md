# 3.3 PrivateLink

Call Claude Managed Agents for Amazon Bedrock from a workload that has no internet path. A Lambda function in a private VPC reaches its API through an interface VPC endpoint (AWS PrivateLink), runs the [1.1 hello flow](../../0_quickstart/0_1_first_agent_local/1_1_hello_agent/), and proves it can't reach the internet.

> **Public preview.** The service is available in 14 AWS Regions: see the [supported Regions and endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html#claude-managed-agents-bedrock-endpoints). The samples default to US West (Oregon) `us-west-2`, where they were tested; set `AWS_REGION` to use another. The API can change before general availability.

## What this sample is about

One CDK stack creates a VPC with isolated subnets only (no internet gateway, no NAT), an interface endpoint for `com.amazonaws.us-west-2.bedrock` with private DNS, and a function in those subnets. It also creates the session's tool runner on AgentCore Runtime and the roles. The test proves the function gets Claude's reply through the endpoint, and that a call from the same function to a public host times out.

## Why PrivateLink

- **No internet path needed.** Claude Managed Agents for Amazon Bedrock's API host `bedrock.us-west-2.amazonaws.com` resolves to private IPs in your VPC, so workloads in isolated subnets can call it.
- **Your code doesn't change.** Private DNS keeps the public hostname. The same Anthropic SDK calls work inside and outside the VPC.
- **One more policy layer.** The endpoint policy only lets principals from your account use the endpoint, on top of their IAM policies.
- **Traffic stays on the AWS network** between your VPC and Bedrock.

Pick [1.1 Hello agent](../../0_quickstart/0_1_first_agent_local/1_1_hello_agent/) if your caller already has internet access and you only want the API.

## How it works

![Architecture: run.py invokes a function in a private VPC; the function calls Claude Managed Agents for Amazon Bedrock through the Bedrock interface endpoint, Claude Managed Agents for Amazon Bedrock runs bash in the tool runner on AgentCore Runtime, and the function's call to the public internet times out](../../images/architecture_3_privatelink.png)

| # | What happens |
|---|---|
| 1 | `run.py` invokes the function, signed as your AWS profile. The function has no URL and no resource policy. |
| 2 | Inside the VPC, `bedrock.us-west-2.amazonaws.com` resolves to the endpoint's private IPs (private DNS). |
| 3 | The function calls Claude Managed Agents for Amazon Bedrock with the Anthropic SDK, through the endpoint: create an agent, open a session, send one message ([`hello`](function/index.py#L87)). The endpoint policy allows only principals in your account. |
| 4 | Claude Managed Agents for Amazon Bedrock, acting as the session role, runs Claude's bash command in the tool runner on this stack's AgentCore Runtime. |
| 5 | The function reads Claude's reply from the session's event stream through the endpoint, deletes the session and archives the agent. |
| 6 | The function opens a connection to a public host (`checkip.amazonaws.com`). It times out: the subnets have no route out. |
| 7 | The function returns its result, and `run.py` prints the checks. |

## What the stack creates

[`infra/lib/privatelink-stack.ts`](infra/lib/privatelink-stack.ts) creates one stack, named by `STACK_NAME` in [`sample.env`](sample.env) (`CmaPrivateLink` by default).

| Resource | What it is |
|---|---|
| VPC | `VPC_CIDR` (`10.83.0.0/16`), two isolated subnets in two Availability Zones. Their route tables have the local route only |
| Endpoint security group | In: 443 from the VPC CIDR. Out: nothing |
| Interface endpoint | `com.amazonaws.us-west-2.bedrock`, private DNS on, policy [`iam/endpoint-policy.json`](iam/endpoint-policy.json) |
| Function security group | In: nothing. Out: 443 to anywhere, on purpose: the egress check then proves the route table, not this group, blocks the internet |
| Function | [`function/index.py`](function/index.py), Python 3.13 on arm64, in the isolated subnets. The deploy bundles the Anthropic SDK with it ([`requirements.txt`](function/requirements.txt)), in Docker |
| Tool runner image and AgentCore Runtime | The stock tool runner ([`image/Dockerfile`](image/Dockerfile)), built for arm64 from `common/tool_runner/bin/`. The runtime is outside the VPC: the service starts it, and the tool runner dials out to the service |
| Session role | Set on the agent as `execution_identity`. Claude Managed Agents for Amazon Bedrock assumes it to call Claude and start the tool runner. Tagged `ManagedAgentsExecutionRole=enabled` |
| Two log groups | The function's and the runtime's, kept for two weeks and removed by `cdk destroy` |

### IAM

Every policy is a JSON file in [`iam/`](iam/), so you can read the permissions without reading CDK. The stack reads each file and fills in its placeholders, such as `<ACCOUNT_ID>`, `<RUNTIME_ARN>` and `<SESSION_ROLE_ARN>`, with the ARNs of what it creates ([`policyFromFile`](infra/lib/privatelink-stack.ts#L175)). A placeholder with no value stops the synth.

| File | Used for |
|---|---|
| [`endpoint-policy.json`](iam/endpoint-policy.json) | The endpoint: only principals in this account may use it |
| [`function-trust-policy.json`](iam/function-trust-policy.json), [`function-role-policy.json`](iam/function-role-policy.json) | The function's role. It may create, list and archive agents in the default project, open sessions on this runtime only, send to and stream its sessions and delete them, pass only the session role to agents, manage its network interfaces, and write its own logs |
| [`session-trust-policy.json`](iam/session-trust-policy.json), [`session-role-policy.json`](iam/session-role-policy.json) | The session role. Trusted by Claude Managed Agents for Amazon Bedrock for sessions in this account; calls Claude, and starts and stops this runtime only |
| [`runtime-trust-policy.json`](iam/runtime-trust-policy.json), [`runtime-role-policy.json`](iam/runtime-role-policy.json) | The runtime role. Trusted by AgentCore for this runtime only; pulls the image, writes the runtime's logs, and connects the tool runner to a session. Claude's bash can read these credentials, so the role may do nothing else |

## Before you start

| You need | Check |
|---|---|
| An AWS account in a Region where the service is available (`us-west-2` by default) | |
| AWS credentials for the account, in your default profile or `AWS_PROFILE`, with the right to deploy a CloudFormation stack with IAM roles, a VPC and a Lambda function. To run the test, the profile needs only `cloudformation:DescribeStacks` on the stack and `lambda:InvokeFunction` on the function. It can be an IAM user: the function, not your profile, calls Claude Managed Agents for Amazon Bedrock | `aws sts get-caller-identity` |
| Room for one more VPC in the Region (default quota: 5) | `aws ec2 describe-vpcs --query "length(Vpcs)"` |
| Docker, Finch or Podman, running. The deploy builds the tool runner image and bundles the function, both for arm64. For Podman or Finch, set `CDK_DOCKER=podman` (or `finch`) in your shell | `docker info` |
| The tool runner binary, downloaded once. The image build reads it from `common/tool_runner/bin/` | From the repository root run `./common/get_tool_runner.sh` |
| Node.js 18 or later, for the CDK app in [`infra/`](infra/). The CDK CLI comes with `npm install`. The account must be CDK-bootstrapped (`npx cdk bootstrap`, once per account and Region) | `node --version` |
| [uv](https://docs.astral.sh/uv/), for `run.py`. It declares its Python dependency (boto3) inline, so it needs no virtual environment | `uv --version` |

## Steps

Run every command from `3_security_network_and_operation/3_3_privatelink/`. Change `VPC_CIDR` in [`sample.env`](sample.env) first if `10.83.0.0/16` overlaps a network you connect to.

| Step | What happens | Time |
|---|---|---|
| 1 | Deploy the stack | about 9 minutes (waiting for the endpoint and the function) |
| 2 | Run the test | about 30 s |
| 3 | Clean up | about 25 minutes (waiting for Lambda to release its network interfaces) |

### 1. Deploy

```bash
(cd infra && npm install && npx cdk deploy)   # review the IAM and security group changes, then answer y
```

The stack outputs are `FunctionName`, `VpcId`, `VpcCidr`, `EndpointId`, `RuntimeArn` and `SessionRoleArn`.

### 2. Run the test

```bash
uv run run.py
```

Prints four numbered checks. Passed when all four say `PASS`, the bash output and Claude's reply follow, and the last line starts with `PASS:`:

```
* invoking CmaPrivateLink-HelloFunction...; it runs the whole flow inside the VPC (about 20 s)
* the function returned in 27.2 s

[1/4] PASS Claude Managed Agents for Amazon Bedrock host resolves to the endpoint: 0.01 s, bedrock.us-west-2.amazonaws.com -> 10.83.0.128, 10.83.1.61
[2/4] PASS hello flow through the endpoint: 12.9 s, bash: uname -m; id -u; pwd
[3/4] PASS session deleted, agent archived: 0.2 s, sesn_01..., agent_01...
[4/4] PASS no internet egress: 5.0 s, checkip.amazonaws.com (100.63.219.180): timed out after 5 s

[bash] aarch64
       65534
       /mnt/workspace

claude> You're running on an aarch64 (ARM64) Linux machine as UID 65534 ...

PASS: Claude Managed Agents for Amazon Bedrock answered through the VPC endpoint, and the function has no internet path.
```

### 3. Clean up

```bash
uv run run.py cleanup            # archive any hello agent a killed run left
(cd infra && npx cdk destroy)    # delete the stack
```

Run `cleanup` before `cdk destroy`: it asks the function to archive the agents, through the endpoint. `cdk destroy` takes about 25 minutes, because Lambda takes that long to release the function's network interfaces, and the subnets and security groups can't be deleted before that. The tool runner image stays in the CDK asset repository.

## What the test checks

| Check | What it proves | Time |
|---|---|---|
| 1. Claude Managed Agents for Amazon Bedrock host resolves to the endpoint | Private DNS works: every address for `bedrock.us-west-2.amazonaws.com` is inside the VPC CIDR | under 0.1 s |
| 2. Hello flow through the endpoint | Claude Managed Agents for Amazon Bedrock's API works over PrivateLink, with the account-only endpoint policy: agent, session, message, bash, reply | about 13 s |
| 3. Session deleted, agent archived | Cleanup also works through the endpoint | under 1 s |
| 4. No internet egress | The function's security group allows HTTPS out to anywhere, yet the connection times out, so the missing route is what blocks it | 5 s |

The whole invoke takes about 30 s, a little more when the function starts cold. The slow parts are outside the test:

- **Endpoint and function creation.** AWS places a network interface in each subnet and sets up the private DNS zone before the endpoint is `available`, and Lambda creates its network interfaces before the function is `Active`. The stack creates the function after the endpoint. The whole deploy took about 9 minutes in our run.
- **Teardown: about 25 minutes.** Lambda takes minutes to release a VPC function's network interfaces. CloudFormation waits for that before it deletes the subnets and security groups, and deletes the function role last, because Lambda uses it to clean up.

## Good to know

- **One endpoint is enough.** The function only calls Claude Managed Agents for Amazon Bedrock, so it needs only the `bedrock` endpoint. It gets its credentials from the Lambda environment (no STS call), and Lambda ships its logs from outside the VPC (no CloudWatch Logs endpoint). Add those endpoints if your own code calls STS or Logs.
- **The model and tools are not in your VPC.** The endpoint carries your API calls. Claude Managed Agents for Amazon Bedrock calls the model and starts the tool runner on AgentCore Runtime itself, as the session role.
- **`bedrock` is not `bedrock-runtime`.** Claude Managed Agents for Amazon Bedrock uses the `bedrock` host, not the `bedrock-runtime` host that `InvokeModel` uses. `anthropic.AnthropicBedrock` sends its `client.beta.agents` and `client.beta.sessions` calls to `https://bedrock.us-west-2.amazonaws.com/anthropic`. Without a `bedrock-runtime` endpoint, that host still resolves to public IPs and can't be reached from this VPC.
- **Streaming is its own IAM action.** `client.beta.sessions.events.stream()` is authorized as `bedrock:GetAnthropicSessionEventsWithResponseStream`, not `GetAnthropicSessionEvents`. A role with a narrow list of actions, like this function's, needs it.
- **No retries.** Creating an agent or a session is not idempotent, so the function's SDK client has `max_retries=0`, and the function and `run.py` never retry an invoke.
- **Endpoint policy changes take minutes.** A new or edited endpoint policy can take several minutes to apply to Claude Managed Agents for Amazon Bedrock calls. Wait before you test a stricter policy.

## Troubleshooting

| What you see | Fix |
|---|---|
| `VpcLimitExceeded` during `cdk deploy` | The Region already has as many VPCs as its quota allows. Delete one you don't need, or request a higher **VPCs per Region** quota in Service Quotas |
| `Stack with id CmaPrivateLink does not exist` from `run.py` | Deploy `infra/` first ([step 1](#1-deploy)), in the same account and Region as `sample.env` |
| `FAIL Claude Managed Agents for Amazon Bedrock host resolves to the endpoint` with public IPs | Private DNS isn't on yet. Check the endpoint is `available`, and both DNS settings of the VPC are on |
| `FAIL hello flow` with `403` | The function role is missing an action, or a policy change hasn't reached Claude Managed Agents for Amazon Bedrock yet. The message names the action and the resource; compare them with [`iam/function-role-policy.json`](iam/function-role-policy.json), redeploy, wait a minute and run again |
| `FAIL hello flow` with `no reply after 90 s` | The tool runner didn't start. Read the runtime's log group, `/aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT` |
| `cdk destroy` waits on the subnets or security groups | Lambda hasn't released its network interfaces yet. Let it wait; run it again if it stops. Don't delete the function role by hand first: Lambda needs it to remove the interfaces |

## What's inside

```
sample.env               settings run.py and infra/ read; edit before you deploy
run.py                   the test, and `cleanup`
function/                index.py (the function that runs inside the VPC) and requirements.txt
iam/                     the endpoint policy, and the trust and permission policies of the three roles
image/                   the tool runner's Dockerfile
infra/                   the CDK app: bin/app.ts and lib/privatelink-stack.ts
```

The diagram is the PrivateLink tab of [`images/architecture_3_security_network_and_operation.drawio`](../../images/architecture_3_security_network_and_operation.drawio).
