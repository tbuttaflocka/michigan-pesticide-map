"""
Downloads real data from USGS NAWQA, US Census GeoJSON, and (optionally) USDA NASS,
filters everything to Michigan, and populates the SQLite database.

Run as:  python -m app.data_loader
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from . import database
from . import spraying_programs
from .categories import categorize
from .config import (
    CENSUS_GAZ_BASE,
    CENSUS_GAZ_CACHE_DIR,
    CENSUS_GAZ_COUSUB_URL,
    CENSUS_GAZ_PLACE_URL,
    CENSUS_GAZ_YEAR,
    CENSUS_GAZ_ZCTA_URL,
    COUNTIES_GEOJSON_URL,
    DATA_DIR,
    GEOJSON_PATH,
    MI_HUC8_GEOJSON_PATH,
    MICHIGAN_STATE_FIPS,
    NASS_API_KEY,
    NASS_API_URL,
    USGS_BASE,
    USGS_SCIENCEBASE_DATASETS,
    USGS_YEARS,
    USGS_CROP_USE_DOI,
    USGS_CROP_USE_FILES,
    USGS_CROP_GROUPS,
    WBD_HUC8_QUERY,
    WQP_RESULT_URL,
    WQP_STATION_URL,
    IEM_ASOS_URL,
    WIND_YEARS,
    WIND_SEASON_MONTHS,
    WIND_CACHE_DIR,
    TRI_MV_URL,
    TRI_STATE_ABBR,
    TRI_START_YEAR,
    TRI_END_YEAR,
    TRI_CACHE_DIR,
    ECHO_BASE,
    ECHO_METADATA_URL,
    ECHO_GET_FACILITIES_URL,
    ECHO_GET_DOWNLOAD_URL,
    ECHO_STATE,
    ECHO_COLUMNS,
    SDWIS_BASE,
    SDWIS_STATE_PREFIX,
    SDWIS_TRIBAL_PRIMACY,
    SDWIS_TRIBAL_ADDRESS_STATE,
    SDWIS_PAGE_ROWS,
    SAB_LAYER,
    SAB_PAGE,
    SAB_SIMPLIFY_DEG,
    SAB_SIMPLIFY_M,
    SAB_COORD_DECIMALS,
    SDWA_REF_ZIP_URL,
    SDWA_REF_MEMBER,
    SDWA_REF_SUMMARY_URL,
    SAB_OFF_LAND_FRACTION,
    EGLE_OIL_GAS_WELLS_LAYER,
    FRACFOCUS_BULK_URL,
    FRACFOCUS_CACHE_DIR,
    FRACFOCUS_STATE_NAME,
    CAMD_API_KEY,
    CAMD_FACILITIES_URL,
    CAMD_FAC_ATTRIBUTES_URL,
    CAMD_EMISSIONS_ANNUAL_URL,
    CAMD_EMISSIONS_START_YEAR,
    EIA_API_KEY,
    EIA_OGC_URL,
    EIA_STATE,
    AQS_MONITORS_URL,
    AQS_ANNUAL_URL_TMPL,
    AQS_YEARS,
    AQS_CACHE_DIR,
    AQS_ACTIVE_CUTOFF,
    AQS_AIRDATA_BASE,
)
from .wind_data import MI_ASOS_STATIONS, DIRS_16, deg_to_dir16, dir16_to_deg
from .water_quality import (
    AQUATIC_LIFE_BENCHMARKS,
    NAWQA_MI_STREAMS,
    PESTICIDE_MCL,
    benchmark_for,
    canonicalize_compound,
    mcl_for,
    to_ugl,
)
from . import contamination_data
from . import landfill_data
from . import golf_data
from . import pfas_data
from . import ust_data
from .config import (
    EPA_NPL_QUERY,
    EGLE_LANDFILL_QUERY,
    EGLE_TSDF_QUERY,
    EGLE_FOIA_URL,
    GEOJSON_PATH,
    OVERPASS_ENDPOINTS,
    OVERPASS_GOLF_QUERY,
    PFAS_SITES_URL,
    PFAS_SURFACE_WATER_URL,
    PFAS_PWS_HEXBIN_URL,
    PFAS_PWS_RESULTS_URL,
    PFAS_FISH_SITES_URL,
    PFAS_FISH_DATA_URL,
    PFAS_POTW_URL,
    MPART_HOME_URL,
    MPART_HUB_URL,
    MDHHS_EAT_SAFE_FISH_URL,
    UST_URL,
    EGLE_RIDE_URL,
    EGLE_UST_HOME_URL,
    PART201_SITES_URL,
    PART201_LUR_POINTS_URL,
    PART201_LUR_POLYS_URL,
    PART201_HOME_URL,
    AIRTOXICS_RISK_URL,
    AIRTOXICS_HOME_URL,
    AIRTOXICS_YEAR,
    AIRTOXICS_CACHE_DIR,
    AIRTOXICS_FILE_BASE,
    AIRTOXICS_CANCER_SRCGRP_FILE,
    AIRTOXICS_CANCER_POLL_FILE,
    AIRTOXICS_HI_FILES,
)
from . import airtoxics_data
from . import aoc_data


# ---------- pretty logging ----------

def log(msg: str, *, level: str = "info") -> None:
    sym = {"info": "[*]", "ok": "[OK]", "warn": "[!]", "err": "[X]"}[level]
    print(f"{sym} {msg}", flush=True)


# ---------- HTTP ----------

USER_AGENT = "MichiganPesticideMap/1.0 (+local research tool)"


def http_get(url: str, *, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def download_to(url: str, path: Path, *, timeout: int = 120) -> int:
    """Download to disk, return byte count.

    http_get reads the full response before we touch the file, so a failed
    fetch raises and leaves any existing cache file untouched — which is what
    makes force-refresh safe (a network blip never destroys good cached data).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    data = http_get(url, timeout=timeout)
    path.write_bytes(data)
    return len(data)


def download_stream(
    url: str,
    path: Path,
    *,
    timeout: int = 600,
    attempts: int = 4,
    min_bytes: int = 1,
    backoff: int = 5,
) -> int:
    """Resilient large-file download. Returns the number of bytes written.

    Built for the ~230 MB Water Quality Portal result CSV, which the portal
    generates on the fly and streams over a connection that sometimes drops near
    the end (urllib then raises ``IncompleteRead`` and the whole in-memory read
    is lost). This helper instead:

      * streams the body to a temporary ``.part`` file in 1 MiB chunks, so a
        huge response never has to fit in memory;
      * verifies the byte count against ``Content-Length`` when the server sends
        it, so a silent short read is caught;
      * retries the *entire* transfer (with linear backoff) on any transient
        network error;
      * only on a clean, size-verified download does it atomically move the
        ``.part`` file into place — a partial transfer never replaces good data.

    We deliberately do NOT attempt HTTP Range "resume": the WQP result endpoint
    regenerates the CSV per request, so stitching a byte offset from one
    generation onto another could silently corrupt the file. A clean full retry
    is the safe choice.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    last_err: Exception | None = None

    for attempt in range(1, attempts + 1):
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                cl = resp.headers.get("Content-Length")
                expected = int(cl) if cl and cl.isdigit() else None
                written = 0
                with part.open("wb") as fh:
                    while True:
                        chunk = resp.read(1 << 20)   # 1 MiB
                        if not chunk:
                            break
                        fh.write(chunk)
                        written += len(chunk)
            if expected is not None and written < expected:
                raise IOError(f"short read: got {written:,} of {expected:,} bytes")
            if written < min_bytes:
                raise IOError(f"suspiciously small download: {written:,} bytes")
            part.replace(path)                       # atomic within the dir
            return written
        except Exception as e:                        # noqa: BLE001 — retry anything transient
            last_err = e
            if part.exists():
                try:
                    part.unlink()
                except OSError:
                    pass
            if attempt < attempts:
                wait = backoff * attempt
                log(f"  download attempt {attempt}/{attempts} failed ({e}); "
                    f"retrying in {wait}s", level="warn")
                time.sleep(wait)

    assert last_err is not None
    raise last_err


# When true, cached files for *mutable* sources (currently the Water Quality
# Portal sample CSVs) are re-downloaded instead of reused. refresh_data.py sets
# this. Immutable/archival caches (finalized USGS EPest files, historical IEM
# wind, watershed boundaries) are intentionally NOT force-refreshed — re-running
# their loader still picks up any newly *configured* years without re-pulling
# hundreds of MB that never change.
FORCE_REFRESH = os.environ.get("REFRESH_FORCE", "") == "1"


def _need_download(path: Path, min_size: int, *, force: bool = False) -> bool:
    """True if the cache file is missing, implausibly small, or a force-refresh
    of a mutable source was requested."""
    return force or (not path.exists()) or path.stat().st_size < min_size


# ---------- data source bookkeeping ----------

def record_source(
    conn: sqlite3.Connection,
    source_id: str,
    title: str,
    url: str,
    status: str,
    rows_loaded: int = 0,
    notes: str = "",
    *,
    coverage_start: str | None = None,
    coverage_end: str | None = None,
    refresh_status: str | None = None,
    refresh_interval_months: int | None = None,
    last_success: str | None = None,
    last_attempt: str | None = None,
) -> None:
    """Upsert a data_sources row.

    The seven base columns (title..last_updated) are always overwritten. The
    optional provenance/freshness columns are only written when a non-None value
    is supplied — otherwise the existing value is preserved via COALESCE, so an
    ordinary loader call never clobbers freshness metadata that refresh_data.py
    stamped on a previous run.
    """
    conn.execute(
        """
        INSERT INTO data_sources(
            source_id, title, url, status, rows_loaded, notes, last_updated,
            coverage_start, coverage_end, refresh_status,
            refresh_interval_months, last_success, last_attempt)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_id) DO UPDATE SET
            title=excluded.title,
            url=excluded.url,
            status=excluded.status,
            rows_loaded=excluded.rows_loaded,
            notes=excluded.notes,
            last_updated=excluded.last_updated,
            coverage_start=COALESCE(excluded.coverage_start, data_sources.coverage_start),
            coverage_end=COALESCE(excluded.coverage_end, data_sources.coverage_end),
            refresh_status=COALESCE(excluded.refresh_status, data_sources.refresh_status),
            refresh_interval_months=COALESCE(excluded.refresh_interval_months, data_sources.refresh_interval_months),
            last_success=COALESCE(excluded.last_success, data_sources.last_success),
            last_attempt=COALESCE(excluded.last_attempt, data_sources.last_attempt)
        """,
        (
            source_id, title, url, status, rows_loaded, notes,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            coverage_start, coverage_end, refresh_status,
            refresh_interval_months, last_success, last_attempt,
        ),
    )


# ---------- 1. Michigan counties GeoJSON ----------

def load_counties_geojson(conn: sqlite3.Connection) -> int:
    log("Downloading US counties GeoJSON (plotly mirror of Census TIGER/Line)...")
    raw_path = DATA_DIR / "geojson-counties-fips.json"
    try:
        size = download_to(COUNTIES_GEOJSON_URL, raw_path)
        log(f"  fetched {size/1024:.0f} KB -> {raw_path.name}", level="ok")
    except Exception as e:
        log(f"  GeoJSON download failed: {e}", level="err")
        record_source(conn, "geojson_counties", "US Census TIGER counties GeoJSON",
                      COUNTIES_GEOJSON_URL, "unavailable", 0, str(e))
        return 0

    full = json.loads(raw_path.read_text())
    mi_features = []
    for feat in full.get("features", []):
        fid = str(feat.get("id", ""))
        props = feat.get("properties", {})
        state = props.get("STATE") or fid[:2]
        if state != MICHIGAN_STATE_FIPS:
            continue
        # Normalise properties so the frontend has stable keys
        county_fips = props.get("COUNTY") or fid[2:]
        feat["id"] = fid or f"{MICHIGAN_STATE_FIPS}{county_fips}"
        feat["properties"] = {
            "fips": feat["id"],
            "name": props.get("NAME", ""),
            "state_fips": state,
            "county_fips": county_fips,
            "area_sq_miles": props.get("CENSUSAREA"),
        }
        mi_features.append(feat)

    mi_geo = {"type": "FeatureCollection", "features": mi_features}
    GEOJSON_PATH.write_text(json.dumps(mi_geo))
    log(f"  wrote {len(mi_features)} Michigan counties -> {GEOJSON_PATH.name}", level="ok")

    rows = 0
    for f in mi_features:
        p = f["properties"]
        conn.execute(
            """INSERT OR REPLACE INTO counties(fips, name, state_fips, county_fips, area_sq_miles)
               VALUES (?, ?, ?, ?, ?)""",
            (p["fips"], p["name"], p["state_fips"], p["county_fips"], p["area_sq_miles"]),
        )
        rows += 1
    conn.commit()
    record_source(conn, "geojson_counties", "Michigan county boundaries (Census TIGER via plotly)",
                  COUNTIES_GEOJSON_URL, "ok", rows,
                  "Filtered to STATE FIPS 26. 83 counties expected.")
    return rows


# ---------- 2. USGS NAWQA EPest county-level pesticide use ----------

def load_usgs_pesticide_use(conn: sqlite3.Connection) -> tuple[int, set[int], list[str]]:
    """Download and ingest every USGS NAWQA EPest dataset available:
       * 1992-2012 — legacy per-year text files
       * 2013-2017 — finalized v2.0 ScienceBase bundle
       * 2018, 2019 — preliminary ScienceBase releases

    Returns (rows_inserted, years_ok_set, failed_labels).
    """
    rows_total = 0
    ok_years: set[int] = set()
    failed_labels: list[str] = []

    # --- legacy per-year files ---
    for year in USGS_YEARS:
        url = f"{USGS_BASE}/EPest.county.estimates.{year}.txt"
        local = DATA_DIR / f"EPest.county.estimates.{year}.txt"
        log(f"USGS EPest {year} -> downloading...")
        try:
            if not local.exists() or local.stat().st_size < 1000:
                size = download_to(url, local, timeout=180)
                log(f"  fetched {size/1_000_000:.1f} MB", level="ok")
            else:
                log(f"  using cached {local.name} ({local.stat().st_size/1_000_000:.1f} MB)")
        except urllib.error.HTTPError as e:
            log(f"  HTTP {e.code} for {year} — skipping", level="warn")
            failed_labels.append(str(year))
            continue
        except Exception as e:
            log(f"  download failed: {e}", level="warn")
            failed_labels.append(str(year))
            continue

        inserted, years_in_file = _ingest_epest_file(conn, local)
        rows_total += inserted
        ok_years.update(years_in_file)
        log(f"  inserted {inserted:,} Michigan rows for {year}", level="ok")

    # --- ScienceBase bundles (2013-17, 2018, 2019) ---
    for label, source_url, file_url, filename in USGS_SCIENCEBASE_DATASETS:
        local = DATA_DIR / filename
        log(f"USGS EPest {label} -> downloading...")
        try:
            if not local.exists() or local.stat().st_size < 100_000:
                size = download_to(file_url, local, timeout=600)
                log(f"  fetched {size/1_000_000:.1f} MB -> {local.name}", level="ok")
            else:
                log(f"  using cached {local.name} ({local.stat().st_size/1_000_000:.1f} MB)")
        except Exception as e:
            log(f"  download failed for {label}: {e}", level="warn")
            failed_labels.append(label)
            continue
        inserted, years_in_file = _ingest_epest_file(conn, local)
        rows_total += inserted
        ok_years.update(years_in_file)
        ys = sorted(years_in_file)
        span = f"{ys[0]}-{ys[-1]}" if ys else "no years"
        log(f"  inserted {inserted:,} Michigan rows ({span}) for {label}", level="ok")

    notes = []
    if ok_years:
        notes.append(f"Years loaded: {len(ok_years)} "
                     f"({min(ok_years)}-{max(ok_years)})")
    else:
        notes.append("No years loaded")
    if failed_labels:
        notes.append(f"Unavailable: {','.join(failed_labels)}")
    notes.append("2020-2022 final estimates: USGS plans publication in 2026 "
                 "(per the NAWQA county-level page).")
    record_source(conn, "usgs_epest",
                  "USGS NAWQA EPest — Estimated Annual Agricultural Pesticide Use",
                  USGS_BASE,
                  "ok" if ok_years else "unavailable",
                  rows_total,
                  " | ".join(notes))
    conn.commit()
    return rows_total, ok_years, failed_labels


def _ingest_epest_file(conn: sqlite3.Connection, path: Path) -> tuple[int, set[int]]:
    """Insert Michigan rows from a USGS EPest tab-delimited file. The file may
    cover one year (legacy 1992-2012 files) or multiple years (the 2013-17
    bundle). Returns (rows_inserted, set_of_years_seen)."""
    inserted = 0
    compounds: set[str] = set()
    years_seen: set[int] = set()
    cur = conn.cursor()
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        header = next(reader, None)
        if not header or header[0].upper() != "COMPOUND":
            log(f"  unexpected header in {path.name}: {header}", level="warn")
            return 0, years_seen
        batch: list[tuple] = []
        for row in reader:
            if len(row) < 6:
                continue
            compound, yr, sfips, cfips, low, high = (c.strip() for c in row[:6])
            if sfips != MICHIGAN_STATE_FIPS:
                continue
            try:
                low_f = float(low) if low not in ("", "NA") else None
                high_f = float(high) if high not in ("", "NA") else None
                yr_i = int(yr)
            except ValueError:
                continue
            full_fips = f"{sfips}{cfips.zfill(3)}"
            batch.append((full_fips, compound, yr_i, low_f, high_f))
            compounds.add(compound)
            years_seen.add(yr_i)
            if len(batch) >= 5000:
                cur.executemany(
                    "INSERT OR REPLACE INTO pesticide_use VALUES (?,?,?,?,?)", batch
                )
                inserted += len(batch)
                batch.clear()
        if batch:
            cur.executemany(
                "INSERT OR REPLACE INTO pesticide_use VALUES (?,?,?,?,?)", batch
            )
            inserted += len(batch)
    conn.commit()

    for c in compounds:
        cur.execute(
            "INSERT OR REPLACE INTO pesticide_categories(compound, category) VALUES (?, ?)",
            (c, categorize(c)),
        )
    conn.commit()
    return inserted, years_seen


# ---------- 2b. USGS state-level pesticide use by major crop / crop group ----

def _crop_use_norm(s: str) -> str:
    """Exact-match key: lowercase, strip ALL whitespace and punctuation. Used
    ONLY to CHECK correspondence against existing tables (compounds vs
    pesticide_use, crop groups vs crop_acreage) — never to rewrite, fuzzy-match,
    or force-match the published names."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _read_mi_crop_use(path: Path) -> dict:
    """Parse one wide-format estimate file into
    {(compound, year): {crop_group: raw_value_str}} for Michigan (FIPS 26) only.
    Values are kept as raw strings so blank ("no estimate") stays distinct from
    "0" (estimated but below the reporting threshold)."""
    out: dict = {}
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for row in reader:
            if (row.get("State_FIPS_code") or "").strip() != MICHIGAN_STATE_FIPS:
                continue
            try:
                year = int(row["Year"])
            except (ValueError, KeyError, TypeError):
                continue
            key = ((row.get("Compound") or "").strip(), year)
            out[key] = {c: (row.get(c) or "").strip() for c in USGS_CROP_GROUPS}
    return out


def load_usgs_pesticide_use_by_crop(conn: sqlite3.Connection) -> int:
    """Download + ingest the USGS state-level 'pesticide use by major crop or
    crop group' release (DOI 10.5066/P900FZ6Y), Michigan only, into
    pesticide_use_by_crop.

    The release ships the EPest-LOW and EPest-HIGH methods as two separate
    wide-format files (one crop group per column); we unpivot to long form and
    keep both estimates in their own columns (never averaged). A blank cell means
    "no use estimated" (stored NULL); an explicit 0 means "estimated but below
    threshold" (stored 0.0) — the two are preserved distinctly.

    Logs how the file's compounds and crop groups line up with our existing
    pesticide_use / crop_acreage tables on an EXACT normalized key. Nothing is
    force-matched or dropped on a mismatch — unmatched names are reported as-is.
    Returns the number of rows inserted."""
    paths: dict = {}
    for est, (url, filename) in USGS_CROP_USE_FILES.items():
        local = DATA_DIR / filename
        log(f"USGS pesticide-use-by-crop ({est}) -> {filename}")
        try:
            if not local.exists() or local.stat().st_size < 100_000:
                size = download_to(url, local, timeout=600)
                log(f"  fetched {size/1_000_000:.1f} MB", level="ok")
            else:
                log(f"  using cached ({local.stat().st_size/1_000_000:.1f} MB)")
        except Exception as e:
            log(f"  download failed ({est}): {e}", level="warn")
            record_source(conn, "usgs_epest_crop",
                          "USGS — agricultural pesticide use by major crop or "
                          "crop group (state-level, 1992-2019)",
                          USGS_CROP_USE_DOI, "unavailable", 0,
                          f"Download failed for {est}-estimate file: {e}")
            conn.commit()
            return 0
        paths[est] = local

    low = _read_mi_crop_use(paths["low"])
    high = _read_mi_crop_use(paths["high"])

    def _val(v: str):
        """Raw cell -> float or None. Blank/NA = no estimate (None); '0' kept."""
        if v in ("", "NA", "ND", "NaN"):
            return None
        try:
            return float(v)
        except ValueError:
            return None

    cur = conn.cursor()
    # Idempotent re-run: clear Michigan rows so a compound/crop that dropped out
    # of the source doesn't linger (INSERT OR REPLACE only overwrites collisions).
    cur.execute("DELETE FROM pesticide_use_by_crop WHERE state_fips = ?",
                (MICHIGAN_STATE_FIPS,))
    batch: list[tuple] = []
    inserted = 0
    compounds: set[str] = set()
    years: set[int] = set()
    crops_present: set[str] = set()
    for (compound, year) in set(low) | set(high):
        lo = low.get((compound, year), {})
        hi = high.get((compound, year), {})
        compounds.add(compound)
        years.add(year)
        for crop in USGS_CROP_GROUPS:
            lv, hv = lo.get(crop, ""), hi.get(crop, "")
            if lv == "" and hv == "":
                continue                 # no estimate for this crop/compound/year
            batch.append((MICHIGAN_STATE_FIPS, "Michigan", compound, crop, year,
                          _val(lv), _val(hv)))
            crops_present.add(crop)
            if len(batch) >= 5000:
                cur.executemany("INSERT OR REPLACE INTO pesticide_use_by_crop "
                                "VALUES (?,?,?,?,?,?,?)", batch)
                inserted += len(batch)
                batch.clear()
    if batch:
        cur.executemany("INSERT OR REPLACE INTO pesticide_use_by_crop "
                        "VALUES (?,?,?,?,?,?,?)", batch)
        inserted += len(batch)
    conn.commit()

    # ---- exact-normalized correspondence checks (report only) ----
    db_comp = {r[0] for r in cur.execute(
        "SELECT DISTINCT compound FROM pesticide_use")}
    db_comp_norm = {_crop_use_norm(c) for c in db_comp}
    matched = sorted(c for c in compounds if _crop_use_norm(c) in db_comp_norm)
    unmatched = sorted(c for c in compounds if _crop_use_norm(c) not in db_comp_norm)
    log(f"  compound exact-match vs pesticide_use: "
        f"{len(matched)}/{len(compounds)} matched", level="ok")
    if unmatched:
        log(f"  unmatched compounds (kept as published, NOT force-matched): "
            f"{unmatched}", level="warn")

    nass = {r[0] for r in cur.execute("SELECT DISTINCT crop FROM crop_acreage")}
    nass_norm = {_crop_use_norm(c): c for c in nass}
    file_norm = {_crop_use_norm(c) for c in USGS_CROP_GROUPS}
    for crop in USGS_CROP_GROUPS:
        m = nass_norm.get(_crop_use_norm(crop))
        log(f"    crop group {crop!r} -> "
            f"{m + ' (crop_acreage)' if m else 'no exact NASS counterpart'}")
    nass_only = sorted(c for c in nass if _crop_use_norm(c) not in file_norm)
    if nass_only:
        log(f"  NASS crops with no crop-group counterpart: {nass_only}",
            level="warn")

    ys = sorted(years)
    span = f"{ys[0]}-{ys[-1]}" if ys else "none"
    notes = (
        f"Michigan only. {inserted:,} rows; {len(compounds)} compounds; "
        f"{len(crops_present)} of {len(USGS_CROP_GROUPS)} crop groups with data; "
        f"years {span}. EPest low/high kept separate (never averaged); "
        f"blank=no estimate, 0=below threshold. Compound exact-match to county "
        f"EPest: {len(matched)}/{len(compounds)}"
        + (f" (unmatched: {', '.join(unmatched)})" if unmatched else "")
        + ". Crop groups matching NASS crop_acreage: Corn, Soybeans, Wheat."
    )
    record_source(conn, "usgs_epest_crop",
                  "USGS — agricultural pesticide use by major crop or crop group "
                  "(state-level, 1992-2019)",
                  USGS_CROP_USE_DOI, "ok", inserted, notes,
                  coverage_start=str(ys[0]) if ys else None,
                  coverage_end=str(ys[-1]) if ys else None)
    conn.commit()
    log(f"pesticide_use_by_crop rows: {inserted:,} (MI, {span})", level="ok")
    return inserted


# ---------- 3. Optional: USDA NASS Quick Stats crop acreage ----------

NASS_CROPS = [
    "CORN", "SOYBEANS", "WHEAT", "SUGARBEETS", "DRY BEANS",
    "POTATOES", "APPLES", "BLUEBERRIES", "CHERRIES, TART", "CHERRIES, SWEET",
]


def load_nass_crop_acreage(conn: sqlite3.Connection) -> int:
    if not NASS_API_KEY:
        log("NASS API key not set (env NASS_API_KEY) — skipping crop acreage", level="warn")
        record_source(conn, "nass_acreage",
                      "USDA NASS Quick Stats — Michigan crop acreage",
                      NASS_API_URL, "skipped", 0,
                      "Set NASS_API_KEY environment variable to enable. "
                      "Free key at https://quickstats.nass.usda.gov/api")
        conn.commit()
        return 0

    log("Querying USDA NASS Quick Stats for Michigan crop acreage...")
    inserted = 0
    crops_ok = 0
    # Field crops report "AREA HARVESTED"; tree/bush fruits report "AREA
    # BEARING" (and NASS returns HTTP 400 for a param combo that matches no
    # records), so try each category in turn and keep the first that has data.
    stat_cats = ["AREA HARVESTED", "AREA BEARING", "AREA GROWN", "AREA PLANTED"]
    for crop in NASS_CROPS:
        crop_rows = 0
        for stat in stat_cats:
            params = {
                "key": NASS_API_KEY,
                "source_desc": "SURVEY",
                "sector_desc": "CROPS",
                "commodity_desc": crop,
                "statisticcat_desc": stat,
                "unit_desc": "ACRES",
                "agg_level_desc": "COUNTY",
                "state_alpha": "MI",
                "format": "JSON",
            }
            qs = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in params.items())
            url = f"{NASS_API_URL}?{qs}"
            try:
                raw = http_get(url, timeout=60)
                data = json.loads(raw).get("data", [])
            except urllib.error.HTTPError as e:
                if e.code == 400:
                    continue      # no records for this statistic — try the next
                log(f"  NASS {crop}: {e}", level="warn")
                break
            except Exception as e:
                log(f"  NASS {crop}: {e}", level="warn")
                break
            if not data:
                continue
            cur = conn.cursor()
            for rec in data:
                try:
                    year = int(rec.get("year", 0))
                    county_code = rec.get("county_code", "")
                    if not county_code or len(county_code) != 3:
                        continue
                    fips = f"{MICHIGAN_STATE_FIPS}{county_code}"
                    val = rec.get("Value", "").replace(",", "")
                    if val in ("(D)", "(NA)", "(Z)", ""):
                        continue
                    acres = float(val)
                except (ValueError, AttributeError):
                    continue
                cur.execute(
                    """INSERT OR REPLACE INTO crop_acreage(county_fips, crop, year,
                       acres_harvested, acres_planted) VALUES (?,?,?,?,?)""",
                    (fips, crop, year, acres, None),
                )
                inserted += 1
                crop_rows += 1
            conn.commit()
            log(f"  {crop} ({stat.lower()}): +{crop_rows} county rows", level="ok")
            crops_ok += 1
            break            # got data for this crop; don't try more categories
        else:
            log(f"  {crop}: no county-level acreage published by NASS", level="warn")
        time.sleep(0.4)      # be polite to the API

    record_source(conn, "nass_acreage",
                  "USDA NASS Quick Stats — Michigan crop acreage",
                  NASS_API_URL, "ok", inserted,
                  f"Survey data, county-level, area harvested/bearing. "
                  f"{crops_ok} of {len(NASS_CROPS)} crops available.")
    conn.commit()
    return inserted


# ---------- 4. Reference-only sources ----------

def record_reference_sources(conn: sqlite3.Connection) -> None:
    record_source(
        conn, "mdard_registration",
        "MDARD Pesticide Registration Database",
        "https://www.michigan.gov/mdard/licensing/pesticide/pestregistration",
        "skipped", 0,
        "MDARD provides this only as an interactive page, not a bulk feed. "
        "Linked in the UI for reference.",
    )
    record_source(
        conn, "mdard_inspectors",
        "MDARD Pesticide Inspectors by County",
        "https://www.michigan.gov/en/mdard/plant-pest/Pesticides/Pesticide-Regulatory-Info",
        "skipped", 0,
        "Inspector assignments change frequently; UI links to the MDARD page rather "
        "than caching a stale list.",
    )
    record_source(
        conn, "egle_npdes",
        "Michigan EGLE Pesticide General Permit (NPDES)",
        "https://www.michigan.gov/egle/about/organization/water-resources/npdes/pesticide-control",
        "skipped", 0,
        "No downloadable structured dataset published; reference only.",
    )
    record_source(
        conn, "usda_cdl",
        "USDA Cropland Data Layer",
        "https://nassgeodata.gmu.edu/CropScape/",
        "skipped", 0,
        "Multi-GB raster; not bundled here. Use NASS Quick Stats for tabular acreage.",
    )
    record_source(
        conn, "mdard_arcgis",
        "MDARD Maps & Open Data Hub",
        "https://gis-mimdard.hub.arcgis.com/",
        "skipped", 0,
        "Hub contains licensing/inspection layers behind dynamic ArcGIS REST endpoints. "
        "Linked for users who want to drill in.",
    )
    # --- Spraying Programs directory (curated, links out to official pages) --- #
    record_source(
        conn, "spraying_programs",
        "Michigan Spraying Programs (directory)",
        "https://www.michigan.gov/invasives/id-report/insects/spongy-moth",
        "reference", len(spraying_programs.SPRAYING_PROGRAMS),
        "Curated directory of organized, publicly-documented Michigan spraying "
        "programs (county spongy-moth suppression, county mosquito abatement, and "
        "MDHHS arbovirus response). Each entry links to its official page for "
        "current schedules; not a live spray-date feed and not a complete list of "
        "all spraying.",
    )
    record_source(
        conn, "mdhhs_arbovirus",
        "MDHHS Arbovirus (EEE / West Nile) Response",
        "https://www.michigan.gov/emergingdiseases/home/eastern-equine-encephalitis",
        "reference", 0,
        "State outbreak-year aerial ULV mosquito treatment response. Current-year "
        "info at Michigan.gov/EEE. Linked in the Spraying Programs layer.",
    )


# ---------- 6. Pre-compute correlation_analysis ----------

def build_correlation_table(conn: sqlite3.Connection) -> int:
    """Pre-compute per-county latest-year pesticide totals. Feeds the wind-drift
    layer and per-county pesticide lookups (health columns are no longer
    populated; the table retains them but they stay NULL)."""
    cur = conn.cursor()
    cur.execute("DELETE FROM correlation_analysis")

    latest_year = cur.execute("SELECT MAX(year) FROM pesticide_use").fetchone()[0]
    if latest_year is None:
        return 0

    # Aggregate pesticide use per county for the latest year.
    rows = cur.execute("""
        SELECT
            c.fips, c.name, c.area_sq_miles,
            COALESCE(SUM((pu.epest_low_kg + pu.epest_high_kg)/2.0), 0) AS total_kg,
            COALESCE(SUM(CASE WHEN pc.category='herbicide'
                              THEN (pu.epest_low_kg + pu.epest_high_kg)/2.0
                              ELSE 0 END), 0) AS herb_kg,
            COALESCE(SUM(CASE WHEN pc.category='insecticide'
                              THEN (pu.epest_low_kg + pu.epest_high_kg)/2.0
                              ELSE 0 END), 0) AS insect_kg,
            COALESCE(SUM(CASE WHEN pc.category='fungicide'
                              THEN (pu.epest_low_kg + pu.epest_high_kg)/2.0
                              ELSE 0 END), 0) AS fung_kg
        FROM counties c
        LEFT JOIN pesticide_use pu
          ON pu.county_fips = c.fips AND pu.year = ?
        LEFT JOIN pesticide_categories pc ON pc.compound = pu.compound
        GROUP BY c.fips, c.name, c.area_sq_miles
    """, (latest_year,)).fetchall()

    inserted = 0
    for r in rows:
        fips = r["fips"]
        per_sq_mi = (r["total_kg"] / r["area_sq_miles"]) if r["area_sq_miles"] else None
        cur.execute(
            """INSERT INTO correlation_analysis(
                 county_fips, county, total_pesticide_kg, pesticide_per_sq_mile,
                 herbicide_kg, insecticide_kg, fungicide_kg, area_sq_miles)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                fips, r["name"], r["total_kg"], per_sq_mi,
                r["herb_kg"], r["insect_kg"], r["fung_kg"],
                r["area_sq_miles"],
            ),
        )
        inserted += 1
    conn.commit()
    return inserted




def _county_fips_list(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return [(r["fips"], r["name"])
            for r in conn.execute("SELECT fips, name FROM counties ORDER BY fips")]



# ---------- 8. Water quality (Water Quality Portal + watersheds + NAWQA) ----------

# When true, load_water_quality ignores any existing data and re-pulls the full
# WQP result set (used to backfill samples uploaded late for old dates, which a
# date-bounded incremental pull would miss). refresh_data.py --full sets this.
WQP_FULL_REBUILD = os.environ.get("WQP_FULL_REBUILD", "") == "1"

# Real WQP sample dates are ISO YYYY-MM-DD; the hardcoded NAWQA rows use the
# literal '2002-2005' range, so this GLOB isolates genuine WQP-sourced dates
# (used to compute the incremental watermark).
_WQP_ISO_GLOB = "[12][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


def _wqp_date(iso: str) -> str:
    """Convert an ISO 'YYYY-MM-DD' date to WQP's 'MM-DD-YYYY' query format."""
    y, m, d = iso.split("-")
    return f"{m}-{d}-{y}"


def load_water_quality(conn: sqlite3.Connection, *,
                       incremental: bool | None = None) -> tuple[int, int]:
    """Download MI pesticide sample data from the USGS/EPA Water Quality Portal,
    ingest stations + results, plus hardcoded NAWQA stream sites. Returns
    (total_sites, total_results).

    If the database already holds WQP results this runs **incrementally**: it
    downloads only samples on/after the latest sample date already stored
    (WQP ``startDateLo``) and appends them, instead of re-pulling the full
    ~230 MB result set. This keeps each refresh to a few MB and avoids the
    portal's rate-limiting of big bursts. Pass ``incremental=False`` (or set the
    WQP_FULL_REBUILD flag) to force a full rebuild.

    Caveat: date-bounded pulls key off the *sample* date, so a sample collected
    before the watermark but uploaded to WQP later can be missed. Run a periodic
    full rebuild (``refresh_data.py --source water_quality --full``) to backfill.
    """
    cur = conn.cursor()
    existing = cur.execute(
        f"SELECT COUNT(*), MAX(sample_date) FROM water_quality_results "
        f"WHERE sample_date GLOB '{_WQP_ISO_GLOB}'"
    ).fetchone()
    have_wqp = (existing[0] or 0) > 0
    if incremental is None:
        incremental = have_wqp and not WQP_FULL_REBUILD
    watermark = existing[1] if incremental else None

    mode = f"incremental since {watermark}" if incremental else "full rebuild"
    log(f"Loading water quality ({mode}; WQP + NAWQA streams)...")

    if not incremental:
        cur.execute("DELETE FROM water_quality_sites")
        cur.execute("DELETE FROM water_quality_results")
        conn.commit()

    new_results = 0
    wqp_fetch_ok = False

    # --- WQP stations (small; pulled fresh on incremental, idempotent upsert) ---
    stations_path = DATA_DIR / "wqp_stations.csv"
    try:
        if incremental or _need_download(stations_path, 1000, force=FORCE_REFRESH):
            size = download_stream(WQP_STATION_URL, stations_path,
                                   timeout=300, attempts=5, backoff=15, min_bytes=1000)
            log(f"  WQP stations: fetched {size/1024:.0f} KB", level="ok")
        else:
            log(f"  WQP stations: cached ({stations_path.stat().st_size/1024:.0f} KB)")
        n = _ingest_wqp_stations(conn, stations_path)
        log(f"  upserted {n:,} WQP stations", level="ok")
    except Exception as e:
        log(f"  WQP station download failed (keeping existing): {e}", level="warn")

    # --- WQP results ---
    if incremental and watermark:
        # Fetch only samples on/after the watermark day. Re-fetch that whole day
        # (delete its existing rows first) so a day that was only partially
        # loaded last time can't leave duplicates or gaps.
        delta_path = DATA_DIR / "wqp_results_delta.csv"
        url = WQP_RESULT_URL + f"&startDateLo={_wqp_date(watermark)}"
        try:
            size = download_stream(url, delta_path, timeout=600,
                                   attempts=6, backoff=30, min_bytes=1)
            log(f"  WQP delta (samples >= {watermark}): fetched {size/1024:.0f} KB", level="ok")
            wqp_fetch_ok = True
            cur.execute("DELETE FROM water_quality_results WHERE sample_date = ?",
                        (watermark,))
            conn.commit()
            new_results = _ingest_wqp_results(conn, delta_path)
            log(f"  appended {new_results:,} WQP result rows since {watermark}", level="ok")
            try:
                delta_path.unlink()
            except OSError:
                pass
        except Exception as e:
            log(f"  WQP delta download failed (keeping existing): {e}", level="warn")
    else:
        results_path = DATA_DIR / "wqp_results.csv"
        try:
            if _need_download(results_path, 1000, force=FORCE_REFRESH):
                # The portal generates this ~230 MB CSV on the fly and rate-limits
                # bursts, so be patient: a longer backoff lets a throttle window
                # clear between attempts (backoff*attempt => 30/60/.../180 s).
                size = download_stream(WQP_RESULT_URL, results_path,
                                       timeout=600, attempts=6, backoff=30,
                                       min_bytes=100_000)
                log(f"  WQP results: fetched {size/1_000_000:.1f} MB", level="ok")
            else:
                log(f"  WQP results: cached ({results_path.stat().st_size/1_000_000:.1f} MB)")
            new_results = _ingest_wqp_results(conn, results_path)
            log(f"  inserted {new_results:,} WQP result rows", level="ok")
            wqp_fetch_ok = True
        except Exception as e:
            log(f"  WQP result download failed (keeping existing): {e}", level="warn")

    # --- NAWQA hardcoded MI stream sites (USGS SIR 2007-5077) ---
    # Only on a full rebuild: on incremental they're already present, and their
    # result rows have no unique key so re-inserting would duplicate them.
    if not incremental:
        for s in NAWQA_MI_STREAMS:
            cur.execute(
                """INSERT OR REPLACE INTO water_quality_sites(
                      site_id, site_name, site_type, latitude, longitude,
                      huc8, organization, source)
                   VALUES (?, ?, 'Stream', ?, ?, ?, 'USGS-NAWQA', 'NAWQA_SIR_2007-5077')""",
                (s["site_id"], s["name"], s["lat"], s["lon"], s["huc8"]),
            )
            for compound in s["pesticides_detected"]:
                # Presence-only records (SIR 2007-5077 reported detections, not
                # concentrations) — no value to compare, so neither standard is
                # flagged; we still record which limits apply for reference.
                cur.execute(
                    """INSERT INTO water_quality_results(
                          site_id, sample_date, compound, result_value, unit,
                          detected, exceeds_mcl, mcl_value,
                          exceeds_benchmark, benchmark_value, medium)
                       VALUES (?, '2002-2005', ?, NULL, 'unspecified',
                               1, 0, ?, 0, ?, 'Water')""",
                    (s["site_id"], compound, mcl_for(compound), benchmark_for(compound)),
                )
        conn.commit()

    # --- watersheds (idempotent; cached geojson) ---
    huc8_count = load_watersheds(conn)
    log(f"  watersheds: {huc8_count} HUC-8 polygons", level="ok")

    total_sites = cur.execute("SELECT COUNT(*) FROM water_quality_sites").fetchone()[0]
    total_results = cur.execute("SELECT COUNT(*) FROM water_quality_results").fetchone()[0]
    detail = (f"incremental (+{new_results:,} new)" if incremental
              else "full load")
    record_source(
        conn, "wqp",
        "USGS / EPA Water Quality Portal — Michigan pesticide samples",
        "https://www.waterqualitydata.us/",
        "ok" if wqp_fetch_ok else "unavailable",
        total_results,
        f"{total_sites} stations, {total_results:,} sample-results — {detail}. "
        f"MCL-based exceedance flagging applied to known compounds.",
    )
    record_source(
        conn, "nawqa_streams",
        "USGS SIR 2007-5077 — 11 Michigan stream pesticide screening sites",
        "https://pubs.usgs.gov/sir/2007/5077/pdf/sir2007-5077_web.pdf",
        "ok", len(NAWQA_MI_STREAMS),
        "Hardcoded station coordinates + reported detections for the "
        "2002-2005 sampling window.",
    )
    record_source(
        conn, "wbd_huc8",
        "USGS Watershed Boundary Dataset — HUC-8 subbasins (Michigan)",
        "https://hydro.nationalmap.gov/arcgis/rest/services/wbd/MapServer/4",
        "ok" if huc8_count else "unavailable",
        huc8_count,
        "ArcGIS REST query, paged in chunks of 10 features.",
    )
    record_source(
        conn, "egle_wellogic",
        "Michigan EGLE Wellogic — water well viewer",
        "https://www.michigan.gov/egle/maps-data/wellogic/water-wells",
        "skipped", 0,
        "Per-well water-quality results aren't bulk-downloadable; linked for reference.",
    )
    conn.commit()
    return total_sites, total_results


def _ingest_wqp_stations(conn: sqlite3.Connection, path: Path) -> int:
    """Parse the WQP Station CSV and populate water_quality_sites."""
    inserted = 0
    cur = conn.cursor()
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            site_id = row.get("MonitoringLocationIdentifier") or ""
            if not site_id:
                continue
            try:
                lat = float(row.get("LatitudeMeasure") or "")
                lon = float(row.get("LongitudeMeasure") or "")
            except ValueError:
                continue
            state_code = row.get("StateCode") or ""
            cty_code = (row.get("CountyCode") or "").zfill(3)
            fips = f"26{cty_code}" if state_code in ("MI", "26") and cty_code else None
            cur.execute(
                """INSERT OR REPLACE INTO water_quality_sites(
                      site_id, site_name, site_type, latitude, longitude,
                      county, county_fips, water_body, huc8, organization, source)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'WQP')""",
                (
                    site_id,
                    row.get("MonitoringLocationName") or "",
                    row.get("MonitoringLocationTypeName") or "",
                    lat, lon,
                    row.get("CountyName") or "",
                    fips,
                    row.get("MonitoringLocationDescriptionText") or "",
                    row.get("HUCEightDigitCode") or "",
                    row.get("OrganizationFormalName") or "",
                ),
            )
            inserted += 1
    conn.commit()
    return inserted


def _ingest_wqp_results(conn: sqlite3.Connection, path: Path) -> int:
    """Parse the WQP Result CSV. Filters to Water/Groundwater media,
    canonicalizes compound names, flags detections + MCL exceedances."""
    inserted = 0
    cur = conn.cursor()
    batch: list[tuple] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            site_id = row.get("MonitoringLocationIdentifier") or ""
            if not site_id:
                continue
            medium_raw = (row.get("ActivityMediaName") or "").strip().lower()
            if medium_raw not in ("water", "groundwater"):
                continue
            medium = "Groundwater" if "ground" in medium_raw else "Water"
            characteristic = row.get("CharacteristicName") or ""
            compound = canonicalize_compound(characteristic)
            if not compound:
                continue
            sample_date = row.get("ActivityStartDate") or ""
            unit = row.get("ResultMeasure/MeasureUnitCode") or ""
            value_raw = row.get("ResultMeasureValue") or ""
            try:
                result_value = float(value_raw) if value_raw not in ("", "ND") else None
            except ValueError:
                result_value = None
            try:
                dl_raw = row.get("DetectionQuantitationLimitMeasure/MeasureValue") or ""
                detection_limit = float(dl_raw) if dl_raw else None
            except ValueError:
                detection_limit = None
            # Detection logic: result above 0 (and not flagged ND) counts as detected.
            detect_flag = (row.get("ResultDetectionConditionText") or "").lower()
            detected = 0
            if result_value is not None and result_value > 0 and "non-detect" not in detect_flag:
                detected = 1
            # Exceedances — compared in µg/L. The human drinking-water MCL and
            # the ecological aquatic-life benchmark are SEPARATE standards; a
            # sample can exceed either, both, or neither, so we flag them
            # independently and never conflate them.
            mcl = mcl_for(compound)
            benchmark = benchmark_for(compound)
            exceeds_mcl = 0
            exceeds_benchmark = 0
            if detected and result_value is not None:
                ugl = _to_ugl(result_value, unit)
                if ugl is not None:
                    if mcl is not None and ugl > mcl:
                        exceeds_mcl = 1
                    if benchmark is not None and ugl > benchmark:
                        exceeds_benchmark = 1
            batch.append((
                site_id, sample_date, compound,
                result_value, unit, detection_limit,
                detected, exceeds_mcl, mcl, exceeds_benchmark, benchmark, medium,
            ))
            if len(batch) >= 5000:
                cur.executemany(
                    """INSERT INTO water_quality_results(
                          site_id, sample_date, compound, result_value, unit,
                          detection_limit, detected, exceeds_mcl, mcl_value,
                          exceeds_benchmark, benchmark_value, medium)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    batch,
                )
                inserted += len(batch)
                batch.clear()
    if batch:
        cur.executemany(
            """INSERT INTO water_quality_results(
                  site_id, sample_date, compound, result_value, unit,
                  detection_limit, detected, exceeds_mcl, mcl_value,
                  exceeds_benchmark, benchmark_value, medium)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            batch,
        )
        inserted += len(batch)
    conn.commit()
    return inserted


# Unit→µg/L normalisation lives with the MCL reference data (water_quality).
_to_ugl = to_ugl


def load_watersheds(conn: sqlite3.Connection) -> int:
    """Populate watersheds + write MI_HUC8_GEOJSON_PATH.

    Prefer the cached GeoJSON if it exists; otherwise page the ArcGIS WBD
    REST service in chunks of 10. The endpoint flakes on offsets > 20 in
    practice, so we accept partial coverage rather than refusing to load.
    """
    cur = conn.cursor()
    cur.execute("DELETE FROM watersheds")

    features: list[dict] = []
    if MI_HUC8_GEOJSON_PATH.exists() and MI_HUC8_GEOJSON_PATH.stat().st_size > 50_000:
        try:
            fc = json.loads(MI_HUC8_GEOJSON_PATH.read_text())
            features = fc.get("features", []) or []
            log(f"  watersheds: using cached {MI_HUC8_GEOJSON_PATH.name} "
                f"({len(features)} features)")
        except Exception as e:
            log(f"  cached watershed geojson unreadable: {e}", level="warn")
            features = []

    if not features:
        log("  fetching HUC-8 polygons (paged)...")
        offset = 0
        consec_fail = 0
        while offset < 80 and consec_fail < 3:
            url = (
                "https://hydro.nationalmap.gov/arcgis/rest/services/wbd/MapServer/4/query"
                "?where=states%20LIKE%20%27%25MI%25%27"
                "&outFields=huc8,name,states,areasqkm"
                "&returnGeometry=true&outSR=4326&geometryPrecision=4"
                f"&resultOffset={offset}&resultRecordCount=10&f=geojson"
            )
            try:
                raw = http_get(url, timeout=180)
                payload = json.loads(raw)
            except Exception as e:
                log(f"  watershed page offset={offset} failed: {e}", level="warn")
                consec_fail += 1
                time.sleep(15)
                continue
            feats = payload.get("features") or []
            if not feats:
                break
            features.extend(feats)
            log(f"  watershed page offset={offset}: +{len(feats)} (running total {len(features)})", level="ok")
            offset += 10
            consec_fail = 0
            if len(feats) < 10:
                break

        if features:
            fc = {"type": "FeatureCollection", "features": features}
            MI_HUC8_GEOJSON_PATH.write_text(json.dumps(fc))

    if not features:
        return 0
    for f in features:
        props = f.get("properties", {}) or {}
        cur.execute(
            """INSERT OR REPLACE INTO watersheds(huc8, name, states, area_sqkm)
               VALUES (?, ?, ?, ?)""",
            (props.get("huc8"), props.get("name"),
             props.get("states"), props.get("areasqkm")),
        )
    conn.commit()
    return len(features)



# ---------- 10. Industrial contamination (EPA NPL + compiled sites) ----------

def _contam_slug(name: str) -> str:
    """Canonical site name for dedup: lowercase alnum with the trailing
    'superfund site' dropped, so compiled names ('X Superfund Site') match the
    EPA feed's bare names ('X'). Also strips a trailing 'site'."""
    s = "".join(ch for ch in (name or "").lower() if ch.isalnum())
    for suf in ("superfundsite", "site"):
        if s.endswith(suf) and len(s) > len(suf) + 3:
            s = s[: -len(suf)]
            break
    return s


def _epa_structured_description(rec) -> str:
    """Build a factual one-paragraph description for an EPA NPL site purely from
    the fields the ArcGIS feed returns (the feed's "narrative" is only a link to
    a PDF, not prose). No contaminants/health-effects are invented — those are
    left to the linked EPA profile. See instruction #4: do not fabricate."""
    name = rec.get("site_name") or "This site"
    city = rec.get("city")
    county = rec.get("county")
    status = (rec.get("status") or "").lower()
    loc = ", ".join(p for p in (city, f"{county} County" if county else None) if p)

    if "delet" in status:
        # Deletion is administrative — never render it as "clean". Generic EPA
        # fact only; no cross-reference to any state record is made here.
        listing = ("was placed on and has since been deleted from the National "
                   "Priorities List. Deletion is an administrative step — EPA "
                   "removed the site from its federal cleanup list — and does "
                   "not by itself mean all contamination is gone or the land "
                   "is unrestricted; deleted sites can remain capped, under "
                   "deed restrictions, or subject to periodic reviews")
    elif "propos" in status:
        listing = "has been proposed for the National Priorities List"
    else:
        listing = "is on the National Priorities List of federal Superfund sites"

    s = f"{name} is a federal Superfund site"
    if loc:
        s += f" in {loc}, Michigan"
    s += f". It {listing}"
    if rec.get("npl_date"):
        s += f" (listed {rec['npl_date']})"
    if rec.get("hrs_score") is not None:
        try:
            s += f", with a Hazard Ranking System score of {float(rec['hrs_score']):.2f}"
        except (TypeError, ValueError):
            pass
    s += (". Specific contaminants, the responsible parties, and current cleanup "
          "status are documented in the linked EPA site profile.")
    return s


def _insert_contam(cur, key, rec, source, name_to_fips, desc_source="narrative",
                   narrative_source="hardcoded"):
    contaminants = rec.get("contaminants") or []
    waterways = rec.get("affected_waterways") or []
    counties = rec.get("affected_counties") or []
    county = rec.get("county")
    fips = rec.get("county_fips")
    if not fips and county:
        fips = name_to_fips.get(county)
    status_class = contamination_data.normalize_status(
        rec.get("status"), bool(rec.get("npl_listed")))
    cur.execute(
        """INSERT OR REPLACE INTO contamination_sites(
             site_key, company, site_name, latitude, longitude, county,
             county_fips, city, epa_id, status, status_class, years_active,
             contaminants, description, impact_area_miles, affected_waterways,
             affected_counties, npl_listed, npl_date, hrs_score, category, source,
             desc_source, narrative_source)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (key, rec.get("company"), rec.get("site_name"),
         rec.get("lat"), rec.get("lng"), county, fips, rec.get("city"),
         rec.get("epa_id"), rec.get("status"), status_class,
         rec.get("years_active"),
         json.dumps(contaminants), rec.get("description"),
         rec.get("impact_area_miles"),
         json.dumps(waterways), json.dumps(counties),
         1 if rec.get("npl_listed") else 0, rec.get("npl_date"),
         rec.get("hrs_score"), rec.get("category", "other"), source,
         desc_source, narrative_source),
    )


def apply_curated_narratives(conn: sqlite3.Connection) -> int:
    """Write the hand-researched narratives from app/contamination_narratives.py
    onto matching sites (by EPA id). Shared by the loader and the standalone
    enrich_narratives.py so a full reload never loses enrichment.

    Attaches to a generated NPL-feed row OR a compiled row that has no narrative
    yet (several compiled sites carry only an unsourced `description`; this adds
    the sourced `narrative` + refs without clobbering any existing narrative)."""
    from .contamination_narratives import FETCHED_NARRATIVES
    cur = conn.cursor()
    applied = 0
    for epa_id, rec in FETCHED_NARRATIVES.items():
        narrative = (rec.get("narrative") or "").strip()
        if not narrative:
            continue
        refs = json.dumps(rec.get("refs") or [])
        res = cur.execute(
            """UPDATE contamination_sites
                  SET narrative = ?, narrative_refs = ?, narrative_source = 'fetched'
                WHERE epa_id = ?
                  AND (desc_source = 'generated' OR narrative IS NULL OR narrative = '')""",
            (narrative, refs, epa_id),
        )
        applied += res.rowcount
    conn.commit()
    return applied


def load_contamination_data(conn: sqlite3.Connection) -> int:
    """Load compiled contamination sites + the live EPA NPL list (deduped)."""
    log("Loading industrial contamination (compiled + EPA NPL live)...")
    cur = conn.cursor()
    cur.execute("DELETE FROM contamination_sites")
    conn.commit()

    name_to_fips = {r["name"]: r["fips"]
                    for r in conn.execute("SELECT name, fips FROM counties")}

    # --- compiled sites (rich detail) ---
    seen_epa: set[str] = set()
    seen_slug: set[str] = set()
    compiled = 0
    for src_dict in (contamination_data.MICHIGAN_INDUSTRIAL_CONTAMINATION,
                     contamination_data.PFAS_SITES):
        for key, rec in src_dict.items():
            _insert_contam(cur, key, rec, "compiled", name_to_fips,
                           narrative_source="hardcoded")
            compiled += 1
            if rec.get("epa_id"):
                seen_epa.add(rec["epa_id"].strip().upper())
            seen_slug.add(_contam_slug(rec.get("site_name")))
    conn.commit()

    # --- EPA NPL live ---
    epa_added = 0
    epa_status = "unavailable"
    try:
        raw = http_get(EPA_NPL_QUERY, timeout=90)
        payload = json.loads(raw)
        feats = payload.get("features", [])
        for f in feats:
            a = f.get("attributes", {})
            epa_id = (a.get("Site_EPA_ID") or "").strip()
            name = a.get("Site_Name") or ""
            lat, lng = a.get("Latitude"), a.get("Longitude")
            if lat is None or lng is None:
                continue
            # Skip sites already covered by a compiled record (richer detail).
            if (epa_id and epa_id.upper() in seen_epa) or _contam_slug(name) in seen_slug:
                continue
            county = (a.get("County") or "").strip()
            rec = {
                "company": None,
                "site_name": name,
                "lat": lat, "lng": lng,
                "county": county, "county_fips": name_to_fips.get(county),
                "city": a.get("City"), "epa_id": epa_id or None,
                "status": a.get("Status"),
                "npl_listed": "delet" not in (a.get("Status") or "").lower(),
                "npl_date": _epa_ms_to_iso(a.get("Listing_Date")),
                "hrs_score": a.get("Site_Score"),
                "category": "other",
            }
            # The feed's "Site_Listing_Narrative" is only an <a href> to a PDF,
            # not prose — so synthesize a factual description from the fields.
            rec["description"] = _epa_structured_description(rec)
            key = "epa_" + (epa_id or _contam_slug(name))
            _insert_contam(cur, key, rec, "EPA_SEMS_NPL", name_to_fips,
                           desc_source="generated", narrative_source=None)
            seen_slug.add(_contam_slug(name))
            epa_added += 1
        conn.commit()
        epa_status = "ok"
        log(f"  EPA NPL: {len(feats)} MI sites fetched, {epa_added} added "
            f"(rest already in compiled set)", level="ok")
    except Exception as e:
        log(f"  EPA NPL fetch failed: {e}", level="warn")

    # Re-apply the hand-researched narratives so a full reload keeps them.
    try:
        enriched = apply_curated_narratives(conn)
        if enriched:
            log(f"  applied {enriched} curated narratives", level="ok")
    except Exception as e:
        log(f"  curated-narrative apply failed: {e}", level="warn")

    total = compiled + epa_added
    record_source(
        conn, "epa_sems_npl",
        "EPA Superfund Enterprise Management System (SEMS) — NPL sites",
        "https://www.epa.gov/superfund/superfund-data-and-reports",
        epa_status, epa_added,
        f"{epa_added} EPA NPL sites merged with {compiled} compiled records "
        f"({total} total). Live ArcGIS Feature Service, State='Michigan'.",
    )
    record_source(
        conn, "egle_rrd",
        "Michigan EGLE — Remediation & Redevelopment Division (Part 201 program)",
        "https://www.michigan.gov/egle/about/organization/remediation-and-redevelopment",
        "reference", 0,
        "State-level contaminated-sites program (thousands of sites beyond the "
        "federal NPL). Bulk data IS published — a live ArcGIS layer on EGLE's "
        "open-data hub, ingested here as egle_part201 (part201_sites table); "
        "Environmental Mapper/RIDE remain the per-site document viewers.",
    )
    record_source(
        conn, "mpart",
        "Michigan PFAS Action Response Team (MPART)",
        "https://www.michigan.gov/pfasresponse/investigations",
        "compiled", sum(1 for d in (contamination_data.MICHIGAN_INDUSTRIAL_CONTAMINATION,
                                    contamination_data.PFAS_SITES)
                        for r in d.values()
                        if any("pfas" in c.lower() for c in (r.get("contaminants") or []))),
        "PFAS investigation sites; major sites compiled into the contamination layer.",
    )
    record_source(
        conn, "epa_region5",
        "EPA Region 5 — Cleanup Activities", "https://www.epa.gov/aboutepa/epa-region-5",
        "reference", 0, "Regional office overseeing Michigan Superfund cleanups.")
    conn.commit()
    log(f"  contamination sites: {total} ({compiled} compiled + {epa_added} EPA)", level="ok")
    return total


def _epa_ms_to_iso(ms) -> str | None:
    """ArcGIS returns epoch-milliseconds for date fields; format as ISO date.
    Avoids Date.now-style nondeterminism — this is a fixed stored timestamp."""
    if ms is None:
        return None
    try:
        from datetime import datetime, timezone
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).date().isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


# ---------- Landfills & waste facilities (Michigan EGLE Materials Mgmt) ----------

def _to_float(v) -> float | None:
    try:
        f = float(str(v).strip())
        return f if f == f else None      # reject NaN
    except (TypeError, ValueError):
        return None


def _title_case_county(name: str | None) -> str | None:
    return name.title() if name else None


def _build_crosslink_index(conn: sqlite3.Connection):
    """Group the app's existing TRI facilities and contamination sites by
    county_fips so each landfill only compares against local candidates."""
    tri_by_fips: dict[str, list] = {}
    for r in conn.execute(
        "SELECT facility_id, facility_name, latitude, longitude, county_fips "
        "FROM tri_facility WHERE county_fips IS NOT NULL"):
        tri_by_fips.setdefault(r["county_fips"], []).append(dict(r))

    contam_by_fips: dict[str, list] = {}
    for r in conn.execute(
        "SELECT site_key, site_name, company, status, latitude, longitude, "
        "county_fips FROM contamination_sites WHERE county_fips IS NOT NULL"):
        contam_by_fips.setdefault(r["county_fips"], []).append(dict(r))
    return tri_by_fips, contam_by_fips


def _best_crosslink(lf: dict, candidates: list, *name_fields: str):
    """Return the best-matching candidate for a landfill, or None. Matches on
    genuine shared name tokens (against the landfill's name AND operator); a
    coordinate check only rejects implausibly distant pairs — it never creates a
    match (see landfill_data for the precision-first rationale)."""
    lf_names = [lf.get("name"), lf.get("operator")]
    best, best_score, best_dist = None, 0.0, None
    for c in candidates:
        cand_names = [c.get(f) for f in name_fields]
        score = max(landfill_data.match_names(ln, cn)
                    for ln in lf_names for cn in cand_names)
        if score <= 0:
            continue
        dist = None
        if c.get("latitude") is not None and c.get("longitude") is not None:
            dist = landfill_data.haversine_km(
                lf["latitude"], lf["longitude"], c["latitude"], c["longitude"])
            if dist > landfill_data.CROSSLINK_MAX_KM:
                continue
        # Prefer the stronger name match, then the closer facility.
        better = (best is None or score > best_score
                  or (score == best_score and dist is not None
                      and (best_dist is None or dist < best_dist)))
        if better:
            best, best_score, best_dist = c, score, dist
    return best


def _tri_latest_total(conn: sqlite3.Connection, facility_id: str):
    row = conn.execute(
        "SELECT year, SUM(total_lbs) AS total FROM tri_release "
        "WHERE facility_id = ? GROUP BY year ORDER BY year DESC LIMIT 1",
        (facility_id,)).fetchone()
    if not row:
        return None, None
    return row["total"], row["year"]


def load_landfills(conn: sqlite3.Connection) -> int:
    """Load Michigan landfills & disposal-capable hazardous-waste facilities from
    EGLE's Materials Management Open Data ArcGIS service, and cross-link each to
    the app's existing TRI and Superfund/contamination records."""
    log("Loading landfills & waste facilities (Michigan EGLE Open Data)...")
    cur = conn.cursor()
    cur.execute("DELETE FROM landfill_sites")
    conn.commit()

    # EGLE writes county names without the period ("St Clair"); the counties
    # table has "St. Clair". Normalize both sides so the FIPS lookup matches.
    def _ckey(name):
        return (name or "").replace(".", "").strip().lower()
    fips_by_lname = {_ckey(name): fips
                     for fips, name in _county_fips_list(conn)}
    tri_by_fips, contam_by_fips = _build_crosslink_index(conn)

    sites: dict[str, dict] = {}      # site_key -> assembled record

    # ---- Part 115 solid-waste landfills (layer 6), grouped by facility ----
    p115_ok = False
    p115_rows = 0
    try:
        payload = json.loads(http_get(EGLE_LANDFILL_QUERY, timeout=90))
        for f in payload.get("features", []):
            a = f.get("attributes", {})
            lat = _to_float(a.get("latdeccord"))
            lng = _to_float(a.get("longdeccord"))
            if lat is None or lng is None:
                continue
            wdsid = a.get("wdsid")
            key = f"egle:{wdsid}" if wdsid else f"egle:{a.get('specificsitename')}"
            ftype = a.get("facilitytype")
            cat, tlabel = landfill_data.classify_type(ftype)
            county = _title_case_county(a.get("countyname"))
            rec = sites.get(key)
            if rec is None:
                st_class, st_label = landfill_data.classify_status(
                    a.get("disposalareastatus"))
                sites[key] = {
                    "site_key": key,
                    "program": "part115",
                    "name": (a.get("specificsitename") or a.get("legalsitename")
                             or "Solid-waste landfill").strip(),
                    "operator": (a.get("legalsitename") or "").strip() or None,
                    "category": cat,
                    "type_label": tlabel,
                    "facility_types": [ftype] if ftype else [],
                    "status_class": st_class,
                    "status_label": st_label,
                    "license_id": str(wdsid) if wdsid else None,
                    # Part 115 carries a single facility ID (the WDS ID, above);
                    # no distinct second identifier to surface.
                    "alt_id": None,
                    "alt_id_label": None,
                    "address": (a.get("addrline1") or "").strip() or None,
                    "city": (a.get("city") or "").strip().title() or None,
                    "zip": (a.get("zip") or "").strip() or None,
                    "county": county,
                    "county_fips": fips_by_lname.get(_ckey(county)),
                    "latitude": lat,
                    "longitude": lng,
                    "egle_url": (a.get("landfilllink") or "").strip() or None,
                    "federal_regulated": 0,
                    "commercial": 0,
                }
            else:
                if ftype and ftype not in rec["facility_types"]:
                    rec["facility_types"].append(ftype)
            p115_rows += 1
        p115_ok = True
        log(f"  Part 115 landfills: {p115_rows} disposal-area rows across "
            f"{len(sites)} facilities", level="ok")
    except Exception as e:                       # noqa: BLE001
        log(f"  Part 115 landfill fetch failed: {e}", level="warn")

    # Multi-area sites: keep the joined list of types and refine the label.
    for rec in sites.values():
        if len(rec["facility_types"]) > 1:
            rec["type_label"] = "; ".join(dict.fromkeys(rec["facility_types"]))

    # ---- Part 111 hazardous-waste TSDFs (layer 7): disposal-capable only ----
    p111_ok = False
    p111_count = 0
    try:
        payload = json.loads(http_get(EGLE_TSDF_QUERY, timeout=90))
        for f in payload.get("features", []):
            a = f.get("attributes", {})
            code = (a.get("FacilityType") or "").strip().upper()
            if "D" not in code:                  # keep only land-disposal TSDFs
                continue
            lat = _to_float(a.get("Latitude"))
            lng = _to_float(a.get("Longitude"))
            if lat is None or lng is None:
                continue
            sid = a.get("SiteId") or a.get("WDSId")
            wdsid = a.get("WDSId")
            key = f"tsdf:{sid}"
            county = _title_case_county(a.get("County"))
            commercial = 1 if "accepts" in (a.get("CommercialFacility") or "").lower() \
                and "does not" not in (a.get("CommercialFacility") or "").lower() else 0
            sites[key] = {
                "site_key": key,
                "program": "part111",
                "name": (a.get("SiteSpecificName") or a.get("LegalName")
                         or "Hazardous-waste facility").strip(),
                "operator": (a.get("LegalName") or "").strip() or None,
                "category": "hazardous",
                "type_label": "Hazardous waste — "
                              + landfill_data.tsdf_type_label(code).lower(),
                "facility_types": [landfill_data.tsdf_type_label(code)],
                "status_class": "active",
                "status_label": "Active (Part 111 licensed)",
                "license_id": str(sid) if sid else None,
                # The Part 111 layer carries TWO identifiers: the EPA/RCRA handler
                # ID (SiteId, used above as license_id) and EGLE's internal Waste
                # Data System ID (WDSId). EGLE's records center asks for a facility
                # ID, so expose the EGLE-native WDS ID as an additional field when
                # it's genuinely a second, distinct identifier.
                "alt_id": (str(wdsid) if wdsid and str(wdsid) != str(sid) else None),
                "alt_id_label": ("EGLE Waste Data System (WDS) ID"
                                 if wdsid and str(wdsid) != str(sid) else None),
                "address": (a.get("Address") or "").strip() or None,
                "city": (a.get("City") or "").strip().title() or None,
                "zip": None,
                "county": county,
                "county_fips": fips_by_lname.get(_ckey(county)),
                "latitude": lat,
                "longitude": lng,
                "egle_url": (a.get("Hyperlink") or "").strip() or None,
                "federal_regulated": 1 if a.get("FederallyRegulatedTSD") in (-1, 1) else 0,
                "commercial": commercial,
            }
            p111_count += 1
        p111_ok = True
        log(f"  Part 111 TSDFs (disposal-capable): {p111_count}", level="ok")
    except Exception as e:                       # noqa: BLE001
        log(f"  Part 111 TSDF fetch failed: {e}", level="warn")

    # ---- cross-link to TRI + contamination, then insert ----
    tri_links = contam_links = 0
    for rec in sites.values():
        fips = rec["county_fips"]
        tri = _best_crosslink(rec, tri_by_fips.get(fips, []), "facility_name") if fips else None
        if tri:
            total, year = _tri_latest_total(conn, tri["facility_id"])
            rec["tri_facility_id"] = tri["facility_id"]
            rec["tri_total_lbs"] = total
            rec["tri_year"] = year
            tri_links += 1
        cs = _best_crosslink(rec, contam_by_fips.get(fips, []),
                             "site_name", "company") if fips else None
        if cs:
            rec["contam_site_key"] = cs["site_key"]
            rec["contam_status"] = cs.get("status")
            contam_links += 1

    for rec in sites.values():
        cur.execute(
            """INSERT OR REPLACE INTO landfill_sites(
                 site_key, program, name, operator, category, type_label,
                 facility_types, status_class, status_label, license_id,
                 alt_id, alt_id_label, address,
                 city, zip, county, county_fips, latitude, longitude, egle_url,
                 federal_regulated, commercial, tri_facility_id, tri_total_lbs,
                 tri_year, contam_site_key, contam_status, source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (rec["site_key"], rec["program"], rec["name"], rec.get("operator"),
             rec["category"], rec["type_label"],
             json.dumps(rec["facility_types"]), rec["status_class"],
             rec["status_label"], rec.get("license_id"),
             rec.get("alt_id"), rec.get("alt_id_label"), rec.get("address"),
             rec.get("city"), rec.get("zip"), rec.get("county"),
             rec.get("county_fips"), rec["latitude"], rec["longitude"],
             rec.get("egle_url"), rec.get("federal_regulated", 0),
             rec.get("commercial", 0), rec.get("tri_facility_id"),
             rec.get("tri_total_lbs"), rec.get("tri_year"),
             rec.get("contam_site_key"), rec.get("contam_status"), "EGLE_MMD"),
        )
    conn.commit()

    total = len(sites)
    status = "ok" if (p115_ok and total) else ("partial" if total else "unavailable")
    log(f"  landfills: {total} facilities "
        f"({tri_links} TRI cross-links, {contam_links} contamination cross-links)",
        level="ok" if total else "warn")
    record_source(
        conn, "egle_landfills",
        "Michigan EGLE — Part 115 landfills & Part 111 hazardous-waste facilities",
        "https://www.michigan.gov/egle/about/organization/materials-management/"
        "solid-waste/solid-waste-disposal-areas",
        status, total,
        f"{total} facilities from EGLE Materials Management Open Data (live "
        f"ArcGIS): active/accepting Part 115 solid-waste landfills + "
        f"disposal-capable Part 111 hazardous-waste TSDFs. Active-only — closed / "
        f"pre-regulation landfills are not in this feed. Monitoring results are "
        f"FOIA-only.",
    )
    # Secondary sources referenced in the overlay (context; not per-facility joined).
    record_source(
        conn, "egle_materials_mgmt",
        "Michigan EGLE — Materials Management Division (solid-waste disposal areas)",
        "https://www.michigan.gov/egle/about/organization/materials-management/"
        "solid-waste/solid-waste-disposal-areas",
        "reference", 0,
        "Searchable list + interactive map of Type II / Type III disposal areas; "
        "annual solid-waste reports. Source of the Part 115 facility layer.",
    )
    record_source(
        conn, "epa_lmop",
        "EPA Landfill Methane Outreach Program (LMOP) — landfill gas database",
        "https://www.epa.gov/lmop/landfill-technical-data",
        "reference", 0,
        "National landfill methane generation / gas-collection & energy-project "
        "data. Published as a bulk database (not a per-facility API); referenced "
        "for landfill-gas context, not joined per facility.",
    )
    record_source(
        conn, "epa_rcrainfo",
        "EPA RCRAInfo / Envirofacts — hazardous-waste handlers (RCRA Subtitle C)",
        "https://enviro.epa.gov/envirofacts/rcrainfo/search",
        "reference", 0,
        "Federal hazardous-waste facility system behind the Part 111 TSDFs. "
        "The mapped disposal facilities come from EGLE's state layer.",
    )
    return total


# ---------- EPA ECHO enforcement & compliance (All-Data REST) ----------
#
# One row per Michigan regulated facility from EPA's Enforcement and Compliance
# History Online, pulled via the recommended REST pattern (get_facilities builds
# the MI-filtered query + returns a QueryID; get_download streams the whole result
# set as one CSV with only the columns we ask for). Every column name is resolved
# against ECHO's live metadata dictionary at run time — nothing is hardcoded — and
# the CSV is parsed by ObjectName header (ECHO returns columns in its own order).

def _echo_resolve_columns() -> tuple[str, dict]:
    """Resolve the configured ECHO_COLUMNS (given as ColumnNames) against ECHO's
    LIVE metadata dictionary into (qcolumns string of ColumnIDs, {ColumnName:
    ObjectName}). Raises if any configured name is absent from the live dictionary
    — we never assume a column id or name."""
    meta = json.loads(http_get(ECHO_METADATA_URL, timeout=60))
    cols = meta.get("Results", {}).get("ResultColumns", [])
    by_name = {c.get("ColumnName"): c for c in cols}
    missing = [n for n in ECHO_COLUMNS if n not in by_name]
    if missing:
        raise RuntimeError("ECHO metadata missing expected column(s): "
                           + ", ".join(missing))
    ids = [str(by_name[n]["ColumnID"]) for n in ECHO_COLUMNS]
    objname = {n: by_name[n]["ObjectName"] for n in ECHO_COLUMNS}
    return ",".join(ids), objname


def _echo_int(v):
    v = (v or "").strip()
    if not v:
        return None
    try:
        return int(float(v))
    except ValueError:
        return None


def _echo_money(v):
    """'$324,718,690' -> 324718690.0; blank -> None. The raw string is preserved
    verbatim in total_penalties — this is only a derived numeric convenience."""
    if not v:
        return None
    s = re.sub(r"[^0-9.]", "", v)
    try:
        return float(s) if s not in ("", ".") else None
    except ValueError:
        return None


def _echo_county_fips(conn):
    """Return (norm, {norm(county): fips}). Tolerates EPA's bare 'KEWEENAW' and
    'KEWEENAW COUNTY' spellings and the counties table's 'St. Clair'."""
    def norm(name):
        s = (name or "").replace(".", "").strip().lower()
        if s.endswith(" county"):
            s = s[:-7]
        return s.strip()
    return norm, {norm(name): fips for fips, name in _county_fips_list(conn)}


def load_echo(conn: sqlite3.Connection) -> int:
    """Load Michigan EPA ECHO enforcement/compliance facilities via the All-Data
    REST service and ID-join each to our TRI / Superfund / Part-111 landfill
    records (exact ID match only — never name matching)."""
    log("Loading EPA ECHO enforcement & compliance (Michigan, All-Data REST)...")

    def _bail(msg: str) -> int:
        log(f"  ECHO {msg}; keeping existing data", level="warn")
        record_source(conn, "epa_echo",
                      "EPA ECHO — enforcement & compliance (CAA/CWA/RCRA/SDWA)",
                      "https://echo.epa.gov/", "unavailable", 0, msg)
        return 0

    try:
        qcolumns, obj = _echo_resolve_columns()
    except Exception as e:                            # noqa: BLE001
        return _bail(f"metadata fetch failed: {e}")

    # get_facilities builds the MI query and returns summary counts + a QueryID.
    try:
        summ = json.loads(http_get(
            f"{ECHO_GET_FACILITIES_URL}?output=JSON&p_st={ECHO_STATE}",
            timeout=120)).get("Results", {})
        qid = summ.get("QueryID")
        expected = _echo_int(summ.get("QueryRows"))
        if not qid:
            raise RuntimeError(f"no QueryID ({summ.get('Message')})")
    except Exception as e:                            # noqa: BLE001
        return _bail(f"get_facilities failed: {e}")

    # get_download streams the whole result set as one CSV (selected columns only).
    try:
        raw = http_get(f"{ECHO_GET_DOWNLOAD_URL}?qid={qid}&qcolumns={qcolumns}",
                       timeout=300).decode("utf-8-sig", "replace")
    except Exception as e:                            # noqa: BLE001
        return _bail(f"get_download failed: {e}")

    reader = csv.DictReader(io.StringIO(raw))
    miss = {obj[n] for n in ECHO_COLUMNS} - set(reader.fieldnames or [])
    if miss:
        log(f"  ECHO CSV missing expected header(s): {sorted(miss)}", level="warn")

    # Exact-ID join indexes from our existing records. Part 111 TSDFs only — Part
    # 115 solid-waste landfills carry no FRS/RCRA ID, so they are never joined.
    tri_set = {r[0] for r in conn.execute(
        "SELECT facility_id FROM tri_facility WHERE facility_id IS NOT NULL")}
    sems_set = {r[0] for r in conn.execute(
        "SELECT epa_id FROM contamination_sites "
        "WHERE epa_id IS NOT NULL AND epa_id != ''")}
    rcra_set = {r[0] for r in conn.execute(
        "SELECT license_id FROM landfill_sites "
        "WHERE program='part111' AND license_id IS NOT NULL AND license_id != ''")}
    # PWSIDs are compared as exact 9-character strings. A facility with no
    # SDWA_IDS simply has no water-system link; names are never consulted.
    pws_set = {r[0] for r in conn.execute("SELECT pwsid FROM sdwis_water_systems")}

    norm_county, fips_by_county = _echo_county_fips(conn)

    def g(row, name):
        return (row.get(obj[name]) or "").strip() or None

    def matched(raw_ids, idset):
        if not raw_ids:
            return None
        hits = [t for t in raw_ids.split() if t in idset]
        return " ".join(hits) if hits else None

    cur = conn.cursor()
    cur.execute("DELETE FROM echo_facilities")
    rows = tri_j = sems_j = rcra_j = sdwa_j = 0
    for row in reader:
        reg = g(row, "REGISTRY_ID")
        if not reg:
            continue
        tri_ids, sems_ids, rcra_ids = (g(row, "TRI_IDS"), g(row, "SEMS_IDS"),
                                       g(row, "RCRA_IDS"))
        m_tri = matched(tri_ids, tri_set)
        m_sems = matched(sems_ids, sems_set)
        m_rcra = matched(rcra_ids, rcra_set)
        sdwa_ids = g(row, "SDWA_IDS")
        m_sdwa = matched(sdwa_ids, pws_set)
        sdwa_j += 1 if m_sdwa else 0
        tri_j += 1 if m_tri else 0
        sems_j += 1 if m_sems else 0
        rcra_j += 1 if m_rcra else 0
        county = g(row, "FAC_COUNTY")
        total_pen = g(row, "FAC_TOTAL_PENALTIES")
        cur.execute(
            """INSERT OR REPLACE INTO echo_facilities(
                 registry_id, facility_name, street, city, state, zip, county,
                 county_fips, latitude, longitude,
                 compliance_status, caa_compliance_status, cwa_compliance_status,
                 rcra_compliance_status, sdwa_compliance_status,
                 snc_flag, caa_hpv_flag, programs_with_snc,
                 inspection_count, date_last_inspection, days_last_inspection,
                 penalty_count, total_penalties, total_penalties_usd, date_last_penalty,
                 formal_action_count, caa_formal_action_count, cwa_formal_action_count,
                 rcra_formal_action_count, sdwa_formal_action_count,
                 qtrs_with_nc, compliance_history_3yr,
                 tri_ids, sems_ids, rcra_ids, npdes_ids, sdwa_ids,
                 matched_tri_ids, matched_sems_ids, matched_rcra_ids,
                 matched_sdwa_ids, source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (reg, g(row, "FAC_NAME"), g(row, "FAC_STREET"), g(row, "FAC_CITY"),
             g(row, "FAC_STATE"), g(row, "FAC_ZIP"), county,
             fips_by_county.get(norm_county(county)),
             _to_float(g(row, "FAC_LAT")), _to_float(g(row, "FAC_LONG")),
             g(row, "FAC_COMPLIANCE_STATUS"), g(row, "CAA_COMPLIANCE_STATUS"),
             g(row, "CWA_COMPLIANCE_STATUS"), g(row, "RCRA_COMPLIANCE_STATUS"),
             g(row, "SDWA_COMPLIANCE_STATUS"),
             g(row, "FAC_SNC_FLG"), g(row, "CAA_HPV_FLAG"),
             g(row, "FAC_PROGRAMS_WITH_SNC"),
             _echo_int(g(row, "FAC_INSPECTION_COUNT")),
             g(row, "FAC_DATE_LAST_INSPECTION"),
             _echo_int(g(row, "FAC_DAYS_LAST_INSPECTION")),
             _echo_int(g(row, "FAC_PENALTY_COUNT")), total_pen,
             _echo_money(total_pen), g(row, "FAC_DATE_LAST_PENALTY"),
             _echo_int(g(row, "FAC_FORMAL_ACTION_COUNT")),
             _echo_int(g(row, "CAA_FORMAL_ACTION_COUNT")),
             _echo_int(g(row, "CWA_FORMAL_ACTION_COUNT")),
             _echo_int(g(row, "RCRA_FORMAL_ACTION_COUNT")),
             _echo_int(g(row, "SDWA_FORMAL_ACTION_COUNT")),
             _echo_int(g(row, "FAC_QTRS_WITH_NC")),
             g(row, "FAC_3YR_COMPLIANCE_HISTORY"),
             tri_ids, sems_ids, rcra_ids, g(row, "NPDES_IDS"), sdwa_ids,
             m_tri, m_sems, m_rcra, m_sdwa, "EPA_ECHO"),
        )
        rows += 1
    conn.commit()

    if expected and rows < expected * 0.9:
        log(f"  WARNING: parsed {rows:,} rows but get_facilities reported "
            f"{expected:,} — possible truncated download", level="warn")
    log(f"  ECHO: {rows:,} MI facilities "
        f"({tri_j} TRI, {sems_j} Superfund, {rcra_j} Part-111, "
        f"{sdwa_j} SDWIS water-system ID matches)",
        level="ok" if rows else "warn")
    record_source(
        conn, "epa_echo",
        "EPA ECHO — enforcement & compliance (CAA/CWA/RCRA/SDWA)",
        "https://echo.epa.gov/",
        "ok" if rows else "unavailable", rows,
        f"{rows:,} Michigan facilities via ECHO All-Data REST "
        f"(get_facilities -> get_download). Compliance history = trailing 12 "
        f"federal-fiscal quarters (~3 yrs); ECHO refreshes weekly except SDWA "
        f"(quarterly) and lags source databases by up to 3 months. Status strings "
        f"stored verbatim; violation flags are alleged, not adjudicated; data "
        f"quality prior to Nov 2000 is 'unknown' per EPA.",
    )
    return rows


# ---------- EPA SDWIS — public water systems, violations, enforcement ----------
#
# Envirofacts REST, no key. Everything is keyed on the 9-character PWSID, held as
# TEXT end to end. violation_id / enforcement_id are unique only within a PWSID.
# See the SDWIS block in config.py for why Michigan is selected by primacy agency
# and not by STATE_CODE.

SDWIS_TITLE = "EPA Safe Drinking Water Information System (SDWIS)"
SDWIS_URL = "https://data.epa.gov/efservice/"


def _sdwis_get(path: str, *, attempts: int = 4):
    last = None
    for i in range(attempts):
        try:
            return json.loads(http_get(f"{SDWIS_BASE}/{path}", timeout=300))
        except Exception as e:                        # noqa: BLE001
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"SDWIS {path}: {last}")


def _sdwis_fetch(table: str, column: str, op: str, value: str,
                 key: tuple[str, ...]) -> list[dict]:
    """Page a whole filtered SDWIS table and prove the result is complete.

    Envirofacts pages by row offset with no stable ordering guarantee, so the
    pull is checked two ways before it is trusted: the row total must equal the
    service's own COUNT for the same filter, and `key` must be unique across the
    rows (a page boundary that shifted mid-pull shows up as a duplicate key and
    a missing row). Either failure raises, which leaves the live data in place.
    """
    flt = f"{table}/{column}/{op}/{value}"
    body = _sdwis_get(f"{flt}/COUNT/JSON")
    if not (isinstance(body, list) and body and "TOTALQUERYRESULTS" in body[0]):
        raise RuntimeError(f"SDWIS {flt}: unexpected COUNT response {str(body)[:200]}")
    expected = int(body[0]["TOTALQUERYRESULTS"])
    rows: list[dict] = []
    start = 0
    while start < expected:
        page = _sdwis_get(f"{flt}/ROWS/{start}:{start + SDWIS_PAGE_ROWS - 1}/JSON")
        if not isinstance(page, list):
            raise RuntimeError(f"SDWIS {flt}: {str(page)[:200]}")
        if not page:
            break
        rows.extend(page)
        start += SDWIS_PAGE_ROWS
    if len(rows) != expected:
        raise RuntimeError(f"SDWIS {flt}: got {len(rows):,} rows, COUNT says {expected:,}")
    if len({tuple(r.get(k) for k in key) for r in rows}) != len(rows):
        raise RuntimeError(f"SDWIS {flt}: duplicate {key} — paging was not stable")
    log(f"  SDWIS {flt}: {len(rows):,} rows")
    return rows


def _sdwis_date(v) -> str | None:
    """'2019-02-15 00:00:00' -> '2019-02-15'. Kept as published, even when odd."""
    return str(v)[:10] if v else None


def _sdwis_pwsid(v) -> str:
    """PWSIDs are identifiers, not numbers: require the exact 9-character text
    form rather than coercing anything (an int would have lost a leading zero)."""
    if not isinstance(v, str) or len(v) != 9:
        raise RuntimeError(f"SDWIS returned a malformed PWSID: {v!r}")
    return v


def load_sdwis(conn: sqlite3.Connection) -> int:
    """Load Michigan public water systems, their served-area display text,
    violations, enforcement actions and EPA's code descriptions from SDWIS."""
    log("Loading EPA SDWIS public water systems + violations (Envirofacts REST)...")
    mi, tribal_p = SDWIS_STATE_PREFIX, SDWIS_TRIBAL_PRIMACY

    systems = _sdwis_fetch("WATER_SYSTEM", "PWSID", "BEGINNING", mi, ("pwsid",))
    for r in systems:
        r["_basis"] = "state_primacy"
    # Region 5 tribal systems span MI/WI/MN; keep those administered from Michigan.
    tribal = [r for r in _sdwis_fetch("WATER_SYSTEM", "PRIMACY_AGENCY_CODE", "=",
                                      tribal_p, ("pwsid",))
              if r.get("state_code") == SDWIS_TRIBAL_ADDRESS_STATE]
    for r in tribal:
        r["_basis"] = "tribal_admin_address"
    systems += tribal
    keep = {_sdwis_pwsid(r["pwsid"]) for r in systems}
    if len(keep) != len(systems):
        raise RuntimeError("SDWIS: a PWSID appears in both the state and tribal pulls")

    def both(table, key):
        """A child table for the Michigan systems: all MI-prefixed rows plus the
        Region 5 rows that belong to a selected tribal system."""
        rows = _sdwis_fetch(table, "PWSID", "BEGINNING", mi, key)
        rows += [r for r in _sdwis_fetch(table, "PWSID", "BEGINNING", tribal_p, key)
                 if r["pwsid"] in keep]
        orphans = {r["pwsid"] for r in rows} - keep
        if orphans:
            log(f"  SDWIS {table}: dropping rows for {len(orphans)} PWSID(s) with no "
                f"WATER_SYSTEM record (e.g. {sorted(orphans)[:3]})", level="warn")
            rows = [r for r in rows if r["pwsid"] in keep]
        return rows

    areas = both("GEOGRAPHIC_AREA", ("pwsid",))
    viols = both("VIOLATION", ("pwsid", "violation_id"))
    enfs = both("ENFORCEMENT_ACTION", ("pwsid", "enforcement_id"))
    links = both("VIOLATION_ENF_ASSOC", ("pwsid", "violation_id", "enforcement_id"))
    refs = _sdwis_get("REF_CODE_VALUE/ROWS/0:19999/JSON")
    if not isinstance(refs, list) or len(refs) < 500:
        raise RuntimeError("SDWIS REF_CODE_VALUE: unexpected response")
    quarters = sorted({r["submissionyearquarter"] for r in links
                       if r.get("submissionyearquarter")})
    # VIOLATION_ENF_ASSOC reaches further back than the two tables it links:
    # most of its rows name a violation or an action that Envirofacts does not
    # publish at all. A link with a missing end can never be shown, so keep only
    # links whose violation AND action were both loaded (matched with the PWSID).
    viol_keys = {(r["pwsid"], str(r["violation_id"])) for r in viols}
    enf_keys = {(r["pwsid"], str(r["enforcement_id"])) for r in enfs}
    links_published = len(links)
    links = [r for r in links
             if (r["pwsid"], str(r["violation_id"])) in viol_keys
             and (r["pwsid"], str(r["enforcement_id"])) in enf_keys]
    log(f"  SDWIS: kept {len(links):,} of {links_published:,} violation-enforcement "
        f"links (the rest reference records SDWIS does not publish)")

    cur = conn.cursor()
    for t in ("sdwis_violation_enforcement", "sdwis_enforcement_actions",
              "sdwis_violations", "sdwis_geographic_areas", "sdwis_water_systems",
              "sdwis_ref_codes"):
        cur.execute(f"DELETE FROM {t}")
    cur.executemany(
        """INSERT INTO sdwis_water_systems(
             pwsid, pws_name, pws_type_code, pws_activity_code, pws_deactivation_date,
             population_served_count, service_connections_count, primary_source_code,
             gw_sw_code, owner_type_code, is_wholesaler_ind, is_school_or_daycare_ind,
             source_water_protection_code, primacy_agency_code, primacy_type,
             is_tribal, mi_basis, admin_state_code)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(r["pwsid"], r.get("pws_name"), r.get("pws_type_code"),
          r.get("pws_activity_code"), _sdwis_date(r.get("pws_deactivation_date")),
          r.get("population_served_count"), r.get("service_connections_count"),
          r.get("primary_source_code"), r.get("gw_sw_code"), r.get("owner_type_code"),
          r.get("is_wholesaler_ind"), r.get("is_school_or_daycare_ind"),
          r.get("source_water_protection_code"), r.get("primacy_agency_code"),
          r.get("primacy_type"), 1 if r["_basis"] != "state_primacy" else 0,
          r["_basis"], r.get("state_code")) for r in systems])
    cur.executemany(
        "INSERT INTO sdwis_geographic_areas(pwsid, area_type_code, city_served, "
        "county_served, zip_code_served, state_served, tribal_code, ansi_entity_code) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(r["pwsid"], r.get("area_type_code"), r.get("city_served"),
          r.get("county_served"), r.get("zip_code_served"), r.get("state_served"),
          r.get("tribal_code"), r.get("ansi_entity_code")) for r in areas])
    cur.executemany(
        """INSERT INTO sdwis_violations(
             pwsid, violation_id, facility_id, violation_code, violation_category_code,
             is_health_based_ind, contaminant_code, rule_code, rule_group_code,
             rule_family_code, compliance_status_code, is_major_viol_ind,
             severity_ind_cnt, viol_measure, unit_of_measure, state_mcl,
             compl_per_begin_date, compl_per_end_date, rtc_date, rtc_enforcement_id,
             latest_enforcement_id, public_notification_tier, originator_code)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(r["pwsid"], str(r["violation_id"]), r.get("facility_id"),
          r.get("violation_code"), r.get("violation_category_code"),
          r.get("is_health_based_ind"), r.get("contaminant_code"), r.get("rule_code"),
          r.get("rule_group_code"), r.get("rule_family_code"),
          r.get("compliance_status_code"), r.get("is_major_viol_ind"),
          r.get("severity_ind_cnt"), r.get("viol_measure"), r.get("unit_of_measure"),
          r.get("state_mcl"), _sdwis_date(r.get("compl_per_begin_date")),
          _sdwis_date(r.get("compl_per_end_date")), _sdwis_date(r.get("rtc_date")),
          r.get("rtc_enforcement_id"), r.get("latest_enforcement_id"),
          r.get("public_notification_tier"), r.get("originator_code")) for r in viols])
    cur.executemany(
        "INSERT INTO sdwis_enforcement_actions(pwsid, enforcement_id, enforcement_date, "
        "enforcement_action_type_code, originator_code, enforcement_comment_text) "
        "VALUES (?,?,?,?,?,?)",
        [(r["pwsid"], str(r["enforcement_id"]), _sdwis_date(r.get("enforcement_date")),
          r.get("enforcement_action_type_code"), r.get("originator_code"),
          r.get("enforcement_comment_text")) for r in enfs])
    cur.executemany(
        "INSERT INTO sdwis_violation_enforcement(pwsid, violation_id, enforcement_id) "
        "VALUES (?,?,?)",
        [(r["pwsid"], str(r["violation_id"]), str(r["enforcement_id"])) for r in links])
    cur.executemany(
        "INSERT OR REPLACE INTO sdwis_ref_codes(value_type, value_code, "
        "value_description) VALUES (?,?,?)",
        [(r.get("value_type"), r.get("value_code"), r.get("value_description"))
         for r in refs if r.get("value_type") and r.get("value_code") is not None])
    conn.commit()

    active = sum(1 for r in systems if r.get("pws_activity_code") == "A")
    n_trib = len(tribal)
    asof = f"SDWIS submission quarter {quarters[-1]}" if quarters else \
        "SDWIS submission quarter not reported"
    log(f"  SDWIS: {len(systems):,} systems ({active:,} active, {n_trib} tribal), "
        f"{len(viols):,} violations, {len(enfs):,} enforcement actions, "
        f"{len(links):,} violation-enforcement links — {asof}", level="ok")
    record_source(
        conn, "epa_sdwis", SDWIS_TITLE, SDWIS_URL, "ok", len(systems),
        f"{len(systems):,} Michigan public water systems ({active:,} active; "
        f"{n_trib} tribal systems regulated by EPA Region 5), {len(viols):,} "
        f"violations and {len(enfs):,} enforcement actions via the Envirofacts "
        f"REST API ({asof}). READ THIS AS A LAGGING RECORD: SDWIS is updated "
        f"quarterly and a violation typically appears 4-5 months after it "
        f"occurs, so a system showing no open violation may still have a recent "
        f"one that has not been reported yet. Violations are as reported by the "
        f"state and are not adjudicated findings; most are monitoring/reporting "
        f"lapses rather than contaminant exceedances (see the health-based "
        f"flag). Enforcement history is partial: EPA publishes links to "
        f"{links_published - len(links):,} older violation/action pairs whose "
        f"records it does not serve, so those are not shown. Systems are identified by federal PWSID; SDWIS holds no "
        f"coordinates for them, and the cities/counties served are free text "
        f"shown as-is.",
    )
    return len(systems)


# ---------- EPA Community Water System Service Area Boundaries ----------

def _sab_query(params: dict, *, attempts: int = 4) -> dict:
    last = None
    for i in range(attempts):
        try:
            d = json.loads(http_get(
                f"{SAB_LAYER}/query?{urllib.parse.urlencode(params)}", timeout=180))
            if "error" in d:
                raise RuntimeError(str(d["error"]))
            return d
        except Exception as e:                        # noqa: BLE001
            last = e
            time.sleep(4 * (i + 1))
    raise RuntimeError(f"EPA service areas query failed: {last}")


class _HttpRangeFile(io.RawIOBase):
    """A read-only, seekable view of a remote file using HTTP range requests, so
    zipfile can read one small member of a very large archive."""

    def __init__(self, url: str):
        self.url, self.pos, self.transferred = url, 0, 0
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            self.size = int(r.headers["Content-Length"])
            self.last_modified = r.headers.get("Last-Modified")
            if (r.headers.get("Accept-Ranges") or "").lower() == "none":
                raise RuntimeError("server does not support range requests")

    def seekable(self): return True
    def readable(self): return True
    def tell(self): return self.pos

    def seek(self, offset, whence=0):
        self.pos = offset if whence == 0 else self.pos + offset if whence == 1 else self.size + offset
        return self.pos

    def readinto(self, b):
        if self.pos >= self.size or not len(b):
            return 0
        end = min(self.size, self.pos + len(b)) - 1
        req = urllib.request.Request(self.url, headers={
            "Range": f"bytes={self.pos}-{end}", "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=120) as r:
            if r.status != 206:
                raise RuntimeError(f"expected a partial response, got HTTP {r.status}")
            data = r.read()
        b[:len(data)] = data
        self.pos += len(data)
        self.transferred += len(data)
        return len(data)


def load_sdwa_ref_codes_echo(conn: sqlite3.Connection) -> int:
    """EPA's reference-code descriptions from ECHO's SDWA bulk download, stored
    verbatim. Reads one CSV out of the ~560 MB zip without downloading the zip."""
    log("Loading EPA SDWA reference codes (ECHO bulk download, one file by range request)...")
    remote = _HttpRangeFile(SDWA_REF_ZIP_URL)
    with zipfile.ZipFile(io.BufferedReader(remote, 1 << 20)) as z:
        names = [n for n in z.namelist() if n.split("/")[-1] == SDWA_REF_MEMBER]
        if not names:
            raise RuntimeError(f"{SDWA_REF_MEMBER} not found in {SDWA_REF_ZIP_URL}")
        text = z.read(names[0]).decode("utf-8-sig")
    file_date = None
    if remote.last_modified:
        try:
            file_date = datetime.strptime(remote.last_modified, "%a, %d %b %Y %H:%M:%S %Z").date().isoformat()
        except ValueError:
            file_date = None
    rows = [(r["VALUE_TYPE"], r["VALUE_CODE"], r["VALUE_DESCRIPTION"], file_date)
            for r in csv.DictReader(io.StringIO(text, newline=""))
            if r.get("VALUE_TYPE") and r.get("VALUE_CODE") not in (None, "")]
    cur = conn.cursor()
    cur.execute("DELETE FROM sdwa_ref_codes_echo")
    cur.executemany("INSERT OR REPLACE INTO sdwa_ref_codes_echo(value_type, value_code, "
                    "value_description, source_file_date) VALUES (?,?,?,?)", rows)
    conn.commit()
    n = cur.execute("SELECT COUNT(*) FROM sdwa_ref_codes_echo").fetchone()[0]
    log(f"  SDWA reference codes: {n:,} descriptions (file dated {file_date}; "
        f"{remote.transferred / 1e6:.1f} MB transferred of {remote.size / 1e6:.0f} MB)", level="ok")
    record_source(
        conn, "epa_sdwa_ref_codes", "EPA ECHO — SDWA reference code descriptions",
        SDWA_REF_SUMMARY_URL, "ok", n,
        f"{n:,} code descriptions from SDWA_REF_CODE_VALUES.csv in EPA's ECHO SDWA bulk download "
        f"(file dated {file_date}). Used to name drinking-water violation, contaminant and rule "
        f"codes; it describes codes that the Envirofacts reference table leaves blank. EPA refreshes "
        f"the download quarterly.",
    )
    return n


def _sab_vertices(geom: dict) -> int:
    polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
    return sum(len(ring) for poly in polys for ring in poly)


def load_sab_service_areas(conn: sqlite3.Connection) -> int:
    """Load EPA's service area polygon for every Michigan community water system.

    Selection is by PWSID only: every 'MI…' PWSID, plus the tribal PWSIDs already
    in sdwis_water_systems. Provenance fields are stored verbatim. Overlapping
    polygons are stored as published. Geometry work needs shapely, which only this
    loader uses - the web app never imports it."""
    log("Loading EPA community water system service area boundaries...")
    try:
        import shapely
        from shapely.geometry import shape
        from shapely.validation import explain_validity
    except ImportError as e:
        raise RuntimeError("the service-area loader needs shapely: pip install shapely") from e

    cur = conn.cursor()
    tribal = [r[0] for r in cur.execute(
        "SELECT pwsid FROM sdwis_water_systems WHERE is_tribal = 1 ORDER BY pwsid")]
    if not cur.execute("SELECT 1 FROM sdwis_water_systems LIMIT 1").fetchone():
        raise RuntimeError("service areas: sdwis_water_systems is empty; load SDWIS first")
    for p in tribal:
        if not re.fullmatch(r"[0-9A-Z]{9}", p):
            raise RuntimeError(f"service areas: unexpected tribal PWSID {p!r}")
    where = f"PWSID LIKE '{SDWIS_STATE_PREFIX}%'"
    if tribal:
        where += " OR PWSID IN (" + ",".join(f"'{p}'" for p in tribal) + ")"

    meta = json.loads(http_get(f"{SAB_LAYER}?f=json", timeout=120))
    edit_date = _epoch_ms_to_iso((meta.get("editingInfo") or {}).get("dataLastEditDate"))
    expected = _sab_query({"where": where, "returnCountOnly": "true", "f": "json"})["count"]
    ids = sorted(_sab_query({"where": where, "returnIdsOnly": "true", "f": "json"})["objectIds"] or [])
    feats = []
    for i in range(0, len(ids), SAB_PAGE):
        d = _sab_query({"objectIds": ",".join(map(str, ids[i:i + SAB_PAGE])),
                        "outFields": "*", "outSR": 4326, "f": "geojson"})
        feats += d.get("features", [])
    pw = [f["properties"]["PWSID"] for f in feats]
    if len(feats) != expected or len(set(pw)) != len(pw):
        raise RuntimeError(f"service areas: pulled {len(feats)} features ({len(set(pw))} "
                           f"distinct PWSIDs) but the service counts {expected}")
    bad = [p for p in pw if not isinstance(p, str) or len(p) != 9]
    if bad:
        raise RuntimeError(f"service areas: PWSIDs that are not 9 characters: {bad[:5]}")

    # Michigan county land, for the two location flags.
    gj = json.loads(GEOJSON_PATH.read_text(encoding="utf-8"))
    counties = [(f["properties"]["name"], shapely.make_valid(shape(f["geometry"])))
                for f in gj["features"]]
    land = shapely.unary_union([g for _, g in counties])
    county_names = {re.sub(r"\.", "", n.upper()) for n, _ in counties}
    norm = lambda s: re.sub(r"\s+COUNTY$", "", s.upper().replace(".", "").replace("SAINT ", "ST ")).strip()
    served = {}
    for p, c in cur.execute("SELECT pwsid, county_served FROM sdwis_geographic_areas "
                            "WHERE county_served IS NOT NULL"):
        for part in c.split(","):
            if norm(part) in county_names:
                served.setdefault(p, set()).add(norm(part))

    rows, n = [], {"valid": 0, "repaired": 0, "invalid_excluded": 0}
    for f in feats:
        a, src = f["properties"], f["geometry"]
        pwsid = a["PWSID"]
        g = shape(src) if src else None
        status, note, stored = "valid", None, None
        if g is None or g.is_empty:
            status, note = "invalid_excluded", "EPA published no geometry for this system."
        elif not g.is_valid:
            # Every invalid polygon seen so far is "nested shells": the service's
            # GeoJSON output writes a hole as a separate filled part. Rebuilding
            # from the linework restores the holes. The repair is accepted only
            # if it reproduces EPA's own recorded area; otherwise the geometry is
            # left out rather than guessed at.
            why = re.sub(r"\[.*", "", explain_validity(g)).strip()
            fixed = shapely.make_valid(g)
            if fixed.geom_type == "GeometryCollection":
                fixed = shapely.unary_union([p for p in fixed.geoms
                                             if p.geom_type in ("Polygon", "MultiPolygon")])
            epa_area = a.get("Shape__Area")
            rel = abs(fixed.area - epa_area) / epa_area if epa_area else None
            if rel is not None and rel < 1e-6 and fixed.is_valid and not fixed.is_empty:
                g, status = fixed, "repaired"
                note = (f"Source geometry invalid ({why}): holes were written as separate filled "
                        f"parts. Rebuilt from the same linework; area matches EPA's recorded "
                        f"area to {rel:.0e}, so nothing was lost.")
            else:
                status = "invalid_excluded"
                note = (f"Source geometry invalid ({why}) and the repair did not reproduce EPA's "
                        f"recorded area (relative difference "
                        f"{'unknown' if rel is None else format(rel, '.2e')}); geometry not stored.")
                g = None
        n[status] += 1

        touched = pct_off = None
        flag_county, flag_land = None, 0
        bounds = (None,) * 4
        v_stored = deviation = None
        if g is not None:
            names = [nm for nm, cg in counties if cg.intersects(g)]
            touched = "; ".join(names)
            if served.get(pwsid):
                flag_county = 0 if {norm(x) for x in names} & served[pwsid] else 1
            pct_off = round(g.difference(land).area / g.area * 100, 2)
            flag_land = 1 if pct_off > SAB_OFF_LAND_FRACTION * 100 else 0
            simple = shapely.simplify(g, SAB_SIMPLIFY_DEG, preserve_topology=True)
            # Round coordinates for size. Rounding (unlike snapping to a grid)
            # never deletes a thin part; if it would make the shape invalid,
            # the unrounded simplified shape is kept instead.
            snapped = shapely.transform(simple, lambda c: c.round(SAB_COORD_DECIMALS))
            if snapped.is_empty or not snapped.is_valid:
                snapped = simple if not simple.is_empty else g
            deviation = round(shapely.hausdorff_distance(snapped.boundary, g.boundary) * 111000, 1)
            stored = shapely.to_geojson(snapped)
            v_stored = int(shapely.get_num_coordinates(snapped))
            bounds = tuple(round(x, 5) for x in snapped.bounds)
        reasons = []
        if status == "invalid_excluded":
            reasons.append("no usable geometry")
        if flag_county:
            reasons.append("touches no county SDWIS says the system serves")
        if flag_land:
            reasons.append("more than a quarter of the area is off Michigan land")
        rows.append((
            pwsid, a.get("OBJECTID"), a.get("Symbology_Field"), a.get("Model_Method"),
            a.get("Modification_Method"), a.get("Feature_Type"), a.get("Data_Source"),
            a.get("Verification_Status"), a.get("Confirmed"), a.get("Original_Data_Provider"),
            a.get("Data_Provider_Type"), a.get("Method_Details"),
            a.get("Original_Data_Created_Date"),
            a.get("PWS_Name"), a.get("Primacy_Agency"), a.get("Pop_Cat_5"),
            a.get("Population_Served_Count"), a.get("Service_Connections_Count"),
            a.get("Service_Area_Type"), a.get("Detailed_Facility_Report"),
            a.get("Area_SqKM"), a.get("Shape__Area"),
            stored, status, note,
            SAB_SIMPLIFY_DEG if stored else None, SAB_SIMPLIFY_M if stored else None, deviation,
            _sab_vertices(src) if src else None, v_stored, *bounds,
            touched, "; ".join(sorted(served.get(pwsid, ()))) or None,
            flag_county, pct_off, flag_land,
            1 if reasons else 0, "; ".join(reasons) or None, edit_date))

    cur.execute("DELETE FROM sab_service_areas")
    cur.executemany(
        f"""INSERT INTO sab_service_areas(
             pwsid, objectid, symbology_field, model_method, modification_method, feature_type,
             data_source, verification_status, confirmed, original_data_provider,
             data_provider_type, method_details, original_data_created_date,
             epa_pws_name, epa_primacy_agency, epa_pop_cat_5, epa_population_served_count,
             epa_service_connections_count, epa_service_area_type, epa_detailed_facility_report,
             epa_area_sqkm, epa_shape_area_sqdeg,
             geometry_geojson, geometry_status, geometry_note, simplify_tolerance_deg,
             simplify_tolerance_m, simplify_max_deviation_m, vertices_source, vertices_stored,
             min_lng, min_lat, max_lng, max_lat,
             counties_touched, sdwis_counties_served, flag_wrong_county,
             pct_off_michigan_land, flag_off_land, map_exclude, map_exclude_reason,
             source_edit_date)
           VALUES ({",".join("?" * 42)})""", rows)

    total = len(rows)
    modeled = sum(1 for r in rows if r[2] == "Modeled")
    excluded = sum(1 for r in rows if r[39])
    record_source(
        conn, "epa_sab",
        "EPA Community Water System Service Area Boundaries",
        "https://www.epa.gov/ground-water-and-drinking-water/public-water-system-service-areas",
        "ok", total,
        f"{total:,} Michigan community water system service areas from EPA's ArcGIS feature "
        f"service (layer last edited {edit_date}). EPA PUBLISHES NO UPDATE SCHEDULE, so this is "
        f"a snapshot of that date. MOST OF THESE BOUNDARIES ARE ESTIMATES: {modeled:,} of {total:,} "
        f"({round(modeled / total * 100)}%) are modeled by EPA rather than system-sourced, and many "
        f"system-sourced ones are EPA buffers around a utility's lead service line inventory. Each "
        f"row says which (symbology_field, model_method, modification_method). Geometry is "
        f"simplified to about {SAB_SIMPLIFY_M} m and is not exact; {n['repaired']} invalid source "
        f"geometries were repaired and {n['invalid_excluded']} left out. {excluded} records are "
        f"flagged map_exclude (wrong county, mostly off Michigan land, or no geometry). Polygons "
        f"overlap and are stored as published. EPA's population and connection counts are from an "
        f"older SDWIS quarter and are kept separately from the SDWIS values.",
    )
    log(f"  service areas: {total:,} stored ({n['valid']} valid, {n['repaired']} repaired, "
        f"{n['invalid_excluded']} without geometry); {modeled:,} modeled; {excluded} flagged map_exclude")
    return total


# ---------- EGLE oil & gas wells + FracFocus disclosures ----------
#
# EGLE GrmdOpenData layer 10 = surface (wellhead) locations for ALL Michigan
# oil/gas/mineral wells (~92,577), paginated from the ArcGIS layer. FracFocus =
# the national hydraulic-fracturing chemical-disclosure bulk download, filtered to
# Michigan (the ~30 HVHF wells, NOT the 12,000+ shallow Antrim fracks). The two
# join on exact api_num = APINumber only; there is no shared identifier with any
# other layer, so no facility-level cross-link is attempted.

def _epoch_ms_to_iso(v):
    """ArcGIS esriFieldTypeDate value (epoch milliseconds) -> 'YYYY-MM-DD'."""
    if v in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(v) / 1000.0, tz=timezone.utc).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def load_oil_gas_wells(conn: sqlite3.Connection) -> int:
    """Load EGLE oil/gas/mineral well surface locations (GrmdOpenData layer 10).
    WellType/WellStatus stored EXACTLY as EGLE publishes them; county_fips derived
    as '26' + the published 3-digit County_fips (a code transform for county
    aggregation only — no facility-level join to any other layer)."""
    log("Loading EGLE oil & gas wells (GrmdOpenData layer 10, surface locations)...")
    fields = ("PKey,WellID,api_num,PermitNumber,WellName,WellNumber,WellNameFull,"
              "CompanyName,WellType,TopWellType,WellStatus,TopWellStatus,Slant,"
              "WellboreType,DTD,TVD,ProducingFormation,ProdFormationCode,FieldName,"
              "FieldType,PermitDate,PluggingDate,Concentration_H2S,County_fips,X,Y")
    try:
        feats = _arcgis_all(EGLE_OIL_GAS_WELLS_LAYER, fields, where="1=1",
                            geometry=False, page=2000, cap=200000)
    except Exception as e:                            # noqa: BLE001
        log(f"  EGLE well fetch failed: {e}; keeping existing data", level="warn")
        record_source(conn, "egle_oil_gas_wells",
                      "EGLE Oil, Gas & Minerals — well surface locations",
                      EGLE_OIL_GAS_WELLS_LAYER, "unavailable", 0, f"fetch failed: {e}")
        return 0

    cur = conn.cursor()
    cur.execute("DELETE FROM oil_gas_wells")
    n = 0
    for ft in feats:
        a = ft.get("attributes", {})
        cf = a.get("County_fips")
        cf3 = str(cf).strip() if cf not in (None, "") else None
        cf5 = ("26" + cf3.zfill(3)) if cf3 else None
        cur.execute(
            """INSERT INTO oil_gas_wells(
                 pkey, well_id, api_num, permit_number, well_name, well_number,
                 well_name_full, company_name, well_type, top_well_type, well_status,
                 top_well_status, slant, wellbore_type, dtd, tvd, producing_formation,
                 prod_formation_code, field_name, field_type, permit_date, plugging_date,
                 concentration_h2s, county_fips3, county_fips, longitude, latitude, source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (a.get("PKey"), a.get("WellID"), a.get("api_num"), a.get("PermitNumber"),
             a.get("WellName"), a.get("WellNumber"), a.get("WellNameFull"),
             a.get("CompanyName"), a.get("WellType"), a.get("TopWellType"),
             a.get("WellStatus"), a.get("TopWellStatus"), a.get("Slant"),
             a.get("WellboreType"), a.get("DTD"), a.get("TVD"),
             a.get("ProducingFormation"), a.get("ProdFormationCode"),
             a.get("FieldName"), a.get("FieldType"),
             _epoch_ms_to_iso(a.get("PermitDate")), _epoch_ms_to_iso(a.get("PluggingDate")),
             a.get("Concentration_H2S"), cf3, cf5, a.get("X"), a.get("Y"), "EGLE_GRMD"),
        )
        n += 1
    conn.commit()
    log(f"  oil_gas_wells: {n:,} wells", level="ok" if n else "warn")
    record_source(
        conn, "egle_oil_gas_wells",
        "EGLE Oil, Gas & Minerals — well surface locations (GrmdOpenData)",
        "https://www.michigan.gov/egle/maps-data/geowebface",
        "ok" if n else "unavailable", n,
        f"{n:,} Michigan oil/gas/mineral well surface locations from EGLE GRMD "
        f"RBDMS (ArcGIS layer 10), refreshed weekly. WellType/WellStatus stored "
        f"verbatim. No hydraulic-fracturing flag or fluid-volume field in this "
        f"source; HVHF is FracFocus-only and EGLE's HVHF map is a separate PDF.",
    )
    return n


# Trade-secret placeholders FracFocus disclosers write in place of a CAS number /
# ingredient name. Preserved verbatim in the data; matched only to flag the share.
_FF_TRADE_SECRET = {"proprietary", "trade secret", "trade-secret", "ts",
                    "confidential", "cbi", "confidential business information"}


def _ff_masked(cas, name):
    return any(v and v.strip().lower() in _FF_TRADE_SECRET for v in (cas, name))


def _ff_num(v):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def _ff_date_iso(v):
    """FracFocus 'M/D/YYYY hh:mm:ss AM' (or ISO) -> 'YYYY-MM-DD'."""
    if not v:
        return None
    s = str(v).strip().split(" ")[0]
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _ff_disclosure_from_row(g):
    """Build a disclosure dict from a row accessor g(colname)->value|None."""
    return {
        "api": g("APINumber"), "op": g("OperatorName"), "well": g("WellName"),
        "lat": _ff_num(g("Latitude")), "lon": _ff_num(g("Longitude")),
        "state": g("StateName"), "county": g("CountyName"),
        "water": _ff_num(g("TotalBaseWaterVolume")), "tvd": _ff_num(g("TVD")),
        "jstart": _ff_date_iso(g("JobStartDate")), "jend": _ff_date_iso(g("JobEndDate")),
    }


def load_fracfocus(conn: sqlite3.Connection) -> int:
    """Load Michigan FracFocus disclosures + ingredient records from the national
    bulk zip, and join to oil_gas_wells on exact api_num = APINumber. Trade-secret
    masking is preserved verbatim (never dropped or guessed). Must run AFTER
    load_oil_gas_wells so the well API set is present for the join."""
    log("Loading FracFocus Michigan disclosures + ingredients (national bulk)...")
    zip_path = FRACFOCUS_CACHE_DIR / "fracfocuscsv.zip"
    # Large (~419 MB) but effectively static for MI (no HVHF since 2016), so the
    # zip is cached and reused; delete it to force a fresh pull.
    if _need_download(zip_path, 100_000_000, force=False):
        try:
            log("  downloading FracFocus bulk (~419 MB; cached thereafter)...")
            download_stream(FRACFOCUS_BULK_URL, zip_path, timeout=1800,
                            attempts=4, min_bytes=100_000_000)
        except Exception as e:                        # noqa: BLE001
            log(f"  FracFocus download failed: {e}; keeping existing data", level="warn")
            record_source(conn, "fracfocus",
                          "FracFocus — hydraulic-fracturing chemical disclosures (Michigan)",
                          FRACFOCUS_BULK_URL, "unavailable", 0, f"download failed: {e}")
            return 0

    well_apis = {r[0] for r in conn.execute(
        "SELECT api_num FROM oil_gas_wells WHERE api_num IS NOT NULL AND api_num != ''")}
    state = FRACFOCUS_STATE_NAME.lower()
    disclosures: dict = {}      # DisclosureId -> header dict
    ingredients: list = []      # (did, api, name, cas, pct, mass, masked)

    def make_accessor(row, idx):
        def g(k):
            i = idx.get(k)
            if i is None or i >= len(row):
                return None
            v = row[i]
            return v.strip() if isinstance(v, str) and v.strip() != "" else None
        return g

    try:
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            # --- disclosure headers (authoritative MI disclosure set) ---
            for member in sorted(n for n in names if n.lower().startswith("disclosurelist")):
                with z.open(member) as f:
                    rd = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig", errors="replace"))
                    hdr = next(rd, None)
                    if not hdr:
                        continue
                    idx = {h: i for i, h in enumerate(hdr)}
                    si, di = idx.get("StateName"), idx.get("DisclosureId")
                    for row in rd:
                        if si is None or si >= len(row) or row[si].strip().lower() != state:
                            continue
                        did = row[di].strip() if di is not None and di < len(row) else None
                        if did:
                            disclosures[did] = _ff_disclosure_from_row(make_accessor(row, idx))
            # --- ingredient rows (FracFocusRegistry_*: header repeated per chemical) ---
            for member in sorted(n for n in names if n.lower().startswith("fracfocusregistry")):
                with z.open(member) as f:
                    rd = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig", errors="replace"))
                    hdr = next(rd, None)
                    if not hdr:
                        continue
                    idx = {h: i for i, h in enumerate(hdr)}
                    si = idx.get("StateName")
                    di, ai = idx.get("DisclosureId"), idx.get("APINumber")
                    ci, ni = idx.get("CASNumber"), idx.get("IngredientName")
                    pi, mmi = idx.get("PercentHFJob"), idx.get("MassIngredient")
                    for row in rd:
                        if si is None or si >= len(row) or row[si].strip().lower() != state:
                            continue
                        g = make_accessor(row, idx)
                        did = row[di].strip() if di is not None and di < len(row) else None
                        cas = row[ci].strip() if ci is not None and ci < len(row) and row[ci] != "" else None
                        name = row[ni].strip() if ni is not None and ni < len(row) and row[ni] != "" else None
                        ingredients.append((
                            did, (row[ai].strip() if ai is not None and ai < len(row) else None),
                            name, cas,
                            _ff_num(row[pi]) if pi is not None and pi < len(row) else None,
                            _ff_num(row[mmi]) if mmi is not None and mmi < len(row) else None,
                            1 if _ff_masked(cas, name) else 0))
                        if did and did not in disclosures:   # backfill header if missing
                            disclosures[did] = _ff_disclosure_from_row(g)
    except Exception as e:                            # noqa: BLE001
        log(f"  FracFocus parse failed: {e}; keeping existing data", level="warn")
        record_source(conn, "fracfocus",
                      "FracFocus — hydraulic-fracturing chemical disclosures (Michigan)",
                      FRACFOCUS_BULK_URL, "unavailable", 0, f"parse failed: {e}")
        return 0

    cur = conn.cursor()
    cur.execute("DELETE FROM fracfocus_ingredients")
    cur.execute("DELETE FROM fracfocus_disclosures")
    matched = 0
    for did, d in disclosures.items():
        api = d.get("api")
        m_api = api if (api and api in well_apis) else None
        if m_api:
            matched += 1
        cur.execute(
            """INSERT OR REPLACE INTO fracfocus_disclosures(
                 disclosure_key, api_number, operator_name, well_name, latitude,
                 longitude, state_name, county_name, total_base_water_volume, tvd,
                 job_start_date, job_end_date, matched_api_num, source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (did, api, d.get("op"), d.get("well"), d.get("lat"), d.get("lon"),
             d.get("state"), d.get("county"), d.get("water"), d.get("tvd"),
             d.get("jstart"), d.get("jend"), m_api, "FracFocus"),
        )
    for (did, api, name, cas, pct, mass, masked) in ingredients:
        cur.execute(
            """INSERT INTO fracfocus_ingredients(
                 disclosure_key, api_number, ingredient_name, cas_number,
                 percent_hf_job, mass_ingredient, is_masked)
               VALUES (?,?,?,?,?,?,?)""",
            (did, api, name, cas, pct, mass, masked))
    conn.commit()

    nd, ni_ = len(disclosures), len(ingredients)
    nmask = sum(1 for r in ingredients if r[6])
    log(f"  FracFocus MI: {nd} disclosures, {ni_} ingredient rows "
        f"({nmask} trade-secret-masked), {matched} disclosures matched a well",
        level="ok" if nd else "warn")
    record_source(
        conn, "fracfocus",
        "FracFocus — hydraulic-fracturing chemical disclosures (Michigan)",
        "https://fracfocus.org/",
        "ok" if nd else "unavailable", nd,
        f"{nd} Michigan HVHF disclosures ({ni_} ingredient rows, {nmask} trade-"
        f"secret-masked) from the FracFocus national bulk download (refreshed 5 "
        f"days/week; MI cached). Only High Volume Hydraulic Fracturing (100,000+ "
        f"gal) is disclosed here — NOT the 12,000+ shallow Antrim fracks. Trade-"
        f"secret ingredients preserved verbatim. Joined to oil_gas_wells by exact "
        f"api_num = APINumber ({matched} matched).",
    )
    return nd


# ---------- Power plants: EIA-860 inventory + EPA CAMD emissions ----------
#
# EIA-860 (via EIA API v2) is the plant/generator inventory for ALL Michigan
# plants >=1 MW (incl nuclear/hydro/wind/solar/storage). CAMD (easey API) adds
# CEMS-measured SO2/NOx/CO2 for the fossil EGUs it monitors, plus facility
# attributes (lat/lon — not on the emissions rows). The two join on exact ORIS
# (EIA plant_code = CAMD facilityId); nothing is name-matched, and there is no
# link to any other layer.

def _camd_json(url: str, *, attempts: int = 3, backoff: int = 3):
    """GET + parse a CAMD easey URL with light retries, so a transient error never
    silently drops a whole year of emissions. Raises after the last attempt."""
    last = None
    for i in range(1, attempts + 1):
        try:
            return json.loads(http_get(url, timeout=120))
        except Exception as e:                        # noqa: BLE001 — retry transient
            last = e
            if i < attempts:
                time.sleep(backoff * i)
    raise last


def load_power_plants(conn: sqlite3.Connection) -> int:
    """Load the EIA Form 860 Michigan power-plant inventory (latest monthly
    snapshot, generator-level). plant_code = EIA Plant Code = EPA ORIS code."""
    log("Loading EIA-860 power-plant inventory (Michigan)...")
    if not EIA_API_KEY:
        log("  EIA_API_KEY not set; skipping power_plants", level="warn")
        record_source(conn, "eia_860", "EIA Form 860 — Michigan power plants",
                      "https://www.eia.gov/electricity/data/eia860/", "skipped", 0,
                      "EIA_API_KEY not set")
        return 0

    def eia(params):
        return json.loads(http_get(f"{EIA_OGC_URL}?{urllib.parse.urlencode(params)}",
                                   timeout=120))

    # EIA API v2 only returns the data[] columns you request (lat/lon/county/dates
    # are data columns, not facets — omit them and they come back null).
    base = [("api_key", EIA_API_KEY), ("frequency", "monthly"),
            ("data[]", "nameplate-capacity-mw"), ("data[]", "latitude"),
            ("data[]", "longitude"), ("data[]", "county"),
            ("data[]", "operating-year-month"),
            ("data[]", "planned-retirement-year-month"),
            ("facets[stateid][]", EIA_STATE)]
    try:
        latest = eia(base + [("sort[0][column]", "period"),
                             ("sort[0][direction]", "desc"), ("length", "1")])
        period = latest["response"]["data"][0]["period"]
    except Exception as e:                            # noqa: BLE001
        log(f"  EIA fetch failed: {e}; keeping existing data", level="warn")
        record_source(conn, "eia_860", "EIA Form 860 — Michigan power plants",
                      "https://www.eia.gov/electricity/data/eia860/", "unavailable", 0,
                      f"fetch failed: {e}")
        return 0

    rows, offset = [], 0
    while True:
        d = eia(base + [("start", period), ("end", period),
                        ("sort[0][column]", "plantid"), ("sort[0][direction]", "asc"),
                        ("offset", str(offset)), ("length", "5000")])
        batch = d["response"]["data"]
        rows.extend(batch)
        if len(batch) < 5000:
            break
        offset += 5000

    cur = conn.cursor()
    cur.execute("DELETE FROM power_plants")
    for r in rows:
        cur.execute(
            """INSERT INTO power_plants(
                 plant_code, plant_name, generator_id, entity_name, county,
                 latitude, longitude, energy_source_code, energy_source_desc,
                 technology, prime_mover_code, nameplate_capacity_mw, status,
                 status_description, operating_year_month, planned_retirement,
                 sector_name, balancing_authority, period, source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (r.get("plantid"), r.get("plantName"), r.get("generatorid"),
             r.get("entityName"), r.get("county"), _to_float(r.get("latitude")),
             _to_float(r.get("longitude")), r.get("energy_source_code"),
             r.get("energy-source-desc"), r.get("technology"),
             r.get("prime_mover_code"), _to_float(r.get("nameplate-capacity-mw")),
             r.get("status"), r.get("statusDescription"),
             r.get("operating-year-month"), r.get("planned-retirement-year-month"),
             r.get("sectorName"), r.get("balancing_authority_code"),
             r.get("period"), "EIA_860"),
        )
    conn.commit()
    nplants = len({r.get("plantid") for r in rows})
    log(f"  power_plants: {len(rows)} generators / {nplants} plants (EIA {period})",
        level="ok" if rows else "warn")
    record_source(
        conn, "eia_860",
        "EIA Form 860 — Michigan power-plant inventory (EIA API v2)",
        "https://www.eia.gov/electricity/data/eia860/",
        "ok" if rows else "unavailable", len(rows),
        f"{nplants} Michigan plants >=1 MW ({len(rows)} generators), EIA-860M "
        f"snapshot {period}. All fuels incl nuclear/hydro/wind/solar/storage. "
        f"plant_code = EIA Plant Code = EPA ORIS code (exact CAMD join key).",
    )
    return len(rows)


def load_power_plant_emissions(conn: sqlite3.Connection) -> int:
    """Load EPA CAMD annual apportioned emissions (unit x year, all years) and
    facility attributes (lat/lon), then join to the EIA inventory on exact ORIS.
    Runs AFTER load_power_plants so the ORIS match can be set both ways."""
    log("Loading EPA CAMD power-plant emissions + facility attributes (Michigan)...")
    if not CAMD_API_KEY:
        log("  CAMD_API_KEY not set; skipping power_plant_emissions", level="warn")
        record_source(conn, "epa_camd",
                      "EPA CAMD — Michigan power-plant emissions (CEMS)",
                      "https://campd.epa.gov/", "skipped", 0, "CAMD_API_KEY not set")
        return 0

    cur = conn.cursor()
    cur.execute("DELETE FROM power_plant_emissions")
    cur.execute("DELETE FROM power_plant_camd_facilities")
    end_year = datetime.now(timezone.utc).year

    # (A) annual apportioned emissions — one call per year (year is required).
    total, years = 0, set()
    for y in range(CAMD_EMISSIONS_START_YEAR, end_year + 1):
        try:
            d = _camd_json(
                f"{CAMD_EMISSIONS_ANNUAL_URL}?stateCode=MI&year={y}&api_key={CAMD_API_KEY}")
        except Exception as e:                        # noqa: BLE001
            # A persistent failure is logged, never silently dropped.
            log(f"  CAMD emissions year {y} failed after retries: {e}", level="warn")
            continue
        if not isinstance(d, list) or not d:
            continue                                  # legitimately no data for the year
        years.add(y)
        for r in d:
            cur.execute(
                """INSERT INTO power_plant_emissions(
                     facility_id, facility_name, unit_id, unit_id_num, year,
                     so2_mass, so2_rate, nox_mass, nox_rate, co2_mass, co2_rate,
                     heat_input, gross_load, steam_load, count_op_time, sum_op_time,
                     primary_fuel_info, secondary_fuel_info, unit_type,
                     so2_control_info, nox_control_info, pm_control_info,
                     hg_control_info, program_code_info, associated_stacks, source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (r.get("facilityId"), r.get("facilityName"), r.get("unitId"),
                 r.get("unit_id"), r.get("year"),
                 r.get("so2Mass"), r.get("so2Rate"), r.get("noxMass"), r.get("noxRate"),
                 r.get("co2Mass"), r.get("co2Rate"), r.get("heatInput"),
                 r.get("grossLoad"), r.get("steamLoad"), r.get("countOpTime"),
                 r.get("sumOpTime"), r.get("primaryFuelInfo"),
                 r.get("secondaryFuelInfo"), r.get("unitType"),
                 r.get("so2ControlInfo"), r.get("noxControlInfo"),
                 r.get("pmControlInfo"), r.get("hgControlInfo"),
                 r.get("programCodeInfo"), r.get("associatedStacks"), "EPA_CAMD"),
            )
            total += 1
    conn.commit()

    # (B) facility attributes for lat/lon — walk years DESCENDING and keep the most
    # recent attributes per facility, until every emitting facility is covered.
    fac_ids = {row[0] for row in conn.execute(
        "SELECT DISTINCT facility_id FROM power_plant_emissions WHERE facility_id IS NOT NULL")}
    fac_attr: dict = {}
    for y in range(end_year, CAMD_EMISSIONS_START_YEAR - 1, -1):
        if fac_ids and fac_ids <= set(fac_attr):
            break
        page = 1
        while True:
            try:
                d = _camd_json(
                    f"{CAMD_FAC_ATTRIBUTES_URL}?stateCode=MI&year={y}&page={page}"
                    f"&perPage=500&api_key={CAMD_API_KEY}")
            except Exception:                         # noqa: BLE001
                break
            items = d.get("items", []) if isinstance(d, dict) else []
            if not items:
                break
            for r in items:
                fid = r.get("facilityId")
                if fid is not None and fid not in fac_attr:
                    fac_attr[fid] = (r, y)
            if len(items) < 500:
                break
            page += 1
    for fid, (r, y) in fac_attr.items():
        cur.execute(
            """INSERT OR REPLACE INTO power_plant_camd_facilities(
                 facility_id, facility_name, latitude, longitude, county, fips_code,
                 operating_status, owner_operator, primary_fuel_info,
                 secondary_fuel_info, so2_control_info, nox_control_info,
                 pm_control_info, hg_control_info, program_code_info,
                 source_category, attr_year, in_eia, source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (fid, r.get("facilityName"), _to_float(r.get("latitude")),
             _to_float(r.get("longitude")), r.get("county"), r.get("fipsCode"),
             r.get("operatingStatus"), r.get("ownerOperator"),
             r.get("primaryFuelInfo"), r.get("secondaryFuelInfo"),
             r.get("so2ControlInfo"), r.get("noxControlInfo"),
             r.get("pmControlInfo"), r.get("hgControlInfo"),
             r.get("programCodeInfo"), r.get("sourceCategory"), y, 0, "EPA_CAMD"),
        )
    conn.commit()

    # (C) exact ORIS join both ways (EIA plant_code <-> CAMD facilityId). No names.
    conn.execute(
        "UPDATE power_plants SET in_camd=1 WHERE plant_code GLOB '[0-9]*' AND "
        "CAST(plant_code AS INTEGER) IN (SELECT facility_id FROM power_plant_camd_facilities)")
    conn.execute(
        "UPDATE power_plant_camd_facilities SET in_eia=1 WHERE facility_id IN "
        "(SELECT CAST(plant_code AS INTEGER) FROM power_plants WHERE plant_code GLOB '[0-9]*')")
    conn.commit()

    matched = conn.execute(
        "SELECT COUNT(*) FROM power_plant_camd_facilities WHERE in_eia=1").fetchone()[0]
    yspan = f"{min(years)}-{max(years)}" if years else "n/a"
    log(f"  CAMD: {total} emission rows ({yspan}), {len(fac_attr)} facilities "
        f"({matched} matched an EIA plant)", level="ok" if total else "warn")
    record_source(
        conn, "epa_camd",
        "EPA CAMD / Clean Air Markets — Michigan power-plant emissions (CEMS)",
        "https://campd.epa.gov/",
        "ok" if total else "unavailable", total,
        f"{total} annual unit-emission rows ({yspan}) + {len(fac_attr)} facility "
        f"attribute records, Michigan, from EPA CAMD (easey API). SO2/NOx/CO2 are "
        f"CEMS stack MEASUREMENTS under 40 CFR Part 75 (measured, not modeled); "
        f"Part 75 missing-data substitution applies when a monitor is offline, and "
        f"some smaller units report calculated (Appendix D/E) rather than CEMS "
        f"values. Reporting began 1995 for the largest coal EGUs, 2000 for the "
        f"remaining fossil EGUs. Mercury MASS is NOT in this dataset (Hg is "
        f"MATS-only, from 2015, reported separately). Joined to EIA on exact ORIS.",
    )
    return total


# ---------- Golf courses (OpenStreetMap via Overpass) ----------
#
# We map golf-course LOCATIONS only. Michigan publishes no golf-course pesticide
# data, so no amount is ever loaded or estimated (see app/golf_data.py). County
# is derived from the course centroid by point-in-polygon against the Michigan
# counties GeoJSON — OSM courses aren't reliably tagged with a county.

def _build_county_locator():
    """Return locate(lng, lat) -> (fips, name) using the counties GeoJSON.

    Pure-Python ray-casting with a bbox pre-filter (no shapely dependency). Reads
    the on-disk GeoJSON so it works identically in live and staging runs."""
    try:
        gj = json.loads(GEOJSON_PATH.read_text(encoding="utf-8"))
    except OSError:
        return lambda lng, lat: (None, None)
    polys = []   # (fips, name, [ (ring, minx,miny,maxx,maxy), ... ])
    for feat in gj.get("features", []):
        props = feat.get("properties", {})
        fips = props.get("fips")
        name = props.get("name")
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        rings = []
        if gtype == "Polygon":
            rings = coords[:1]                       # outer ring only
        elif gtype == "MultiPolygon":
            rings = [poly[0] for poly in coords if poly]   # each part's outer ring
        boxed = []
        for ring in rings:
            xs = [p[0] for p in ring]; ys = [p[1] for p in ring]
            boxed.append((ring, min(xs), min(ys), max(xs), max(ys)))
        if boxed:
            polys.append((fips, name, boxed))

    def _in_ring(x, y, ring) -> bool:
        inside = False
        n = len(ring)
        j = n - 1
        for i in range(n):
            xi, yi = ring[i][0], ring[i][1]
            xj, yj = ring[j][0], ring[j][1]
            if ((yi > y) != (yj > y)) and \
               (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-16) + xi):
                inside = not inside
            j = i
        return inside

    def locate(lng, lat):
        for fips, name, boxed in polys:
            for ring, minx, miny, maxx, maxy in boxed:
                if minx <= lng <= maxx and miny <= lat <= maxy and _in_ring(lng, lat, ring):
                    return fips, name
        # Fallback for points that fall just outside a county polygon (coastal /
        # island courses whose centroid lands over water): snap to the nearest
        # county boundary vertex, but only within ~0.3° so we never assign a
        # genuinely out-of-state point to a Michigan county.
        best = None
        for fips, name, boxed in polys:
            for ring, minx, miny, maxx, maxy in boxed:
                if lng < minx - 0.4 or lng > maxx + 0.4 or lat < miny - 0.4 or lat > maxy + 0.4:
                    continue
                for vx, vy in ring:
                    d = (vx - lng) ** 2 + (vy - lat) ** 2
                    if best is None or d < best[0]:
                        best = (d, fips, name)
        if best and best[0] <= 0.09:                 # (~0.3°)^2
            return best[1], best[2]
        return None, None

    return locate


# ---------- searchable places (Census TIGER gazetteer) ----------
#
# Cities, villages, townships, CDPs and ZIP areas for the search box. The
# gazetteer files are tiny, stable, pipe-delimited text tables; we cache them and
# parse with the stdlib (no shapefile/geopandas dependency). Type is read from the
# name suffix ("Oscoda charter township" -> township). Township parent county is
# EXACT (embedded in the 10-digit cousub GEOID); places and ZIP areas are located
# by point-in-polygon of their internal point against the county boundaries.

# Name suffix -> our `kind`. Order matters: "charter township" before "township".
_GAZ_SUFFIX_KIND = [
    ("charter township", "township"),
    ("township", "township"),
    ("city", "city"),
    ("village", "village"),
    ("CDP", "cdp"),
]


def _gaz_split_name(name: str) -> tuple[str, str | None]:
    """'Oscoda charter township' -> ('Oscoda', 'township'). Unknown suffix -> (name, None)."""
    for suffix, kind in _GAZ_SUFFIX_KIND:
        if name.endswith(" " + suffix):
            return name[: -(len(suffix) + 1)].strip(), kind
    return name.strip(), None


def _parse_gaz(text: str):
    """Yield dict rows from a pipe-delimited Census gazetteer table (header row 1)."""
    lines = text.splitlines()
    if not lines:
        return
    header = [h.strip() for h in lines[0].split("|")]
    for ln in lines[1:]:
        parts = ln.split("|")
        if len(parts) != len(header):
            continue
        yield {h: v.strip() for h, v in zip(header, parts)}


def _gaz_bbox(lat: float, lng: float, aland_m2: float, pad: float = 1.35):
    """Approximate (min_lat, min_lng, max_lat, max_lng) from a centroid + land
    area, treating the footprint as an equal-area circle. Used ONLY to frame a
    zoom-to-place — never for analysis, so the circle approximation is fine."""
    r = math.sqrt(max(aland_m2, 1.0) / math.pi) * pad          # metres
    dlat = r / 111_320.0
    dlng = r / (111_320.0 * max(math.cos(math.radians(lat)), 0.2))
    return (lat - dlat, lng - dlng, lat + dlat, lng + dlng)


def _gaz_cache(url: str) -> Path:
    """Download a gazetteer file into the cache (once) and return its path."""
    CENSUS_GAZ_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CENSUS_GAZ_CACHE_DIR / url.rsplit("/", 1)[-1]
    if _need_download(path, 1000, force=FORCE_REFRESH):
        size = download_to(url, path, timeout=180)
        log(f"  fetched {size/1024:.0f} KB -> {path.name}", level="ok")
    return path


# ======================================================================
# EPA AQS ambient air monitoring — AirData pre-generated files (no API key)
# ======================================================================
_AQS_TITLE = "EPA AQS — ambient air monitoring (AirData annual summaries)"
_AQS_URL = f"{AQS_AIRDATA_BASE}/download_files.html"
_AQS_NOTES = (
    "Measured ambient concentrations from EPA's Air Quality System (AQS) via the "
    "AirData pre-generated files (annual_conc_by_monitor + aqs_monitors), Michigan "
    "only. DISTINCT from our CAMD measured stack emissions and our NATA/AirToxScreen "
    "MODELED risk — never rank across them. AirData refreshes twice a year (June = "
    "complete prior year, December = ozone season); agencies have up to 6 months to "
    "report, so recent-year data is often NOT yet certified (see certification_"
    "indicator). NAAQS comparison fields are stored exactly as AQS published them."
)

# The CURRENT NAAQS per pollutant, keyed by the EXACT AQS 'Pollutant Standard'
# label so the UI can filter air_monitor_annual to the current standard. Levels
# from EPA's NAAQS table (https://www.epa.gov/criteria-air-pollutants/naaqs-table);
# PM2.5 annual is the Feb-2024 revision (9.0 ug/m3).
_AQS_NAAQS_SRC = "https://www.epa.gov/criteria-air-pollutants/naaqs-table"
_AQS_NAAQS_CURRENT = [
    ("44201", "Ozone", "Ozone 8-Hour 2015", "0.070", "ppm", "8-hour",
     "annual 4th-highest daily max 8-hr, averaged over 3 years"),
    ("88101", "PM2.5 - Local Conditions", "PM25 Annual 2024", "9.0", "ug/m3", "annual",
     "annual mean, averaged over 3 years"),
    ("88101", "PM2.5 - Local Conditions", "PM25 24-hour 2012", "35", "ug/m3", "24-hour",
     "98th percentile, averaged over 3 years"),
    ("81102", "PM10 Total 0-10um STP", "PM10 24-hour 2006", "150", "ug/m3", "24-hour",
     "not to be exceeded >1x/year on average over 3 years"),
    ("42401", "Sulfur dioxide", "SO2 1-hour 2010", "75", "ppb", "1-hour",
     "99th percentile of daily max 1-hr, averaged over 3 years"),
    ("42602", "Nitrogen dioxide (NO2)", "NO2 1-hour 2010", "100", "ppb", "1-hour",
     "98th percentile of daily max 1-hr, averaged over 3 years"),
    ("42602", "Nitrogen dioxide (NO2)", "NO2 Annual 1971", "53", "ppb", "annual",
     "annual mean"),
    ("42101", "Carbon monoxide", "CO 8-hour 1971", "9", "ppm", "8-hour",
     "not to be exceeded more than once per year"),
    ("42101", "Carbon monoxide", "CO 1-hour 1971", "35", "ppm", "1-hour",
     "not to be exceeded more than once per year"),
    ("14129", "Lead (TSP) LC", "Lead 3-Month 2009", "0.15", "ug/m3", "rolling 3-month",
     "not to be exceeded, evaluated over a 3-year period"),
    ("12128", "Lead PM10 LC FRM/FEM", "Lead 3-Month 2009", "0.15", "ug/m3", "rolling 3-month",
     "not to be exceeded, evaluated over a 3-year period"),
]


def _aqs_int(v):
    v = (v or "").strip()
    if v == "":
        return None
    try:
        return int(float(v))
    except ValueError:
        return None


def _aqs_extract_csv(url: str, cache_name: str, *, min_bytes: int = 50_000) -> Path:
    """Download+cache an AirData .zip (force-safe) and return the extracted .csv."""
    AQS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    zpath = AQS_CACHE_DIR / cache_name
    if _need_download(zpath, min_bytes, force=FORCE_REFRESH):
        n = download_stream(url, zpath, min_bytes=min_bytes)
        log(f"  downloaded {cache_name} ({n:,} bytes)")
    with zipfile.ZipFile(zpath) as z:
        member = z.namelist()[0]
        z.extract(member, AQS_CACHE_DIR)
    return AQS_CACHE_DIR / member


def load_aqs_monitors(conn: sqlite3.Connection) -> int:
    """air_monitors from AirData aqs_monitors.zip, Michigan (State Code 26) only.
    Grain: one row per State+County+Site+Parameter+POC (a 'monitor')."""
    log("Loading EPA AQS monitors (Michigan, AirData aqs_monitors.zip)...")
    try:
        csv_path = _aqs_extract_csv(AQS_MONITORS_URL, "aqs_monitors.zip", min_bytes=500_000)
    except Exception as e:                                   # noqa: BLE001
        log(f"  AQS monitors fetch failed: {e}; keeping existing data", level="warn")
        record_source(conn, "epa_aqs", _AQS_TITLE, _AQS_URL, "unavailable", 0,
                      f"aqs_monitors fetch failed: {e}")
        return 0
    cur = conn.cursor()
    cur.execute("DELETE FROM air_monitors")
    n = 0
    with open(csv_path, newline="", encoding="utf-8", errors="replace") as f:
        for r in csv.DictReader(f):
            if r["State Code"] != MICHIGAN_STATE_FIPS:
                continue
            cc = r["County Code"]
            cur.execute(
                """INSERT OR REPLACE INTO air_monitors(
                    state_code, county_code, site_num, parameter_code, parameter_name,
                    poc, latitude, longitude, datum, county_fips, county_name, city_name,
                    local_site_name, address, monitor_type, networks, reporting_agency,
                    monitoring_objective, measurement_scale, naaqs_primary_monitor,
                    first_year_of_data, last_sample_date, source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (r["State Code"], cc, r["Site Number"], r["Parameter Code"],
                 r["Parameter Name"], r["POC"], _to_float(r["Latitude"]),
                 _to_float(r["Longitude"]), r["Datum"], MICHIGAN_STATE_FIPS + cc,
                 r["County Name"], r["City Name"], r["Local Site Name"], r["Address"],
                 r["Monitor Type"], r["Networks"], r["Reporting Agency"],
                 r["Monitoring Objective"], r["Measurement Scale"],
                 r["NAAQS Primary Monitor"], _aqs_int(r["First Year of Data"]),
                 r["Last Sample Date"], "EPA_AQS_AirData"),
            )
            n += 1
    conn.commit()
    log(f"  air_monitors: {n:,} Michigan monitor records", level="ok" if n else "warn")
    return n


def load_aqs_annual(conn: sqlite3.Connection) -> int:
    """air_monitor_annual from annual_conc_by_monitor_YYYY, Michigan only, across
    AQS_YEARS. ROW GRAIN: one row per monitor per pollutant per year PER standard.
    NAAQS comparison fields are stored verbatim; we never recompute them."""
    log(f"Loading EPA AQS annual summaries (Michigan, years {AQS_YEARS})...")
    cur = conn.cursor()
    cur.execute("DELETE FROM air_monitor_annual")
    total, per_year = 0, {}
    for yr in AQS_YEARS:
        try:
            csv_path = _aqs_extract_csv(AQS_ANNUAL_URL_TMPL.format(year=yr),
                                        f"annual_conc_by_monitor_{yr}.zip")
        except Exception as e:                               # noqa: BLE001
            log(f"  {yr}: fetch failed: {e}", level="warn")
            continue
        yn = 0
        with open(csv_path, newline="", encoding="utf-8", errors="replace") as f:
            for r in csv.DictReader(f):
                if r["State Code"] != MICHIGAN_STATE_FIPS:
                    continue
                cc = r["County Code"]
                cur.execute(
                    """INSERT INTO air_monitor_annual(
                        state_code, county_code, site_num, parameter_code, parameter_name,
                        poc, year, county_fips, county_name, latitude, longitude,
                        sample_duration, pollutant_standard, metric_used, method_name,
                        units_of_measure, observation_count, observation_percent,
                        completeness_indicator, certification_indicator, valid_day_count,
                        primary_exceedance_count, secondary_exceedance_count, arithmetic_mean,
                        first_max_value, first_max_datetime, percentile_99, percentile_98,
                        percentile_95, percentile_90, percentile_75, percentile_50,
                        percentile_10, source)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (r["State Code"], cc, r["Site Num"], r["Parameter Code"],
                     r["Parameter Name"], r["POC"], _aqs_int(r["Year"]),
                     MICHIGAN_STATE_FIPS + cc, r["County Name"], _to_float(r["Latitude"]),
                     _to_float(r["Longitude"]), r["Sample Duration"], r["Pollutant Standard"],
                     r["Metric Used"], r["Method Name"], r["Units of Measure"],
                     _aqs_int(r["Observation Count"]), _to_float(r["Observation Percent"]),
                     r["Completeness Indicator"], r["Certification Indicator"],
                     _aqs_int(r["Valid Day Count"]), _aqs_int(r["Primary Exceedance Count"]),
                     _aqs_int(r["Secondary Exceedance Count"]), _to_float(r["Arithmetic Mean"]),
                     _to_float(r["1st Max Value"]), r["1st Max DateTime"],
                     _to_float(r["99th Percentile"]), _to_float(r["98th Percentile"]),
                     _to_float(r["95th Percentile"]), _to_float(r["90th Percentile"]),
                     _to_float(r["75th Percentile"]), _to_float(r["50th Percentile"]),
                     _to_float(r["10th Percentile"]), "EPA_AQS_AirData"),
                )
                yn += 1
        per_year[yr] = yn
        total += yn
        log(f"  {yr}: {yn:,} Michigan annual rows")
    # current-NAAQS reference (exact-string filter key for the UI)
    cur.execute("DELETE FROM air_naaqs_current")
    for pc, pn, std, level, units, avg, form in _AQS_NAAQS_CURRENT:
        cur.execute(
            """INSERT INTO air_naaqs_current(parameter_code, parameter_name,
                 pollutant_standard, level, units, averaging_time, form, source_url)
               VALUES (?,?,?,?,?,?,?,?)""",
            (pc, pn, std, level, units, avg, form, _AQS_NAAQS_SRC))
    conn.commit()
    monitors = cur.execute(
        "SELECT COUNT(*) FROM (SELECT DISTINCT state_code, county_code, site_num, "
        "parameter_code, poc FROM air_monitor_annual)").fetchone()[0]
    cov = (str(min(per_year)), str(max(per_year))) if per_year else (None, None)
    record_source(conn, "epa_aqs", _AQS_TITLE, _AQS_URL, "ok" if total else "unavailable",
                  total, _AQS_NOTES + f" Loaded {sorted(per_year)}; {total:,} annual rows "
                  f"across {monitors:,} distinct monitors.",
                  coverage_start=cov[0], coverage_end=cov[1])
    log(f"  air_monitor_annual: {total:,} rows / {monitors:,} distinct monitors",
        level="ok" if total else "warn")
    return total


def load_aqs_coverage(conn: sqlite3.Connection) -> int:
    """Derived air_county_coverage: which of Michigan's 83 counties have an ACTIVE
    monitor (Last Sample Date >= AQS_ACTIVE_CUTOFF) and which have none. County FIPS
    = '26' + 3-digit County Code. County aggregation only — no cross-dataset joins."""
    cur = conn.cursor()
    cur.execute("DELETE FROM air_county_coverage")
    active: dict[str, set] = {}
    for fips, cc, site, last in cur.execute(
            "SELECT county_fips, county_code, site_num, last_sample_date FROM air_monitors"):
        if last and last >= AQS_ACTIVE_CUTOFF:
            active.setdefault(fips, set()).add((cc, site))
    n_with = 0
    for fips, name in cur.execute("SELECT fips, name FROM counties").fetchall():
        sites = active.get(fips, set())
        has = 1 if sites else 0
        n_with += has
        cur.execute(
            """INSERT INTO air_county_coverage(county_fips, county_name, has_monitor,
                 active_site_count, source) VALUES (?,?,?,?,?)""",
            (fips, name, has, len(sites), "EPA_AQS_AirData (derived)"))
    conn.commit()
    log(f"  air_county_coverage: {n_with}/83 Michigan counties have an active monitor "
        f"({83 - n_with} with none)", level="ok")
    return n_with


def load_places(conn: sqlite3.Connection) -> int:
    """Load searchable Michigan places from the US Census TIGER gazetteer:
    incorporated cities & villages and CDPs (place file), townships (county-
    subdivision file), and ZIP-code areas (national ZCTA file, filtered to MI).

    Every row keeps a `kind` and parent county so the search UI can disambiguate
    Michigan's duplicate names (Oscoda County vs Oscoda Township in Iosco). The
    centroid is the Census internal point; the bbox is derived from land area for
    zoom-to-place. Townships get their exact county from the cousub GEOID; places
    and ZIP areas are located by point-in-polygon against the county boundaries.
    """
    log("Loading Census TIGER gazetteer places (cities/villages/townships/CDPs/ZIPs)...")
    conn.execute("DELETE FROM places")
    locate = _build_county_locator()
    name_by_fips = {r["fips"]: r["name"]
                    for r in conn.execute("SELECT fips, name FROM counties")}

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def resolve_counties(lat, lng, aland):
        """(primary_fips, primary_name, counties_json|None) for a place/ZIP by
        point-in-polygon. Samples 8 compass points at the equal-area radius so a
        place that genuinely spans counties lists them all; a compact place stays
        single-county. The internal point's county is always the primary."""
        pf, pn = locate(lng, lat)
        found: dict[str, str] = {}
        if pf:
            found[pf] = pn
        r = math.sqrt(max(aland, 1.0) / math.pi)               # metres (unpadded)
        for ang in range(0, 360, 45):
            dlat = (r * math.cos(math.radians(ang))) / 111_320.0
            dlng = (r * math.sin(math.radians(ang))) / (
                111_320.0 * max(math.cos(math.radians(lat)), 0.2))
            f, n = locate(lng + dlng, lat + dlat)
            if f:
                found.setdefault(f, n)
        if not pf and found:
            pf, pn = next(iter(found.items()))
        names = sorted({n for n in found.values() if n})
        counties_json = json.dumps(names) if len(names) > 1 else None
        return pf, pn, counties_json

    rows: list[tuple] = []
    n_place = n_twp = n_zip = 0

    def add(place_id, name, name_full, kind, cfips, cname, counties, lat, lng, aland):
        bb = _gaz_bbox(lat, lng, aland)
        rows.append((place_id, name, name_full, kind, cfips, cname, counties,
                     lat, lng, bb[0], bb[1], bb[2], bb[3],
                     round(aland / 2_589_988.11, 3) if aland else None))

    # --- places: cities / villages / CDPs ---
    try:
        text = _gaz_cache(CENSUS_GAZ_PLACE_URL).read_text(encoding="latin-1")
        for row in _parse_gaz(text):
            lat, lng, aland = _num(row.get("INTPTLAT")), _num(row.get("INTPTLONG")), _num(row.get("ALAND")) or 0.0
            if lat is None or lng is None:
                continue
            disp, kind = _gaz_split_name(row.get("NAME", ""))
            if kind not in ("city", "village", "cdp"):
                continue
            cfips, cname, counties = resolve_counties(lat, lng, aland)
            add(f"place:{row.get('GEOID')}", disp, row.get("NAME"), kind,
                cfips, cname, counties, lat, lng, aland)
            n_place += 1
    except Exception as e:                                       # noqa: BLE001
        log(f"  place file failed: {e}", level="warn")

    # --- county subdivisions: townships (exact county from GEOID) ---
    try:
        text = _gaz_cache(CENSUS_GAZ_COUSUB_URL).read_text(encoding="latin-1")
        for row in _parse_gaz(text):
            disp, kind = _gaz_split_name(row.get("NAME", ""))
            if kind != "township":                              # cities here duplicate the place file
                continue
            lat, lng, aland = _num(row.get("INTPTLAT")), _num(row.get("INTPTLONG")), _num(row.get("ALAND")) or 0.0
            if lat is None or lng is None:
                continue
            geoid = row.get("GEOID", "")
            cfips = geoid[:5] if len(geoid) >= 5 else None       # state(2)+county(3)
            cname = name_by_fips.get(cfips)
            add(f"cousub:{geoid}", disp, row.get("NAME"), kind,
                cfips, cname, None, lat, lng, aland)
            n_twp += 1
    except Exception as e:                                       # noqa: BLE001
        log(f"  cousub file failed: {e}", level="warn")

    # --- ZCTAs: ZIP areas (national file, filter to MI by prefix + county) ---
    try:
        zpath = _gaz_cache(CENSUS_GAZ_ZCTA_URL)
        with zipfile.ZipFile(zpath) as zf:
            member = next(n for n in zf.namelist() if n.lower().endswith(".txt"))
            text = zf.read(member).decode("latin-1")
        for row in _parse_gaz(text):
            zcta = row.get("GEOID", "")
            if zcta[:2] not in ("48", "49"):                    # Michigan ZIP prefixes
                continue
            lat, lng, aland = _num(row.get("INTPTLAT")), _num(row.get("INTPTLONG")), _num(row.get("ALAND")) or 0.0
            if lat is None or lng is None:
                continue
            cfips, cname, counties = resolve_counties(lat, lng, aland)
            if not cfips:                                        # centroid not in any MI county — skip
                continue
            add(f"zcta:{zcta}", zcta, f"ZIP {zcta}", "zcta",
                cfips, cname, counties, lat, lng, aland)
            n_zip += 1
    except Exception as e:                                       # noqa: BLE001
        log(f"  ZCTA file failed: {e}", level="warn")

    conn.executemany(
        """INSERT OR REPLACE INTO places(
             place_id, name, name_full, kind, county_fips, county_name, counties,
             lat, lng, min_lat, min_lng, max_lat, max_lng, area_sq_mi)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    conn.commit()

    total = len(rows)
    status = "ok" if total else "unavailable"
    record_source(
        conn, "census_gazetteer",
        "US Census TIGER Gazetteer — places, townships & ZIP areas (Michigan)",
        CENSUS_GAZ_BASE, status, total,
        f"{n_place} cities/villages/CDPs, {n_twp} townships, {n_zip} ZIP areas "
        f"({CENSUS_GAZ_YEAR} gazetteer, state FIPS 26). Powers the search box's "
        f"place/township/ZIP lookup and disambiguation.",
        coverage_start=str(CENSUS_GAZ_YEAR), coverage_end=str(CENSUS_GAZ_YEAR),
    )
    log(f"  places loaded: {n_place} places + {n_twp} townships + {n_zip} ZIPs "
        f"= {total}", level="ok")
    return total


def overpass_fetch(query: str, *, timeout: int = 180) -> dict:
    """POST an Overpass QL query, trying each mirror in turn. Raises if all fail."""
    data = query.encode("utf-8")
    last_err = None
    for endpoint in OVERPASS_ENDPOINTS:
        try:
            req = urllib.request.Request(
                endpoint, data=data,
                headers={"User-Agent": USER_AGENT,
                         "Content-Type": "application/x-www-form-urlencoded"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except Exception as e:                       # noqa: BLE001
            last_err = e
            log(f"  Overpass endpoint failed ({endpoint}): {e}", level="warn")
    raise RuntimeError(f"all Overpass endpoints failed: {last_err}")


def _golf_county_ag_context(conn: sqlite3.Connection):
    """Rank Michigan counties by latest-year agricultural pesticide use (EPest).

    Returns (rank_by_fips, total_lbs_by_fips, high_use_fips_set). 'High use' =
    top quartile of counties by total applied. Context only — golf courses are
    NOT in these agricultural totals (that's the whole point of the layer)."""
    yr = conn.execute("SELECT MAX(year) FROM pesticide_use").fetchone()[0]
    rank_by_fips, total_by_fips, high = {}, {}, set()
    if yr is None:
        return rank_by_fips, total_by_fips, high
    rows = conn.execute(
        "SELECT county_fips, SUM((epest_low_kg + epest_high_kg)/2.0) AS kg "
        "FROM pesticide_use WHERE year = ? GROUP BY county_fips "
        "HAVING kg > 0 ORDER BY kg DESC", (yr,)).fetchall()
    for i, r in enumerate(rows):
        rank_by_fips[r["county_fips"]] = i + 1
        total_by_fips[r["county_fips"]] = r["kg"] * golf_data.LBS_PER_KG
    cutoff = max(1, len(rows) // 4)
    high = {r["county_fips"] for r in rows[:cutoff]}
    return rank_by_fips, total_by_fips, high


def _golf_water_sites(conn: sqlite3.Connection):
    """Water-monitoring sites with >=1 detection of a turf-associated compound,
    for a nearby-monitoring cross-reference. CONTEXT ONLY — never attributed to a
    course. Returns [ {site_id, name, lat, lng, compounds:[...]} ]."""
    placeholders = ",".join("?" * len(golf_data.TURF_WATER_COMPOUNDS))
    rows = conn.execute(
        f"""SELECT s.site_id, s.site_name, s.latitude AS lat, s.longitude AS lng,
                   r.compound AS compound
              FROM water_quality_results r
              JOIN water_quality_sites s ON s.site_id = r.site_id
             WHERE r.detected = 1
               AND UPPER(r.compound) IN ({placeholders})
               AND s.latitude IS NOT NULL AND s.longitude IS NOT NULL""",
        tuple(sorted(golf_data.TURF_WATER_COMPOUNDS))).fetchall()
    by_site: dict = {}
    for r in rows:
        d = by_site.setdefault(r["site_id"], {
            "site_id": r["site_id"], "name": r["site_name"],
            "lat": r["lat"], "lng": r["lng"], "compounds": set()})
        d["compounds"].add((r["compound"] or "").title())
    for d in by_site.values():
        d["compounds"] = sorted(d["compounds"])
    return list(by_site.values())


def load_golf_courses(conn: sqlite3.Connection) -> int:
    """Load Michigan golf-course LOCATIONS from OpenStreetMap (Overpass), derive
    county + acreage + footprint geometry, and attach context-only cross-refs
    (county ag-use rank, nearest turf-compound water detection). No pesticide
    amounts are loaded or estimated — Michigan publishes none for golf courses."""
    log("Loading golf courses (OpenStreetMap via Overpass)...")
    cur = conn.cursor()

    try:
        payload = overpass_fetch(OVERPASS_GOLF_QUERY)
    except Exception as e:                           # noqa: BLE001
        log(f"  Overpass fetch failed: {e}", level="warn")
        record_source(
            conn, "osm_golf", "OpenStreetMap — Michigan golf courses (Overpass API)",
            "https://www.openstreetmap.org/copyright", "unavailable", 0,
            "Overpass fetch failed on this run; keeping any previously loaded data.")
        return 0

    locate = _build_county_locator()
    rank_by_fips, total_by_fips, high_use = _golf_county_ag_context(conn)
    water_sites = _golf_water_sites(conn)
    WATER_MAX_KM = 8.0

    courses: dict[str, dict] = {}
    for el in payload.get("elements", []):
        osm_type = el.get("type")
        if osm_type not in ("way", "relation"):
            continue
        tags = el.get("tags", {}) or {}
        name = (tags.get("name") or "").strip()
        if not name:
            continue                                 # unnamed features: skip (can't identify)
        geojson, rings = golf_data.geometry_geojson(osm_type, el)
        if rings:
            acres, clng, clat = golf_data.polygon_metrics(rings)
        else:
            # point-only fallback: use element center if present
            c = el.get("center") or {}
            clat, clng = c.get("lat"), c.get("lon")
            acres = None
        if clat is None or clng is None:
            continue
        # keep only points that land inside Michigan (defensive; query is bounded)
        fips, county = locate(clng, clat)

        oc, oc_label = golf_data.classify_ownership(tags)
        addr_parts = [tags.get("addr:housenumber"), tags.get("addr:street")]
        address = " ".join(p for p in addr_parts if p) or None

        rec = {
            "course_key": f"osm:{osm_type}/{el.get('id')}",
            "osm_type": osm_type, "osm_id": el.get("id"),
            "name": name,
            "operator": (tags.get("operator") or tags.get("owner") or "").strip() or None,
            "ownership_class": oc, "ownership_label": oc_label,
            "access": (tags.get("access") or "").strip() or None,
            "address": address,
            "city": (tags.get("addr:city") or "").strip().title() or None,
            "zip": (tags.get("addr:postcode") or "").strip() or None,
            "county": county, "county_fips": fips,
            "latitude": clat, "longitude": clng,
            "acres": round(acres, 1) if acres else None,
            "has_polygon": 1 if rings else 0,
            "geometry": json.dumps(geojson) if geojson else None,
            "website": (tags.get("website") or tags.get("contact:website")
                        or "").strip() or None,
            "high_ag_use": 1 if fips in high_use else 0,
            "county_ag_rank": rank_by_fips.get(fips),
            "county_ag_total_lbs": round(total_by_fips[fips]) if fips in total_by_fips else None,
        }
        # nearest turf-compound water-monitoring site within WATER_MAX_KM
        best = None
        for ws in water_sites:
            if abs(ws["lat"] - clat) > 0.12 or abs(ws["lng"] - clng) > 0.16:
                continue                             # ~13 km bbox pre-filter
            km = golf_data.haversine_km(clat, clng, ws["lat"], ws["lng"])
            if km <= WATER_MAX_KM and (best is None or km < best[0]):
                best = (km, ws)
        if best:
            km, ws = best
            rec["water_site_id"] = ws["site_id"]
            rec["water_site_name"] = ws["name"]
            rec["water_site_km"] = round(km, 1)
            rec["water_compounds"] = json.dumps(ws["compounds"][:8])
        courses[rec["course_key"]] = rec

    # light dedupe: same normalized name within ~500 m (a relation + a stray
    # member way, or a duplicated import). Keep the one with a polygon / more acres.
    def _nkey(r):
        return re.sub(r"[^a-z0-9]", "", (r["name"] or "").lower())
    kept: list[dict] = []
    for r in sorted(courses.values(),
                    key=lambda x: (x["has_polygon"], x["acres"] or 0), reverse=True):
        dup = False
        for k in kept:
            if _nkey(k) == _nkey(r) and golf_data.haversine_km(
                    r["latitude"], r["longitude"], k["latitude"], k["longitude"]) < 0.5:
                dup = True
                break
        if not dup:
            kept.append(r)

    cur.execute("DELETE FROM golf_courses")
    for r in kept:
        cur.execute(
            """INSERT OR REPLACE INTO golf_courses(
                 course_key, osm_type, osm_id, name, operator, ownership_class,
                 ownership_label, access, address, city, zip, county, county_fips,
                 latitude, longitude, acres, has_polygon, geometry, website,
                 high_ag_use, county_ag_rank, county_ag_total_lbs,
                 water_site_id, water_site_name, water_site_km, water_compounds,
                 source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (r["course_key"], r["osm_type"], r["osm_id"], r["name"], r.get("operator"),
             r["ownership_class"], r["ownership_label"], r.get("access"),
             r.get("address"), r.get("city"), r.get("zip"), r.get("county"),
             r.get("county_fips"), r["latitude"], r["longitude"], r.get("acres"),
             r["has_polygon"], r.get("geometry"), r.get("website"),
             r.get("high_ag_use", 0), r.get("county_ag_rank"),
             r.get("county_ag_total_lbs"), r.get("water_site_id"),
             r.get("water_site_name"), r.get("water_site_km"),
             r.get("water_compounds"), "OSM"),
        )
    conn.commit()

    total = len(kept)
    polys = sum(1 for r in kept if r["has_polygon"])
    muni = sum(1 for r in kept if r["ownership_class"] == "municipal")
    water_links = sum(1 for r in kept if r.get("water_site_id"))
    log(f"  golf courses: {total} ({polys} with footprint polygons, {muni} public/"
        f"municipal, {water_links} near turf-compound water detections)",
        level="ok" if total else "warn")
    record_source(
        conn, "osm_golf",
        "OpenStreetMap — Michigan golf courses (Overpass API)",
        "https://www.openstreetmap.org/copyright",
        "ok" if total else "unavailable", total,
        f"{total} Michigan golf courses from OpenStreetMap (leisure=golf_course) "
        f"via the Overpass API, {polys} with footprint polygons. Crowd-sourced — "
        f"coverage may be incomplete or out of date. LOCATIONS ONLY: no pesticide-"
        f"use amounts (Michigan publishes none for golf courses). © OpenStreetMap "
        f"contributors, ODbL.",
    )
    # Turf-management BMP references cited in the popup content (context sources).
    for sid, src in (
        ("gcsaa_bmp", golf_data.SOURCES[1]),
        ("msu_turf", golf_data.SOURCES[2]),
        ("ny_ag_toxic_fairways", golf_data.SOURCES[3]),
    ):
        record_source(conn, sid, src["title"], src["url"], "reference", 0, src["note"])
    return total


# ---------- PFAS (Michigan PFAS Action Response Team / EGLE, live) ----------
#
# Five live MPART feeds -> one pfas_features table (kind-discriminated). Sampling
# results are aggregated to their location; Public Water Supply results stay as
# hexbin polygons (never pinpointed). No site/concentration is ever fabricated.

def _arcgis_all(url: str, out_fields: str = "*", *, where: str = "1=1",
                geometry: bool = False, page: int = 2000, cap: int = 200000,
                max_offset: float | None = None) -> list:
    """Fetch ALL features from an ArcGIS FeatureServer/MapServer layer, paging via
    resultOffset (ordered by OBJECTID for stability). Returns raw feature dicts.

    max_offset (in outSR units — degrees for 4326) asks the server to GENERALIZE
    geometry, which both shrinks the transfer and gives us display-ready polygons
    without any client-side simplification."""
    out, offset = [], 0
    while True:
        base = {
            "where": where, "outFields": out_fields,
            "returnGeometry": "true" if geometry else "false", "outSR": "4326",
            "orderByFields": "OBJECTID", "resultOffset": offset,
            "resultRecordCount": page, "f": "json"}
        if geometry and max_offset:
            base["maxAllowableOffset"] = max_offset
        params = urllib.parse.urlencode(base)
        try:
            d = json.loads(http_get(f"{url}/query?{params}", timeout=120))
        except Exception:                    # noqa: BLE001 — retry once without ordering
            base.pop("orderByFields", None)
            params = urllib.parse.urlencode(base)
            d = json.loads(http_get(f"{url}/query?{params}", timeout=120))
        feats = d.get("features", [])
        out.extend(feats)
        if len(feats) < page or len(out) >= cap or not d.get("exceededTransferLimit", len(feats) == page):
            if len(feats) < page:
                break
        if len(feats) < page or len(out) >= cap:
            break
        offset += page
    return out


# Key PFAS analytes we summarise for surface water (value column, ppt/ng-L).
_SW_ANALYTES = [
    ("CAS1763231_PFOS", "PFOS"), ("CAS335671_PFOA", "PFOA"),
    ("CAS355464_PFHxS", "PFHxS"), ("CAS375951_PFNA", "PFNA"),
    ("CAS375735_PFBS", "PFBS"), ("CAS307244_PFHxA", "PFHxA"),
    ("CAS13252136_GenX", "GenX"),
]


def _poly_centroid(rings):
    """Rough area-weighted centroid of an ArcGIS polygon's rings ([[[x,y],...]])."""
    xs, ys, n = 0.0, 0.0, 0
    for ring in rings or []:
        for x, y in ring:
            xs += x; ys += y; n += 1
    return (xs / n, ys / n) if n else (None, None)


def _arcgis_rings_to_geojson(rings: list) -> dict | None:
    """Convert an ArcGIS polygon (list of rings) to a GeoJSON geometry.

    ArcGIS uses clockwise rings for outer boundaries and counter-clockwise for
    holes (opposite of GeoJSON, but Leaflet renders either winding). We classify
    each ring by its signed area so islands become separate polygons instead of
    being mistaken for holes — important for the handful of Great-Lakes tracts."""
    if not rings:
        return None

    def signed_area(ring):
        s = 0.0
        for i in range(len(ring) - 1):
            x1, y1 = ring[i][0], ring[i][1]
            x2, y2 = ring[i + 1][0], ring[i + 1][1]
            s += x1 * y2 - x2 * y1
        return s / 2.0

    outers, holes = [], []
    for r in rings:
        if len(r) < 4:
            continue
        (outers if signed_area(r) < 0 else holes).append(r)
    if not outers:                       # fall back: treat everything as outer
        outers = [r for r in rings if len(r) >= 4]
        holes = []
    if len(outers) == 1:
        return {"type": "Polygon", "coordinates": [outers[0]] + holes}
    # Multiple outer rings -> MultiPolygon; attach each hole to the first outer
    # that contains its first vertex (cheap point-in-ring test).
    def in_ring(pt, ring):
        x, y, inside = pt[0], pt[1], False
        j = len(ring) - 1
        for i in range(len(ring)):
            xi, yi = ring[i][0], ring[i][1]
            xj, yj = ring[j][0], ring[j][1]
            if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi):
                inside = not inside
            j = i
        return inside

    polys = [[o] for o in outers]
    for h in holes:
        for poly in polys:
            if in_ring(h[0], poly[0]):
                poly.append(h)
                break
    return {"type": "MultiPolygon", "coordinates": polys}


# Target-organ -> hi_<organ> column name in airtoxics_tracts.
_AIRTOX_HI_COLS = {organ: f"hi_{organ}" for organ, _lbl in airtoxics_data.HAZARD_ORGANS}


def _airtox_ensure_hi_columns(cur: sqlite3.Cursor) -> None:
    """Add the hi_<organ> columns to an existing airtoxics_tracts table (older DBs
    predating the 2019 upgrade). CREATE TABLE already defines them for fresh builds;
    this migrates in place so a load never fails on a legacy schema."""
    have = {r[1] for r in cur.execute("PRAGMA table_info(airtoxics_tracts)")}
    for col in _AIRTOX_HI_COLS.values():
        if col not in have:
            cur.execute(f"ALTER TABLE airtoxics_tracts ADD COLUMN {col} REAL")


def _airtox_xlsx_path(name: str) -> "Path":
    """Cache path for a downloaded AirToxScreen result file; fetch if absent."""
    path = AIRTOXICS_CACHE_DIR / name
    if not path.exists() or path.stat().st_size < 1_000_000:
        log(f"  downloading {name} ...")
        download_stream(f"{AIRTOXICS_FILE_BASE}/{name}", path, min_bytes=1_000_000)
    return path


def _airtox_tract_totals(path, *, want_sources=False, mi_only=True, ndigits=2):
    """Stream one AirToxScreen national result spreadsheet. Layout is fixed:
    cols 0-5 = State, EPA Region, County, FIPS(county), Tract(11-digit GEOID),
    Population; one 'Total ...' column (EPA's ROUNDED total, NOT trusted); then one
    column per source SUBGROUP. We recompute each tract total as the SUM of the
    subgroup columns (granular + self-consistent: total = sum over sources).

    Yields (geoid, county_fips, county_name, population, total, sources_dict) for
    every real census tract (skips the US/state/county summary rows). sources_dict
    is the eight-group aggregation when want_sources, else {}."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb[wb.sheetnames[0]]
    it = ws.iter_rows(values_only=True)
    header = list(next(it))
    # first column whose header starts with "Total" marks the risk/HI columns.
    ti = next(i for i, h in enumerate(header) if str(h or "").strip().lower().startswith("total"))
    group_of = {i: airtoxics_data.source_group_for_column(str(header[i]))
                for i in range(ti + 1, len(header))}
    for row in it:
        tract = str(row[4]) if row[4] is not None else ""
        if len(tract) != 11 or not tract.isdigit() or tract.endswith("000000"):
            continue  # US / state / county summary row, not a tract
        if mi_only and not tract.startswith("26"):
            continue
        total = 0.0
        sources = {k: 0.0 for _p, k, *_ in airtoxics_data.SOURCE_CATEGORIES} if want_sources else {}
        for i in range(ti + 1, len(header)):
            v = row[i]
            if not isinstance(v, (int, float)):
                continue
            total += v
            if want_sources:
                g = group_of.get(i)
                if g:
                    sources[g] += v
        cty = (str(row[2]).replace(" County", "").strip() or None) if row[2] else None
        pop = int(row[5]) if isinstance(row[5], (int, float)) else None
        yield (tract, str(row[3]) if row[3] else None, cty, pop,
               round(total, ndigits), {k: round(v, 3) for k, v in sources.items()})
    wb.close()


def _airtox_top_pollutants(path, mi_only=True):
    """Stream the cancer-risk-BY-POLLUTANT file; return {geoid: [[name, risk], ...]}
    with the six top contributing pollutants per Michigan tract."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb[wb.sheetnames[0]]
    it = ws.iter_rows(values_only=True)
    header = list(next(it))
    ti = next(i for i, h in enumerate(header) if str(h or "").strip().lower().startswith("total"))
    names = {}
    for i in range(ti + 1, len(header)):
        nm = str(header[i] or "")
        for suf in (" Cancer Risk (per million)", " Cancer Risk (per Million)"):
            if nm.endswith(suf):
                nm = nm[: -len(suf)]
        names[i] = airtoxics_data.pretty_pollutant_name(nm.strip())
    out = {}
    for row in it:
        tract = str(row[4]) if row[4] is not None else ""
        if len(tract) != 11 or not tract.isdigit() or tract.endswith("000000"):
            continue
        if mi_only and not tract.startswith("26"):
            continue
        polls = [[names[i], round(row[i], 3)] for i in range(ti + 1, len(header))
                 if isinstance(row[i], (int, float)) and row[i] > 0]
        polls.sort(key=lambda p: p[1], reverse=True)
        out[tract] = polls[:6]
    wb.close()
    return out


def load_airtoxics(conn: sqlite3.Connection) -> int:
    """Load EPA AirToxScreen 2019 cancer-risk + noncancer hazard-index SCREENING
    estimates for Michigan census tracts from EPA's national result spreadsheets.

    Per tract we store total cancer risk (in a million) — computed as the SUM of
    the source-subgroup columns, which equals the sum over pollutants and is far
    more granular/reliable than EPA's rounded Total column — the eight-group source
    breakdown, the top contributing pollutants, and the noncancer hazard index for
    five target organs (respiratory, neurological, immunological, kidney, liver).

    Geometry (2010 census tracts, unchanged across 2017-2019) is REUSED from the
    existing table by GEOID; on a fresh build with no geometry cached it is fetched
    once from the ATS_Risk_View layer. This REPLACES the prior assessment year —
    EPA cautions years are not comparable, so only one is ever stored."""
    log(f"Loading EPA AirToxScreen {AIRTOXICS_YEAR} risk + hazard index "
        "(Michigan census tracts)...")
    cur = conn.cursor()
    _airtox_ensure_hi_columns(cur)

    # 1. Geometry by GEOID: reuse what we already have; fetch from ArcGIS only if a
    #    fresh build has (almost) none. Geometry is the 2010-tract boundary and does
    #    not change between assessment years.
    geom_by = {r[0]: r[1] for r in cur.execute(
        "SELECT tract_geoid, geometry FROM airtoxics_tracts WHERE geometry IS NOT NULL")}
    log(f"  reusing {len(geom_by)} cached tract geometries")

    # 2. Cancer risk by source group -> per-tract total + 8-group breakdown, plus a
    #    national tract mean (over ALL US tracts) for the reference average.
    cancer_path = _airtox_xlsx_path(AIRTOXICS_CANCER_SRCGRP_FILE)
    mi = {}  # geoid -> record dict
    for geoid, cfips, cty, pop, total, sources in _airtox_tract_totals(
            cancer_path, want_sources=True, mi_only=True):
        mi[geoid] = {"tract_geoid": geoid, "county_fips": cfips, "county_name": cty,
                     "population": pop, "total_risk": total,
                     "sources": json.dumps(sources)}
    # national mean: stream the same file again over ALL tracts (cheap vs storing).
    nat_sum = nat_n = 0
    for _g, _c, _n, _p, total, _s in _airtox_tract_totals(
            cancer_path, want_sources=False, mi_only=False):
        nat_sum += total
        nat_n += 1
    national_avg = round(nat_sum / nat_n, 2) if nat_n else None
    log(f"  parsed {len(mi)} MI tracts (of {nat_n} US tracts)")

    # 3. Top pollutants.
    polls_by = _airtox_top_pollutants(_airtox_xlsx_path(AIRTOXICS_CANCER_POLL_FILE))

    # 4. Hazard index per target organ (total HI = sum of the subgroup columns).
    hi_by = {organ: {} for organ in AIRTOXICS_HI_FILES}
    for organ, fname in AIRTOXICS_HI_FILES.items():
        for geoid, _c, _n, _p, total, _s in _airtox_tract_totals(
                _airtox_xlsx_path(fname), want_sources=False, mi_only=True, ndigits=4):
            hi_by[organ][geoid] = total

    # 5. Build rows (reuse geometry; drop tracts with no geometry available).
    rows, mi_total_sum, missing_geom = [], 0.0, 0
    for geoid, rec in mi.items():
        geom = geom_by.get(geoid)
        if geom is None:
            missing_geom += 1
            continue
        rec["pollutants"] = json.dumps(polls_by.get(geoid, []))
        rec["geometry"] = geom
        for organ, col in _AIRTOX_HI_COLS.items():
            rec[col] = hi_by[organ].get(geoid)
        rows.append(rec)
        mi_total_sum += rec["total_risk"]
    if missing_geom:
        log(f"  {missing_geom} MI tracts had no cached geometry", level="warn")

    if len(rows) < 200:
        log(f"  only {len(rows)} tracts assembled — leaving air toxics unchanged",
            level="warn")
        airtoxics_data_record(conn, "skipped", 0)
        return 0

    # 6. REPLACE the table (never append a second year — not comparable).
    cols = (["tract_geoid", "county_fips", "county_name", "population", "total_risk",
             "sources", "pollutants"] + list(_AIRTOX_HI_COLS.values()) + ["geometry"])
    placeholders = ", ".join(f":{c}" for c in cols)
    cur.execute("DELETE FROM airtoxics_tracts")
    cur.executemany(
        f"INSERT OR REPLACE INTO airtoxics_tracts ({', '.join(cols)}) "
        f"VALUES ({placeholders})", rows)

    mi_avg = round(mi_total_sum / len(rows), 2) if rows else None
    cur.execute("DELETE FROM airtoxics_stats")
    cur.executemany("INSERT OR REPLACE INTO airtoxics_stats(key, value) VALUES (?, ?)",
                    [("national_avg", national_avg), ("mi_avg", mi_avg),
                     ("assessment_year", float(AIRTOXICS_YEAR))])

    airtoxics_data_record(conn, "ok", len(rows))
    conn.commit()
    log(f"  loaded {len(rows)} MI tracts · MI avg {mi_avg} / national {national_avg} "
        f"in-a-million · {AIRTOXICS_YEAR} assessment", level="ok")
    return len(rows)


def airtoxics_data_record(conn: sqlite3.Connection, status: str, rows: int) -> None:
    record_source(
        conn, "epa_airtoxics",
        "EPA AirToxScreen (2019 assessment) — census-tract cancer risk + hazard index",
        AIRTOXICS_HOME_URL, status, rows,
        "Modeled SCREENING estimates at census-tract level: cancer risk "
        "(chance-in-a-million, 70-yr outdoor lifetime) with source-category and "
        "pollutant breakdown, plus the noncancer hazard index for five target "
        "organs (respiratory, neurological, immunological, kidney, liver). Diesel "
        "PM is excluded from cancer totals (no cancer dose-response value) but its "
        "noncancer effects are included; 127 of 181 modeled air toxics have "
        "dose-response values. EPA cautions that assessment YEARS ARE NOT "
        "COMPARABLE (inventory, modeling, background and health-benchmark changes), "
        "so only one year is stored and it is never trended. Not a measurement; "
        "identifies areas for further study, not risk at a specific address.",
        coverage_start=AIRTOXICS_YEAR, coverage_end=AIRTOXICS_YEAR)


def load_aoc(conn: sqlite3.Connection) -> int:
    """Load Michigan Great Lakes Areas of Concern — boundary polygons + per-AOC
    Beneficial Use Impairment (BUI) status.

    Data-only: reads the committed boundary snapshot (app/aoc_boundaries.geojson,
    EPA's frozen 2020 files converted once by scripts/build_aoc.py) and the curated
    registry/BUIs in app/aoc_data.py (transcribed from EPA AOC pages). `counties`
    per AOC were derived by intersecting each polygon against michigan_counties.
    geojson — stored in the GeoJSON properties — never from a hand list. Two AOCs
    (White Lake, Muskegon Lake) have no published boundary file and are stored with
    NULL geometry/counties. No identifier joins an AOC to any other table."""
    log("Loading Great Lakes Areas of Concern (EPA/EGLE)...")
    cur = conn.cursor()
    geo: dict[str, dict] = {}
    gp = Path(__file__).with_name("aoc_boundaries.geojson")
    if gp.exists():
        try:
            fc = json.loads(gp.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            fc = {"features": []}
        for f in fc.get("features", []):
            props = f.get("properties") or {}
            slug = props.get("slug")
            if slug:
                geo[slug] = {"geometry": f.get("geometry"),
                             "counties": props.get("counties") or []}

    cur.execute("DELETE FROM aoc_areas")
    cur.execute("DELETE FROM aoc_bui")
    n_area = n_geom = n_bui = 0
    for slug, name, status, delisting, has_geom, url in aoc_data.AOCS:
        g = geo.get(slug) if has_geom else None
        geometry = json.dumps(g["geometry"]) if g and g.get("geometry") else None
        counties = json.dumps(g["counties"]) if g and g.get("counties") else None
        if geometry:
            n_geom += 1
        cur.execute(
            "INSERT OR REPLACE INTO aoc_areas(slug, name, status, delisting_date, "
            "counties, geometry, epa_url, note, source) VALUES (?,?,?,?,?,?,?,?,?)",
            (slug, name, status, delisting, counties, geometry, url,
             aoc_data.AOC_NOTES.get(slug), "EPA_EGLE_AOC"))
        n_area += 1
        for bui, st, rd, note in aoc_data.BUIS.get(slug, []):
            cur.execute(
                "INSERT INTO aoc_bui(aoc_slug, bui, status, removal_date, note, source_url) "
                "VALUES (?,?,?,?,?,?)", (slug, bui, st, rd, note, url))
            n_bui += 1

    n_del = sum(1 for a in aoc_data.AOCS if a[2] == "delisted")
    record_source(
        conn, "epa_aoc",
        "EPA/EGLE Great Lakes Areas of Concern — boundaries + beneficial use impairments",
        "https://www.epa.gov/great-lakes-aocs", "ok", n_area,
        f"{n_area} Michigan AOCs ({n_area - n_del} active / {n_del} delisted). Boundary "
        f"polygons are EPA's 2020 snapshot — {n_geom} of {n_area} have a published "
        f"boundary file (White Lake and Muskegon Lake do not; stored with no geometry, "
        f"not approximated). Counties are DERIVED from each polygon by intersecting "
        f"michigan_counties.geojson. BUI status ({n_bui} rows) was transcribed from each "
        f"AOC's own EPA page on {aoc_data.TRANSCRIBED_ON}; removal dates recorded only "
        f"where printed on the page. Delisting means all beneficial uses were restored "
        f"to conditions comparable to non-AOC Great Lakes waters, NOT that the site is "
        f"clean or contamination-free. No identifier joins an AOC to any other layer.",
        coverage_start="2020", coverage_end="2020")
    conn.commit()
    log(f"  loaded {n_area} AOCs ({n_geom} with geometry) + {n_bui} BUI rows", level="ok")
    return n_area


def load_pfas(conn: sqlite3.Connection) -> int:
    """Load Michigan PFAS features from the five live MPART/EGLE feeds, cross-link
    Sites/AOIs to the app's Superfund/TRI/landfill records, and insert them."""
    log("Loading PFAS features (Michigan MPART / EGLE, live)...")
    cur = conn.cursor()

    def _ckey(name):
        return (name or "").replace(".", "").replace(" county", "", 1).strip().lower()
    fips_by_lname = {_ckey(name): fips for fips, name in _county_fips_list(conn)}
    locate = _build_county_locator()

    def county_of(county_name, lat, lng):
        """Prefer the feed's county name; fall back to point-in-polygon."""
        fips = fips_by_lname.get(_ckey(county_name)) if county_name else None
        name = pfas_data.title_county(county_name)
        if not fips and lat is not None and lng is not None:
            fips, nm = locate(lng, lat)
            name = name or nm
        return name, fips

    # cross-link indexes (Sites/AOIs only)
    tri_by_fips, contam_by_fips = _build_crosslink_index(conn)
    landfill_by_fips: dict[str, list] = {}
    for r in conn.execute("SELECT site_key, name, operator, latitude, longitude, "
                          "county_fips FROM landfill_sites WHERE county_fips IS NOT NULL"):
        landfill_by_fips.setdefault(r["county_fips"], []).append(dict(r))

    rows: list[dict] = []
    counts = {}

    # ---- 1. Sites & Areas of Interest (flagship) ----
    try:
        for f in _arcgis_all(PFAS_SITES_URL):
            a = f.get("attributes", {})
            lat, lng = _to_float(a.get("Latitude")), _to_float(a.get("Longitude"))
            if lat is None or lng is None:
                continue
            is_aoi = (a.get("SiteOrAoi") or "").strip().lower().startswith("area")
            cname, fips = county_of(a.get("County"), lat, lng)
            rows.append({
                "feature_key": f"{'aoi' if is_aoi else 'site'}:{a.get('GlobalID') or a.get('OBJECTID')}",
                "kind": "aoi" if is_aoi else "site",
                "name": (a.get("Name") or "PFAS site").strip(),
                "site_type": (a.get("Type") or "").strip() or None,
                "address": (a.get("Address") or "").strip() or None,
                "city": (a.get("City") or "").strip().title() or None,
                "zip": str(a.get("ZipCode")).strip() if a.get("ZipCode") else None,
                "county": cname, "county_fips": fips, "latitude": lat, "longitude": lng,
                "residential_wells": (a.get("ResidentialWellsSampled") or "").strip() or None,
                "hyperlink": (a.get("WebpageSite") or "").strip() or None,
                "site_lead": (a.get("SiteLead") or "").strip() or None,
                "site_lead_email": (a.get("SiteLeadEmail") or "").strip() or None,
                "site_lead_phone": (a.get("SiteLeadPhone") or "").strip() or None,
                "summary": None,
                "props": {"site_or_aoi": a.get("SiteOrAoi"),
                          "additional_files": (a.get("WebpageAdditionalFiles") or "").strip() or None},
            })
        counts["sites_aois"] = sum(1 for r in rows if r["kind"] in ("site", "aoi"))
        log(f"  PFAS sites/AOIs: {counts['sites_aois']}", level="ok")
    except Exception as e:                   # noqa: BLE001
        log(f"  PFAS sites fetch failed: {e}", level="warn")

    # ---- 2. Surface water sampling (aggregate to location, max PFOS+PFOA) ----
    try:
        of = ",".join(["SiteCode", "CocSampleId", "CollectionDate", "Unit", "Waterbody",
                       "Longitude", "Latitude"]
                      + [c for c, _ in _SW_ANALYTES] + [c + "Flag" for c, _ in _SW_ANALYTES])
        best: dict = {}
        for f in _arcgis_all(PFAS_SURFACE_WATER_URL, of):
            a = f.get("attributes", {})
            lat, lng = _to_float(a.get("Latitude")), _to_float(a.get("Longitude"))
            if lat is None or lng is None:
                continue
            detected = {}
            for col, nm in _SW_ANALYTES:
                v, det = pfas_data.parse_ppt(a.get(col))
                flag = (a.get(col + "Flag") or "").strip().upper()
                if det and flag not in ("U", "ND"):
                    detected[nm] = v
            score = (detected.get("PFOS", 0) or 0) + (detected.get("PFOA", 0) or 0)
            key = a.get("SiteCode") or f"{lat:.5f},{lng:.5f}"
            prev = best.get(key)
            if prev is None or score > prev["_score"]:
                best[key] = {
                    "_score": score, "name": (a.get("CocSampleId") or a.get("SiteCode")
                                              or "Surface-water sample"),
                    "waterbody": a.get("Waterbody"), "unit": a.get("Unit") or "ng/L",
                    "date": pfas_data.epoch_to_iso(a.get("CollectionDate")),
                    "lat": lat, "lng": lng, "detected": detected,
                    "site_code": a.get("SiteCode")}
        for key, b in best.items():
            cname, fips = county_of(None, b["lat"], b["lng"])
            total = round(sum(b["detected"].values()), 1) if b["detected"] else None
            rows.append({
                "feature_key": f"sw:{key}", "kind": "surface_water",
                "name": str(b["name"]).strip(), "site_type": b["waterbody"],
                "county": cname, "county_fips": fips, "latitude": b["lat"], "longitude": b["lng"],
                "max_ppt": max(b["detected"].values()) if b["detected"] else None,
                "sample_date": b["date"],
                "summary": None,
                "props": {"waterbody": b["waterbody"], "unit": b["unit"],
                          "detected": {k: round(v, 1) for k, v in b["detected"].items()},
                          "total_key_pfas": total}})
        counts["surface_water"] = len(best)
        log(f"  PFAS surface-water locations: {len(best)}", level="ok")
    except Exception as e:                   # noqa: BLE001
        log(f"  PFAS surface-water fetch failed: {e}", level="warn")

    # ---- 3. Public Water Supply — hexbins + results (aggregate by HexID) ----
    try:
        agg: dict = {}
        for f in _arcgis_all(PFAS_PWS_RESULTS_URL,
                             "HexID,WSSN,SystemName,SampleDate,PFOS,PFOA"):
            a = f.get("attributes", {})
            hid = a.get("HexID")
            if hid is None:
                continue
            d = agg.setdefault(hid, {"systems": set(), "samples": 0, "detections": 0,
                                     "max_pfos": None, "max_pfoa": None, "latest": None})
            d["systems"].add(a.get("WSSN"))
            d["samples"] += 1
            pfos, dets = pfas_data.parse_ppt(a.get("PFOS"))
            pfoa, deta = pfas_data.parse_ppt(a.get("PFOA"))
            if dets or deta:
                d["detections"] += 1
            if pfos is not None:
                d["max_pfos"] = max(d["max_pfos"] or 0, pfos)
            if pfoa is not None:
                d["max_pfoa"] = max(d["max_pfoa"] or 0, pfoa)
            iso = pfas_data.epoch_to_iso(a.get("SampleDate"))
            if iso and (d["latest"] is None or iso > d["latest"]):
                d["latest"] = iso
        pws_n = 0
        for f in _arcgis_all(PFAS_PWS_HEXBIN_URL, "HexID", geometry=True):
            a = f.get("attributes", {})
            hid = a.get("HexID")
            g = f.get("geometry") or {}
            rings = g.get("rings")
            if hid not in agg or not rings:
                continue                     # only hexbins that actually have results
            clng, clat = _poly_centroid(rings)
            if clat is None:
                continue
            d = agg[hid]
            cname, fips = county_of(None, clat, clng)
            rows.append({
                "feature_key": f"pws:{hid}", "kind": "pws",
                "name": f"Public water supply area (hex {hid})",
                "county": cname, "county_fips": fips, "latitude": clat, "longitude": clng,
                "geometry": json.dumps({"type": "Polygon", "coordinates": rings}),
                "max_ppt": max(d["max_pfos"] or 0, d["max_pfoa"] or 0) or None,
                "sample_date": d["latest"], "summary": None,
                "props": {"systems": len([s for s in d["systems"] if s is not None]),
                          "samples": d["samples"], "detections": d["detections"],
                          "max_pfos": d["max_pfos"], "max_pfoa": d["max_pfoa"]}})
            pws_n += 1
        counts["pws"] = pws_n
        log(f"  PFAS public-water hexbins with results: {pws_n}", level="ok")
    except Exception as e:                   # noqa: BLE001
        log(f"  PFAS public-water fetch failed: {e}", level="warn")

    # ---- 4. Fish contaminant monitoring (sites + data aggregated by StationID) ----
    try:
        fagg: dict = {}
        for f in _arcgis_all(PFAS_FISH_DATA_URL,
                             "StationID,WaterBody,Species,CollectionDate,PFOSppb,PFOScode"):
            a = f.get("attributes", {})
            sid = a.get("StationID")
            if sid is None:
                continue
            d = fagg.setdefault(sid, {"species": set(), "samples": 0,
                                      "max_pfos_ppb": None, "latest": None})
            d["samples"] += 1
            if a.get("Species"):
                d["species"].add(a.get("Species"))
            pfos = _to_float(a.get("PFOSppb"))
            code = (a.get("PFOScode") or "").strip().upper()
            if pfos is not None and code not in ("U", "ND", "NA"):
                d["max_pfos_ppb"] = max(d["max_pfos_ppb"] or 0, pfos)
            iso = pfas_data.epoch_to_iso(a.get("CollectionDate"))
            if iso and (d["latest"] is None or iso > d["latest"]):
                d["latest"] = iso
        fish_n = 0
        for f in _arcgis_all(PFAS_FISH_SITES_URL,
                             "StationID,WaterBody,CountyName,SamplingLocation,Lat,Long"):
            a = f.get("attributes", {})
            sid = a.get("StationID")
            lat, lng = _to_float(a.get("Lat")), _to_float(a.get("Long"))
            if lat is None or lng is None:
                continue
            d = fagg.get(sid)
            cname, fips = county_of(a.get("CountyName"), lat, lng)
            rows.append({
                "feature_key": f"fish:{sid}", "kind": "fish",
                "name": (a.get("WaterBody") or "Fish sampling site").strip(),
                "site_type": (a.get("SamplingLocation") or "").strip() or None,
                "county": cname, "county_fips": fips, "latitude": lat, "longitude": lng,
                "hyperlink": MDHHS_EAT_SAFE_FISH_URL,
                "max_ppt": (d["max_pfos_ppb"] if d else None),   # note: fish is ppb, labelled in popup
                "sample_date": d["latest"] if d else None, "summary": None,
                "props": {"waterbody": a.get("WaterBody"),
                          "species": sorted(d["species"])[:8] if d else [],
                          "samples": d["samples"] if d else 0,
                          "max_pfos_ppb": d["max_pfos_ppb"] if d else None,
                          "unit": "ppb (fish tissue)"}})
            fish_n += 1
        counts["fish"] = fish_n
        log(f"  PFAS fish sampling sites: {fish_n}", level="ok")
    except Exception as e:                   # noqa: BLE001
        log(f"  PFAS fish fetch failed: {e}", level="warn")

    # ---- 5. Publicly Owned Treatment Works with PFAS data ----
    try:
        potw_n = 0
        for f in _arcgis_all(PFAS_POTW_URL):
            a = f.get("attributes", {})
            lat, lng = _to_float(a.get("Latitude")), _to_float(a.get("Longitude"))
            if lat is None or lng is None:
                continue
            cname, fips = county_of(a.get("County"), lat, lng)
            rows.append({
                "feature_key": f"potw:{a.get('GlobalID') or a.get('OBJECTID')}",
                "kind": "potw", "name": (a.get("Name") or "Treatment plant").strip(),
                "site_type": a.get("DischargeType"),
                "county": cname, "county_fips": fips, "latitude": lat, "longitude": lng,
                "hyperlink": (a.get("MiEnviroUrl") or "").strip() or None,
                "site_lead": (a.get("EGLEContact") or "").strip() or None,
                "site_lead_email": (a.get("ContactEmail") or "").strip() or None,
                "site_lead_phone": (a.get("ContactPhone") or "").strip() or None,
                "summary": None,
                "props": {"permit": a.get("PermitNumber"), "outfall": a.get("NPDESOutfall"),
                          "receiving_water": a.get("ReceivingWaterbody"),
                          "approved_ipp": a.get("ApprovedIPP"),
                          "exceeds_gw_criteria": a.get("ExceedsGwCleanUpCriteria")}})
            potw_n += 1
        counts["potw"] = potw_n
        log(f"  PFAS treatment plants (POTW): {potw_n}", level="ok")
    except Exception as e:                   # noqa: BLE001
        log(f"  PFAS POTW fetch failed: {e}", level="warn")

    # ---- cross-link Sites/AOIs to Superfund / TRI / landfill (precision-first) ----
    xlinks = 0
    for rec in rows:
        if rec["kind"] not in ("site", "aoi"):
            continue
        fips = rec["county_fips"]
        if not fips:
            continue
        c = _best_crosslink(rec, contam_by_fips.get(fips, []), "site_name", "company")
        if c:
            rec["contam_site_key"] = c["site_key"]; xlinks += 1
        t = _best_crosslink(rec, tri_by_fips.get(fips, []), "facility_name")
        if t:
            rec["tri_facility_id"] = t["facility_id"]
        lf = _best_crosslink(rec, landfill_by_fips.get(fips, []), "name", "operator")
        if lf:
            rec["landfill_site_key"] = lf["site_key"]

    cur.execute("DELETE FROM pfas_features")
    for r in rows:
        cur.execute(
            """INSERT OR REPLACE INTO pfas_features(
                 feature_key, kind, name, site_type, address, city, zip, county,
                 county_fips, latitude, longitude, geometry, residential_wells,
                 hyperlink, site_lead, site_lead_email, site_lead_phone, max_ppt,
                 sample_date, summary, props, contam_site_key, tri_facility_id,
                 landfill_site_key, source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (r["feature_key"], r["kind"], r.get("name"), r.get("site_type"),
             r.get("address"), r.get("city"), r.get("zip"), r.get("county"),
             r.get("county_fips"), r.get("latitude"), r.get("longitude"),
             r.get("geometry"), r.get("residential_wells"), r.get("hyperlink"),
             r.get("site_lead"), r.get("site_lead_email"), r.get("site_lead_phone"),
             r.get("max_ppt"), r.get("sample_date"), r.get("summary"),
             json.dumps(r.get("props") or {}), r.get("contam_site_key"),
             r.get("tri_facility_id"), r.get("landfill_site_key"), "EGLE_MPART"))
    conn.commit()

    # Attach the curated narratives (history + severity context) to the matching
    # live MPART records. The live feed stays the source of truth for location/
    # status/contact; this only adds context on top.
    try:
        n_narr = apply_pfas_narratives(conn)
        if n_narr:
            log(f"  applied {n_narr} curated PFAS narratives", level="ok")
    except Exception as e:                    # noqa: BLE001 — enrichment is optional
        log(f"  PFAS narrative apply failed: {e}", level="warn")

    total = len(rows)
    sites = counts.get("sites_aois", 0)
    status = "ok" if sites else ("partial" if total else "unavailable")
    log(f"  PFAS: {total} features ({sites} sites/AOIs, {xlinks} contamination "
        f"cross-links)", level="ok" if total else "warn")
    record_source(
        conn, "egle_mpart_pfas",
        "Michigan PFAS Action Response Team (MPART) / EGLE — PFAS data",
        MPART_HOME_URL, status, total,
        f"{total} PFAS features from five live EGLE/MPART ArcGIS feeds: "
        f"{sites} Sites & Areas of Interest, plus surface-water, public-water-"
        f"supply (hexbin), fish, and treatment-plant sampling. Live-updated; "
        f"investigation ongoing. Public water results are hexbins, not precise "
        f"locations, by EGLE design. No site or concentration is fabricated.")
    record_source(
        conn, "mdhhs_eat_safe_fish",
        "MDHHS Eat Safe Fish — Michigan fish consumption guidance",
        MDHHS_EAT_SAFE_FISH_URL, "reference", 0,
        "Official Michigan fish-consumption advisories (incl. PFOS). Fish PFAS "
        "sampling popups link here rather than inventing consumption advice.")
    record_source(
        conn, "mpart_hub",
        "EGLE PFAS Open Data Hub (ArcGIS)", MPART_HUB_URL, "reference", 0,
        "Live EGLE ArcGIS feeds behind the PFAS layer (sites/AOIs, surface water, "
        "public water supply, fish, treatment plants).")
    return total


def apply_pfas_narratives(conn: sqlite3.Connection) -> int:
    """Attach the hand-researched narratives in app/pfas_narratives.py to the
    matching live MPART site/AOI records (county + name-token match). Re-applied on
    every full loader run so a reload never loses the curated context. Only touches
    site/AOI rows; the live feed remains the source of truth for location/status.
    """
    from . import pfas_narratives

    cur = conn.cursor()
    applied = 0
    for r in cur.execute(
        "SELECT feature_key, name, county_fips FROM pfas_features "
        "WHERE kind IN ('site','aoi')").fetchall():
        rec = pfas_narratives.narrative_for(r["name"], r["county_fips"])
        if not rec:
            continue
        facts = {
            "peaks": rec.get("peaks") or [],
            "advisories": rec.get("advisories") or [],
            "status": rec.get("status") or None,
        }
        conn.execute(
            """UPDATE pfas_features
                  SET narrative = ?, narrative_title = ?, narrative_facts = ?,
                      narrative_refs = ?, narrative_source = 'curated'
                WHERE feature_key = ?""",
            (rec.get("narrative"), rec.get("title"), json.dumps(facts),
             json.dumps(rec.get("refs") or []), r["feature_key"]))
        applied += 1
    conn.commit()
    return applied


# ---------- Underground Storage Tanks (EGLE RRD) ----------
#
# The most common near-home contamination source (~6,400 open leaking releases).
# Part 211 licensed tanks and Part 213 leaking tanks are kept strictly distinct
# so a working gas station never looks like a contaminated site. No fabrication.

def load_ust(conn: sqlite3.Connection) -> int:
    """Load all Michigan Underground Storage Tank sites from EGLE's RRD open-data
    layer, classify each (open leaking / closed leaking / licensed), and cross-
    link OPEN releases to the app's contamination/Superfund records."""
    log("Loading Underground Storage Tanks (EGLE RRD, live)...")
    cur = conn.cursor()

    def _ckey(name):
        return (name or "").replace(".", "").strip().lower()
    fips_by_lname = {_ckey(name): fips for fips, name in _county_fips_list(conn)}
    locate = _build_county_locator()
    _, contam_by_fips = _build_crosslink_index(conn)

    try:
        feats = _arcgis_all(UST_URL)
    except Exception as e:                       # noqa: BLE001
        log(f"  UST fetch failed: {e}", level="warn")
        record_source(conn, "egle_ust", "Michigan EGLE — Underground Storage Tanks",
                      EGLE_UST_HOME_URL, "unavailable", 0,
                      "EGLE RRD UST fetch failed this run; keeping prior data.")
        return 0

    rows = []
    for f in feats:
        a = f.get("attributes", {})
        lat, lng = _to_float(a.get("Latitude")), _to_float(a.get("Longitude"))
        if lat is None or lng is None:
            continue
        prog = a.get("RegulatoryProgram")
        try:
            prog = int(prog) if prog is not None else None
        except (TypeError, ValueError):
            prog = None
        cat = ust_data.classify(a.get("Open_Release"), a.get("Total_Release"), prog)
        method = (a.get("HorizontalCollectionMethod") or "").strip()
        ml = method.lower()
        addr_matched = 1 if "address match" in ml else 0
        method_short = ("Address-matched (approximate)" if addr_matched
                        else "GPS" if "gps" in ml
                        else "Interpolation/other" if method else None)
        cname = a.get("County")
        fips = fips_by_lname.get(_ckey(cname))
        cty = (cname or "").title() or None
        if not fips:
            fips, nm = locate(lng, lat)
            cty = cty or nm
        fid = a.get("FacilityID")
        rows.append({
            "site_key": f"ust:{fid or a.get('OBJECTID')}", "facility_id": fid,
            "facility_name": (a.get("FacilityName") or "Storage-tank facility").strip(),
            "category": cat, "regulatory_program": prog,
            "address": (a.get("Address") or "").strip() or None,
            "city": (a.get("City") or "").strip().title() or None,
            "zip": (a.get("ZipCode") or "").strip() or None,
            "county": cty, "county_fips": fips, "latitude": lat, "longitude": lng,
            "project_manager": (a.get("ProjectManager") or "").strip() or None,
            "work_unit": (a.get("WorkUnit") or "").strip() or None,
            "total_tanks": a.get("Total_Tank"), "active_tanks": a.get("Active_Tank"),
            "total_release": a.get("Total_Release"), "open_release": a.get("Open_Release"),
            "closed_release": a.get("Closed_Release"),
            "release_status": (a.get("ReleaseStatus") or "").strip() or None,
            "current_classification": (a.get("CurrentClassification") or "").strip() or None,
            "highest_classification": (a.get("HighestClassification") or "").strip() or None,
            "risk_condition": (a.get("RiskCondition") or "").strip() or None,
            "has_bea": (a.get("HasBEA") or "").strip() or None,
            "horizontal_accuracy": _to_float(a.get("HorizontalAccuracy")),
            "collection_method": method_short, "address_matched": addr_matched,
            "reference_point": (a.get("ReferencePoint") or "").strip() or None,
            "facility_url": None,
            "last_updated": pfas_data.epoch_to_iso(a.get("LastUpdated")),
            "name": (a.get("FacilityName") or "").strip(),   # for _best_crosslink
        })

    # Cross-link OPEN leaking releases to the app's contamination/Superfund records
    # (precision-first: shared name tokens + proximity, never coordinates alone).
    xlinks = 0
    for rec in rows:
        if rec["category"] != "leaking_open" or not rec["county_fips"]:
            continue
        c = _best_crosslink(rec, contam_by_fips.get(rec["county_fips"], []),
                            "site_name", "company")
        if c:
            rec["contam_site_key"] = c["site_key"]; xlinks += 1

    cur.execute("DELETE FROM ust_sites")
    cur.executemany(
        """INSERT OR REPLACE INTO ust_sites(
             site_key, facility_id, facility_name, category, regulatory_program,
             address, city, zip, county, county_fips, latitude, longitude,
             project_manager, work_unit, total_tanks, active_tanks, total_release,
             open_release, closed_release, release_status, current_classification,
             highest_classification, risk_condition, has_bea, horizontal_accuracy,
             collection_method, address_matched, reference_point, facility_url,
             last_updated, contam_site_key, source)
           VALUES (:site_key,:facility_id,:facility_name,:category,:regulatory_program,
             :address,:city,:zip,:county,:county_fips,:latitude,:longitude,
             :project_manager,:work_unit,:total_tanks,:active_tanks,:total_release,
             :open_release,:closed_release,:release_status,:current_classification,
             :highest_classification,:risk_condition,:has_bea,:horizontal_accuracy,
             :collection_method,:address_matched,:reference_point,:facility_url,
             :last_updated,:contam_site_key,'EGLE_RRD')""",
        [{**r, "contam_site_key": r.get("contam_site_key")} for r in rows])
    conn.commit()

    total = len(rows)
    n_open = sum(1 for r in rows if r["category"] == "leaking_open")
    n_closed = sum(1 for r in rows if r["category"] == "leaking_closed")
    n_lic = sum(1 for r in rows if r["category"] == "licensed")
    log(f"  USTs: {total} ({n_open} open leaking, {n_closed} closed/remediated, "
        f"{n_lic} licensed; {xlinks} contamination cross-links)",
        level="ok" if total else "warn")
    record_source(
        conn, "egle_ust",
        "Michigan EGLE — Underground Storage Tanks (Part 211 / Part 213)",
        EGLE_UST_HOME_URL, "ok" if total else "unavailable", total,
        f"{total} registered UST facilities from EGLE's Remediation & "
        f"Redevelopment open data (live): {n_open} with an open leaking release "
        f"(Part 213 corrective action), {n_closed} with closed/remediated "
        f"releases, {n_lic} licensed-only (Part 211). Unregistered / abandoned "
        f"tanks (incl. most residential heating-oil tanks) are not included. "
        f"Point locations vary in accuracy. No site or status is fabricated.")
    record_source(
        conn, "egle_ride",
        "EGLE RIDE — Remediation Information Data Exchange (per-site mapper)",
        EGLE_RIDE_URL, "reference", 0,
        "EGLE's interactive viewer for per-site release status, classification, "
        "and corrective-action detail behind the UST layer.")
    return total


# ---------- Part 201 contamination sites + land use restrictions (EGLE RRD) ----------

def load_part201(conn: sqlite3.Connection) -> int:
    """Load Michigan's Part 201 contaminated-sites inventory (EGLE RRD layer 0)
    and the Land Resource Use Restriction points/polygons (layers 4 and 5).

    Everything is stored as EGLE publishes it: RiskCondition, Contaminants and
    the restriction type/status codes are verbatim — never recoded, ranked or
    collapsed into a severity scale. No joins to contamination_sites /
    echo_facilities / tri_facility / ust_sites: EGLE's SiteID is a state-only
    key with no federal counterpart, so overlapping places stay separate
    records. Restrictions DO link to sites by ID (location_id = site_id for
    ProgramType 'Part 201'); that link is stored, not resolved into a join."""
    log("Loading Part 201 contamination sites (EGLE RRD, live)...")
    cur = conn.cursor()

    def _ckey(name):
        return (name or "").replace(".", "").strip().lower()
    fips_by_lname = {_ckey(name): fips for fips, name in _county_fips_list(conn)}
    locate = _build_county_locator()

    try:
        feats = _arcgis_all(PART201_SITES_URL)
    except Exception as e:                       # noqa: BLE001
        log(f"  Part 201 fetch failed: {e}", level="warn")
        record_source(conn, "egle_part201",
                      "Michigan EGLE — Part 201 Environmental Contamination Sites",
                      PART201_HOME_URL, "unavailable", 0,
                      "EGLE RRD Part 201 fetch failed this run; keeping prior data.")
        return 0

    rows, fips_by_name, fips_by_pip = [], 0, 0
    seen_keys: set[str] = set()
    for f in feats:
        a = f.get("attributes", {})
        # Layer geometry is multipoint in a projected CRS, but EGLE publishes
        # Latitude/Longitude as plain attributes — use those, never the shape.
        lat, lng = _to_float(a.get("Latitude")), _to_float(a.get("Longitude"))
        cname = a.get("County")
        fips = fips_by_lname.get(_ckey(cname))
        cty = (cname or "").strip() or None
        if fips:
            fips_by_name += 1
        elif lat is not None and lng is not None:
            fips, nm = locate(lng, lat)
            cty = cty or nm
            if fips:
                fips_by_pip += 1
        sid = (a.get("SiteID") or "").strip() or None
        key = f"part201:{sid or a.get('OBJECTID')}"
        if key in seen_keys:                     # duplicate SiteID — keep both rows
            key = f"part201:{sid}:{a.get('OBJECTID')}"
        seen_keys.add(key)
        rows.append({
            "site_key": key, "site_id": sid,
            "site_name": (a.get("SiteName") or "").strip() or None,
            "address": (a.get("Address") or "").strip() or None,
            "city": (a.get("City") or "").strip() or None,
            "zip": (str(a.get("ZipCode")) if a.get("ZipCode") is not None else "").strip() or None,
            "county": cty, "county_fips": fips,
            "latitude": lat, "longitude": lng,
            "business_type": (a.get("BusinessType") or "").strip() or None,
            "risk_condition": (a.get("RiskCondition") or "").strip() or None,
            "contaminants": (a.get("Contaminants") or "").strip() or None,
            "has_bea_or_nom": (a.get("HasBeaOrNom") or "").strip() or None,
            "horizontal_datum": (a.get("HorizontalReferenceDatum") or "").strip() or None,
            "collection_method": (a.get("HorizontalCollectionMethod") or "").strip() or None,
            "horizontal_accuracy": _to_float(a.get("HorizontalAccuracy")),
            "reference_point": (a.get("ReferencePoint") or "").strip() or None,
            "source_map_scale": a.get("SourceMapScale"),
            # yes, EGLE's service really spells the field 'ProjectManaager'
            "project_manager": (a.get("ProjectManaager") or "").strip() or None,
            "last_updated": pfas_data.epoch_to_iso(a.get("LastUpdated")),
        })

    cur.execute("DELETE FROM part201_sites")
    cur.executemany(
        """INSERT OR REPLACE INTO part201_sites(
             site_key, site_id, site_name, address, city, zip, county,
             county_fips, latitude, longitude, business_type, risk_condition,
             contaminants, has_bea_or_nom, horizontal_datum, collection_method,
             horizontal_accuracy, reference_point, source_map_scale,
             project_manager, last_updated, source)
           VALUES (:site_key,:site_id,:site_name,:address,:city,:zip,:county,
             :county_fips,:latitude,:longitude,:business_type,:risk_condition,
             :contaminants,:has_bea_or_nom,:horizontal_datum,:collection_method,
             :horizontal_accuracy,:reference_point,:source_map_scale,
             :project_manager,:last_updated,'EGLE_RRD_PART201')""", rows)
    conn.commit()
    unresolved = len(rows) - fips_by_name - fips_by_pip
    log(f"  Part 201 sites: {len(rows)} (county FIPS: {fips_by_name} by name, "
        f"{fips_by_pip} by point-in-polygon, {unresolved} unresolved)",
        level="ok" if rows else "warn")

    # --- layers 4/5: Land Resource Use Restrictions (institutional controls) ---
    lur_rows = []
    seen_lur: set[str] = set()
    for url, layer in ((PART201_LUR_POINTS_URL, "point"),
                       (PART201_LUR_POLYS_URL, "polygon")):
        try:
            lfeats = _arcgis_all(url, geometry=True)
        except Exception as e:                   # noqa: BLE001
            log(f"  LUR {layer} fetch failed: {e}", level="warn")
            continue
        for f in lfeats:
            a = f.get("attributes", {})
            g = f.get("geometry") or {}
            if layer == "point":
                lat, lng, gj = _to_float(g.get("y")), _to_float(g.get("x")), None
            else:
                geom = _arcgis_rings_to_geojson(g.get("rings"))
                gj = json.dumps(geom) if geom else None
                lng, lat = _poly_centroid(g.get("rings"))
            fips = None
            if lat is not None and lng is not None:
                fips, _nm = locate(lng, lat)
            kid = a.get("KermitId")
            kid = str(int(kid)) if kid is not None else None
            key = f"lur:{'pt' if layer == 'point' else 'poly'}:{kid or a.get('OBJECTID')}"
            if key in seen_lur:
                key = f"{key}:{a.get('OBJECTID')}"
            seen_lur.add(key)
            lur_rows.append({
                "restriction_key": key, "layer": layer, "kermit_id": kid,
                "restriction_type": a.get("RestrictionType"),
                "land_use_restriction_type":
                    (a.get("LandUseRestrictionType") or "").strip() or None,
                "restriction_status": a.get("RestrictionStatus"),
                "facility_name": (a.get("FacilityName") or "").strip() or None,
                "address": (a.get("Address") or "").strip() or None,
                "city": (a.get("City") or "").strip() or None,
                "zip": (str(a.get("ZipCode")) if a.get("ZipCode") is not None else "").strip() or None,
                "county_fips": fips,
                "egle_reference_number":
                    (a.get("EgleReferenceNumber") or "").strip() or None,
                "mg_entity_cd": (a.get("MgEntityCd") or "").strip() or None,
                "program_type": (a.get("ProgramType") or "").strip() or None,
                "deed_date": pfas_data.epoch_to_iso(a.get("DeedDate")),
                "acres": _to_float(a.get("Acres")),
                "square_miles": _to_float(a.get("SquareMiles")),
                "location_id": (a.get("LocationId") or "").strip() or None,
                "latitude": lat, "longitude": lng, "geometry": gj,
                "last_edited": pfas_data.epoch_to_iso(a.get("LastEditedDate")),
            })

    cur.execute("DELETE FROM part201_restrictions")
    cur.executemany(
        """INSERT OR REPLACE INTO part201_restrictions(
             restriction_key, layer, kermit_id, restriction_type,
             land_use_restriction_type, restriction_status, facility_name,
             address, city, zip, county_fips, egle_reference_number,
             mg_entity_cd, program_type, deed_date, acres, square_miles,
             location_id, latitude, longitude, geometry, last_edited, source)
           VALUES (:restriction_key,:layer,:kermit_id,:restriction_type,
             :land_use_restriction_type,:restriction_status,:facility_name,
             :address,:city,:zip,:county_fips,:egle_reference_number,
             :mg_entity_cd,:program_type,:deed_date,:acres,:square_miles,
             :location_id,:latitude,:longitude,:geometry,:last_edited,
             'EGLE_RRD_LUR')""", lur_rows)
    conn.commit()

    # Link stats (reported, not joined): Part 201 restrictions reference sites
    # via location_id = site_id; Part 213 rows carry UST facility IDs instead.
    site_ids = {r["site_id"] for r in rows if r["site_id"]}
    p201_lur = [r for r in lur_rows if r["program_type"] == "Part 201"]
    linked = [r for r in p201_lur if r["location_id"] in site_ids]
    sites_restricted = len({r["location_id"] for r in linked})
    log(f"  Land use restrictions: {len(lur_rows)} "
        f"({sum(1 for r in lur_rows if r['layer'] == 'point')} points, "
        f"{sum(1 for r in lur_rows if r['layer'] == 'polygon')} polygons); "
        f"{len(p201_lur)} are Part 201, {len(linked)} resolve to a loaded site "
        f"({sites_restricted} distinct sites)", level="ok" if lur_rows else "warn")

    record_source(
        conn, "egle_part201",
        "Michigan EGLE — Part 201 Environmental Contamination Sites",
        PART201_HOME_URL, "ok" if rows else "unavailable", len(rows),
        f"{len(rows)} Part 201 sites + {len(lur_rows)} land-use-restriction "
        f"records (institutional controls) from EGLE's RRD open-data ArcGIS "
        f"service, stored verbatim (RiskCondition/Contaminants never recoded). "
        f"EGLE's own caveat: this layer \"does not include all of the "
        f"facilities that are subject to regulation under Part 201 because "
        f"owners are not required to inform EGLE about the facilities and can "
        f"pursue cleanup independently. Facilities that are not known to EGLE "
        f"are not on the Inventory, nor are locations with releases that "
        f"resulted in low environmental impact.\" Absence from this layer "
        f"proves nothing about a property.")
    return len(rows)


# ---------- EPA Toxics Release Inventory (TRI) ----------

# Exact column headers we read out of the mv_tri_basic_download CSV.
_TRI_COL = {
    "year": "year", "fid": "trifd", "name": "facility name",
    "addr": "street address", "city": "city", "county": "county",
    "lat": "latitude", "lng": "longitude", "parent": "parent co name",
    "naics": "primary naics", "sector": "industry sector",
    "fed": "federal facility",
    "chem": "chemical", "cas": "cas#", "pfas": "pfas", "carc": "carcinogen",
    "fug_air": "5.1 - fugitive air", "stack_air": "5.2 - stack air",
    "water": "5.3 - water", "underground": "5.4 - underground",
    "onsite_total": "on-site release total",
}


def _tri_num(v) -> float:
    """Parse a TRI quantity cell to pounds. Cells look like '1290.0000000000',
    scientific-notation zeros like '0E-10', 'NA', or ''. All coerce to float;
    blanks/NA -> 0.0."""
    if v is None:
        return 0.0
    s = str(v).strip()
    if not s or s.upper() == "NA":
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _tri_fetch_year(year: int) -> Path | None:
    """Download one year's Michigan TRI basic-download CSV to the cache. Reuses
    an existing cached file unless a force-refresh is requested (finalized TRI
    years are immutable). Returns the path, or None if the fetch failed."""
    TRI_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = TRI_CACHE_DIR / f"tri_{TRI_STATE_ABBR}_{year}.csv"
    if not _need_download(path, 200, force=FORCE_REFRESH):
        return path
    url = TRI_MV_URL.format(state=TRI_STATE_ABBR, year=year)
    try:
        n = download_stream(url, path, timeout=180, attempts=4, min_bytes=1)
        log(f"  TRI {year}: downloaded {n:,} bytes", level="ok")
        return path
    except Exception as e:                                # noqa: BLE001
        log(f"  TRI {year}: download failed ({e})", level="warn")
        return None


def load_tri_data(conn: sqlite3.Connection) -> int:
    """Load EPA Toxics Release Inventory releases for Michigan across the
    available reporting years into tri_facility + tri_release.

    Source: EPA Envirofacts `mv_tri_basic_download` view — one flat row per
    facility/chemical/year, filtered to MI (st=MI). All quantities are in
    pounds. Pathways: air = fugitive + stack; water; underground; land is the
    on-site remainder (total - air - water - underground) so the four pathways
    always sum to the reported on-site total without double-counting the many
    RCRA land-disposal sub-columns.
    """
    log("Loading EPA Toxics Release Inventory (TRI) for Michigan...")
    cur = conn.cursor()
    cur.execute("DELETE FROM tri_release")
    cur.execute("DELETE FROM tri_facility")
    conn.commit()

    # Normalize county names for matching: TRI writes "ST JOSEPH" / "ST. CLAIR"
    # in caps with inconsistent periods, vs the counties table's "St. Joseph".
    def _norm_county(s: str) -> str:
        return " ".join((s or "").upper().replace(".", "").split())

    name_to_fips = {_norm_county(r["name"]): r["fips"]
                    for r in conn.execute("SELECT name, fips FROM counties")}

    C = _TRI_COL
    facilities: dict[str, dict] = {}     # fid -> attributes (from most recent year)
    releases: list[tuple] = []
    years_seen: set[int] = set()
    unmatched: set[str] = set()

    def _flt(v):
        try:
            return float(v) if v not in (None, "", "NA") else None
        except (ValueError, TypeError):
            return None

    for year in range(TRI_START_YEAR, TRI_END_YEAR + 1):
        path = _tri_fetch_year(year)
        if path is None:
            continue
        try:
            with path.open(newline="", encoding="utf-8", errors="replace") as fh:
                rows = list(csv.DictReader(fh))
        except OSError as e:
            log(f"  TRI {year}: read failed ({e})", level="warn")
            continue
        if not rows or C["fid"] not in (rows[0].keys() if rows else ()):
            continue
        year_rows = 0
        for row in rows:
            fid = (row.get(C["fid"]) or "").strip()
            chem = (row.get(C["chem"]) or "").strip()
            if not fid or not chem:
                continue
            row_year = int(_flt(row.get(C["year"])) or year)

            county = (row.get(C["county"]) or "").strip()
            fips = name_to_fips.get(_norm_county(county))
            if county and not fips:
                unmatched.add(county)

            attrs = {
                "facility_name": (row.get(C["name"]) or "").strip(),
                "street_address": (row.get(C["addr"]) or "").strip() or None,
                "city": (row.get(C["city"]) or "").strip() or None,
                "county": county or None,
                "county_fips": fips,
                "latitude": _flt(row.get(C["lat"])),
                "longitude": _flt(row.get(C["lng"])),
                "parent_company": (row.get(C["parent"]) or "").strip() or None,
                "naics_code": (row.get(C["naics"]) or "").strip() or None,
                "industry_sector": (row.get(C["sector"]) or "").strip() or None,
                "federal_facility": 1 if (row.get(C["fed"]) or "").strip().upper()
                                    in ("YES", "TRUE", "1") else 0,
                "_year": row_year,
            }
            prev = facilities.get(fid)
            if prev is None or attrs["_year"] >= prev["_year"]:
                facilities[fid] = attrs

            fug = _tri_num(row.get(C["fug_air"]))
            stk = _tri_num(row.get(C["stack_air"]))
            water = _tri_num(row.get(C["water"]))
            ug = _tri_num(row.get(C["underground"]))
            total = _tri_num(row.get(C["onsite_total"]))
            air = fug + stk
            land = max(0.0, total - air - water - ug)
            releases.append((
                fid, row_year, chem,
                (row.get(C["cas"]) or "").strip() or None,
                1 if (row.get(C["pfas"]) or "").strip().upper() == "YES" else 0,
                1 if (row.get(C["carc"]) or "").strip().upper() == "YES" else 0,
                fug, stk, air, water, ug, land, total,
            ))
            year_rows += 1
        if year_rows:
            years_seen.add(year)
            log(f"  TRI {year}: {year_rows:,} release records", level="info")

    if not releases:
        record_source(
            conn, "epa_tri",
            "EPA Toxics Release Inventory (TRI) — Envirofacts",
            "https://www.epa.gov/toxics-release-inventory-tri-program",
            "unavailable", 0,
            "TRI fetch returned no data (Envirofacts unavailable or view changed).")
        conn.commit()
        log("  TRI: no data loaded", level="warn")
        return 0

    for fid, a in facilities.items():
        cur.execute(
            """INSERT INTO tri_facility(
                 facility_id, facility_name, street_address, city, county,
                 county_fips, latitude, longitude, parent_company, naics_code,
                 industry_sector, federal_facility)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (fid, a["facility_name"], a["street_address"], a["city"], a["county"],
             a["county_fips"], a["latitude"], a["longitude"], a["parent_company"],
             a["naics_code"], a["industry_sector"], a["federal_facility"]))
    cur.executemany(
        """INSERT INTO tri_release(
             facility_id, year, chemical, cas, is_pfas, is_carcinogen,
             fugitive_air_lbs, stack_air_lbs, air_lbs, water_lbs,
             underground_lbs, land_lbs, total_lbs)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        releases)
    conn.commit()

    y0, y1 = (min(years_seen), max(years_seen)) if years_seen else (None, None)
    if unmatched:
        log(f"  TRI: {len(unmatched)} unmatched county name(s): "
            f"{sorted(unmatched)[:10]}", level="warn")
    record_source(
        conn, "epa_tri",
        "EPA Toxics Release Inventory (TRI) — Envirofacts",
        "https://www.epa.gov/toxics-release-inventory-tri-program",
        "ok", len(releases),
        f"{len(facilities):,} MI facilities; {len(releases):,} "
        f"facility-chemical-year release records, {y0}-{y1}. Self-reported "
        f"annually under EPCRA. Envirofacts mv_tri_basic_download (st=MI).",
        coverage_start=str(y0) if y0 else None,
        coverage_end=str(y1) if y1 else None,
    )
    conn.commit()
    log(f"  TRI: {len(facilities):,} facilities, {len(releases):,} releases "
        f"({y0}-{y1})", level="ok")
    return len(releases)


# ---------- driver ----------

def load_wind_data(conn: sqlite3.Connection) -> int:
    """Fetch growing-season (Apr-Sep) hourly wind from IEM ASOS for the key
    Michigan stations and build a per-station wind rose. Stores one aggregate
    row per station (month=0, season='growing') into wind_data.
    """
    WIND_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    y0, y1 = min(WIND_YEARS), max(WIND_YEARS)
    m0, m1 = WIND_SEASON_MONTHS
    years_label = f"{y0}-{y1}"
    conn.execute("DELETE FROM wind_data")

    inserted = 0
    for st in MI_ASOS_STATIONS:
        sid = st["id"]
        # One request per station spanning the whole window; filter months in code.
        url = (
            f"{IEM_ASOS_URL}?station={sid}&data=drct&data=sped"
            f"&year1={y0}&month1=1&day1=1&year2={y1}&month2=12&day2=31"
            "&tz=America/Detroit&format=onlycomma&latlon=yes"
            "&missing=M&trace=T&direct=no&report_type=3&report_type=4"
        )
        cache = WIND_CACHE_DIR / f"{sid}.csv"
        try:
            if not cache.exists() or cache.stat().st_size < 200:
                log(f"IEM ASOS {sid} -> downloading growing-season wind...")
                size = download_to(url, cache, timeout=180)
                log(f"  fetched {size/1024:.0f} KB -> {cache.name}", level="ok")
        except Exception as e:
            log(f"  IEM {sid} download failed: {e}", level="warn")
            continue

        counts = {d: 0 for d in DIRS_16}
        spd_sum = {d: 0.0 for d in DIRS_16}
        n_dir = 0            # non-calm obs with a valid direction
        n_speed = 0          # obs with a valid speed
        n_calm = 0           # obs with speed < 3 mph
        speed_total = 0.0
        lat_acc = lon_acc = 0.0
        n_pos = 0

        try:
            with cache.open("r", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    valid = row.get("valid") or ""
                    # 'YYYY-MM-DD HH:MM' -> month
                    try:
                        month = int(valid[5:7])
                    except ValueError:
                        continue
                    if not (m0 <= month <= m1):
                        continue
                    try:
                        sped = float(row.get("sped"))
                    except (TypeError, ValueError):
                        continue
                    n_speed += 1
                    speed_total += sped
                    try:
                        la = float(row.get("lat")); lo = float(row.get("lon"))
                        lat_acc += la; lon_acc += lo; n_pos += 1
                    except (TypeError, ValueError):
                        pass
                    if sped < 3.0:
                        n_calm += 1
                        continue    # calm: direction not meaningful
                    try:
                        drct = float(row.get("drct"))
                    except (TypeError, ValueError):
                        continue
                    d = deg_to_dir16(drct)
                    counts[d] += 1
                    spd_sum[d] += sped
                    n_dir += 1
        except Exception as e:
            log(f"  IEM {sid} parse failed: {e}", level="warn")
            continue

        if n_speed == 0 or n_dir == 0:
            log(f"  IEM {sid}: no growing-season obs, skipping", level="warn")
            continue

        speed_by_dir = {d: round(spd_sum[d] / counts[d], 2) if counts[d] else 0.0
                        for d in DIRS_16}
        prevailing = max(DIRS_16, key=lambda d: counts[d])
        lat = lat_acc / n_pos if n_pos else st["lat"]
        lon = lon_acc / n_pos if n_pos else st["lon"]

        conn.execute(
            """INSERT INTO wind_data(
                  station_id, station_name, latitude, longitude, county, county_fips,
                  month, direction_deg, avg_speed_mph, pct_calm,
                  direction_counts, speed_by_direction, n_obs, years, season)
               VALUES (?,?,?,?,?,?,0,?,?,?,?,?,?,?, 'growing')""",
            (
                sid, st["name"], lat, lon, st["county"], st["county_fips"],
                dir16_to_deg(prevailing),
                round(speed_total / n_speed, 2),
                round(100.0 * n_calm / n_speed, 1),
                json.dumps(counts),
                json.dumps(speed_by_dir),
                n_dir, years_label,
            ),
        )
        inserted += 1
        log(f"  {sid} {st['name']}: prevailing {prevailing}, "
            f"{speed_total/n_speed:.1f} mph avg, {100.0*n_calm/n_speed:.0f}% calm "
            f"({n_dir:,} obs)", level="ok")

    conn.commit()
    record_source(
        conn, "iem_asos_wind", "Iowa Environmental Mesonet ASOS hourly wind",
        IEM_ASOS_URL, "ok" if inserted else "unavailable", inserted,
        f"Growing season (Apr-Sep) {years_label}; {inserted} MI stations.",
    )
    return inserted


def _migrate(conn: sqlite3.Connection) -> None:
    """One-shot migrations for schema changes that CREATE TABLE IF NOT EXISTS
    can't apply. We drop correlation_analysis if it lacks the new columns; it
    is fully rebuilt at the end of every loader run anyway.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(correlation_analysis)")}
    if cols and "asthma_ed_rate" not in cols:
        log("schema migration: dropping correlation_analysis to pick up new columns", level="warn")
        conn.execute("DROP TABLE correlation_analysis")
        conn.commit()

    # contamination_sites: add desc_source column (rows are rebuilt each run, so
    # a non-destructive ALTER is enough to make the new INSERT columns valid).
    ccols = {r[1] for r in conn.execute("PRAGMA table_info(contamination_sites)")}
    if ccols and "desc_source" not in ccols:
        log("schema migration: adding contamination_sites.desc_source", level="warn")
        conn.execute("ALTER TABLE contamination_sites ADD COLUMN desc_source TEXT DEFAULT 'narrative'")
        conn.commit()
    if ccols and "narrative" not in ccols:
        log("schema migration: adding contamination_sites narrative columns", level="warn")
        conn.execute("ALTER TABLE contamination_sites ADD COLUMN narrative TEXT")
        conn.execute("ALTER TABLE contamination_sites ADD COLUMN narrative_source TEXT")
        conn.execute("ALTER TABLE contamination_sites ADD COLUMN narrative_refs TEXT")
        conn.commit()

    # landfill_sites: add extra-identifier columns (Part 111 EGLE WDS ID). Rows
    # are rebuilt each run, so a non-destructive ALTER is enough.
    lcols = {r[1] for r in conn.execute("PRAGMA table_info(landfill_sites)")}
    if lcols and "alt_id" not in lcols:
        log("schema migration: adding landfill_sites.alt_id / alt_id_label", level="warn")
        conn.execute("ALTER TABLE landfill_sites ADD COLUMN alt_id TEXT")
        conn.execute("ALTER TABLE landfill_sites ADD COLUMN alt_id_label TEXT")
        conn.commit()

    # pfas_features: add curated-narrative columns (rows are rebuilt each run, so
    # a non-destructive ALTER is enough to make the new INSERT/UPDATE columns valid).
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(pfas_features)")}
    if pcols and "narrative" not in pcols:
        log("schema migration: adding pfas_features narrative columns", level="warn")
        for col in ("narrative TEXT", "narrative_title TEXT", "narrative_facts TEXT",
                    "narrative_refs TEXT", "narrative_source TEXT"):
            conn.execute(f"ALTER TABLE pfas_features ADD COLUMN {col}")
        conn.commit()

    # echo_facilities: PWSID list + its exact match to sdwis_water_systems (rows
    # are rebuilt each run, so a non-destructive ALTER is enough).
    ecols = {r[1] for r in conn.execute("PRAGMA table_info(echo_facilities)")}
    for col in ("sdwa_ids", "matched_sdwa_ids"):
        if ecols and col not in ecols:
            log(f"schema migration: adding echo_facilities.{col}", level="warn")
            conn.execute(f"ALTER TABLE echo_facilities ADD COLUMN {col} TEXT")
    conn.commit()

    # data_sources: add provenance/freshness columns used by refresh_data.py.
    dcols = {r[1] for r in conn.execute("PRAGMA table_info(data_sources)")}
    for col, decl in (
        ("coverage_start", "TEXT"),
        ("coverage_end", "TEXT"),
        ("refresh_status", "TEXT"),
        ("refresh_interval_months", "INTEGER"),
        ("last_success", "TEXT"),
        ("last_attempt", "TEXT"),
    ):
        if dcols and col not in dcols:
            log(f"schema migration: adding data_sources.{col}", level="warn")
            conn.execute(f"ALTER TABLE data_sources ADD COLUMN {col} {decl}")
    conn.commit()


def run() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = database.connect()
    _migrate(conn)
    database.init_schema(conn)
    log(f"SQLite database: {conn.execute('PRAGMA database_list').fetchone()[2]}")

    counties = load_counties_geojson(conn)
    log(f"counties loaded: {counties}", level="ok")

    places = load_places(conn)
    log(f"searchable places loaded: {places}", level="ok")

    rows, ok_years, failed_years = load_usgs_pesticide_use(conn)
    log(f"USGS pesticide_use rows: {rows:,} across {len(ok_years)} years", level="ok")

    crop_use_rows = load_usgs_pesticide_use_by_crop(conn)
    log(f"USGS pesticide_use_by_crop rows: {crop_use_rows:,}", level="ok")

    nass_rows = load_nass_crop_acreage(conn)
    log(f"NASS crop_acreage rows: {nass_rows:,}")

    record_reference_sources(conn)
    wq_sites, wq_results = load_water_quality(conn)
    log(f"Water-quality: {wq_sites:,} sites, {wq_results:,} results", level="ok")
    corr_rows = build_correlation_table(conn)
    log(f"correlation_analysis rows: {corr_rows}", level="ok")

    contam_rows = load_contamination_data(conn)
    log(f"contamination_sites rows: {contam_rows}", level="ok")

    wind_rows = load_wind_data(conn)
    log(f"wind_data stations loaded: {wind_rows}", level="ok")

    tri_rows = load_tri_data(conn)
    log(f"TRI release records loaded: {tri_rows}", level="ok")
    conn.commit()

    # Summary
    cur = conn.cursor()
    for t in ("counties", "places", "pesticide_use", "pesticide_categories",
              "pesticide_use_by_crop", "crop_acreage", "data_sources",
              "water_quality_sites", "water_quality_results", "watersheds",
              "correlation_analysis",
              "contamination_sites", "wind_data",
              "tri_facility", "tri_release"):
        n = cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        log(f"  {t:25s} {n:>10,}")
    conn.close()
    log("Data load complete.", level="ok")
    return 0


if __name__ == "__main__":
    sys.exit(run())
