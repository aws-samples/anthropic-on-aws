# Human approvals for Claude Managed Agents for Amazon Bedrock

An agent on [Claude Managed Agents for Amazon Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html)
can be told to ask before it runs a tool. A tool whose permission policy is `always_ask` stops
the turn, and the session goes idle until someone sends a `user.tool_confirmation`. Nothing has
to hold a connection open while it waits. The user guide covers the API in
[Allow or deny a tool call](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-sessions.html).

The person who answers is often not the person who started the session, and often answers later
and from somewhere else. This sample is that person's side of the wait. One script finds the
sessions that wait for a person, shows the exact tool call each one wants to run, and sends the
answer.

```text
your application               Claude Managed Agents                  the approver
      |  start a session, send a message  |                                 |
      |---------------------------------->|                                 |
      |                                   |  the agent calls an always_ask  |
      |                                   |  tool, the session goes idle    |
      |                                   |                                 |
      |                                   |   approvals.py   (what waits?)  |
      |                                   |<--------------------------------|
      |                                   |   approvals.py allow | deny     |
      |                                   |<--------------------------------|
      |                                   |  the session runs again         |
```

## Prerequisites

- An AWS account set up for Claude Managed Agents, as
  [Set up permissions and prerequisites](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-account-setup.html)
  describes. The demo below reads the outputs of the stack that the guide's `cma-account.yaml`
  template creates.
- Credentials for an IAM role with the `ClaudeManagedAgentsCaller` policy from that guide.
- Python 3 and `boto3`:

  ```bash
  pip install -r requirements.txt
  ```

Tested on 8 December 2026 against the preview in US West (Oregon), with Python 3.12 and
boto3 1.39.4.

## Use it

1. List what is waiting. This only reads.

   ```bash
   python3 lightweight/approvals.py --region us-west-2
   ```

   ```text
   sesn_EXAMPLE1111  agent: agent_EXAMPLE2222  title: approval demo  waiting: 12 min
     sevt_EXAMPLE3333  bash: df -h /mnt/workspace

   1 tool call(s) waiting for a person in us-west-2.
   Answer one with: approvals.py allow|deny SESSION_ID EVENT_ID
   ```

2. Read the tool call, then allow it or deny it. A deny can carry a message that the agent sees.

   ```bash
   python3 lightweight/approvals.py allow SESSION_ID EVENT_ID
   python3 lightweight/approvals.py deny SESSION_ID EVENT_ID --message "The purchase order is not signed"
   ```

   The script checks that the call is still waiting before it answers, so a call can't be
   answered twice.

The Region comes from `--region`, `AWS_REGION`, or your profile.

## Try it with a demo session

`start_waiting_session.py` creates a small agent whose `bash` tool is set to `always_ask`, starts
a session, sends one message that needs `bash`, and exits. The session then waits.

```bash
python3 lightweight/start_waiting_session.py --stack YOUR_STACK_NAME
python3 lightweight/approvals.py
python3 lightweight/approvals.py allow SESSION_ID EVENT_ID
```

`--stack` reads `SessionRoleArn` and `RuntimeArn` from the stack's outputs, which needs
`cloudformation:DescribeStacks`. Without that permission, pass `--session-role-arn` and
`--runtime-arn` yourself.

## Permissions

The script was tested with the `ClaudeManagedAgentsCaller` policy. `approvals.py` itself calls
three routes: list sessions, list a session's events, and send an event. An approver that should
do nothing else needs only their IAM actions, which
[Security and IAM roles](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-security.html)
lists: `bedrock:ListAnthropicSessions`, `bedrock:GetAnthropicSessionEvents`, and
`bedrock:SendAnthropicSessionEvents`. A policy with only those three was not tested here.

## What the script leaves alone

- **Calls the service already allowed.** A coordinator session can go idle with `requires_action`
  while a called agent's allowed tool runs (see
  [Preview availability and limitations](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-limitations.html)).
  Those need no answer.
- **Custom tool calls.** They need a result from your application, not a yes or no.
- **Archived and running sessions.**

## Tests

The tests cover the part that decides what is waiting. They make no AWS calls.

```bash
pip install pytest
python3 -m pytest tests
```

## Clean up

The script creates nothing. To remove the demo session and agent:

```bash
python3 lightweight/start_waiting_session.py --cleanup SESSION_ID AGENT_ID
```

This deletes the session and archives the agent.

## Cost

`approvals.py` only makes API requests. A demo session calls a model on Amazon Bedrock and runs
its tool on Amazon Bedrock AgentCore Runtime. See the Charges section of the
[Claude Managed Agents overview](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock.html).
