-- Election Atlas schema. One row per geography in `geographies`, one row per upstream
-- dataset in `sources`, one row per refresh attempt in `refresh_log`.

PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS sources (
    id                     TEXT PRIMARY KEY,         -- e.g. 'us-census-gazetteer-2025-counties'
    name                   TEXT NOT NULL,
    publisher              TEXT NOT NULL,
    url                    TEXT NOT NULL,
    license                TEXT NOT NULL,
    license_url            TEXT,
    attribution            TEXT,                     -- text we must show downstream, if any
    vintage                TEXT NOT NULL,            -- what the data describes, e.g. '2020', '2025-01-01', '45th GE 2025'
    refresh_interval_days  INTEGER NOT NULL,         -- how often we intend to re-check it
    fetched_at             TEXT,                     -- last time we actually downloaded it (UTC ISO)
    checked_at             TEXT,                     -- last time we confirmed it was current
    content_sha256         TEXT,                     -- hash of the raw download, to detect upstream changes
    row_count              INTEGER,
    notes                  TEXT
);

CREATE TABLE IF NOT EXISTS refresh_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id     TEXT NOT NULL REFERENCES sources(id),
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,                     -- 'ok' | 'unchanged' | 'error'
    rows_upserted INTEGER,
    message       TEXT
);

-- Levels (country-specific but sharing one table):
--   country, state, province,
--   county (US), census_division (CA),
--   county_subdivision (US towns/townships), census_subdivision (CA municipalities),
--   congressional_district, state_senate_district, state_house_district (US),
--   federal_electoral_district, provincial_electoral_district (CA),
--   precinct (US 2020 Census VTDs), polling_division (CA)
CREATE TABLE IF NOT EXISTS geographies (
    id             TEXT PRIMARY KEY,                 -- '<cc>:<level>:<code>', e.g. 'us:county:34013'
    country        TEXT NOT NULL,                    -- 'US' | 'CA'
    level          TEXT NOT NULL,
    code           TEXT NOT NULL,                    -- native code (FIPS GEOID, FED number, SGC code...)
    name           TEXT NOT NULL,
    full_name      TEXT,                             -- e.g. 'Essex County, New Jersey'
    parent_id      TEXT REFERENCES geographies(id),  -- containment parent (precinct->county, district->state)
    region         TEXT,                             -- USPS state / province abbreviation
    land_sqmi      REAL,
    lat            REAL,                             -- internal point (not a polygon centroid)
    lon            REAL,
    population     INTEGER,
    vintage        TEXT,
    source_id      TEXT NOT NULL REFERENCES sources(id),
    updated_at     TEXT NOT NULL,                    -- last time this row's content changed
    extra          TEXT                              -- JSON for source-specific attributes
);
CREATE INDEX IF NOT EXISTS ix_geo_level   ON geographies(country, level, region);
CREATE INDEX IF NOT EXISTS ix_geo_parent  ON geographies(parent_id);
CREATE INDEX IF NOT EXISTS ix_geo_latlon  ON geographies(level, lat, lon);

-- Many-to-many relationships that aren't strict containment
-- (precinct -> congressional district, county -> district overlap, etc.)
CREATE TABLE IF NOT EXISTS geo_links (
    from_id    TEXT NOT NULL REFERENCES geographies(id),
    to_id      TEXT NOT NULL REFERENCES geographies(id),
    relation   TEXT NOT NULL,                        -- 'within' | 'overlaps' | 'approximate'
    weight     REAL,                                 -- share of from_id (pop or area) inside to_id
    source_id  TEXT NOT NULL REFERENCES sources(id),
    PRIMARY KEY (from_id, to_id, relation)
);
CREATE INDEX IF NOT EXISTS ix_links_to ON geo_links(to_id);

-- Polygon boundaries for map display and point lookups (see boundaries.py). One row per geography that has a
-- shape. geom is zlib-compressed GeoJSON geometry in EPSG:4326 (RFC 7946 winding), cleaned and simplified as a
-- coverage (~10 m) and snapped to a 1e-5 degree grid. Rows follow their geography through renames
-- (precinct -> vtd_2020) and deletes. Shapes crossing the antimeridian get a second bbox (minx2..maxy2).
CREATE TABLE IF NOT EXISTS boundaries (
    id          TEXT PRIMARY KEY REFERENCES geographies(id) ON DELETE CASCADE ON UPDATE CASCADE,
    geom        BLOB NOT NULL,
    minx        REAL NOT NULL,
    miny        REAL NOT NULL,
    maxx        REAL NOT NULL,
    maxy        REAL NOT NULL,
    minx2       REAL,
    miny2       REAL,
    maxx2       REAL,
    maxy2       REAL,
    vertices    INTEGER NOT NULL,
    source_id   TEXT NOT NULL REFERENCES sources(id),
    updated_at  TEXT NOT NULL
);
-- R-tree id = boundaries.rowid * 2 (main bbox) or * 2 + 1 (second bbox across the antimeridian).
CREATE VIRTUAL TABLE IF NOT EXISTS boundaries_rtree USING rtree(rid, minx, maxx, miny, maxy);
DROP TRIGGER IF EXISTS boundaries_ai;
DROP TRIGGER IF EXISTS boundaries_au;
DROP TRIGGER IF EXISTS boundaries_ad;
CREATE TRIGGER boundaries_ai AFTER INSERT ON boundaries BEGIN
    INSERT OR REPLACE INTO boundaries_rtree VALUES (new.rowid * 2, new.minx, new.maxx, new.miny, new.maxy);
    INSERT OR REPLACE INTO boundaries_rtree SELECT new.rowid * 2 + 1, new.minx2, new.maxx2, new.miny2, new.maxy2
        WHERE new.minx2 IS NOT NULL;
END;
CREATE TRIGGER boundaries_au AFTER UPDATE ON boundaries BEGIN
    DELETE FROM boundaries_rtree WHERE rid IN (old.rowid * 2, old.rowid * 2 + 1);
    INSERT OR REPLACE INTO boundaries_rtree VALUES (new.rowid * 2, new.minx, new.maxx, new.miny, new.maxy);
    INSERT OR REPLACE INTO boundaries_rtree SELECT new.rowid * 2 + 1, new.minx2, new.maxx2, new.miny2, new.maxy2
        WHERE new.minx2 IS NOT NULL;
END;
CREATE TRIGGER boundaries_ad AFTER DELETE ON boundaries BEGIN
    DELETE FROM boundaries_rtree WHERE rid IN (old.rowid * 2, old.rowid * 2 + 1);
END;

-- Land outlines (shoreline-clipped) per state/province, used to trim water from shapes at display time.
CREATE TABLE IF NOT EXISTS land_masks (
    region      TEXT PRIMARY KEY,                  -- state/province geography id, e.g. 'us:state:26'
    geom        BLOB NOT NULL,
    source_id   TEXT NOT NULL REFERENCES sources(id),
    updated_at  TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS geographies_fts USING fts5(
    name, full_name, region, content='geographies', content_rowid='rowid',
    tokenize = 'unicode61 remove_diacritics 2'
);

-- People who hold an office for a geography: members of Congress (by congressional district, senators by state),
-- later state legislators. Keyed by the geography they represent; `note` carries caveats such as a member elected
-- under a previous map.
CREATE TABLE IF NOT EXISTS officials (
    id           TEXT PRIMARY KEY,                  -- 'us:official:bioguide:D000096'
    geo_id       TEXT NOT NULL REFERENCES geographies(id) ON DELETE CASCADE ON UPDATE CASCADE,
    office       TEXT NOT NULL,                     -- 'U.S. Representative', 'U.S. Senator', ...
    name         TEXT NOT NULL,
    party        TEXT,
    phone        TEXT,
    website      TEXT,
    contact_form TEXT,
    address      TEXT,
    term_start   TEXT,
    term_end     TEXT,
    note         TEXT,
    ids          TEXT,                              -- JSON: bioguide, govtrack, wikipedia...
    source_id    TEXT NOT NULL REFERENCES sources(id),
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_officials_geo ON officials(geo_id);

-- Links about a place's government: official website (kind 'website'), later municipal code, clerk, permits...
CREATE TABLE IF NOT EXISTS gov_links (
    geo_id      TEXT NOT NULL REFERENCES geographies(id) ON DELETE CASCADE ON UPDATE CASCADE,
    kind        TEXT NOT NULL,                      -- 'website' | 'municipal_code' | ...
    url         TEXT NOT NULL,
    label       TEXT,
    source_id   TEXT NOT NULL REFERENCES sources(id),
    checked_at  TEXT,
    status      INTEGER,                            -- HTTP status at the last check
    PRIMARY KEY (geo_id, kind, url)
);
CREATE INDEX IF NOT EXISTS ix_gov_links_geo ON gov_links(geo_id);

-- Paid access. Keys are stored hashed; the raw key is shown to the buyer once.
CREATE TABLE IF NOT EXISTS api_keys (
    key_hash            TEXT PRIMARY KEY,            -- sha256 hex of the raw key
    key_prefix          TEXT NOT NULL,               -- first chars, for support lookups
    email               TEXT,
    plan                TEXT NOT NULL DEFAULT 'annual',
    status              TEXT NOT NULL DEFAULT 'active',  -- 'active' | 'revoked'
    created_at          TEXT NOT NULL,
    expires_at          TEXT,                        -- NULL = no expiry (internal keys)
    stripe_customer_id  TEXT,
    stripe_subscription_id TEXT,
    checkout_session_id TEXT UNIQUE,
    raw_key_pending     TEXT,                        -- held only until the buyer's welcome page reveals it
    last_used_at        TEXT,
    request_count       INTEGER NOT NULL DEFAULT 0
);
