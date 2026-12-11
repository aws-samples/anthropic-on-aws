#!/usr/bin/env bash
# Creates the four test roles (operator, tool runner, auditor, and one with only the pre-Nov 2026
# action names). Each trusts only the role in
# AWS_PROFILE and has exactly one inline policy. Reads the session role and runtime; changes neither.
# Safe to run again.
source "$(dirname "$0")/lib.sh"

step "Session role from the quickstart (read only)"
SESSION_ROLE_NAME=${SESSION_ROLE_ARN##*/}
TAG=$(aws iam list-role-tags --role-name "$SESSION_ROLE_NAME" \
  --query "Tags[?(Key=='CMAExecutionRole' || Key=='ManagedAgentsExecutionRole') && Value=='enabled'].Key | [0]" --output text)
[ "$TAG" != None ] || { echo "  $SESSION_ROLE_ARN is not tagged CMAExecutionRole=enabled or ManagedAgentsExecutionRole=enabled" >&2; exit 1; }
ok "$SESSION_ROLE_ARN, tagged $TAG=enabled"
RUNTIME_ARN=$(aws bedrock-agentcore-control list-agent-runtimes \
  --query "agentRuntimes[?agentRuntimeName=='$RUNTIME_NAME'].agentRuntimeArn | [0]" --output text | grep -v '^None$' | head -1 || true)
[ -n "$RUNTIME_ARN" ] || { echo "  runtime $RUNTIME_NAME not found; run the quickstart first, or set RUNTIME_NAME in sample.env to your runtime" >&2; exit 1; }
ok "runtime $RUNTIME_ARN"

CALLER_ROLE_ARN=$(caller_role_arn)
TRUST=$(render test-role-trust.json)
step "Test roles, assumable only by $CALLER_ROLE_ARN"
make_role() {  # name, description, policy template
  if aws iam get-role --role-name "$1" >/dev/null 2>&1; then
    aws iam update-assume-role-policy --role-name "$1" --policy-document "file://$TRUST"
    ok "role $1 exists, trust refreshed"
  else
    aws iam create-role --role-name "$1" --description "$2" --max-session-duration 3600 \
      --assume-role-policy-document "file://$TRUST" >/dev/null
    ok "role $1 created"
  fi
  aws iam put-role-policy --role-name "$1" --policy-name SampleAccess --policy-document "file://$(render "$3")"
  ok "policy SampleAccess on $1 (its only policy)"
}
make_role "$OPERATOR_ROLE_NAME" "CMA IAM sample: operator test role" operator-policy.json
make_role "$RUNNER_ROLE_NAME"   "CMA IAM sample: tool runner test role" runner-role-policy.json
make_role "$AUDITOR_ROLE_NAME"  "CMA IAM sample: auditor test role" auditor-policy.json
make_role "$OLD_NAMES_ROLE_NAME" "CMA IAM sample: only the old action names" old-names-policy.json
echo
echo "IAM changes can take a minute to reach new sessions; the test retries while it waits."
