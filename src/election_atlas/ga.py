"""Optional: MCP events copied to a Google Analytics 4 property through the Measurement Protocol.

Off unless GA_MEASUREMENT_ID (G-...) and GA_API_SECRET are both set. An agent calling the MCP server has no browser,
so Google's page tag never sees it; the server sends the event itself, from a background thread, after the request
is answered. A failure here never reaches the caller.

Sent, per event: the event name (mcp_connect or mcp_tool_call), the tool's name, the client name the caller gives,
and the same anonymous id the site's own daily count uses (a hash under a random salt that changes every day).
Never sent: IP addresses, user-agent strings, tool arguments. Google sees this server's address, not the caller's.

Google answers 2xx whatever the payload holds, so "sent" below means "handed to Google", not "shown in a report".
"""

from __future__ import annotations

import collections
import json
import os
import queue
import re
import threading
import time
import urllib.request

ENDPOINT = "https://www.google-analytics.com/mp/collect"
BATCH = 25            # Google's limit of events per request
SEND_EVERY = 10       # seconds
SAFE = re.compile(r"[^A-Za-z0-9_.:\- ]")


def config() -> tuple[str, str] | None:
    mid, secret = os.environ.get("GA_MEASUREMENT_ID", "").strip(), os.environ.get("GA_API_SECRET", "").strip()
    return (mid, secret) if mid and secret else None


def enabled() -> bool:
    return config() is not None


def clean(value: str, limit: int) -> str:
    """Names come from the caller: keep plain characters only, inside Google's length limit."""
    return SAFE.sub("", str(value or ""))[:limit] or "unknown"


def post(url: str, payload: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        r.read()


class Sender:
    def __init__(self):
        self.q: queue.Queue = queue.Queue(maxsize=5000)
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.sent = self.failed = self.dropped = 0
        self.last_error = ""

    def event(self, anon: bytes, name: str, **params: str) -> None:
        """Queue one event for the caller with today's anonymous id `anon` (8 bytes)."""
        if not enabled():
            return
        cid = f"{int.from_bytes(anon[:4], 'big')}.{int.from_bytes(anon[4:8], 'big')}"
        ev = {"name": name, "params": {**{k: clean(v, 100) for k, v in params.items()},
                                       # one session per caller per day; both are needed for Realtime and user counts
                                       "session_id": str(int.from_bytes(anon[:6], "big")), "engagement_time_msec": 1}}
        try:
            self.q.put_nowait((cid, ev))
        except queue.Full:
            self.dropped += 1
            return
        if self.thread is None:
            with self.lock:
                if self.thread is None:
                    self.thread = threading.Thread(target=self._loop, daemon=True)
                    self.thread.start()

    def _loop(self) -> None:
        while True:
            time.sleep(SEND_EVERY)
            self.flush()

    def flush(self) -> None:
        """Send everything queued. One request holds one caller's events, 25 at most."""
        by: dict[str, list] = collections.defaultdict(list)
        while True:
            try:
                cid, ev = self.q.get_nowait()
            except queue.Empty:
                break
            by[cid].append(ev)
        cfg = config()
        if not cfg or not by:
            return
        url = f"{ENDPOINT}?measurement_id={cfg[0]}&api_secret={cfg[1]}"
        for cid, events in by.items():
            for i in range(0, len(events), BATCH):
                chunk = events[i:i + BATCH]
                try:
                    post(url, {"client_id": cid, "events": chunk})
                    self.sent += len(chunk)
                except Exception as e:   # never the caller's problem; the secret is in the URL, so name the error only
                    self.failed += len(chunk)
                    self.last_error = type(e).__name__

    def status(self) -> dict:
        return {"on": enabled(), "sent": self.sent, "failed": self.failed, "dropped": self.dropped,
                "last_error": self.last_error}


SENDER = Sender()
