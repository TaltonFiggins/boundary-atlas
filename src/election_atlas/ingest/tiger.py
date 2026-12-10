"""Download helper for the Census TIGER/Line layers added in 2026 (school districts, metro areas, tribal areas).

Files come only from census.gov (and nces.ed.gov for checks), are kept in their own folder under data/cache, and
are read only as data (GDAL through /vsizip; nothing from an archive is ever executed or extracted to disk).
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .common import CACHE, UA

ALLOWED_HOSTS = ("www2.census.gov", "www.census.gov", "nces.ed.gov")
TIGER_YEAR = "2026"          # newest TIGER/Line release (published 2026-10-06 / 07)
TIGER_BASE = f"https://www2.census.gov/geo/tiger/TIGER{TIGER_YEAR}"
FOLDER = CACHE / f"tiger{TIGER_YEAR}"


def download(url: str, folder: str, *, max_age_days: float = 365, retries: int = 6) -> Path | None:
    """Fetch `url` into data/cache/tiger<year>/<folder>/ (once) and return the path; None when the server says 404."""
    import time

    host = urllib.parse.urlparse(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError(f"refusing to download from {host}: only census.gov and nces.ed.gov are allowed")
    dest = FOLDER / folder / url.rsplit("/", 1)[1]
    if dest.exists() and dest.stat().st_size and time.time() - dest.stat().st_mtime < max_age_days * 86400:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=180) as r:
                data = r.read()
            if url.endswith(".zip") and data.lstrip()[:1] == b"<":   # census.gov answers a missing file with an HTML page
                return None
            if url.endswith(".zip") and not data.startswith(b"PK"):
                raise RuntimeError(f"{url} did not return a zip file")
            tmp = dest.with_suffix(dest.suffix + ".part")
            tmp.write_bytes(data)
            tmp.replace(dest)
            return dest
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == retries - 1:
                raise
            if e.code == 429:   # census.gov rate limit: back off properly
                time.sleep(20 * (attempt + 1))
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
        time.sleep(2 * (attempt + 1))
    return None


def block_population(ids: list[str], geoms: list, states: dict | None = None) -> dict[str, int]:
    """2020 Census residents per shape: each 2020 block counts toward every shape its internal point lies in (shapes
    may overlap, as tribal areas do). Reads the cached TIGER 2020 block attribute tables state by state."""
    import numpy as np
    import shapely

    from .crosswalk import block_attributes
    from .us import STATES

    tree = shapely.STRtree(np.array(geoms, dtype=object))
    pop = dict.fromkeys(ids, 0)
    for fips in states or STATES:
        battrs = block_attributes(fips)
        keys = list(battrs)
        pts = shapely.points(np.array([battrs[b][3] for b in keys]), np.array([battrs[b][2] for b in keys]))
        pi, ti = tree.query(pts, predicate="intersects")
        for i, t in zip(pi, ti):
            pop[ids[t]] += battrs[keys[i]][0]
    return pop
