#!/usr/bin/env bash
# Step 1. Read-only. Is the IAM stack in place for you? If not, print the request for your IAM admin,
# with your ARN and the deploy command filled in.
# Exit 0 = ready, 3 = the admin step is still needed, anything else = an error.
source "$(dirname "$0")/lib.sh"

step "Your identity ($SOURCE_PROFILE)"
CALLER=$(aws sts get-caller-identity --profile "$SOURCE_PROFILE" --query Arn --output text 2>&1) \
  || fail "profile '$SOURCE_PROFILE' has no working credentials: $CALLER"
ACCT=$(echo "$CALLER" | cut -d: -f5)
ok "$CALLER"

# The stack trusts an IAM user or role ARN, never a session ARN.
TRUSTED=""
case "$CALLER" in
  arn:aws:iam::*:user/*)
    TRUSTED="$CALLER" ;;
  arn:aws:sts::*:assumed-role/*)
    ROLE=$(echo "$CALLER" | cut -d/ -f2)
    if FULL=$(aws iam get-role --profile "$SOURCE_PROFILE" --role-name "$ROLE" --query Role.Arn --output text 2>/dev/null); then
      TRUSTED="$FULL"
      ok "you are a session of role $TRUSTED"
    else
      # If an admin step is needed, the request explains the placeholder. The template's AllowedPattern
      # rejects it before any stack is created, so an unfilled paste leaves nothing to clean up.
      ok "you are a session of role $ROLE (its full ARN isn't readable with your rights)"
      TRUSTED="REPLACE_WITH_ROLE_ARN"
      PLACEHOLDER_ROLE="$ROLE"
    fi ;;
  *:root)
    fail "you are signed in as the account root user. Use an IAM user or role instead" ;;
  *)
    fail "unsupported identity type: $CALLER. Use an IAM user or role" ;;
esac

step "Quickstart roles (can you assume them?)"
READY=1
for role in CmaAccountAdmin CmaAppCaller; do
  arn="arn:aws:iam::${ACCT}:role/${role}${NAME_SUFFIX}"
  # The temporary credentials go to /dev/null; only success or failure matters.
  if aws sts assume-role --profile "$SOURCE_PROFILE" --role-arn "$arn" \
       --role-session-name cma-qs-access-check --duration-seconds 900 >/dev/null 2>&1; then
    ok "$arn"
  else
    warn "can't assume $arn"
    READY=0
  fi
done

if [ "$READY" = 1 ]; then
  echo
  ok "the IAM stack is in place for you. No admin step needed."
  exit 0
fi

# Only pass parameters that differ from the template defaults.
OVERRIDES="TrustedPrincipalArn=$TRUSTED"
[ -n "$NAME_SUFFIX" ] && OVERRIDES="$OVERRIDES NameSuffix=$NAME_SUFFIX"
[ "$RUNTIME_NAME" != cma_tool_runner ] && OVERRIDES="$OVERRIDES RuntimeName=$RUNTIME_NAME"
[ "$REPOSITORY_NAME" != cma-tool-runner ] && OVERRIDES="$OVERRIDES RepositoryName=$REPOSITORY_NAME"

step "Admin step needed"
cat <<EOF
The quickstart's IAM stack isn't deployed in account $ACCT, or it doesn't trust you.
Send this to your IAM admin, with infra/cma-quickstart-iam.yaml attached:

----------------------------------------------------------------------
Please deploy this CloudFormation stack in us-west-2, in account $ACCT.
It creates four IAM roles for Claude Managed Agents on Amazon Bedrock
(preview) and lets me assume two of them. It grants no rights on data.

aws cloudformation deploy --region us-west-2 \\
  --stack-name cma-quickstart-iam${NAME_SUFFIX} \\
  --template-file cma-quickstart-iam.yaml \\
  --capabilities CAPABILITY_NAMED_IAM \\
  --parameter-overrides $OVERRIDES
EOF
if [ -n "${PLACEHOLDER_ROLE:-}" ]; then
  cat <<EOF

Before running it, replace REPLACE_WITH_ROLE_ARN with the full ARN of my role
'$PLACEHOLDER_ROLE', which this prints:
  aws iam get-role --role-name $PLACEHOLDER_ROLE --query Role.Arn --output text
EOF
  case "$PLACEHOLDER_ROLE" in
    AWSReservedSSO_*) echo "It is an IAM Identity Center role, so its ARN includes a path such as /aws-reserved/sso.amazonaws.com/<region>/." ;;
  esac
fi
cat <<EOF

If the deploy fails with AWS::EarlyValidation::ResourceExistenceCheck, roles with
these names already exist. Delete the empty stack it leaves in REVIEW_IN_PROGRESS,
and tell me; I'll pick new names and send a new request.
----------------------------------------------------------------------
EOF
exit 3
