# Shared by setup.sh and teardown.sh. Source it; don't run it.
set -euo pipefail
SAMPLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC1091
source "$SAMPLE_DIR/sample.env"
export AWS_PROFILE AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION" AWS_PAGER=""

ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
CALLER_ARN=$(aws sts get-caller-identity --query Arn --output text)
SESSION_ROLE_ARN="${SESSION_ROLE_ARN:-arn:aws:iam::$ACCOUNT_ID:role/ClaudeManagedAgentsPreviewInferenceServiceRole}"
RENDERED="$SAMPLE_DIR/.rendered"

ok()   { printf '  OK   %s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }

# The role behind the caller's session, with its IAM path (SSO roles have one). Trust needs the exact ARN.
caller_role_arn() {
  case "$CALLER_ARN" in
    arn:aws:sts::*:assumed-role/*) ;;
    *) echo "AWS_PROFILE must sign as an IAM role (assumed-role), not $CALLER_ARN" >&2; return 1 ;;
  esac
  local name=${CALLER_ARN#*:assumed-role/}; name=${name%%/*}
  aws iam get-role --role-name "$name" --query Role.Arn --output text
}

# Fill the placeholders in an iam/*.json template; prints the path of the result.
render() {
  mkdir -p "$RENDERED"
  sed -e "s|<ACCOUNT_ID>|$ACCOUNT_ID|g" -e "s|<REGION>|$AWS_REGION|g" \
      -e "s|<SESSION_ROLE_ARN>|$SESSION_ROLE_ARN|g" -e "s|<CALLER_ROLE_ARN>|${CALLER_ROLE_ARN:-}|g" \
      -e "s|<RUNTIME_ARN>|${RUNTIME_ARN:-}|g" \
      "$SAMPLE_DIR/iam/$1" > "$RENDERED/$1"
  printf '%s' "$RENDERED/$1"
}
