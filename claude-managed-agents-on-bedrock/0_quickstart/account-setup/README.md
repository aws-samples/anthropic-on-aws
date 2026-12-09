# Account setup

Every Claude Managed Agents (CMA) example here uses the same account setup: a session role, an AgentCore Runtime
for the tools, and a role your code calls the API as. You set it up once per account and Region. Then
[check-setup](../check-setup/) confirms it, and [first-agent](../first-agent/) runs an agent in about 10 seconds.

## 1. Deploy the account stack

If an administrator deployed it already, skip to step 2. You need the stack's name and Region, or its output values.

Follow [Set up permissions and prerequisites](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-account-setup.html)
in the Amazon Bedrock user guide. Its CloudFormation path deploys `cma-account.yaml`, from the tool runner bundle,
twice: once to create the roles, the ECR repository and the caller policy, and again with the image you pushed, which
creates the runtime. Add `--parameter-overrides CreateSelfHostedRole=true` to run tools on your own machine
(`first_agent.py --self-hosted`).

Two points on that page are easy to miss:

- The stack creates the `ClaudeManagedAgentsCaller` policy but no role to call as. The API accepts only IAM role
  credentials, so attach the policy to the role your code runs as, or create one as in "Create a role to call as".
- Claude Fable models run only when the account's data retention mode is `aws_review`, in which AWS keeps prompts
  and outputs for up to 30 days for safety review. The mode covers every Amazon Bedrock call in the Region. The
  examples use Sonnet and Haiku, which need no change.

## 2. Export the stack outputs

The examples read these stack outputs from environment variables:

| Stack output | Environment variable | Used for |
|---|---|---|
| `SessionRoleArn` | `SESSION_ROLE_ARN` | The agent's `execution_identity`. Sessions run as this role. |
| `RuntimeArn` | `RUNTIME_ARN` | A session's `environment_id`, to run its tools on AgentCore Runtime |
| `SelfHostedRoleArn` | `SELF_HOSTED_ROLE_ARN` | `--self-hosted` only: the connect-only role the local tool runner signs with |
| `CallerPolicyArn` | none | Attach it to the role your code calls the API as |

The caller policy doesn't allow `cloudformation:DescribeStacks`, so a second profile reads the outputs. `.env` also
sets the caller profile, which the examples sign with. Run this from `claude-managed-agents-on-bedrock/`:

```bash
export AWS_REGION=us-east-1 STACK=claude-managed-agents      # the Region and stack name you deployed
CALLER_PROFILE=cma-caller                  # the profile the examples sign with: a role with ClaudeManagedAgentsCaller
DEPLOY_PROFILE=my-deployment-profile       # the profile that may read the stack, such as the one that deployed it
out() { aws cloudformation describe-stacks --stack-name "$STACK" --profile "$DEPLOY_PROFILE" \
          --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
cat > .env <<EOF
export AWS_PROFILE=$CALLER_PROFILE
export AWS_REGION=$AWS_REGION
export SESSION_ROLE_ARN=$(out SessionRoleArn)
export RUNTIME_ARN=$(out RuntimeArn)
export SELF_HOSTED_ROLE_ARN=$(out SelfHostedRoleArn)
EOF
source .env
```

If you can't read the stack, ask the administrator for the three ARNs and write `.env` by hand, with the same five
`export` lines and the values in place of `$(out ...)`.

`.env` holds your role ARNs: check that `.gitignore` lists it before you commit. Run `source .env` in each new
shell. It sets `AWS_PROFILE`, so the examples don't sign with a profile left over in your shell. An output the stack doesn't have, such as `SelfHostedRoleArn` without
`CreateSelfHostedRole=true`, comes back empty, and the check below reports it as not set.

## 3. Install the SDK

From `claude-managed-agents-on-bedrock/`, with Python 3.10 or later:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # anthropic[bedrock]==2.17.0, which brings boto3
```

The examples use Anthropic's Python SDK, class `AnthropicBedrock`. It signs requests with your AWS credentials and
reaches CMA on Bedrock from release 2.16.0.

## 4. Check, then run

```bash
python3 0_quickstart/check-setup/check_setup.py           # PASS, FAIL or SKIPPED per check, with the fix
python3 0_quickstart/first-agent/first_agent.py
```

[check-setup](../check-setup/) lists what each check catches. Signed as a caller-only role, the session role and
runtime checks print SKIPPED, because the caller policy can't read IAM or AgentCore. Run the check once as the
deployment identity to see every check pass.

## Limits

- The test account's stack was deployed before these examples were written, so the steps above weren't run from a
  clean account.
- A role with only the caller policy ran `check_setup.py` and `first_agent.py` once (2026-12-07). It reused an
  existing agent, so creating an agent as that role wasn't run.
