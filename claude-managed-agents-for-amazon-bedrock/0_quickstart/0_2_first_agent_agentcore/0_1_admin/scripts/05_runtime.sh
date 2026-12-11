#!/usr/bin/env bash
# Step 5. Create the AgentCore Runtime that runs the tool runner image, as the account admin role.
source "$(dirname "$0")/lib.sh"
export AWS_PROFILE="$ADMIN_PROFILE"

IMAGE=$(state_get image_uri)
[ -n "$IMAGE" ] || fail "no image yet; run scripts/04_build_image.sh first"
ACCT=$(aws sts get-caller-identity --query Account --output text)
ROLE="arn:aws:iam::${ACCT}:role/CmaToolRunnerRuntimeRole${NAME_SUFFIX}"

step "Runtime $RUNTIME_NAME"
# Creates aren't idempotent: look for an existing runtime first. The CLI applies the query to
# each page of results, so drop the empty pages and keep the first match.
EXISTING=$(aws bedrock-agentcore-control list-agent-runtimes \
  --query "agentRuntimes[?agentRuntimeName=='${RUNTIME_NAME}'].agentRuntimeId" --output text \
  | tr -s '[:space:]' '\n' | grep -v -e '^$' -e '^None$' | head -1 || true)
if [ -n "$EXISTING" ]; then
  ID=$EXISTING
  # A runtime of this name from another setup would run as someone else's role and image.
  HAS=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$ID" --query roleArn --output text)
  [ "$HAS" = "$ROLE" ] || fail "runtime $ID already exists but runs as $HAS, not this quickstart's $ROLE. Set NAME_SUFFIX (or RUNTIME_NAME) in quickstart.env to new names and start again from step 1"
  ok "already exists: $ID"
else
  ID=$(aws bedrock-agentcore-control create-agent-runtime \
    --agent-runtime-name "$RUNTIME_NAME" \
    --agent-runtime-artifact "{\"containerConfiguration\":{\"containerUri\":\"${IMAGE}\"}}" \
    --role-arn "$ROLE" \
    --network-configuration '{"networkMode":"PUBLIC"}' \
    --protocol-configuration '{"serverProtocol":"HTTP"}' \
    --lifecycle-configuration '{"idleRuntimeSessionTimeout":900}' \
    --query agentRuntimeId --output text)
  ok "created $ID"
fi

printf '  waiting for READY'
for _ in $(seq 1 90); do
  S=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$ID" --query status --output text)
  case "$S" in
    READY) echo; break ;;
    *FAILED*) echo; aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$ID" \
                --query failureReason --output text; fail "runtime is $S" ;;
    *) printf '.'; sleep 10 ;;
  esac
done
[ "$S" = READY ] || fail "runtime still $S after 15 minutes"
ARN=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$ID" --query agentRuntimeArn --output text)
ok "READY: $ARN"
state_set runtime_id "$ID"
state_set runtime_arn "$ARN"
