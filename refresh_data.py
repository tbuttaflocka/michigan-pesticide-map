#!/usr/bin/env python3
r"""
Unified data-refresh harness for the Michigan Pesticide Heat Map.
=================================================================

Re-pulls every live data source and updates the SQLite database *safely*: each
source is refreshed independently (one failing source never blocks the others),
into a private staging database that is validated before it is allowed to
replace the live tables. If a source goes down or changes its format, the app
keeps the data it already had — it is never left empty or half-written.

WHAT IT DOES, PER SOURCE
------------------------
  1. Build a throwaway staging SQLite file and seed it with the `counties`
     table (the only table every loader reads).
  2. Run the source's existing loader(s) from app/data_loader.py against the
     staging database (mutable sources are force re-downloaded; immutable
     archival caches such as finalized USGS EPest files are reused).
  3. Validate the staged result: expected tables/columns present, primary table
     non-empty, and total row count not collapsed vs. the current live data
     (guards against a source that started returning an empty/broken payload).
  4. Only if validation passes: atomically swap the staged tables into the live
     database inside a single transaction (ATTACH + DELETE + INSERT..SELECT).
  5. Record provenance/freshness into the `data_sources` table (last success,
     coverage window, refresh status, expected refresh interval).

After any successful swap the derived analysis table
(`correlation_analysis`) is rebuilt from the live database so the per-county
pesticide aggregates stay consistent with the refreshed inputs.

USAGE
-----
    python refresh_data.py                      # refresh all sources
    python refresh_data.py --source water_quality   # refresh just one
    python refresh_data.py --list               # show sources + last status
    python refresh_data.py --help

Every run is appended to  refresh.log  with timestamps and per-source results.
The script is idempotent — running it twice does not duplicate data.

SCHEDULING (Windows Task Scheduler)
-----------------------------------
See the "Keeping the data fresh" section of README.md. Recommended cadence:
  * Annual   (Jan): usgs_epest, nass_crop, wind
  * Quarterly:      water_quality, superfund, sdwis
  * Twice a year:   sab (EPA publishes no schedule)
  * Quarterly:      sdwa_ref (EPA's code descriptions, from the ECHO SDWA download)
Example (monthly all-sources check; per-source guards skip anything unchanged):

    schtasks /create /tn "PesticideMap Refresh" /sc MONTHLY /d 1 /st 03:00 ^
      /tr "\"C:\path\to\.venv\Scripts\python.exe\" \"C:\path\to\refresh_data.py\""
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app import data_loader as dl          # noqa: E402
from app import chemical_reference as chem_ref  # noqa: E402
from app import database                    # noqa: E402
from app.config import DB_PATH, DATA_DIR    # noqa: E402

STAGING_DIR = DATA_DIR / "staging"
LOG_PATH = BASE_DIR / "refresh.log"


# --------------------------------------------------------------------------- #
# Logging — everything goes to stdout AND to refresh.log                        #
# --------------------------------------------------------------------------- #

class RunLogger:
    def __init__(self, path: Path):
        self.path = path
        self._fh = path.open("a", encoding="utf-8")
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8")   # avoid cp1252 mojibake
            except Exception:
                pass

    def line(self, msg: str, level: str = "info") -> None:
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        sym = {"info": "[*]", "ok": "[OK]", "warn": "[!]",
               "err": "[X]", "hdr": "==="}.get(level, "[*]")
        text = f"{ts} {sym} {msg}"
        print(text, flush=True)
        self._fh.write(text + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# Coverage helpers — compute the data window from the LIVE db after a swap      #
# --------------------------------------------------------------------------- #

def year_range(table: str, col: str = "year") -> Callable[[sqlite3.Connection], tuple]:
    def fn(conn):
        row = conn.execute(
            f"SELECT MIN({col}), MAX({col}) FROM {table} "
            f"WHERE {col} IS NOT NULL"
        ).fetchone()
        if not row or row[0] is None:
            return (None, None)
        return (str(int(row[0])), str(int(row[1])))
    return fn


def year4_range(table: str, col: str) -> Callable[[sqlite3.Connection], tuple]:
    """Coverage from a text date column, using the leading 4-digit year."""
    def fn(conn):
        row = conn.execute(
            f"SELECT MIN(substr({col},1,4)), MAX(substr({col},1,4)) FROM {table} "
            f"WHERE {col} GLOB '[12][0-9][0-9][0-9]*'"
        ).fetchone()
        if not row or not row[0]:
            return (None, None)
        return (row[0], row[1])
    return fn


def mmddyyyy_year_range(table: str, col: str) -> Callable[[sqlite3.Connection], tuple]:
    """Coverage from an EPA-style MM/DD/YYYY text date column (the year is the
    trailing 4 digits, unlike year4_range which reads a leading year)."""
    def fn(conn):
        row = conn.execute(
            f"SELECT MIN(substr({col},7,4)), MAX(substr({col},7,4)) FROM {table} "
            f"WHERE {col} GLOB '[01][0-9]/[0-3][0-9]/[12][0-9][0-9][0-9]'"
        ).fetchone()
        if not row or not row[0]:
            return (None, None)
        return (row[0], row[1])
    return fn


def label_range(table: str, col: str) -> Callable[[sqlite3.Connection], tuple]:
    """Coverage from a stored 'YYYY-YYYY' label (wind years, cancer data_years)."""
    def fn(conn):
        row = conn.execute(
            f"SELECT {col} FROM {table} WHERE {col} IS NOT NULL AND {col} != '' LIMIT 1"
        ).fetchone()
        if not row or not row[0]:
            return (None, None)
        parts = str(row[0]).replace("–", "-").split("-")
        start = parts[0].strip()
        end = parts[-1].strip()
        return (start or None, end or None)
    return fn


# --------------------------------------------------------------------------- #
# Source registry                                                              #
# --------------------------------------------------------------------------- #

@dataclass
class Source:
    id: str                          # module id used with --source
    label: str                       # human-readable name
    loaders: list                    # loader callables f(conn) run in order
    targets: list                    # live tables this source owns (parent->child)
    primary_target: str              # table that must be non-empty to be valid
    primary_source_id: str           # data_sources.source_id to carry freshness
    interval_months: int             # expected refresh cadence (staleness)
    coverage: Callable               # f(live_conn) -> (start, end)
    min_abs: int = 1                 # absolute floor on primary_target rows
    floor_frac: float = 0.5          # staged rows must be >= this * live rows
    allow_skip: bool = True          # a loader that self-reports 'skipped' is OK
    seed_extra: tuple = ()           # live tables (besides counties) to copy into
                                     #   staging first — needed by incremental
                                     #   loaders that append onto existing data
    require_primary_ok: bool = False # fail the refresh if the loader records the
                                     #   primary source as not 'ok' (for seeded
                                     #   sources where old rows would mask a
                                     #   failed fetch and fool the row-count guard)


SOURCES: list[Source] = [
    Source(
        id="usgs_epest", label="USGS NAWQA EPest — agricultural pesticide use",
        loaders=[dl.load_usgs_pesticide_use],
        targets=["pesticide_use", "pesticide_categories"],
        primary_target="pesticide_use", primary_source_id="usgs_epest",
        interval_months=12, min_abs=1000, floor_frac=0.8,
        coverage=year_range("pesticide_use"),
    ),
    Source(
        id="usgs_epest_crop",
        label="USGS — pesticide use by major crop group (state-level)",
        loaders=[dl.load_usgs_pesticide_use_by_crop],
        targets=["pesticide_use_by_crop"],
        primary_target="pesticide_use_by_crop", primary_source_id="usgs_epest_crop",
        # Same archival annual publication cadence as the county EPest data.
        interval_months=12, min_abs=1000, floor_frac=0.8,
        coverage=year_range("pesticide_use_by_crop"),
        # The correspondence report reads pesticide_use + crop_acreage to check
        # compound / crop-group overlap, so seed staging with them (read-only).
        seed_extra=("pesticide_use", "crop_acreage"),
    ),
    Source(
        id="nass_crop", label="USDA NASS — Michigan crop acreage",
        loaders=[dl.load_nass_crop_acreage],
        targets=["crop_acreage"],
        primary_target="crop_acreage", primary_source_id="nass_acreage",
        interval_months=12, min_abs=1, floor_frac=0.5,
        coverage=year_range("crop_acreage"),
    ),
    Source(
        id="water_quality", label="USGS/EPA Water Quality Portal — pesticide samples",
        loaders=[dl.load_water_quality],
        targets=["watersheds", "water_quality_sites", "water_quality_results"],
        primary_target="water_quality_results", primary_source_id="wqp",
        interval_months=3, min_abs=1, floor_frac=0.4,
        coverage=year4_range("water_quality_results", "sample_date"),
        # Incremental: seed staging with the existing WQP data so the loader
        # only appends the date-bounded delta. require_primary_ok makes a failed
        # WQP fetch a real failure (the seeded rows would otherwise pass the
        # collapse guard and look like a success).
        seed_extra=("water_quality_sites", "water_quality_results", "watersheds"),
        require_primary_ok=True,
    ),
    Source(
        id="superfund", label="EPA Superfund — NPL contamination sites",
        loaders=[dl.load_contamination_data],
        targets=["contamination_sites"],
        primary_target="contamination_sites", primary_source_id="epa_sems_npl",
        interval_months=3, min_abs=20, floor_frac=0.5,
        coverage=year4_range("contamination_sites", "npl_date"),
    ),
    Source(
        id="wind", label="Iowa Environmental Mesonet — ASOS growing-season wind",
        loaders=[dl.load_wind_data],
        targets=["wind_data"],
        primary_target="wind_data", primary_source_id="iem_asos_wind",
        interval_months=12, min_abs=1, floor_frac=0.5,
        coverage=label_range("wind_data", "years"),
    ),
    Source(
        id="tri", label="EPA Toxics Release Inventory — active industrial releases",
        loaders=[dl.load_tri_data],
        targets=["tri_facility", "tri_release"],
        primary_target="tri_release", primary_source_id="epa_tri",
        # TRI is published annually (finalized ~Oct for the prior year); a
        # quarterly check simply reuses cached finalized years and picks up the
        # newly-finalized year when it lands.
        interval_months=12, min_abs=500, floor_frac=0.5,
        coverage=year_range("tri_release", "year"),
    ),
    Source(
        id="landfills",
        label="Michigan EGLE — landfills & hazardous-waste facilities",
        loaders=[dl.load_landfills],
        targets=["landfill_sites"],
        primary_target="landfill_sites", primary_source_id="egle_landfills",
        # EGLE refreshes the open-data layers periodically; a quarterly check
        # keeps facility status/licensing current without heavy downloads.
        interval_months=3, min_abs=50, floor_frac=0.5,
        coverage=lambda conn: (None, None),
        # Seed staging with the TRI + contamination tables so the loader can
        # match each landfill to its TRI-release and Superfund records.
        seed_extra=("tri_facility", "tri_release", "contamination_sites"),
    ),
    Source(
        id="oil_gas",
        label="EGLE oil & gas wells + FracFocus HF chemical disclosures",
        # Two loaders in order: the EGLE well layer first, then FracFocus (which
        # joins to the just-loaded wells on api_num = APINumber in the same staging
        # DB). EGLE refreshes weekly; the FracFocus bulk refreshes 5 days/week but
        # Michigan is effectively static (no HVHF since 2016) so its ~419 MB zip is
        # cached and reused. A monthly check keeps the well layer current.
        loaders=[dl.load_oil_gas_wells, dl.load_fracfocus],
        targets=["oil_gas_wells", "fracfocus_disclosures", "fracfocus_ingredients"],
        primary_target="oil_gas_wells", primary_source_id="egle_oil_gas_wells",
        interval_months=1, min_abs=50000, floor_frac=0.5,
        coverage=year4_range("oil_gas_wells", "permit_date"),
    ),
    Source(
        id="power_plants",
        label="Power plants — EIA-860 inventory + EPA CAMD emissions",
        # EIA first (the plant inventory / primary target), then CAMD (emissions +
        # facility attributes), which joins to the just-loaded EIA plants on exact
        # ORIS. Both APIs are free-key; the annual CAMD pull is small. EIA-860M is
        # monthly, CAMD refreshes as programs report — a monthly check is plenty.
        loaders=[dl.load_power_plants, dl.load_power_plant_emissions],
        targets=["power_plants", "power_plant_emissions",
                 "power_plant_camd_facilities"],
        primary_target="power_plants", primary_source_id="eia_860",
        interval_months=1, min_abs=100, floor_frac=0.5,
        coverage=year_range("power_plant_emissions", "year"),
    ),
    Source(
        id="sdwis",
        label="EPA SDWIS — public water systems, violations & enforcement",
        loaders=[dl.load_sdwis],
        # parent -> child order (the swap deletes and refills in this order).
        targets=["sdwis_water_systems", "sdwis_geographic_areas",
                 "sdwis_violations", "sdwis_enforcement_actions",
                 "sdwis_violation_enforcement", "sdwis_ref_codes"],
        primary_target="sdwis_water_systems", primary_source_id="epa_sdwis",
        # SDWIS itself is refreshed quarterly; checking more often re-downloads
        # ~600k identical rows. Listed BEFORE echo so that a full run matches
        # ECHO's PWSIDs against the systems loaded in the same run.
        interval_months=3, min_abs=20000, floor_frac=0.8,
        # Violation compliance-period years. Bounded at 1974 (the year the Safe
        # Drinking Water Act passed) because the source carries at least one
        # impossible date (a 1904 compliance period).
        coverage=lambda conn: tuple(conn.execute(
            "SELECT MIN(substr(compl_per_begin_date,1,4)), "
            "       MAX(substr(compl_per_begin_date,1,4)) FROM sdwis_violations "
            "WHERE compl_per_begin_date >= '1974'").fetchone() or (None, None)),
        allow_skip=False,
    ),
    Source(
        id="sdwa_ref",
        label="EPA ECHO — SDWA reference code descriptions",
        loaders=[dl.load_sdwa_ref_codes_echo],
        targets=["sdwa_ref_codes_echo"],
        primary_target="sdwa_ref_codes_echo", primary_source_id="epa_sdwa_ref_codes",
        # Its own source so that a failed range request cannot block the SDWIS
        # refresh. Quarterly, like the SDWA data it describes.
        interval_months=3, min_abs=1500, floor_frac=0.8,
        coverage=lambda conn: (conn.execute(
            "SELECT MIN(source_file_date), MAX(source_file_date) "
            "FROM sdwa_ref_codes_echo").fetchone() or (None, None)),
        allow_skip=False,
    ),
    Source(
        id="sab",
        label="EPA — community water system service area boundaries",
        loaders=[dl.load_sab_service_areas],
        targets=["sab_service_areas"],
        primary_target="sab_service_areas", primary_source_id="epa_sab",
        # EPA publishes no update schedule (releases so far: Sep 2025, Nov 2025,
        # Mar 2026), so check twice a year. Listed AFTER sdwis: the loader takes
        # its tribal PWSID list and the counties each system serves from SDWIS.
        interval_months=6, min_abs=1000, floor_frac=0.8,
        # Not a time series: both ends are the EPA layer's last data edit date.
        coverage=lambda conn: (conn.execute(
            "SELECT MIN(source_edit_date), MAX(source_edit_date) "
            "FROM sab_service_areas").fetchone() or (None, None)),
        allow_skip=False,
        seed_extra=("sdwis_water_systems", "sdwis_geographic_areas"),
    ),
    Source(
        id="echo",
        label="EPA ECHO — enforcement & compliance (CAA/CWA/RCRA/SDWA)",
        loaders=[dl.load_echo],
        targets=["echo_facilities"],
        primary_target="echo_facilities", primary_source_id="epa_echo",
        # ECHO refreshes WEEKLY for most programs but SDWA only QUARTERLY, and the
        # warehouse lags the underlying source databases by up to three months. A
        # monthly check keeps compliance/enforcement current without missing the
        # SDWA quarter or chasing the sub-weekly churn. ~82k MI facilities.
        interval_months=1, min_abs=10000, floor_frac=0.5,
        coverage=mmddyyyy_year_range("echo_facilities", "date_last_inspection"),
        # Seed the join tables so the loader can ID-match ECHO's program-ID lists
        # to our TRI / Superfund / Part-111 landfill records at load time.
        # sdwis_water_systems is seeded for the exact SDWA_IDS -> pwsid match.
        seed_extra=("tri_facility", "contamination_sites", "landfill_sites",
                    "sdwis_water_systems"),
    ),
    Source(
        id="golf_courses",
        label="OpenStreetMap — Michigan golf courses (Overpass API)",
        loaders=[dl.load_golf_courses],
        targets=["golf_courses"],
        primary_target="golf_courses", primary_source_id="osm_golf",
        # Course LOCATIONS change rarely — an annual check is plenty. OSM/Overpass
        # can rate-limit or time out, so allow_skip stays on and the loader keeps
        # any previously loaded data if the fetch fails.
        interval_months=12, min_abs=100, floor_frac=0.6,
        coverage=lambda conn: (None, None),
        # Seed staging with the agricultural-use and water tables so the loader
        # can attach the (context-only) county ag-use rank and nearest turf-
        # compound water-detection cross-references.
        seed_extra=("pesticide_use", "water_quality_sites", "water_quality_results"),
    ),
    Source(
        id="pfas",
        label="Michigan MPART / EGLE — PFAS sites, sampling & treatment plants",
        loaders=[dl.load_pfas],
        targets=["pfas_features"],
        primary_target="pfas_features", primary_source_id="egle_mpart_pfas",
        # MPART feeds are live-updated as new contamination is found — a quarterly
        # check keeps the sites list and sampling results current.
        interval_months=3, min_abs=200, floor_frac=0.6,
        coverage=lambda conn: (None, None),
        # Seed the Superfund/TRI/landfill tables so Sites/AOIs can be cross-linked.
        seed_extra=("contamination_sites", "tri_facility", "tri_release",
                    "landfill_sites"),
    ),
    Source(
        id="ust",
        label="Michigan EGLE — Underground Storage Tanks (Part 211 / Part 213)",
        loaders=[dl.load_ust],
        targets=["ust_sites"],
        primary_target="ust_sites", primary_source_id="egle_ust",
        # EGLE's RRD open data is regularly updated as releases open/close.
        interval_months=3, min_abs=5000, floor_frac=0.7,
        coverage=lambda conn: (None, None),
        # Seed contamination sites so open releases can be cross-linked to Superfund.
        seed_extra=("contamination_sites",),
    ),
    Source(
        id="part201",
        label="Michigan EGLE — Part 201 contamination sites + land use restrictions",
        loaders=[dl.load_part201],
        targets=["part201_sites", "part201_restrictions"],
        primary_target="part201_sites", primary_source_id="egle_part201",
        # Same RRDOpenData service as the UST layer; EGLE updates it regularly.
        # Deliberately NO seed_extra: this source never joins to contamination/
        # ECHO/TRI/UST records (no shared identifier exists).
        interval_months=3, min_abs=10000, floor_frac=0.7,
        coverage=lambda conn: (None, None),
    ),
    Source(
        id="airtoxics",
        label="EPA AirToxScreen (2019) — census-tract cancer risk + noncancer hazard index",
        loaders=[dl.load_airtoxics],
        targets=["airtoxics_tracts", "airtoxics_stats"],
        primary_target="airtoxics_tracts", primary_source_id="epa_airtoxics",
        # EPA releases a new assessment only every year or two (irregular); an
        # annual check is enough to pick up a new one when it lands.
        interval_months=12, min_abs=200, floor_frac=0.6,
        # Assessment year shown in the Data Sources modal (methods differ across
        # years, so we pin to one assessment and never trend it). AirToxScreen
        # releases are NOT comparable across years.
        coverage=lambda conn: ("2019", "2019"),
    ),
    Source(
        id="aoc",
        label="EPA/EGLE Great Lakes Areas of Concern — boundaries + beneficial use impairments",
        loaders=[dl.load_aoc],
        targets=["aoc_areas", "aoc_bui"],
        primary_target="aoc_areas", primary_source_id="epa_aoc",
        # Frozen 2020 boundary snapshot + BUI status hand-transcribed from EPA AOC
        # pages. Not a live feed; a slow check is enough to notice a future change
        # (e.g. a new delisting). min_abs is small — there are only 14 AOCs.
        interval_months=12, min_abs=10, floor_frac=0.6,
        coverage=lambda conn: ("2020", "2020"),
    ),
    Source(
        id="places",
        label="US Census TIGER Gazetteer — places, townships & ZIP areas",
        loaders=[dl.load_places],
        targets=["places"],
        primary_target="places", primary_source_id="census_gazetteer",
        # The gazetteer changes only when the Census republishes it (annually);
        # the search index rarely needs updating. load_places rebuilds the table
        # wholesale from the county boundaries, so it only needs counties seeded.
        interval_months=12, min_abs=1000, floor_frac=0.8,
        coverage=lambda conn: (None, None),
    ),
    Source(
        id="chemicals", label="PubChem (NCBI) — chemical descriptions & properties",
        loaders=[chem_ref.load_chemical_reference,
                 chem_ref.load_fracfocus_chemicals],
        targets=["chemical_reference"],
        primary_target="chemical_reference", primary_source_id="pubchem_chem",
        interval_months=12, min_abs=50, floor_frac=0.8,
        coverage=lambda conn: (None, None),
        # Enrichment reads the chemical names from the pesticide/TRI/water tables
        # and appends only the newly-seen chemicals onto the existing cache
        # (incremental). load_fracfocus_chemicals then bridges FracFocus's
        # real-CAS ingredients onto the same cache by pubchem_cid. Parents are
        # seeded before children for FK integrity.
        seed_extra=("pesticide_use", "tri_facility", "tri_release",
                    "water_quality_sites", "water_quality_results",
                    "fracfocus_disclosures", "fracfocus_ingredients",
                    "chemical_reference"),
    ),
    Source(
        id="aqs",
        label="EPA AQS — ambient air monitoring (AirData annual summaries)",
        # Three loaders in order: the monitor inventory, the multi-year annual
        # summaries, then the derived county-coverage record (reads air_monitors +
        # the seeded counties). AirData refreshes twice a year, so a 6-month check.
        loaders=[dl.load_aqs_monitors, dl.load_aqs_annual, dl.load_aqs_coverage],
        targets=["air_monitors", "air_monitor_annual", "air_naaqs_current",
                 "air_county_coverage"],
        primary_target="air_monitor_annual", primary_source_id="epa_aqs",
        interval_months=6, min_abs=1000, floor_frac=0.5,
        coverage=year_range("air_monitor_annual", "year"),
    ),
]

SOURCES_BY_ID = {s.id: s for s in SOURCES}


# --------------------------------------------------------------------------- #
# Staging + validation + swap                                                  #
# --------------------------------------------------------------------------- #

def _table_count(conn: sqlite3.Connection, table: str) -> int:
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except sqlite3.Error:
        return 0


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


@dataclass
class Result:
    source_id: str
    status: str                       # success | failed | partial | skipped
    rows: int = 0
    message: str = ""
    coverage: tuple = (None, None)


def _build_staging(src: Source, live_path: Path, log: RunLogger) -> Path:
    """Create a fresh staging DB seeded with counties (every loader's only
    prerequisite) plus any `seed_extra` tables an incremental loader appends
    onto. `seed_extra` is copied in declared order so parent tables land before
    their FK children."""
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    staging_path = STAGING_DIR / f"{src.id}.staging.sqlite"
    if staging_path.exists():
        staging_path.unlink()

    stg = database.connect(staging_path)
    try:
        database.init_schema(stg)
        stg.execute("ATTACH DATABASE ? AS live", (str(live_path),))
        for table in ("counties", *src.seed_extra):
            n = stg.execute(f"SELECT COUNT(*) FROM live.{table}").fetchone()[0]
            stg.execute(f"INSERT INTO {table} SELECT * FROM live.{table}")
            if table != "counties":
                log.line(f"  seeded {n:,} rows into staging.{table}")
        stg.commit()                 # release the txn before DETACH
        stg.execute("DETACH DATABASE live")
    finally:
        stg.close()
    return staging_path


def _validate(src: Source, stg: sqlite3.Connection,
              live: sqlite3.Connection, log: RunLogger) -> tuple[bool, str]:
    """Row-count / column sanity vs. the current live data. Returns (ok, msg)."""
    # Expected columns present on every target (guards a schema drift that would
    # make the INSERT..SELECT swap misalign).
    for t in src.targets:
        scols, lcols = _columns(stg, t), _columns(live, t)
        if scols != lcols:
            missing = lcols - scols
            extra = scols - lcols
            return False, (f"column mismatch on {t} "
                           f"(missing={sorted(missing)}, extra={sorted(extra)})")

    staged_primary = _table_count(stg, src.primary_target)
    live_primary = _table_count(live, src.primary_target)
    staged_total = sum(_table_count(stg, t) for t in src.targets)
    live_total = sum(_table_count(live, t) for t in src.targets)

    if staged_primary <= 0:
        return False, f"{src.primary_target} came back empty (0 rows)"
    if staged_primary < src.min_abs:
        return False, (f"{src.primary_target} has only {staged_primary} rows "
                       f"(<{src.min_abs} floor)")
    floor = int(src.floor_frac * live_total) if live_total else 0
    if staged_total < floor:
        return False, (f"staged rows {staged_total:,} collapsed vs live "
                       f"{live_total:,} (floor {floor:,}) — refusing swap")
    return True, (f"{staged_primary:,} {src.primary_target} rows, "
                  f"{staged_total:,} total (live had {live_total:,})")


def _swap(src: Source, staging_path: Path, live_path: Path, log: RunLogger) -> None:
    """Atomically replace live target tables with the staged ones."""
    live = database.connect(live_path)
    live.isolation_level = None            # manual transaction control
    try:
        live.execute("PRAGMA foreign_keys=OFF")
        live.execute("ATTACH DATABASE ? AS stg", (str(staging_path),))
        live.execute("BEGIN IMMEDIATE")
        try:
            for t in src.targets:
                # Copy by EXPLICIT shared column names, not `SELECT *`. The live and
                # staging tables can have the same columns in a DIFFERENT physical
                # order — e.g. when a column was added to the live table via ALTER
                # (appended at the end) but the staging table was created fresh from
                # the current schema (new column in its declared position). A
                # positional `SELECT *` would then silently shift every value one
                # column over (this is exactly what mangled the PFAS narrative
                # columns). Naming the columns makes the copy order-independent.
                live_cols = [r[1] for r in live.execute(f"PRAGMA table_info({t})")]
                stg_cols = {r[1] for r in live.execute(f"PRAGMA stg.table_info({t})")}
                shared = [c for c in live_cols if c in stg_cols]
                collist = ", ".join(f'"{c}"' for c in shared)
                live.execute(f"DELETE FROM {t}")
                live.execute(f"INSERT INTO {t} ({collist}) SELECT {collist} FROM stg.{t}")
            live.execute("COMMIT")
        except Exception:
            live.execute("ROLLBACK")
            raise
        finally:
            live.execute("DETACH DATABASE stg")
            live.execute("PRAGMA foreign_keys=ON")
    finally:
        live.close()


def _copy_source_rows(staging_path: Path, live: sqlite3.Connection) -> None:
    """Copy the data_sources rows the loader wrote into staging over to live,
    preserving freshness columns (record_source COALESCEs them)."""
    stg = sqlite3.connect(staging_path)
    stg.row_factory = sqlite3.Row
    try:
        rows = stg.execute(
            "SELECT source_id, title, url, status, rows_loaded, notes "
            "FROM data_sources"
        ).fetchall()
    finally:
        stg.close()
    for r in rows:
        dl.record_source(live, r["source_id"], r["title"], r["url"],
                         r["status"], r["rows_loaded"] or 0, r["notes"] or "")


def _stamp_success(src: Source, live: sqlite3.Connection, rows: int,
                   coverage: tuple, now: str) -> None:
    start, end = coverage
    live.execute(
        """UPDATE data_sources SET
              refresh_status='success', last_success=?, last_attempt=?,
              refresh_interval_months=?, coverage_start=?, coverage_end=?
           WHERE source_id=?""",
        (now, now, src.interval_months, start, end, src.primary_source_id),
    )


def _stamp_outcome(src: Source, live: sqlite3.Connection, status: str,
                   msg: str, now: str) -> None:
    """Record a failed/skipped attempt on the primary source without touching
    last_success / coverage / rows (the last good data is preserved)."""
    exists = live.execute("SELECT 1 FROM data_sources WHERE source_id=?",
                          (src.primary_source_id,)).fetchone()
    if not exists:
        dl.record_source(live, src.primary_source_id, src.label, "",
                         "unavailable", 0, f"Refresh {status}: {msg}")
    live.execute(
        """UPDATE data_sources SET refresh_status=?, last_attempt=?,
              refresh_interval_months=COALESCE(refresh_interval_months, ?)
           WHERE source_id=?""",
        (status, now, src.interval_months, src.primary_source_id),
    )


def refresh_source(src: Source, live_path: Path, log: RunLogger) -> Result:
    """Refresh a single source end to end. Never raises — returns a Result."""
    log.line(f"--- {src.id}: {src.label}", level="hdr")
    now = _now()
    staging_path = None
    try:
        staging_path = _build_staging(src, live_path, log)

        # Run the loader(s) against staging (WQP force-refresh enabled globally).
        stg = database.connect(staging_path)
        try:
            for loader in src.loaders:
                loader(stg)
            stg.commit()

            # If the loader itself declared the source skipped (e.g. NASS with no
            # API key), honour that instead of failing validation on 0 rows.
            skip_row = stg.execute(
                "SELECT status FROM data_sources WHERE source_id=?",
                (src.primary_source_id,)).fetchone()
            if src.allow_skip and skip_row and skip_row[0] == "skipped":
                stg.close()
                live = database.connect(live_path)
                try:
                    _copy_source_rows(staging_path, live)
                    _stamp_outcome(src, live, "skipped",
                                   "loader reported source unavailable/unconfigured", now)
                    live.commit()
                finally:
                    live.close()
                log.line(f"{src.id}: SKIPPED (loader self-reported skipped)", level="warn")
                return Result(src.primary_source_id, "skipped",
                              message="loader reported skipped")

            # For seeded/incremental sources, a failed fetch leaves the seeded
            # rows in place — the row-count guard can't see the failure, so trust
            # the loader's own status on the primary source instead.
            if src.require_primary_ok:
                prow = stg.execute(
                    "SELECT status FROM data_sources WHERE source_id=?",
                    (src.primary_source_id,)).fetchone()
                if not prow or prow[0] != "ok":
                    ok, msg = False, (
                        f"primary source '{src.primary_source_id}' reported "
                        f"status='{prow[0] if prow else 'missing'}' (fetch failed)")
                    live_ro = None
                else:
                    live_ro = database.connect(live_path)
            else:
                live_ro = database.connect(live_path)

            if live_ro is not None:
                try:
                    ok, msg = _validate(src, stg, live_ro, log)
                finally:
                    live_ro.close()
        finally:
            stg.close()

        if not ok:
            live = database.connect(live_path)
            try:
                _stamp_outcome(src, live, "failed", msg, now)
                live.commit()
            finally:
                live.close()
            log.line(f"{src.id}: VALIDATION FAILED — {msg}. Live data kept.", level="err")
            return Result(src.primary_source_id, "failed", message=msg)

        # Validation passed -> swap into live.
        _swap(src, staging_path, live_path, log)

        live = database.connect(live_path)
        try:
            _copy_source_rows(staging_path, live)
            coverage = src.coverage(live)
            rows = _table_count(live, src.primary_target)
            _stamp_success(src, live, rows, coverage, now)
            live.commit()
        finally:
            live.close()

        cov = f"{coverage[0]}-{coverage[1]}" if coverage[0] else "n/a"
        log.line(f"{src.id}: SUCCESS — {msg}; coverage {cov}", level="ok")
        return Result(src.primary_source_id, "success", rows=rows,
                      message=msg, coverage=coverage)

    except Exception as e:
        tb = traceback.format_exc()
        log.line(f"{src.id}: ERROR — {e}. Live data kept.", level="err")
        for ln in tb.strip().splitlines():
            log.line("    " + ln, level="err")
        try:
            live = database.connect(live_path)
            try:
                _stamp_outcome(src, live, "failed", str(e), now)
                live.commit()
            finally:
                live.close()
        except Exception:
            pass
        return Result(src.primary_source_id, "failed", message=str(e))
    finally:
        if staging_path and staging_path.exists():
            try:
                staging_path.unlink()
            except OSError:
                pass


def rebuild_derived(live_path: Path, log: RunLogger) -> None:
    """Rebuild cross-source analysis tables from the live DB after refreshes."""
    log.line("--- rebuilding derived analysis tables", level="hdr")
    conn = database.connect(live_path)
    try:
        for name, fn in (("correlation_analysis", dl.build_correlation_table),):
            try:
                n = fn(conn)
                conn.commit()
                log.line(f"{name}: {n:,} rows rebuilt", level="ok")
            except Exception as e:
                log.line(f"{name}: rebuild failed — {e}", level="warn")
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# CLI                                                                          #
# --------------------------------------------------------------------------- #

def cmd_list(log: RunLogger) -> int:
    conn = database.connect(DB_PATH)
    try:
        print(f"{'SOURCE':<16} {'INTERVAL':<9} {'PRIMARY ID':<18} "
              f"{'REFRESH':<9} {'LAST SUCCESS':<21} COVERAGE")
        print("-" * 96)
        for s in SOURCES:
            row = conn.execute(
                "SELECT refresh_status, last_success, coverage_start, coverage_end "
                "FROM data_sources WHERE source_id=?", (s.primary_source_id,)
            ).fetchone()
            rs = (row["refresh_status"] if row and row["refresh_status"] else "never")
            ls = (row["last_success"][:19] if row and row["last_success"] else "-")
            cov = "-"
            if row and row["coverage_start"]:
                cov = f"{row['coverage_start']}-{row['coverage_end']}"
            print(f"{s.id:<16} {str(s.interval_months)+'mo':<9} "
                  f"{s.primary_source_id:<18} {rs:<9} {ls:<21} {cov}")
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Refresh the Michigan Pollution Map data sources.")
    p.add_argument("--source", help="refresh only this source id (see --list)")
    p.add_argument("--all", action="store_true",
                   help="refresh every source (default when --source is omitted)")
    p.add_argument("--list", action="store_true",
                   help="list sources with their last refresh status and exit")
    p.add_argument("--no-derived", action="store_true",
                   help="skip rebuilding correlation_analysis")
    p.add_argument("--full", action="store_true",
                   help="force a full rebuild of water_quality (re-pull the whole "
                        "~230 MB WQP result set) instead of an incremental delta; "
                        "use occasionally to backfill late-uploaded old samples")
    args = p.parse_args(argv)

    log = RunLogger(LOG_PATH)
    try:
        # Make sure the live DB exists and has the freshness columns before any
        # command reads or writes them.
        conn = database.connect(DB_PATH)
        dl._migrate(conn)
        database.init_schema(conn)
        conn.close()

        if args.list:
            return cmd_list(log)

        if args.source:
            if args.source not in SOURCES_BY_ID:
                log.line(f"unknown source '{args.source}'. Known: "
                         f"{', '.join(SOURCES_BY_ID)}", level="err")
                return 2
            selected = [SOURCES_BY_ID[args.source]]
        else:
            selected = list(SOURCES)

        # Force re-download of mutable cached sources (WQP) for this run.
        dl.FORCE_REFRESH = True
        if args.full:
            dl.WQP_FULL_REBUILD = True
            log.line("water_quality: --full requested (full WQP rebuild)", level="info")

        log.line(f"REFRESH RUN START — {len(selected)} source(s): "
                 f"{', '.join(s.id for s in selected)}", level="hdr")

        results: list[Result] = []
        for src in selected:
            results.append(refresh_source(src, DB_PATH, log))

        any_success = any(r.status == "success" for r in results)
        if any_success and not args.no_derived:
            rebuild_derived(DB_PATH, log)

        # Summary
        log.line("REFRESH RUN COMPLETE", level="hdr")
        tally = {"success": 0, "failed": 0, "skipped": 0, "partial": 0}
        for r in results:
            tally[r.status] = tally.get(r.status, 0) + 1
            lvl = {"success": "ok", "skipped": "warn"}.get(r.status, "err")
            log.line(f"  {r.source_id:<18} {r.status:<8} {r.message}", level=lvl)
        log.line(f"  totals: {tally['success']} ok, {tally['failed']} failed, "
                 f"{tally['skipped']} skipped", level="info")
        # Non-zero exit if everything failed (useful for Task Scheduler alerts).
        return 0 if any_success or tally["skipped"] == len(results) else 1
    finally:
        log.close()


if __name__ == "__main__":
    sys.exit(main())
