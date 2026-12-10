#!/usr/bin/env bash
# Pushes a tool runner image to the account stack's ECR repository under a new tag, and prints its digest.
#   ./push_image.sh [IMAGE] [STACK]
# The tag is v2-python-<UTC time to the second>-<6 random hex digits>, so each run gets its own, even two people
# pushing the same image at once. The docs' repository lets a push overwrite a tag, so the script also stops if the
# tag exists, or if the lookup fails for any reason other than ImageNotFoundException (AccessDenied, a wrong Region).
set -euo pipefail
IMAGE=${1:-cma-tool-runner-python}
STACK=${2:-claude-managed-agents}
REPO=$(aws cloudformation describe-stacks --stack-name "$STACK" \
         --query "Stacks[0].Outputs[?OutputKey=='RepositoryUri'].OutputValue" --output text)
ARCH=$(docker image inspect -f '{{.Architecture}}' "$IMAGE")
[ "$ARCH" = arm64 ] || { echo "stop: $IMAGE is $ARCH, and AgentCore Runtime runs arm64 only" >&2; exit 1; }
TAG="v2-python-$(date -u +%Y%m%dT%H%M%SZ)-$(od -An -N3 -tx1 /dev/urandom | tr -d ' \n')"

if lookup=$(aws ecr describe-images --repository-name "${REPO#*/}" --image-ids imageTag="$TAG" 2>&1); then
  echo "stop: ${REPO#*/}:$TAG already exists; nothing pushed" >&2; exit 1
elif ! grep -q ImageNotFoundException <<<"$lookup"; then
  echo "stop: can't tell whether ${REPO#*/}:$TAG exists; nothing pushed. The lookup said: $lookup" >&2; exit 1
fi

aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}" >/dev/null
trap 'docker logout "${REPO%%/*}" >/dev/null 2>&1' EXIT
docker tag "$IMAGE" "$REPO:$TAG"
docker push --quiet "$REPO:$TAG" >/dev/null
docker rmi "$REPO:$TAG" >/dev/null   # the local tag only
DIGEST=$(aws ecr describe-images --repository-name "${REPO#*/}" --image-ids imageTag="$TAG" \
           --query 'imageDetails[0].imageDigest' --output text)
echo "pushed ${REPO#*/}:$TAG"
echo "digest $DIGEST      # keep the tag and the digest: delete_image.sh needs both"
echo "deploy with ImageUri=$REPO:$TAG"
