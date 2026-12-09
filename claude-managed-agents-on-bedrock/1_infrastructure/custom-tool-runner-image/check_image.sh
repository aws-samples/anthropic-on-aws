#!/usr/bin/env bash
# Checks an image built from this folder's Dockerfile against its base. Runs on this machine only: no AWS calls.
#   ./check_image.sh [IMAGE] [BASE]
# Two checks reach the internet (github.com and pypi.org over HTTPS) to show TLS works with the image's bundle.
set -u
IMAGE=${1:-cma-tool-runner-python}
BASE=${2:-cma-tool-runner}
fails=0
check() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1: got '$2', want '$3'"; fails=$((fails + 1)); fi; }
in_image() { docker run --rm --entrypoint /bin/bash "$1" -c "$2" 2>&1; }

echo "# $(date -u '+%Y-%m-%d %H:%M:%S UTC'), image $IMAGE on base $BASE"
echo "image $(docker image inspect -f '{{.Id}} {{.Architecture}}' "$IMAGE"), $(docker image ls --format '{{.Size}}' "$IMAGE") (base $(docker image ls --format '{{.Size}}' "$BASE"))"
base_ca=$(in_image "$BASE" 'sha256sum /etc/ssl/certs/ca-certificates.crt' | cut -d' ' -f1)
image_ca=$(in_image "$IMAGE" 'sha256sum /etc/ssl/certs/ca-certificates.crt' | cut -d' ' -f1)
echo "CA bundle sha256: base ${base_ca:0:16}..., image ${image_ca:0:16}..."
check "CA bundle unchanged from the base" "$image_ca" "$base_ca"
check "/etc/ssl/certs holds what the base's does" "$(in_image "$IMAGE" 'ls /etc/ssl/certs' | tr '\n' ' ')" "$(in_image "$BASE" 'ls /etc/ssl/certs' | tr '\n' ' ')"
check "runs as the base's user" "$(docker image inspect -f '{{.Config.User}}' "$IMAGE")" "$(docker image inspect -f '{{.Config.User}}' "$BASE")"
check "same entrypoint as the base" "$(docker image inspect -f '{{json .Config.Entrypoint}}' "$IMAGE")" "$(docker image inspect -f '{{json .Config.Entrypoint}}' "$BASE")"
check "python3 is the venv's" "$(in_image "$IMAGE" 'command -v python3')" "/opt/venv/bin/python3"
echo "tools: $(in_image "$IMAGE" 'python3 --version; python3 -c "import pandas; print(\"pandas\", pandas.__version__)"; git --version' | tr '\n' ' ')"
check "pandas imports" "$(in_image "$IMAGE" 'python3 -c "import pandas" && echo ok')" "ok"
check "git clones over HTTPS" "$(in_image "$IMAGE" 'cd /tmp && git ls-remote https://github.com/git/git HEAD >/dev/null && echo ok')" "ok"
check "python3 HTTPS with default settings" "$(in_image "$IMAGE" 'python3 -c "import urllib.request; urllib.request.urlopen(\"https://pypi.org/simple/pandas/\", timeout=20); print(\"ok\")"' | tail -1)" "ok"
echo "the base image has no python3 or git: $(in_image "$BASE" 'command -v python3 git || echo none')"
echo "$fails failed"
exit $((fails > 0))
