"""A polite, caching client for the USAspending.gov API (https://api.usaspending.gov, no key needed).

Every request is cached on disk (data/cache/usaspending/<sha256 of path+body>.json), so nothing is fetched twice.
Requests are paced by one shared limiter (default 2.5 a second at most, across all threads). A 429, 403 or repeated 5xx is NOT worked around: the
client raises `Throttled` and the loader stops. Responses are untrusted data: they are only ever parsed as JSON.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from election_atlas.db import ROOT

API = "https://api.usaspending.gov"
UA = "boundary-atlas/0.1 (+https://boundarymcp.com/)"
CACHE_DIR = ROOT / "data" / "cache" / "usaspending"


class Throttled(RuntimeError):
    """The API refused or throttled us. Stop and report; do not retry around it."""


class Client:
    def __init__(self, cache_dir: Path | None = None, max_per_second: float = 2.5, offline: bool = False):
        self.cache_dir = Path(cache_dir or CACHE_DIR)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.interval = 1.0 / max_per_second
        self.offline = offline
        self.calls = 0          # requests that went to the network
        self.hits = 0           # answered from the disk cache
        self.net_seconds = 0.0
        self._last = 0.0
        self.stopped = False    # set after a refusal: every later request raises at once
        self._lock = threading.Lock()

    def _path(self, method: str, path: str, body: dict | None) -> Path:
        key = f"{method} {path} {json.dumps(body, sort_keys=True, separators=(',', ':'))}"
        return self.cache_dir / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    def request(self, path: str, body: dict | None = None) -> dict:
        method = "POST" if body is not None else "GET"
        cached = self._path(method, path, body)
        if cached.exists():
            with self._lock:
                self.hits += 1
            return json.loads(cached.read_text())
        if self.stopped:
            raise Throttled("stopped after an earlier refusal")
        if self.offline:
            raise KeyError(f"not cached: {path} {body}")
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(3):
            with self._lock:
                wait = self._last + self.interval - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                self._last = time.monotonic()
            req = urllib.request.Request(API + path, data=data, method=method,
                                         headers={"User-Agent": UA, "Content-Type": "application/json"})
            t0 = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    raw = r.read()
                with self._lock:
                    self.calls += 1
                    self.net_seconds += time.monotonic() - t0
                parsed = json.loads(raw)
                tmp = cached.with_suffix(f".{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(parsed, separators=(",", ":")))
                tmp.replace(cached)
                return parsed
            except urllib.error.HTTPError as e:
                with self._lock:
                    self.calls += 1
                if e.code in (429, 403, 401):
                    self.stopped = True
                    raise Throttled(f"{e.code} from {path}: stopping, not working around it") from e
                if e.code >= 500 and attempt < 2:
                    time.sleep(5 * (attempt + 1))
                    continue
                if e.code >= 500:
                    self.stopped = True
                    raise Throttled(f"{e.code} from {path} three times: stopping") from e
                raise RuntimeError(f"{e.code} from {path}: {e.read()[:300]!r}") from e
            except (urllib.error.URLError, TimeoutError, http.client.HTTPException, ConnectionError):
                if attempt == 2:
                    self.stopped = True
                    raise Throttled(f"{path} unreachable three times: stopping") from None
                time.sleep(5 * (attempt + 1))
        raise AssertionError("unreachable")
