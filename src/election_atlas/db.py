"""SQLite access shared by the ingesters and the MCP server."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = Path(os.environ.get("ATLAS_DB", ROOT / "data" / "atlas.db"))

# States whose towns, townships and boroughs are the local government (Census "strong MCD" states): an address
# outside every Census place is still inside a municipality there, e.g. West Orange township, NJ. State FIPS codes.
MUNICIPAL_TOWNSHIP_STATES = frozenset({"09", "23", "25", "26", "27", "33", "34", "36", "42", "44", "50", "55"})


def now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def connect(path: Path | str | None = None, *, readonly: bool = False) -> sqlite3.Connection:
    path = Path(path or DB_PATH)
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.executescript(resources.files("election_atlas").joinpath("schema.sql").read_text())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def rebuild_fts(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO geographies_fts(geographies_fts) VALUES ('rebuild')")
    conn.commit()
