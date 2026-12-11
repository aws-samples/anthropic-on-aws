#!/usr/bin/env bash
# Step 2. Add one AWS CLI profile per quickstart role. Writes only to ~/.aws/config.
source "$(dirname "$0")/lib.sh"

step "Profiles"
ACCT=$(account_id) || fail "profile '$SOURCE_PROFILE' has no working credentials (set SOURCE_PROFILE in quickstart.env)"
ok "source profile '$SOURCE_PROFILE' is account $ACCT"

for pair in "$ADMIN_PROFILE:CmaAccountAdmin" "$APP_PROFILE:CmaAppCaller"; do
  prof=${pair%%:*}; role=${pair#*:}
  arn="arn:aws:iam::${ACCT}:role/${role}${NAME_SUFFIX}"
  old=$(aws configure get "profile.${prof}.role_arn" 2>/dev/null || true)
  [ -n "$old" ] && [ "$old" != "$arn" ] && warn "profile '$prof' pointed at $old; re-pointing it"
  aws configure set "profile.${prof}.role_arn" "$arn"
  aws configure set "profile.${prof}.role_session_name" "${prof}"
  aws configure set "profile.${prof}.source_profile" "$SOURCE_PROFILE"
  aws configure set "profile.${prof}.region" "$AWS_REGION"
  ok "profile '$prof' assumes $arn"
done
