"""Build or refresh the atlas: `uv run python -m election_atlas.ingest [us|ca|all] [--states NJ,DE]`."""

import argparse

from election_atlas.db import connect, rebuild_fts


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("what", choices=["us", "precincts", "links", "zcta", "places", "local", "officials", "websites", "ca", "provincial", "shapes", "demographics", "block-profiles", "all"], nargs="?", default="all")
    p.add_argument("--states", help="Comma-separated USPS codes to limit US precinct ingest (for testing)")
    p.add_argument("--new", action="store_true", help="`local` only: load just the governments not loaded from their source yet")
    p.add_argument("--names", help="Comma-separated city/county names to limit `local` (as written in the registry)")
    a = p.parse_args()
    if a.what == "demographics":   # builds its own file (atlas.profiles.db) and only reads the atlas; not part of `all`
        from . import demographics
        print("US demographic profiles (ACS 5-year, CVAP):")
        demographics.run(a.states.upper().split(",") if a.states else None)
        return
    if a.what == "block-profiles":   # adds its tables to atlas.profiles.db and only reads the atlas; not part of `all`
        from . import block_profiles
        print("US block profiles (2020 Census counts and block-group estimates on current lines):")
        block_profiles.run(a.states.upper().split(",") if a.states else None)
        return
    conn = connect()
    if a.what in ("us", "all"):
        from . import us
        print("US:")
        us.run_all(conn, a.states.upper().split(",") if a.states else None)
    if a.what == "all":
        from . import shapes
        print("US boundaries (needed before county-assembled precincts are clipped to their counties):")
        shapes.run_all(conn, a.states.upper().split(",") if a.states else None, part="us")
    if a.what in ("precincts", "all"):
        from . import precincts_current
        print("US current precincts:")
        precincts_current.run_all(conn, a.states.upper().split(",") if a.states else None)
        from . import precincts_county
        print("US precincts assembled from county sources:")
        precincts_county.run_all(conn, a.states.upper().split(",") if a.states else None)
    if a.what in ("links", "all"):
        from . import crosswalk
        print("US district links:")
        crosswalk.run_all(conn, a.states.upper().split(",") if a.states else None)
    if a.what in ("zcta", "all"):
        from . import zcta
        print("US ZIP Code Tabulation Areas:")
        zcta.run(conn, a.states.upper().split(",") if a.states else None)
    if a.what in ("places", "all"):
        from . import places
        print("US cities and towns (Census places):")
        places.run(conn, a.states.upper().split(",") if a.states else None)
    if a.what in ("local", "all"):
        from . import local_districts
        print("City council and county board districts:")
        local_districts.run(conn, a.states.upper().split(",") if a.states else None,
                            [n.strip() for n in a.names.split(",")] if a.names else None, new=a.new)
    if a.what in ("officials", "all"):
        from . import officials
        print("Elected officials:")
        officials.run(conn)
        officials.run_state(conn)
        officials.run_local(conn)
    if a.what in ("websites", "all"):
        from . import websites
        print("Official websites:")
        websites.run(conn)
    if a.what in ("ca", "all"):
        from . import canada
        print("Canada:")
        canada.run_all(conn)
    if a.what in ("ca", "provincial", "all"):
        from . import canada
        print("Canada provincial:")
        canada.provincial(conn, a.states.upper().split(",") if a.states else None)
    if a.what in ("shapes", "all"):
        from . import shapes
        print("Boundaries:")
        shapes.run_all(conn, a.states.upper().split(",") if a.states else None, part="ca" if a.what == "all" else None)
    rebuild_fts(conn)
    for row in conn.execute("SELECT country, level, COUNT(*) n FROM geographies GROUP BY 1, 2 ORDER BY 1, 2"):
        print(f"  {row['country']} {row['level']:<30} {row['n']:>8,}")
    for row in conn.execute("SELECT relation, COUNT(*) n FROM geo_links GROUP BY 1"):
        print(f"  links {row['relation']:<25} {row['n']:>8,}")


if __name__ == "__main__":
    main()
