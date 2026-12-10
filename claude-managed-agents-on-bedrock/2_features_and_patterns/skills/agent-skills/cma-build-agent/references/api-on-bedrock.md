# The CMA API on Amazon Bedrock

Facts from the CMA on Bedrock user guide and real calls with `anthropic` 2.17.0, as of 2026-12-06.

## Endpoint, signing and headers

| What | Value |
|---|---|
| Base URL | `https://bedrock.<region>.amazonaws.com/anthropic/v1` |
| Regions | us-east-1, us-east-2, us-west-2, ca-central-1, sa-east-1, eu-central-1, eu-west-1, eu-west-2, eu-north-1, ap-south-1, ap-northeast-2, ap-southeast-1, ap-southeast-2, ap-northeast-1 |
| Signing | SigV4, service `bedrock`, the endpoint's Region. IAM role credentials only. |
| `anthropic-beta` | `managed-agents-2026-04-01`, required |
| `anthropic-version` | `2023-06-01` in the docs; the SDK sends its own value and the service accepts it |
| `anthropic-workspace-id` | Optional. The Bedrock project ID or ARN. Without it, requests go to the `default` project. |

## The SDK

```python
from anthropic import AnthropicBedrock, APIConnectionError, APIStatusError
client = AnthropicBedrock(aws_region="us-east-1")   # signs with the boto3 credential chain (AWS_PROFILE)
once = client.with_options(max_retries=0)           # for creates and sends
```

- 2.16.0 is the first release that reaches CMA on Bedrock. Pin `anthropic[bedrock]==2.17.0`; the extra installs boto3.
- Resources: `beta.agents` (`create`, `retrieve`, `update`, `list`, `archive`, `versions`), `beta.sessions`
  (`create`, `retrieve`, `update`, `list`, `archive`, `delete`), `beta.sessions.events` (`send`, `list`, `stream`),
  `beta.sessions.threads` (`list`, `retrieve`, and `threads.events.list(thread_id, session_id=...)`),
  `beta.memory_stores`.
- Lists auto-page when you iterate them. `agents.list(include_archived=True)` also returns archived agents.
- Request IDs: the SDK's `_request_id` and `APIStatusError.request_id` are `None` on Bedrock, because the service
  sends `x-request-id` and `x-amzn-requestid`. The ID is inside the error message: `(request_id: req_...)`. For
  a successful call, use `client.beta.agents.with_raw_response.list().headers["x-amzn-requestid"]`.
- The self-hosted attachment route has no method. Call it as `client.post(f"/v1/sessions/{id}/bedrock/attachment",
  body={...}, cast_to=object, options={"headers": {"anthropic-beta": "managed-agents-2026-04-01"},
  "qualifiers": {"bedrock": "true"}})`. `qualifiers` is an SDK internal, so keep the version pinned.
- For a project other than `default`, pass `default_headers={"anthropic-workspace-id": "<project id>"}`.

## How it differs from Anthropic's Managed Agents API

| Area | On Bedrock |
|---|---|
| Authentication | SigV4 with an IAM role. No API key. |
| Environments | No environments API. `environment_id` is an AgentCore Runtime ARN, a runtime endpoint ARN, or `<project ARN>/anthropic-self-hosted`. |
| Role | Every agent has one session role: `execution_identity: {"type": "aws_role", "role_arn": ...}`. `allowed_role_arns` is refused. |
| Model | An inference profile ID such as `us.anthropic.claude-sonnet-5-5`. Bare names, unprefixed model IDs, profile ARNs and `inference_geo` are refused. |
| MCP servers | Only `aws_agentcore_gateway` entries. `url` servers are refused. |
| Skills | `sandbox_path` (a folder in the tool runner) and `s3_mount` (an S3 folder). Stored skills (`custom`, `anthropic`) and the skills API are not available. |
| Session resources | `memory_store`, `sandbox_path`, `s3_mount`, `s3_object`, only at create. `file` and `github_repository` are refused. |
| Web tools | A `configs` entry naming `web_fetch` or `web_search` is refused (400 `feature_unsupported_on_platform`). Use the Web Search Tool on an AgentCore Gateway. |
| Not available | Files API, vaults (`vault_ids`), session budgets (`budget`), outcomes (`user.define_outcome`), scheduled deployments, webhooks, newer multi-agent types. |
| Unknown fields | Refused with 400, where Anthropic's API may ignore them. A repeated field is refused too. |
| Added fields | `resource_arn` and `created_by` on agents, sessions and memory stores; `execution_identity`, `role_arn` and `working_directory` on sessions. |
| Creates | Not idempotent. A repeated create makes a second resource. |

When you upgrade the SDK, check that it doesn't start sending fields Bedrock refuses.

## IDs, lists and limits

- ID prefixes: `agent_`, `sesn_`, `sthr_` (thread), `sevt_` (event), `memstore_`, `mem_`, `memver_`. Treat IDs and
  page tokens as opaque. A page token expires after 24 hours.
- Agents, sessions and memory stores list 1 to 100 per page. Events list 1 to 1,000 per page.
- Request body 2 MiB. System prompt 100,000 characters. 256 tools and 20 MCP servers per agent. 16 metadata
  pairs. 50 `initial_events`. 1,000 events per send.
- Rate limits per account and Region, per minute: 60 for session creates, sends, interrupts and deletes, other
  session writes, agent writes, and memory writes. 600 for reads. A 429 carries `Retry-After: 1`.

## Retries

- Safe to retry: 429 (after `retry-after`), 503, 529, and 500 with `overloaded, shedding load`. These changed nothing.
- `x-should-retry: true` changed nothing. `false` means don't retry as is.
- A 500 on `POST /sessions/{id}/events`: list the events first; they may be stored.
- A lost create response: list agents or sessions before you create again.
