# Manage and operate

What a platform or security team needs before an agent goes to production. Each folder has its own README and code.

- [cost-control](cost-control/): interrupt a session that passes a USD or token threshold, and sum cost by tag.
- [observe-a-session](observe-a-session/): a transcript, a span tree, CloudWatch metrics and CloudTrail records for any session.
- [agents-as-code](agents-as-code/): agent definitions in git, applied field by field, with a release manifest per version, rollback and cleanup.
- [recover-a-session](recover-a-session/): dropped streams, lost create answers, 429s, lost files and replaced self-hosted runners, each broken on purpose and fixed.
- [governance-and-access](governance-and-access/): six IAM policies checked with the policy simulator and Access Analyzer in an 82-row allow and deny matrix.
- [production-readiness.md](production-readiness.md): a checklist for platform and security teams. No code.

AWS's examples cover the network and account controls: a tool runner with no internet access over PrivateLink
(`privatelink`) and a guardrail enforced on every model call in the account (`account-guardrail`). See AWS's
[Claude Managed Agents examples](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-examples.html).
