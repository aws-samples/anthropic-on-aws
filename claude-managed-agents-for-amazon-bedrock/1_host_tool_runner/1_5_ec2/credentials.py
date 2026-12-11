"""Local credentials endpoint on the instance: hands the instance role's credentials to the tool runner
process, and to no other process.

user-data.sh installs it as a root service. The tool runner's systemd unit can't reach the instance
metadata service (IPAddressDeny=169.254.169.254), so the runner asks here instead, through
AWS_CONTAINER_CREDENTIALS_FULL_URI. Claude's bash runs as the same user as the runner, so the user
can't tell them apart. This endpoint answers only when the client socket belongs to the runner's main
process; bash, curl and anything else get 403.
"""
import datetime
import http.server
import json
import os
import subprocess
import time
import urllib.request

PORT = int(os.environ.get("CRED_PORT", "9911"))
UNIT = os.environ.get("RUNNER_UNIT", "cma-runner")
IMDS = "http://169.254.169.254/latest"
_cache = {}


def _imds(path, token=None, method="GET"):
    headers = {"X-aws-ec2-metadata-token": token} if token else {"X-aws-ec2-metadata-token-ttl-seconds": "300"}
    req = urllib.request.Request(f"{IMDS}/{path}", method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=2) as r:
        return r.read().decode()


def credentials():
    """The instance role's credentials from IMDSv2, cached until 15 minutes before they expire."""
    if _cache.get("expires", 0) - time.time() < 900:
        token = _imds("api/token", method="PUT")
        role = _imds("meta-data/iam/security-credentials/", token).split()[0]
        body = _imds(f"meta-data/iam/security-credentials/{role}", token)
        expires = datetime.datetime.strptime(json.loads(body)["Expiration"], "%Y-%m-%dT%H:%M:%SZ")
        _cache.update(body=body.encode(), expires=expires.replace(tzinfo=datetime.timezone.utc).timestamp())
    return _cache["body"]


def socket_inodes(proc_net_tcp, client_port, server_port):
    """Inodes of the client sockets 127.0.0.1:client_port -> 127.0.0.1:server_port in /proc/net/tcp."""
    inodes = set()
    for row in proc_net_tcp.splitlines()[1:]:
        f = row.split()
        local, remote = f[1].split(":"), f[2].split(":")
        if local == ["0100007F", f"{client_port:04X}"] and remote == ["0100007F", f"{server_port:04X}"]:
            inodes.add(f[9])
    return inodes


def main_pid():
    out = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", UNIT],
                         capture_output=True, text=True).stdout.strip()
    return out if out not in ("", "0") else None


def from_runner(client_port, pid=None, proc="/proc"):
    """True when the connecting socket is one of the runner main process's open files."""
    pid = pid or main_pid()
    if not pid:
        return False
    with open(f"{proc}/net/tcp") as f:
        wanted = {f"socket:[{i}]" for i in socket_inodes(f.read(), client_port, PORT)}
    fds = f"{proc}/{pid}/fd"
    for fd in os.listdir(fds):
        try:
            if os.readlink(f"{fds}/{fd}") in wanted:
                return True
        except OSError:
            pass
    return False


class Handler(http.server.BaseHTTPRequestHandler):
    def reply(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not from_runner(self.client_address[1]):
            print("cma-credentials: refused a request from a process that is not the tool runner", flush=True)
            return self.reply(403, b'{"message": "only the tool runner gets credentials here"}')
        try:
            self.reply(200, credentials())
        except Exception as e:  # IMDS unreachable or no role: the runner retries
            print(f"cma-credentials: no credentials from IMDS: {type(e).__name__}", flush=True)
            self.reply(500, b'{"message": "no credentials"}')

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
