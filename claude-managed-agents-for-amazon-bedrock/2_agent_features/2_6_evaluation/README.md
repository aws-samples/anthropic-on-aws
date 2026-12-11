# 2.6 Evaluation

Score a session with the built-in evaluators of Amazon Bedrock AgentCore Evaluations: whether the agent reached the user's goal, how helpful its replies were, whether it chose the right tools, and whether it called them in the order you expect.

## How it works

AgentCore Evaluations requires OpenTelemetry spans, however Claude Managed Agents for Amazon Bedrock writes no spans for a session. So [`spans.py`](spans.py) reads the session's events and writes them as spans in the form a Strands agent's spans take, which AgentCore knows how to read. [`evaluation.py`](evaluation.py) sends the spans in the request to the `Evaluate` API, so nothing is written to CloudWatch and nothing is deployed.

| File | What it is |
|---|---|
| `evaluation.py` | Scores one session with the evaluators you name and prints each score and the judge's explanation. |
| `spans.py` | Reads one session and prints its spans. `evaluation.py` uses it. |

Evaluators are defined at the beginning of [`evaluation.py`](evaluation.py#L33)

## Run it

From `2_agent_features/`, with the main stack deployed:

```bash
uv run 2_6_evaluation/evaluation.py                 # runs a short session, then scores it
```

Note that the evaluator uses the `session()` context manager and runs the evaluation before the session ends. You are able to run evaluation on a previous session. Just need to make sure the session is still live. 

```bash
uv run 2_6_evaluation/evaluation.py sesn_01...      # scores a session you already ran
```

If you want to save the span: 

```bash
uv run 2_6_evaluation/spans.py sesn_01... > spans.json  
``` 
