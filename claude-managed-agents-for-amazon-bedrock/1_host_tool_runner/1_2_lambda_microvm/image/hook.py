"""Lambda MicroVM lifecycle hooks: start the CMA tool runner when the MicroVM runs.

Lambda calls POST /aws/lambda-microvms/runtime/v1/<hook> on port 8080, from inside the platform.
The MicroVM runs with the NO_INGRESS connector, so nothing else can reach this port.

The run hook's payload is {"activation": {...}}, the session's activation from
POST /sessions/{id}/bedrock/attachment. It goes to `cma-tool-runner self-hosted` on stdin and
is never logged: it holds the session's one-time attachment_token. The runner's output goes to
stdout, which Lambda sends to CloudWatch Logs.
"""
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PREFIX = "/aws/lambda-microvms/runtime/v1/"
HOOKS = {"ready", "validate", "run", "resume", "suspend", "terminate"}
started = threading.Event()  # one tool runner per MicroVM


def start_runner(activation):
    proc = subprocess.Popen(["/opt/cma/cma-tool-runner", "self-hosted"], stdin=subprocess.PIPE,
                            stdout=sys.stdout, stderr=subprocess.STDOUT)
    proc.stdin.write(json.dumps(activation).encode())
    proc.stdin.close()
    print(f"hook: started the tool runner, pid {proc.pid}", flush=True)


class Hooks(BaseHTTPRequestHandler):
    def do_POST(self):
        hook = self.path[len(PREFIX):] if self.path.startswith(PREFIX) else None
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        if hook not in HOOKS:
            self.send_response(404)
        else:
            print(f"hook: /{hook}", flush=True)
            if hook == "run" and not started.is_set():
                payload = json.loads(json.loads(body or b"{}").get("runHookPayload") or "{}")
                if payload.get("activation"):
                    started.set()
                    start_runner(payload["activation"])
                else:
                    print("hook: no activation in the run payload; the tool runner was not started", flush=True)
            self.send_response(200)  # ready, validate, resume, suspend and terminate need no work
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, *args):  # no access log
        pass


if __name__ == "__main__":
    print("hook: server up", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Hooks).serve_forever()
