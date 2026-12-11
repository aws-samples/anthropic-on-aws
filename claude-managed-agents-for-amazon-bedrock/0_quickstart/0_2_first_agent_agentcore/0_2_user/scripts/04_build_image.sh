#!/usr/bin/env bash
# Step 4. Build the tool runner image from the downloaded tool runner and push it to ECR, as the account admin role.
source "$(dirname "$0")/lib.sh"
export AWS_PROFILE="$ADMIN_PROFILE"
TAG=${TAG:-v1}

find_container_tool

ACCT=$(aws sts get-caller-identity --query Account --output text)
REGISTRY="${ACCT}.dkr.ecr.${AWS_REGION}.amazonaws.com"
REPO="${REGISTRY}/${REPOSITORY_NAME}"

step "Repository"
if aws ecr describe-repositories --repository-names "$REPOSITORY_NAME" >/dev/null 2>&1; then
  ok "$REPOSITORY_NAME already exists"
else
  aws ecr create-repository --repository-name "$REPOSITORY_NAME" \
    --image-scanning-configuration scanOnPush=true >/dev/null
  ok "created $REPOSITORY_NAME"
fi

step "Image ($CT, linux/arm64)"
BUILD=$(mktemp -d)
cp "$QS_DIR/bundle/tool-runner/Dockerfile" "$BUILD/"
RUNNER="$QS_DIR/../../../common/tool_runner/bin/cma-tool-runner-linux-arm64"
[ -f "$RUNNER" ] || { echo "The tool runner isn't downloaded. From the repository root run: ./common/get_tool_runner.sh" >&2; exit 1; }
cp "$RUNNER" "$BUILD/cma-tool-runner"
chmod 755 "$BUILD/cma-tool-runner"
mkdir "$BUILD/workspace"

# Keep registry logins out of your own container config. A temporary DOCKER_CONFIG also hides your
# Docker context, so pin the daemon your context points at first (Colima, Rancher, remote hosts).
if [ "$CT" = docker ] && [ -z "${DOCKER_HOST:-}" ]; then
  DOCKER_HOST=$(docker context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null || true)
  if [ -n "$DOCKER_HOST" ]; then export DOCKER_HOST; else unset DOCKER_HOST; fi
fi
AUTH=$(mktemp -d)
export DOCKER_CONFIG="$AUTH" REGISTRY_AUTH_FILE="$AUTH/auth.json"
trap 'rm -rf "$BUILD" "$AUTH"' EXIT

case "$CT" in
  # Docker without buildx (some Linux installs) falls back to plain build; the Dockerfile has no
  # RUN, so neither needs arm64 emulation.
  docker) if docker buildx version >/dev/null 2>&1; then
            docker buildx build --platform linux/arm64 --load -t "cma-tool-runner:$TAG" "$BUILD"
          else
            docker build --platform linux/arm64 -t "cma-tool-runner:$TAG" "$BUILD"
          fi ;;
  *)      $CT build --platform linux/arm64 -t "cma-tool-runner:$TAG" "$BUILD" ;;
esac
ok "built cma-tool-runner:$TAG"

# The login lands in the temporary config above, deleted on exit, so its "stored unencrypted"
# warning is expected. It is shown only if the login fails.
login=$(aws ecr get-login-password | $CT login --username AWS --password-stdin "$REGISTRY" 2>&1) \
  || { echo "$login"; fail "registry login failed"; }
$CT tag "cma-tool-runner:$TAG" "$REPO:$TAG"
$CT push "$REPO:$TAG" >/dev/null
ok "pushed $REPO:$TAG"
state_set image_uri "$REPO:$TAG"
