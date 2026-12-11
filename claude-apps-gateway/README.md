# Claude Apps Gateway

## TL;DR

Claude apps gateway is how enterprises run Claude Code (and Claude Desktop) on AWS without putting AWS credentials on every developer machine. It's a proxy that sits in your AWS account, authenticates developers via corporate SSO, and routes all inference to Amazon Bedrock or Claude Platform on AWS using a single IAM role. No per-seat fee. Developers just run `claude /login` and they're in.

---

## The 30-second pitch

> "You deploy one container in your VPC. It connects to your IdP and to Amazon Bedrock or Claude Platform on AWS. Your developers sign in with corporate SSO — no AWS credentials, no API keys on their machines. You get per-user cost attribution, model access policies by team, and usage telemetry to your own collector. Offboarding is just removing someone from the IdP."

---

---

## How it works (plain English)

![Claude Apps Gateway Architecture](images/architecture.png)

1. **You deploy a container** running `claude gateway --config gateway.yaml` on ECS, EKS, or EC2, behind an internal ALB in their VPC. The gateway is a single Linux binary run as a container, configured by one YAML file with five required sections:

```yaml
listen:       # Where the gateway listens (host, port, public_url)
oidc:         # SSO connection (issuer, client_id, client_secret)
session:      # Token lifetime (jwt_secret, ttl_hours)
store:        # PostgreSQL connection string
upstreams:    # Where inference goes (provider: bedrock or anthropicAws)
```

2. **The container connects to three things:**
   - Their OIDC identity provider (Okta, Entra, etc.) for SSO
   - A PostgreSQL database (Amazon RDS) for sign-in state
   - Amazon Bedrock or Claude Platform on AWS for inference (via an IAM role)

3. **Developers run `claude /login`** on their laptop. A browser opens, they sign in with corporate SSO, and they're connected. No API keys. No AWS profiles. Claude Code works as normal from that point.

4. **Every request goes through the gateway.** The gateway checks the developer is authenticated, verifies the model is in their allowlist, routes to the configured upstream (Amazon Bedrock or Claude Platform on AWS), and logs usage with the developer's identity attached.

---

## What you get

| Capability | How it works |
|-----------|--------------|
| **SSO authentication** | OIDC against Okta, Entra, Google Workspace, Cognito, Keycloak, etc. Short-lived tokens. |
| **Model access by team** | IdP groups map to model allowlists. Engineering gets Opus, contractors get Haiku only. |
| **Per-user cost tracking** | OTLP telemetry stamped with user identity → Datadog, Splunk, CloudWatch, or any OTLP backend. |
| **Spend limits** | Daily/weekly/monthly caps per user, group, or org. Gateway blocks requests when over cap. |
| **Instant offboarding** | Remove from IdP → session expires within 1 hour (configurable). No credential rotation. |
| **No data to Anthropic** | When using Amazon Bedrock, nothing leaves your AWS account boundary. When using Claude Platform on AWS, requests are processed by Anthropic with AWS IAM authentication and billing. |

---

## Prerequisites

These are the prerequisites before starting deployment.

### 1. A private hostname for the gateway

The gateway needs a DNS hostname that resolves to a private IP address (RFC 1918 range like 10.x.x.x or 172.16.x.x). This is enforced by the Claude Code CLI at login time for security reasons: a trusted gateway can push settings that run commands on developer machines, so it must only be reachable on the internal network.

In practice, this means:
- An internal Application Load Balancer in their VPC
- A Route53 private hosted zone (or corporate DNS) pointing a hostname at the ALB
- Developers access it through their existing corporate VPN or on-premises network

Example: `claude-gateway.internal.company.com` resolving to `10.0.1.50`

If your organization numbers its *internal* network from public IPv4 space, the
`gatewayInternalNetworks` managed setting (client **v2.1.268**+) lets `/login` accept a gateway
there. It does not remove the VPN — the signing-in machine's own address must also fall inside
the declared block, so an RFC 1918 VPN pool still fails.

### 2. An OIDC identity provider

The gateway authenticates developers using the OpenID Connect (OIDC) protocol. Register one OAuth application in their IdP with the redirect URI set to `https://<gateway-hostname>/oauth/callback`.

**Supported providers:** Okta, Microsoft Entra ID, Google Workspace, Keycloak, Dex, Amazon Cognito, PingFederate, or any OIDC-compliant provider.

**Not supported:** AWS IAM Identity Center (does not support authorization_code grant for custom applications), SAML-only providers, LDAP without an OIDC bridge.

You will need to provide: the OIDC issuer URL, a client ID, and a client secret.

### 3. An AWS account with Amazon Bedrock access

You need an AWS account where they can create the following resources:
- **Compute**: ECS cluster (Fargate), EKS cluster, or EC2 instances
- **Database**: An RDS PostgreSQL instance (db.t4g.micro is sufficient; the gateway stores only a few KB of sign-in state)
- **Networking**: A VPC with private subnets, an internal ALB, and an imported ACM TLS certificate (use a public ACM cert to skip the first-login fingerprint prompt — see [`cdk/README.md`](cdk/README.md))
- **IAM role**: The gateway's task role needs `bedrock:InvokeModel`, `bedrock:InvokeModelWithResponseStream` and `bedrock:CountTokens` permissions on inference-profile and foundation-model ARNs
- **Model access**: A **one-time, account-level** enablement of each Claude model you list — a Bedrock *console/admin* action, **not** an IAM grant or a gateway responsibility. On Bedrock, Anthropic's models are AWS Marketplace offerings, so first use requires a subscription. Until it's done, invokes return a `403` (often naming `aws-marketplace:ViewSubscriptions` / `aws-marketplace:Subscribe`) even though the IAM policy above is correct. Enable it once as an admin; **do not** add Marketplace permissions to the task role (see [`docs/gotchas.md`](docs/gotchas.md) §8 for why). This is the single most common Bedrock-through-gateway failure.

The IAM policy for the task role looks like:
```json
{
  "Effect": "Allow",
  "Action": [
    "bedrock:InvokeModel",
    "bedrock:InvokeModelWithResponseStream",
    "bedrock:CountTokens"
  ],
  "Resource": [
    "arn:aws:bedrock:<region>:<account>:inference-profile/global.anthropic.*",
    "arn:aws:bedrock:*::foundation-model/anthropic.*"
  ]
}
```

`bedrock:CountTokens` is there because the gateway counts tokens through Bedrock's free `CountTokens` API: an aborted request's input tokens, and from 2.1.295 the counts `/context` and large file reads use. It is not load-bearing: when the call fails the gateway logs one warning per upstream, then falls back to a `max_tokens:1` invoke for an aborted request (so the tokens are still counted, you just pay for the probe) and answers a client's own count with `501`, after which Claude Code counts instead. Two limits are worth knowing before you expect the free path (both verified against Bedrock, us-east-1, 2026-09-15): `CountTokens` accepts only a **bare foundation-model id**, not an inference profile (the gateway strips the `global.`/`us.` prefix itself), and of this example's catalog only `anthropic.claude-haiku-4-5-20251001-v1:0` supports it — `anthropic.claude-opus-5` and `anthropic.claude-sonnet-5` return `ValidationException: The provided model doesn't support counting tokens`. Those two therefore take the fallback whatever the IAM policy says.

The gateway uses **global** cross-region inference profiles (e.g., `global.anthropic.claude-opus-5`), so the IAM prefix is `global.anthropic.*` and any Bedrock region works. Enable Bedrock model access for the models you list; global profiles route to any commercial region, so enable access where global may route. (For data residency, switch the `gateway.yaml` `models:` block and this ARN to a geo prefix — `us.`/`eu.`/`au.`, and `jp.` for some models, since geo coverage varies per model — together; see [`cdk/README.md`](cdk/README.md) "Regions & data residency".)

### 4. Claude Code versions: one pin, two axes

**This example is built and validated on Claude Code `2.1.332`.** That single version is the
gateway server: it sets `CLAUDE_VERSION` in [`cdk/scripts/setup.sh`](cdk/scripts/setup.sh) and
`claudeVersion` in [`cdk/bin/app.ts`](cdk/bin/app.ts), drives the binary download, and is baked
into the container image. Everything documented in this README describes that version's
behaviour, so there are deliberately **no per-feature "requires ≥ 2.1.x" notes below** — the pin
satisfies them all. If you are adapting this example onto a gateway you already run at an older
version, look each feature's floor up at the source rather than trusting a copy here: the
[config reference](https://code.claude.com/docs/en/claude-apps-gateway-config) marks the gated
options, and the [changelog](https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md)
dates them.

**Your developers' CLIs are the second axis, and the pin does not govern them.** A laptop needs
**v2.1.195** at minimum — the first release with the `claude gateway` subcommand and the gateway
login flow — and `claude update` keeps it current. Being newer than that minimum buys fixes the
server pin can't deliver, so it's worth telling a fleet about:

| Client version | What it gives a developer |
|---|---|
| **v2.1.237**, **v2.1.248** | Prompt caching fixed on gateway sessions — the latter a roughly hourly cache miss caused by an OAuth token refresh |
| **v2.1.242** | Honours a policy's `promptCacheTtl` / `subagentPromptCacheTtl` (one-hour prompt cache, [§2](#2-policy-centralized-model-access-and-settings)). Older clients ignore both keys |
| **v2.1.247** | First-run setup no longer exits with "Unable to connect to Anthropic services" when managed settings force gateway sign-in and Anthropic's own endpoints are unreachable — the normal case on a restricted-egress network |
| **v2.1.248**, **v2.1.251** | `/login` no longer hangs on the managed-settings approval dialog; the dialog stops re-appearing on every re-sign-in and narrows to the settings that changed |
| **v2.1.251** | The **Spend limit** bar in `/usage`, for developers behind a gateway with spend limits configured. Needs nothing newer than v2.1.225 on the *server* |
| **v2.1.260** | Bedrock model discovery, token counting and AWS SSO/STS calls no longer fail with "unable to get local issuer certificate" when the corporate root CA is only in the OS certificate store |
| **v2.1.270** | Honours a `pricing.multiplier` **above 1** (the data-residency correction in §5). Older clients ignore a markup and report `/cost` at list price, even though the gateway's caps and spend records already carry it |
| **v2.1.287** | `/model` shows every model in an enforced `availableModels` list. Before it, Bedrock startup model checks could collapse the picker to one Opus row — this example's exact config |
| **v2.1.299** | `forceLoginMethod` from MDM is no longer hidden or replaced by server-managed settings, which this topology always has |
| **v2.1.305** | OpenTelemetry settings the gateway serves are no longer ignored for a whole session that signed in during first-run setup or on the first start after `/logout` (fixed in 2.1.304, itself a version to skip, below) |
| **v2.1.323** | A session whose gateway sign-in expired carries on at the next message once the developer signs in again with `/login` in another terminal; before, it kept failing. Matters with this example's one-hour `session.ttl_hours` |
| **v2.1.327** | On Linux, Claude Code no longer sometimes drops back to the shell while it restarts itself at startup, such as after the first sign-in to a gateway |
| **v2.1.330** | Subagent progress summaries in terminal sessions signed in to a gateway are written from short notes instead of the whole conversation, using far fewer tokens |
| **v2.1.332** | Better recovery for long conversations that hit a request size limit in a proxy or gateway (the gateway's own is `limits.max_request_bytes`, 32 MiB by default), where every message and `/compact` failed with `413` |

**Two client versions to skip.** **2.1.265** made the undocumented `CLAUDE_CODE_USE_GATEWAY`
variable force Cloud-gateway sign-in on its own, so machines that set it alongside an API key,
`apiKeyHelper` or custom auth headers failed every request with "Not signed in to the Cloud
gateway". v2.1.266 restored the old behaviour with no configuration change needed. **2.1.304**
turned tool search on by default behind a gateway, and every request failed where the endpoint
or gateway rejects it; v2.1.305 retries without it. 2.1.304 has been a `stable` channel release,
so a fleet that follows `stable` can land on it.

**Client changes to plan for: 2.1.326 and 2.1.328.** From 2.1.326, terminal and VS Code
sessions with no permission mode set start in auto mode, not Manual, while the organization's
policy hasn't loaded, and take the policy's `defaultMode` once it does. 2.1.328 adds auto mode
for Claude Opus 4.6 and Sonnet 4.6 behind a gateway, and interactive sessions on them with no
permission mode start in it. If your developers should start in Manual, set
`permissions.defaultMode` in the policy rather than relying on the client default.

### 5. Device management (for pushing settings to developers)

You need a way to deploy a JSON file to developer machines. This file tells Claude Code where the gateway is. Common options:
- Jamf (macOS)
- Microsoft Intune (macOS/Windows)
- Ansible/Chef/Puppet (Linux)
- Manual file placement (for testing)

Without this file, developers see the standard login picker instead of the Cloud gateway screen. If you also deploy Claude Desktop, the same MDM tool delivers Desktop's separate managed configuration (the `bootstrapUrl` key) — see ["How developers connect"](#claude-desktop).

---

## The five core capabilities (what the gateway actually does)

### 1. Identity: SSO authentication

**What it does:** Developers sign in with their corporate identity provider via browser SSO. The gateway issues a short-lived bearer token (1 hour by default) that Claude Code uses for all subsequent requests. No AWS credentials, no API keys on developer machines.

**How it's configured:**

```yaml
oidc:
  issuer: https://customer.okta.com/
  client_id: 0oa1example2
  client_secret: ${OIDC_CLIENT_SECRET}
  allowed_email_domains: [customer.com]
  userinfo_fallback: true       # needed for Okta org server

session:
  jwt_secret: ${GATEWAY_JWT_SECRET}   # signs the bearer tokens
  ttl_hours: 1                        # token lifetime; also bounds offboarding latency
```

**Key points:**
- Offboarding: remove a user from the IdP, their session expires within `ttl_hours`
- Groups from the IdP token drive access control (see Policy below)
- Refresh tokens keep developers signed in across restarts without repeated browser logins

---

### 2. Policy: centralized model access and settings

**What it does:** You define policies per IdP group that control which models developers can use, which tools are allowed/denied, and what permissions apply. The gateway delivers these settings to the CLI at sign-in and enforces model access server-side.

**How it's configured:**

```yaml
managed:
  policies:
    # Contractors: restricted to Haiku, no web access
    - match: { groups: [eng-contractors] }
      cli:
        availableModels: [claude-haiku-4-5]
        enforceAvailableModels: true
        permissions:
          deny: ["WebFetch", "WebSearch"]

    # Everyone else: full access
    - match: {}
      cli:
        availableModels: [claude-opus-5, claude-sonnet-4-6, claude-haiku-4-5]
        permissions:
          allow: [Read, Grep, Bash, Edit]
          deny: ["Read(./.env)", "Read(./secrets/**)"]
        disableBypassPermissionsMode: disable
```

**Key points:**
- Policies are evaluated top to bottom, first match wins
- `match: {}` is the catch-all (every authenticated user)
- `availableModels` is enforced both client-side (model picker) and server-side (400 on unauthorized model)
- `disableBypassPermissionsMode: disable` prevents developers from using `--dangerously-skip-permissions`
- Settings refresh hourly; policy changes reach developers within an hour of redeployment
- One-hour prompt caching is opt-in: `promptCacheTtl: 1h`, plus `subagentPromptCacheTtl: 1h` for subagents and background requests ([config reference](https://code.claude.com/docs/en/claude-apps-gateway-config#one-hour-prompt-cache)). Bedrock offers it for every model in this example's catalog, but every upstream you route to must offer it for every model it serves, failover upstreams included: a rejected TTL fails the request with no 5-minute retry. One-hour cache writes [bill at a higher rate](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#pricing)
- This example writes each policy's settings under `cli`. From 2.1.296 the gateway also accepts `code`, the key the [config reference](https://code.claude.com/docs/en/claude-apps-gateway-config#choose-cli-or-code) now recommends: same contents, and it can also reach Claude Desktop's Code tab. The example keeps `cli` because switching needs a `desktop` key and client-side setup, and turns off web search in Claude Desktop — read that section before you rename. A policy can't carry both keys; the gateway refuses to start

**What's enforced server-side vs. client-side:** the gateway sits on the inference path (`/v1/messages`), so it hard-enforces anything about a model request; it cannot enforce what happens on a developer's machine.

| Control | Enforced | Bypassable by a patched client? |
|---|---|---|
| Identity / authentication | Server-side (signed token) | No |
| Model access (`availableModels`) | Server-side at `/v1/messages` → `400` | No |
| Spend caps | Server-side | No |
| Tool permissions / hooks / env (`cli` managed settings) | **Client-side** (delivered to the CLI) | **Yes** |

Tool/permission policies are defense-in-depth (a patched client can ignore them); for a hard boundary use MDM-locked settings on managed devices. The governance guarantees are the server-side rows.

<a id="claude-desktop-overlay"></a>
**Claude Desktop overlay.** The same gateway serves Claude Desktop, but only for policies
that explicitly opt in. `/user/bootstrap` — the endpoint Desktop fetches its config from —
returns `404` unless the matching policy carries a `desktop` key. An empty `desktop: {}`
is enough to opt a policy in, and a `desktop` key on the `match: {}` base layer opts in
every policy that inherits it. Pair it with `bootstrapUrl` on the client side — see
["How developers connect"](#claude-desktop).

```yaml
managed:
  policies:
    - match: { groups: [eng-contractors] }
      cli:
        availableModels: [claude-haiku-4-5]
      desktop:                    # presence of this key is the opt-in
        isLocalDevMcpEnabled: false
        disableAutoUpdates: true
        banner: { enabled: true, text: "Contractor build: internal use only" }
```

The gateway derives most of the bootstrap response from the matched policy's `cli` block:
the model list from `availableModels`, disabled tools from **bare tool-name**
`permissions.deny` entries, the egress allowlist from `sandbox.network.allowedDomains`,
and — when `telemetry.forward_to` is set — an OTLP endpoint pointing back at the gateway,
which fans out to your destinations. Keys with no Desktop equivalent are omitted, including
`hooks` and scoped rules like `Bash(npm *)`; if a restriction matters for Desktop, express
it as a bare tool name.

The `desktop:` block itself holds the Desktop-specific settings that have no CLI
equivalent. Every key is optional (Desktop applies its own default for anything omitted).
A value Desktop would reject **fails gateway boot**, and so does a likely typo of a known
key or sub-key; a key the pinned gateway's bundled Desktop schema doesn't know logs a warning and is
sent to Desktop as written. The block
accepts every released Claude Desktop setting and is validated against Desktop's own schema, so the table
below is the useful subset for a gateway deployment, not the whole accepted set — write any
key from Claude Desktop's [managed configuration reference](https://claude.com/docs/third-party/claude-desktop/configuration)
as a flat key name:

| Key | Effect |
|---|---|
| `modelDiscoveryEnabled` | Whether Desktop fetches `/v1/models` for its picker; `false` relies solely on the policy's model list |
| `coworkTabEnabled`, `isClaudeCodeForDesktopEnabled` | Show or hide the Cowork and Code tabs; both show unless set `false` |
| `chatTabEnabled` | Show or hide the Chat tab — **hidden unless set `true`** |
| `chatAdvancedFileAnalysisEnabled` | Let Claude run code in a local sandbox from the Chat tab to analyse attached files it can't read natively (spreadsheets, presentations). Off unless set `true`; no effect when the policy's `permissions.deny` disables `Bash` |
| `isDesktopExtensionEnabled`, `isDesktopExtensionSignatureRequired` | Desktop extension loading and signature checks |
| `isLocalDevMcpEnabled` | Allow locally defined MCP servers |
| `disableAutoUpdates`, `autoUpdaterEnforcementHours` | Auto-update policy |
| `banner` | Persistent banner in the app: `enabled`, `text`, `backgroundColor`, `textColor`, `linkUrl` |
| `disabledBuiltinTools` | Extra tools to disable — **unioned** with the list derived from bare-name `permissions.deny`, so it can only disable more, never re-enable |
| `coworkEgressAllowedHosts` | Cowork egress allowlist — **replaces** the list derived from `sandbox.network.allowedDomains` |
| `managedMcpServers` | Desktop-only, and an **array** of entries — not the CLI's object, so don't copy one into the other. To push MCP servers to *CLI* clients, set `managedMcpServers` (an object keyed by server name) in the `cli` block instead; that needs **≥ 2.1.259**, which this pin satisfies. Only the `.mcp.json` spelling `mcpServers` is rejected in a `cli` block |

Three traps bite here — a banner that renders nothing, a silently missing Chat tab, and a
bad value that crash-loops the ECS task; all three are written up in
[`docs/gotchas.md`](docs/gotchas.md#20-three-ways-the-desktop-block-itself-bites--hit-live).

If you don't deploy Claude Desktop, leave `desktop` out entirely — `/user/bootstrap` then
returns `404` for every user, which is the safe default. Either way, `/user/bootstrap` is
on the same host and port as everything else, so the internal ALB needs no new listener
rule or target group.

**Audit events.** Each bootstrap fetch is logged as `desktop_bootstrap.serve` or
`desktop_bootstrap.denied`; the denial carries a reason (`not_configured`,
`policy_not_opted_in`, or `no_policy_matched`) plus the user's identity. Those land in the
task's stderr → CloudWatch (`/claude-gateway/gateway`) alongside `session.mint`,
`inference`, and the rest.

---

### 3. Telemetry: per-user usage attribution

**What it does:** The gateway relays OpenTelemetry Protocol (OTLP) metrics to a destination you configure. Each export is stamped with the developer's identity (user ID, email, groups), so you get per-user cost and usage breakdowns with no developer-side configuration.

**How it's configured:** this example ships with a ADOT collector sidecar in the same Fargate task — the gateway sends OTLP to localhost, and the collector forwards to CloudWatch via SigV4 using the task role:

```yaml
telemetry:
  forward_to:
    - url: http://localhost:4318
      metrics: true     # token counts, latency, model (default: true)
      logs: false       # bash commands, file paths (opt-in, sensitive)
      traces: false     # full tool inputs (opt-in, most sensitive)
```

See [`docs/deployment.md`](docs/deployment.md#telemetry) for deployment details. Any OTLP-compatible backend works — swap `url` (and add `headers` if needed) for Datadog, Splunk, or a self-hosted collector.

**Key points:**
- Metrics include: token counts, model used, user identity, request latency
- Logs and traces are opt-in and carry sensitive data (commands, file paths)
- The gateway itself does not log or store prompt/completion content
- Configuring `telemetry.forward_to` automatically pushes OTEL environment variables to all connected clients

> [!NOTE]
> That per-user identity lives in the gateway's own records: its audit log and these
> metrics. Unless the Bedrock upstream sets `assume_role`, AWS sees every Bedrock call
> under the gateway's one IAM principal, so CloudTrail and Bedrock invocation logs don't
> split by developer. [Cost attribution on AWS](https://code.claude.com/docs/en/claude-apps-gateway-on-aws#cost-attribution)
> covers per-developer and per-team attribution in AWS's records; this example's
> opt-in flag for the per-developer route is below. See also
> [`docs/gotchas.md` §21](docs/gotchas.md#21-cloudtrail-shows-one-principal-for-every-developer).

#### Per-developer AWS attribution

Off by default. Set `PER_DEVELOPER_ATTRIBUTION=true` (in `cdk/.env` for `deploy.sh`, or
exported for `setup.sh`; `-c perDeveloperAttribution=true` plus a stamped
`BEDROCK_ROLE_ARN` if you run CDK by hand) and the deploy:

- adds `<name>-bedrock-role`, which holds the Bedrock policy and trusts only the task
  role. The task role keeps `sts:AssumeRole` on it and its CloudWatch grant, and loses
  its own Bedrock grant
- stamps `assume_role` with `session_name: email` into the Bedrock upstream
- adds an STS interface VPC endpoint

Each developer's Bedrock calls then reach AWS as
`arn:aws:sts::<account>:assumed-role/<name>-bedrock-role/<email>` in CloudTrail and
Bedrock model invocation logs. To see spend per developer in AWS billing, use a billing
export that includes IAM principal data; see
[IAM principal cost allocation](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/iam-principal-cost-allocation.html).
How the gateway caches the sessions, and which calls stay on a shared session, is in the
[config reference](https://code.claude.com/docs/en/claude-apps-gateway-config#per-developer-aws-cost-attribution).

Before turning it on:

- **Gateway version.** `assume_role` needs 2.1.281 or later
  ([config reference](https://code.claude.com/docs/en/claude-apps-gateway-config#per-developer-aws-cost-attribution));
  older gateways refuse to start on the key.
- **Toggling on a running deployment.** `setup.sh` removes the previous mode's IAM grants
  only after the rolling deploy finishes. `deploy.sh` doesn't: CloudFormation changes IAM
  before the service rolls, so requests can return 403 for a few minutes. Toggle in a
  quiet window.
- **Reused VPC.** With `CREATE_VPC_ENDPOINTS=false`, the VPC must give the tasks a path
  to `sts.<region>.amazonaws.com` (an STS endpoint they can reach on 443, or the NAT).
- **Every Bedrock upstream needs the block.** If you add a failover upstream, copy
  `assume_role` into it. The task role has no Bedrock grant in this mode, so an upstream
  without it fails with 403.
- **Gateway budgets don't change.** Spend caps and the admin cost report come from the
  gateway's own meter ([§5](#5-spend-caps-per-user-budget-enforcement)), not from AWS
  billing.

---

### 4. Routing: inference with failover

**What it does:** The gateway holds the upstream credential and routes inference to Amazon Bedrock or Claude Platform on AWS on behalf of developers. It translates between the Anthropic Messages API (what Claude Code speaks) and the provider's API. You can configure multiple upstreams for failover across regions or accounts.

**How it's configured:**

```yaml
# Amazon Bedrock — any region (global inference profiles)
upstreams:
  - provider: bedrock
    region: us-east-1     # any region; global profiles resolve everywhere
    auth: {}              # uses ECS task role / instance profile

# Explicit catalog → global cross-region inference profiles, so the config is
# region-agnostic. (For data residency, swap global. for a geo prefix: us./eu./au.,
# and jp. for some models — geo coverage varies per model.)
auto_include_builtin_models: false
models:
  - id: claude-opus-5
    label: Claude Opus 5
    upstream_model: { bedrock: global.anthropic.claude-opus-5 }
  - id: claude-haiku-4-5
    label: Claude Haiku 4.5   # no short alias — dated profile id
    upstream_model: { bedrock: global.anthropic.claude-haiku-4-5-20251001-v1:0 }
```

```yaml
# Claude Platform on AWS
upstreams:
  - provider: anthropicAws
    region: us-east-1
    workspace_id: wrkspc_01ABCDEFGHIJKLMN
    auth:
      api_key: ${ANTHROPIC_AWS_API_KEY}
    # OR use IAM role (SigV4):
    # auth: {}

auto_include_builtin_models: true
```

```yaml
# Advanced: multi-region failover with provisioned throughput (Bedrock)
upstreams:
  - name: bedrock-pt
    provider: bedrock
    region: us-east-1
    auth: {}

  - name: bedrock-od
    provider: bedrock
    region: us-west-2
    auth: {}

models:
  - id: claude-opus-5
    label: Claude Opus 5
    upstream_model:
      bedrock-pt: arn:aws:bedrock:us-east-1:111111111111:provisioned-model/abcdef
      bedrock-od: us.anthropic.claude-opus-5
```

**Key points:**
- Failover is automatic: 5xx, 429, and timeouts try the next upstream; 4xx does not, except a `404` — so a model missing from one upstream falls through to one that has it
- Cross-region is supported (gateway in us-east-1, Amazon Bedrock in eu-west-1)
- Cross-account is supported (each upstream can have different credentials)
- `auth: {}` uses the AWS default credential chain (ECS task role, IRSA, instance profile)
- Claude Platform on AWS uses standard Anthropic model IDs (claude-sonnet-4-6), not Bedrock ARNs
- Changing providers requires only a config change and redeploy, no developer action

---

### 5. Spend caps: per-user budget enforcement

**What it does:** Set daily, weekly, or monthly spend limits per user, group, or organization. When a developer exceeds their cap, the gateway returns 429 and blocks further requests until the period resets or an admin raises the limit.

**Why it's off by default:** the admin API is disabled in the shipped config
because enabling it turns Postgres into the durable system of record for spend
counters, an audit log, and per-developer PII. The example's RDS is deliberately
disposable (`removalPolicy: DESTROY`, `deletionProtection: false`, 1-day backups,
single-AZ), so turning this on is a conscious opt-in, not a default.

**How to enable it** — three steps. This is a deliberate opt-in, so neither track
provisions the admin keys for you; the code you need is below.

> [!IMPORTANT]
> All three steps must land **together**, in the same deploy. The gateway expands
> `${GATEWAY_ADMIN_WRITE_KEY}` when it reads the config, so a half-applied change
> fails in one of two ways:
> - **Config block without the secrets injected** → the container dies at boot with
>   `undefined env var in config: GATEWAY_ADMIN_WRITE_KEY` (a crash-loop, not a 401).
> - **Secrets injected without the config block** → the admin routes are never
>   mounted, and requests fall through to developer-session auth, so `curl` gets
>   `auth.denied` / `missing_token` even though the key is correct.

**1. Mint the admin keys as secrets** (≥32 chars each — `openssl rand -base64 32`
gives 44), the same way the JWT/OIDC secrets are created:

```bash
aws secretsmanager create-secret --name claude-gateway-admin-write-key \
  --secret-string "$(openssl rand -base64 32)" --region "$AWS_REGION"
aws secretsmanager create-secret --name claude-gateway-admin-read-key \
  --secret-string "$(openssl rand -base64 32)" --region "$AWS_REGION"
```

**2. Inject them into the container**, alongside `GATEWAY_JWT_SECRET` /
`OIDC_CLIENT_SECRET`. Note it is the **execution** role that reads secrets (the ECS
agent resolves them before the container starts), not the task role.

- **CDK** (`cdk/lib/claude-gateway-stack.ts`) — look up the two secrets and add them
  to the container's `secrets:` map. `ecs.Secret.fromSecretsManager` grants the
  execution role `secretsmanager:GetSecretValue` for you, so there is no separate
  IAM edit:
  ```ts
  const adminWriteSecret = secretsmanager.Secret.fromSecretNameV2(
    this, 'AdminWriteKey', `${gatewayName}-admin-write-key`);
  const adminReadSecret = secretsmanager.Secret.fromSecretNameV2(
    this, 'AdminReadKey', `${gatewayName}-admin-read-key`);

  // ...then inside the container definition's `secrets:` map:
  GATEWAY_ADMIN_WRITE_KEY: ecs.Secret.fromSecretsManager(adminWriteSecret),
  GATEWAY_ADMIN_READ_KEY:  ecs.Secret.fromSecretsManager(adminReadSecret),
  ```
- **`setup.sh`** — resolve the two ARNs next to the existing ones (phase 4), add them
  to the exec-role secrets policy (phase 5a), and add them to the container `secrets`
  array (phase 6):
  ```bash
  # phase 4, alongside JWT_SECRET_ARN / OIDC_SECRET_ARN:
  ADMIN_WRITE_ARN="$(aws_q secretsmanager describe-secret \
    --secret-id "${PROJECT}-admin-write-key" --query ARN)"
  ADMIN_READ_ARN="$(aws_q secretsmanager describe-secret \
    --secret-id "${PROJECT}-admin-read-key" --query ARN)"
  ```
  ```diff
   # phase 5a — EXEC_SECRETS_POLICY Resource list:
  -   "Resource":["${JWT_SECRET_ARN}","${OIDC_SECRET_ARN}","${DB_SECRET_ARN}"]},
  +   "Resource":["${JWT_SECRET_ARN}","${OIDC_SECRET_ARN}","${DB_SECRET_ARN}",
  +               "${ADMIN_WRITE_ARN}","${ADMIN_READ_ARN}"]},
  ```
  ```diff
   # phase 6 — container `secrets` array (add --arg adminWriteArn/adminReadArn to
   # the surrounding `jq` call so these expand):
     {name: "DB_PASSWORD", valueFrom: ($dbArn + ":password::")}
  +   ,{name: "GATEWAY_ADMIN_WRITE_KEY", valueFrom: $adminWriteArn}
  +   ,{name: "GATEWAY_ADMIN_READ_KEY", valueFrom: $adminReadArn}
  ```

**3. Uncomment the `admin:` block** in **`cdk/gateway.yaml.template`** — not the
generated `gateway.yaml`, which `stamp-config.sh` overwrites on every deploy — then
redeploy:

```yaml
admin:
  write_keys:
    - { id: terraform, key: "${GATEWAY_ADMIN_WRITE_KEY}" }
  read_keys:
    - { id: reporting, key: "${GATEWAY_ADMIN_READ_KEY}" }
  # Optional. `admin_groups` lets members of an IdP group call the admin API with
  # their session bearer token instead of a key; `blocked_message` is appended to
  # the 429 a capped developer sees. The block is validated strictly — unknown
  # keys are rejected at boot.
  blocked_message: "Contact platform-team@company.com to request a higher limit."
```

Because the config is **baked into the image**, editing the template only takes
effect once a new image is built and the service points at it. `setup.sh` handles
this automatically (its default image tag hashes the stamped config, so a config
edit produces a new tag and a real rebuild). On the CDK track, build and push a new
tag and re-run pass 2 with `-c imageTag=<new-tag>` — see
[`docs/deployment.md`](docs/deployment.md#track-b--cdk-two-pass).

> ⚠️ **Harden RDS before relying on this.** Enabling admin makes Postgres hold
> durable spend + audit + PII. The shipped database is disposable — enable deletion
> protection, a longer backup window, and multi-AZ first. See
> [cdk/README.md → "Before going to production"](cdk/README.md#before-going-to-production).

Then set caps via the admin API (not in YAML):

```bash
# Org-wide default: $500/month per developer
curl -X POST https://<gateway>/v1/organizations/spend_limits \
  -H "x-api-key: $GATEWAY_ADMIN_WRITE_KEY" \
  -H "Content-Type: application/json" \
  -d '{"scope":{"type":"organization"},"amount":"50000","period":"monthly"}'

# Contractors: $100/day each
curl -X POST https://<gateway>/v1/organizations/spend_limits \
  -H "x-api-key: $GATEWAY_ADMIN_WRITE_KEY" \
  -H "Content-Type: application/json" \
  -d '{"scope":{"type":"rbac_group","rbac_group_id":"contractors"},"amount":"10000","period":"daily"}'
```

**Key points:**
- Amounts are in USD cents (50000 = $500)
- Caps are per-seat defaults, not shared pools (each member gets their own limit)
- Spend is estimated from token counts (circuit breaker, not an invoice)
- If Postgres is unavailable, enforcement fails open by default (inference continues)
- Set `enforcement.fail_closed_on_error: true` to block all requests when Postgres is down
- The admin API mirrors Anthropic's public Admin API, so existing SDK clients work with a base_url change

#### Metering at your real Bedrock rate: endpoint tier and negotiated rates

The meter resolves **one rate per model** from the model ID, with no notion of which Bedrock
endpoint tier served the request, and its built-in table is Anthropic USD list price. Bedrock
prices the two tiers differently:

| Endpoint | Model IDs | Price | Opus 5 in/out per Mtok |
|---|---|---|---|
| **Global** | `global.anthropic.*` — what this example ships | List price, no premium | $5.00 / $25.00 |
| **Geographic / in-region** | `us.` `eu.` `au.` `jp.`, or a bare in-region id | **+10% on every rate** | $5.50 / $27.50 |

The `pricing:` block is where you correct this. Uncomment it in **`cdk/gateway.yaml.template`**
(not the generated `gateway.yaml`) and redeploy, same as step 3 above. It needs an `admin:` block
**or** a `managed:` block with at least one policy — those are its two readers, the spend meter
and the `modelPricing` setting pushed to clients — and this example ships `managed:`, so both are
live here. Because the rates also reach signed-in developers, a correction here fixes what their
`/cost` and your telemetry report, not just the caps.

**For the geographic tier, that is one line:**

```yaml
pricing:
  multiplier: 1.1   # geo/in-region endpoints bill 10% over list
```

`multiplier` scales every metered amount, list-priced or overridden, web search included. Its
range is `> 0` and `<= 10`, so the same knob expresses a negotiated discount
(`multiplier: 0.85`) and one value covers both directions at once — `1.1 × 0.85 = 0.935`.

Two things to expect after setting a markup. The boot log warns that spend limits now count
1.1× the price, so developers reach existing caps sooner — raise them if that isn't what you
want. And a markup is only *honoured* by a developer's CLI on **v2.1.270+** (the client axis in
[§4](#4-claude-code-versions-one-pin-two-axes), not something the server pin can deliver): until
the fleet catches up, caps and the gateway's own spend records carry the markup while `/cost`
still reports list price. A discount has no such client floor.

`overrides` rows, USD per million tokens, are still what you need in two cases:

- **Per-model rates** — a contract that prices Opus differently from Haiku, rather than one
  scalar off list:
  ```yaml
  pricing:
    overrides:   # us-east-1 geo tier, 2026-09-15 — re-check per region and model
      - { upstream: bedrock, model: us.anthropic.claude-opus-5,   input: 5.50, output: 27.50, cache_read: 0.55, cache_write: 6.875 }
      - { upstream: bedrock, model: us.anthropic.claude-sonnet-5,  input: 2.20, output: 11.00, cache_read: 0.22, cache_write: 2.75  }
      - { upstream: bedrock, model: us.anthropic.claude-haiku-4-5-20251001-v1:0, input: 1.10, output: 5.50, cache_read: 0.11, cache_write: 1.375 }
  ```
  These rows are already the geo-tier rate, and `multiplier` applies on top of a row, so use
  them *instead of* `multiplier: 1.1`, not with it (both together meter 1.21×). Name each model
  by the id the gateway sends Bedrock, date suffix included where the model has one: an
  undated `us.anthropic.claude-haiku-4-5` row matches nothing. A model you don't list
  silently falls back to list price. A row has one `cache_write` rate and the meter applies
  it to one-hour cache writes too, so with `promptCacheTtl: 1h` these rows under-count
  them (geo-tier Opus 5: 6.875 metered, 11.00 billed). The built-in rates, which `multiplier`
  scales, price both TTLs correctly on gateway 2.1.286 and later.
- **More than one upstream on different rate cards** — `multiplier` is a single value for the
  whole gateway, so the failover stacks the template sketches (an in-region primary with a
  global fallback, or `bedrock` alongside a first-party upstream on its own rate card and its
  own discount) can't be priced with one. Only `overrides`, whose rows are per-upstream, can
  separate them.

---

## Deployment summary

The gateway is a single Linux binary run as a container. The config is one YAML file with five required sections:

```yaml
listen:       # Where the gateway listens (host, port, public_url)
oidc:         # SSO connection (issuer, client_id, client_secret)
session:      # Token lifetime (jwt_secret, ttl_hours)
store:        # PostgreSQL connection string
upstreams:    # Where inference goes (provider: bedrock, region, auth)
```

**Deployment options:**

| Option | Best for |
|--------|----------|
| ECS Fargate + Internal ALB | Most customers. Serverless, no instances to manage. |
| EKS + Internal Ingress | Customers already on Kubernetes. Use IRSA for Amazon Bedrock auth. |
| EC2 + Internal ALB | Simple. Instance profile for Amazon Bedrock auth. |

**We have a [CDK stack](cdk/)** that deploys the full setup (ECS + ALB + RDS + IAM + DNS), and an idempotent [`setup.sh`](cdk/scripts/setup.sh) that provisions the same deployment via the AWS CLI. The step-by-step walkthrough for both — prerequisites, deploy, verify — is **[`docs/deployment.md`](docs/deployment.md)**.

---

## How developers connect

Admins push one JSON file to developer machines via MDM (Jamf, Intune, etc.):

```json
{
  "forceLoginMethod": "gateway",
  "forceLoginGatewayUrl": "https://claude-gateway.internal.company.com",
  "parentSettingsBehavior": "merge"
}
```

The first two keys point `/login` at the gateway. The third is the one that's easy to
miss: Claude Desktop delivers the gateway's policy to the Claude Code sessions it
launches as *parent settings*, and Claude Code **ignores parent settings** on any
machine that has an admin-deployed managed source unless the highest-priority source
sets `parentSettingsBehavior: "merge"`. Without it, those embedded sessions run with
none of the gateway's restrictions and **nothing warns you**. Machines where developers
sign in through `/login` don't need it (every invocation fetches policy from the gateway
directly), but it's harmless there — so push all three keys everywhere.

Deploy that file to each device, typically via your MDM platform. The file path differs by platform:

| Platform | Path |
|----------|------|
| macOS | `/Library/Application Support/ClaudeCode/managed-settings.json`, or the `com.anthropic.claudecode` managed preferences domain |
| Linux and WSL | `/etc/claude-code/managed-settings.json` |
| Windows | `C:\Program Files\ClaudeCode\managed-settings.json`, or Group Policy via the HKLM registry |

Only the **highest-priority** admin source's value counts, and these are not merged
across sources: an HKLM registry policy or a macOS managed-preferences plist outranks
the `managed-settings.json` file, and the gateway's own `managed.policies[].cli` block
outranks both. So if you deliver policy via Group Policy or a configuration profile, put
all three keys *there* rather than in the file — and mirror `parentSettingsBehavior` into
the gateway policy's `cli` block too, since that's what wins on connected machines.

After that, developers just run `claude /login` → press Enter → browser SSO → done.

### Claude Desktop

Claude Desktop connects to the same gateway through a **different** MDM key, in Desktop's
own managed configuration — not the two `forceLogin*` keys above:

```json
{ "bootstrapUrl": "https://claude-gateway.internal.company.com/user/bootstrap" }
```

Desktop derives the OIDC issuer from that URL, runs the same browser SSO, and fetches its
configuration from the gateway instead of from Anthropic. It needs a **server-side opt-in
as well**: `/user/bootstrap` returns `404` unless the policy matching the user carries a
`desktop` key. See ["Claude Desktop" under capability 2](#claude-desktop-overlay) for that half.

A developer who uses both the CLI and Desktop signs in to each separately; the gateway
session isn't shared between them.

---

## Quick verification after deployment

Run these in order. If any fails, the error tells you exactly where to look:

```bash
# 1. Gateway is up and OIDC is configured
curl https://<gateway>/.well-known/oauth-authorization-server

# 2. Postgres is writable (device auth flow works)
curl -X POST https://<gateway>/oauth/device_authorization

# 3. Open verification_uri_complete in browser → SSO → "signed in"
```

---

## FAQ

**Q: How much does it cost?**
No license fee. Approximately $37/month for minimal AWS infrastructure (ECS $9 + RDS $12 + ALB $16). Plus Amazon Bedrock inference (same as without the gateway).

**Q: Can CI/CD pipelines use the gateway?**
No. Gateway requires browser SSO. Configure CI against Amazon Bedrock directly with IAM credentials.

**Q: What about Claude Desktop / Cowork?**
Supported, with an opt-in on both sides. Client side: set `bootstrapUrl` to `<public_url>/user/bootstrap` in Claude Desktop's own managed configuration — that's a different key from the CLI's `forceLoginGatewayUrl`. Server side: the policy matching the user must carry a `desktop` key, or `/user/bootstrap` returns `404`. Model access and policy then follow the same per-group rules as the CLI. See ["Claude Desktop overlay"](#claude-desktop-overlay). Separately, if Desktop launches embedded Claude Code sessions, `parentSettingsBehavior: "merge"` must be in the winning managed source or those sessions get none of the gateway's policy.

**Q: Can they fail over between regions?**
Yes. Configure multiple upstreams with different regions. The gateway tries them in order and fails over on 5xx/429.

**Q: Can the gateway run in one account and call Amazon Bedrock in another?**
Yes. Each upstream can have its own credentials (cross-account assumed roles).

**Q: What if Postgres goes down?**
Existing signed-in developers keep working (tokens validate locally). New sign-ins fail until Postgres recovers. Spend enforcement fails open by default.

---

## Known limitations

- Server-side web search is disabled through the gateway
- No Helm chart provided (use a standard Kubernetes Deployment)
- Admin UI covers spend limits only: in Claude Desktop 4.23118.0 or later, members of `admin.admin_groups`
  can manage them ([overview](https://code.claude.com/docs/en/claude-apps-gateway)). Other configuration is the YAML file; redeploy to change it.
  The [related sample](#related-sample-admin-center-and-add-ons) shows one way to edit and redeploy it from a web console
- One OIDC issuer per gateway instance (multi-tenant needs multiple gateways)
- CI/CD pipelines cannot authenticate through the gateway (browser SSO required)

---

## Related sample: Admin Center and add-ons

[Governance for Claude apps gateway on AWS](https://github.com/aws-samples/sample-governance-for-claude-apps-gateway-on-aws)
is a separate aws-samples repository. It starts from this sample and adds an example web Admin Center and optional
add-ons for running Claude Code and Claude Desktop across an organization on Amazon Bedrock. It is sample code too,
maintained in its own repository. The [official docs](https://code.claude.com/docs/en/claude-apps-gateway) remain the
reference for gateway behavior, and the Admin Center expects Amazon Cognito as the identity provider.

- **People and offboarding:** everyone in the user pool with their groups, the policy that applies to them, spend and
  last seen; suspend or remove a person
- **Policies by group:** edit `managed.policies` (models, default model, permission mode, Claude Desktop settings),
  check the draft against the gateway, then publish, build and deploy, with a history of each deploy
- **Spend limits:** daily, weekly or monthly caps per group and per person through the gateway's admin API, and
  requests for a higher cap with rules for automatic approval
- **Usage and cost:** tokens and estimated spend by model and person from Claude Code telemetry, and per request from
  the Amazon Bedrock model invocation log
- **Audit and health:** searchable gateway audit events, request outcomes and latency, and Claude client versions
- **Network:** the internal load balancer used here, or an internet-facing one behind AWS WAF for Claude Desktop
- **Add-ons:** web search through Amazon Bedrock AgentCore, and an Amazon Bedrock guardrail

---

## Resources

| Resource | Link |
|----------|------|
| **Deployment guide (this repo)** | [`docs/deployment.md`](docs/deployment.md) |
| Field guide to deployment traps (this repo) | [`docs/gotchas.md`](docs/gotchas.md) |
| Official docs | https://code.claude.com/docs/en/claude-apps-gateway |
| Config reference | https://code.claude.com/docs/en/claude-apps-gateway-config |
| Deployment & ops | https://code.claude.com/docs/en/claude-apps-gateway-deploy |
| Spend limits | https://code.claude.com/docs/en/claude-apps-gateway-spend-limits |
| CDK stack (this repo) | [`cdk/`](cdk/) |
| Admin Center and add-ons (related sample, separate repo) | [Governance for Claude apps gateway on AWS](https://github.com/aws-samples/sample-governance-for-claude-apps-gateway-on-aws) |
