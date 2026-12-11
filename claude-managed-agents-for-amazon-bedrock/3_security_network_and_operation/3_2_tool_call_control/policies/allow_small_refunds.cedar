// Let the session role refund under 100 USD. A larger refund matches no permit, so it is denied.
// infra/ fills in the values in angle brackets at deploy time.
permit(
  principal == AgentCore::IamEntity::"arn:aws:sts::<ACCOUNT_ID>:assumed-role/<SESSION_ROLE_NAME>",
  action == AgentCore::Action::"orders___refund_order",
  resource == AgentCore::Gateway::"<GATEWAY_ARN>"
)
when { context.input.amount < 100 };
