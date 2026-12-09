# Improve an agent with an eval loop

This example runs one round of an eval-driven improvement loop for a Claude Managed Agents (CMA) agent on Amazon Bedrock.
Run it to learn how to measure a change to an agent before you ship it. The agent is a due diligence analyst. It
answers questions about Corvane Systems, a fictional company, from a dataroom it reads only through custom tools. Each
question hides a trap, such as a figure that finance contradicts or a metric the dataroom can't support.

```
run v1 (5 reps) --+--> feedback: LLM reviewer + [1] your ratings --> evals: generated, [2] you approve, frozen
run v1b (control) |                                                          |
                  +--> gate v1, gate v1b <-----------------------------------+
                         |
                     diagnose (train runs only) --> change (Claude Code, one change, guards)
                                                         |
                       run v2 --> gate v2 --> compare v1 v2 --control v1b --> [3] you approve --> promote
```

[1], [2] and [3] are your decisions: rate train runs in `feedback/human.jsonl`, edit the generated suite before
`evals --freeze`, and run `promote` once `compare` has passed. An answer key that no agent in the loop sees grades
every run. The gate runs 31 tasks 5 times (24 train, 7 held-out test) beside a no-change control. "No improvement" is
a valid result: `compare` exits 1 and `promote` refuses.

## Prerequisites

- The account stack from [0_quickstart/account-setup](../../0_quickstart/account-setup/README.md): `RUNTIME_ARN` and
  `SESSION_ROLE_ARN`, plus `AWS_REGION` (us-east-1 here). `AWS_PROFILE` needs `ClaudeManagedAgentsCaller` and
  `bedrock:InvokeModel` and `InvokeModelWithResponseStream` on `us.anthropic.claude-sonnet-5-5` and its foundation
  models. The caller policy covers CMA only.
- Python 3.10 or later and `pip install -r requirements.txt` (`anthropic[bedrock]==2.17.0`).
- Claude Code with Bedrock access to its model (also `ListInferenceProfiles` and `GetInferenceProfile`), and model
  access in your Region to Haiku 5.5 (the agent), Sonnet 5.5 (reviewer, eval generator, judge) and Opus 5.5 (Claude
  Code).

## Run

```bash
python3 loop.py run      --harness agent/harness/v1 --label v1 --reps 5     # 155 sessions, about 18 minutes
python3 loop.py run      --harness agent/harness/v1 --label v1b --reps 5    # the control: v1 again
python3 loop.py feedback --label v1                    # an LLM reviewer per train task: feedback/llm-v1.jsonl
python3 loop.py evals    --label v1                    # writes evals/suite.draft.json: read it, edit it
python3 loop.py evals    --freeze                      # evals/suite.json and its sha256
python3 loop.py gate     --label v1                    # the baseline score
python3 loop.py gate     --label v1b                   # one loop command per label at a time
python3 loop.py diagnose --label v1                    # runs/v1/diagnosis/diagnosis.md
python3 loop.py change   --label v1 --to agent/harness/v3   # agent/harness/v2 is already in the repo
python3 loop.py run      --harness agent/harness/v3 --label v3 --reps 5
python3 loop.py gate     --label v3
python3 loop.py compare  v1 v3 --control v1b           # exits 1 if the gate fails
python3 loop.py promote  v3 --baseline v1              # refuses unless compare passed
python3 loop.py export   v3                            # optional: a redacted copy of the round in output/
python3 -m unittest test_graders                       # offline, no AWS calls
```

Options go before the subcommand: `--model` (default Haiku 5.5), `--agent-name`, `--profile`, `--region` and
`--writes-per-minute` (default 50; the docs allow 60). `run` stops at `--budget-usd` (default 10) and interrupts a
session past `--session-cap-usd` (0.50; Bedrock has no session budget). `--retry-failed` reruns infrastructure
failures. `change` runs `claude -p --bare` in a scratch folder, allowed to read and to edit `harness/system.md` and
`harness/tools.json`, with `--coder-budget-usd` (default 3) and `--coder-model` (an ID or alias). The loop writes
`runs/`, `evals/`, `feedback/llm-*.jsonl` and `output/`, all git-ignored. To use another coding agent, `stage-train`
writes what it may see and `guards` checks its result.

## Expected output

```
21:44:53  v1: 155 sessions (31 tasks x 5 reps), harness agent/harness/v1 (df429924b666), model us.anthropic. ...
21:45:04    T01 r1: end_turn, {"value": "25.7", "status": "derived"}, $0.0006, 11.3s
...
22:03:09  v1: done. 155 sessions, 0 failed to run, $0.288 in all runs ($0.0019 a session). ...
test  score: answer key 0.629, generated suite 0.6, gate (both) 0.571  (35 graded runs of 7 tasks; ...)
train gate 0.942 (control 0.9) -> 1.0; answer key 0.942 -> 1.0; suite 0.942 -> 1.0
test  gate 0.571 (control 0.714) -> 0.971; answer key 0.629 -> 1.0; suite 0.6 -> 0.971
test gain +0.400, control spread 0.143; cost per run $0.0019 -> $0.0019

GATE PASSED
```

Run on 2026-12-07, us-east-1, Haiku 5.5 as the agent, anthropic[bedrock]==2.17.0. Your scores will differ.

## Cost

One round cost about $5.55 (estimated from token usage and `prices.py`): `run` $0.87, `feedback` $1.42, `evals` $0.23,
`gate` $2.59, `diagnose` $0.26, `change` $0.17. Rubric judge calls are half of it.

## Clean up

Each session is deleted once saved. `python3 loop.py clean` deletes the sessions that `runs/sessions.jsonl` lists as
created and not deleted, in this account and Region, interrupting them first. It lists other sessions of the agent and
leaves them, because they may be someone else's. A create that no lookup finds within 15 seconds is marked abandoned,
and every later `clean` looks for it again. `clean --archive-agent` archives the agent. Agents can't be deleted, and
`promote` adds a version that stays.

## How it works

- The agent is `agent/harness/v1/`: a two-sentence prompt, the built-in toolset and custom tools `list_files`,
  `read_file` and `submit_answer`. The `Tools` class in `loop.py` answers them from `agent/dataroom/` and runs
  `checks.py` on your machine. `graders.py` grades from `answers/answers.json`. Candidates run as
  `agent_with_overrides`, so scoring changes nothing.
- `compare` passes a candidate only if the test gain beats the control's spread and is at least +0.10, no task drops
  by more than 0.4, cost per run stays within 1.5x, the guards pass, and all three labels used the same frozen suite.
- The guards read files and never run them. The change may touch only `system.md` and a tool's `description` in
  `tools.json`, and may not use answer values, dataroom file names or `agent/forbidden.txt` strings.
- To use your own agent, replace `agent/harness/v1/`, `agent/tasks.json` (15 to 40 tasks with `id`, `question`, `tags`
  and `split`), `answers/answers.json` (write it from your data before the first run), `agent/dataroom/` with `Tools`,
  `feedback/human.jsonl` (canned here) and `agent/forbidden.txt`.

## Limits

- The guards, graders and `Tools` assume a `submit_answer` tool with `value`, `status`, `sources` and `explanation`.
  Not tried on another agent.
- The built-in `grep` and `bash` don't see the dataroom. The diagnosis flags this and the gate can't see it. The fix
  is yours, in `Tools` or the toolset.
- The test traps were chosen after probing v1, and v1 and v1b scored 0.571 and 0.714 on test. Read the gain as
  directional. The rubric judge sees only the question and the answer and failed 5 correct T16 runs.
- Not run: CloudWatch and X-Ray traces ([observe-a-session](../../4_manage_and_operate/observe-a-session/README.md)),
  AgentCore Evaluations, other agent models, a second change round, and rolling back a promotion (pin version 1:
  [agents-as-code](../../4_manage_and_operate/agents-as-code/README.md)).

The loop follows the steps of
[Build an Agent Improvement Loop with Traces, Evals, and Codex](https://github.com/openai/openai-cookbook/blob/main/examples/agents_sdk/agent_improvement_loop.ipynb)
(OpenAI Cookbook, MIT License). No code is copied.
