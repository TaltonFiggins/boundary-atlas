"""Download caching, source/freshness bookkeeping, and a tiny DBF reader."""

from __future__ import annotations

import hashlib
import io
import json
import math
import sqlite3
import struct
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from election_atlas.db import ROOT, now

try:  # use the OS trust store (some government sites send chains Python's bundle rejects)
    import truststore

    truststore.inject_into_ssl()
except ImportError:  # pragma: no cover
    pass

CACHE = ROOT / "data" / "cache"
UA = "boundary-atlas/0.1 (+https://boundarymcp.com/)"


@dataclass
class Source:
    id: str
    name: str
    publisher: str
    url: str
    license: str
    vintage: str
    refresh_interval_days: int
    license_url: str | None = None
    attribution: str | None = None
    notes: str | None = None


def fetch(url: str, *, cache_name: str | None = None, max_age_days: float = 7, retries: int = 3) -> bytes | None:
    """GET a URL with an on-disk cache. Returns None on 404."""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / (cache_name or hashlib.sha1(url.encode()).hexdigest())
    if path.exists() and time.time() - path.stat().st_mtime < max_age_days * 86400:
        return path.read_bytes()
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
            if not data.lstrip().startswith(b'{"error"'):  # don't cache ArcGIS error bodies (served with 200)
                path.write_bytes(data)
            return data
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == retries - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
        time.sleep(2 * (attempt + 1))
    return None


def zip_member(data: bytes, suffix: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(suffix.lower()))
        return z.read(name)


def read_dbf(data: bytes) -> Iterator[dict[str, str]]:
    """Minimal dBASE III reader (enough for Census TIGER .dbf attribute tables)."""
    nrec, hlen, rlen = struct.unpack("<xxxxIHH", data[:12])
    fields, pos = [], 32
    while data[pos] != 0x0D:
        name = data[pos : pos + 11].split(b"\x00")[0].decode("ascii")
        fields.append((name, data[pos + 16]))
        pos += 32
    for i in range(nrec):
        rec = data[hlen + i * rlen : hlen + (i + 1) * rlen]
        if rec[:1] == b"*":  # deleted
            continue
        out, off = {}, 1
        for name, length in fields:
            out[name] = rec[off : off + length].decode("utf-8", "replace").strip()
            off += length
        yield out


class Run:
    """Context manager that records a refresh attempt for one source."""

    def __init__(self, conn: sqlite3.Connection, source: Source):
        self.conn, self.source = conn, source
        self.rows = 0
        self.hasher = hashlib.sha256()

    def __enter__(self) -> "Run":
        s = self.source
        self.conn.execute(
            """INSERT INTO sources (id, name, publisher, url, license, license_url, attribution, vintage,
                                    refresh_interval_days, notes)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET name=excluded.name, publisher=excluded.publisher, url=excluded.url,
                 license=excluded.license, license_url=excluded.license_url, attribution=excluded.attribution,
                 vintage=excluded.vintage, refresh_interval_days=excluded.refresh_interval_days, notes=excluded.notes""",
            (s.id, s.name, s.publisher, s.url, s.license, s.license_url, s.attribution, s.vintage,
             s.refresh_interval_days, s.notes),
        )
        cur = self.conn.execute(
            "INSERT INTO refresh_log (source_id, started_at, status) VALUES (?, ?, 'running')", (s.id, now())
        )
        self.log_id = cur.lastrowid
        self.conn.commit()
        return self

    def hash(self, data: bytes) -> None:
        self.hasher.update(data)

    def upsert(self, rows: Iterable[dict]) -> None:
        ts = now()
        batch = []
        for r in rows:
            r.setdefault("source_id", self.source.id)
            r.setdefault("vintage", self.source.vintage)
            if isinstance(r.get("extra"), dict):  # drop NaN/inf (invalid JSON; e.g. KML drawOrder)
                r["extra"] = json.dumps({k: v for k, v in r["extra"].items()
                                         if not (isinstance(v, float) and not math.isfinite(v))},
                                        separators=(",", ":"), allow_nan=False)
            batch.append({**_DEFAULTS, **r, "updated_at": ts})
        # Only bump updated_at when something other than updated_at actually changed.
        self.conn.executemany(
            """INSERT INTO geographies (id, country, level, code, name, full_name, parent_id, region, land_sqmi,
                                        lat, lon, population, vintage, source_id, updated_at, extra)
               VALUES (:id,:country,:level,:code,:name,:full_name,:parent_id,:region,:land_sqmi,:lat,:lon,
                       :population,:vintage,:source_id,:updated_at,:extra)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, full_name=excluded.full_name, parent_id=excluded.parent_id,
                 region=excluded.region, land_sqmi=excluded.land_sqmi, lat=excluded.lat, lon=excluded.lon,
                 population=COALESCE(excluded.population, geographies.population), vintage=excluded.vintage,
                 source_id=excluded.source_id, extra=excluded.extra,
                 updated_at=CASE WHEN geographies.name IS excluded.name AND geographies.parent_id IS excluded.parent_id
                                  AND geographies.land_sqmi IS excluded.land_sqmi AND geographies.vintage IS excluded.vintage
                                  AND geographies.extra IS excluded.extra
                                 THEN geographies.updated_at ELSE excluded.updated_at END""",
            batch,
        )
        self.rows += len(batch)

    def __exit__(self, exc_type, exc, tb) -> None:
        ts = now()
        if exc:
            self.conn.rollback()
            self.conn.execute(
                "UPDATE refresh_log SET finished_at=?, status='error', message=? WHERE id=?",
                (ts, f"{exc_type.__name__}: {exc}"[:500], self.log_id),
            )
            self.conn.commit()
            return
        digest = self.hasher.hexdigest()
        prev = self.conn.execute("SELECT content_sha256 FROM sources WHERE id=?", (self.source.id,)).fetchone()[0]
        status = "unchanged" if prev == digest else "ok"
        self.conn.execute(
            """UPDATE sources SET fetched_at=?, checked_at=?, content_sha256=?, row_count=? WHERE id=?""",
            (ts, ts, digest, self.rows, self.source.id),
        )
        self.conn.execute(
            "UPDATE refresh_log SET finished_at=?, status=?, rows_upserted=? WHERE id=?",
            (ts, status, self.rows, self.log_id),
        )
        self.conn.commit()
        print(f"  {self.source.id}: {self.rows:,} rows ({status})")


_DEFAULTS = dict.fromkeys(
    ["full_name", "parent_id", "region", "land_sqmi", "lat", "lon", "population", "extra"]
)


def fnum(v: str | None) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None
