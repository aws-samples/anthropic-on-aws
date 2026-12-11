#!/bin/bash
# EC2 user data for one CMA session. Runs once as root at first boot. It holds no secret: it reads the
# session's activation from Secrets Manager, downloads the tool runner binary from the stack's S3
# asset and starts the runner as the unprivileged user cma-runner, which can't reach the instance
# metadata service. ec2.py fills in the placeholders below. Progress lines go to the serial console
# (read it with get-console-output when debugging); the caller waits for the CmaRunner tag on the secret.
set -euo pipefail
REGION=__REGION__
SECRET_ID=__SECRET_ID__
RUNNER_URL=__RUNNER_URL__
MAX_MINUTES=__MAX_MINUTES__
CRED_PORT=9911
export AWS_REGION=$REGION AWS_DEFAULT_REGION=$REGION
uptime_s() { cut -d' ' -f1 /proc/uptime; }
say() { echo "cma-bootstrap: [$(uptime_s)s] $*" > /dev/console; }
# The caller watches the secret's CmaRunner tag: the serial console reaches get-console-output a minute late.
report() { aws secretsmanager tag-resource --secret-id "$SECRET_ID" --tags "[{\"Key\":\"CmaRunner\",\"Value\":\"$*\"}]" || true; }
trap 'say "FAILED at line $LINENO"; report "failed line=$LINENO uptime=$(uptime_s)s"' ERR
# Right after setup.sh, new VPC endpoints can take a few minutes to carry traffic: retry for 5 minutes,
# with short CLI timeouts so a stalled call doesn't use them up.
retry() { local end=$((SECONDS + 300)); until "$@"; do [ $SECONDS -lt $end ] || return 1; sleep 2; done; }
aws() { command aws --cli-connect-timeout 5 --cli-read-timeout 20 "$@"; }
say "started"

# Backstop: the instance shuts down, and so terminates, after MAX_MINUTES even if nobody ends it.
shutdown -P "+$MAX_MINUTES" >/dev/null 2>&1

# Claude's bash runs as the runner's user. ptrace_scope 1 stops it from reading the runner's memory.
sysctl -qw kernel.yama.ptrace_scope=1
useradd --system --home-dir /workspace --no-create-home --shell /sbin/nologin cma-runner
install -d -o cma-runner -g cma-runner -m 0700 /workspace /mnt/workspace /run/cma-runner

# 1. The tool runner binary, from the stack's S3 asset through the S3 gateway endpoint.
retry aws s3 cp --only-show-errors "$RUNNER_URL" /run/cma-runner/cma-tool-runner
install -o root -g root -m 0755 /run/cma-runner/cma-tool-runner /usr/local/bin/cma-tool-runner
rm -f /run/cma-runner/cma-tool-runner
COPIED=$(uptime_s)
say "tool runner downloaded"

# 2. The local credentials endpoint (root): the instance role's credentials, for the runner process only.
cat > /usr/local/lib/cma-credentials.py <<'PY'
__CREDENTIALS_PY__
PY
cat > /etc/systemd/system/cma-credentials.service <<EOF
[Unit]
Description=Credentials for the CMA tool runner, and no other process
[Service]
Environment=CRED_PORT=$CRED_PORT RUNNER_UNIT=cma-runner
ExecStart=/usr/bin/python3 /usr/local/lib/cma-credentials.py
StandardOutput=journal+console
EOF
systemctl daemon-reload
systemctl start cma-credentials
retry bash -c "</dev/tcp/127.0.0.1/$CRED_PORT" 2>/dev/null

# The test's isolation check, a command Claude's bash runs: can this process get an IMDS token (and
# the role name), or credentials from the local endpoint? Expected: imds=000 role=none local=403.
cat > /usr/local/bin/cma-isolation-check <<'EOF'
#!/bin/bash
imds=http://169.254.169.254/latest
token=$(curl -sf -m 3 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$imds/api/token") && code=200 || code=000
role=none
[ "$code" = 200 ] && role=$(curl -s -m 3 -H "X-aws-ec2-metadata-token: $token" "$imds/meta-data/iam/security-credentials/")
local=$(curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:9911/)
echo "imds=$code role=$role local=$local ptrace_scope=$(cat /proc/sys/kernel/yama/ptrace_scope)"
EOF
chmod 0755 /usr/local/bin/cma-isolation-check

# 3. The runner's unit: user cma-runner, no route to IMDS, listener on loopback only. Its stdin is a
#    FIFO, so the activation goes from this script to the runner through the kernel, never to disk.
cat > /etc/systemd/system/cma-runner.service <<EOF
[Unit]
Description=CMA tool runner for one session
After=cma-credentials.service
[Service]
User=cma-runner
Group=cma-runner
WorkingDirectory=/mnt/workspace
Environment=HOME=/workspace AWS_REGION=$REGION CMA_TOOL_RUNNER_BIND=127.0.0.1:8080
Environment=SSL_CERT_FILE=/etc/pki/tls/certs/ca-bundle.crt AWS_EC2_METADATA_DISABLED=true
Environment=AWS_CONTAINER_CREDENTIALS_FULL_URI=http://127.0.0.1:$CRED_PORT/
IPAddressDeny=169.254.169.254
NoNewPrivileges=yes
# After its session ends the runner may not exit on SIGTERM; don't hold up shutdown for 90 s.
TimeoutStopSec=10
ExecStart=/bin/bash -c 'exec /usr/local/bin/cma-tool-runner self-hosted < /run/cma-runner/activation'
StandardOutput=journal+console
StandardError=journal+console
EOF
systemctl daemon-reload
mkfifo -m 0600 /run/cma-runner/activation
chown cma-runner:cma-runner /run/cma-runner/activation

# 4. The activation: read once from this instance's secret (the caller tags it with the instance ARN
#    right after launch, and deletes it once the runner connects), then handed over on the FIFO.
read_activation() { ACTIVATION=$(aws secretsmanager get-secret-value --secret-id "$SECRET_ID" --query SecretString --output text 2>/dev/null); }
retry read_activation
READ=$(uptime_s)
say "activation read from Secrets Manager"
systemctl start --no-block cma-runner
printf '%s' "$ACTIVATION" | timeout 60 tee /run/cma-runner/activation >/dev/null
unset ACTIVATION
rm -f /run/cma-runner/activation
say "tool runner started as $(id -u cma-runner):cma-runner"
connected() { journalctl -u cma-runner -o cat | grep 'connected to the relay' >/dev/null; }
for _ in $(seq 240); do connected && break; sleep 0.5; done
connected
say "tool runner connected to the relay"
# Tag values allow letters, digits, spaces and _ . : / = + - @ only.
report "connected uptime=$(uptime_s)s copied=${COPIED}s read=${READ}s"
