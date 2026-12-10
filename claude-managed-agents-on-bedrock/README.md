# Claude Managed Agents on Amazon Bedrock: examples

Runnable examples for Claude Managed Agents (CMA) on Amazon Bedrock: set up an account, run a first agent, build on
the harness's features, and operate agents in production. Each example folder has its own README with the commands to
run it, an excerpt of a real run, its cost and how to clean up. CMA on Amazon Bedrock is in preview, so check each
step against the [user guide](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html).

## Prerequisites

- An AWS account with access to Claude Managed Agents on Amazon Bedrock, and the AWS CLI.
- Python 3.10 or later. Docker for the examples that run the tool runner on your machine.
- The account setup in [0_quickstart/account-setup](0_quickstart/account-setup/), once per account and Region.

```bash
cd claude-managed-agents-on-bedrock
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt     # anthropic[bedrock]==2.17.0
```

## Examples

Start with `account-setup`, `check-setup` and `first-agent`, in that order. Then run any example; its README says
when it needs another one, such as the image from `custom-tool-runner-image`.

| Section | Example | What it shows |
|---|---|---|
| `0_quickstart` | [account-setup](0_quickstart/account-setup/) | The account stack, its outputs as env vars, and a role to call the API as |
| | [check-setup](0_quickstart/check-setup/) | A read-only check that catches setup mistakes before an agent's first turn |
| | [first-agent](0_quickstart/first-agent/) | An agent, a session, its event stream and token usage, on AgentCore Runtime or Docker |
| | [migrate-from-claude-platform](0_quickstart/migrate-from-claude-platform/) | A Managed Agents app on Anthropic's API, moved to Amazon Bedrock, with every change explained |
| `1_infrastructure` | [custom-tool-runner-image](1_infrastructure/custom-tool-runner-image/) | A tool runner image with `python3`, pandas and `git` |
| `2_features_and_patterns` | [approval-workflow](2_features_and_patterns/approval-workflow/) | A write that waits for a person, minutes or days later, with no tokens spent waiting |
| | [skills](2_features_and_patterns/skills/) | A skill mounted into the tool runner and read by the agent |
| | [evaluate-and-improve](2_features_and_patterns/evaluate-and-improve/) | One round of an eval-driven loop that measures a change before you ship it |
| `4_manage_and_operate` | [cost-control](4_manage_and_operate/cost-control/) | Interrupt a session past a USD or token threshold; sum cost by tag |
| | [observe-a-session](4_manage_and_operate/observe-a-session/) | Events, a span tree, CloudWatch metrics and CloudTrail records for one session |
| | [agents-as-code](4_manage_and_operate/agents-as-code/) | Agent definitions in git, with releases, rollback and a drift check |
| | [recover-a-session](4_manage_and_operate/recover-a-session/) | Dropped streams, 429s, lost files and replaced runners, each broken on purpose and fixed |
| | [governance-and-access](4_manage_and_operate/governance-and-access/) | Six IAM policies, checked with the policy simulator and IAM Access Analyzer |
| | [production-readiness.md](4_manage_and_operate/production-readiness.md) | A checklist for platform and security teams. No code |

[3_use_cases](3_use_cases/) (industry use cases) is under construction, and `5_experimental` comes in a later PR. For a smaller approvals sample,
see [claude-managed-agents-approvals](https://github.com/aws-samples/anthropic-on-aws/tree/main/claude-managed-agents-approvals).

## Cost

Most examples cost a few cents in model tokens per run. The eval loop in `evaluate-and-improve` costs about $5.55 a
round. The tool runner on AgentCore Runtime and the ECR images bill at their own prices. Each README gives the cost of
its run, from the prices in [prices.py](4_manage_and_operate/cost-control/prices.py) (us-east-1, 2026-12-06).

## Clean up

Each example's README ends with its clean-up commands. The account stack from `account-setup` stays until you delete
it, as its README describes.

## Check before a PR

```bash
.venv/bin/python tools/check.py
```

It makes no AWS calls. It scans for account IDs, home paths, IAM and access key IDs and request IDs, checks links,
copied files and skill frontmatter, and runs each example's offline tests.

## Security

The examples sign with IAM role credentials and keep role ARNs in `.env`, which `.gitignore` excludes. Run them in a
test account. See [CONTRIBUTING](https://github.com/aws-samples/anthropic-on-aws/blob/main/CONTRIBUTING.md#security-issue-notifications) to report a security issue.
