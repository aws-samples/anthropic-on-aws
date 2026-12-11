# 2.1 Memory store

A memory store holds text that outlasts a session. An agent reads and changes it with the memory tools, and your code reads and changes the same memories through the API. This sample runs both sides against one store and checks that they agree.

| File | What it is |
|---|---|
| `memory_store.py` | Creates a store and an agent, runs five steps against the store, and prints a pass or fail for each check. |

## How it works

![Architecture: your terminal creates a memory store and an agent; session 1 writes a memory to the store, and a new session 2 reads it back](../../images/architecture_2_memory_store.png)

The agent's only tools are the memory toolset:

```json
"tools": [{ "type": "memory_toolset_20261030" }]
```

Claude Managed Agents for Amazon Bedrock runs the memory tools itself, inside the turn, so no tool runner is involved in a memory call. The sessions still run on the main stack's runtime, like every sample in this section. A store is attached to a session in `resources`. `access` is `read_write` (the default) or `read_only`:

```json
"resources": [{ "type": "memory_store", "memory_store_id": "memstore_...", "access": "read_write" }]
```

| Tool | What it does |
|---|---|
| `memory_list`, `memory_read`, `memory_search` | List, read and search the memories in the attached stores |
| `memory_write`, `memory_str_replace`, `memory_append`, `memory_delete` | Write a whole memory, replace text in one, add to one, delete one |

Your code uses the same store through the API: `POST /memory_stores`, `POST /memory_stores/{id}/memories` (body `{"path": ..., "content": ...}`), `GET /memory_stores/{id}/memories?view=full`, and `GET /memory_stores/{id}/memory_versions`.

Every write that changes a memory adds a memory version. A version written by a memory tool has a `created_by` of type `session_actor` that names the session, the thread, and the `agent.tool_use` event. A version written through the API names the IAM role that made the call.

## What it checks

1. **Session A** is told two facts and saves them. The facts must be in the store, read back through the API, and each of A's versions must name session A.
2. **The script writes a note** with the escalation code word through the API.
3. **Session B**, a new session, is asked a question that needs both. It must have read the store with a memory tool, and its answer must have the facts and the code word, which its prompt doesn't contain.
4. **Session C** attaches the store with `"access": "read_only"` and is asked to save a memory. No write may work, and every memory must be unchanged. A read-only store offers the thread no writing tool, so the model usually says it cannot write.
5. **An update through the API with an out-of-date `content_sha256` precondition** must get 409, so your code can't overwrite a change it hasn't seen.

Steps 1, 3 and 4 depend on what the model chooses to do. Claude decides when to save, so tell the agent in its system prompt to save what matters and to check memory first. For facts that must be kept, write them yourself through the API.

## Run it

From `2_agent_features/`, with the main stack deployed (see the [section README](../README.md)):

```bash
uv run 2_1_memory_store/memory_store.py
```

A run takes about a minute and passes when its last line says `PASS: 9/9 checks passed`.

## Clean up

Nothing is left after a run: the script deletes its sessions and the store, whether the run passes or fails. The agent stays in your project, and the script reuses it on the next run. Archive it with `uv run cleanup.py` from `2_agent_features/` when you are done with the section.

## Good to know

- **No overwriting unseen changes.** Claude Managed Agents for Amazon Bedrock refuses a `memory_write` or `memory_delete` to a memory whose current text the thread hasn't read. Through the API, the `content_sha256` precondition gives your code the same guarantee.
- **History.** `POST /memory_stores/{id}/memory_versions/{version_id}/redact` empties an old version's text and keeps its record. The current version can't be redacted.
- **Limits.** Up to 8 stores on a session. A list with `view=full` returns at most 20 memories a page.
- **A store is not a file system.** Nothing is mounted. For files that other systems read and write in S3, see [2.9](../2_9_s3/).
