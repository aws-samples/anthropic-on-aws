#!/usr/bin/env bash
# Removes the tag that push_image.sh pushed, and only that tag.
#   ./delete_image.sh TAG DIGEST [STACK]
# It calls batch-delete-image with imageTag, never imageDigest, so a tag that someone else put on the same image stays,
# and so does the image. If TAG was the image's last tag, ECR deletes the image too. It stops if TAG no longer points
# at DIGEST (the digest push_image.sh printed), or if the stack's runtime runs TAG or that image. ECR's docs offer
# no untag-only-if-it-points-at-DIGEST call, so if TAG moves after the check, the untag hits the other image; the
# script then names its digest and exits 1.
set -euo pipefail
TAG=$1 DIGEST=$2 STACK=${3:-claude-managed-agents}
stop() { echo "stop: $*; nothing removed" >&2; exit 1; }
output() { aws cloudformation describe-stacks --stack-name "$STACK" \
             --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
REPO=$(output RepositoryUri)
NAME=${REPO#*/}
digest_of() { aws ecr describe-images --repository-name "$NAME" --image-ids imageTag="$1" \
                --query 'imageDetails[0].imageDigest' --output text; }

now=$(digest_of "$TAG") || stop "can't look up $NAME:$TAG"
[ "$now" = "$DIGEST" ] || stop "$NAME:$TAG points at ${now:-nothing}, not $DIGEST"

RUNTIME_ARN=$(output RuntimeArn)
uri=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "${RUNTIME_ARN##*/}" \
        --query 'agentRuntimeArtifact.containerConfiguration.containerUri' --output text)
case "$uri" in
  "$REPO:$TAG" | *@"$DIGEST") stop "the runtime runs $uri" ;;
  "$REPO":*) runs=$(digest_of "${uri##*:}") || stop "can't look up the runtime's $uri"
             [ -n "$runs" ] || stop "can't tell which digest the runtime's $uri is"
             [ "$runs" != "$DIGEST" ] || stop "the runtime runs $uri, which is the same image" ;;
esac

# ECR answers per image: removed IDs in imageIds, the rest in failures. Done only if it removed TAG from DIGEST.
res=$(aws ecr batch-delete-image --repository-name "$NAME" --image-ids imageTag="$TAG" --output text --query \
  "[join(',', (imageIds || \`[]\`)[].join(' ', [imageTag || '?', imageDigest || '?'])) || 'none',
    join('; ', (failures || \`[]\`)[].join(': ', [failureCode || '?', failureReason || '?'])) || 'none']") \
  || { echo "batch-delete-image failed; check whether $NAME:$TAG is still there" >&2; exit 1; }
removed=${res%%$'\t'*} failed=${res#*$'\t'}
[ "$failed" = none ] || { echo "ECR did not remove $TAG: $failed" >&2; exit 1; }
case "$removed" in
  "$TAG $DIGEST") ;;
  "$TAG ?") echo "removed $TAG, but ECR's reply names no digest; check describe-images" >&2; exit 1 ;;
  "$TAG "*) echo "removed $TAG from ${removed#* }, not $DIGEST: the tag moved after the check" >&2; exit 1 ;;
  *) echo "ECR's reply lists [$removed], not $TAG on $DIGEST; check describe-images" >&2; exit 1 ;;
esac
if left=$(aws ecr describe-images --repository-name "$NAME" --image-ids imageDigest="$DIGEST" \
            --query 'join(`,`, imageDetails[0].imageTags || `[]`)' --output text 2>&1); then
  echo "removed $TAG; the image stays, with tags [$left]"
elif grep -q ImageNotFoundException <<<"$left"; then
  echo "removed $TAG, the image's last tag, so ECR deleted the image. Its platform manifests stay, untagged."
else
  echo "removed $TAG; can't tell whether the image stays: $left"
fi
