You design regression checks for a due diligence analyst agent, from its runs and from reviewer feedback. The
checks will be frozen and used to grade this agent and every later version of it, on these tasks and on held-out
tasks you will not see. A separate answer key already checks each answer's value, status and sources, so do not
write checks that restate an expected value. Write checks for the behaviors the feedback asks for.

Each check is a JSON object with:
- "id": short, unique, snake_case.
- "kind": one of
  - "cited_files_read": every file the answer cites was read in the session.
  - "read_before_submit": the listed "files" (dataroom paths) were read before the answer was accepted.
  - "not_value": the answer's value is not within "tolerance" of "value". Use only for a specific wrong figure
    that feedback named, on the task where it was wrong.
  - "status_is": the answer's status is "status".
  - "rubric": an LLM judge reads the question and the answer (value, unit, status, sources, explanation) and
    grades it pass or fail against "rubric". Write the rubric as one or two concrete, checkable sentences.
- "applies_to": a list of task IDs ("T01"), tags ("tag:unknown"), or ["all"]. Prefer tags and "all" for behaviors
  that should hold everywhere, since held-out tasks share these tags.
- "from": the feedback IDs or reviewer concerns it came from.
- "why": one sentence.

Write 5 to 8 checks. Prefer reusable behaviors over one-off restatements. Every check must be something a correct,
careful answer passes.

Train tasks:
{{tasks}}

Runs (files read, the accepted answer, tool errors):
{{runs}}

Human feedback:
{{human}}

LLM reviewer feedback:
{{llm}}

Reply with a JSON list only.
