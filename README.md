# Boundary Atlas

(Formerly Election Atlas; the Python package keeps that name.)

[![Boundary Atlas MCP connector](https://glama.ai/mcp/connectors/io.github.TaltonFiggins/boundary-atlas/badges/score.svg)](https://glama.ai/mcp/connectors/io.github.TaltonFiggins/boundary-atlas)
[![TaltonFiggins/boundary-atlas MCP server](https://glama.ai/mcp/servers/TaltonFiggins/boundary-atlas/badges/score.svg)](https://glama.ai/mcp/servers/TaltonFiggins/boundary-atlas)

US and Canadian boundaries and lookups, served over MCP so Claude, ChatGPT, Cursor, Codex and other agents can use
them: cities and towns, ZIP codes, counties, towns and townships, congressional and state legislative districts
(the 2026 maps), voting precincts, and Canadian provinces, ridings and polling divisions. Agents find what contains
any address or point, cross between units with population shares (ZIP to city, county or district), and get
GeoJSON boundaries. Uses range from routing leads and joining ZIP-level data to finding who represents an address
and mapping election results. Every record carries its source, licence, vintage and `updated_at`. Every
refresh is logged, so you always know how current each layer is.

**Free to use, no key:** add `https://boundarymcp.com/mcp` to your agent (see [Client setup](#client-setup)), try the map at
[https://boundarymcp.com/demo](https://boundarymcp.com/demo), or point an agent at [`/llms.txt`](https://boundarymcp.com/llms.txt).

## What's in it (built 2026-11-04)

| Country | Level | Rows | Source / vintage |
|---|---|---:|---|
| US | state (+DC, PR) | 52 | Census FIPS; 2025 population estimates |
| US | county | 3,222 | Census Gazetteer 2025; 2025 population estimates |
| US | county_subdivision (towns, townships) | 36,297 | Census Gazetteer 2025 |
| US | congressional_district (120th, elected 2026-11-03) | 437 | Census Gazetteer list; population, area and point recomputed from the 120th Congress block file |
| US | state_senate_district / state_house_district | 1,958 / 4,873 | Census Gazetteer list; recomputed from the 2026 legislative block files |
| US | precinct | 182,792 | **Current** official precincts for 92% of the population: statewide files in 34 states + DC, plus county-, town- and municipio-level files assembled for the other 15 states, NJ and PR (2022–2026 vintages; see `vintage`). Counties with no usable file keep their 2020 Census VTDs. 2020 population from blocks |
| US | council_district (city council districts and wards) | 5,376 in 1,045 cities and towns | Each city's own GIS layer (or an official county, regional or state layer), researched Nov 2026: the 600 largest cities and, below that, cities with a published ward layer and a confirmed by-district election, plus official many-city layers: Arkansas municipal wards, Wisconsin aldermanic districts, South Carolina municipal council districts, New Hampshire city wards, wards carried on the state precinct files of Minnesota, Michigan, Rhode Island, North Dakota and Vermont (cities whose charter elects the council by ward), Massachusetts wards (cities confirmed to elect by ward), and county or regional layers for San Diego, Maricopa, Cook (IL), Hamilton (IN) and Johnson (KS) counties and the Houston area; towns, townships and boroughs with wards (Trumbull CT; ten in Montgomery County PA from the county's voting-district layer) where the council is confirmed as elected by ward |
| US | county_district (county supervisor, commissioner, council districts) | 6,499 in 846 counties | Each county's own GIS layer, researched Nov 2026: the 200 largest counties; plus statewide sources for Michigan (with commissioners), Wisconsin, Minnesota, Tennessee (Census county subdivisions, checked against three counties' own maps), Virginia (Department of Elections files), Arkansas (quorum court districts), South Carolina, Oklahoma, Iowa (counties that elect supervisors by district), Indiana (county councils) and Delaware, and the Deep East Texas counties |
| US | vtd_2020 | 141,029 | 2020 Census VTDs wherever current precincts replaced them, kept for historical joins |
| US | place (cities, towns, Census-designated places) | ~32,000 | TIGER/Line 2025 PLACE; 2020 population and population-weighted links to counties, districts and ZIP codes from 2020 blocks |
| US | zcta (ZIP Code Tabulation Areas) | 33,774 | TIGER/Line 2020 ZCTA5 shapes; population-weighted links to precincts, counties, towns and districts from the 2020 ZCTA-to-block relationship file. ZCTAs **approximate** USPS ZIP Codes (no PO-box-only or single-building ZIPs; fixed for the decade) |
| US | precinct/county/town ↔ district links | see `coverage_summary` | 2020 blocks × Census 120th Congress and 2026 legislative block equivalency files, weighted by population. Each block's town is the current (2025) county subdivision containing its 2020 internal point, so towns recoded since 2020 (Methuen and Watertown MA, Mount Lebanon PA) and the census county divisions of non-MCD states are linked too |
| US + CA | boundaries (polygons) | every level | TIGER/Line 2025 (states, counties, towns) and 2026 (120th Congress, 2026 legislative plans), 2020 Census VTDs, current precinct files; Elections Canada (ridings, polling divisions), Statistics Canada 2021 (census divisions and subdivisions; provinces built from them), provincial agencies. Water trimmed for display with the Census 1:500k state outlines |
| CA | province / territory | 13 | SGC 2021; 2021 Census population |
| CA | census_division / census_subdivision | 293 / 5,161 | Statistics Canada 98-10-0002-01 (2021) |
| CA | federal_electoral_district | 343 | Elections Canada, 2023 Representation Order |
| CA | polling_division | 71,217 | Elections Canada, 45th GE (2025) |
| CA | provincial_electoral_district | 762 | Provincial elections agencies / open-data portals, every province and territory except Nunavut |
| CA | provincial_polling_division | 31,111 | 10 provinces/territories (not ON or AB, whose terms bar commercial use; NU publishes none) |

Statewide precinct and provincial sources are listed in [`ingest/precinct_sources.json`](src/election_atlas/ingest/precinct_sources.json); the 437 county, town and municipio sources are in [`ingest/county_precinct_sources.json`](src/election_atlas/ingest/county_precinct_sources.json).
- Each source was found by one research agent and re-checked by an independent second agent, with the URL, fields, feature count and licence each confirmed.
- Current precinct polygons are joined to the 2020 blocks by each block's internal point.
- Precincts too small to contain any block's internal point take the districts of the nearest block, and those links are marked `approximate`.
- A county (or, in CT and ME, a town) switches to current precincts only when its sources together place at least 90% of its 2020 population; any block left in a gap goes to the nearest precinct, so each state's precinct populations add up exactly to its 2020 total.
- Per-county precinct counts were audited against official counts (state precinct lists, results reporting units). 69 disagreements were diagnosed and fixed by re-keying, merging split parts or dropping outdated layers; the remaining differences are explained in each source's notes.

**Known gaps:**
- **Counties still on 2020 Census VTDs** (no official current machine-readable file, a licence that bars commercial use, or an outdated layer), by state share of population on current precincts: AL 71%, AZ 93%, CO 82%, CT 29% (25 of 169 towns), FL 85%, IL 85%, MO 51%, MS 56%, NE 85%, NJ 45%, OH 78%, OR 90%, PA 71%, SD 42%, WY 67%; ME and PR 100%. The largest gaps are Duval FL and Bergen/Essex NJ (no machine-readable file), and Monmouth/Somerset NJ, Bucks/Chester/Lancaster/Berks PA and El Paso CO (licences bar commercial use). Public-records requests are the way to fill them. A county (or CT/ME town) only switches to current precincts when at least 95% of its population falls strictly inside the source's polygons (where a 2020 VTD fallback exists), so partial layers (St. Clair and Vermilion IL without their separate city boards, Pickaway OH without its city layer) stay on 2020 VTDs.
- **Connecticut:** 2020 Census VTDs used the old counties abolished in 2022; they are attached to the planning region holding most of their population.
- **Oregon:** the Census published no 2020 VTDs for Oregon, so its 11 counties without a current file (10% of the population) have no precinct rows at all; counties and districts still cover them.
- **Commercial terms are "unclear"** (public record with no stated licence) for many state and provincial sources. `data_freshness` shows each source's licence. Confirm before selling.
- **Boundaries are display- and lookup-grade, not survey-grade:** simplified to about 10 m and snapped to a 1 m grid. Each source layer is cleaned and simplified as one coverage, so neighbouring shapes share identical edges. Current precincts from different county sources, and their neighbouring 2020 VTDs, can leave thin seams where the source files disagree.
- **District maps:** districts are the maps in force on Nov 3, 2026, including the 2025–26 redraws (congressional: AL, CA, FL, LA, NC, OH, TN, TX, UT; legislative: MI, MN, MS). Missouri is on its 2022 map: the 2025 map (HB 1) was used in the Aug 4 primary, but the courts kept the 2022 lines for Nov 3 (US Supreme Court order 26A388) and voters rejected HB 1 that day. Census's TIGER/Line 2026 Missouri shapes draw HB 1, so the atlas uses the 119th Congress shapes (the 2022 map) for Missouri. Several maps are still in court; add any newer plan to `ingest/redistricting.py`.

## MCP tools

| Tool | What it does |
|---|---|
| `search_geographies` | Full-text name search, filterable by country, level and state/province |
| `get_geography` | One record, with its parent chain, child counts, source/licence, and `links` (official website for cities, towns, counties; Wikidata and the .gov registry, CC0) |
| `list_children` | Walk down the hierarchy (state → counties, county → precincts, riding → polling divisions) |
| `related_geographies` | Which congressional and legislative districts a precinct, county or town falls in (with population share), or every precinct in a district. For a ZIP (`us:zcta:07102`): its precincts, counties, towns and districts with each one's share of the ZIP's population |
| `list_geographies` | Every unit at one level, optionally within a state or province |
| `get_boundaries` | GeoJSON polygons for one geography or everything at a level inside it (every precinct in a county, every county in a state, every precinct in a district), at high/medium/low detail, optionally water-trimmed and tagged with each feature's districts. Large sets come back as a download link (hosted) or a file (local) |
| `find_officials` | Members of Congress, state legislators and mayors for a district, state, city, county, ZIP or point (party, phone, website; shares for split areas; sources: congress-legislators, Open States and Wikidata, all public domain) |
| `lookup_address` | A US street address to its city, county, ZIP, districts and precinct (Census Geocoder, then `locate_point`); optionally its officials |
| `locate_point` | Point-in-polygon: the precinct, county, town, districts, riding and polling division containing a lat/lon |
| `nearest_geographies` | Nearest internal point to a lat/lon (approximate; prefer `locate_point`) |
| `data_freshness` | Per-source fetched/checked times, vintage, licence, refresh interval, overdue flag, refresh log. A page of sources at a time, or one source in full by id |
| `coverage_summary` | Row counts and vintages by level |
| `send_feedback` | Send a note to the people who run the server: what was missing, wrong or confusing. The only tool that stores anything |

## Run it

```bash
uv sync
uv run python -m election_atlas.ingest all      # ~2 GB of downloads, cached in data/cache
uv run boundary-atlas                           # stdio, no key: for local use (election-atlas also works)
uv run boundary-atlas --http --port 8000        # hosted mode: /mcp open to all, rate-limited per IP
```

Run the ingest again at any time. Each source is hashed, `refresh_log` records `ok` / `unchanged` / `error`, and a
row's `updated_at` only moves when its content changes. Schedule it weekly. Each source's own
`refresh_interval_days` drives the `overdue` flag in `data_freshness`.

ZIP codes (`ingest zcta`) run after `links`, because they reuse its block-to-precinct assignments. Re-ingesting a
state's precincts drops that state's ZIP-to-precinct links (precinct ids change), so run `ingest zcta` again after
`ingest precincts`. It downloads the 530 MB TIGER ZCTA shapefile and the 1 GB ZCTA-to-block relationship file once.

Cities and towns (`ingest places`) run after `zcta`: TIGER/Line 2025 PLACE files (about 6 MB per state), with
population and links from 2020 blocks by internal point. Chicago and Beverly Hills come out at exactly their 2020
Census counts.

City council districts and wards, and county board (supervisor, commissioner, council) districts, come from each
government's own GIS layer (`ingest local`, after `places` and `zcta`). There is no national file, so coverage is
entry by entry in `src/election_atlas/ingest/local_district_sources.json`, largest cities and counties first:
- an entry records the layer, the district and member fields, the publisher, licence and vintage, the official
  roster page, and the members read on the `reviewed` date;
- a layer goes in only if the city or county (or an official regional GIS) publishes it, it downloads without a
  login, and it has as many districts as the body has district seats;
- bodies elected at large are recorded with `at_large_only` and get no districts; doubtful layers carry a `hold`
  with the reason and are not loaded;
- levels are `council_district` (parent: the city) and `county_district` (parent: the county); each district gets
  its 2020 population, ZIP links by population share, and `officials` rows for its sitting member(s).

Members change after every election. Re-check `members` and `reviewed` before a reload; `--names "San Francisco"`
or `--states CA` limits a run, and `--new` loads only the governments not loaded from their source yet (after a
research wave). An entry with `"multi": true` is one official layer for many governments (the Arkansas GIS Office's
municipal wards, Michigan's county commissioner districts, Wisconsin's wards with their aldermanic districts): it is
split by city or county on load. A government with a single "district" in such a layer is left out as an at-large
body, and `derive` splits a column that holds both the city and the district (`Lenexa Ward 3`).

The local layer ships as a patch, not a full database upload (it is a few MB against 1.7 GB):

```bash
uv run python -m election_atlas.ingest local                                  # into the local atlas
uv run python -m election_atlas.ingest.patch export data/atlas.patch.db
railway volume files --volume atlas-volume upload data/atlas.patch.db /atlas.patch.db
railway redeploy --yes                                                        # the server applies it at startup
```

At startup the server replaces every `council_district` / `county_district` row (shapes, officials, ZIP links,
sources) with the patch's in one transaction, rebuilds the search index and renames the file to
`atlas.patch.applied.db`. A patch that doesn't fit (a district whose city isn't in the hosted atlas) is refused
whole and renamed `atlas.patch.failed.db`; the log line says which.

## Public demo (`/demo`)

![The demo for ZIP 07102 (Newark): the ZCTA outline, its 14 precincts and the district lines around it](docs/demo/demo-07102.jpg)

The HTTP server also serves a public demo page at `/demo`. A visitor types a ZIP code or a street address, or
clicks the map, and sees:
- the ZIP (ZCTA) outline and the precincts inside it, with names, codes and each precinct's share of the ZIP;
- its city council and county board districts (where on file), county, and congressional, state senate and state
  house districts, with population shares and who holds each seat. One level colours the map at a time: each
  district's part of the ZIP in its own colour, labelled with its name and member;
- for an address or a clicked spot, cards for the exact answer: its districts, who represents it, and the city's
  and county's websites;
- a "What your agent sees" tab listing the MCP tool calls behind the map (`locate_point`, `related_geographies`,
  `get_boundaries`), with trimmed JSON;
- install snippets for Claude Code, Cursor, Codex, the Claude app and ChatGPT (no key), and a Support button when
  `DONATE_URL` is set.

The map uses [MapLibre GL JS](https://maplibre.org) 4.7.1 from unpkg and the free, no-key
[OpenFreeMap](https://openfreemap.org) basemap. Addresses are geocoded server-side by the free
[U.S. Census Geocoder](https://geocoding.geo.census.gov). The page says plainly that ZCTAs approximate USPS ZIP Codes.

```bash
ATLAS_URL_SECRET=dev PUBLIC_URL=http://127.0.0.1:8000 uv run election-atlas --http
open http://127.0.0.1:8000/demo?zip=07102
```

The page calls one keyless endpoint, `GET /demo/api/lookup?zip=07102` (or `lat=…&lon=…`; optional
`detail=medium|low`). Addresses are sent as `POST {"address": "…"}` so they stay out of URLs and request logs
(`address=…` in a GET still works for links). The address forms on the home page and `/lookup` open this page. It backs the page only, so it stays narrow (agents should use `/mcp`, which does everything):
- one ZIP per request, and one request in flight per visitor;
- per-IP limits of `DEMO_PER_HOUR` (default 40) and `DEMO_PER_DAY` (default 150), answered with 429 and `Retry-After`;
- detail `medium` or `low` only;
- county and district layers are each district's part of the ZIP, plus its border in a window around the ZIP;
- no download links, no paging, and no `children_level` except the precincts inside the one ZIP (never a whole
  state or country);
- no generic tool endpoint: that's `/mcp`.

Limits are kept in memory per process (the least recently seen visitors are forgotten past 200,000, and at most 8
lookups are pending across all visitors). A lookup that times out keeps its visitor's slot until its work actually
finishes. Behind a proxy or CDN, set `DEMO_TRUST_PROXY` so the limit counts the visitor rather than the proxy:
- `DEMO_TRUST_PROXY=<header>`, naming the one header your edge sets and overwrites: `fly-client-ip` on Fly.io,
  `cf-connecting-ip` behind Cloudflare, `x-real-ip` behind an nginx that sets it;
- `DEMO_TRUST_PROXY=1`: the last `X-Forwarded-For` entry, the one your proxy appended (earlier entries come from the
  visitor and are ignored).

`DEMO_TRUST_CLOUDFLARE=1` adds one step for a host that sits behind Cloudflare and still answers directly: when the
address found by the rule above is one of Cloudflare's, the visitor is the one `CF-Connecting-IP` names.

Leave it unset when visitors connect directly, or they could pick their own rate-limit bucket. The server also runs
uvicorn with `proxy_headers=False`, so no other layer rewrites the client address. Run tests with `uv run pytest`.

## JSON API (`/v1/address`, `/v1/point`)

For code that wants one HTTP call instead of MCP ([`api.py`](src/election_atlas/api.py)). No key, no sign-up.

```bash
curl -s https://boundarymcp.com/v1/address -H 'content-type: application/json' \
  -d '{"address": "233 S Wacker Dr, Chicago, IL 60606", "officials": true}'
curl -s 'https://boundarymcp.com/v1/point?lat=41.8786&lon=-87.6362&officials=1'
```

- **`/v1/address`**: a US street address in, every district that contains it out. POST a JSON object, or GET with
  `?address=` for a test in a browser or with curl.
- **`/v1/point`**: the same answer for `lat` and `lon` (US and Canada).
- **`officials=1`** adds the people who hold the seats (US only). **`levels`** (comma separated) narrows the districts.
- Both call the functions behind the `lookup_address`, `locate_point` and `find_officials` tools and rearrange the
  answer; nothing is computed twice.

The answer:
- `districts`: one entry per containing area, with the atlas `id`, `level`, `name`, `full_name`, `code`, `region`,
  `vintage`, `source_id`, and `ocd_id` where one can be given exactly;
- `not_found`, `no_data`, `not_on_file`: levels with no answer (`not_on_file`: no council or board map for this city
  or county);
- with `officials=1`: `officials` (`name`, `office`, `party` where held, `district_id`, `ocd_id`, `phone`, `links`,
  `source_id`, `reviewed`), `vacant_districts`, `no_member_on_record`;
- `sources` (name, publisher, licence, attribution, vintage, `fetched_at`) and `notes`.

Errors are JSON with an `error` sentence: 400 (bad input), 404 (the Census Geocoder found no match), 429 (limit, with
`Retry-After`), 502 (the geocoder didn't answer). Every answer carries `Access-Control-Allow-Origin: *`.

**Open Civic Data ids.** The atlas stores none, so `ocd_id` is made by the published naming rule and was checked
against the published list ([opencivicdata/ocd-division-ids](https://github.com/opencivicdata/ocd-division-ids),
`identifiers/country-us.csv`):
- always: states, DC, Puerto Rico and congressional districts;
- state legislative districts, except Massachusetts and Vermont (named districts the list doesn't fully hold);
- counties, Louisiana parishes and Puerto Rico municipios; not Alaska's boroughs, Connecticut's planning regions or
  independent cities;
- incorporated places that the list holds for the same Census GEOID; not Census-designated places;
- city council and county board districts only where the districts on file are exactly the set the list publishes
  for that city or county; left out everywhere else;
- never: towns and townships, ZIP codes, precincts.

[`ocd_ids.json`](src/election_atlas/ocd_ids.json) holds the exceptions and the matched cities and counties. After a
rebuild of the atlas or a new wave of local districts, regenerate and re-check it:

```bash
uv run python scripts/build_ocd_tables.py --csv data/cache/ocd-division-ids-us.csv          # rewrite and check
uv run python scripts/build_ocd_tables.py --csv data/cache/ocd-division-ids-us.csv --check  # check only
```

**Limits and privacy.** Per IP address, the same numbers as the lookup page's `/api/address`: `LOOKUP_PER_MINUTE`
(10), `LOOKUP_PER_DAY` (300), 2 at once, with the client address read by the `DEMO_TRUST_PROXY` rule. The address,
the coordinates, the query string and the caller's IP are not stored or logged: the analytics count each call per
day (`api_v1_address`, `api_v1_point`), and uvicorn's access-log line for these paths is cut down to method, path and
status. A GET still puts the address in a URL that a proxy in front of the server can record, so the docs tell people
to POST real addresses.

Docs for people: `/guides/address-to-districts-and-officials-json-api` and, for those replacing Google's
`representativeInfoByAddress`, `/guides/google-civic-representatives-api-replacement`.

### Matching a list (`/v1/batch`, `/v1/batch.csv`, `/match`, `match_addresses`)

The same lookup for a whole list ([`bulk.py`](src/election_atlas/bulk.py)): an association's members, a supporter
file, a CRM export.

```bash
# JSON rows in, one answer per row out
curl -s https://boundarymcp.com/v1/batch -H 'content-type: application/json' \
  -d '{"officials": true, "rows": [{"id": "m-1", "address": "233 S Wacker Dr, Chicago, IL 60606"},
                                   {"id": "m-2", "lat": 30.276442, "lon": -97.739754}]}'
# a CSV file in, the same file out with columns added
curl -s 'https://boundarymcp.com/v1/batch.csv?address=Address&officials=1' \
  -H 'content-type: text/csv' --data-binary @members.csv -o members-matched.csv
```

- **`POST /v1/batch`**: a JSON list of rows, or `{"rows": [...], "levels": [...], "officials": true}`. A row is an
  address on one line, `{"address": ...}`, `{"street", "city", "state", "zip"}` or `{"lat", "lon"}`, with an optional
  `id` that is echoed back. The answer is `results` (one entry per row, in order: `index`, `id`, `status`, then what
  `/v1/address` returns), then `summary`, `sources` and `notes`. `status` is `matched`, `no_match`, `bad_input` or
  `error` (the geocoder didn't answer; send the row again). The answer is streamed, so `summary` comes last.
- **`POST /v1/batch.csv`**: the CSV file as the request body. `address=` names the one address column, or `street=`,
  `city=`, `state=` and `zip=` name the parts, each by its header or its number counting from 1; columns called
  Address, City, State and ZIP are found without being named. The file comes back with `match_status`, `match_note`,
  `matched_address`, `lat`, `lon` and, per level, `<level>_name` and `<level>_id` (with `officials=1` also
  `<level>_official` and `<level>_office`). The caller's own columns come back as sent.
- **`/match`**: a page that does the CSV call with a file picker and shows the counts.
- **`match_addresses`**: the MCP tool, up to 50 rows a call, the same answer per row.

**Geocoding.** Fewer than `BATCH_GEOCODER_MIN` (200) addresses go to the Census single-address geocoder one after
another (about 0.2 s each; 25 rows took 5 s end to end when measured). Longer lists go to the Census batch geocoder
in files of `BATCH_GEOCODER_CHUNK` (500); if a file fails its rows fall back to single calls. Never more than
`BATCH_AT_ONCE` (2) requests to the Census Bureau are in flight from batch work, across all callers. Set
`BATCH_GEOCODER_MIN` above `BATCH_MAX_ROWS` to never use the batch geocoder.

**Limits**, each an environment variable, per IP address and apart from the single-lookup limits:

| Variable | Default | What it limits |
| --- | --- | --- |
| `BATCH_MAX_ROWS` | 1,000 | rows in one request |
| `BATCH_MAX_BYTES` | 2,000,000 | size of one request body |
| `BATCH_ROWS_PER_DAY` | 5,000 | rows in any 24 hours (the tool draws on the same allowance; unanswered rows are given back) |
| `BATCH_PER_MINUTE` | 6 | requests a minute |
| `BATCH_PER_DAY` | 200 | requests a day; one at a time per IP address |
| `BATCH_AT_ONCE` | 2 | batches running at once across all callers (a third gets 503) |
| `BATCH_MAX_SECONDS` | 900 | the longest one batch may run before it is cut off |

Past a per-IP limit the answer is 429 with a JSON `error` that names the limit and points to `/local-officials-data`.

**Privacy.** A list is read into memory, answered as a stream and dropped: nothing from it is written to disk,
logged, cached or counted. Only each row's address fields go to the Census geocoder; ids and other columns never
leave. The CSV travels as the raw request body (a multipart form would be spooled to a temporary file). The
access-log line for these paths keeps method, path and status; the analytics record only that a batch ran and its
row count (`batch`, `batch_rows` in `/stats.json`). `/match` sends no analytics event of its own.

**CSV safety.** The size cap is checked before the body is read and while it arrives. Any encoding is read (UTF-8,
else Windows-1252, else Latin-1). Ragged rows are padded to one width. Cells this server adds that begin with `=`,
`+`, `-` or `@` get a leading apostrophe (plain numbers are left alone); the caller's own cells are returned as sent.

Docs for people: `/guides/match-address-list-to-districts-and-officials`.

## Access and limits

`/mcp` is open: no key, no sign-up. Limits are per IP address, kept in memory per process:
- `MCP_PER_MINUTE` (default 60) and `MCP_PER_DAY` (default 3,000) requests, and 4 in flight at once, answered with
  429 and `Retry-After`;
- large `get_boundaries` results come back as a signed download link that works for an hour; anonymous downloads are
  limited to `DOWNLOADS_PER_MINUTE` (6) and `DOWNLOADS_PER_DAY` (100). Links carry a keyed hash of the caller's
  address, never the address itself.

The client address comes from the same `DEMO_TRUST_PROXY` rule as the demo.

**Being found by people and agents** ([`site.py`](src/election_atlas/site.py)):
- `/`: a plain-HTML home page (what's in it with live counts, how to connect each client, example prompts, the tools,
  an FAQ), with JSON-LD (`WebSite`, `SoftwareApplication`, `Dataset`, `FAQPage`) and Open Graph tags.
- `/llms.txt`: the short index for agents ([llmstxt.org](https://llmstxt.org) format).
- `/llms-full.txt`: the full agent guide, with the usage guide, every tool and its parameters, coverage, limits and
  attribution. The usage guide lives in [`agent_guide.md`](src/election_atlas/agent_guide.md); the Claude Code plugin's
  skill carries the same text (a test keeps them in sync).
- Fact pages ([`pages.py`](src/election_atlas/pages.py)), one per ZIP (`/zip/60611`), state (`/state/nj`, index at
  `/states`) and congressional district (`/congressional-district/nj-10`, at-large `ak-al`). Each leads with a
  plain-sentence answer ("ZIP code 60611 is in Illinois's 7th congressional district (54% of residents) and…"),
  with tables, links, the matching MCP call, and JSON-LD (`Place`, `BreadcrumbList`, `FAQPage`).
- `/robots.txt` welcomes AI crawlers by name and keeps them off the APIs. `/sitemap.xml` is an index of
  `/sitemap-pages.xml` (site, states, districts) and `/sitemap-zips.xml` (every ZIP page).
- `/indexnow.txt` serves `INDEXNOW_KEY` so new pages can be pushed to Bing and other IndexNow engines.
  `GOOGLE_SITE_VERIFICATION` and `BING_SITE_VERIFICATION` (the token only) add search-console ownership tags.

Tool text on these pages comes from the tools' own descriptions and the counts from the database, so they can't drift. Set `DONATE_URL` (a
Stripe pay-what-you-want Payment Link, Ko-fi, GitHub Sponsors…) to show a Support button on the demo and a Support
line in `/llms.txt` and in 429 responses.

**Feedback pop-up.** Every page carries a Feedback button that opens a short box (a message, an optional email
address). Once per browser, a few seconds after a lookup finishes, a small question asks "Did you find what you
needed?"; Yes and No are counted, and No opens the box. Messages are stored in the analytics database and listed on
`/stats`, with the Yes and No counts. The code is [`feedback.py`](src/election_atlas/feedback.py); the limits are
`FEEDBACK_PER_MINUTE` (5) and `FEEDBACK_PER_DAY` (20) per address. People who use the server through an agent never
see a page, so the `send_feedback` tool stores a note in the same place, marked as sent through an agent.

**Paid keys (dormant).** [`billing.py`](src/election_atlas/billing.py) and the Stripe webhook at `/stripe/webhook` are
still there in case paid access comes back:
- a valid `Authorization: Bearer ea_live_...` key skips the limits;
- an invalid key is refused (401) rather than silently falling back to the anonymous limits;
- `uv run python -m election_atlas.billing issue|list|revoke` manages keys by hand.

To sell keys again, see the webhook events in `billing.py` (`checkout.session.completed`, `invoice.paid`,
`customer.subscription.deleted`) and the key reveal page at `/welcome?session_id=…`.

## Hosting

The hosted server is at https://boundarymcp.com (demo: `/demo`, MCP: `/mcp`). To run your own, build
[`deploy/Dockerfile`](deploy/Dockerfile) and mount a volume for the database (`ATLAS_DB`, `/data/atlas.db` in the
image). Variables:
- `PORT=8080`
- `PUBLIC_URL`
- `ATLAS_URL_SECRET` (`openssl rand -hex 32`, the same on every instance)
- `CANONICAL_HOST` (optional): pages redirect to this host, while `/mcp`, downloads and APIs keep answering on any
  host
- `OWN_HOSTS` (optional): other addresses of this site, comma separated, such as the host's default address. The
  visit counts treat links from them as moves inside the site, not as referrals
- `DONATE_URL` (optional): the Support button's link
- `DEMO_TRUST_PROXY`: the header your edge sets with the visitor's address (see the demo section above)

To ship a rebuilt database, take a consistent copy with SQLite's backup API while no ingest is running (`refresh_log`
has no `running` rows), swap it in on the volume and restart, then check `/healthz`. Before the database goes up,
check that `api_keys` holds only the keys you mean to ship.

## Analytics (`/stats`)

First-party and privacy-preserving ([`analytics.py`](src/election_atlas/analytics.py)): daily counts in their own SQLite
file (`ANALYTICS_DB`, default next to the atlas, so database swaps don't reset it). No IP addresses, street addresses,
full URLs, query strings or cookies are stored; unique visitors and agents are counted with a hash under a random salt
that lives only in memory and changes daily.
- **Site:** page views by page type, where visitors came from (AI assistants such as ChatGPT, Perplexity, Claude,
  Copilot and Gemini by name, including ChatGPT's `utm_source`; search engines; social; other hosts), errors.
- **Crawlers:** GPTBot, OAI-SearchBot, ClaudeBot, PerplexityBot, Googlebot, Bingbot and others, and which pages they read.
- **MCP:** requests by method, tool calls by tool and client, clients that connect, rate-limited requests.

`/stats` (and `/stats.json`) is behind HTTP Basic auth: user `stats`, password `STATS_KEY`. Without `STATS_KEY` it 404s.

## MCP Registry

[`server.json`](server.json) lists the hosted server in the official [MCP Registry](https://registry.modelcontextprotocol.io)
as `io.github.TaltonFiggins/boundary-atlas` (directories such as PulseMCP read from it). The earlier
`io.github.TaltonFiggins/election-atlas` entry is marked deprecated. To publish a new version, bump
`version` and run:

```bash
mcp-publisher login github
mcp-publisher publish
```

## Client setup

No key needed. The MCP endpoint is `https://boundarymcp.com/mcp`.
- **Claude Code:** `claude mcp add --transport http boundary-atlas https://boundarymcp.com/mcp`
  - Or install the plugin, which adds a skill on using the tools well:
    `/plugin marketplace add TaltonFiggins/boundary-atlas`, then `/plugin install boundary-atlas@boundary-atlas`.
- **Cursor:** [plugins/cursor/mcp.json](plugins/cursor/mcp.json) into `~/.cursor/mcp.json`.
- **Codex:** [plugins/codex/config.toml](plugins/codex/config.toml) appended to `~/.codex/config.toml`.
- **Claude app (claude.ai or desktop):** Settings → Connectors → Add custom connector, with the URL above.
- **ChatGPT (on the web):** Plugins → the plus button → Add custom MCP server, with the URL above as the Server URL and No authentication.

## Licence

The code is under the [MIT licence](LICENSE). The boundary data keeps each source's own terms: `data_freshness` and
`get_geography` return the source and licence for every record.

## Attribution

- Source: U.S. Census Bureau.
- Contains information licensed under the Open Government Licence – Canada.
- Adapted from Statistics Canada, Population and dwelling counts (table 98-10-0002-01), 2021. This does not constitute an endorsement by Statistics Canada of this product.
