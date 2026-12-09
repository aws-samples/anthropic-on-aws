"""Runs first_agent.py and prints each API call's request ID at the end. Takes the same arguments.

    python3 log_request_ids.py [--self-hosted]

The SDK reads a `request-id` header that Bedrock does not send, so `_request_id` on its responses is
None. Bedrock sends `x-amzn-requestid`; AWS Support asks for it. This passes the SDK an HTTP client with
a response hook that records it.
"""
import time

from anthropic import AnthropicBedrock, DefaultHttpxClient

import first_agent

calls = []


def record(response):
    request = response.request
    calls.append(f"{time.strftime('%H:%M:%S', time.gmtime())} {request.method} {request.url.path} "
                 f"{response.status_code} {response.headers.get('x-amzn-requestid')}")


first_agent.client = AnthropicBedrock(aws_region=first_agent.client.aws_region,
                                      http_client=DefaultHttpxClient(event_hooks={"response": [record]}))
first_agent.once = first_agent.client.with_options(max_retries=0)

try:
    first_agent.main()
finally:
    print("\n# request IDs (x-amzn-requestid), UTC\n" + "\n".join(calls))
