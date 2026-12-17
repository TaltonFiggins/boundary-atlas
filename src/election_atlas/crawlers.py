"""A cheap refusal for unnamed automation on the site's pages.

Most of what the site serves goes to programs that never say who they are: user agents that only say "bot", "curl" or
"python-requests", or nothing, and browser lookalikes that send none of the headers a browser navigation sends. They
read city, ZIP and map pages one address at a time. This guard answers those with 429 and Retry-After, before the page
is built, once their share of the work is used up.

What it never touches:
  - /mcp, /v1/..., /api/..., /demo/api/, /robots.txt, /sitemap*, /llms*.txt, /healthz, /stats and /assets/: it limits
    the page paths in PAGE_PATHS and nothing else.
  - Any crawler or assistant the analytics names (GPTBot, ClaudeBot, ChatGPT-User, Googlebot, ...) and the link-preview
    and search programs in FRIENDLY.
  - A request that carries what a browser navigation carries, a visitor whose page has run its script today, and a
    request that arrived from a search engine, an AI assistant or another site (a person's click).

Limits (per minute; CRAWL_GUARD=off turns the guard off, the others tune it):
  CRAWL_OTHER_PER_MIN (default 6)    all unnamed programs together
  CRAWL_SUSPECT_PER_MIN (default 6)  all browser lookalikes together
  CRAWL_IP_PER_MIN (default 10)      any one address, in either class
Each class has a small burst so a person's few quick requests are never the ones refused.
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
from collections import OrderedDict, deque

from election_atlas import analytics

# Pages that are built per place: where the scraping is. Everything else keeps answering without a limit.
PAGE_PATHS = ("/zip/", "/city/", "/county/", "/state/", "/congressional-district/", "/guides/")
PAGE_EXACT = ("/states", "/compare")

# Programs that serve a person (link previews in chat and social apps, search engines the analytics has no entry for)
# or the site's own monitoring. A match is never limited.
FRIENDLY = re.compile(
    r"slackbot|slack-imgproxy|twitterbot|facebookexternalhit|facebot|whatsapp|linkedinbot|discordbot|telegrambot|"
    r"skypeuripreview|pinterest|redditbot|embedly|iframely|mastodon|bluesky|google-|googleother|adsbot-google|"
    r"mediapartners-google|storebot-google|apis-google|feedfetcher-google|yahoo|baiduspider|sogou|petalbot|"
    r"seznambot|duckassist|applebot|uptimerobot|pingdom|statuscake|betteruptime|better stack|railway|cloudflare|"
    r"glama|smithery|mcp", re.I)

MAX_CLIENTS = 20000


class Bucket:
    """A token bucket: `per_min` tokens a minute, up to `burst` saved."""

    def __init__(self, per_min: float, burst: float):
        self.rate = per_min / 60.0
        self.burst = burst
        self.tokens = burst
        self.at: float | None = None

    def take(self, now: float) -> float:
        """0 if a token was taken, else the seconds until one is free."""
        if self.at is not None:
            self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens >= 1:
            self.tokens -= 1
            return 0.0
        return (1 - self.tokens) / self.rate if self.rate else 3600.0


class Guard:
    def __init__(self):
        self.lock = threading.Lock()
        self.buckets: dict[str, Bucket] = {}
        self.clients: OrderedDict[str, deque] = OrderedDict()

    @staticmethod
    def per_min(name: str, default: int) -> int:
        try:
            return max(int(os.environ.get(name, default)), 0)
        except ValueError:
            return default

    def check(self, cls: str, client: str, now: float | None = None) -> int:
        """0 to let the request through; else the seconds to wait (the Retry-After)."""
        now = time.monotonic() if now is None else now
        ip_max = self.per_min("CRAWL_IP_PER_MIN", 10)
        total = self.per_min("CRAWL_OTHER_PER_MIN" if cls == "other-bot" else "CRAWL_SUSPECT_PER_MIN", 6)
        with self.lock:
            q = self.clients.pop(client, None) or deque()
            self.clients[client] = q
            while len(self.clients) > MAX_CLIENTS:
                self.clients.popitem(last=False)
            while q and q[0] <= now - 60:
                q.popleft()
            if len(q) >= ip_max:
                return max(int(q[0] + 60 - now) + 1, 1) if q else 60
            b = self.buckets.get(cls)
            if b is None or b.rate != total / 60.0:
                b = self.buckets[cls] = Bucket(total, max(total * 2, 4))
            wait = b.take(now)
            if wait:
                return max(math.ceil(wait), 1)
            q.append(now)
            return 0


GUARD = Guard()


def is_page(path: str) -> bool:
    return path.startswith(PAGE_PATHS) or path in PAGE_EXACT


def classify(h: dict, method: str, query: str, ip: str, ua: str | None = None) -> str | None:
    """'other-bot' or 'suspect' for a request the guard may refuse; None for every request it must let through."""
    if method != "GET":
        return None
    ua = h.get("user-agent", "") if ua is None else ua
    name = analytics.bot_name(ua)
    if name and name != "other-bot":
        return None                                    # a crawler or assistant the analytics names
    if FRIENDLY.search(ua):
        return None
    if analytics.COLLECTOR.landed_today(ip, ua):
        return None                                    # this visitor's page ran its script today: a browser
    if name == "other-bot":
        return "other-bot"
    if analytics.suspect_reason(h, method) is None:
        return None                                    # carries what a browser navigation carries
    ref, _ = analytics.referrer_class(h.get("referer", ""), query, analytics.own_hosts(h.get("host") or ""))
    return "suspect" if ref in ("direct", "internal") else None   # from a search, an assistant or a site: a person's click


class PageGuard:
    """ASGI middleware: 429 for unnamed automation past its share (see the module's note). Sits inside Analytics so
    a refusal is counted (as 'refused', by class and page group), and outside GZip so it is tiny."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "GET" and is_page(scope["path"]) \
                and os.environ.get("CRAWL_GUARD", "").strip().lower() not in ("off", "0", "false", "no"):
            from starlette.requests import Request
            from election_atlas.demo import client_ip
            h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            ip = client_ip(Request(scope))
            cls = classify(h, scope["method"], scope.get("query_string", b"").decode("latin-1"), ip)
            if cls:
                wait = GUARD.check(cls, ip)
                if wait:
                    scope["election_atlas.refused"] = cls
                    body = b"Too many requests from automated clients. Named crawlers and assistants are welcome; see /robots.txt and /llms.txt.\n"
                    await send({"type": "http.response.start", "status": 429,
                                "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                            (b"retry-after", str(wait).encode()),
                                            (b"cache-control", b"no-store"),
                                            (b"content-length", str(len(body)).encode())]})
                    await send({"type": "http.response.body", "body": body})
                    return
        await self.app(scope, receive, send)
