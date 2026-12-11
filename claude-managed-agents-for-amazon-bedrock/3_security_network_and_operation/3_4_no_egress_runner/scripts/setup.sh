#!/usr/bin/env bash
# Creates a VPC with two private subnets and no internet path (no internet gateway, no NAT, no public
# IPs), the VPC endpoints the tool runner needs, this sample's two IAM roles, and an AgentCore Runtime
# in VPC mode in those subnets. Safe to run again. Never touches the ECR repository.
source "$(dirname "$0")/lib.sh"
mkdir -p "$RENDERED"
T0=$SECONDS

step "Image $IMAGE_URI (must already exist; this sample only reads it)"
awsx ecr describe-images --repository-name "$ECR_REPOSITORY" --image-ids "imageTag=$IMAGE_TAG" \
  --query 'imageDetails[0].imageDigest' --output text >/dev/null \
  || { echo "  image not found. Run the quickstart first, or set ECR_REPOSITORY and IMAGE_TAG in sample.env" >&2; exit 1; }
ok "found"

step "VPC $VPC_NAME ($VPC_CIDR): no internet gateway, no NAT"
VPC_ID=$(vpc_id)
if [ -n "$VPC_ID" ]; then
  ok "exists: $VPC_ID"
else
  VPC_ID=$(awsx ec2 create-vpc --cidr-block "$VPC_CIDR" --query Vpc.VpcId --output text \
    --tag-specifications "ResourceType=vpc,Tags=[{Key=Name,Value=$VPC_NAME}]")
  awsx ec2 wait vpc-available --vpc-ids "$VPC_ID"
  ok "created: $VPC_ID"
fi
# Private DNS on interface endpoints needs both settings on.
awsx ec2 modify-vpc-attribute --vpc-id "$VPC_ID" --enable-dns-support '{"Value":true}'
awsx ec2 modify-vpc-attribute --vpc-id "$VPC_ID" --enable-dns-hostnames '{"Value":true}'
[ "$(awsx ec2 describe-internet-gateways --filters "Name=attachment.vpc-id,Values=$VPC_ID" \
      --query 'length(InternetGateways)')" = 0 ] || { echo "  $VPC_NAME has an internet gateway; stop" >&2; exit 1; }
[ "$(awsx ec2 describe-nat-gateways --filter "Name=vpc-id,Values=$VPC_ID" "Name=state,Values=pending,available" \
      --query 'length(NatGateways)')" = 0 ] || { echo "  $VPC_NAME has a NAT gateway; stop" >&2; exit 1; }
ok "DNS on; no internet gateway, no NAT gateway"

step "Private subnets in two AgentCore-supported Availability Zones (usw2-az1, usw2-az2)"
read -r CIDR_A CIDR_B < <(python3 -c "import ipaddress, sys; n = list(ipaddress.ip_network(sys.argv[1]).subnets(new_prefix=24)); print(n[0], n[1])" "$VPC_CIDR")
REGION_SHORT=$(awsx ec2 describe-availability-zones --query "AvailabilityZones[0].ZoneId" --output text | cut -d- -f1)
SUBNETS=()
for pair in "a $REGION_SHORT-az1 $CIDR_A" "b $REGION_SHORT-az2 $CIDR_B"; do
  read -r suffix az cidr <<<"$pair"
  id=$(by_name subnets "$VPC_NAME-private-$suffix" SubnetId Subnets)
  if [ -z "$id" ]; then
    id=$(awsx ec2 create-subnet --vpc-id "$VPC_ID" --availability-zone-id "$az" --cidr-block "$cidr" \
      --tag-specifications "ResourceType=subnet,Tags=[{Key=Name,Value=$VPC_NAME-private-$suffix}]" \
      --query Subnet.SubnetId --output text)
  fi
  awsx ec2 modify-subnet-attribute --subnet-id "$id" --no-map-public-ip-on-launch
  SUBNETS+=("$id")
  ok "$id ($az, $cidr, no public IPs)"
done
ROUTE_TABLE=$(awsx ec2 describe-route-tables --filters "Name=vpc-id,Values=$VPC_ID" "Name=association.main,Values=true" \
  --query "RouteTables[0].RouteTableId" --output text)
ROUTES=$(awsx ec2 describe-route-tables --filters "Name=vpc-id,Values=$VPC_ID" \
  --query "length(RouteTables[].Routes[?DestinationCidrBlock=='0.0.0.0/0'][])")
[ "$ROUTES" = 0 ] || { echo "  a route table in $VPC_NAME has a 0.0.0.0/0 route; stop" >&2; exit 1; }
ok "main route table $ROUTE_TABLE: no 0.0.0.0/0 route anywhere in the VPC"

# A security group that starts with no rules at all (the default allow-all egress removed); prints its ID.
security_group() {  # name description
  local id
  id=$(by_name security-groups "$1" GroupId SecurityGroups)
  if [ -z "$id" ]; then
    id=$(awsx ec2 create-security-group --vpc-id "$VPC_ID" --group-name "$1" --description "$2" \
      --tag-specifications "ResourceType=security-group,Tags=[{Key=Name,Value=$1}]" --query GroupId --output text)
    awsx ec2 revoke-security-group-egress --group-id "$id" --ip-permissions \
      '[{"IpProtocol":"-1","IpRanges":[{"CidrIp":"0.0.0.0/0"}]}]' >/dev/null
  fi
  printf '%s' "$id"
}

step "Security groups"
S3_PREFIX_LIST=$(awsx ec2 describe-managed-prefix-lists --filters "Name=prefix-list-name,Values=com.amazonaws.$AWS_REGION.s3" \
  --query "PrefixLists[0].PrefixListId" --output text)
ENDPOINT_SG=$(security_group "$VPC_NAME-endpoints" "HTTPS from inside the VPC to the VPC endpoints")
awsx ec2 authorize-security-group-ingress --group-id "$ENDPOINT_SG" --ip-permissions \
  "[{\"IpProtocol\":\"tcp\",\"FromPort\":443,\"ToPort\":443,\"IpRanges\":[{\"CidrIp\":\"$VPC_CIDR\"}]}]" >/dev/null 2>&1 || true
ok "$ENDPOINT_SG (endpoints): in 443 from $VPC_CIDR only, no egress"
RUNTIME_SG=$(security_group "$VPC_NAME-runtime" "Tool runner: HTTPS out to the VPC endpoints and S3 only, no inbound")
awsx ec2 authorize-security-group-egress --group-id "$RUNTIME_SG" --ip-permissions \
  "[{\"IpProtocol\":\"tcp\",\"FromPort\":443,\"ToPort\":443,\"IpRanges\":[{\"CidrIp\":\"$VPC_CIDR\"}]},
    {\"IpProtocol\":\"tcp\",\"FromPort\":443,\"ToPort\":443,\"PrefixListIds\":[{\"PrefixListId\":\"$S3_PREFIX_LIST\"}]}]" >/dev/null 2>&1 || true
ok "$RUNTIME_SG (runtime): no inbound, out 443 to $VPC_CIDR and the S3 prefix list $S3_PREFIX_LIST"

step "VPC endpoints (interface: private DNS, policy this account only; S3 gateway: ECR layers only)"
endpoint_id() {  # service name -> endpoint ID (empty if there is none)
  awsx ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=$VPC_ID" "Name=service-name,Values=$1" \
    "Name=vpc-endpoint-state,Values=pending,available" --query "VpcEndpoints[0].VpcEndpointId" --output text | none_empty
}
ENDPOINT_IDS=()
S3_SERVICE="com.amazonaws.$AWS_REGION.s3"
id=$(endpoint_id "$S3_SERVICE")
if [ -z "$id" ]; then
  id=$(awsx ec2 create-vpc-endpoint --vpc-id "$VPC_ID" --vpc-endpoint-type Gateway --service-name "$S3_SERVICE" \
    --route-table-ids "$ROUTE_TABLE" --policy-document "file://$(render s3-endpoint-policy.json)" \
    --tag-specifications "ResourceType=vpc-endpoint,Tags=[{Key=Name,Value=$VPC_NAME-s3}]" \
    --query VpcEndpoint.VpcEndpointId --output text)
  ok "created $id (s3, gateway)"
else
  awsx ec2 modify-vpc-endpoint --vpc-endpoint-id "$id" --policy-document "file://$(render s3-endpoint-policy.json)" >/dev/null
  ok "exists: $id (s3, gateway, policy updated)"
fi
ENDPOINT_IDS+=("$id")
for name in $INTERFACE_ENDPOINTS; do
  service="com.amazonaws.$AWS_REGION.$name"
  id=$(endpoint_id "$service")
  if [ -z "$id" ]; then
    id=$(awsx ec2 create-vpc-endpoint --vpc-id "$VPC_ID" --vpc-endpoint-type Interface --service-name "$service" \
      --subnet-ids "${SUBNETS[@]}" --security-group-ids "$ENDPOINT_SG" --private-dns-enabled \
      --policy-document "file://$(render endpoint-policy.json)" \
      --tag-specifications "ResourceType=vpc-endpoint,Tags=[{Key=Name,Value=$VPC_NAME-$name}]" \
      --query VpcEndpoint.VpcEndpointId --output text)
    ok "created $id ($name)"
  else
    awsx ec2 modify-vpc-endpoint --vpc-endpoint-id "$id" --policy-document "file://$(render endpoint-policy.json)" >/dev/null
    ok "exists: $id ($name, policy updated)"
  fi
  ENDPOINT_IDS+=("$id")
done
pending() {  # how many of this sample's endpoints are not available yet
  awsx ec2 describe-vpc-endpoints --vpc-endpoint-ids "${ENDPOINT_IDS[@]}" \
    --query "length(VpcEndpoints[?State!='available'])" --output text
}
echo "  waiting for all endpoints (usually 5 to 15 minutes)"
wait_for "endpoints not available yet:" 0 1500 pending

step "Runtime role $RUNTIME_ROLE_NAME: pulls this one image, writes its logs, connects the tool runner"
ensure_role "$RUNTIME_ROLE_NAME" "CMA no-egress sample: tool runner, runtime role" \
  runtime-trust-policy.json runtime-role-policy.json

step "Runtime $RUNTIME_NAME (stock tool runner, network mode VPC in the private subnets)"
ID=$(runtime_id)
NETWORK="{\"networkMode\":\"VPC\",\"networkModeConfig\":{\"subnets\":[\"${SUBNETS[0]}\",\"${SUBNETS[1]}\"],\"securityGroups\":[\"$RUNTIME_SG\"]}}"
if [ -n "$ID" ]; then
  ok "exists: $ID"
else
  ARTIFACT="{\"containerConfiguration\":{\"containerUri\":\"$IMAGE_URI\"}}"
  retry awsx bedrock-agentcore-control create-agent-runtime --agent-runtime-name "$RUNTIME_NAME" \
    --agent-runtime-artifact "$ARTIFACT" --role-arn "$RUNTIME_ROLE_ARN" \
    --network-configuration "$NETWORK" --protocol-configuration '{"serverProtocol":"HTTP"}' \
    --lifecycle-configuration '{"idleRuntimeSessionTimeout":900}'
  ID=$(runtime_id)
  ok "created: $ID"
fi
runtime_status() { awsx bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$ID" --query status --output text; }
start=$SECONDS
printf '  waiting for READY'
for _ in $(seq 90); do
  S=$(runtime_status)
  case "$S" in
    READY) echo; break ;;
    *FAILED*) echo; awsx bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$ID" \
                --query failureReason --output text >&2; exit 1 ;;
    *) printf '.'; sleep 10 ;;
  esac
done
[ "$S" = READY ] || { echo "  runtime still $S after 15 minutes" >&2; exit 1; }
RUNTIME_ARN=$(awsx bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$ID" --query agentRuntimeArn --output text)
ok "READY after $((SECONDS - start)) s: $RUNTIME_ARN"

step "Session role $SESSION_ROLE_NAME: trusts Bedrock, may call the model and invoke this runtime only"
ensure_role "$SESSION_ROLE_NAME" "CMA no-egress sample: session role" \
  session-trust-policy.json session-role-policy.json --tags Key=CMAExecutionRole,Value=enabled Key=ManagedAgentsExecutionRole,Value=enabled
awsx iam tag-role --role-name "$SESSION_ROLE_NAME" --tags Key=CMAExecutionRole,Value=enabled Key=ManagedAgentsExecutionRole,Value=enabled

echo
echo "Setup took $((SECONDS - T0)) s. Runtime ready in $VPC_ID: $RUNTIME_ARN"
