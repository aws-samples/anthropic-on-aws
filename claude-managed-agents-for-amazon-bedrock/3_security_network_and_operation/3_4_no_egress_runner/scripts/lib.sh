# Shared by setup.sh and teardown.sh. Source it; don't run it.
set -euo pipefail
SAMPLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC1091
source "$SAMPLE_DIR/sample.env"
SETUP_PROFILE="${SETUP_PROFILE:-$AWS_PROFILE}"
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION" AWS_PAGER=""

ACCOUNT_ID=$(aws sts get-caller-identity --profile "$SETUP_PROFILE" --query Account --output text)
RUNTIME_ROLE_ARN="arn:aws:iam::$ACCOUNT_ID:role/$RUNTIME_ROLE_NAME"
IMAGE_URI="$ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/$ECR_REPOSITORY:$IMAGE_TAG"
RENDERED="$SAMPLE_DIR/.rendered"

ok()   { printf '  OK   %s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
awsx() { aws --profile "$SETUP_PROFILE" --region "$AWS_REGION" "$@"; }

# Print the output, or nothing when the CLI says None.
none_empty() { grep -v -e '^None$' -e '^$' || true; }

# The runtime's ID, looked up by name (empty if there is none).
runtime_id() {
  awsx bedrock-agentcore-control list-agent-runtimes \
    --query "agentRuntimes[?agentRuntimeName=='$RUNTIME_NAME'].agentRuntimeId" --output text \
    | tr -s '[:space:]' '\n' | none_empty | head -1
}

# IDs looked up by the Name tag this sample sets (empty if there is none).
vpc_id() {
  awsx ec2 describe-vpcs --filters "Name=tag:Name,Values=$VPC_NAME" \
    --query "Vpcs[0].VpcId" --output text | none_empty
}
by_name() {  # describe-<kind> name field list -> id of the resource with that Name tag in the VPC
  local kind=$1 name=$2 field=$3 list=$4
  awsx ec2 "describe-$kind" --filters "Name=vpc-id,Values=$VPC_ID" "Name=tag:Name,Values=$name" \
    --query "$list[0].$field" --output text | none_empty
}

# Fill the placeholders in an iam/*.json template; prints the path of the result.
render() {
  mkdir -p "$RENDERED"
  sed -e "s|<ACCOUNT_ID>|$ACCOUNT_ID|g" -e "s|<REGION>|$AWS_REGION|g" \
      -e "s|<RUNTIME_NAME>|$RUNTIME_NAME|g" -e "s|<ECR_REPOSITORY>|$ECR_REPOSITORY|g" \
      -e "s|<RUNTIME_ARN>|${RUNTIME_ARN:-}|g" \
      "$SAMPLE_DIR/iam/$1" > "$RENDERED/$1"
  printf '%s' "$RENDERED/$1"
}

# Run a command until it succeeds; new IAM roles take a few seconds to become usable.
retry() {
  local i
  mkdir -p "$RENDERED"
  for i in $(seq 12); do
    "$@" >/dev/null 2>"$RENDERED/retry.err" && return 0
    sleep 5
  done
  cat "$RENDERED/retry.err" >&2
  return 1
}

# Poll a command until it prints the wanted value; prints how long it took.
wait_for() {  # what wanted max_seconds command...
  local what=$1 wanted=$2 max=$3 start=$SECONDS s=""; shift 3
  while [ $((SECONDS - start)) -lt "$max" ]; do
    s=$("$@" 2>/dev/null || true)
    [ "$s" = "$wanted" ] && { ok "$what $wanted after $((SECONDS - start)) s"; return 0; }
    sleep 10
  done
  echo "  $what still '${s:-?}' after $max s" >&2; return 1
}

# Create the role if it is missing, then (re)write its inline policy.
ensure_role() {  # role name, description, trust template, policy template, [extra create-role args]
  local name=$1 desc=$2 trust=$3 policy=$4; shift 4
  if awsx iam get-role --role-name "$name" >/dev/null 2>&1; then
    awsx iam update-assume-role-policy --role-name "$name" --policy-document "file://$(render "$trust")"
    ok "$name exists, trust policy refreshed"
  else
    awsx iam create-role --role-name "$name" --description "$desc" \
      --assume-role-policy-document "file://$(render "$trust")" "$@" >/dev/null
    ok "created $name"
  fi
  awsx iam put-role-policy --role-name "$name" --policy-name SampleAccess \
    --policy-document "file://$(render "$policy")"
  ok "policy SampleAccess on $name"
}
