#!/usr/bin/env bash
# Deletes everything setup.sh created: the runtime and its log groups, the VPC endpoints, security
# groups, subnets and VPC, and the two roles. Archives any agent a killed run left behind.
# The ECR repository and image stay.
source "$(dirname "$0")/lib.sh"
mkdir -p "$RENDERED"
T0=$SECONDS

echo "This deletes runtime $RUNTIME_NAME and its logs, VPC $VPC_NAME with its endpoints, security groups"
echo "and subnets, and roles $RUNTIME_ROLE_NAME and $SESSION_ROLE_NAME, and archives leftover $VPC_NAME agents."
read -r -p "Type yes to continue: " answer
[ "$answer" = yes ] || { echo "Nothing deleted."; exit 0; }

step "Agents (as $AWS_PROFILE)"
python3 "$SAMPLE_DIR/scripts/runner.py" --archive-leftovers

step "Runtime"
ID=$(runtime_id)
if [ -n "$ID" ]; then
  awsx bedrock-agentcore-control delete-agent-runtime --agent-runtime-id "$ID" >/dev/null 2>&1 || true  # already DELETING on a rerun is fine
  start=$SECONDS
  printf '  waiting for delete'
  for _ in $(seq 120); do
    [ -z "$(runtime_id)" ] && break
    printf '.'; sleep 5
  done
  echo
  [ -z "$(runtime_id)" ] || { echo "  runtime still deleting; rerun teardown.sh in a minute" >&2; exit 1; }
  ok "deleted $ID after $((SECONDS - start)) s"
else
  ok "not found"
fi

step "Log groups"
for g in $(awsx logs describe-log-groups --log-group-name-prefix "/aws/bedrock-agentcore/runtimes/$RUNTIME_NAME-" \
             --query 'logGroups[].logGroupName' --output text); do
  awsx logs delete-log-group --log-group-name "$g" && ok "deleted $g"
done

VPC_ID=$(vpc_id)
if [ -n "$VPC_ID" ]; then
  step "VPC endpoints"
  for e in $(awsx ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=$VPC_ID" \
               --query "VpcEndpoints[?State!='deleted'].VpcEndpointId" --output text); do
    awsx ec2 delete-vpc-endpoints --vpc-endpoint-ids "$e" >/dev/null
    ok "deleting $e"
  done

  step "Network interfaces (the endpoints' go with them; AgentCore releases the runtime's on its own)"
  interfaces_left() { awsx ec2 describe-network-interfaces --filters "Name=vpc-id,Values=$VPC_ID" --query "length(NetworkInterfaces)"; }
  wait_for "interfaces left in the VPC:" 0 3600 interfaces_left \
    || { echo "  rerun teardown.sh later; it picks up where it stopped" >&2; exit 1; }

  step "Security groups, subnets, VPC"
  for g in $(awsx ec2 describe-security-groups --filters "Name=vpc-id,Values=$VPC_ID" \
               --query "SecurityGroups[?GroupName!='default'].GroupId" --output text); do
    retry awsx ec2 delete-security-group --group-id "$g"
    ok "deleted $g"
  done
  for s in $(awsx ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC_ID" --query "Subnets[].SubnetId" --output text); do
    awsx ec2 delete-subnet --subnet-id "$s"
    ok "deleted $s"
  done
  awsx ec2 delete-vpc --vpc-id "$VPC_ID"
  ok "deleted $VPC_ID"
else
  step "VPC"
  ok "not found"
fi

step "Roles"
for r in "$SESSION_ROLE_NAME" "$RUNTIME_ROLE_NAME"; do
  if awsx iam get-role --role-name "$r" >/dev/null 2>&1; then
    awsx iam delete-role-policy --role-name "$r" --policy-name SampleAccess 2>/dev/null || true
    awsx iam delete-role --role-name "$r"
    ok "deleted $r"
  else
    ok "$r not found"
  fi
done
rm -rf "$RENDERED"
echo
echo "Done in $((SECONDS - T0)) s. Archived agents stay (agents can only be archived)."
