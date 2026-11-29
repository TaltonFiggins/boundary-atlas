"""District plans adopted after the Census Bureau's latest block equivalency files.

The base assignments come from Census BEFs (120th Congress, released Oct 2026; 2026 legislative, Aug 2026),
which already include the 2025-26 mid-decade redraws. Use this list only for a plan adopted AFTER those files
(e.g. a court-ordered remedy before the next Congress), from the state's own block assignment file.

Each entry overrides the Census assignment for one state + chamber, gets its own row in `sources` (so data_freshness shows it), and becomes the source_id of the
links it produces. Add a plan here when a state adopts one; remove or replace it when a court or referendum
changes what is in force.
"""

from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass

from .common import Source, fetch


@dataclass(frozen=True)
class Plan:
    usps: str
    level: str                 # congressional_district | state_senate_district | state_house_district
    plan: str                  # official plan name / number
    adopted: str               # ISO date
    first_election: str        # e.g. '2026 primary'
    status: str                # legal status as of the last review
    url: str
    publisher: str
    block_col: str
    district_col: str
    member: str | None = None  # file inside a zip, if zipped
    delimiter: str = ","
    reviewed: str = "2026-11-04"
    license: str = "Public record (state legislative/government data)"
    notes: str | None = None

    @property
    def source_id(self) -> str:
        return f"us-plan-{self.usps.lower()}-{self.level.replace('_', '-')}-{self.plan.lower().replace(' ', '-')}"

    def source(self) -> Source:
        return Source(
            self.source_id, f"{self.usps} {self.level.replace('_', ' ')} plan {self.plan}", self.publisher,
            self.url, self.license, f"{self.plan} (adopted {self.adopted}; first used {self.first_election})", 30,
            notes=f"Status as of {self.reviewed}: {self.status}" + (f" {self.notes}" if self.notes else ""))


PLANS: list[Plan] = []


def load(plan: Plan) -> tuple[dict[str, str], bytes]:
    """Return {block GEOID (15 digits): district code (zero-padded)} for a plan, plus the raw bytes for hashing."""
    raw = fetch(plan.url, cache_name=f"plan_{plan.source_id}{'.zip' if plan.member else '.txt'}", max_age_days=30)
    if raw is None:
        raise RuntimeError(f"{plan.source_id}: {plan.url} returned 404")
    if plan.member is not None:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            name = next(n for n in z.namelist() if n == plan.member or n.endswith("/" + plan.member))
            text = z.read(name).decode("utf-8-sig", "replace")
    else:
        text = raw.decode("utf-8-sig", "replace")
    width = 2 if plan.level == "congressional_district" else 3
    out: dict[str, str] = {}
    reader = csv.DictReader(io.StringIO(text), delimiter=plan.delimiter)
    norm = {k.strip().lower(): k for k in reader.fieldnames or []}
    bcol, dcol = norm[plan.block_col.lower()], norm[plan.district_col.lower()]
    for r in reader:
        block = r[bcol].strip().zfill(15)
        dist = r[dcol].strip()
        if not dist or not block.isdigit():
            continue
        out[block] = dist.zfill(width) if dist.isdigit() else dist
    return out, raw
