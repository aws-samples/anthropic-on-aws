# 2.5 Session storage

AgentCore stops an idle session's container after the runtime's idle timeout, and the session's next turn starts in a new container. Without session storage, everything the agent wrote is gone. With it, AgentCore keeps a storage volume for the session and mounts it in every container the session gets, so the files are back.

## How it works

Session storage is a setting on the AgentCore Runtime, not on the agent or the session. The main stack has two runtimes that differ only in it ([`infra/lib/features-stack.ts`](../infra/lib/features-stack.ts)):

```ts
platformVersion: 'V2',
filesystemConfigurations: [{ sessionStorage: { mountPath: '/mnt/workspace' } }],
```

`/mnt/workspace` is the working directory of a session that names none. AgentCore keeps session storage per runtime session, and Claude Managed Agents for Amazon Bedrock uses one runtime session for the whole life of a session, so every container a session gets sees the same files.

The sample runs the same session on both runtimes at once:

| | Runtime with session storage | Control runtime |
|---|---|---|
| Turn 1 | Writes an 8 MiB file with bash, a file with the `write` tool, and a marker to `/tmp` | The same |
| Wait | About 7.5 minutes, until AgentCore has stopped the idle container | The same |
| Turn 2: the `/tmp` marker | Gone: the container was replaced | Gone |
| Turn 2: the files | Back, with the same checksum | Gone |

## Run it

From `2_agent_features/`, with the main stack deployed:

```bash
uv run 2_5_session_storage/session_storage.py
```

It takes about 8 minutes, most of it the wait, and passes when its last line says `PASS: 8/8 checks passed`. The checks read the commands' output from the tool results, not what the agent says.

## Good to know

- **Why the wait is long.** The tool runner tells AgentCore it is busy for as long as the session holds a turn lease, up to five minutes, and the lease outlives the turn. AgentCore doesn't stop a busy container, so the idle timeout (60 s in this section) starts only when the lease runs out.
- **What it doesn't keep.** Anything outside the mount path, such as `/tmp`, packages a command installed, and running processes.
- **What deletes it.** Updating the runtime, for example to a new image, wipes every session's storage. Storage is also deleted after 14 days with no invocation.
- **Writes are asynchronous.** They are copied out in the background and flushed when the container shuts down cleanly. A container that dies without that can lose its latest writes.
- **It belongs to one session.** For files that must outlive the session, or that other sessions and systems read, use S3: see [2.9](../2_9_s3/).
- **The mount is `ext4`, owned by root with mode 755.** The tools' user 65534 can still write to it: session storage keeps permissions but doesn't enforce them.
