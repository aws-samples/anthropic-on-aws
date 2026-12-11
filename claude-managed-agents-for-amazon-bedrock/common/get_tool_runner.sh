#!/usr/bin/env bash
# Download the tool runner bundle that the Amazon Bedrock service team publishes, and unpack it into
# common/tool_runner/. The samples read the runner binaries from common/tool_runner/bin/.
#
#   ./common/get_tool_runner.sh            download and unpack, unless common/tool_runner/ exists
#   ./common/get_tool_runner.sh --force    download again and replace common/tool_runner/
#
# The bundle is AWS Content under the AWS Intellectual Property License, so this repository doesn't
# carry a copy. The script checks each binary against the sha256 values in the bundle's bin/BUILD-INFO.
set -euo pipefail

URL="https://docs.aws.amazon.com/bedrock/latest/userguide/samples/claude-managed-agents-tool-runner.zip"
HERE="$(cd "$(dirname "$0")" && pwd)"
DEST="$HERE/tool_runner"

if [ "${1:-}" != "--force" ] && [ -f "$DEST/bin/BUILD-INFO" ]; then
  echo "common/tool_runner/ is already there (built: $(sed -n '/^built:/,/^$/p' "$DEST/bin/BUILD-INFO" | sed -n 2p | awk '{print $2}')). Use --force to download it again."
  exit 0
fi

for tool in curl unzip; do
  command -v "$tool" >/dev/null || { echo "$tool is required" >&2; exit 1; }
done
if command -v sha256sum >/dev/null; then SHA="sha256sum"; else SHA="shasum -a 256"; fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "Downloading $URL"
curl -fsSL -o "$WORK/bundle.zip" "$URL"
unzip -q "$WORK/bundle.zip" -d "$WORK"
[ -f "$WORK/tool-runner/bin/BUILD-INFO" ] || { echo "The zip has no tool-runner/bin/BUILD-INFO" >&2; exit 1; }

# Each line under "sha256:" is "<hash>  <file name>".
fail=0
while read -r hash name; do
  file="$WORK/tool-runner/bin/$name"
  [ -f "$file" ] || continue
  actual="$($SHA "$file" | awk '{print $1}')"
  if [ "$actual" = "$hash" ]; then echo "ok    $name"; else echo "FAIL  $name: sha256 differs from BUILD-INFO" >&2; fail=1; fi
done < <(sed -n '/^sha256:/,$p' "$WORK/tool-runner/bin/BUILD-INFO" | tail -n +2 | grep -E '^[0-9a-f]{64}')
[ "$fail" = 0 ] || exit 1

rm -rf "$DEST"
mv "$WORK/tool-runner" "$DEST"
chmod +x "$DEST"/bin/cma-tool-runner-* 2>/dev/null || true
echo "Unpacked to common/tool_runner/. The other files in the bundle (cma-account.yaml, cma-env.py, image/) are there too."
