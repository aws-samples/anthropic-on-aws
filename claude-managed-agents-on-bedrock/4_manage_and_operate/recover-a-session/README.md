# Recover a session

A Claude Managed Agents (CMA) session lives in the service. Your app's connection to it, the container its tools run in, and
the runner that connects a self-hosted machine all come and go. This example breaks each one on purpose on Amazon
Bedrock, shows what you see, and shows the fix. Run it before you put an app in front of CMA.

## Prerequisites

- The account setup in [0_quickstart/account-setup](../../0_quickstart/account-setup/) and a profile for a role with
  the `ClaudeManagedAgentsCaller` policy, as in [first-agent](../../0_quickstart/first-agent/).
- `AWS_REGION` (default `us-east-1`), `SESSION_ROLE_ARN` and `RUNTIME_ARN` from the account stack. `CMA_MODEL`
  overrides the model (default `us.anthropic.claude-sonnet-5-5`).
- For `self_hosted_replace.py` only: Docker, the tool runner image built as in the
  [self-hosted guide](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-self-hosted.html)
  (`cma-tool-runner-local`), `SELF_HOSTED_ROLE_ARN`, and a caller allowed `sts:AssumeRole` on that role.

## Run

```bash
pip install -r requirements.txt
python stream_drop.py                        # about 25 s
python find_before_retry.py                  # about 40 s
python test_pace.py                          # offline, no AWS calls
python files_vs_conversation.py --wait 960   # about 17 minutes
python self_hosted_replace.py                # about 75 s, writes both runner logs to output/
```

Each script prints a header (UTC time, Region, model, SDK version) and exits 1 if a turn ends any way but `end_turn`
without a refusal, or if its own check fails. The runner logs in `output/` are git-ignored, and the script replaces any
`cmat_...` token in them with `cmat_REDACTED`.

## Expected output

```
21:52:34     9.1s  --- stream closed mid-turn; waiting 10 s while the turn goes on
21:52:50    24.9s  --- check: 29 events in the session, 29 printed, 0 missing, 0 printed twice, same order: True
21:52:50    24.9s  caught up 9 event(s) from the list; the reopened stream repeated 0 event(s) we already had (skipped)
...
21:53:04     1.2s  found 1 session(s) for run-89faa9e3943e: ['sesn_01kpy4gASTudyzyFy43EfHEHt8KS']. Reuse it; no second create.
21:53:35    32.5s  read timeout 0.15s: 1 request sent, answer lost, 1 session(s) exist ['sesn_018YXBu816gTDpVhb9MP6auU3bCH']
21:53:37    34.4s  the SDK sent the create 2 times (x-stainless-retry-count ['0', '1']); answer lost; 2 session(s) exist ...
...
7/7 passed
...
22:27:19     5.6s  --- idle for 960 s (the runtime stops an idle container after 900 s)
22:43:29   975.1s  agent.message: From memory, the note said: "ticket 4817 approved by Dana". Now I'll run the command.
22:43:29   975.7s  user.tool_result: cat: /mnt/workspace/notes.txt: No such file or directory ...
...
21:54:08    12.2s  --- killed runner A (...) 8 s into the command; waiting 20 s
21:55:11    75.6s  runner A log: ran tool calls ['sevt_...']
21:55:11    75.6s  runner B log: ran tool calls ['sevt_...']
```

Run on 2026-12-07 in `us-east-1` with `us.anthropic.claude-sonnet-5-5` and `anthropic[bedrock]==2.17.0`.

## Cost

The four live runs used 32 input, 1,067 output and 11,255 cache-read tokens on Sonnet 5.5, plus cache writes that the
summary line doesn't show. That is a few cents at Amazon Bedrock's list price (an estimate). `find_before_retry.py`
sends no messages, so it uses no tokens.

## Clean up

Each script deletes the sessions it made in `finally`, after an interrupt if one is still running, and prints
`LEFT BEHIND` for any it couldn't delete. Delete those by hand. `find_before_retry.py` also looks up every run ID it
used, so a session whose create answer was lost is deleted too. `self_hosted_replace.py` stops both runner containers
in its own `finally`. If you killed it, run `docker stop` on the containers named
`cma-examples-recover-a-session-runner-...`.

The agent `cma-examples-recover-a-session` stays for the next run. A run reuses it only if its live settings match this
example's, and otherwise creates its own with a random suffix and leaves the other agent unchanged. Agents can't be
deleted, only archived. Archive it only if you created it.

## How it works

- `stream_drop.py`: a reopened stream sends only new events. Reopen it first, then list events from the last one you
  saw (`created_at_gte` its `processed_at`, which includes it), and skip IDs you have handled. With no event yet, list
  all. With earlier turns, skip their IDs too. `common.run_turn` does this. The service closes a stream with no event
  for 10 minutes, even mid-turn, and the same reconnect handles it.
- `find_before_retry.py`: creates aren't idempotent, and the SDK retries timeouts twice by default. Keep SDK retries
  off for creates and sends (`client.with_options(max_retries=0)`), put a run ID in `title` and `metadata`, and call
  `sessions.list(created_by_me=True, created_at_gte=...)` before you create again. List items have no `metadata`.
- `pace.py` needs only the SDK, so you can copy it. The service allows 60 writes a minute per group (creates, sends,
  interrupts and deletes, other session writes, agent writes, memory writes) per account and Region, and 600 reads.
  The limiter spaces writes about 1 s apart and retries only answers that stored nothing: 429, 503, 529, a 500 whose
  message is exactly `overloaded, shedding load`, or `x-should-retry: true`.
- `files_vs_conversation.py`: after 960 s idle the agent remembers the note and `/mnt/workspace` is empty. Write what
  later turns need to an S3 folder per session (`s3_mount`, `{session_id}` in the URI), a memory store or your app.
  The idle timeout counts from the end of a turn. A session waiting on a tool confirmation is still in its turn.
- `self_hosted_replace.py`: a new activation makes the old runner stale. The new runner runs the pending tool call again
  from the start, and the history shows one result. Make commands safe to run twice, and keep both runners' logs.

## Limits

- Nothing in the events says a container was replaced. Its hostname and boot ID can repeat, so don't detect a new
  container by them (observed 2026-12-06 and 12-07, not in the docs).
- Not run: a real 429 (the limit is shared by the account), the stream's 10-minute close, and the 8-hour container
  limit (`maxLifetime` 28800 on our runtime), after which a running call can rerun in a new container.
- Not run: an AgentCore Runtime container lost mid-call (earlier testing saw an error result there, not a rerun), S3
  mounts (our runtime has none), and a caller with only the `ClaudeManagedAgentsCaller` policy (we used an admin role).
- The rerun after a runner is replaced is observed 2026-12-06 and 12-07, not in the docs, which say only that calls wait
  for the new runner.
- The timeouts in `find_before_retry.py` (50, 100 and 150 ms) depend on the network path. They show the risk.
- `self_hosted_replace.py` calls the attachment route with `client.post(..., options={"qualifiers": ...})`, which
  relies on SDK internals until the SDK has a method.
