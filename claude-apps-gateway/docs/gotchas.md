# Gotchas & field notes — Claude apps gateway on AWS

A field guide for anyone deploying this solution. Each entry is a real trap: the
symptom you'll see, why it happens, and the fix. Items marked **[hit live]** were
encountered during an actual deploy of *this* example; the rest are design-level
traps the architecture is built to avoid.

The theme: **most failures are not in the gateway — they're in the environment
around it** (networking, model access, TLS, IAM, image packaging). Static checks
(`cdk synth`, `bash -n`, YAML parse) catch none of the runtime ones below; only a
live deploy does.

---

## 1. Telemetry: `forward_to.url` must be the bare origin, not the OTLP path  **[hit live]**

**Symptom:** the gateway boots fine and relays telemetry, but every export logs:
```
otel forward to https://monitoring.<region>.amazonaws.com/v1/metrics failed: Error: 404 Not Found
```

**Why:** the gateway appends the OTLP-standard signal path itself (`/v1/metrics`
for metrics, `/v1/logs`, `/v1/traces`) — same convention every OTLP HTTP
exporter follows. Configuring `forward_to.url` as
`https://monitoring.<region>.amazonaws.com/v1/metrics` (i.e. already including
the suffix) makes the actual request go to `.../v1/metrics/v1/metrics`, which
404s. The upstream config docs' own examples confirm this: they show a bare
origin (`https://otel-collector.internal.example.com`,
`https://api.datadoghq.com/api/v2/otlp`) with no signal-specific suffix.

**Fix:** point `forward_to.url` at `https://monitoring.<region>.amazonaws.com`
— no `/v1/metrics`. `gateway.yaml.template` and `gateway.yaml.example` in this
repo already do this correctly; this entry exists because an earlier draft of
the CloudWatch-direct migration got it wrong and only a live deploy caught it
(the gateway logs the failure but doesn't fail boot or the client request —
telemetry silently drops).

---

## 2. Telemetry: OTLP-ingested metrics don't show up in `list-metrics`/`get-metric-data`  **[hit live]**

**Symptom:** the gateway relays telemetry with zero errors, but `list-metrics` /
`get-metric-data` / `get-metric-statistics` return empty even minutes after real traffic.

**Why:** those classic APIs only surface `PutMetricData`-style metrics. OTLP-ingested
metrics land in a separate PromQL-native backend — no propagation delay involved, those
APIs simply never return OTLP data.

**Fix:** verify via the PromQL HTTP API (`https://monitoring.<region>.amazonaws.com/api/v1/query`,
SigV4-signed) or a PromQL-aware surface (Query Studio, Grafana), e.g. `{"claude_code.session.count"}`.

---

## 3. Telemetry: ADOT collector sidecar handles SigV4 auth

This example runs an **ADOT collector sidecar** in the same Fargate task.
The gateway sends OTLP to `http://localhost:4318` (the ADOT container), which
forwards metrics to CloudWatch using **SigV4 via the ECS task role** — no bearer
token or API key to manage or rotate. The task role needs
`cloudwatch:PutMetricData` (already granted in the CDK stack / `setup.sh`).

The ADOT sidecar is marked **non-essential**: if the agent crashes, the gateway
continues serving inference traffic. `CLAUDE_GATEWAY_ALLOW_LOOPBACK=1` is set on
the gateway container to permit forwarding to the localhost destination (the
gateway's SSRF guard blocks loopback by default).

Logs and traces need additional ADOT pipeline configuration and are out of scope — this
example ships `logs: false` / `traces: false`.

---

## 4. Baked config must be world-readable in the image  **[hit live]**

**Symptom:** every gateway task crash-loops; logs:
```
claude gateway: EACCES: permission denied, open '/etc/claude/gateway.yaml'
```

**Why:** the distroless image runs as the `nonroot` uid (65532). Two ways to
land here: the file itself isn't readable, *or* its parent dir isn't traversable.

- If your build stamps `gateway.yaml` via `mktemp` (mode `0600`, owner-only) and
  then `COPY`s it, the file lands root-owned and unreadable by `nonroot`.
- The obvious one-liner fix — `COPY --chmod=0644 gateway.yaml /etc/claude/gateway.yaml`
  — is **not enough on Docker/BuildKit**: the `--chmod` also stamps the
  *auto-created* `/etc/claude` parent at `0644`, dropping its traverse (execute)
  bit, so `nonroot` can't enter the directory → same `EACCES`. (podman's builder
  doesn't propagate the mode to the parent, so the one-liner *appears* to work
  there — an easy way to ship this bug if you only test on podman.)

**Fix:** assemble `/etc/claude` in a small builder stage with explicit modes
(dir `0755`, file `0644`), then copy the finished tree into the shell-less
distroless image — `COPY --from` preserves the modes verbatim on every builder:

```dockerfile
FROM debian:12-slim AS config
COPY gateway.yaml /tmp/gateway.yaml
RUN mkdir -p /out/etc/claude \
 && cp /tmp/gateway.yaml /out/etc/claude/gateway.yaml \
 && chmod 0755 /out/etc/claude \
 && chmod 0644 /out/etc/claude/gateway.yaml

FROM gcr.io/distroless/cc-debian12:nonroot
COPY --from=config /out/etc/claude /etc/claude
```

> Takeaway: any file you bake into a non-root distroless image needs an
> explicit readable mode **and** a traversable parent dir. This bites silently —
> the build succeeds, the container only fails at runtime — and it's
> builder-dependent, so a green build on one engine doesn't clear the other.

---

## 5. The ALB pattern opens 443 to the world by default  **[hit live]**

**Symptom (CDK):** the synthesized template has a security-group ingress of
`CidrIp: 0.0.0.0/0` on port 443, even though you created a separate, restricted SG.

**Why:** `ApplicationLoadBalancedFargateService` creates its **own** load-balancer
security group and, with `openListener: true` (the default), opens the listener
port to `0.0.0.0/0`. A separate SG you build by hand is never attached — it just
dangles.

**Fix:** set `openListener: false` on the pattern, then restrict the pattern's own
LB SG explicitly:
```ts
const svc = new ecsPatterns.ApplicationLoadBalancedFargateService(this, 'Gateway', {
  /* … */ openListener: false,
});
svc.loadBalancer.connections.allowFrom(ec2.Peer.ipv4(ingressCidr), ec2.Port.tcp(443));
```

> Takeaway: for a credential-holding internal service, audit the
> *synthesized* SG rules — don't trust that a hand-rolled SG is the one in effect.
> (Hand-rolled `setup.sh`-style scripts have the mirror risk: leaking an over-open
> `0.0.0.0/0:5432` on RDS. RDS ingress must be from the task SG only, never a CIDR.)

---

## 6. An internal ALB is unreachable from a laptop — and you can't fix that with public exposure  **[hit live]**

**Symptom:** `claude /login` from a laptop reports
`Could not resolve gateway host …`, or the connection times out.

**Why:** the gateway is **internal by design** — its hostname must resolve to
**private IPs only**. The CLI's `/login` *rejects any public-resolving address*,
because a trusted gateway can push settings that run commands on developer
machines. So you cannot "just expose it":
- **CloudFront / public ALB / ngrok / a public IP** → the CLI refuses with
  `…resolves to the public (or unrecognized) address…`. These let you `curl` but
  break the real `/login` flow.
- A laptop with **no path into the VPC** simply can't route to the private ALB at
  all, regardless of security-group rules.

**Fix:** provide a **private network path** + **private DNS resolution**:
- AWS Client VPN, site-to-site VPN, Direct Connect, or Transit Gateway, **or**
  work from inside the VPC (WorkSpaces / Cloud Desktop).
- `<public_url>` must resolve to the ALB's private IP *on the laptop* — a private
  Route 53 zone resolves only inside the VPC, so laptops need a Resolver inbound
  endpoint, corp DNS forwarding, or the record in a zone they already use.
- The security-group rule that matters is allowing 443 from the **VPN/client
  CIDR** (`ingressCidr`), *not* a laptop's public IP.

> Takeaway: this is the **#1 "it doesn't work from my laptop"** failure.
> Connectivity + private DNS is a hard prerequisite, not an afterthought. Plan it
> before you deploy. (See `connectivity.md`.)

---

## 7. IPv4-only internal ALB — dual-stack returns public AAAA  **[verified live]**

**Symptom:** `/login` rejects the gateway as public even though the ALB is
"internal".

**Why:** an internal **dual-stack** ALB hands back **public-range AAAA** records.
The CLI checks *every* resolved address and requires all of them to be private, so
one public AAAA fails the check.

**Fix:** make the ALB **IPv4-only** (`ipAddressType: ipv4`). Verified on the live
deploy: the internal IPv4 ALB resolved to `10.0.x.x` only, with **no AAAA records**.

---

## 8. Bedrock model access is a separate, non-IAM prerequisite

**Symptom:** invoke returns `AccessDeniedException` — or a `403` naming
`aws-marketplace:ViewSubscriptions` / `aws-marketplace:Subscribe` — even though the
`bedrock:InvokeModel*` IAM policy is correct.

**Why:** on Bedrock, Anthropic's models are AWS Marketplace offerings, so the first
use of a model in an account requires a one-time, **account/console-level**
model-access grant (a subscription), separate from IAM. For cross-region inference
profiles (`global.anthropic.*`) it must be enabled in the source region and any
region the profile may route to (global spans all commercial regions), not just your
endpoint region.

**Fix:** as an account admin, enable model access **once** — Bedrock console →
*Model access* (or the API) — for each Claude model you list in `availableModels`,
per region global may route to. After that the 403 is gone permanently and the task
role only ever needs `bedrock:InvokeModel` / `bedrock:InvokeModelWithResponseStream`
(plus `bedrock:CountTokens`, which the gateway uses for token counts — aborted requests
from 2.1.260, and `/context` and large file reads from 2.1.295 — for free where Bedrock
supports it; where it doesn't, the gateway falls back to a `max_tokens:1` invoke for an
aborted request and answers a client's own count with `501`, so Claude Code counts it).
This is the **#1 Bedrock-through-gateway failure** and it's easy to miss because IAM
looks correct.

> **Do NOT fix this by adding `aws-marketplace:Subscribe` to the task role.** It makes
> the error disappear — the task self-subscribes on first call — but it's the wrong
> posture: (1) it grants a *one-time provisioning* action as a **standing** permission
> on a long-lived, network-exposed runtime identity; (2) `Subscribe` is account-wide,
> so a compromised container could subscribe the account to arbitrary paid Marketplace
> products and accept their EULAs — well outside an inference proxy's blast radius;
> (3) procuring models is an account-governance decision, not a data-plane one. Enable
> access out-of-band as an admin instead — which is exactly why the CDK doesn't
> provision these permissions.

---

## 9. Bedrock IAM needs two ARN families

**Symptom:** `403` on invoke despite granting `bedrock:InvokeModel*`.

**Why:** you must grant the actions on **both** the inference-profile ARNs **and**
the underlying foundation-model ARNs:
```
arn:aws:bedrock:<region>:<acct>:inference-profile/global.anthropic.*
arn:aws:bedrock:*::foundation-model/anthropic.*
```
Missing either yields 403. (Note the foundation-model ARN has an empty region +
account segment — `:*::` — that's correct, not a typo.)

---

## 10. EC2/EKS-on-EC2: the IMDSv2 hop-limit trap

**Symptom:** every Bedrock request `502`s with
`Could not load credentials from any providers` — but boot and `/readyz` pass.

**Why:** on EC2-backed compute the default IMDSv2 hop limit of `1` blocks the
in-container metadata call, so the SDK can't resolve the role. It passes boot
because credentials resolve on the *first request*, not at startup — a confusing
runtime-only failure.

**Fix:** raise the hop limit to `2`
(`aws ec2 modify-instance-metadata-options --http-put-response-hop-limit 2`), or —
better — use **Fargate**, whose task roles come from the ECS container-credentials
endpoint and dodge IMDS entirely. (This example uses Fargate for exactly this
reason.)

---

## 11. The RDS-managed master secret has no `host` field

**Symptom:** injecting `DB_HOST` from `<rds-secret>:host::` resolves empty / fails.

**Why:** an RDS *managed* master secret (`--manage-master-user-password` /
`rds.Credentials.fromGeneratedSecret`) contains only `{username, password}`. It
does **not** carry the host.

**Fix:** inject `DB_USER`/`DB_PASSWORD` from the secret, but supply `DB_HOST` as a
**plain env var** from the instance endpoint (it's not a secret). The gateway's
`store.username`/`password` take precedence over any creds in the URL, so the URL
only needs `postgres://${DB_HOST}:5432/<db>?sslmode=require`.

---

## 12. `public_url` drives everything — and forces planning, not a redeploy loop

**Why:** the gateway builds its OIDC `redirect_uri` and discovery doc **only** from
`listen.public_url`, never from `X-Forwarded-*` (those are client-spoofable). So:
- You must register `<public_url>/oauth/callback` on your IdP client.
- `public_url` must be the externally visible HTTPS origin (the internal ALB name).

Because you bring your own Route 53 zone and pick the record name, `public_url` is
**known up front** (`claude-gateway.<your-zone>`), so there's no "deploy to learn
the URL" round trip. The only ordering constraint is **image-must-exist-before-
service** (the two-pass deploy).

---

## 13. Config is baked → the image is per-environment

**Why:** on ECS the task definition's `secrets:` injects **env vars only**, never
files, so this example bakes `gateway.yaml` into the image (only secrets + DB facts
stay as `${VAR}`). Consequence: **one image = one IdP + URL + region.** Changing any
of those means a rebuild.

**Fix / alternative:** on EKS the Secrets Store CSI driver *can* file-mount, so you
can use `${file:/secrets/…}` and keep the image generic. (See `eks-notes.md`.)

> Takeaway: this is a deliberate trade-off (keeps the image distroless, no
> wrapper, config versioned as code) but surprises anyone expecting the GCP
> example's store-the-YAML-in-a-secret pattern.

---

## 14. TLS cert pinning — ACM renewal is a planned event

**Why:** the CLI pins the ALB **leaf certificate by SHA-256** on first `/login`.
When ACM renews the cert, the fingerprint changes.

**Fix:** treat renewal as a planned event — **republish the new fingerprint** to
developers, or they'll see the trust prompt again. For a private-CA / internal-TLD
cert, developers need the CA in their OS trust store or `NODE_EXTRA_CA_CERTS` set.

---

## 15. Operational papercuts  **[hit live]**

- **`AWS_REGION` overrides `CDK_DEFAULT_REGION`.** A deploy can silently land in the
  wrong region if `AWS_REGION` is set in your shell. Pin region explicitly and
  confirm the stack's region before and after. (We initially deployed to the wrong
  region this way.)
- **EC2 security-group rule *descriptions* reject `>`.** Allowed charset is
  `a-zA-Z0-9. _-:/()#,@[]+=&;{}!$*`. Using `->` arrows in a rule description fails
  with `Invalid rule description`. Use `to`.
- **`docker` isn't required — `podman`/`finch` work, and `setup.sh` handles the
  flag difference.** On an arm64 Mac, podman built the `linux/amd64` image via its
  VM's emulation and pushed to ECR fine. The trap: `--provenance=false` is a
  **buildx-only** flag — `podman build` rejects it with `unknown flag: --provenance`.
  (The flag exists to stop buildx emitting an OCI image index that some runtimes
  reject; podman emits a plain image by default, so it simply doesn't need it.)
  `setup.sh` auto-detects `docker`/`podman`/`finch` (override with
  `CONTAINER_TOOL=…`) and only passes `--provenance=false` to docker — if you
  build by hand with podman, omit the flag yourself.
- **`setup.sh` needs bash 4+, but macOS ships bash 3.2.** The script uses no
  bash-4-isms now (an earlier `mapfile` was replaced with a `while read` loop), but
  if you extend it, avoid `mapfile`/`readarray`, `declare -A`, and `${var,,}`/`${var^^}`
  — all fail on the stock `/bin/bash` (3.2) with confusing "command not found" or
  syntax errors mid-run. Test on macOS bash 3.2, or run under `brew`-installed bash.
- **A failed ECS rollout can take ~3h to time out** unless you enable the
  deployment **circuit breaker** (`circuitBreaker: { rollback: true }`). Without it,
  a crash-looping task (e.g. the EACCES above) keeps CloudFormation `IN_PROGRESS`
  for hours before rolling back.

---

## 16. Smoke-testing without laptop connectivity  **[hit live]**

If you can't reach the internal ALB yet, you can still validate the full HTTP
surface with a **throwaway Fargate task in the VPC** that curls the gateway:

```
/healthz                                    → 200   (liveness)
/readyz                                     → 200   (Postgres reachable)
/.well-known/oauth-authorization-server     → 200   (config + OIDC discovery + upstream + migration all OK)
/oauth/device_authorization  (POST)         → 200   (returns device_code/user_code — RFC 8628 device flow works)
```

The discovery endpoint returning 200 is an end-to-end boot check — it only succeeds
after config load, OIDC discovery, upstream client construction, **and** Postgres
migration all pass. This validates everything except the browser SSO leg (which
needs real connectivity + the OIDC client secret set).

> Tip: scope the throwaway task's log group to one the existing execution role can
> already write, or it fails to start with a `logs:CreateLogStream` AccessDenied —
> the gateway's execution role is (correctly) least-privilege to its own log group.

---

## 17. A gateway session and a direct-Bedrock config can't share a config dir  **[hit live]**

**Symptom:** a developer signs in to the gateway successfully (the gateway audit
log shows `session.mint` → success and `managed.serve`), but the CLI then exits
oddly, or `/login` keeps showing the normal account picker instead of the **Cloud
gateway** screen. The gateway logs `auth.denied … path:/v1/logs` / `/v1/metrics`.

**Why:** the developer's `CLAUDE_CONFIG_DIR` already contained a
direct-Bedrock `settings.json` (the kind CCWB / "Claude Code on Bedrock" tooling
provisions) with, in its `env` block:
- `CLAUDE_CODE_USE_BEDROCK: "1"` — routes inference straight to Bedrock via the AWS
  credential chain, which contradicts a gateway session (the CLI must talk to the
  *gateway*, not Bedrock directly).
- `awsAuthRefresh` / a `credential-process` helper — a second, conflicting auth path.
- `CLAUDE_CODE_ENABLE_TELEMETRY: "1"` + `OTEL_EXPORTER_OTLP_ENDPOINT: http://…` —
  the CLI then tries to push OTLP to the gateway (hence the `auth.denied /v1/logs`),
  which this example doesn't run telemetry on.

The gateway auth itself is fine — the collision is entirely client-side, between the
minted gateway session and the pre-existing direct-Bedrock user-tier settings.

**Fix:** run gateway mode from a **clean, separate `CLAUDE_CONFIG_DIR`** with no
`USE_BEDROCK`, no `awsAuthRefresh`, and no `OTEL_*`/telemetry env — let the gateway
session drive provider, model, and telemetry. Also clear those vars from the shell
(`CLAUDE_CODE_USE_BEDROCK`, `ANTHROPIC_MODEL`, `CLAUDE_CODE_ENABLE_TELEMETRY`, the
`OTEL_*` set) if a wrapper/rc exports them.

> **Directly relevant to CCWB gateway integration (issue #719):** CCWB's own
> `settings.json` and a gateway session are mutually exclusive in the same config
> dir. A "gateway mode" in CCWB should provision a distinct config dir (or a
> settings profile) that omits the Bedrock/credential-process/telemetry env, rather
> than layering `forceLoginGatewayUrl` on top of the existing Bedrock settings.

**Also note (macOS):** managed settings live at a single machine-wide path
(`/Library/Application Support/ClaudeCode/managed-settings.json`) read by **every**
`claude` binary on the host — there is no env var or flag to relocate or scope it
per-install. `forceLoginGatewayUrl` is honored **only** at that managed tier
(ignored in user settings), and `forceLoginMethod` blocks API-key/`apiKeyHelper`
auth at startup — so pointing one binary at a test gateway also affects any other
`claude` (e.g. a corporate install) on the same machine while the file is present.
Back up any existing managed-settings file before testing, and restore it after.

---

## 18. Re-running `/login` when already signed in shows the generic picker  **[hit live]**

**Symptom:** after a successful gateway sign-in, running `/login` **again** shows
the normal `1. Claude account / 2. Console / 3. 3rd-party` picker, which looks like
the gateway config was lost.

**Why:** it wasn't. The banner already reads `… · Cloud gateway` and `Welcome
back!` — the session is live. `/login` re-initiates the login flow and the
interactive picker doesn't special-case an existing gateway session.

**Fix:** you don't need to log in again. Press **Esc** to dismiss the picker, or
just use the session (`claude -p "…"`). Confirm the session works end-to-end with a
real prompt; an `inference` event in the gateway audit log is the proof that
CLI → gateway → Bedrock → back all work.

---

## 19. Claude Desktop needs a server-side opt-in, or `/user/bootstrap` 404s

**Symptom:** Claude Desktop is pointed at the gateway (its managed configuration has
`bootstrapUrl: <public_url>/user/bootstrap`), sign-in succeeds, but Desktop reports it
**couldn't fetch its bootstrap configuration**. The gateway audit log shows
`desktop_bootstrap.denied` with a reason.

**Why:** unlike the CLI, Desktop's config endpoint is opt-in per policy. `/user/bootstrap`
returns `404` unless the policy matching the user carries a `desktop` key. The denial
reason names which case you hit:
- `not_configured` — no policy in the whole config has a `desktop` key.
- `policy_not_opted_in` — a policy matched the user, but it (and the `match: {}` base it
  inherits from) has no `desktop` key.
- `no_policy_matched` — no policy matched the user at all (check group/email matching).

This is the *safe* default: leaving `desktop` out means the gateway serves nobody's Desktop
config, so a fleet that only uses the CLI is never accidentally exposing a Desktop surface.

**Fix:** add a `desktop` key to the policy that matches the user, or to the `match: {}`
base layer to opt in everyone who inherits it. `desktop: {}` alone is enough; the optional
feature gates (`isLocalDevMcpEnabled`, `banner`, …) are documented on capability 2 in the
[README](../README.md#claude-desktop-overlay). The gateway server must be on **v2.1.203+**
(this example pins 2.1.332). The template ships this block commented out —
[`cdk/gateway.yaml.template`](../cdk/gateway.yaml.template), under the `match: {}` policy.

**Not the same as** `parentSettingsBehavior: "merge"`. That key governs a *different*
Desktop integration — whether the embedded Claude Code sessions Desktop launches accept the
gateway's policy as parent settings — and lives in the client `managed-settings.json` (and
mirrored in the policy's `cli` block), not in the `desktop` block. Missing *that* key fails
silently with no 404 and no warning; see the ["How developers connect"](../README.md#how-developers-connect)
section. A full Desktop deployment sets both.

---

## 20. Three ways the `desktop` block itself bites  **[hit live]**

Once `/user/bootstrap` is serving (gotcha 19), the contents of the `desktop` block have
their own traps. The key/effect table lives in the
[README](../README.md#claude-desktop-overlay); these are the three failure modes.

**A banner with only `text:` renders nothing.**  **[hit live]**
`banner: { text: "…" }` looks correct and boots clean, but Desktop shows no banner:
`enabled` has no default, and `text` only applies when it's truthy. Write
`banner: { enabled: true, text: "…" }`.

**Chat and Cowork follow `desktopHome`, not the old tab keys.**
Claude Desktop accepts `chatTabEnabled`, `coworkTabEnabled` and
`chatAdvancedFileAnalysisEnabled` only until December 17, 2026. After that, newer releases
ignore them, so a policy that hid Chat or Cowork with them shows both again. Current
releases also read an unset `desktopHome` as `standard` (Chat and Cowork on). To keep them
off, set `desktopHome: off`; `isClaudeCodeForDesktopEnabled` still decides the Code tab.
The value is lowercase only: on this example's pin, `desktopHome: Standard` fails boot with
`invalid_enum_value`. See the
[managed configuration reference](https://claude.com/docs/third-party/claude-desktop/configuration) for the
transition dates.

**A bad value crash-loops the ECS task; an unknown key only warns.**
The block is checked at boot against the Claude Desktop schema bundled with the pinned
gateway. Boot fails — the container exits, ECS restarts it, and the service never
stabilises — on a recognized key whose value Desktop would reject or silently drop (an
empty value, a new choice in a fixed list of values), a likely typo of a key or sub-key
you can set (`disable_auto_updates`, `banner.txet`; for a key the error suggests the
name), a legacy alias of a current key, a key Desktop reads only from MDM such as
`bootstrapUrl`, a key the gateway computes itself (the inference connection, the model
list, the OTLP relay), and, from 2.1.300, any key whose name starts with `selfHosted`. A key the bundled schema doesn't know at all, and on this example's pin
(2.1.332; sub-keys from 2.1.321) most unknown sub-keys inside a known key, doesn't fail
boot: the gateway logs `unknown to the apps gateway's bundled Claude Desktop schema (it
may be newer). Sent to Claude Desktop as written.` and starts. Read the boot log after
adding a key, and re-probe when you bump.
Probe a new key against the pinned binary before shipping it:

```bash
# a bad value or a likely typo fails with `managed.policies[0].desktop invalid:` and
# names the key; an unknown key logs the warning above and boots
claude gateway --config /tmp/probe.yaml
```

The probe is the reliable answer, because it asks *your* pin rather than a list that drifts.
For which keys are gated and from which release, read the
[config reference](https://code.claude.com/docs/en/claude-apps-gateway-config) and the
[changelog](https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md) — this example
doesn't keep a second copy of Anthropic's version gates.

---

## 21. CloudTrail shows one principal for every developer

**Symptom:** the gateway's audit log and OTLP metrics break usage down per developer, but
CloudTrail and Bedrock invocation logging attribute every Bedrock call to one IAM
principal, the ECS task role.

**Why:** developers hold no AWS credentials. Unless a Bedrock upstream sets
`assume_role`, the gateway signs every call with its own principal, which `auth: {}`
resolves to the task role.

**Fix:** [Cost attribution on AWS](https://code.claude.com/docs/en/claude-apps-gateway-on-aws#cost-attribution)
covers both routes: one STS session per developer with `assume_role` and `session_name`,
and per-team application inference profiles. It lists the IAM grants and network path
each route needs. Check the [config reference](https://code.claude.com/docs/en/claude-apps-gateway-config#per-developer-aws-cost-attribution)
for the gateway version `assume_role` requires; an older gateway refuses to start on the key.
This example wires the per-developer route behind one opt-in flag,
`PER_DEVELOPER_ATTRIBUTION=true`: see the README's
[Per-developer AWS attribution](../README.md#per-developer-aws-attribution).

---

## 22. Data residency costs 10% more than the spend meter counts

**Symptom:** with the `admin:` block enabled
([README §5](../README.md#5-spend-caps-per-user-budget-enforcement)), `period_to_date_spend`
and every cap decision sit **~9% below** what the provider actually bills, so a $500/month cap admits about
$550 of real spend. The same rates are pushed to signed-in clients, so developers' `/cost` and
your telemetry read low by the same margin. Nothing in the config, the boot log, or the audit
events says so. Harmless on this example's shipped defaults; live the moment you pin inference
to a geography.

**Why:** the meter resolves **one rate per model** from the model ID and has no notion of where
inference ran. Its built-in table is Anthropic USD list price, which is the *global*-routing
rate. Every provider the gateway can talk to charges a **10% premium** for keeping inference in
one geography, and the meter models none of it:

| Upstream | What triggers the premium | Encoded in the model ID? |
|---|---|---|
| `bedrock` | `us.` / `eu.` / `au.` / `jp.` inference profiles, or a bare in-region model id | **Yes** — the prefix |
| `vertex` | regional and multi-region endpoints | Yes — the endpoint |
| `anthropic` (first-party) | `inference_geo: "us"`, per request or as a workspace `default_inference_geo` | **No** |
| `anthropicAws` (Claude Platform on AWS) | same `inference_geo: "us"` | **No** |
| `foundry` | the US Data Zone Standard deployment type | No |

Sources: Anthropic's [pricing page](https://platform.claude.com/docs/en/about-claude/pricing#data-residency-pricing)
(*"specifying US-only inference through the `inference_geo` parameter incurs a 1.1x multiplier
on all token pricing categories"*, and *"Regional and multi-region endpoints include a 10%
premium over global endpoints"*), [Claude in Amazon Bedrock](https://platform.claude.com/docs/en/build-with-claude/claude-in-amazon-bedrock#regions),
and the [Bedrock pricing page](https://aws.amazon.com/bedrock/pricing/), which carries two
Claude tables — "Global Cross-region Inference" and "Geo and In-region Cross-region Inference"
— the second exactly 1.1× the first on input, output, cache read and cache write alike
(us-east-1 and ap-southeast-2 checked 2026-09-07; Opus 5 $5.00/$25.00 vs $5.50/$27.50).

**Fix, and where it runs out:**

- **This example as shipped needs no tier correction.** The `models:` catalog maps every id to
  `global.anthropic.*`, which is list price. Separately from the tier premium, gateways before
  2.1.286 under-count on every tier: they meter 1-hour cache writes at the 5-minute rate and
  count only the first model call's input tokens on streamed turns that run a server-side tool.
  2.1.286 fixed the 1-hour rate only for the built-in rates: a `pricing.overrides` row has one
  `cache_write` rate and still meters 1-hour writes at it (see
  [README §5](../README.md#metering-at-your-real-bedrock-rate-endpoint-tier-and-negotiated-rates)).
- **Bedrock geographic profiles** (swapped in for data residency — see [`cdk/README.md`
  "Regions & data residency"](../cdk/README.md#regions--data-residency)): one line corrects
  it — `pricing: {multiplier: 1.1}`. A `multiplier` above `1` marks metered spend *up*, so
  the per-model `pricing.overrides` table is now needed only for a genuinely per-model
  contract or to separate two upstreams on different rate cards. Recipe and the current
  numbers: [README §5](../README.md#metering-at-your-real-bedrock-rate-endpoint-tier-and-negotiated-rates).
  **The fix lands server-side first.** Honouring a markup is a *client* capability
  ([README §4](../README.md#4-claude-code-versions-one-pin-two-axes)'s client-version
  table), so until the fleet catches up the caps and the gateway's own spend
  records are corrected while developers' `/cost` still reads list price. The gateway says so at
  boot: *"Claude Code clients older than v2.1.270 ignore a multiplier above 1 and show costs
  without the markup."* A discount needs no client floor.
- **`inference_geo`-driven premiums** (`anthropic`, `anthropicAws`): **no config fixes this.**
  `overrides` rows are keyed by `{upstream, model}`, but two requests to the same model on the
  same upstream differ only by their `inference_geo`, so one row cannot price both. An org with
  a US-only workspace default is metered ~9% light on every request with no supported
  correction. The gateway does receive what it needs — the response `usage` object carries
  `inference_geo`, and the pinned binary's usage schema parses it
  (`inference_geo: nullable().optional()`) — the metering path just doesn't read it.
- Either way the figure stays an estimate: a circuit breaker, not an invoice. Reconcile against
  the provider's own usage reporting before treating it as billing.

**Status upstream:** [anthropics/claude-code#83690](https://github.com/anthropics/claude-code/issues/83690)
asked for tier-aware rates, operator rate overrides, or a documented disclosure of the skew.
The `pricing:` block answered the overrides half — general enough to cover a negotiated discount
on any provider, which is the right shape for that ask. The issue was
auto-closed by the stale bot before the rest was triaged, and the direction that survived is the
one that matters: caps that admit ~10% more than configured. The narrower, provider-general
follow-up is [anthropics/claude-code#92751](https://github.com/anthropics/claude-code/issues/92751),
which asked for any one of three fixes. **The first has shipped:** `multiplier` now
accepts values above `1`, up to `10`, which is what makes the Bedrock geographic case a
one-liner. Two remain open — `multiplier` per upstream (it is still one value for the whole
gateway, so a failover stack spanning two tiers or a `bedrock` + first-party pair with separate
discounts can't be priced), and applying the documented 1.1× from the `usage.inference_geo` the
meter is already handed, which is the only route that fixes `anthropic` / `anthropicAws`. Treat
the 10% as a figure to re-verify, not a constant: check it against your own invoice, and
re-check when the pin moves.

---

## 23. Reusing a VPC with more than one private subnet per AZ fails at the ALB  **[hit live]**

**Symptom:** pass 2 stops at the load balancer and the stack rolls back, deleting the VPC
endpoints it just created:

```
CREATE_FAILED | AWS::ElasticLoadBalancingV2::LoadBalancer | Gateway/LB
A load balancer cannot be attached to multiple subnets in the same Availability Zone
```

**Why:** with `-c vpcId=...`, the stack imports the VPC, and the load-balancer pattern placed
the internal ALB in every subnet CDK classifies as private. An ALB accepts only one subnet per
Availability Zone. Enterprise VPCs often have several private subnets per AZ (app, data, and
shared tiers), so the ALB got two or more per AZ and the create failed. The Fargate tasks and
the RDS subnet group accept several subnets per AZ, which is why only the ALB failed.

This is CDK-track only. `setup.sh` creates its own two private subnets, one per AZ, and puts
the ALB in those, so it doesn't hit this.

**Fix:** with `vpcId` set, the stack now puts the ALB in one subnet per AZ. Only the ALB
changes: the tasks and RDS keep every private subnet, and the ALB still reaches tasks in any
subnet of its AZs. A VPC the stack creates already has one private subnet per AZ, so nothing
changes there.

- **By default,** the ALB gets the first private subnet in each AZ. If an AZ has more than one,
  `cdk synth` and `cdk deploy` print a warning naming the subnet chosen in each AZ.
- **To choose the subnets,** set `-c albSubnetIds=<subnet-in-az-a>,<subnet-in-az-b>`
  (`ALB_SUBNET_IDS` in `.env` for `deploy.sh`), exactly one per AZ. Any subnet of the VPC
  works, including ones tagged `aws-cdk:subnet-type = Isolated`. Synth fails if an ID isn't in
  the VPC, two are in the same AZ, or fewer than two are given.

When the warning appears, check that the chosen subnets are the ones developers' laptops reach
over the VPN. The first subnet in an AZ can be a data tier with no route from the VPN, and an
ALB there deploys cleanly but times out from laptops. If synth says a subnet you just created
isn't in the VPC, run `npx cdk context --clear`: CDK caches the VPC lookup in
`cdk.context.json`.

Check the synthesized template before deploying. This takes seconds; a failed deploy and
rollback takes much longer:

```bash
npx cdk synth <your -c flags> > /dev/null
jq '.Resources[] | select(.Type=="AWS::ElasticLoadBalancingV2::LoadBalancer") | .Properties.Subnets' \
  cdk.out/*.template.json   # expect the subnets you meant, exactly one per AZ
```

**Upgrading from the interim snippet.** An earlier version of this entry had you add
`addPropertyOverride('Subnets', ...)` to the stack yourself. To move to the setting:

1. Remove the `addPropertyOverride('Subnets', ...)` lines from your stack.
2. Set `ALB_SUBNET_IDS` (or `-c albSubnetIds=...`) to the **same** subnet IDs, in the same order.
3. Run `npx cdk diff` and confirm it shows no change to `Gateway/LB`.

Without step 2, the default may pick different subnets in a VPC with several per AZ and move
the ALB to subnets that laptops can't reach. If you used the earlier `Isolated`-tag workaround
instead, and exactly one private subnet per AZ remains, the default already picks those.

> Takeaway: list the VPC's subnets per AZ before deploying into an existing VPC. If an AZ has
> more than one private subnet, decide which one the ALB belongs in and set `albSubnetIds`
> rather than relying on the default.

---

## 24. Re-running pass 1 or deleting the stack resets more than the stack  **[hit live]**

**Symptom (CDK track):** after re-running pass 1 (`-c imageReady=false`) on a stack that had
reached pass 2, or deleting and recreating the stack, one or more of these appears:

- `aws ecs update-service` fails with
  `ClusterNotFoundException: The referenced cluster was inactive`.
- Sign-in reaches the IdP but fails with `AADSTS7000215: Invalid client secret provided`
  (Entra ID) or the equivalent `invalid_client` from another IdP.
- `<public_url>` stops resolving or times out from laptops.
- Every developer has to run `claude /login` again.
- After a stack delete, the service fails with `CannotPullContainerError`, and
  `aws ecr list-images` returns `RepositoryNotFoundException`.

**Why:** the pass 1 template contains only the ECR repository, so deploying it over a full
stack deletes everything else (see the caution under Track B in `deployment.md`). The second
deploy then creates new resources, each with a side effect:

| Recreated resource | Side effect | Fix |
|---|---|---|
| ECS cluster and service | Gone until pass 2 runs | Run pass 2 (`-c imageReady=true`), not `update-service` |
| `<GATEWAY_NAME>-oidc-client-secret` | New CDK-generated placeholder. CloudFormation sets a secret's value only at creation, so later `cdk deploy` runs never overwrite it | Reseed it and restart the service with the commands in the "Driving CDK by hand (Option B)?" note at the end of [`cdk/README.md` "Regions & data residency"](../cdk/README.md#regions--data-residency) |
| Internal ALB | New DNS name | Update any DNS record you manage outside Route 53 (for example, a corporate CNAME) to the new `AlbDnsName` output |
| RDS instance | Sign-in state is gone | Developers run `claude /login` again |
| ECR repository (stack delete only) | `removalPolicy: DESTROY` with `emptyOnDelete` removes the repo and its images | Run pass 1, rebuild and push the image, then pass 2 |

**Fix:** to change an existing deployment, run pass 2 only. After any delete or pass 1 run,
work through the table above before testing sign-in.

> Takeaway: when a deploy fails, fix it and redeploy pass 2 rather than deleting the stack.
> Each delete adds an image rebuild, a secret reset, and possibly a DNS change to the next
> attempt.

---

## 25. The OIDC client secret must be the secret *value*, not its ID  **[hit live]**

**Symptom:** the browser SSO step succeeds, then the gateway shows "Sign-in failed". The
user's interactive sign-in shows as successful in the IdP. The gateway log shows:

```
token exchange failed ... invalid_client (AADSTS7000215: Invalid client secret provided.
Ensure the secret being sent in the request is the client secret value, not the client secret ID ...)
```

**Why:** the browser leg of the flow worked, but the gateway's server-side token exchange was
rejected. Entra ID shows two fields for each client secret: a **Value** (shown only once, when
the secret is created) and a **Secret ID** (a GUID). Only the Value works. The same symptom
appears if the Secrets Manager secret still holds the placeholder value (see gotcha 24).

**Fix:** copy the Value when you create the client secret. If it's no longer visible, create
a new client secret. Then store the Value in `<GATEWAY_NAME>-oidc-client-secret` (on the
`setup.sh` track, `<PROJECT>-oidc-client-secret`) and force a new deployment of the service,
using the commands in the "Driving CDK by hand (Option B)?" note at the end of
[`cdk/README.md` "Regions & data residency"](../cdk/README.md#regions--data-residency).

A rebuild isn't needed, because the secret is injected at task start, not baked into the
image.

---

## 26. An SCP that blocks global routing denies every request  **[hit live]**

**Symptom:** sign-in works, but every prompt fails with a 403 from the upstream:

```
... is not authorized to perform: bedrock:InvokeModelWithResponseStream on resource:
arn:aws:bedrock:::foundation-model/anthropic.<model> with an explicit deny in a service control policy
```

The empty region in that ARN (`:::`) is the giveaway.

**Why:** this example routes every model through `global.anthropic.*` inference profiles.
Bedrock evaluates global routing against a region-agnostic foundation-model ARN with
`aws:RequestedRegion` set to `unspecified`. An SCP that denies requests outside an approved
list of Regions denies that evaluation too, unless the list allows `unspecified`.

**Fix:** there are two, and which one fits depends on why the SCP exists.

**If the SCP only blocks unused Regions, change the SCP.** This keeps the global profiles and
avoids the 10% geo premium described in gotcha 22. AWS documents two ways: allow
`"unspecified"`, or exempt cross-Region routing with the `bedrock:InferenceProfileArn`
condition key. See
[Service Control Policy requirements for Global cross-Region inference](https://docs.aws.amazon.com/bedrock/latest/userguide/global-cross-region-inference.html#global-cris-scp-setup).
The change is made by whoever owns the organization's SCPs, not in this stack.

**If inference must stay in one geography, switch to geographic profiles.** A data-residency
requirement rules out global routing, so leave the SCP as it is and switch to a geographic
profile (`us.`, `eu.`, `au.`, or `jp.` where available) in **two places**, the
`models:` block of `gateway.yaml.template` and the task role's
`inference-profile/global.anthropic.*` ARN, then rebuild the image and redeploy.
[`cdk/README.md` "Regions & data residency"](../cdk/README.md#regions--data-residency) has the
steps. The README names the ARN in `cdk/lib/claude-gateway-stack.ts`; on the `setup.sh` track
the same ARN is in `setup.sh`'s task-role policy. Geo profiles carry the 10% premium.

If you change the `models:` block but not the ARN, the error changes to
`... inference-profile/us.anthropic.<model> because no identity-based policy allows the action`.
Also check that the SCP allows every destination Region of the geo profile;
`aws bedrock get-inference-profile` lists them. See also gotcha 9.

> Takeaway: before the first deploy, ask whether the organization's SCPs restrict Regions, and
> why. A Region allowlist can be changed to allow global routing; a residency requirement means
> setting the geo prefix in both places from the start.
