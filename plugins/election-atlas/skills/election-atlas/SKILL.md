---
name: boundary-atlas
description: Look up US and Canadian boundaries through the Boundary Atlas MCP server - cities and towns, ZIP codes, counties, congressional and state legislative districts, city council and county board districts, voting precincts, Canadian ridings and polling divisions - e.g. to find what city, county and district an address is in, split ZIP-level data across counties or districts, list the ZIP codes in a city, draw GeoJSON maps, or map election results to precincts.
---

# Using Boundary Atlas

1. Find IDs with `search_geographies` ('Austin, TX', 'Cook County', '78701', 'TX-21'; filter by `country`, `level`,
   `region`; the most populous match comes first). IDs are `<cc>:<level>:<code>`:
   `us:place:1714000` (Chicago), `us:county:34013`, `us:zcta:07102`, `us:congressional_district:3410`,
   `us:precinct:34013030504`, `ca:federal_electoral_district:35110`. Cities and towns are level `place`: incorporated
   places plus Census-designated places (named unincorporated communities; `extra.incorporated` is false).
2. Walk down with `list_children` (state → counties/districts, county → precincts/towns, riding → polling divisions),
   or across with `list_geographies` (all districts of one kind in a state/province).
3. Cross between units with `related_geographies`: a precinct's, town's, city's or county's congressional and
   legislative districts (a city also lists its counties); every precinct in a district (`level='precinct'`); the ZIP
   codes in a city, county or district (`level='zcta'`). `weight` is the population share; 'overlaps' means split.
4. Check a precinct's `vintage` and `source_id` before relying on it. Current official precincts (2022–2026) cover
   about 92% of the US population: statewide files in 34 states + DC, county/town files elsewhere. Counties without
   one keep 2020 Census VTDs (`data_freshness` lists every source and licence). Replaced 2020 VTDs remain as level
   `vtd_2020`. Oregon counties without a current file have no precinct rows. Canada has federal polling divisions
   (2025), provincial ridings and, for most provinces, provincial polling divisions.
5. To find what contains a US street address, call `lookup_address` (Census Geocoder, then point-in-polygon;
   `include_officials=true` adds who represents it). With coordinates, or in Canada, call `locate_point` (results flagged
   `approximate` were snapped to the nearest shape within ~1 km). `nearest_geographies` is only a nearest-centroid
   approximation. For a ZIP code, use `us:zcta:<zip>` (2020 Census ZIP Code Tabulation Areas): `related_geographies`
   gives its cities, counties, towns, precincts and districts with each one's share of the ZIP's population (use the
   shares to split ZIP-level data across counties or cities), and `get_boundaries`
   with `children_level='precinct'` draws its precincts. Tell users ZCTAs only approximate USPS ZIP Codes
   (PO-box-only ZIPs have none).
6. Who represents a place: `find_officials(id=...)` (a district, state, city, county or ZIP) or
   `find_officials(lat=..., lon=...)` for an exact point. Members of the U.S. House and Senate serving now, with party,
   phone, website and contact form; for areas split across districts each representative has a `share`. Representatives
   in states that redrew for 2026 carry a `note` (elected under the previous map). State legislators come from Open
   States (pass state_legislators=False to skip them). Mayors (local=True) come from Open States or Wikidata; a
   Wikidata mayor's `note` says to confirm on the city's website. For the largest cities and counties the answer also
   has the city council member and the county supervisor or commissioner for that spot: their districts are levels
   `council_district` (city council district or ward, e.g. `us:council_district:0667000-3`) and `county_district`
   (county board district), taken from an official GIS layer (the government's own, or its state's), with the member's name
   where the roster is on file. A point returns its
   district at each level, or lists the level under `not_on_file` when that city or county has no map here yet or
   elects at large; `list_children` on the city or county lists them all, and `find_officials` on it names the whole
   body. Seats change after elections, so pass on the `note` to confirm on the linked council website. For a city's
   or county's official website and, where known, its council's page, read the `links` in get_geography.
7. For maps, call `get_boundaries` with `children_level` (every `place` in a state, every `precinct` in a county) and
   `include_districts=true` if the dashboard joins results by district. Big sets come back as a `download_url`
   (hosted: `curl -o` it into the project within the hour) or a `file` (local: copy it in). Features carry `id`,
   `code`, `name`, `vintage` and `source_id`; join results on `code` within the county, and check `source_id` to tell
   current precincts from 2020 Census VTDs. Use detail `low` for a whole state, `medium` for a county.
8. Keep the `source` attribution from `get_geography` in anything you publish (Census: "Source: U.S. Census Bureau";
   Elections Canada: OGL-Canada notice; Statistics Canada: the "Adapted from Statistics Canada…" line).

When matching an election-night results feed (e.g. Clarity ENR precinct names) to precinct IDs, list the county's
precincts once and match names locally; precinct names in results feeds rarely match Census names exactly.

If the server could not give what the user needed (a missing city, a wrong boundary or official), or the user asks
you to pass something on, call `send_feedback` with a short note. A person reads it. Leave out personal details
such as names and street addresses unless the user wants them sent.

The hosted server is free and needs no key. It is rate-limited per IP address (60 requests a minute, 3,000 a day,
4 at once); on a 429, wait for the `Retry-After` seconds. Batch where you can: one `get_boundaries` call with
`children_level` beats hundreds of single-shape calls.

## More levels and more about a place

School districts: `school_district_unified` (one district, all grades), or `school_district_elementary` plus
`school_district_secondary` (dual systems). A point has one unified or one of each. Ids use the 7-digit Census GEOID,
which equals the NCES id (fictitious Census districts have none; `extra.fictitious`). `metro_area`: metro or micro
area (`extra.kind`); `related_geographies(metro, level='county')` lists its counties. `tribal_area`: Census names and
codes; `extra.legal_or_statistical` tells reservations from statistical areas. These are boundaries for tabulation,
not an authority on tribal jurisdiction. School board members are not on file.

`demographic_profile` (when listed): every figure has a `basis`. `published` is the Census Bureau's ACS estimate;
`estimated` is Boundary Atlas's estimate from block groups (council, county board and redrawn districts);
`counted_2020` is a 2020 Census count on current lines. Quote the basis and year. Never call a 2020 count current
population or an estimate a count. Read `estimate_method.checked` before leaning on small differences. Precincts and
the smallest local districts return counts only: use `instead` or `try`.

`election_results` (when listed) gives 2024 presidential votes, margin, lean and swing. In 22 states (AK, CA, DC, DE,
GA, HI, ID, KY, MA, MD, MN, MT, NC, NH, NM, NV, OK, RI, SC, TX, VA, WV) it also covers precincts and the 2026
congressional and state legislative districts. Those figures are computed from precinct returns, not official
results; always quote `matched_vote_share`, `allocated_vote_share` and `max_unplaced_vote_share` with them, and pass
on any `caution`. A district with no figure was withheld because it could not be computed well enough; the `note`
says why. `turnout_rate` is 2024 presidential votes divided by citizen voting-age population; `turnout_basis` says
whether that population is published or estimated on the 2026 lines. Precincts have no rate.

Until January 3, 2027, officials include members-elect (`status` 'member-elect', `takes_office`) and, for districts
redrawn for 2026, the previous-map member only where they can be tied to the district (`status` 'previous map').
Winners are from Wikipedia's 2026 results pages until official lists are loaded: say so when it matters. Council and
county board members with `may_have_changed: true` were on file before the November 3, 2026 results took effect.

`federal_spending(id)`: federal money in a US state, county or congressional district (USAspending.gov, fiscal years
2025 and 2026): obligations in dollars by award type, top agencies, and dollars per resident (computed here).
Recipient names are not included. Districts in states redrawn for 2026 (and Georgia and New York) return no figures and say
why; Connecticut's planning regions have none. District figures are by the district recorded when each award was
made, and awards spanning districts sit in none, so a district's total is lower than its share of the state's.

`find_officials` and `lookup_address` take `detail=true`: each member of Congress and state legislator then carries
offices with phone numbers, committees, term end, social links and campaign-finance totals (totals only, from the
FEC), with the date each was fetched. Leave it off unless the user asks for contact details or committees.

`match_addresses`: up to 50 rows (an address, or lat and lon, with an optional `id` echoed back) to the same answer
as `lookup_address`, one status per row. Pass `levels` to keep the answer small. Longer lists: `POST /v1/batch`
(JSON) or `/v1/batch.csv`, 1,000 rows a request; the list is held in memory while it is matched and then dropped.

## JSON API (plain HTTP, no MCP)

Code that wants one HTTP call instead of MCP tools can use the hosted server's keyless JSON API:

- `POST /v1/address` with `{"address": "233 S Wacker Dr, Chicago, IL", "officials": true}`, or
  `GET /v1/address?address=...&officials=1`: a US street address to every district that contains it and, when asked,
  the elected officials who hold those seats.
- `POST /v1/point` or `GET /v1/point?lat=41.8786&lon=-87.6362&officials=1`: the same answer for coordinates (US and
  Canada; officials are US only).

The answer is the same data `lookup_address`, `locate_point` and `find_officials` give: `districts` (each with the
atlas `id`, `level`, `name`, and an Open Civic Data `ocd_id` where one can be given exactly), `officials` (name,
office, party, links, source and review date), `sources` with their attribution, and `notes`. City council and county
board districts come only for the cities and counties on file; elsewhere those levels are listed under `not_on_file`.
Limits are per IP address (10 calls a minute, 300 a day, 2 at once); a 429 carries `Retry-After`. Send real addresses
with POST so they stay out of URLs. Fields, status codes and coverage: `/guides/address-to-districts-and-officials-json-api`.
Moving off Google's `representativeInfoByAddress`: `/guides/google-civic-representatives-api-replacement`.
