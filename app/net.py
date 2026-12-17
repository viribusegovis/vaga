"""The one HTTP client a fetch shares, and the per-host gates that pace it.

LinkedIn, the career-site feeds and Ollama all go through one
httpx.AsyncClient, so connections are pooled across the whole run. What keeps
that polite is a gate per host: a cap on requests in flight, an optional
minimum gap between them, and a shared pause. When one request to a host is
told to back off (a 429), every other request to that host waits with it,
while other hosts carry on: LinkedIn rate-limiting the run no longer stalls
the career-site boards, and a busy ATS no longer stalls LinkedIn.

HTTP/1.1 only. HTTP/2 needs the `h2` package, and the hosts that would gain
from multiplexing are read with a handful of requests each.
"""

import asyncio
import random
import re
import time
from urllib.parse import urlsplit

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept-Language": "en-GB,en;q=0.9,pt;q=0.8"}

# Across all hosts. Per-host caps sit below this; it only stops a run with
# hundreds of boards opening hundreds of sockets at once.
MAX_CONNECTIONS = 48

# Workday tenants share their wdN cluster's gate, and it is narrow. The 429s
# Workday boards return are mostly not rate limiting, though: Cloudflare's bot
# check answers them with an HTML page even to a single request, and no pacing
# changes that (see careers.Client.request).
WORKDAY = re.compile(r"^[\w-]+\.(wd\d+\.myworkdayjobs\.com)$")
WORKDAY_LIMIT = 2


def jittered(seconds):
    """`seconds` stretched by up to half again, so waiters do not retry in step."""
    return seconds * random.uniform(1.0, 1.5)


class Gate:
    """At most `limit` requests in flight to one host, each starting at least
    `spacing` (plus up to `jitter`) seconds after the previous one finished,
    none before `resume_at`. `patience` is how many attempts a request to this
    host gets when the host answers 429.
    """

    def __init__(self, limit, spacing, jitter, patience):
        self.spacing = spacing
        self.jitter = jitter
        self.patience = patience
        self.resume_at = 0.0
        self._slots = asyncio.Semaphore(limit)
        self._last_end = 0.0
        self._turn = asyncio.Lock()

    def back_off(self, seconds):
        """Hold every request to this host for `seconds` from now."""
        self.resume_at = max(self.resume_at, time.monotonic() + seconds)

    async def __aenter__(self):
        await self._slots.acquire()
        # One waiter at a time computes its start, so two requests cannot both
        # read the same "last finished" time and start together.
        gap = self.spacing + random.uniform(0.0, self.jitter)
        async with self._turn:
            while True:
                start = max(self.resume_at, self._last_end + gap)
                delay = start - time.monotonic()
                if delay <= 0:
                    break
                await asyncio.sleep(delay)
        return self

    async def __aexit__(self, *exc):
        self._last_end = time.monotonic()
        self._slots.release()
        return False


class Gates:
    """A Gate per host: `fixed` ones for named hosts, the rest made on first
    use with `limit` slots, no spacing and `patience` attempts on 429."""

    def __init__(self, limit, patience, fixed):
        self.limit = limit
        self.patience = patience
        self._gates = dict(fixed)

    def for_url(self, url):
        host = urlsplit(str(url)).hostname or ""
        cluster = WORKDAY.match(host)
        key = cluster.group(1) if cluster else host
        if key not in self._gates:
            self._gates[key] = Gate(WORKDAY_LIMIT if cluster else self.limit, 0.0, 0.0,
                                    self.patience)
        return self._gates[key]


def client(timeout):
    """The shared client. Use as `async with net.client(20) as http:`."""
    return httpx.AsyncClient(
        timeout=timeout, follow_redirects=True, headers=HEADERS,
        limits=httpx.Limits(max_connections=MAX_CONNECTIONS,
                            max_keepalive_connections=MAX_CONNECTIONS))


# The longest Retry-After obeyed. A server asking for an hour would otherwise
# hold the whole fetch, and LinkedIn's wait carries over to the next run.
MAX_RETRY_AFTER = 300.0


def retry_after(response):
    """The server's Retry-After in seconds, when it gives one as a number, capped."""
    value = (response.headers.get("retry-after") or "").strip()
    return min(float(value), MAX_RETRY_AFTER) if value.isdigit() else None
