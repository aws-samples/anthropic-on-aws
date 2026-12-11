# 2.9 S3

Keep an agent's skills and its work in your own S3 bucket, so they outlast every session and change without a new image. This sample reaches one bucket two ways from one AgentCore Runtime:

| Bucket folder | In the container | How | Who sees it |
|---|---|---|---|
| `skills/` | `/mnt/skills`, **read-only** | **S3 Files**: a file system on the bucket, which AgentCore mounts for every session on the runtime | Every session on the runtime |
| `outputs/<session ID>/` | `/mnt/outputs`, read-write | An **`s3_mount`** resource on the session, which the tool runner mounts with Mountpoint for Amazon S3 | That session only. IAM refuses every other session |

## How it works

### Read: skills through S3 Files

The runtime mounts an S3 Files access point that exposes the bucket's `skills/` folder ([`infra/lib/s3-stack.ts`](../infra/lib/s3-stack.ts)):

```ts
filesystemConfigurations: [{ s3FilesAccessPoint: { accessPointArn: skillsAccessPoint.attrAccessPointArn, mountPath: '/mnt/skills' } }],
```

The agent names the mount as its skills folder. Each folder in it with a `SKILL.md` is a skill:

```json
"skills": [{ "type": "sandbox_path", "path": "/mnt/skills" }]
```

S3 Files copies changes between the bucket and the file system in the background, so a skill you upload to S3 reaches the next session without a new image. The runtime role has `s3files:ClientMount` but not `s3files:ClientWrite`, so the mount is read-only for every command the model runs.

### Write: a session's own folder with `s3_mount`

The session names its folder in `resources` when it is created. The service fills in `{session_id}`:

```json
"resources": [{
  "type": "s3_mount",
  "s3_uri": "s3://<bucket>/outputs/{session_id}/",
  "region": "us-west-2",
  "mount_path": "/mnt/outputs",
  "mount_as": "read_write",
  "is_output": true
}]
```

The tool runner mounts the folder before the session's first tool call, as the runtime role. On a V2 runtime, AgentCore puts the session's ID on that role's credentials as `aws:AgentCoreRuntimeSourceSid`, and the role's policy names it:

```json
{ "Effect": "Allow",
  "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
  "Resource": "arn:aws:s3:::<bucket>/outputs/${aws:AgentCoreRuntimeSourceSid}/*" }
```

So each session reaches its own folder and no other, through the mount or through the S3 API. Every session on a runtime runs as the same role, and the model's commands can read its credentials. IAM is what keeps sessions apart, not the mount.

## Run it

From `2_agent_features/`, with the main stack and the S3 stack deployed:

```bash
(cd infra && npx cdk deploy CmaAgentFeaturesS3)   # about 10 minutes; the NAT gateway is billed by the hour
uv run 2_9_s3/s3_folders.py
```

It takes about 2 minutes and passes when its last line says `PASS: 7/7 checks passed`:

| Step | What it shows |
|---|---|
| 1. Read | Revision 1 of a `ticket-triage` skill, uploaded to S3, reaches the mount. A session triages by it (`TRIAGE rev 1: P1 payments`). A write under `/mnt/skills` fails with `Read-only file system` |
| 2. Write | The same session saved its triage to `/mnt/outputs/triage.md`, and the script reads it from `outputs/<session ID>/triage.md` in the bucket |
| 3. Change | Revision 2 goes to S3, and a new session follows it (`TRIAGE rev 2: P1 payments-eu`), with no new image |
| 4. Isolation | A session that names the first session's folder is refused before the model is called: `session.error` `s3_access_denied_error` at `/mnt/outputs` |

## S3 Files or `s3_mount`?

| | S3 Files | `s3_mount` |
|---|---|---|
| Set on | The runtime: every session gets the same mount | The session (`resources`) or the agent (`skills`) |
| Isolation between sessions | None. Use it for what every session may see, such as skills and reference data | Per session, with `{session_id}` and `aws:AgentCoreRuntimeSourceSid` |
| Network | A VPC: mount targets in your subnets, plus a NAT gateway or endpoints for the tool runner | Any V2 runtime. S3 is reached over the network the runtime already has |
| File semantics | A file system: append, rename and in-place edits work | S3 objects: create, replace and delete whole files. No append, rename, `sed -i` or `git` |
| Image | The stock image | An image with Mountpoint for Amazon S3 ([`image/Dockerfile`](image/Dockerfile)) |

## Good to know

- **Skills straight from S3, without S3 Files.** An agent's `skills` can also name an S3 folder directly, `{"type": "s3_mount", "s3_uri": "s3://<bucket>/skills/", "region": ..., "mount_path": "/mnt/skills"}`, mounted read-only by the tool runner. That needs no VPC. Creating the agent is then checked as `bedrock:CreateAnthropicAgent` on the folder's S3 ARN.
- **Naming a folder is checked on the caller.** Creating a session checks `bedrock:CreateAnthropicSession` on each `s3_mount` folder and `s3_object` file it names, `arn:aws:s3:::<bucket>/<folder>/`. That decides who may name a folder; the runtime role decides what a session can reach. Here the caller may name the first session's folder, and the runtime role still refuses it.
- **Files.** An `s3_object` resource copies one object into the container once, up to 100 MB (250 MB a session). Changes to the copy are never written back.
- **A failed mount ends the turn before the model is called.** The session lists one `session.error` for each entry that failed, and goes idle with `retries_exhausted`. The next event you send tries again.
- **Scripts on a mount don't run directly.** Folders are mounted `noexec`, so a skill's script runs as `bash /mnt/skills/<skill>/script.sh`.
- **Clean-up.** AgentCore releases the runtime's network interfaces some time after the runtime is deleted, so `cdk destroy CmaAgentFeaturesS3` can fail the first time. Wait a few minutes and run it again.
