// Let the session role look up any order through this gateway.
// infra/ fills in the values in angle brackets at deploy time.
permit(
  principal == AgentCore::IamEntity::"arn:aws:sts::<ACCOUNT_ID>:assumed-role/<SESSION_ROLE_NAME>",
  action == AgentCore::Action::"orders___get_order_status",
  resource == AgentCore::Gateway::"<GATEWAY_ARN>"
);
