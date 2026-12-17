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
api       lookup / demo / download / enquiry / v1_address / v1_point (the JSON API)  -
limited   what was rate-limited       -
support   click                       -          (visitors who clicked a Support link, which opens the Stripe
                                                  donation page; one per visitor per day)
uniques   site | mcp | tool:<program> -          (approximate unique visitors / agents / callers of tools, per day)
where_country / where_state / where_city / where_net
          'US' / 'TX' / 'Austin, TX' / 'AS7922'   the use: lookup | view | api | mcp:<client>
ask_level       tool or endpoint      level asked for, or '(none given)'
ask_officials   tool or endpoint      yes / no
ask_state       tool or endpoint      state or province of the answer, when it has exactly one
ask_state_by    state or province     the use

A page view counts as a person only if it carries what real browsers send (Accept-Language and Sec-Fetch-*
navigation headers) and, when the referrer is our own site, that visitor already landed from elsewhere today. Scrapers
that fake a browser user agent usually fail one of these; they are counted as "suspected automated", not as visitors.
It is a heuristic: very old browsers (Safari before 16.4) and anyone whose first request of the day comes from one
of our own links count as suspect too.

Who calls and what they ask for (the where_* and ask_* kinds; see "who calls, and what they ask for" below) are daily
counts too. The place is what Cloudflare says about the request (country, US state, city), read only when the
request really came through Cloudflare; a city is named only if it has CITY_MIN_POPULATION people or more. The
network is its number (ASN). What was asked for is a level name from a fixed list, a yes or no, and the two-letter
state of the answer. Never an address, a coordinate, a ZIP code, a geography id or anything a caller typed.

/stats (HTTP Basic auth; user 'stats', password STATS_KEY) shows the last 30 days; /stats.json the same as JSON.

`python -m election_atlas.analytics asn-names [file]` fetches the public-domain network-name table (see ASN_SOURCE).
"""

from __future__ import annotations

import base64
import collections
import contextvars
import gzip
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
import unicodedata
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
SKIP = ("/healthz", "/og.jpg", "/favicon", "/indexnow.txt", "/stats", "/assets/", "/api/seen")
SEEN_PATH = "/api/seen"   # the page's own script pings this once it has loaded (feedback.py): proof of a browser
# Pages built per place. A visit that lands on one with no referrer counts as a person only once the page's script
# has pinged SEEN_PATH: scrapers that read pages without running them are most of those, and are counted apart.
DEEP_PAGES = frozenset({"zip", "city", "county", "state", "district", "council-district", "county-district", "guide",
                        "states", "compare"})
NO_BEACON = "direct-no-script"


def page_group(path: str) -> str | None:
    if path.startswith(SKIP):
        return None
    if path.startswith("/v1/batch"):   # bulk.py counts these itself: that a batch ran and its rows, nothing else
        return None
    if re.fullmatch(r"/city/[^/]+/[^/]+/[^/]+", path):     # /city/il/chicago/ward-42 (before "/city/" below)
        return "council-district"
    if re.fullmatch(r"/county/[^/]+/[^/]+/[^/]+", path):   # /county/mn/hennepin/district-3
        return "county-district"
    for prefix, name in (("/zip/", "zip"), ("/city/", "city"), ("/county/", "county"), ("/state/", "state"), ("/congressional-district/", "district"),
                         ("/guides/", "guide"), ("/sitemap", "sitemap"), ("/v1/boundaries", "download"),
                         ("/demo/api/", "api_demo"), ("/api/address", "api_lookup"), ("/api/enquiry", "api_enquiry"),
                         ("/v1/address", "api_v1_address"), ("/v1/point", "api_v1_point"),   # the JSON API (api.py)
                         ("/api/support-click", "support_click"), ("/api/feedback", "api_feedback")):
        if path.startswith(prefix):
            return name
    return {"/": "home", "/lookup": "lookup", "/demo": "demo", "/guides": "guides", "/states": "states",
            "/compare": "compare", "/llms.txt": "llms.txt", "/llms-full.txt": "llms-full.txt",
            "/robots.txt": "robots.txt", "/welcome": "welcome",
            "/match": "match",   # the CSV matching page (bulk.py)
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


# Programs that call tools, sorted by a word in the name the program gives itself (its user agent): apps a person
# works in, testers (directory checkers, probes, our own checks) and the rest, which give a library's name or none.
AGENT_APPS = frozenset({"codex", "cursor", "claude", "chatgpt", "openai", "gemini", "copilot", "vscode", "windsurf",
                        "cline", "roo", "zed", "goose", "librechat", "kiro", "opencode", "lmstudio", "raycast", "warp"})
AGENT_APP_PHRASES = ("visual studio code", "lm studio")
TESTERS = frozenset({"probe", "prober", "check", "checker", "livecheck", "measurement", "bot", "index", "scan",
                     "scanner", "verify", "collector", "test", "monitor", "crawler", "directory", "catalog",
                     "observer", "watch", "trust", "audit", "census", "conformance", "validator"})
TESTER_ENDS = re.compile(r"(bot|probe|prober|crawler|spider|checker|scanner|monitor)$")
RETURN_DAYS = 3        # a program has come back once it has called a tool on this many different days
RETURN_WINDOW = 90     # days looked back
RETURN_NOTES = {
    "what": "Programs that called one of the server's tools, by how many different days they did. came_back names "
            "the apps a person works in that reached the number of days in return_days.",
    "kind": "app: the name holds the name of a coding or chat app. tester: a directory checker, a probe or one of "
            "our own checks. plain: a library's name or no name, so it can be a developer's own code or a checker.",
    "limit": "A program is a name, not a person: two people using the same app on different days look like one "
             "caller coming back, because callers are never linked from one day to the next. most_callers_in_a_day "
             "is the largest count of distinct callers of that program on one day (counted from 2026-12-17).",
    "probes": "Calls to tool names the server does not have are left out: they are probes, not use.",
}


def caller_kind(name: str) -> str:
    """'app', 'tester' or 'plain' for the name a program gives itself."""
    low = str(name).lower()
    words = set(re.split(r"[^a-z0-9]+", low)) - {""}
    if words & TESTERS or any(TESTER_ENDS.search(w) for w in words):
        return "tester"
    if words & AGENT_APPS or any(p in low for p in AGENT_APP_PHRASES):
        return "app"
    return "plain"


def returning(rows, since: str, window: int = RETURN_WINDOW) -> dict:
    """Who came back: from (day, kind, key, sub, n) rows of kinds 'tool' and 'uniques', each program that called a
    real tool, with the days it did."""
    real = set(tool_params())
    progs: dict[str, dict] = {}
    people: dict[str, dict] = collections.defaultdict(dict)
    for day, kind, key, sub, n in rows:
        if kind == "tool":
            if key.startswith("__") or (real and key not in real):
                continue
            p = progs.setdefault(sub or "unknown", {"days": collections.Counter(), "tools": collections.Counter()})
            p["days"][day] += n
            p["tools"][key] += n
        elif kind == "uniques" and key.startswith("tool:"):
            people[key[5:]][day] = max(people[key[5:]].get(day, 0), n)
    out = []
    for name, p in progs.items():
        days = sorted(p["days"])
        out.append({"name": name, "kind": caller_kind(name), "days": len(days), "first": days[0], "last": days[-1],
                    "recent_days": days[-7:], "calls": sum(p["days"].values()),
                    "most_callers_in_a_day": max(people.get(name, {}).values(), default=None),
                    "tools": dict(p["tools"].most_common(5))})
    order = {"app": 0, "plain": 1, "tester": 2}
    out.sort(key=lambda r: (order[r["kind"]], -r["days"], -r["calls"], r["name"]))
    return {"window_days": window, "since": since, "return_days": RETURN_DAYS,
            "came_back": [r["name"] for r in out if r["kind"] == "app" and r["days"] >= RETURN_DAYS],
            "programs": out[:80], "notes": RETURN_NOTES}


class Collector:
    def __init__(self):
        self.lock = threading.Lock()
        self.counts: collections.Counter = collections.Counter()
        self.uniques: dict[tuple[str, str], set] = collections.defaultdict(set)
        self.salt = (None, b"")
        self.landed: set = set()
        self.once: set = set()
        self.pending: collections.OrderedDict = collections.OrderedDict()   # visitor id -> (when, [(group, who, reason)])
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

    PENDING_MAX = 20000     # visitors waiting for their page's script to ping; the oldest are dropped first
    PENDING_TTL = 900       # seconds a landing waits for the ping

    def hold(self, ip: str, ua: str, group: str, who: dict, reason: str) -> None:
        """A direct landing on a deep page, counted as a suspect until the page's script pings (see release)."""
        d, now = self.day(), time.time()
        with self.lock:
            h = self._hash(d, ip, ua)
            _, items = self.pending.pop(h, (now, []))
            self.pending[h] = (now, (items + [(group, who, reason)])[-5:])
            while self.pending and (len(self.pending) > self.PENDING_MAX
                                    or next(iter(self.pending.values()))[0] < now - self.PENDING_TTL):
                self.pending.popitem(last=False)

    def release(self, ip: str, ua: str) -> list:
        """The landings this visitor was holding, if the ping came in time; they now count as people."""
        d, now = self.day(), time.time()
        with self.lock:
            when, items = self.pending.pop(self._hash(d, ip, ua), (0.0, []))
            return items if when >= now - self.PENDING_TTL else []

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

# ---------- who calls, and what they ask for ----------
# Counted for four uses: 'lookup' (the site's address and ZIP lookups that were answered, not from a crawler), 'view'
# (a person's page view, by the rule above), 'api' (answered JSON API calls, /v1/...) and 'mcp:<client>' (MCP tool
# calls). Only counts are kept: a city's count is a number of calls, never a list of who made them.

US_STATES = frozenset("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
                      "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR GU VI AS MP".split())
CA_PROVINCES = frozenset("AB BC MB NB NL NS NT NU ON PE QC SK YT".split())
REGIONS = US_STATES | CA_PROVINCES          # no code is in both
# The small-place rule: a city is counted by name only if the atlas holds a US city or town of that name in that
# state with this many residents or more. Anything smaller, or not recognised, is counted under its state only.
CITY_MIN_POPULATION = 10_000
# Census names that differ from what people (and Cloudflare) call the city.
CITY_ALIASES = {("Indianapolis", "IN"): "Indianapolis city (balance)", ("Honolulu", "HI"): "Urban Honolulu",
                ("Nashville", "TN"): "Nashville-Davidson metropolitan government (balance)", ("Boise", "ID"): "Boise City",
                ("Louisville", "KY"): "Louisville/Jefferson County metro government (balance)",
                ("Lexington", "KY"): "Lexington-Fayette", ("Macon", "GA"): "Macon-Bibb County",
                ("Augusta", "GA"): "Augusta-Richmond County consolidated government (balance)",
                ("Athens", "GA"): "Athens-Clarke County unified government (balance)",
                ("Ventura", "CA"): "San Buenaventura (Ventura)", ("Butte", "MT"): "Butte-Silver Bow (balance)",
                ("Paso Robles", "CA"): "El Paso de Robles (Paso Robles)", ("New York City", "NY"): "New York"}
EDGE_HEADER = "x-edge-auth"                 # carries EDGE_AUTH_SECRET; added by a Cloudflare Transform Rule
DIRECT, UNKNOWN, DATA_CENTRE = "not through Cloudflare", "unknown", "cloud or hosting network"
NONE_GIVEN, NOT_A_LEVEL = "(none given)", "(not a level)"
LEVEL_PARAMS = ("levels", "level", "children_level")
SITE_LOOKUPS = ("/api/address", "/demo/api/lookup")
TEE = ("/mcp", "/v1/")                       # POST bodies read as they pass, to count what was asked for; never kept
WHO_WHAT = ("where_country", "where_state", "where_city", "where_net", "ask_level", "ask_officials", "ask_state",
            "ask_state_by")

# Kinds of network. The numbers below are the large networks, from their public registrations; every other
# network's kind is a guess from its registered name (NAME_SIGNS), and is shown as a guess.
CLOUD, HOME, EDU, GOV, OTHER, NO_NAME = ("cloud or hosting", "home or mobile provider", "education", "government",
                                         "company or other", "not known")
KNOWN_NETWORKS = {
    16509: ("Amazon Web Services", CLOUD), 14618: ("Amazon Web Services", CLOUD), 15169: ("Google", CLOUD),
    396982: ("Google Cloud", CLOUD), 8075: ("Microsoft Azure", CLOUD), 13335: ("Cloudflare", CLOUD),
    14061: ("DigitalOcean", CLOUD), 16276: ("OVH", CLOUD), 24940: ("Hetzner", CLOUD), 63949: ("Akamai (Linode)", CLOUD),
    20940: ("Akamai", CLOUD), 16625: ("Akamai", CLOUD), 31898: ("Oracle Cloud", CLOUD), 20473: ("Vultr", CLOUD),
    45102: ("Alibaba Cloud", CLOUD), 132203: ("Tencent Cloud", CLOUD), 54113: ("Fastly", CLOUD),
    12876: ("Scaleway", CLOUD), 36351: ("IBM Cloud (SoftLayer)", CLOUD), 36459: ("GitHub", CLOUD), 9009: ("M247", CLOUD),
    51167: ("Contabo", CLOUD), 60781: ("Leaseweb", CLOUD), 30633: ("Leaseweb", CLOUD), 8560: ("IONOS", CLOUD),
    26496: ("GoDaddy", CLOUD),
    7922: ("Comcast", HOME), 7018: ("AT&T", HOME), 20057: ("AT&T Mobility", HOME), 701: ("Verizon", HOME),
    22394: ("Verizon Wireless", HOME), 6167: ("Verizon Wireless", HOME), 20115: ("Charter Spectrum", HOME),
    11427: ("Charter Spectrum", HOME), 11426: ("Charter Spectrum", HOME), 10796: ("Charter Spectrum", HOME),
    20001: ("Charter Spectrum", HOME), 12271: ("Charter Spectrum", HOME), 33363: ("Charter Spectrum", HOME),
    22773: ("Cox", HOME), 21928: ("T-Mobile", HOME), 209: ("CenturyLink", HOME), 5650: ("Frontier", HOME),
    6128: ("Optimum", HOME), 30036: ("Mediacom", HOME), 7029: ("Windstream", HOME), 16591: ("Google Fiber", HOME),
    14593: ("Starlink", HOME), 812: ("Rogers", HOME), 577: ("Bell Canada", HOME), 852: ("Telus", HOME),
    6327: ("Shaw", HOME), 5769: ("Videotron", HOME),
}
NAME_SIGNS = [(k, re.compile(rx, re.I)) for k, rx in (
    (EDU, r"UNIVERSIT|\bUNIV\b|COLLEGE|SCHOOL|\bEDU\b|EDUCATION|ACADEM|POLYTECHNIC|INSTITUTE[ -]OF[ -]TECH|\bK-?12\b"),
    (GOV, r"\bGOV\b|GOVERNMENT|\bSTATE[ -]OF\b|\bCITY[ -]OF\b|\bCOUNTY\b|\bDEPARTMENT\b|\bDEPT\b|\bDOD\b|\bDNIC\b|"
          r"MUNICIPAL|\bUSDA\b|\bNASA\b|\bNOAA\b|\bUSPS\b"),
    (CLOUD, r"\bAMAZON|\bAWS\b|AZURE|MICROSOFT|CLOUD|HOSTING|\bHOST|SERVER|DATA[ -]?CENT|\bVPS\b|COLOCATION|\bCOLO\b|"
            r"DEDICATED|\bCDN|LINODE|DIGITALOCEAN|\bOVH\b|HETZNER|LEASEWEB|VULTR|CHOOPA|CONTABO|AKAMAI|FASTLY|"
            r"ORACLE|ALIBABA|TENCENT|SCALEWAY"),
    (HOME, r"CABLE|TELECOM|TELEPHONE|TELCO|BROADBAND|WIRELESS|MOBILE|CELLULAR|COMMUNICATION|FIBER|FIBRE|\bISP\b|"
           r"INTERNET|\bDSL\b|COMCAST|CHARTER|SPECTRUM|VERIZON|\bATT\b|T-MOBILE|\bCOX\b|CENTURYLINK|LUMEN|FRONTIER|"
           r"WINDSTREAM|STARLINK"))]
# Network names: iptoasn.com's table, "Licensed under Public Domain (PDDL v1.0)" (read 2026-12-10), no account
# needed. PeeringDB's, RIPE's and ARIN's lists may not be copied into a product, so they are not used.
ASN_SOURCE = "https://iptoasn.com/data/ip2asn-combined.tsv.gz"
_NAMES: dict[int, tuple[str, str]] = {}      # {network number: (registered name, country)}
_NAMES_LOADER: list[threading.Thread] = []
_CITIES: dict[tuple[str, str], str] | None = None
_TOOLS: dict[str, frozenset] | None = None
_ANSWER: contextvars.ContextVar = contextvars.ContextVar("atlas_answer_regions", default=None)


def note_region(*codes) -> None:
    """Called by a tool while it builds its answer: the state(s) or province(s) the answer is about. Only two-letter
    codes from the fixed list get past this line, so no id, name or coordinate can leave the tool through it. The
    middleware counts the code when a request's answers name exactly one."""
    seen = _ANSWER.get()
    if seen is None:      # not inside a request the middleware is watching (stdio, a script, a test)
        return
    for c in codes:
        if isinstance(c, str) and c.upper() in REGIONS:
            seen.add(c.upper())


def through_cloudflare(request, h: dict) -> bool:
    """Did Cloudflare hand over this request? What it says about the caller is believed only then: anyone can send
    the same headers straight to the host. Two ways to know, both off until set:
      * DEMO_TRUST_CLOUDFLARE=1 and the address the request arrived from is one of Cloudflare's: the check
        demo.client_ip makes before it believes CF-Connecting-IP;
      * EDGE_AUTH_SECRET (16 characters or more): a value only Cloudflare holds, which a Transform Rule there adds to
        every request as X-Edge-Auth. For a host whose own proxy reports the visitor's address, not Cloudflare's
        (Railway does: see docs/internal/hosting.md), where the first check can never pass."""
    secret = os.environ.get("EDGE_AUTH_SECRET", "").strip()
    if len(secret) >= 16 and hmac.compare_digest(h.get(EDGE_HEADER, "").encode("latin-1", "replace"), secret.encode()):
        return True
    from election_atlas import demo
    return os.environ.get("DEMO_TRUST_CLOUDFLARE", "").strip() == "1" and demo.from_cloudflare(demo._peer_ip(request))


def _plain(name: str) -> str:
    """A city's name as compared: no accents, case, dots or hyphens; 'Saint' as 'st'."""
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[.'`]", "", s).replace("-", " ")
    return " ".join("st" if w == "saint" else w for w in s.split())


def cities() -> dict[tuple[str, str], str]:
    """{(plain name, state): name to show} for the US cities and towns with CITY_MIN_POPULATION residents or more:
    Census places, and towns and townships in the states where those are the local government. Read once from the
    atlas; empty (so every city is counted under its state) if it can't be read."""
    global _CITIES
    if _CITIES is None:
        out: dict[tuple[str, str], tuple[int, str]] = {}
        try:
            from election_atlas import pages
            from election_atlas.db import DB_PATH, MUNICIPAL_TOWNSHIP_STATES
            from election_atlas.db import connect as atlas
            conn = atlas(DB_PATH, readonly=True)
            try:
                rows = conn.execute("SELECT level, code, name, region, population FROM geographies WHERE country = 'US' "
                                    "AND level IN ('place', 'county_subdivision') AND population >= ?",
                                    (CITY_MIN_POPULATION,)).fetchall()
            finally:
                conn.close()
            for r in rows:
                if r["level"] != "place" and (r["code"][:2] not in MUNICIPAL_TOWNSHIP_STATES or pages.statistical(r["name"])):
                    continue
                show = pages.place_name(r["name"])
                for name in {r["name"], show}:
                    k = (_plain(name), r["region"])
                    if k not in out or out[k][0] < r["population"]:
                        out[k] = (r["population"], show)
            for (alias, st), census in CITY_ALIASES.items():
                if (_plain(census), st) in out:
                    out[(_plain(alias), st)] = (out[(_plain(census), st)][0], alias)
        except Exception as e:
            print(f"analytics: city list not read: {type(e).__name__}")
        _CITIES = {k: v[1] for k, v in out.items()}
    return _CITIES


def read_asn_names(path) -> dict[int, tuple[str, str]]:
    """{network number: (name, country)} from a tab-separated file: either 'number, country, name' (what
    `asn-names` below writes) or iptoasn.com's own rows ('start, end, number, country, name')."""
    out: dict[int, tuple[str, str]] = {}
    with (gzip.open if str(path).endswith(".gz") else open)(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            p = line.rstrip("\r\n").split("\t")
            if len(p) >= 5:
                p = p[2:5]
            if len(p) == 3 and p[0].isdigit() and 0 < int(p[0]) < 2 ** 32 and p[2] and p[2] != "Not routed":
                out.setdefault(int(p[0]), (re.sub(r"[^\x20-\x7e]", " ", p[2]).strip()[:60],
                                           p[1] if re.fullmatch(r"[A-Z]{2}", p[1]) else ""))
    return out


def asn_names(wait: bool = False) -> dict[int, tuple[str, str]]:
    """The network-name table, if the file is there (ASN_NAMES, default asn-names.tsv beside the analytics
    database). Read once, in the background, so no request waits for it; wait=True (the stats page) waits."""
    if not _NAMES_LOADER:
        def load():
            try:
                _NAMES.update(read_asn_names(os.environ.get("ASN_NAMES") or db_path().parent / "asn-names.tsv"))
            except OSError:
                pass      # no table: numbers only, with the large networks named from KNOWN_NETWORKS
            except Exception as e:
                print(f"analytics: network names not read: {type(e).__name__}")
        _NAMES_LOADER.append(threading.Thread(target=load, daemon=True))
        _NAMES_LOADER[0].start()
    if wait:
        _NAMES_LOADER[0].join(15)
    return _NAMES


def network(asn: int, wait: bool = False) -> tuple[str, str, bool]:
    """(name, kind, whether the kind is a guess from the name) for a network number."""
    if asn in KNOWN_NETWORKS:
        return (*KNOWN_NETWORKS[asn], False)
    name = asn_names(wait).get(asn, ("", ""))[0]
    if not name:
        return "", NO_NAME, False
    return name, next((kind for kind, rx in NAME_SIGNS if rx.search(name)), OTHER), True


def caller(scope, h: dict) -> dict:
    """Where a request came from, as far as Cloudflare says: country, US state, city (see cities()) and network
    number. Of the location headers Cloudflare can add, only CF-IPCountry, CF-Region-Code and CF-IPCity are read;
    its latitude, longitude and postal code headers are never looked at."""
    from starlette.requests import Request
    if not through_cloudflare(Request(scope), h):
        return {"country": DIRECT, "state": None, "city": None, "asn": None}
    cc = h.get("cf-ipcountry", "").strip().upper()
    country = "Tor" if cc == "T1" else cc if re.fullmatch(r"[A-Z]{2}", cc) and cc != "XX" else UNKNOWN
    state = city = asn = None
    region = h.get("cf-region-code", "").strip().upper()
    if country == "US" and region in US_STATES:
        state = region
        raw = h.get("cf-ipcity", "")
        try:
            raw = raw.encode("latin-1").decode("utf-8")      # Cloudflare sends UTF-8
        except UnicodeError:
            pass
        name = cities().get((_plain(raw), state))
        city = f"{name}, {state}" if name else None
    header = os.environ.get("VISITOR_ASN_HEADER", "").strip().lower()
    m = re.fullmatch(r"(?:AS)?(\d{1,10})", h.get(header, "").strip(), re.I) if header else None
    if m and 0 < int(m.group(1)) < 2 ** 32:
        asn = int(m.group(1))
    return {"country": country, "state": state, "city": city, "asn": asn}


def count_where(use: str, who: dict) -> None:
    """One call from `who` (see caller). A call from a cloud or hosting network is counted as that, not as its
    place: the place would be the data centre's, not a person's."""
    if who["asn"]:
        COLLECTOR.add("where_net", f"AS{who['asn']}", use)
    if who["asn"] and network(who["asn"])[1] == CLOUD:
        COLLECTOR.add("where_country", DATA_CENTRE, use)
        return
    COLLECTOR.add("where_country", who["country"], use)
    if who["state"]:
        COLLECTOR.add("where_state", who["state"], use)
    if who["city"]:
        COLLECTOR.add("where_city", who["city"], use)


def tool_params() -> dict[str, frozenset]:
    """{tool name: its parameter names} for the tools the server registered."""
    global _TOOLS
    if _TOOLS is None:
        try:
            from election_atlas import server
            _TOOLS = {t.name: frozenset((t.parameters or {}).get("properties") or ())
                      for t in server.mcp._tool_manager.list_tools()}
        except Exception:
            return {}
    return _TOOLS


def clean_levels(*values) -> list[str]:
    """The levels a call asked for, each one a name from the server's own list (anything else is '(not a level)',
    so nothing a caller typed is kept). A value is a list or a comma-separated string."""
    try:
        from election_atlas import server
        known = server.ALL_LEVELS
    except Exception:
        known = frozenset()
    out = set()
    for v in values:
        for x in (v if isinstance(v, list) else v.split(",") if isinstance(v, str) else [])[:30]:
            s = x.strip().lower() if isinstance(x, str) else ""
            if s:
                out.add(s if s in known else NOT_A_LEVEL)
    return sorted(out) or [NONE_GIVEN]


def _yes(v) -> bool:
    return v is True or str(v).strip().lower() in ("1", "true", "yes", "on")


def count_asked(endpoint: str, use: str, levels: list[str] | None, officials: str | None, regions) -> None:
    for lvl in levels or ():
        COLLECTOR.add("ask_level", endpoint, lvl)
    if officials:
        COLLECTOR.add("ask_officials", endpoint, officials)
    states = {r for r in regions or () if r in REGIONS}
    if len(states) == 1:
        COLLECTOR.add("ask_state", endpoint, min(states))
        COLLECTOR.add("ask_state_by", min(states), use)


def count_tool_call(who: dict, client: str, params: dict, regions) -> None:
    """One MCP tools/call: where it came from, and from its arguments only the level names and whether officials
    were wanted."""
    use = f"mcp:{client}"
    count_where(use, who)
    name, args = params.get("name"), params.get("arguments")
    takes = tool_params().get(name) if isinstance(name, str) else None
    if takes is None:     # not one of the server's tools: the name is whatever the caller typed, so it isn't used
        return
    args = args if isinstance(args, dict) else {}
    levels = clean_levels(*(args.get(k) for k in LEVEL_PARAMS if k in takes)) if takes & set(LEVEL_PARAMS) else None
    officials = (("yes" if _yes(args.get("include_officials")) else "no") if "include_officials" in takes
                 else "yes" if "official" in name else None)
    count_asked(name, use, levels, officials, regions)


def count_lookup_or_api(scope, h: dict, status: int, body: bytes, regions) -> None:
    """An answered site lookup or JSON API call. Told apart by path alone, so the JSON API's routes (/v1/address,
    /v1/point; api.py) are counted whatever page_group calls them. From the request only `levels` and `officials`
    are read."""
    path, method = scope["path"], scope["method"]
    if status != 200 or method not in ("GET", "POST"):
        return
    if path in SITE_LOOKUPS:
        if bot_name(h.get("user-agent", "")):
            return
        count_where("lookup", caller(scope, h))
        count_asked(path, "lookup", None, None, regions)
    elif path.startswith("/v1/") and not path.startswith("/v1/boundaries"):
        m = re.fullmatch(r"/v1/([a-z][a-z_-]{0,29})", path)
        asked: dict = {}
        if method == "POST":
            try:
                asked = json.loads(body or b"null")
            except ValueError:
                pass
        else:
            q = urllib.parse.parse_qs(scope.get("query_string", b"").decode("latin-1"))
            asked = {k: q[k][0] for k in ("levels", "officials") if k in q}
        if not isinstance(asked, dict):
            asked = {}
        count_where("api", caller(scope, h))
        count_asked(f"/v1/{m.group(1)}" if m else "/v1/(other)", "api", clean_levels(asked.get("levels")),
                    "yes" if _yes(asked.get("officials")) else "no", regions)



class Analytics:
    """Outermost ASGI middleware: counts the request after it's answered; never changes or delays the response
    (the bodies of MCP and JSON API requests are teed while the app reads them, capped at 64 KB, and dropped once
    counted)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        status = {"code": 0}
        body = bytearray()
        is_mcp = scope["method"] == "POST" and path.startswith(TEE)   # or a JSON API call: its body says what was asked
        answer = _ANSWER.set(set())     # the tools note the answer's state here (note_region)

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
            regions = _ANSWER.get() or ()
            _ANSWER.reset(answer)
            try:
                self.record(scope, status["code"], bytes(body) if is_mcp else b"", regions)
            except Exception as e:
                print(f"analytics record failed: {type(e).__name__}: {e}")

    def record(self, scope, status: int, body: bytes, regions=()) -> None:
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
            calls = []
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
                    if tool in tool_params() or not tool_params():   # a made-up tool name is a probe, not use
                        COLLECTOR.unique(f"tool:{mcp_client(ua)}", ip, ua)   # distinct callers of this program today
                    ga.SENDER.event(anon, "mcp_tool_call", tool_name=tool, mcp_client=mcp_client(ua))
                    calls.append(params)
            for params in calls:   # the answer's state is known only when the request held one call
                count_tool_call(caller(scope, h), mcp_client(ua), params, regions if len(calls) == 1 else ())
            return
        if path == SEEN_PATH:
            if scope["method"] == "POST":
                self.seen(ip, ua)
            return
        group = page_group(path)
        if group is None or scope["method"] not in ("GET", "HEAD", "POST"):
            return
        if status == 429:
            refused = scope.get("election_atlas.refused")   # set by crawlers.PageGuard
            COLLECTOR.add("refused" if refused else "limited", refused or group, group if refused else "")
            return
        count_lookup_or_api(scope, h, status, body, regions)
        if group == "support_click":   # the page pings this when a visitor clicks a Support link (which leaves for Stripe)
            if scope["method"] == "POST" and not bot_name(ua) and COLLECTOR.first_today("support", ip, ua):
                COLLECTOR.add("support", "click")   # one per visitor per day
            return
        if group == "api_feedback":    # feedback.py counts what was sent itself
            return
        if group in ("api_lookup", "api_demo", "api_enquiry", "api_v1_address", "api_v1_point", "download"):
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
        if ref == "direct" and group in DEEP_PAGES and reason in (None, "no-language", "no-fetch-metadata"):
            # Looks like a browser, or an old one that sends no fetch metadata. A person, or a scraper that reads
            # pages without running them? The page's script says which: until it pings this is counted as a suspect.
            reason = reason or NO_BEACON
            COLLECTOR.add("suspect", group, reason)
            COLLECTOR.hold(ip, ua, group, caller(scope, h), reason)
            return
        if reason:
            COLLECTOR.add("suspect", group, reason)
            return
        if ref != "internal":
            COLLECTOR.landed_today(ip, ua, record=True)
        COLLECTOR.add("view", group, ref)
        count_where("view", caller(scope, h))
        if host:
            COLLECTOR.add("ref", host)
        COLLECTOR.unique("site", ip, ua)

    @staticmethod
    def seen(ip: str, ua: str) -> None:
        """The page's script ran: the landings held for this visitor were a browser's, so they are people after all."""
        held = COLLECTOR.release(ip, ua)
        if not held:
            return
        COLLECTOR.landed_today(ip, ua, record=True)
        for group, who, reason in held:
            COLLECTOR.add("suspect", group, reason, -1)
            COLLECTOR.add("view", group, "direct")
            count_where("view", who)
        COLLECTOR.unique("site", ip, ua)


# ---------- /stats ----------

WHERE_TABLES = {"where_country": "countries", "where_state": "states", "where_city": "cities", "where_net": "networks"}
USES = {"lookup": "site_lookups", "view": "page_views", "api": "json_api"}      # 'mcp:<client>' is mcp_tool_calls
USE_TITLES = {"site_lookups": "Site lookups", "page_views": "Page views", "json_api": "JSON API",
              "mcp_tool_calls": "MCP tool calls"}


def _use(sub: str) -> tuple[str, str | None]:
    return ("mcp_tool_calls", sub[4:]) if sub.startswith("mcp:") else (USES.get(sub, sub), None)


def _tops(d, n: int):
    """Counters to plain dicts, largest first, `n` entries each; empty ones dropped."""
    if isinstance(d, collections.Counter):
        return dict(d.most_common(n))
    return {k: v for k, v in ((k, _tops(v, n)) for k, v in d.items()) if v}


def who_and_what(rows, top: int = 40) -> dict:
    """The where_* and ask_* counts in `rows` (day, kind, key, sub, n), arranged for /stats and /stats.json."""
    tree = lambda: collections.defaultdict(lambda: collections.defaultdict(collections.Counter))   # noqa: E731
    where, by_client, asked = tree(), tree(), collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
    flat = collections.defaultdict(collections.Counter)
    for _, kind, key, sub, n in rows:
        if kind in WHERE_TABLES:
            use, client = _use(sub)
            for into in (where[use], *([by_client[client]] if client is not None else [])):
                into[WHERE_TABLES[kind]][key] += n
                if kind == "where_net" and key[2:].isdigit():
                    into["network_kinds"][network(int(key[2:]), wait=True)[1]] += n
        elif kind == "ask_level":
            flat["levels"][sub] += n
            asked["levels_by_endpoint"][key][sub] += n
        elif kind == "ask_officials":
            asked["officials"][key][sub] += n
        elif kind == "ask_state":
            asked["answer_states_by_endpoint"][key][sub] += n
        elif kind == "ask_state_by":
            use, client = _use(sub)
            flat["answer_states"][key] += n
            asked["answer_states_by_use"][use][key] += n
            if client is not None:
                asked["answer_states_by_mcp_client"][client][key] += n
    busiest = sorted(by_client, key=lambda c: -sum(by_client[c]["countries"].values()))[:25]
    order = (*WHERE_TABLES.values(), "network_kinds")
    tables = lambda t: {k: t[k] for k in order if k in t}   # noqa: E731
    return _tops({"where": {**{u: tables(where[u]) for u in USE_TITLES if u in where},
                            "mcp_tool_calls_by_client": {c: tables(by_client[c]) for c in busiest}},
                  "asked": {**flat, **asked}}, top)


def network_names(*parts: dict) -> dict:
    """{'AS7922': {name, kind, kind_is_a_guess}} for every network number in the given who_and_what() results."""
    out = {}
    def walk(d):
        for k, v in d.items():
            if k == "networks":
                for a in v:
                    if a not in out and a[2:].isdigit():
                        name, kind, guess = network(int(a[2:]), wait=True)
                        out[a] = {"name": name, "kind": kind, **({"kind_is_a_guess": True} if guess else {})}
            elif isinstance(v, dict):
                walk(v)
    for part in parts:
        walk(part)
    return out


WHO_WHAT_NOTES = {
    "place": "What Cloudflare says about the caller's address (country, US state, city), read only when the request "
             f"came through Cloudflare; otherwise '{DIRECT}'. '{UNKNOWN}': Cloudflare gave no country.",
    "cities": f"A city is named only if it has {CITY_MIN_POPULATION:,} residents or more in the atlas; calls from "
              "smaller or unrecognised places are in their state's count only.",
    "cloud": f"A call from a cloud or hosting network is counted as '{DATA_CENTRE}', not under a place: the place "
             "would be the data centre's. This needs the network number (VISITOR_ASN_HEADER); without it every call "
             "is counted under the place Cloudflare gives.",
    "networks": "A network is its number (ASN). Names and kinds come from a short built-in list of large networks "
                "and, if the file is present, iptoasn.com's public-domain table; kind_is_a_guess marks a kind "
                "guessed from the name.",
    "asked": "Levels are names from the server's own list; answer states are two-letter codes, counted when an "
             "answer is about exactly one state or province. No address, coordinate, ZIP code or id is counted.",
}


def summary(days: int = 30) -> dict:
    COLLECTOR.flush()
    since = (datetime.now(UTC) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    conn = connect()
    try:
        rows = conn.execute("SELECT day, kind, key, sub, n FROM counts WHERE day >= ? ORDER BY day", (since,)).fetchall()
        back_since = (datetime.now(UTC) - timedelta(days=RETURN_WINDOW - 1)).strftime("%Y-%m-%d")
        back = conn.execute("SELECT day, kind, key, sub, n FROM counts WHERE day >= ? AND (kind = 'tool' OR "
                            "(kind = 'uniques' AND key LIKE 'tool:%')) ORDER BY day", (back_since,)).fetchall()
    finally:
        conn.close()
    by = collections.defaultdict(collections.Counter)
    people = collections.defaultdict(dict)                   # distinct callers of tools by day and by program
    daily = collections.defaultdict(lambda: collections.Counter())
    callers = collections.defaultdict(collections.Counter)   # tool calls by day and by program
    detail = collections.defaultdict(list)                   # who-and-what rows by day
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
        elif kind == "refused":     # answered 429 by crawlers.PageGuard: key is the class, sub the page group
            by["refused"][f"{key} → {sub}"] += n
            daily[day]["refused"] += n
            daily[day][f"refused_{key.replace('-', '_')}"] += n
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
        elif kind == "uniques" and key.startswith("tool:"):
            people[day][key[5:]] = max(people[day].get(key[5:], 0), n)
        elif kind == "uniques":
            daily[day][f"uniques_{key}"] = max(daily[day][f"uniques_{key}"], n)
        elif kind in WHO_WHAT:      # arranged by who_and_what() below
            detail[day].append((day, kind, key, sub, n))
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
    week = (datetime.now(UTC) - timedelta(days=6)).strftime("%Y-%m-%d")
    ww = {f"last_{days}_days": who_and_what([r for d in detail for r in detail[d]]),
          "last_7_days": who_and_what([r for d in detail if d >= week for r in detail[d]])}
    ww.update(network_names=network_names(*ww.values()), notes=WHO_WHAT_NOTES)
    per_day = {d: who_and_what(detail[d], top=10) for d in detail}
    return {"since": since, "days": days, "suspects_split_since": sep,
            "daily": [{"day": d, **daily[d], **({"tool_callers": dict(callers[d].most_common(40))} if d in callers else {}),
                       **({"tool_caller_people": people[d]} if d in people else {}),
                       **({"who_and_what": per_day[d]} if per_day.get(d) else {})}
                      for d in sorted(set(daily) | set(per_day))],
            "who_and_what": ww,
            "returning_callers": returning(back, back_since),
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


def who_what_html(w: dict) -> str:
    """The who-and-what tables: for each window, where each kind of use came from, and what was asked for."""
    names = w.get("network_names") or {}
    uses = list(USE_TITLES)

    def table(title: str, head: list[str], rows: list[list]) -> str:
        if not rows:
            return f"<h3>{E(title)}</h3><p class=note>Nothing yet.</p>"
        th = "".join(f"<th{'' if i == 0 or isinstance(rows[0][i], str) else ' class=n'}>{E(x)}</th>" for i, x in enumerate(head))
        tr = "".join("<tr>" + "".join(f"<td>{E(c)}</td>" if isinstance(c, str) else f"<td class=n>{c:,}</td>" for c in r) + "</tr>"
                     for r in rows)
        return f"<h3>{E(title)}</h3><table><tr>{th}</tr>{tr}</table>"

    def by_use(where: dict, what: str, first: str, limit: int = 40, label=lambda k: [k]) -> str:
        total = collections.Counter()
        for u in uses:
            total.update(where.get(u, {}).get(what, {}))
        extra = len(label("AS0")) - 1
        return table(TITLES[what], [first, *HEADS.get(what, [])[:extra], *USE_TITLES.values()],
                     [[*label(k), *(where.get(u, {}).get(what, {}).get(k, 0) for u in uses)]
                      for k, _ in total.most_common(limit)])

    def net(k: str) -> list[str]:
        i = names.get(k, {})
        return [k, i.get("name", ""), i.get("kind", "") + (" (guess)" if i.get("kind_is_a_guess") else "")]

    def short(d: dict, n: int = 6) -> str:
        return ", ".join(f"{k} {v:,}" for k, v in list(d.items())[:n])

    TITLES = {"countries": "Countries", "states": "US states", "cities": "Cities", "networks": "Networks",
              "network_kinds": "Kind of network"}
    HEADS = {"networks": ["Name", "Kind"]}
    out = []
    for key, part in w.items():
        if not key.startswith("last_"):
            continue
        where, asked = part.get("where", {}), part.get("asked", {})
        clients = where.get("mcp_tool_calls_by_client", {})
        out.append(f"<h2>Who and what: {E(key.replace('_', ' '))}</h2>")
        if not where and not asked:
            out.append("<p class=note>Nothing yet.</p>")
            continue
        out.append(by_use(where, "countries", "Country"))
        out.append(by_use(where, "states", "State"))
        out.append(by_use(where, "cities", "City"))
        out.append(by_use(where, "networks", "Network", label=net))
        out.append(by_use(where, "network_kinds", "Kind"))
        out.append(table("MCP tool calls by client", ["Client", "Countries", "States", "Cities", "Networks"],
                         [[c, *(short(t.get(x, {})) for x in ("countries", "states", "cities", "networks"))]
                          for c, t in clients.items()]))
        out.append(table("Levels asked for", ["Tool or endpoint", "Level", "Calls"],
                         [[e, lvl, n] for e, lv in asked.get("levels_by_endpoint", {}).items() for lvl, n in lv.items()]))
        out.append(table("Officials asked for", ["Tool or endpoint", "Yes", "No"],
                         [[e, yn.get("yes", 0), yn.get("no", 0)] for e, yn in asked.get("officials", {}).items()]))
        by = asked.get("answer_states_by_use", {})
        out.append(table("States and provinces asked about", ["State", *(USE_TITLES[u] for u in uses if u != "page_views")],
                         [[st, *(by.get(u, {}).get(st, 0) for u in uses if u != "page_views")]
                          for st in asked.get("answer_states", {})]))
        out.append(table("States asked about, by tool or endpoint", ["Tool or endpoint", "States"],
                         [[e, short(d, 12)] for e, d in asked.get("answer_states_by_endpoint", {}).items()]))
        out.append(table("States asked about, by MCP client", ["Client", "States"],
                         [[c, short(d, 12)] for c, d in asked.get("answer_states_by_mcp_client", {}).items()]))
    notes = "".join(f"<li>{E(v)}</li>" for v in (w.get("notes") or {}).values())
    return "".join(out) + (f"<ul class=note>{notes}</ul>" if notes else "")


def returning_html(r: dict) -> str:
    """The 'who came back' table of the stats page."""
    if not r or not r.get("programs"):
        return "<h2>Who came back</h2><p class=note>No program has called a tool yet.</p>"
    kinds = {"app": "App a person works in", "tester": "Tester or directory checker", "plain": "Library name or none"}
    need = r.get("return_days", RETURN_DAYS)
    back = r.get("came_back") or []
    lead = (f"<p><b>Back on {need} or more days: {E(', '.join(back))}.</b></p>" if back else
            f"<p class=note>No app a person works in has called a tool on {need} different days yet.</p>")
    rows = "".join(
        f"<tr><td>{'<b>' if q['name'] in back else ''}{E(q['name'])}{'</b>' if q['name'] in back else ''}</td>"
        f"<td>{E(kinds.get(q['kind'], q['kind']))}</td><td class=n>{q['days']:,}</td><td>{E(q['first'])}</td>"
        f"<td>{E(q['last'])}</td><td class=n>{q['calls']:,}</td>"
        f"<td class=n>{'' if q.get('most_callers_in_a_day') is None else format(q['most_callers_in_a_day'], ',')}</td>"
        f"<td>{E(', '.join(f'{k} {v:,}' for k, v in q['tools'].items()))}</td></tr>" for q in r["programs"])
    return (f"<h2>Who came back: programs that called tools, last {r.get('window_days', RETURN_WINDOW)} days</h2>{lead}"
            "<table><tr><th>Program</th><th>Kind</th><th class=n>Days with a tool call</th><th>First day</th>"
            "<th>Last day</th><th class=n>Tool calls</th><th class=n>Most callers in a day</th><th>Tools used most</th></tr>"
            f"{rows}</table><p class=note>{E(RETURN_NOTES['limit'])} {E(RETURN_NOTES['probes'])}</p>")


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
h1{{font-size:26px}}h2{{font-size:18px;margin:26px 0 8px}}h3{{font-size:15px;margin:18px 0 6px}}table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e3e1da}}
th,td{{text-align:left;padding:7px 10px;border-top:1px solid #e3e1da}}.n{{text-align:right;font-variant-numeric:tabular-nums}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}}.note{{color:#5d6270}}</style></head><body><main>
<h1>Boundary Atlas stats</h1><p class=note>Last {t['days']} days (since {E(t['since'])}, UTC). Page views and visitors are people
(requests that look like a real browser); crawlers and browser-looking requests that are probably automated are counted
separately. Unique counts are approximate (a daily hash, nothing stored about people).{split}</p>
{g_html}
{eq_html}
{fb_html}
{returning_html(t.get("returning_callers") or {})}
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
{who_what_html(t.get("who_and_what") or {})}
<p class=note>JSON: /stats.json (same login).</p></main></body></html>"""


def register(mcp) -> None:
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response

    def deny() -> Response:
        if not os.environ.get("STATS_KEY"):
            return Response("Not found", status_code=404)
        return Response("Login required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="stats"'})

    @mcp.custom_route(SEEN_PATH, methods=["POST"])
    async def seen(request: Request) -> Response:   # counted by Analytics.record; nothing to do here
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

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


def fetch_asn_names(out: Path, url: str = ASN_SOURCE) -> int:
    """Fetch iptoasn.com's table and write `out` as 'number, country, name' rows, one per network.
    Returns the number of networks."""
    import tempfile
    import urllib.request
    with tempfile.TemporaryDirectory() as d:
        raw = Path(d) / "ip2asn.tsv.gz"
        req = urllib.request.Request(url, headers={"User-Agent": "asn-names/1.0"})
        with urllib.request.urlopen(req, timeout=120) as r, open(raw, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        names = read_asn_names(raw)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(f"{a}\t{cc}\t{name}\n" for a, (name, cc) in sorted(names.items())), encoding="utf-8")
    return len(names)


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 2 and sys.argv[1] == "asn-names":
        target = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(os.environ.get("ASN_NAMES") or db_path().parent / "asn-names.tsv")
        print(f"{fetch_asn_names(target):,} networks written to {target}")
    else:
        print("usage: python -m election_atlas.analytics asn-names [file]")
