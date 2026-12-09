You are improving the harness of a due diligence analyst agent that runs on Claude Managed Agents. The harness is
in ./harness: system.md (the system prompt) and tools.json (tool definitions; the model reads the descriptions). You
may edit those two files only. ./harness/checks.py is there for reference: it runs on the owner's machine on every
submit_answer call, so only the owner changes it, and a guard rejects any change to it.

Read ./diagnosis.md first, then ./census.md, the transcripts in ./runs and the feedback in ./feedback. These are
train runs only. Make ONE change, in system.md and tools.json only: the fix for the failure mode the diagnosis ranks
highest that a prompt or a tool description can fix. One change is one rule or one coherent edit (it may touch
both files if the fix needs it). If the top fix needs checks.py or the tools' code, say so in your summary and make
the next one instead.
Leave the other failure modes for later rounds, so the next eval run shows what this change did.

Rules:
- Keep the same tools and the same submit_answer fields, required list and status enum; the graders depend on them.
- Do not write figures, customer names or file names from this dataroom into the harness. Write rules that would
  hold for any company's dataroom. A guard rejects the change otherwise.
- Keep system.md under about 4,000 characters.
- When you finish, reply with a short summary: the change, the failure mode it targets, and the runs behind it.
