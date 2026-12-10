# Gotchas to code in

Behaviors of CMA on Bedrock that break scripts, each seen in real runs or stated in the user guide as of
2026-12-06. Each entry says what happens, then what to code in.

## Sessions, state and streaming

- Files in `/mnt/workspace` are gone after the runtime's idle timeout (15 minutes in the setup template). The next turn gets a new, empty container.
  **Do:** Keep what later turns need in an S3 folder (`s3_mount`), a memory store, or your app. Don't pause a session for long between steps that share files.
- A running session can't be deleted or archived.
  **Do:** Interrupt, wait for idle, then delete.
- An AgentCore container lives 8 hours from start. A call still running then can rerun from the start.
  **Do:** Make long commands safe to run twice, or checkpoint to S3.
- The stream closes after 10 minutes with no event, even mid-turn. TLS-inspecting proxies can hold it.
  **Do:** Reopen the stream first, then catch up from `events.list` and skip IDs you've seen. Fall back to polling the list.
- A subagent's tool calls appear only in its thread's events.
  **Do:** Read `threads.list` and each thread's events for transcripts and debugging.
- A coordinator can go idle with `requires_action` for an allowed subagent call, then resume.
  **Do:** Don't answer calls whose `evaluated_permission` is `allow`; keep reading.
- Each partial answer to `requires_action` brings a new idle that lists the calls still waiting.
  **Do:** Keep a set of answered call IDs.

## Tools

- `bash` stops after 2 minutes unless the model sets `timeout_ms`. 8 hours is the cap.
  **Do:** Put "Set `timeout_ms` for commands that take more than 2 minutes" in the system prompt. Check `is_error` on tool results.
- `memory_write` and `memory_delete` are refused for a memory the thread hasn't read.
  **Do:** Have the agent read a memory before it changes it.
- `read` gives the model about 110,000 characters of a file; `read` and `glob` refuse paths outside the working directory.
  **Do:** Split big files. Use `bash` for paths like `/tmp`. Mount skills under `/mnt/workspace`.
- No `web_fetch` or `web_search`. MCP only through an AgentCore Gateway.
  **Do:** Use the Web Search Tool on a gateway.
- S3 mounts store whole objects: `mv`, `sed -i`, `git`, appends and in-place saves fail on them.
  **Do:** Build files in the working directory, then `cp` them in.
- Subagent threads share one tool runner and its paths.
  **Do:** A folder per call. Give subagents only the tools they need.

## Cost

- With no permission policy, tools use `auto`: each checked call runs a hidden review by another model. Its tokens count in session `usage` but appear in no event.
  **Do:** Always set `permission_policy`. Total cost from session `usage`, not from summed `span.model_request_end` events.
- There's no session budget (`budget` is refused).
  **Do:** Total `usage` after each turn and send `user.interrupt` at your limit, with margin.
- The first model request over 200,000 tokens loses the prompt cache and writes it again.
  **Do:** Keep sessions short; start a new session with a summary before 200,000 tokens.

## Models and replies

- Sonnet 5.5 answered some short English numeric tasks in Chinese or Japanese.
  **Do:** Name the reply language in the system prompt, and check it in your tests.
- `model` must be an inference profile ID; the prefix sets where calls run.
  **Do:** Take the full ID (`us.anthropic...`) as a parameter.
- Claude Fable runs only when the account's data retention mode is `aws_review`, which covers every Bedrock call in the Region.
  **Do:** Default to Sonnet or Opus. Ask the user before you rely on Fable.
- A refusal ends `end_turn` with `stop_details.type == "refusal"`. A guardrail block ends `end_turn` with the blocked text.
  **Do:** Check `stop_details` and the reply, not only the stop reason.

## Setup and identity

- The session role must allow the session's project in its `bedrock:InvokeModel` policy, or every turn fails with `model_request_failed_error`.
  **Do:** Use `project/*`, or list each project including `project/default`.
- The session role needs the tag `ManagedAgentsExecutionRole=enabled`. An untagged role passes agent create, then fails session create.
  **Do:** Check the tag in setup.
- Only IAM role credentials work. IAM users and root get 403; Bedrock API keys get 401.
  **Do:** Check `aws sts get-caller-identity` shows `assumed-role`.
- Any command can read the tool runner role's credentials, and in public network mode reach any host.
  **Do:** Give that role nothing the agent shouldn't have. Put secrets behind an AgentCore Gateway or Lambda.
- A role-only agent update makes no new version, and sessions pinned to an old version run as the new role.
  **Do:** Treat the role as unversioned.

## Writing the script

- Creates aren't idempotent, and the SDK retries some failures by itself.
  **Do:** `client.with_options(max_retries=0)` for creates and sends. List before you retry a create.
- Agents can't be deleted (`DELETE /agents/{id}` returns 403), only archived. Archived agents are hidden from `agents.list`.
  **Do:** Reuse an agent whose live settings match; update only one your code made (mark it in `metadata`). Archive
  at the end. Pass `include_archived=True` to see archived agents.
- Error bodies vary: some routes answer 404 in XML, and a missing `anthropic-beta` gives different errors on different routes.
  **Do:** Don't assume a JSON body. Log the status, request ID and raw body.
- The SDK's request ID fields are empty on Bedrock.
  **Do:** Read `x-amzn-requestid` from `with_raw_response`, or the ID in the error message.

## Self-hosted runner

- Self-hosted runner credentials from an assumed profile last one hour. A replacement runner reruns an in-flight command, and the history shows one clean result.
  **Do:** Keep self-hosted sessions under an hour, and make commands idempotent.
