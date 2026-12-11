#!/usr/bin/env bash
# Step 1. Deploy the IAM stack (four roles) as you, the account admin, and trust your own identity,
# then check that you can assume the two caller roles. Writes to AWS: one CloudFormation stack.
# Safe to rerun: an unchanged stack is left as it is.
source "$(dirname "$0")/lib.sh"

STACK="cma-quickstart-iam${NAME_SUFFIX}"
TEMPLATE="$QS_DIR/infra/cma-quickstart-iam.yaml"

step "Your identity ($SOURCE_PROFILE)"
CALLER=$(aws sts get-caller-identity --profile "$SOURCE_PROFILE" --query Arn --output text 2>&1) \
  || fail "profile '$SOURCE_PROFILE' has no working credentials: $CALLER"
ACCT=$(echo "$CALLER" | cut -d: -f5)
ok "$CALLER"

# The stack trusts an IAM user or role ARN, never a session ARN.
case "$CALLER" in
  arn:aws:iam::*:user/*)
    TRUSTED="$CALLER" ;;
  arn:aws:sts::*:assumed-role/*)
    ROLE=$(echo "$CALLER" | cut -d/ -f2)
    TRUSTED=$(aws iam get-role --profile "$SOURCE_PROFILE" --role-name "$ROLE" --query Role.Arn --output text 2>&1) \
      || fail "can't read the full ARN of your role '$ROLE' (iam:GetRole). This profile needs IAM admin rights: $TRUSTED"
    ok "you are a session of role $TRUSTED" ;;
  *:root)
    fail "you are signed in as the account root user. Use an IAM user or role with admin rights instead" ;;
  *)
    fail "unsupported identity type: $CALLER. Use an IAM user or role" ;;
esac

# Only pass parameters that differ from the template defaults.
OVERRIDES=("TrustedPrincipalArn=$TRUSTED")
[ -n "$NAME_SUFFIX" ] && OVERRIDES+=("NameSuffix=$NAME_SUFFIX")
[ "$RUNTIME_NAME" != cma_tool_runner ] && OVERRIDES+=("RuntimeName=$RUNTIME_NAME")
[ "$REPOSITORY_NAME" != cma-tool-runner ] && OVERRIDES+=("RepositoryName=$REPOSITORY_NAME")

step "IAM stack $STACK in account $ACCT"
echo "  trusting $TRUSTED (about a minute)"
out=$(aws cloudformation deploy --profile "$SOURCE_PROFILE" --region "$AWS_REGION" \
        --stack-name "$STACK" --template-file "$TEMPLATE" \
        --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset \
        --parameter-overrides "${OVERRIDES[@]}" 2>&1) \
  || { echo "$out" | tail -5; fail "the stack did not deploy. See Troubleshooting in SETUP.md"; }
echo "$out" | grep -qi "no changes" && ok "already deployed, unchanged" || ok "deployed"

step "Caller roles (can you assume them?)"
for role in CmaAccountAdmin CmaAppCaller; do
  arn="arn:aws:iam::${ACCT}:role/${role}${NAME_SUFFIX}"
  # New roles can take a few seconds to become assumable. Credentials go to /dev/null.
  for try in 1 2 3 4 5 6; do
    if aws sts assume-role --profile "$SOURCE_PROFILE" --role-arn "$arn" \
         --role-session-name cma-qs-access-check --duration-seconds 900 >/dev/null 2>&1; then
      ok "$arn"; continue 2
    fi
    sleep 10
  done
  fail "can't assume $arn a minute after the deploy. See Troubleshooting in SETUP.md"
done
