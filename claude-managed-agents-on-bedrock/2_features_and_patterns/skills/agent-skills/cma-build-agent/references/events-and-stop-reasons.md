# Events and stop reasons

List a session's events with `client.beta.sessions.events.list(session_id)` (oldest first) or stream them with
`client.beta.sessions.events.stream(session_id)`. Expect types you don't use, and skip them.

## Events you send

| Event | Shape |
|---|---|
| `user.message` | `{"type": "user.message", "content": [{"type": "text", "text": "..."}]}`. Also `image` and `document` blocks (base64), within the 2 MiB body. A message sent while a turn runs is queued. |
| `user.interrupt` | `{"type": "user.interrupt"}`. Stops the turn. Doesn't undo what tools did. Works even at the send rate limit. |
| `user.tool_confirmation` | `{"type": "user.tool_confirmation", "tool_use_id": "sevt_...", "result": "allow"}`, or `"deny"` with an optional `deny_message`. One per request. |
| `user.custom_tool_result` | `{"type": "user.custom_tool_result", "custom_tool_use_id": "sevt_...", "content": [{"type": "text", "text": "..."}], "is_error": False}` |

## Events the session writes

Items marked "observed 2026-12-06, not in the docs" can change: build no accounting or completion on them. End a turn
on documented events: `session.status_idle` whose stop reason isn't `requires_action`, `session.status_terminated`,
`session.deleted`. Count tokens from `span.model_request_end` or the session's `usage`.

| Event | What it is |
|---|---|
| `session.status_running`, `session.status_idle` | A turn started or stopped. The idle carries `stop_reason` and `stop_details`. |
| `user.message` | Your message, as stored. `sent_by` names the role that sent it. |
| `span.model_request_end` | A model request finished; its tokens are in `model_usage`. Observed 2026-12-06, not in the docs: the field names (`input_tokens`, `output_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`), `is_error`, `model_request_start_id`, and a `span.model_request_start` before it. |
| `agent.thinking` | The model reasoned. No text. |
| `agent.message` | The agent's text, in `content`. |
| `agent.tool_use` | A built-in tool call: `name`, `input`, `evaluated_permission` (`allow`, `ask`, `deny`). `evaluation`: observed 2026-12-06, not in the docs. |
| `user.tool_result` | The tool runner's result: `tool_use_id`, `content`, `is_error`. The service writes one with `is_error: true` if no runner takes the call in 120 s, or the runner is lost. |
| `agent.tool_result` | A result the service wrote: a memory tool's, or a denied or interrupted call's. |
| `agent.custom_tool_use` | A custom tool call: `name`, `input`. The session goes idle until you answer. |
| `agent.mcp_tool_use`, `agent.mcp_tool_result` | An MCP tool call through an AgentCore Gateway, and its result. |
| `session.usage` | Observed 2026-12-06, not in the docs: running totals. The documented place is `sessions.retrieve(id).usage`: token counts, working time and an estimated cost at list price (`input_tokens`, `output_tokens`, `cache_read_input_tokens`, `cache_creation`, `active_seconds`, `list_cost`). `list_cost` counted whole cents in our runs (observed 2026-12-06, not in the docs). |
| `session.error` | Something failed; `error` says what. |
| `session.thread_created`, `session.thread_status_running`, `session.thread_status_idle` | Observed 2026-12-06, not in the docs. A thread started, ran, stopped. The status events come for the agent's own thread too, with no subagents, and the thread idle repeats the session idle's `stop_reason`. End a turn on `session.status_idle` only. |
| `agent.thread_message_sent`, `agent.thread_message_received` | Observed 2026-12-06, not in the docs. Messages between the coordinator and a subagent. |
| `session.status_terminated`, `session.deleted` | The session was archived or failed for good, or deleted. A stream gets it last. |

Events from the agent itself have no `session_thread_id`, or `None`. A subagent's tool calls and messages are
only in its thread's events:
`client.beta.sessions.threads.list(session_id)`, then `client.beta.sessions.threads.events.list(thread_id,
session_id=session_id)`. Event IDs (`sevt_...`) are unique across threads.

## Stop reasons

| `stop_reason.type` | Meaning | Do |
|---|---|---|
| `end_turn` | The agent finished. | Check `stop_details`, then read the reply and tool results. |
| `requires_action` | Calls wait for you. `stop_reason.event_ids` lists them. | Answer each waiting custom tool and each call whose `evaluated_permission` is not `allow`. |
| `retries_exhausted` | A model request failed and won't retry, or the session's S3 folders couldn't be put in place. | Read the `session.error` events. The next event you send tries again. |

`stop_details` is `null` except on a refusal: `{"type": "refusal", "category": "cyber", "explanation": "..."}`. No
tool call in a refused reply runs, and the refused turn stays in the conversation.

## Answering `requires_action`

- After each partial answer the session writes a new `requires_action` idle that lists the calls still waiting.
  Track which call IDs you answered and answer each once.
- The model goes on only after every waiting call has its answer. A confirmed built-in call can start
  running before the other calls are answered.
- A coordinator session can go idle with `requires_action` for a subagent's built-in call that was already
  allowed. It resumes by itself: don't answer calls whose `evaluated_permission` is `allow`.
- While calls wait, the session takes only their answers or `user.interrupt`.

## Streaming

- The stream answers `: connected` at once and sends a `:` comment every 15 seconds. Lines that start with `:` are
  comments; the SDK skips them.
- Open it before you send. It closes after 10 minutes with no event, even mid-turn. On a drop, reopen the stream
  first, then list the events since the last one you saw, and skip IDs you have: listing first leaves a gap. Everything
  the stream sends is also in the list, except partial-text frames.
- Partial text only with `event_deltas[]=agent.message`, best effort.
