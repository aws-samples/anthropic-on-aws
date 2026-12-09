"""A client-side limiter for Claude Managed Agents writes: about one create or send a second, and a retry
with backoff for the errors that changed nothing.

The service limits each group of writes to 60 a minute per account and Region: session creates, sends,
interrupts and deletes, other session writes, agent writes, and memory writes each have their own limit, and
reads 600 (Reference, "Rate limits"). Over a limit it answers 429 with `Retry-After: 1`. The limits are shared
by every app and person in the account. Pacing all your writes together at one a second keeps every group
under its limit; pace per group if you need more.

    limiter = Limiter()
    session = limiter.call(once.beta.sessions.create, agent=..., environment_id=...)

Use it with a client whose own retries are off (`client.with_options(max_retries=0)`), so the SDK doesn't
retry a create on its own. This retries only answers that mean nothing was stored: 429, 503, 529, a 500
whose message is exactly "overloaded, shedding load", and any answer with `x-should-retry: true`. It never retries a timeout or a dropped
connection on a create or send, because the request may have been stored; find it first (find_before_retry.py).
"""
import random
import threading
import time

import anthropic


class Limiter:
    def __init__(self, per_second=1.0, attempts=5, base=0.5, cap=8.0, log=print):
        self.gap, self.attempts, self.base, self.cap, self.log = 1.0 / per_second, attempts, base, cap, log
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self):
        """Blocks until this caller may make the next write."""
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.gap
        if start > now:
            time.sleep(start - now)

    SHEDDING = "overloaded, shedding load"  # the one 500 the docs say changed nothing (Sessions, "Retries")

    @staticmethod
    def error_message(error):
        """The message in the error body ({"error": {"message": ...}}), not the SDK's summary of the whole body."""
        body = error.body if isinstance(error.body, dict) else {}
        inner = body.get("error") if isinstance(body.get("error"), dict) else body
        return str(inner.get("message", "")).strip()

    @classmethod
    def changed_nothing(cls, error):
        """True only for answers the docs say stored nothing: 429, 503, 529, `x-should-retry: true`, or a 500
        whose message is exactly "overloaded, shedding load". Any other 500 may have stored the write."""
        if not isinstance(error, anthropic.APIStatusError):
            return False
        headers = error.response.headers
        if headers.get("x-should-retry") == "false":
            return False
        return (error.status_code in (429, 503, 529) or headers.get("x-should-retry") == "true"
                or (error.status_code == 500 and cls.error_message(error) == cls.SHEDDING))

    def delay(self, error, attempt):
        """Retry-After (seconds) or retry-after-ms when the answer has one, else exponential backoff with full jitter."""
        headers = error.response.headers
        if headers.get("retry-after-ms"):
            return float(headers["retry-after-ms"]) / 1000
        if headers.get("retry-after", "").replace(".", "", 1).isdigit():
            return float(headers["retry-after"])
        return random.uniform(0, min(self.cap, self.base * 2 ** attempt))

    def call(self, fn, *args, **kwargs):
        for attempt in range(self.attempts):
            self.wait()
            try:
                return fn(*args, **kwargs)
            except anthropic.APIStatusError as error:
                if not self.changed_nothing(error) or attempt == self.attempts - 1:
                    raise
                pause = self.delay(error, attempt)
                self.log(f"  limiter: {error.status_code}, nothing stored; retrying in {pause:.2f}s "
                         f"(attempt {attempt + 2} of {self.attempts})")
                time.sleep(pause)
