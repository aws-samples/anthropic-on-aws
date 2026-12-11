#!/usr/bin/env bash
# Step 3. Read-only checks, plus one small model call that enables the model the first time.
source "$(dirname "$0")/lib.sh"

step "Tools"
for t in aws python3; do command -v $t >/dev/null && ok "$t" || fail "$t is not installed"; done
# Step 5 needs --lifecycle-configuration (AWS CLI 2.31.9+). Checking the command's skeleton needs
# no network and no man-page renderer, unlike `aws ... help`.
v=$(aws --version 2>&1 | cut -d' ' -f1)
aws bedrock-agentcore-control create-agent-runtime --generate-cli-skeleton input 2>/dev/null \
  | grep -q '"lifecycleConfiguration"' && ok "$v supports bedrock-agentcore-control" \
  || fail "$v is too old for step 5; install AWS CLI 2.31.9 or later"
find_container_tool
ok "container tool: $CT"
[ -x "$QS_DIR/.venv/bin/python" ] && "$QS_DIR/.venv/bin/python" -c "import boto3" 2>/dev/null \
  && ok "python venv with boto3" || fail "run: python3 -m venv .venv && .venv/bin/pip install -r scripts/requirements.txt"

step "Identities"
for prof in "$ADMIN_PROFILE" "$APP_PROFILE"; do
  if arn=$(aws sts get-caller-identity --profile "$prof" --query Arn --output text 2>&1); then
    ok "$prof -> $arn"
    continue
  fi
  # A rejected token while a fresh assume-role works means the AWS CLI is reusing a cached
  # session from an older role with the same ARN (for example after cleanup and a redeploy).
  # The check prints only the assumed-role ARN, never credentials.
  if [[ "$arn" == *InvalidClientTokenId* || "$arn" == *ExpiredToken* ]] \
     && aws sts assume-role --profile "$SOURCE_PROFILE" --role-session-name cma-preflight \
          --role-arn "$(aws configure get role_arn --profile "$prof")" \
          --query AssumedRoleUser.Arn --output text >/dev/null 2>&1; then
    fail "profile '$prof' uses a stale cached session (the role was recreated with the same name). Your access is fine. Clear the AWS CLI cache, then rerun: rm ~/.aws/cli/cache/*.json"
  fi
  fail "cannot assume the role behind '$prof'. Rerun step 1 (scripts/01_deploy_stack.sh) with the same SOURCE_PROFILE. ($arn)"
done

step "Model access (as $ADMIN_PROFILE)"
# The model in quickstart.env, as a US inference profile unless it is already a Bedrock ID.
case "$MODEL" in
  us.*|global.*|anthropic.*) MODEL_ID="$MODEL" ;;
  *) MODEL_ID="us.anthropic.${MODEL}" ;;
esac
out=$(mktemp)
if aws bedrock-runtime invoke-model --profile "$ADMIN_PROFILE" --model-id "$MODEL_ID" \
     --body '{"anthropic_version":"bedrock-2023-05-31","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}' \
     --cli-binary-format raw-in-base64-out "$out" >/dev/null 2>"$out.err"; then
  ok "$MODEL_ID answers"
else
  cat "$out.err"
  fail "the model did not answer. If the message mentions a use case form, submit the Anthropic form in the Amazon Bedrock console (Model access) and run this again"
fi
rm -f "$out" "$out.err"

step "Preview access (as $APP_PROFILE)"
code=$("$QS_DIR/.venv/bin/python" "$QS_DIR/scripts/cma.py" ping)
case "$code" in
  200) ok "the agent API answers: this account can call Claude Managed Agents" ;;
  404) fail "404: the agent API was not found. Check that AWS_REGION is us-west-2." ;;
  403) fail "403: the app role is refused. See Troubleshooting in SETUP.md (role credentials, CmaAppCaller policy)" ;;
  *)   fail "unexpected answer from the agent API: $code" ;;
esac
