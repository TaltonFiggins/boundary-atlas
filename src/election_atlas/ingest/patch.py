"""Ship the local-district layer as a small patch file instead of re-uploading the whole atlas.

The hosted atlas is one ~1.7 GB SQLite file on a volume; city council and county board districts change far more
often than the rest (new cities, new members after each election) and are a few megabytes. So:

  uv run python -m election_atlas.ingest.patch export data/atlas.patch.db    # from a freshly ingested local atlas
  # upload it next to the hosted atlas.db as atlas.patch.db, then restart the server

At startup the server calls apply_pending(): if `atlas.patch.db` sits beside the atlas, it REPLACES every
council_district / county_district row (with its shape, officials, ZIP links, council links and sources) by the
patch's, in one transaction, rebuilds the search index and renames the patch to `atlas.patch.applied.db`. A patch is
always the complete local layer, so applying it is idempotent and a failed apply leaves the atlas untouched.
"""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

from election_atlas.db import DB_PATH, connect, now

LEVELS = ("council_district", "county_district")
SOURCE_LIKE = ("us-council-%", "us-county-board-%", "us-local-district-%")
NAME = "atlas.patch.db"
_IN = ",".join(f"'{lvl}'" for lvl in LEVELS)
_SRC = " OR ".join(f"id LIKE '{p}'" for p in SOURCE_LIKE)
_SRC_REF = " OR ".join(f"source_id LIKE '{p}'" for p in SOURCE_LIKE)
TABLES = {   # table -> which of its rows belong to the local layer
    "sources": _SRC,
    "geographies": f"level IN ({_IN})",
    "boundaries": f"id IN (SELECT id FROM geographies WHERE level IN ({_IN}))",
    "officials": f"geo_id IN (SELECT id FROM geographies WHERE level IN ({_IN}))",
    "geo_links": f"from_id IN (SELECT id FROM geographies WHERE level IN ({_IN})) "
                 f"OR to_id IN (SELECT id FROM geographies WHERE level IN ({_IN}))",
    "gov_links": _SRC_REF,
}


def export(conn: sqlite3.Connection, out: Path | str) -> dict[str, int]:
    """Write the local layer of `conn`'s atlas to a new patch file. Returns row counts per table."""
    out = Path(out)
    out.unlink(missing_ok=True)
    conn.execute("ATTACH DATABASE ? AS patch", (str(out),))
    counts = {}
    try:
        for table, where in TABLES.items():
            conn.execute(f"CREATE TABLE patch.{table} AS SELECT * FROM main.{table} WHERE {where}")
            counts[table] = conn.execute(f"SELECT COUNT(*) FROM patch.{table}").fetchone()[0]
        conn.execute("CREATE TABLE patch.meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany("INSERT INTO patch.meta VALUES (?, ?)", [("made_at", now()), ("levels", ",".join(LEVELS))])
        conn.commit()
    finally:
        conn.execute("DETACH DATABASE patch")
    return counts


def apply(db_path: Path | str, patch_path: Path | str) -> dict[str, int]:
    """Replace the atlas's local layer with the patch's. One transaction; raises (and changes nothing) on any error."""
    conn = connect(db_path)   # read-write; also brings the schema up to date
    conn.execute("ATTACH DATABASE ? AS patch", (str(patch_path),))
    counts = {}
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM patch.sqlite_master WHERE type = 'table'")}
        missing = set(TABLES) - have
        if missing:
            raise RuntimeError(f"not a local-district patch (no {', '.join(sorted(missing))})")
        conn.execute("BEGIN IMMEDIATE")
        # The districts already here, listed once: each delete below then goes through an index (a subquery on
        # `level` inside an OR made SQLite scan the whole link table for every row).
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _old_local (id TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM _old_local")
        conn.execute(f"INSERT INTO _old_local SELECT id FROM main.geographies WHERE level IN ({_IN})")
        # Children first: links, officials and shapes hang off the district rows.
        for table, col in (("geo_links", "from_id"), ("geo_links", "to_id"), ("officials", "geo_id"), ("boundaries", "id")):
            conn.execute(f"DELETE FROM main.{table} WHERE {col} IN (SELECT id FROM _old_local)")
        conn.execute(f"DELETE FROM main.gov_links WHERE {TABLES['gov_links']}")
        conn.execute("DELETE FROM main.geographies WHERE id IN (SELECT id FROM _old_local)")
        for table in ("sources", "geographies", "boundaries", "officials", "geo_links", "gov_links"):
            cols = [r[1] for r in conn.execute(f"PRAGMA patch.table_info({table})")]
            mine = {r[1] for r in conn.execute(f"PRAGMA main.table_info({table})")}
            cols = [c for c in cols if c in mine]
            use = ", ".join(cols)
            if table == "sources":
                # Updated in place, never deleted: removing a source makes SQLite look through every geography, link
                # and shape for rows that still cite it (none of those columns is indexed), about 80 s for 300 sources.
                # A source the patch no longer has is left behind with no rows.
                sets = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "id")
                conn.execute(f"INSERT INTO main.sources ({use}) SELECT {use} FROM patch.sources WHERE true "
                             f"ON CONFLICT(id) DO UPDATE SET {sets}")
            else:
                conn.execute(f"INSERT OR REPLACE INTO main.{table} ({use}) SELECT {use} FROM patch.{table}")
            counts[table] = conn.execute(f"SELECT COUNT(*) FROM patch.{table}").fetchone()[0]
        # Foreign keys are enforced on this connection, so a district whose city or county isn't in this atlas, or a
        # link to a ZIP it doesn't have, has already raised above.
        conn.execute("INSERT INTO geographies_fts(geographies_fts) VALUES ('rebuild')")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("DETACH DATABASE patch")
        conn.close()
    return counts


def apply_pending(db_path: Path | str = DB_PATH) -> dict[str, int] | None:
    """Apply `atlas.patch.db` if it sits beside the atlas, then move it aside. Never raises: a bad patch is logged,
    renamed to `atlas.patch.failed.db`, and the server starts on the atlas as it was."""
    patch = Path(db_path).parent / NAME
    if not patch.is_file():
        return None
    t = time.perf_counter()
    try:
        counts = apply(db_path, patch)
    except Exception as e:
        print(f"local-district patch NOT applied: {type(e).__name__}: {e}", flush=True)
        try:
            patch.replace(patch.with_name("atlas.patch.failed.db"))
        except OSError:
            pass
        return None
    patch.replace(patch.with_name("atlas.patch.applied.db"))
    print(f"local-district patch applied in {time.perf_counter() - t:.1f}s: "
          + ", ".join(f"{n:,} {t_}" for t_, n in counts.items()), flush=True)
    return counts


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "export":
        c = export(connect(), sys.argv[2])
        print(f"wrote {sys.argv[2]} ({Path(sys.argv[2]).stat().st_size / 1e6:.1f} MB): "
              + ", ".join(f"{n:,} {t}" for t, n in c.items()))
    elif len(sys.argv) == 3 and sys.argv[1] == "apply":
        print(apply(DB_PATH, sys.argv[2]))
    else:
        sys.exit("usage: python -m election_atlas.ingest.patch export <out.db> | apply <patch.db>")
