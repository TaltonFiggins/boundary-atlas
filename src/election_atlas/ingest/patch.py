"""Ship the local-district layer as a small patch file instead of re-uploading the whole atlas.

The hosted atlas is one ~1.7 GB SQLite file on a volume; city council and county board districts change far more
often than the rest (new cities, new members after each election) and are a few megabytes. So:

  uv run python -m election_atlas.ingest.patch export data/atlas.patch.db    # from a freshly ingested local atlas
  # upload it next to the hosted atlas.db as atlas.patch.db, then restart the server

The Census layers added in 2026 (school districts, metro areas, tribal areas) ship the same way, as their own patch:

  uv run python -m election_atlas.ingest.patch export data/atlas.patch.census.db census
  # upload it as atlas.patch.census.db

Each patch carries its layer name in `meta`; applying it replaces only that layer's rows, so the two never touch each
other and either can be re-sent alone. A patch made before layers existed has no layer name and is the local layer.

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

LAYERS = {   # layer name -> the levels it owns, and the SQL LIKE patterns of the sources whose rows belong to it
    "local": {"levels": ("council_district", "county_district"),
              "sources": ("us-council-%", "us-county-board-%", "us-local-district-%", "ca-council-%")},
    "census": {"levels": ("school_district_unified", "school_district_elementary", "school_district_secondary",
                          "metro_area", "tribal_area"),
               "sources": ("us-census-tiger%-unsd", "us-census-tiger%-elsd", "us-census-tiger%-scsd",
                           "us-census-tiger%-cbsa%", "us-census-tiger%-aiannh%")},
}
LEVELS = LAYERS["local"]["levels"]         # kept for callers that import them
SOURCE_LIKE = LAYERS["local"]["sources"]
NAME = "atlas.patch.db"                    # the local layer; other layers: atlas.patch.<layer>.db
TABLE_ORDER = ("sources", "geographies", "boundaries", "officials", "geo_links", "gov_links")


def patch_name(layer: str) -> str:
    return NAME if layer == "local" else f"atlas.patch.{layer}.db"


def tables(layer: str = "local") -> dict[str, str]:
    """table -> which of its rows belong to the layer."""
    spec = LAYERS[layer]
    lv = ",".join(f"'{lvl}'" for lvl in spec["levels"])
    src = " OR ".join(f"id LIKE '{p}'" for p in spec["sources"])
    src_ref = " OR ".join(f"source_id LIKE '{p}'" for p in spec["sources"])
    return {   # table -> which of its rows belong to the layer
        "sources": src,
        "geographies": f"level IN ({lv})",
        "boundaries": f"id IN (SELECT id FROM geographies WHERE level IN ({lv}))",
        "officials": f"geo_id IN (SELECT id FROM geographies WHERE level IN ({lv}))",
        "geo_links": f"from_id IN (SELECT id FROM geographies WHERE level IN ({lv})) "
                     f"OR to_id IN (SELECT id FROM geographies WHERE level IN ({lv}))",
        "gov_links": src_ref,
    }


TABLES = tables("local")


def export(conn: sqlite3.Connection, out: Path | str, layer: str = "local") -> dict[str, int]:
    """Write one layer ('local' by default, or 'census') of `conn`'s atlas to a new patch file. Returns row counts per
    table."""
    out = Path(out)
    out.unlink(missing_ok=True)
    conn.execute("ATTACH DATABASE ? AS patch", (str(out),))
    counts = {}
    try:
        for table, where in tables(layer).items():
            conn.execute(f"CREATE TABLE patch.{table} AS SELECT * FROM main.{table} WHERE {where}")
            counts[table] = conn.execute(f"SELECT COUNT(*) FROM patch.{table}").fetchone()[0]
        conn.execute("CREATE TABLE patch.meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany("INSERT INTO patch.meta VALUES (?, ?)", [("made_at", now()), ("layer", layer),
                                                            ("levels", ",".join(LAYERS[layer]["levels"]))])
        conn.commit()
    finally:
        conn.execute("DETACH DATABASE patch")
    return counts


def _layer_of(conn: sqlite3.Connection) -> str:
    """The layer a patch file holds (patches made before layers existed hold the local layer)."""
    have = {r[0] for r in conn.execute("SELECT name FROM patch.sqlite_master WHERE type = 'table'")}
    if "meta" in have:
        row = conn.execute("SELECT value FROM patch.meta WHERE key = 'layer'").fetchone()
        if row:
            if row[0] not in LAYERS:
                raise RuntimeError(f"unknown patch layer {row[0]!r}")
            return row[0]
    return "local"


def apply(db_path: Path | str, patch_path: Path | str) -> dict[str, int]:
    """Replace the atlas's rows for the patch's layer with the patch's. One transaction; raises (and changes nothing)
    on any error."""
    conn = connect(db_path)   # read-write; also brings the schema up to date
    conn.execute("ATTACH DATABASE ? AS patch", (str(patch_path),))
    counts = {}
    try:
        layer = _layer_of(conn)
        where, _in = tables(layer), ",".join(f"'{lvl}'" for lvl in LAYERS[layer]["levels"])
        have = {r[0] for r in conn.execute("SELECT name FROM patch.sqlite_master WHERE type = 'table'")}
        missing = set(where) - have
        if missing:
            raise RuntimeError(f"not a {layer}-layer patch (no {', '.join(sorted(missing))})")
        conn.execute("BEGIN IMMEDIATE")
        # The rows already here, listed once: each delete below then goes through an index (a subquery on
        # `level` inside an OR made SQLite scan the whole link table for every row).
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _old_local (id TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM _old_local")
        conn.execute(f"INSERT INTO _old_local SELECT id FROM main.geographies WHERE level IN ({_in})")
        # Children first: links, officials and shapes hang off the district rows.
        for table, col in (("geo_links", "from_id"), ("geo_links", "to_id"), ("officials", "geo_id"), ("boundaries", "id")):
            conn.execute(f"DELETE FROM main.{table} WHERE {col} IN (SELECT id FROM _old_local)")
        conn.execute(f"DELETE FROM main.gov_links WHERE {where['gov_links']}")
        conn.execute("DELETE FROM main.geographies WHERE id IN (SELECT id FROM _old_local)")
        for table in TABLE_ORDER:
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
    """Apply every pending patch (`atlas.patch.db`, `atlas.patch.<layer>.db`) that sits beside the atlas, then move
    each aside. Never raises: a bad patch is logged, renamed to `atlas.patch[.<layer>].failed.db`, and the server starts
    on the atlas as it was. Returns the counts of the last patch applied (None when there was none)."""
    last = None
    for layer in LAYERS:
        patch = Path(db_path).parent / patch_name(layer)
        if not patch.is_file():
            continue
        stem = patch.name[: -len(".db")]
        t = time.perf_counter()
        try:
            counts = apply(db_path, patch)
        except Exception as e:
            print(f"{layer} patch NOT applied: {type(e).__name__}: {e}", flush=True)
            try:
                patch.replace(patch.with_name(f"{stem}.failed.db"))
            except OSError:
                pass
            continue
        patch.replace(patch.with_name(f"{stem}.applied.db"))
        print(f"{layer} patch applied in {time.perf_counter() - t:.1f}s: "
              + ", ".join(f"{n:,} {t_}" for t_, n in counts.items()), flush=True)
        last = counts
    return last


if __name__ == "__main__":
    if len(sys.argv) in (3, 4) and sys.argv[1] == "export":
        layer = sys.argv[3] if len(sys.argv) == 4 else "local"
        if layer not in LAYERS:
            sys.exit(f"unknown layer {layer!r}; use one of {', '.join(LAYERS)}")
        c = export(connect(), sys.argv[2], layer)
        print(f"wrote {sys.argv[2]} ({Path(sys.argv[2]).stat().st_size / 1e6:.1f} MB): "
              + ", ".join(f"{n:,} {t}" for t, n in c.items()))
    elif len(sys.argv) == 3 and sys.argv[1] == "apply":
        print(apply(DB_PATH, sys.argv[2]))
    else:
        sys.exit("usage: python -m election_atlas.ingest.patch export <out.db> [local|census] | apply <patch.db>")
