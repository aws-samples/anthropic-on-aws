#!/usr/bin/env bash
# Deletes the four test roles setup.sh made. Ends leftover sessions and agents first (as the operator role).
source "$(dirname "$0")/lib.sh"

echo "This deletes the roles $OPERATOR_ROLE_NAME, $RUNNER_ROLE_NAME, $AUDITOR_ROLE_NAME and $OLD_NAMES_ROLE_NAME,"
echo "and archives any agent named $AGENT_NAME that an interrupted test left behind."
echo "The session role and the runtime from the quickstart are not touched."
read -r -p "Type yes to continue: " answer
[ "$answer" = yes ] || { echo "Nothing deleted."; exit 0; }

step "Leftover sessions and agents"
if aws iam get-role --role-name "$OPERATOR_ROLE_NAME" >/dev/null 2>&1; then
  python3 "$SAMPLE_DIR/scripts/matrix.py" cleanup
else
  ok "operator role gone; nothing to clean"
fi

step "Roles"
for r in "$OPERATOR_ROLE_NAME" "$RUNNER_ROLE_NAME" "$AUDITOR_ROLE_NAME" "$OLD_NAMES_ROLE_NAME"; do
  if aws iam get-role --role-name "$r" >/dev/null 2>&1; then
    for p in $(aws iam list-role-policies --role-name "$r" --query PolicyNames --output text); do
      aws iam delete-role-policy --role-name "$r" --policy-name "$p"
    done
    aws iam delete-role --role-name "$r"
    ok "deleted $r"
  else
    ok "$r not found"
  fi
done
rm -rf "$RENDERED" "$SAMPLE_DIR/.state.json"
