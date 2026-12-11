#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["anthropic>=2.18", "boto3>=1.40"]
# ///
"""2.6 Evaluation: score a session with the built-in evaluators of Amazon Bedrock AgentCore Evaluations.

    uv run 2_6_evaluation/evaluation.py                  runs a short session, then scores it
    uv run 2_6_evaluation/evaluation.py SESSION_ID       scores a session you already ran

The script turns the session's events into OpenTelemetry spans with spans.py and sends them to
AgentCore's Evaluate API in the request, so nothing is written to CloudWatch and nothing is
deployed. Each evaluator scores at its own level:

    Builtin.Helpfulness                 each turn
    Builtin.GoalSuccessRate             the whole session
    Builtin.ToolSelectionAccuracy       each tool call
    Builtin.TrajectoryExactOrderMatch   the tools called, against the order you expect

It passes when every evaluation ran, whatever the scores. Every evaluator but the trajectory one
calls a model to judge the session, and AgentCore Evaluations charges for each evaluation.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
from features import AGENT_PREFIX, MODEL, TOOLSET, aws_session, cma_client, outputs, session, session_role  # noqa: E402  (also puts common/ on the path)
from cma_helpers import ensure_agent, log, run_turn  # noqa: E402
from spans import session_spans  # noqa: E402

EVALUATORS = ["Builtin.Helpfulness", "Builtin.GoalSuccessRate", "Builtin.ToolSelectionAccuracy",
              "Builtin.TrajectoryExactOrderMatch"]
EXPECTED_TOOLS = ["bash"]  # what the trajectory evaluator compares the session's tool calls with
TASK = ("Use bash to count the words in this sentence, then tell me the number: "
        "'Claude Managed Agents run on Amazon Bedrock in your own account.'")


def evaluate(agentcore, spans, session_id):
    """Sends the spans to each evaluator, pointed at the spans its level needs. Returns how many
    evaluations failed to run."""
    documents = [s for s in spans if "name" in s]  # span documents; the rest are their log records
    trace_ids = list(dict.fromkeys(s["traceId"] for s in documents))
    tool_span_ids = [s["spanId"] for s in documents if s["attributes"].get("gen_ai.operation.name") == "execute_tool"]
    failures = 0
    for evaluator in EVALUATORS:
        request = {"evaluatorId": evaluator, "evaluationInput": {"sessionSpans": spans}}
        if evaluator == "Builtin.ToolSelectionAccuracy":
            if not tool_span_ids:
                print(f"{evaluator}: skipped, the session made no tool calls")
                continue
            request["evaluationTarget"] = {"spanIds": tool_span_ids}
        elif evaluator.startswith("Builtin.Trajectory"):
            request["evaluationReferenceInputs"] = [{
                "context": {"spanContext": {"sessionId": session_id}},
                "expectedTrajectory": {"toolNames": EXPECTED_TOOLS},
            }]
        elif evaluator != "Builtin.GoalSuccessRate":
            request["evaluationTarget"] = {"traceIds": trace_ids}
        try:
            results = agentcore.evaluate(**request).get("evaluationResults", [])
        except agentcore.exceptions.ClientError as error:
            print(f"{evaluator}: {error}")
            failures += 1
            continue
        for result in results:
            if "errorMessage" in result:
                print(f"{evaluator}: error: {result['errorMessage']}")
                failures += 1
            else:
                print(f"{evaluator}: {result.get('value')} ({result.get('label')})\n  {result.get('explanation', '')[:300]}")
    return failures


stack = outputs()
client = cma_client(stack)  # an anthropic.AnthropicBedrock client; every CMA call signs as the caller role
agentcore = aws_session(stack).client("bedrock-agentcore")  # AgentCore Evaluations, signed as the caller role too
if len(sys.argv) > 1:
    session_id = sys.argv[1]
    print(f"\nScoring {session_id}")
    failures = evaluate(agentcore, session_spans(client, session_id), session_id)
else:
    agent = ensure_agent(
        client, f"{AGENT_PREFIX}evaluated",
        model=MODEL,
        execution_identity=session_role(stack),
        system="You are a concise assistant with a Linux workspace. Use your tools when asked.",
        tools=[TOOLSET],
    )
    # The events must still be there when the spans are made, so score before the session is deleted.
    with session(client, agent, stack["RuntimeArn"], title="evaluation: word count") as session_id:
        turn = run_turn(client, session_id, TASK)
        spans = session_spans(client, session_id)
        log(f"{len(spans)} span documents and log records from {session_id}")
        print("\nScores:")
        failures = evaluate(agentcore, spans, session_id)
log(f"{'PASS' if not failures else 'FAIL'}: {len(EVALUATORS)} evaluators, {failures} failed to run")
sys.exit(1 if failures else 0)
