# Shared by the quickstart scripts. Source it; don't run it.
set -euo pipefail
QS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC1091
source "$QS_DIR/quickstart.env"
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION" CMA_ENDPOINT_URL
# Runtime and repository names follow NAME_SUFFIX unless set. Repository names must be lowercase.
_sfx_lc=$(printf '%s' "${NAME_SUFFIX:-}" | tr '[:upper:]' '[:lower:]')
RUNTIME_NAME="${RUNTIME_NAME:-cma_tool_runner${NAME_SUFFIX:+_$NAME_SUFFIX}}"
REPOSITORY_NAME="${REPOSITORY_NAME:-cma-tool-runner${_sfx_lc:+-$_sfx_lc}}"
STATE="$QS_DIR/.state.json"

ok()   { printf '  \033[32mOK\033[0m   %s\n' "$*"; }
warn() { printf '  \033[33mWARN\033[0m %s\n' "$*"; }
fail() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; exit 1; }
step() { printf '\n== %s\n' "$*"; }

account_id() {
  aws sts get-caller-identity --profile "$SOURCE_PROFILE" --query Account --output text
}

# Pick a container tool that is installed AND running: Docker, Podman, or Finch.
# Set CONTAINER_TOOL in quickstart.env to force one. Sets CT, or explains what to do and fails.
find_container_tool() {
  CT=""
  local candidates="docker podman finch" installed="" t
  [ -n "${CONTAINER_TOOL:-}" ] && candidates="$CONTAINER_TOOL"
  for t in $candidates; do
    command -v "$t" >/dev/null 2>&1 || continue
    installed="$installed $t"
    if "$t" info >/dev/null 2>&1; then CT=$t; return 0; fi
  done
  if [ -z "$installed" ]; then
    fail "no container tool found${CONTAINER_TOOL:+ (CONTAINER_TOOL=$CONTAINER_TOOL)}. Install one: Docker Desktop, Podman (brew install podman, then podman machine init), or Finch"
  fi
  # Installed but not running: give the start command for each one found.
  local hints=""
  for t in $installed; do
    case "$t" in
      docker) hints="$hints; docker: start Docker Desktop (Linux: sudo systemctl start docker)" ;;
      podman) hints="$hints; podman: podman machine start (first time: podman machine init)" ;;
      finch)  hints="$hints; finch: finch vm start (first time: finch vm init)" ;;
    esac
  done
  fail "container tool installed but not running:${installed}. Start one, then rerun${hints}"
}

# Read and write .state.json with python, so no jq is needed.
state_get() {
  python3 - "$STATE" "$1" <<'PY'
import json, sys, os
p, k = sys.argv[1], sys.argv[2]
print(json.load(open(p)).get(k, "") if os.path.exists(p) else "")
PY
}
state_set() {
  python3 - "$STATE" "$1" "$2" <<'PY'
import json, sys, os
p, k, v = sys.argv[1:4]
d = json.load(open(p)) if os.path.exists(p) else {}
d[k] = v
json.dump(d, open(p, "w"), indent=2)
PY
}
