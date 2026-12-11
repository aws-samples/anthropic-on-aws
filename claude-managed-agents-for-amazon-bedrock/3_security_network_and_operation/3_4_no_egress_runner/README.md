# 3.4 Tool runner without internet egress

Run the Claude Managed Agents for Amazon Bedrock tool runner on an Amazon Bedrock AgentCore Runtime in VPC mode, in private subnets with no internet gateway and no NAT. The runner reaches only the AWS endpoints it needs, through VPC endpoints, and Claude's bash commands cannot reach the internet.

> **Public preview.** The service is available in 14 AWS Regions: see the [supported Regions and endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html#claude-managed-agents-bedrock-endpoints). The samples default to US West (Oregon) `us-west-2`, where they were tested; set `AWS_REGION` to use another. The API can change before general availability.

## What this sample is about

`setup.sh` creates a VPC with private subnets only, the VPC endpoints the tool runner needs, two least-privilege IAM roles and a runtime in those subnets. The test asks Claude to run a normal bash command and then to connect to `checkip.amazonaws.com`. It passes when the first command works, the connection fails, and the turn ends with Claude saying there is no internet. Setup takes about 6 minutes, the test about 20 seconds, and teardown about 11 minutes, almost all of it waiting for AgentCore.

## Why no egress

- **Tools can't leak data to the internet.** Whatever Claude runs in bash has no route out. It can only reach the AWS endpoints in the VPC.
- **The tool runner still works.** It dials out to the Claude Managed Agents for Amazon Bedrock relay through the `bedrock` interface endpoint, so nothing in the agent loop changes.
- **A short, known endpoint list.** Four endpoints run the tool runner, two more carry its logs. Each interface endpoint accepts only principals from your account.
- **Nothing public.** No internet gateway, NAT, public IP or inbound rule. Callers need IAM to invoke the runtime.

Pick [1.1 AgentCore Runtime](../../1_host_tool_runner/1_1_agentcore_runtime/) if your tools may use the internet.

## How it works

![Architecture: runner.py creates a session in Claude Managed Agents for Amazon Bedrock; Claude Managed Agents for Amazon Bedrock invokes the runtime in the private subnets; the container pulls its image through the ECR and S3 endpoints, dials out to the relay through the bedrock endpoint and runs bash; HTTPS to the public internet times out](../../images/architecture_3_no_egress_runner.png)

| # | What happens |
|---|---|
| 1 | `scripts/runner.py` creates an agent and a session and sends one message, signed as your IAM role. |
| 2 | Claude Managed Agents for Amazon Bedrock, acting as the session role, invokes your runtime. AgentCore starts a container in the private subnets. |
| 3 | The container's image comes from your private ECR repository through the `ecr.api` and `ecr.dkr` endpoints, with the layers through the S3 gateway endpoint. |
| 4 | The tool runner dials out to `bedrock.us-west-2.amazonaws.com`, the Claude Managed Agents for Amazon Bedrock relay, signed as the runtime role (`bedrock:CreateAnthropicSessionConnection`). Private DNS resolves that host to the `bedrock` endpoint. |
| 5 | The `bedrock` endpoint carries the connection to the relay over AWS PrivateLink. |
| 6 | The agent loop sends Claude's bash calls through the relay. The container runs them and returns the results. |
| 7 | Claude's connection to `checkip.amazonaws.com` times out: the subnets have no route out, and the security group only allows HTTPS to the VPC and S3. |
| 8 | The container's logs reach CloudWatch Logs through the `logs` and `bedrock-agentcore` endpoints. |
| 9 | Claude Managed Agents for Amazon Bedrock streams the events back. The script runs its checks, deletes the session and archives the agent. |

## Before you start

| You need | Check |
|---|---|
| An AWS account in a Region where the service is available (`us-west-2` by default), with the [quickstart](../../0_quickstart/0_2_first_agent_agentcore/0_1_admin/SETUP.md) done in it. This sample reads its image | `aws ecr describe-images --repository-name <ECR_REPOSITORY>` lists tag `v1`. The repository is `cma-tool-runner` by default, and `cma-tool-runner-<suffix>` in lower case if your quickstart used a `NAME_SUFFIX` |
| A profile that signs as an IAM role, not an IAM user | `aws sts get-caller-identity` shows `assumed-role` |
| That role can call the Claude Managed Agents for Amazon Bedrock API and pass this sample's session role, `SESSION_ROLE_NAME` in `sample.env` (`bedrock:*Anthropic*`, `iam:PassRole`). The quickstart's caller role passes only the quickstart's session role, so add `iam:PassRole` on `arn:aws:iam::<account>:role/<SESSION_ROLE_NAME>` to it, or use your own role | Step 4 fails with a `403` that names the missing action |
| Rights to create VPCs, VPC endpoints, IAM roles and AgentCore runtimes, in the same profile or in a separate `SETUP_PROFILE` | Step 3 fails with a clear message if not |
| Room for one more VPC in the Region (default quota: 5) | `aws ec2 describe-vpcs --query "length(Vpcs)"` |
| AWS CLI 2.31.9 or later, Python 3.9 or later, macOS or Linux | `aws --version; python3 --version` |

## Steps

| Step | What happens | Touches AWS? | Time |
|---|---|---|---|
| 1 | Clone and edit `sample.env` | No | 1 min |
| 2 | Python environment | No | under 1 min |
| 3 | Create the VPC, endpoints, roles and runtime | Writes | about 6 min |
| 4 | Run the test | Writes (cleaned up) | about 20 s |
| 5 | Tear down | Deletes | about 11 min (can be much longer, see below) |

### 1. Clone and configure

```bash
cd 3_security_network_and_operation/3_4_no_egress_runner
```

In `sample.env`, set `AWS_PROFILE`, and `SETUP_PROFILE` if a different profile has the admin rights. Set `ECR_REPOSITORY` and `IMAGE_TAG` to the image your quickstart pushed. The defaults (`cma-tool-runner`, `v1`) match a quickstart without a name suffix. With the suffix `Qs2` the repository is `cma-tool-runner-qs2`. Change `VPC_CIDR` if `10.84.0.0/16` overlaps a network you connect to.

### 2. Set up Python

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r scripts/requirements.txt
```

### 3. Create the AWS resources

```bash
bash scripts/setup.sh
```

Creates the VPC and two private subnets, two security groups, the S3 gateway endpoint and five interface endpoints, both roles, and the runtime. It stops if the VPC has an internet gateway, a NAT gateway or a `0.0.0.0/0` route. Ends with `Runtime ready`. Safe to rerun.

### 4. Run the test

```bash
python3 scripts/runner.py
```

Prints five numbered stages. Passed when the three checks say `PASS` and the line after them starts with `PASS:`. The last lines say `deleted session` and `archived agent`.

### 5. Tear down

```bash
bash scripts/teardown.sh
```

Type `yes`. It archives leftover `cma-noegress-*` agents, deletes the runtime and its log group, the endpoints, security groups, subnets and VPC, and both roles. The ECR repository and the archived agents stay.

## What the test checks

| Check | What it proves | Time |
|---|---|---|
| 1. Normal command runs in the VPC | The container started in the private subnets, pulled its image and connected to the relay: `uname -m; id -u; pwd` returns `aarch64`, `65534` and the workspace | about 10 s (the cold container start is most of it) |
| 2. No internet | The connection to `checkip.amazonaws.com` fails (curl error, or exit 124 from the bash fallback), with no IP address printed | 5 s |
| 3. Turn completes, reply says no internet | The turn ends with `end_turn` and Claude's reply ends with `EGRESS: blocked` | instant |

The waits outside the test are long:

- **Runtime creation: about 4 to 5 minutes** (254 and 261 s in our runs). AgentCore creates its network interfaces in your subnets before the runtime is `READY`. `setup.sh` prints how long it took.
- **Endpoints: about 1 minute** to become `available` (56 s in our run), all created at once.
- **Teardown: about 11 minutes** (631 s in our run). Deleting the runtime took 320 s. AgentCore then releases its network interfaces in the subnets on its own schedule: 284 s in that run, but AWS says it can take up to 8 hours, and in a run where we had updated the runtime several times they stayed for over an hour. The subnets and VPC can't be deleted before that, so `teardown.sh` waits up to an hour and tells you to rerun it if they are still there. You can't delete those interfaces yourself.

## Good to know

- **The endpoint list, tested by removing endpoints.** `bedrock` carries the relay connection (the runner logs `connected to the relay`), so it is always needed. With only `bedrock`, a new runtime version never served a tool call: tool calls ended with `No sandbox was available`. Adding `ecr.api`, `ecr.dkr` and the S3 gateway fixed that. Without `logs` and `bedrock-agentcore`, the runner works but its log group stays empty. `sts` is not needed.
- **AgentCore keeps a few containers warm.** A runtime version starts about 10 containers ahead of time. A container that started before you changed an endpoint keeps working, so test endpoint changes on a new runtime version.
- **The stock image has no curl.** The probe uses curl when it is there, and otherwise opens a TCP connection to port 443 from bash. Your own image may have curl.
- **The S3 endpoint allows only ECR's layer bucket.** Its policy allows `s3:GetObject` on `prod-us-west-2-starport-layer-bucket` only, so tools can't use it to reach other buckets. The interface endpoints allow only principals in your account.
- **Use a current image.** The image must hold the tool runner that `./common/get_tool_runner.sh` downloads (run it from the repository root, then rebuild the quickstart image with step 4 of its setup). An older tool runner starts but never connects to the relay.

## Troubleshooting

| What you see | Fix |
|---|---|
| `VpcLimitExceeded` in `setup.sh` | The Region already has 5 VPCs. Delete one you don't need, or request a higher **VPCs per Region** quota in Service Quotas |
| `image not found` in step 3 | Do the quickstart first, or set `ECR_REPOSITORY` and `IMAGE_TAG` in `sample.env` to your image |
| `FAIL: the tool runner never connected to the relay` | An endpoint is missing or not yet `available`, or the image is too old. Check `aws ec2 describe-vpc-endpoints` shows all six as `available`, then rerun `setup.sh` |
| `the role could not be assumed` repeating for over a minute | The session role needs its trust policy and the `CMAExecutionRole=enabled` or `ManagedAgentsExecutionRole=enabled` tag. Rerun `bash scripts/setup.sh`, which rewrites both |
| `teardown.sh` stops at `interfaces left in the VPC` | AgentCore hasn't released its network interfaces yet. Rerun `teardown.sh` later; it picks up where it stopped |

## What's inside

```
sample.env               settings every script reads; edit before you start
scripts/                 setup.sh, runner.py (the test), teardown.sh, lib.sh, requirements.txt
iam/                     runtime and session role policies, interface and S3 endpoint policies
tests/                   unit tests, no AWS calls: python3 -m unittest discover tests
architecture.png         the diagram above
```
