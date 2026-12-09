"""Offline check of pace.Limiter against a fake API: no AWS calls, no credentials, nothing created.

The real rate limit is shared by the whole account and Region (60 writes a minute), so hitting it on
purpose would make other people's creates and sends fail for a while. This fakes the service's answers
instead, with the same status codes and headers the docs give, and checks what the limiter does.

    python test_pace.py
"""
import json
import time

import anthropic
import httpx2
from anthropic import AnthropicBedrock

from pace import Limiter

SESSION = {"id": "sesn_FAKE", "type": "session", "status": "idle"}


def fake_api(answers):
    """A client whose requests get `answers` in order: (status, headers, body). Records each request."""
    seen = []

    def handler(request):
        seen.append(time.monotonic())
        status, headers, body = answers[min(len(seen), len(answers)) - 1]
        return httpx2.Response(status, headers={"content-type": "application/json", **headers}, json=body)

    client = AnthropicBedrock(aws_region="us-east-1", aws_access_key="AKIDEXAMPLE", aws_secret_key="fake",
                              max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    return client, seen


def error(kind, message):
    return {"type": "error", "error": {"type": kind, "message": message}}


def create(client):
    return client.beta.sessions.create(agent="agent_FAKE", environment_id="arn:aws:bedrock-agentcore:fake")


def check(name, ok, detail):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    return ok


def main():
    print(f"test_pace.py: {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC, offline (fake API, no model), "
          f"anthropic {anthropic.__version__}")
    results = []
    limiter = Limiter(log=lambda m: print(m))

    client, seen = fake_api([(429, {"retry-after": "1"}, error("rate_limit_error", "rate limited")),
                             (429, {"retry-after": "1"}, error("rate_limit_error", "rate limited")),
                             (200, {}, SESSION)])
    t0 = time.monotonic()
    session = limiter.call(create, client)
    gaps = [round(b - a, 2) for a, b in zip(seen, seen[1:])]
    results.append(check("429 with Retry-After: 1, twice", session.id == "sesn_FAKE" and len(seen) == 3
                         and all(g >= 1.0 for g in gaps), f"3 requests, gaps {gaps} s, then {session.id}"))

    client, seen = fake_api([(500, {}, error("api_error", "overloaded, shedding load")), (200, {}, SESSION)])
    session = Limiter(base=0.2, log=lambda m: print(m)).call(create, client)
    results.append(check("500 'overloaded, shedding load'", len(seen) == 2, "retried once with jittered backoff"))

    client, seen = fake_api([(500, {}, error("api_error", "upstream overloaded; the request may have been applied")),
                             (200, {}, SESSION)])
    try:
        limiter.call(create, client)
        results.append(check("500 with another message that says 'overloaded'", False, "was retried"))
    except anthropic.InternalServerError:
        results.append(check("500 with another message that says 'overloaded'", len(seen) == 1,
                             "not retried: only the exact 'overloaded, shedding load' is documented as safe"))

    client, seen = fake_api([(500, {}, error("api_error", "internal error"))])
    try:
        limiter.call(create, client)
        results.append(check("plain 500 on a create", False, "was retried"))
    except anthropic.InternalServerError:
        results.append(check("plain 500 on a create", len(seen) == 1,
                             "not retried: it may have stored the session, so find it first"))

    client, seen = fake_api([(400, {}, error("invalid_request_error", "`budget` is not supported"))])
    try:
        limiter.call(create, client)
    except anthropic.BadRequestError:
        results.append(check("400", len(seen) == 1, "not retried"))

    client, seen = fake_api([(529, {"x-should-retry": "false"}, error("overloaded_error", "overloaded"))])
    try:
        limiter.call(create, client)
    except anthropic.APIStatusError:
        results.append(check("529 with x-should-retry: false", len(seen) == 1, "not retried, as the header says"))

    client, seen = fake_api([(200, {}, SESSION)])
    pace = Limiter()
    t0 = time.monotonic()
    for _ in range(4):
        pace.call(create, client)
    gaps = [round(b - a, 2) for a, b in zip(seen, seen[1:])]
    results.append(check("pacing, 4 creates", all(g >= 0.99 for g in gaps),
                         f"gaps {gaps} s, {time.monotonic() - t0:.1f} s in all"))

    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
