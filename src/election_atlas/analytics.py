"""First-party, privacy-preserving analytics for the site and the MCP server.

Counts per day, in their own SQLite file next to the atlas (ANALYTICS_DB, default <atlas dir>/analytics.db) so they
survive database swaps. Nothing personal is stored: no IP addresses, no street addresses, no full URLs or query
strings, no cookies. Unique visitors and agents are counted with a hash of (IP, user agent) under a random salt that
lives only in memory and changes every day.

kind      key                         sub
view      page group (zip, city...)   referrer class (direct, ChatGPT, Google, internal...)   (people)
suspect   page group                  why: no-language / no-fetch-metadata / not-navigation / not-get /
                                      internal-no-landing           (browser-looking but probably automated)
ref       referrer host               -          (human visits from other sites; host only)
bot       crawler name (GPTBot...)    page group
mcp       JSON-RPC method             -
tool      tool name                   client
client    MCP client                  -
api       lookup / demo / download / enquiry  -
limited   what was rate-limited       -
support   click                       -          (visitors who clicked a Support link, which opens the Stripe
                                                  donation page; one per visitor per day)
uniques   site | mcp                  -          (approximate unique visitors / agents)

A page view counts as a person only if it carries what real browsers send (Accept-Language and Sec-Fetch-*
navigation headers) and, when the referrer is our own site, that visitor already landed from elsewhere today. Scrapers
that fake a browser user agent usually fail one of these; they are counted as "suspected automated", not as visitors.
It is a heuristic: very old browsers (Safari before 16.4) and anyone whose first request of the day comes from one
of our own links count as suspect too.

/stats (HTTP Basic auth; user 'stats', password STATS_KEY) shows the last 30 days; /stats.json the same as JSON.
"""

from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path

from election_atlas import ga

E = html.escape
FLUSH_EVERY = 30   # seconds

BOTS = [("GPTBot", "GPTBot"), ("OAI-SearchBot", "OAI-SearchBot"), ("ChatGPT-User", "ChatGPT-User"),
        ("ClaudeBot", "ClaudeBot"), ("Claude-SearchBot", "Claude-SearchBot"), ("Claude-User", "Claude-User"),
        ("anthropic-ai", "anthropic-ai"), ("PerplexityBot", "PerplexityBot"), ("Perplexity-User", "Perplexity-User"),
        ("Google-Extended", "Google-Extended"), ("Googlebot", "Googlebot"), ("bingbot", "Bingbot"),
        ("Applebot", "Applebot"), ("CCBot", "CCBot"), ("Bytespider", "Bytespider"), ("DuckDuckBot", "DuckDuckBot"),
        ("YandexBot", "YandexBot"), ("meta-externalagent", "Meta"), ("Amazonbot", "Amazonbot"),
        ("MistralAI-User", "MistralAI-User"), ("cohere-ai", "Cohere")]
GENERIC_BOT = re.compile(r"bot|crawl|spider|slurp|fetch|curl|wget|python-requests|httpx|go-http-client|headless", re.I)
AI_REFS = {"chatgpt.com": "ChatGPT", "chat.openai.com": "ChatGPT", "perplexity.ai": "Perplexity", "claude.ai": "Claude",
           "copilot.microsoft.com": "Copilot", "gemini.google.com": "Gemini", "you.com": "You.com",
           "phind.com": "Phind", "chat.mistral.ai": "Mistral", "meta.ai": "Meta AI", "grok.com": "Grok"}
SEARCH_REFS = {"google.": "Google", "bing.com": "Bing", "duckduckgo.com": "DuckDuckGo", "search.yahoo.com": "Yahoo",
               "search.brave.com": "Brave", "ecosia.org": "Ecosia", "kagi.com": "Kagi"}
SOCIAL_REFS = {"t.co": "X", "x.com": "X", "twitter.com": "X", "linkedin.com": "LinkedIn", "lnkd.in": "LinkedIn",
               "reddit.com": "Reddit", "news.ycombinator.com": "Hacker News", "facebook.com": "Facebook",
               "github.com": "GitHub", "bsky.app": "Bluesky", "threads.net": "Threads"}
SKIP = ("/healthz", "/og.jpg", "/favicon", "/indexnow.txt", "/stats", "/assets/")


def page_group(path: str) -> str | None:
    if path.startswith(SKIP):
        return None
    for prefix, name in (("/zip/", "zip"), ("/city/", "city"), ("/state/", "state"), ("/congressional-district/", "district"),
                         ("/guides/", "guide"), ("/sitemap", "sitemap"), ("/v1/boundaries", "download"),
                         ("/demo/api/", "api_demo"), ("/api/address", "api_lookup"), ("/api/enquiry", "api_enquiry"),
                         ("/api/support-click", "support_click"), ("/api/feedback", "api_feedback")):
        if path.startswith(prefix):
            return name
    return {"/": "home", "/lookup": "lookup", "/demo": "demo", "/guides": "guides", "/states": "states",
            "/compare": "compare", "/llms.txt": "llms.txt", "/llms-full.txt": "llms-full.txt",
            "/robots.txt": "robots.txt", "/welcome": "welcome",
            "/local-officials-data": "data-offer"}.get(path, "other")


def bot_name(ua: str) -> str | None:
    for needle, name in BOTS:
        if needle.lower() in ua.lower():
            return name
    return "other-bot" if (not ua or GENERIC_BOT.search(ua)) else None


def suspect_reason(h: dict, method: str) -> str | None:
    """Why a browser-looking page request is probably not a person (None: looks like a browser navigation)."""
    if method != "GET":
        return "not-get"
    if not h.get("accept-language"):
        return "no-language"
    mode = h.get("sec-fetch-mode")
    if mode is None and h.get("sec-fetch-dest") is None:
        return "no-fetch-metadata"
    if mode is not None and mode != "navigate":
        return "not-navigation"
    return None


def own_hosts(request_host: str = "") -> set[str]:
    """Hostnames that are this site: the one asked for, CANONICAL_HOST, PUBLIC_URL's, and any in OWN_HOSTS (comma
    separated; e.g. the host's default address that now redirects here). A link from one of them is not a referral."""
    named = [request_host.split(":")[0], os.environ.get("CANONICAL_HOST") or "",
             urllib.parse.urlsplit(os.environ.get("PUBLIC_URL", "")).hostname or "",
             *(os.environ.get("OWN_HOSTS") or "").split(",")]
    return {h.strip().lower().removeprefix("www.") for h in named if h.strip()}


def referrer_class(referer: str, query: str, own_hosts: set[str]) -> tuple[str, str | None]:
    """(class, host): AI assistants and search engines by name; 'internal' for our own pages; else the host."""
    utm = urllib.parse.parse_qs(query).get("utm_source", [""])[0].lower()
    if utm:
        for host, name in AI_REFS.items():
            if host.split(".")[0] in utm:
                return name, None
    if not referer:
        return "direct", None
    host = (urllib.parse.urlsplit(referer).hostname or "").lower().removeprefix("www.")
    if not host:
        return "direct", None
    if host in own_hosts:
        return "internal", None
    for table in (AI_REFS, SEARCH_REFS, SOCIAL_REFS):
        for needle, name in table.items():
            if host == needle or host.endswith("." + needle) or (needle.endswith(".") and host.startswith(needle)) \
                    or (needle.endswith(".") and ("." + needle) in ("." + host)):
                return name, None
    return "other site", host


def mcp_client(ua: str, client_info: str | None = None) -> str:
    if client_info:
        return client_info[:40]
    first = (ua or "unknown").split(" ")[0].split("/")[0]
    return (first or "unknown")[:40]


class Collector:
    def __init__(self):
        self.lock = threading.Lock()
        self.counts: collections.Counter = collections.Counter()
        self.uniques: dict[tuple[str, str], set] = collections.defaultdict(set)
        self.salt = (None, b"")
        self.landed: set = set()
        self.once: set = set()
        self.thread: threading.Thread | None = None

    @staticmethod
    def day() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%d")

    def add(self, kind: str, key: str, sub: str = "", n: int = 1) -> None:
        with self.lock:
            self.counts[(self.day(), kind, key[:80], (sub or "")[:80])] += n
        self._start()

    def _hash(self, d: str, ip: str, ua: str) -> bytes:
        """Today's anonymous id for (ip, ua); call with the lock held."""
        if self.salt[0] != d:      # a new random salt each day; never stored
            self.salt = (d, secrets.token_bytes(16))
            self.uniques = collections.defaultdict(set, {k: v for k, v in self.uniques.items() if k[0] == d})
            self.landed = set()
            self.once = set()
        return hmac.new(self.salt[1], f"{ip}|{ua}".encode(), hashlib.sha256).digest()[:8]

    def unique(self, scope: str, ip: str, ua: str) -> bytes:
        """Count this caller once today; returns today's anonymous id for them."""
        d = self.day()
        with self.lock:
            h = self._hash(d, ip, ua)
            self.uniques[(d, scope)].add(h)
        self._start()
        return h

    def first_today(self, what: str, ip: str, ua: str) -> bool:
        """True the first time today that this visitor does `what` (so a count can't be run up by repeating it)."""
        d = self.day()
        with self.lock:
            k = (what, self._hash(d, ip, ua))
            if k in self.once:
                return False
            self.once.add(k)
            return True

    def landed_today(self, ip: str, ua: str, record: bool = False) -> bool:
        """Has this visitor already arrived from outside the site today? record=True notes that they just did."""
        d = self.day()
        with self.lock:
            h = self._hash(d, ip, ua)
            if record:
                self.landed.add(h)
                return True
            return h in self.landed

    def _start(self) -> None:
        if self.thread is None:
            with self.lock:
                if self.thread is None:
                    self.thread = threading.Thread(target=self._loop, daemon=True)
                    self.thread.start()

    def _loop(self) -> None:
        while True:
            time.sleep(FLUSH_EVERY)
            try:
                self.flush()
            except Exception as e:   # analytics must never take the server down
                print(f"analytics flush failed: {type(e).__name__}: {e}")

    def flush(self) -> None:
        with self.lock:
            counts, self.counts = self.counts, collections.Counter()
            uniq = {k: len(v) for k, v in self.uniques.items()}
        if not counts and not uniq:
            return
        conn = connect()
        try:
            conn.executemany(
                "INSERT INTO counts (day, kind, key, sub, n) VALUES (?,?,?,?,?) "
                "ON CONFLICT(day, kind, key, sub) DO UPDATE SET n = n + excluded.n",
                [(*k, n) for k, n in counts.items()])
            conn.executemany(   # the in-memory set restarts with the process, so keep the larger count
                "INSERT INTO counts (day, kind, key, sub, n) VALUES (?, 'uniques', ?, '', ?) "
                "ON CONFLICT(day, kind, key, sub) DO UPDATE SET n = max(n, excluded.n)",
                [(d, scope, n) for (d, scope), n in uniq.items()])
            conn.commit()
        finally:
            conn.close()


COLLECTOR = Collector()


def db_path() -> Path:
    from election_atlas.db import DB_PATH
    return Path(os.environ.get("ANALYTICS_DB") or Path(DB_PATH).parent / "analytics.db")


def connect() -> sqlite3.Connection:
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=10)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS counts (day TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, "
                 "sub TEXT NOT NULL DEFAULT '', n INTEGER NOT NULL, PRIMARY KEY (day, kind, key, sub))")
    return conn


class Analytics:
    """Outermost ASGI middleware: counts the request after it's answered; never changes or delays the response
    (MCP bodies are teed while the app reads them, capped at 64 KB)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        status = {"code": 0}
        body = bytearray()
        is_mcp = path.startswith("/mcp") and scope["method"] == "POST"

        async def recv():
            msg = await receive()
            if is_mcp and msg.get("type") == "http.request" and len(body) < 65536:
                body.extend(msg.get("body", b"")[: 65536 - len(body)])
            return msg

        async def snd(msg):
            if msg["type"] == "http.response.start":
                status["code"] = msg["status"]
            await send(msg)

        try:
            await self.app(scope, recv if is_mcp else receive, snd)
        finally:
            try:
                self.record(scope, status["code"], bytes(body) if is_mcp else b"")
            except Exception as e:
                print(f"analytics record failed: {type(e).__name__}: {e}")

    def record(self, scope, status: int, body: bytes) -> None:
        h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        ua = h.get("user-agent", "")
        from election_atlas.demo import client_ip
        from starlette.requests import Request
        ip = client_ip(Request(scope))
        path = scope["path"]
        if path.startswith("/mcp"):
            if scope["method"] != "POST":
                return
            if status == 429:
                COLLECTOR.add("limited", "mcp")
                return
            try:
                msgs = json.loads(body or b"null")
            except ValueError:
                msgs = None
            anon = COLLECTOR.unique("mcp", ip, ua)
            for m in (msgs if isinstance(msgs, list) else [msgs] if isinstance(msgs, dict) else []):
                method = str(m.get("method") or "response")
                COLLECTOR.add("mcp", method)
                params = m.get("params") or {}
                if not isinstance(params, dict):
                    params = {}
                if method == "initialize":
                    ci = params.get("clientInfo") or {}
                    name = mcp_client(ua, ci.get("name") if isinstance(ci, dict) else None)
                    COLLECTOR.add("client", name)
                    ga.SENDER.event(anon, "mcp_connect", mcp_client=name)
                elif method == "tools/call":
                    tool = str(params.get("name") or "?")
                    COLLECTOR.add("tool", tool, mcp_client(ua))
                    ga.SENDER.event(anon, "mcp_tool_call", tool_name=tool, mcp_client=mcp_client(ua))
            return
        group = page_group(path)
        if group is None or scope["method"] not in ("GET", "HEAD", "POST"):
            return
        if status == 429:
            COLLECTOR.add("limited", group)
            return
        if group == "support_click":   # the page pings this when a visitor clicks a Support link (which leaves for Stripe)
            if scope["method"] == "POST" and not bot_name(ua) and COLLECTOR.first_today("support", ip, ua):
                COLLECTOR.add("support", "click")   # one per visitor per day
            return
        if group == "api_feedback":    # feedback.py counts what was sent itself
            return
        if group in ("api_lookup", "api_demo", "api_enquiry", "download"):
            COLLECTOR.add("api", group)
            return
        bot = bot_name(ua)
        if bot:   # crawlers first, including what they hit that doesn't exist
            COLLECTOR.add("bot", bot, group if status < 400 else f"{group}:{status}")
            return
        if status >= 400:
            COLLECTOR.add("error", f"{group}:{status}")
            return
        own = own_hosts(h.get("host") or "")
        ref, host = referrer_class(h.get("referer", ""), scope.get("query_string", b"").decode("latin-1"), own)
        reason = suspect_reason(h, scope["method"])
        if reason is None and ref == "internal" and not COLLECTOR.landed_today(ip, ua):
            reason = "internal-no-landing"   # clicked one of our links, yet never arrived from anywhere
        if reason:
            COLLECTOR.add("suspect", group, reason)
            return
        if ref != "internal":
            COLLECTOR.landed_today(ip, ua, record=True)
        COLLECTOR.add("view", group, ref)
        if host:
            COLLECTOR.add("ref", host)
        COLLECTOR.unique("site", ip, ua)


# ---------- /stats ----------

def summary(days: int = 30) -> dict:
    COLLECTOR.flush()
    since = (datetime.now(UTC) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    conn = connect()
    try:
        rows = conn.execute("SELECT day, kind, key, sub, n FROM counts WHERE day >= ? ORDER BY day", (since,)).fetchall()
    finally:
        conn.close()
    by = collections.defaultdict(collections.Counter)
    daily = collections.defaultdict(lambda: collections.Counter())
    callers = collections.defaultdict(collections.Counter)   # tool calls by day and by program
    ai_names = set(AI_REFS.values())
    for day, kind, key, sub, n in rows:
        if kind == "view":
            by["pages"][key] += n
            by["referrers"][sub] += n
            daily[day]["views"] += n
            if sub == "Google":
                daily[day]["google_visits"] += n
            elif sub in ai_names:
                daily[day]["ai_link_visits"] += n
            if key == "data-offer":
                daily[day]["data_page_views"] += n
        elif kind == "suspect":
            by["suspect_pages"][key] += n
            by["suspect_reasons"][sub] += n
            daily[day]["suspect"] += n
            by["_suspect_days"][day] += n
        elif kind == "bot":
            by["bots"][key] += n
            by["bot_pages"][f"{key} → {sub}"] += n
            daily[day]["bot"] += n
            if key.endswith("-User"):   # an assistant reading a page to answer someone, not a crawl
                daily[day]["assistant_fetches"] += n
        elif kind == "tool":
            by["tools"][key] += n
            by["tool_clients"][sub] += n
            daily[day]["tool_calls"] += n
            callers[day][sub] += n
        elif kind == "uniques":
            daily[day][f"uniques_{key}"] = max(daily[day][f"uniques_{key}"], n)
        else:
            by[{"ref": "referrer_hosts", "mcp": "mcp_methods", "client": "mcp_clients", "api": "api",
                "limited": "rate_limited", "error": "errors"}.get(kind, kind)][key] += n
            if kind == "mcp":
                daily[day]["mcp_requests"] += n
            if kind == "support":
                daily[day]["support_clicks"] += n
            if kind == "feedback":   # yes / no answers to "did you find what you needed", and messages sent
                daily[day][f"feedback_{key}"] += n
            if kind == "api" and key in ("api_demo", "api_lookup"):
                daily[day]["lookups"] += n
    for host in own_hosts() & set(by.get("referrer_hosts") or ()):   # days counted before OWN_HOSTS named this host
        n = by["referrer_hosts"].pop(host)
        by["referrers"]["other site"] -= n
        by["referrers"]["internal"] += n
        if by["referrers"]["other site"] <= 0:
            del by["referrers"]["other site"]
    ai = {k: v for k, v in by["referrers"].items() if k in ai_names}
    sep = min(by.pop("_suspect_days", {}) or [None], default=None)   # first day suspects were split out
    return {"since": since, "days": days, "suspects_split_since": sep,
            "daily": [{"day": d, **daily[d], **({"tool_callers": dict(callers[d].most_common(40))} if d in callers else {})}
                      for d in sorted(daily)],
            "ai_referrals": dict(collections.Counter(ai).most_common()),
            "google_analytics": ga.SENDER.status(),   # since the server last started
            **{k: dict(v.most_common(25)) for k, v in by.items()}}


def authorized(headers: dict) -> bool:
    key = os.environ.get("STATS_KEY", "")
    if not key:
        return False
    auth = headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            user, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
        except Exception:
            return False
        return hmac.compare_digest(pw, key)
    return False


def stats_html(s: dict, enquiries: list[dict] | None = None, feedback: list[dict] | None = None) -> str:
    def table(title, d, k="", v="Count"):
        if not d:
            return f"<h2>{E(title)}</h2><p class=note>Nothing yet.</p>"
        rows = "".join(f"<tr><td>{E(str(a))}</td><td class=n>{b:,}</td></tr>" for a, b in d.items())
        return f"<h2>{E(title)}</h2><table><tr><th>{E(k)}</th><th class=n>{E(v)}</th></tr>{rows}</table>"
    dd = "".join(f"<tr><td>{E(r['day'])}</td><td class=n>{r.get('views', 0):,}</td><td class=n>{r.get('uniques_site', 0):,}</td>"
                 f"<td class=n>{r.get('suspect', 0):,}</td><td class=n>{r.get('bot', 0):,}</td><td class=n>{r.get('mcp_requests', 0):,}</td>"
                 f"<td class=n>{r.get('tool_calls', 0):,}</td><td class=n>{r.get('uniques_mcp', 0):,}</td></tr>"
                 for r in reversed(s["daily"]))
    t = s
    eq = "".join(f"<tr><td>{E(q['at'][:16].replace('T', ' '))}</td><td>{E(q['name'])}<br><a href=\"mailto:{E(q['email'])}\">{E(q['email'])}</a>"
                 f"{'<br>' + E(q['org']) if q['org'] else ''}</td><td>{E(q['need'])}</td><td style='white-space:pre-wrap'>{E(q['message'])}</td></tr>"
                 for q in enquiries or [])
    eq_html = ("<h2>Messages from the data page</h2>" + (f"<table><tr><th>Sent (UTC)</th><th>From</th><th>Need</th><th>Message</th></tr>{eq}</table>"
                                                         if eq else "<p class=note>None yet.</p>"))
    def who(q):
        return f'<a href="mailto:{E(q["email"])}">{E(q["email"])}</a>' if q["email"] else ""
    fb = "".join(f"<tr><td>{E(q['at'][:16].replace('T', ' '))}</td><td>{E(q['page'])}</td><td>{E(q['helpful'])}</td><td>{who(q)}</td>"
                 f"<td style='white-space:pre-wrap'>{E(q['message'])}</td></tr>" for q in feedback or [])
    fb_html = ("<h2>Feedback from the pop-up and from agents</h2>" + (
        f"<table><tr><th>Sent (UTC)</th><th>Page (mcp: sent by an agent)</th><th>Found what they needed</th><th>Email</th><th>Message</th></tr>{fb}</table>"
        if fb else "<p class=note>None yet.</p>"))
    since = t.get("suspects_split_since")
    split = (f" Suspected automated traffic was only separated out from {E(since)}; earlier days' page views and visitors "
             "still include it." if since and any(r["day"] < since for r in t["daily"]) else "")
    g = t.get("google_analytics") or {}
    g_html = ("<p class=note>Google Analytics copy of MCP events: " + (
        f"on. Since the server last started: {g.get('sent', 0):,} handed to Google, {g.get('failed', 0):,} failed"
        f"{' (' + E(g['last_error']) + ')' if g.get('last_error') else ''}." if g.get("on")
        else "off (GA_MEASUREMENT_ID and GA_API_SECRET are not both set).") + "</p>")
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">
<meta name=robots content=noindex><title>Boundary Atlas stats</title><style>
body{{font:15px/1.5 system-ui,sans-serif;margin:0;background:#f6f5f1;color:#1b1d22}}main{{max-width:1000px;margin:0 auto;padding:20px}}
h1{{font-size:26px}}h2{{font-size:18px;margin:26px 0 8px}}table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e3e1da}}
th,td{{text-align:left;padding:7px 10px;border-top:1px solid #e3e1da}}.n{{text-align:right;font-variant-numeric:tabular-nums}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}}.note{{color:#5d6270}}</style></head><body><main>
<h1>Boundary Atlas stats</h1><p class=note>Last {t['days']} days (since {E(t['since'])}, UTC). Page views and visitors are people
(requests that look like a real browser); crawlers and browser-looking requests that are probably automated are counted
separately. Unique counts are approximate (a daily hash, nothing stored about people).{split}</p>
{g_html}
{eq_html}
{fb_html}
<h2>By day</h2><table><tr><th>Day</th><th class=n>Page views</th><th class=n>Visitors</th><th class=n>Suspected automated</th><th class=n>Crawler hits</th>
<th class=n>MCP requests</th><th class=n>Tool calls</th><th class=n>Agents</th></tr>{dd}</table>
<div class=grid><div>{table("Referrals from AI assistants", t.get("ai_referrals", {}), "Assistant")}</div>
<div>{table("Where visitors came from", t.get("referrers", {}), "Source")}</div>
<div>{table("Pages (people)", t.get("pages", {}), "Page type", "Views")}</div>
<div>{table("Suspected automated: pages", t.get("suspect_pages", {}), "Page type", "Requests")}</div>
<div>{table("Suspected automated: why", t.get("suspect_reasons", {}), "Reason", "Requests")}</div>
<div>{table("Other referring sites", t.get("referrer_hosts", {}), "Host")}</div>
<div>{table("Crawlers", t.get("bots", {}), "Crawler", "Hits")}</div>
<div>{table("What crawlers read", t.get("bot_pages", {}), "Crawler → page", "Hits")}</div>
<div>{table("MCP tool calls", t.get("tools", {}), "Tool", "Calls")}</div>
<div>{table("MCP clients (tool calls)", t.get("tool_clients", {}), "Client", "Calls")}</div>
<div>{table("MCP clients (connections)", t.get("mcp_clients", {}), "Client", "Connects")}</div>
<div>{table("MCP methods", t.get("mcp_methods", {}), "Method", "Requests")}</div>
<div>{table("API use", t.get("api", {}), "Endpoint", "Requests")}</div>
<div>{table("Support link (counted from Dec 7, 2026)", t.get("support", {}), "What", "Count")}</div>
<div>{table("Feedback question: did you find what you needed (counted from Dec 9, 2026)", t.get("feedback", {}), "Answer", "Count")}</div>
<div>{table("Rate-limited", t.get("rate_limited", {}), "What", "Requests")}</div>
<div>{table("Errors", t.get("errors", {}), "Page:status", "Requests")}</div></div>
<p class=note>JSON: /stats.json (same login).</p></main></body></html>"""


def register(mcp) -> None:
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response

    def deny() -> Response:
        if not os.environ.get("STATS_KEY"):
            return Response("Not found", status_code=404)
        return Response("Login required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="stats"'})

    @mcp.custom_route("/stats", methods=["GET"])
    async def stats(request: Request) -> Response:
        if not authorized({k.lower(): v for k, v in request.headers.items()}):
            return deny()
        from election_atlas import feedback, offer
        return HTMLResponse(stats_html(summary(), offer.recent(), feedback.recent()), headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/stats.json", methods=["GET"])
    async def stats_json(request: Request) -> Response:
        if not authorized({k.lower(): v for k, v in request.headers.items()}):
            return deny()
        from election_atlas import feedback, offer
        return JSONResponse({**summary(), "enquiries": offer.recent(), "feedback_messages": feedback.recent()}, headers={"Cache-Control": "no-store"})
