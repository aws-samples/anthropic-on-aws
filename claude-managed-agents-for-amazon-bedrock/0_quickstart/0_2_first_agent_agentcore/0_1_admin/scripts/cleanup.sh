#!/usr/bin/env bash
# Removes everything the quickstart created except the IAM stack, in a safe order:
# sessions, agent (archive), runtime (wait until gone), image repository, log group.
# Then delete the IAM stack yourself (the last command it prints).
source "$(dirname "$0")/lib.sh"

step "Sessions and agent (as $APP_PROFILE)"
"$QS_DIR/.venv/bin/python" "$QS_DIR/scripts/cma.py" cleanup

export AWS_PROFILE="$ADMIN_PROFILE"
ID=$(state_get runtime_id)
if [ -n "$ID" ]; then
  step "Runtime $ID (as $ADMIN_PROFILE)"
  aws bedrock-agentcore-control delete-agent-runtime --agent-runtime-id "$ID" >/dev/null 2>&1 || true
  printf '  waiting until it is gone'
  for _ in $(seq 1 60); do
    if ! S=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$ID" --query status --output text 2>/dev/null); then
      echo; ok "runtime deleted"; state_set runtime_id ""; state_set runtime_arn ""; break
    fi
    [ "$S" = DELETE_FAILED ] && aws bedrock-agentcore-control delete-agent-runtime --agent-runtime-id "$ID" >/dev/null 2>&1 || true
    printf '.'; sleep 10
  done
  LG="/aws/bedrock-agentcore/runtimes/${ID}-DEFAULT"
  aws logs delete-log-group --log-group-name "$LG" >/dev/null 2>&1 && ok "deleted log group $LG" || true
fi

step "Image repository $REPOSITORY_NAME"
if aws ecr delete-repository --repository-name "$REPOSITORY_NAME" --force >/dev/null 2>&1; then
  ok "deleted"; state_set image_uri ""
else
  ok "nothing to delete"
fi

step "Last step: delete the IAM stack"
echo "  aws cloudformation delete-stack --stack-name cma-quickstart-iam${NAME_SUFFIX} --region $AWS_REGION --profile $SOURCE_PROFILE"
