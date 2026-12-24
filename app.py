"""Michigan Pesticide Application Heat Map — Flask backend.

Usage:
    python -m app.data_loader   # one-time, downloads and populates SQLite
    python app.py               # runs the web server on :8080
"""
from __future__ import annotations

import gzip
import io
import json
import math
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, send_file, send_from_directory

from app import database
from app.water_quality import to_ugl, mcl_for, benchmark_for, AQUATIC_BENCHMARK_SOURCE
from app import contamination_data
from app import landfill_data
from app import golf_data
from app import pfas_data
from app import airtoxics_data
from app import ust_data
from app import spraying_programs
from app import coal_ash_data
from app import water_systems
from app import aoc_data
from app import county_export
from app import tri_reference
from app import pfas_chem
from app.categories import subtype as compound_subtype
from app.categories import categorize as _categorize
from app.config import GEOJSON_PATH, HOST, PORT, DB_PATH
from app.config import CARTO_API_KEY
from app.config import EPA_SITE_PROFILE
from app.config import MI_HUC8_GEOJSON_PATH
from app.wind_data import (
    DIRS_16,
    deg_to_dir16,
    opposite_deg,
    haversine_mi,
    drift_fan,
    DRIFT_DISCLAIMER,
)


app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["JSON_SORT_KEYS"] = False


# ---------- security headers ----------
# Applied to every response. The Content-Security-Policy is scoped to exactly
# what the app loads: its own assets, the Leaflet/MarkerCluster libraries
# from unpkg, Chart.js from jsDelivr, CARTO/OSM basemap tiles, and the USDA
# NASS CropScape WMS raster tiles (Cropland Data Layer overlay). There are no
# inline <script> blocks, so script-src stays strict (no 'unsafe-inline');
# style-src allows inline because Leaflet and the charts set element styles.
_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://unpkg.com https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://unpkg.com; "
    "img-src 'self' data: https://*.basemaps.cartocdn.com https://*.cartocdn.com "
    "https://nassgeodata.gmu.edu; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", _CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy",
                            "geolocation=(), microphone=(), camera=()")
    return resp


# Gzip compressible responses. The big win is the API GeoJSON — the PFAS feature
# collection (with 1,449 hexbin polygons) is a few MB of highly repetitive JSON
# that compresses ~85%. The dev server does not compress; a production proxy may,
# but doing it here means the payload shrinks regardless of how it is served.
_GZIP_MIN_BYTES = 1024
_GZIP_TYPES = ("application/json", "application/javascript",
               "text/css", "text/html", "text/plain", "image/svg+xml")


@app.after_request
def _gzip_response(resp):
    if "gzip" not in request.headers.get("Accept-Encoding", "").lower():
        return resp
    # Never touch streamed responses, already-encoded bodies, or non-2xx.
    if resp.direct_passthrough or not (200 <= resp.status_code < 300):
        return resp
    if resp.headers.get("Content-Encoding"):
        return resp
    ctype = (resp.content_type or "").split(";")[0].strip().lower()
    if ctype not in _GZIP_TYPES:
        return resp
    data = resp.get_data()
    if len(data) < _GZIP_MIN_BYTES:
        return resp
    resp.set_data(gzip.compress(data, 6))
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Content-Length"] = str(len(resp.get_data()))
    resp.headers.add("Vary", "Accept-Encoding")
    return resp


# ---------- error handlers ----------
# Clean, generic responses so a public visitor never sees a stack trace or an
# internal path. JSON for /api/* callers, a small styled HTML page otherwise.
# (Flask already hides tracebacks with debug=False; these just make it tidy.)

def _wants_json() -> bool:
    return request.path.startswith("/api/")


def _error_response(code: int, title: str, message: str):
    if _wants_json():
        return jsonify({"error": title, "message": message, "status": code}), code
    html = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{code} — {title}</title>"
        "<style>body{background:#0d1117;color:#e6edf3;font-family:-apple-system,"
        "Segoe UI,Roboto,Helvetica,Arial,sans-serif;display:flex;min-height:100vh;"
        "margin:0;align-items:center;justify-content:center;text-align:center}"
        ".box{max-width:460px;padding:24px}h1{font-size:52px;margin:0;color:#3fb950}"
        "p{color:#9aa4b2;line-height:1.5}a{color:#58a6ff}</style></head><body>"
        f"<div class='box'><h1>{code}</h1><p><strong>{title}.</strong> {message}</p>"
        "<p><a href='/'>← Back to the map</a></p></div></body></html>"
    )
    return html, code


@app.errorhandler(404)
def _handle_404(e):
    return _error_response(404, "Page not found",
                           "That address doesn't exist here.")


@app.errorhandler(500)
def _handle_500(e):
    return _error_response(500, "Something went wrong",
                           "An unexpected error occurred. Please try again.")


# ---------- units: kg -> lbs (single chokepoint) ----------
#
# The USGS source data and the SQLite DB store everything in kilograms.
# The public API serves pounds. Every JSON response is passed through
# `_to_lbs()` which (a) multiplies numeric values whose key looks like a
# kg quantity by 2.20462, and (b) renames the key to its *_lbs counterpart
# so downstream code never sees a "kg" label again.

KG_TO_LB = 2.20462

# Keys whose value is a kg amount that should be converted in place. We only
# accept *_kg-suffixed keys and the bare "kg" — generic names like "value",
# "mean", "x" appear in BOTH pesticide and respiratory endpoints with different
# units, so pesticide endpoints do their own explicit pre-conversion.
_KG_KEYS = {
    "kg",
    "total_kg",
    "epest_low_kg", "epest_high_kg",
    "total_pesticide_kg",
    "herbicide_kg", "insecticide_kg", "fungicide_kg",
    "mean_positive_kg", "mean_negative_kg",
}
_KG_VALUES_NO_RENAME: set[str] = set()


def _rename_kg(key: str) -> str:
    if key.endswith("_kg"):
        return key[:-3] + "_lbs"
    if key == "kg":
        return "lbs"
    return key


def _to_lbs(obj):
    """Walk a JSON-able structure converting kg quantities to lbs."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _KG_KEYS and isinstance(v, (int, float)) and not isinstance(v, bool):
                converted = v * KG_TO_LB
                out_k = k if k in _KG_VALUES_NO_RENAME else _rename_kg(k)
                out[out_k] = converted
            elif k.endswith("_kg") and isinstance(v, (int, float)) and not isinstance(v, bool):
                out[_rename_kg(k)] = v * KG_TO_LB
            else:
                out[k] = _to_lbs(v)
        return out
    if isinstance(obj, list):
        return [_to_lbs(x) for x in obj]
    return obj


def lb_jsonify(payload):
    """jsonify() drop-in that converts kg -> lbs first."""
    return jsonify(_to_lbs(payload))


# ---------- DB helpers ----------

def db() -> sqlite3.Connection:
    return database.connect()


def _sync_pesticide_categories() -> None:
    """Re-derive pesticide_categories from categories.categorize() for every
    compound in the data, so a corrected category mapping (app/categories.py)
    takes effect on deploy WITHOUT rebuilding or republishing the database. It
    only updates rows whose category actually changed — cheap (~a few hundred
    compounds), idempotent, and never fatal (a read-only or absent DB is a
    no-op). This is what turns the miscategorization fix into a plain code
    deploy: the app corrects its own category table from the code on startup.
    """
    from app.config import db_is_present
    if not db_is_present():
        return
    try:
        conn = db()
        existing = {r["compound"]: r["category"] for r in
                    conn.execute("SELECT compound, category FROM pesticide_categories")}
        changed = []
        for row in conn.execute("SELECT DISTINCT compound FROM pesticide_use"):
            c = row[0]
            want = _categorize(c)
            if existing.get(c) != want:
                changed.append((c, want))
        if changed:
            conn.executemany(
                "INSERT OR REPLACE INTO pesticide_categories(compound, category) "
                "VALUES (?, ?)", changed)
            conn.commit()
        conn.close()
    except Exception:   # never let a metadata sync break startup
        pass


_sync_pesticide_categories()


def category_filter_sql(category: str | None) -> tuple[str, list]:
    """Return SQL fragment + params restricting compounds to a category."""
    if not category or category == "all":
        return "", []
    return (
        "AND pu.compound IN (SELECT compound FROM pesticide_categories WHERE category = ?)",
        [category],
    )


def compound_filter_sql(compound: str | None) -> tuple[str, list]:
    if not compound:
        return "", []
    return "AND pu.compound = ?", [compound.upper()]


def estimate_column(estimate: str) -> str:
    """Map ?estimate=low|high|avg to a SELECT expression."""
    if estimate == "low":
        return "epest_low_kg"
    if estimate == "high":
        return "epest_high_kg"
    # average of low+high, treating NULLs gracefully
    return "(COALESCE(epest_low_kg, epest_high_kg) + COALESCE(epest_high_kg, epest_low_kg))/2.0"


# ---------- views ----------

def _sublayer_label_counts() -> dict:
    """Live counts for the oil-gas / ECHO sub-toggle labels, computed at page
    render so they stay correct after a data refresh instead of drifting from a
    hardcoded number. The oil-gas counts use the SAME category CASE the map
    filters by (_OGW_CATEGORY_SQL), so each label matches the markers its toggle
    actually shows. Returns preformatted strings (empty if a table is absent)."""
    counts = {"injection": "", "orphan": "", "plugged": "", "echo_all": "",
              "part201": ""}
    conn = db()
    cur = conn.cursor()
    try:
        if _table_exists(cur, "oil_gas_wells"):
            for cat, n in cur.execute(
                    f"SELECT {_OGW_CATEGORY_SQL} c, COUNT(*) n FROM oil_gas_wells GROUP BY c"):
                if cat in counts:
                    counts[cat] = f"{n:,}"
        if _table_exists(cur, "echo_facilities"):
            counts["echo_all"] = f"{cur.execute('SELECT COUNT(*) FROM echo_facilities').fetchone()[0]:,}"
        if _table_exists(cur, "part201_sites"):
            counts["part201"] = f"{cur.execute('SELECT COUNT(*) FROM part201_sites').fetchone()[0]:,}"
    finally:
        conn.close()
    return counts


@app.route("/")
def index():
    return render_template(
        "index.html",
        layer_counts=_sublayer_label_counts(),
        carto_api_key=CARTO_API_KEY,
    )


@app.route("/api/geojson")
def api_geojson():
    if not GEOJSON_PATH.exists():
        abort(503, "Michigan GeoJSON not loaded — run `python -m app.data_loader` first.")
    return send_from_directory(GEOJSON_PATH.parent, GEOJSON_PATH.name, mimetype="application/geo+json")


def _ccr_source(source_id, title, url, notes, rows=None):
    """One reference-source row for the coal-ash layer, shaped like a data_sources
    row so it renders in the Data Sources modal (no DB backing — curated)."""
    return {"source_id": source_id, "title": title, "url": url, "status": "reference",
            "rows_loaded": rows, "notes": notes, "last_updated": None,
            "coverage_start": None, "coverage_end": None, "refresh_status": None,
            "refresh_interval_months": None, "last_success": None, "last_attempt": None}


# Sources behind the "Coal ash sites" layer. The CCR rule is self-implementing —
# each utility posts its own data — so these are the authoritative rule pages plus
# the watchdog database; the per-utility CCR pages are linked from each popup.
_CCR_DATA_SOURCES = [
    _ccr_source(
        "coal_ash_directory",
        "Michigan coal ash (CCR) sites — curated directory",
        "https://www.epa.gov/coal-combustion-residuals",
        "Curated from EPA's 'List of Publicly Accessible Internet Sites Hosting CCR "
        "Compliance Data' (17 Michigan facilities), each operator's CCR page, and "
        "Earthjustice/EIP. Links to sources rather than aggregating live results.",
        rows=len(coal_ash_data.COAL_ASH_SITES)),
    _ccr_source(
        "epa_ccr_rule", "EPA — Coal Combustion Residuals (CCR) Rule",
        "https://www.epa.gov/coal-combustion-residuals/coal-ash-rule",
        "The federal rule requiring each utility to publicly post coal-ash "
        "groundwater monitoring, closure and structural-integrity data."),
    _ccr_source(
        "epa_ccr_legacy", "EPA — 2024 Legacy CCR Surface Impoundments Rule",
        "https://www.epa.gov/coal-combustion-residuals/final-rule-legacy-coal-combustion-residuals-surface-impoundments-and-ccr",
        "May 2024 rule extending CCR requirements to previously unregulated "
        "inactive/legacy impoundments and CCR management units."),
    _ccr_source(
        "egle_coal_ash", "Michigan EGLE — Coal Ash Facilities",
        "https://www.michigan.gov/egle/about/organization/materials-management/solid-waste/solid-waste-disposal-areas/coal-ash-facilities-license-review-process",
        "Michigan's state oversight of coal-ash disposal (Part 115; PA 640 of 2018)."),
    _ccr_source(
        "utility_ccr_pages", "Utility CCR compliance pages (DTE, Consumers Energy, LBWL, others)",
        "https://www.dteenergy.com/us/en/residential/community-and-news/environment/Coal-Combustion-Residual-Rule-Compliance-Data-and-Information.html",
        "Where the legally-required monitoring data actually lives — each operator "
        "hosts its own. Direct links are in each coal-ash site's popup."),
    _ccr_source(
        "eip_ashtracker", "Environmental Integrity Project / Earthjustice — Ashtracker",
        "https://ashtracker.org/",
        "Watchdog database of CCR groundwater-monitoring results compiled from "
        "utilities' own disclosures. Basis for the contaminant findings shown "
        "(attributed; disputed by the utilities). Michigan feature: "
        "earthjustice.org/feature/coal-ash-states/michigan"),
]


def _annotate_source_freshness(sources: list[dict]) -> None:
    """Add a `stale` flag and `age_days` to each data_sources row in place.

    A source is stale when it has an expected refresh interval and its last
    successful refresh is older than that interval plus a 25% grace period
    (so a 12-month/annual source flags at ~15 months, matching the app spec).
    Sources without an interval (reference/skipped rows) are never stale.
    """
    now = datetime.now(timezone.utc)
    for s in sources:
        s["stale"] = False
        s["age_days"] = None
        interval = s.get("refresh_interval_months")
        last = s.get("last_success")
        if not interval or not last:
            continue
        try:
            ts = datetime.fromisoformat(last)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        age_days = (now - ts).days
        s["age_days"] = age_days
        s["stale"] = age_days > interval * 30.44 * 1.25


@app.route("/api/meta")
def api_meta():
    """Bootstrap data the frontend needs on first load."""
    conn = db()
    cur = conn.cursor()
    years = [r[0] for r in cur.execute(
        "SELECT DISTINCT year FROM pesticide_use ORDER BY year"
    )]
    categories = [r[0] for r in cur.execute(
        "SELECT DISTINCT category FROM pesticide_categories ORDER BY category"
    )]
    compounds = [r[0] for r in cur.execute(
        "SELECT DISTINCT compound FROM pesticide_use ORDER BY compound"
    )]
    counties = [
        {"fips": r["fips"], "name": r["name"]}
        for r in cur.execute("SELECT fips, name FROM counties ORDER BY name")
    ]
    sources = [dict(r) for r in cur.execute(
        "SELECT source_id, title, url, status, rows_loaded, notes, last_updated, "
        "coverage_start, coverage_end, refresh_status, refresh_interval_months, "
        "last_success, last_attempt FROM data_sources"
    )]
    conn.close()
    sources.extend(_CCR_DATA_SOURCES)   # curated coal-ash reference sources
    _annotate_source_freshness(sources)
    data_current_as_of = max(
        (s["last_success"] for s in sources if s.get("last_success")),
        default=None,
    )
    featured = [
        "GLYPHOSATE", "ATRAZINE", "2,4-D", "METOLACHLOR", "CHLORPYRIFOS",
        "DICAMBA", "ACETOCHLOR", "IMIDACLOPRID", "MESOTRIONE",
    ]
    return lb_jsonify({
        "years": years,
        "categories": categories,
        "compounds": compounds,
        "featured_compounds": [c for c in featured if c in compounds],
        "counties": counties,
        "data_sources": sources,
        "data_current_as_of": data_current_as_of,
    })


# Below this many acres of surveyed cropland, "lbs per cropland acre" is not
# meaningful (non-agricultural counties, or ones where the 5 surveyed crops are
# a tiny slice), so those counties are left uncolored instead of showing a wild
# ratio from dividing by a near-zero denominator.
MIN_CROPLAND_ACRES = 10_000


def _cropland_acres_by_fips(conn) -> dict:
    """{county_fips: harvested cropland acres}. For each county, take EACH crop's
    most recent reported acreage and sum them (so a county isn't undercounted
    just because one crop didn't report in its latest overall year). Denominator
    for the 'lbs per cropland acre' normalization; {} when no NASS data loaded."""
    rows = conn.execute("""
        WITH latest AS (
            SELECT county_fips, crop, MAX(year) AS y
              FROM crop_acreage WHERE acres_harvested IS NOT NULL
             GROUP BY county_fips, crop
        )
        SELECT ca.county_fips AS f, SUM(ca.acres_harvested) AS acres
          FROM crop_acreage ca
          JOIN latest l ON l.county_fips = ca.county_fips
                       AND l.crop = ca.crop AND l.y = ca.year
         GROUP BY ca.county_fips
    """).fetchall()
    return {r["f"]: r["acres"] for r in rows if r["acres"]}


@app.route("/api/choropleth")
def api_choropleth():
    """Per-county totals for the current map filters.

    Query params:
        year      — single year (default: latest)
        category  — herbicide | insecticide | fungicide | growth_regulator | other | all
        compound  — specific compound name (case-insensitive)
        estimate  — low | high | avg (default avg)
        normalize — total | per_sq_mile | per_acre  (default total)
                    per_acre = lbs per acre of harvested cropland (needs NASS data)
    """
    year = request.args.get("year", type=int)
    category = request.args.get("category", "all")
    compound = request.args.get("compound")
    estimate = request.args.get("estimate", "avg")
    normalize = request.args.get("normalize", "total")

    conn = db()
    cur = conn.cursor()
    if year is None:
        row = cur.execute("SELECT MAX(year) FROM pesticide_use").fetchone()
        year = row[0]
        if year is None:
            return lb_jsonify({"year": None, "counties": [], "stats": {}})

    col = estimate_column(estimate)
    cat_sql, cat_p = category_filter_sql(category)
    cmp_sql, cmp_p = compound_filter_sql(compound)

    q = f"""
        SELECT c.fips, c.name, c.area_sq_miles,
               COALESCE(SUM({col}), 0) AS total_kg,
               COUNT(DISTINCT pu.compound) AS compound_count
          FROM counties c
     LEFT JOIN pesticide_use pu
            ON pu.county_fips = c.fips AND pu.year = ?
                 {cat_sql} {cmp_sql}
         GROUP BY c.fips, c.name, c.area_sq_miles
         ORDER BY c.name
    """
    rows = cur.execute(q, [year, *cat_p, *cmp_p]).fetchall()
    cropland = _cropland_acres_by_fips(conn) if normalize == "per_acre" else {}
    conn.close()

    counties = []
    for r in rows:
        total = r["total_kg"] or 0.0
        acres = cropland.get(r["fips"])
        if normalize == "per_sq_mile" and r["area_sq_miles"]:
            value = total / r["area_sq_miles"]
        elif normalize == "per_acre":
            # Undefined where a county has little/no surveyed cropland (urban or
            # non-row-crop counties) — leave it uncolored rather than showing a
            # wild ratio from a near-zero denominator.
            value = (total / acres) if (acres and acres >= MIN_CROPLAND_ACRES) else 0.0
        else:
            value = total
        # Pre-convert the generic "value" key to lbs here; lb_jsonify only
        # converts *_kg keys to keep respiratory endpoints' generic
        # "value"/"rate" keys safe.
        counties.append({
            "fips": r["fips"],
            "name": r["name"],
            "total_kg": total,           # walker renames to total_lbs
            "value": value * KG_TO_LB,   # already in lbs
            "compound_count": r["compound_count"],
            "area_sq_miles": r["area_sq_miles"],
            "cropland_acres": acres,
        })
    values = [c["value"] for c in counties if c["value"] > 0]
    stats = {
        "min": min(values) if values else 0,
        "max": max(values) if values else 0,
        "mean": (sum(values)/len(values)) if values else 0,
        "non_zero_counties": len(values),
        "total_counties": len(counties),
    }
    return lb_jsonify({
        "year": year,
        "category": category,
        "compound": compound,
        "estimate": estimate,
        "normalize": normalize,
        "counties": counties,
        "stats": stats,
    })


@app.route("/api/county/<fips>")
def api_county(fips: str):
    """Detail panel for a single county."""
    year = request.args.get("year", type=int)
    estimate = request.args.get("estimate", "avg")
    col = estimate_column(estimate)

    conn = db()
    cur = conn.cursor()
    county = cur.execute(
        "SELECT * FROM counties WHERE fips = ?", (fips,)
    ).fetchone()
    if not county:
        conn.close()
        abort(404, "Unknown county FIPS")

    if year is None:
        year = cur.execute(
            "SELECT MAX(year) FROM pesticide_use WHERE county_fips = ?",
            (fips,),
        ).fetchone()[0]

    # All compounds applied in this county/year (sorted high→low). The panel
    # charts the top 10 and offers a "show all" list for the full set.
    top_compounds = cur.execute(f"""
        SELECT pu.compound, pc.category, {col} AS kg
          FROM pesticide_use pu
     LEFT JOIN pesticide_categories pc ON pc.compound = pu.compound
         WHERE pu.county_fips = ? AND pu.year = ? AND {col} > 0
         ORDER BY kg DESC NULLS LAST
    """, (fips, year)).fetchall()

    by_category = cur.execute(f"""
        SELECT COALESCE(pc.category, 'other') AS category,
               SUM({col}) AS kg
          FROM pesticide_use pu
     LEFT JOIN pesticide_categories pc ON pc.compound = pu.compound
         WHERE pu.county_fips = ? AND pu.year = ?
         GROUP BY category
         ORDER BY kg DESC NULLS LAST
    """, (fips, year)).fetchall()

    trend = cur.execute(f"""
        SELECT year, SUM({col}) AS kg
          FROM pesticide_use
         WHERE county_fips = ?
         GROUP BY year
         ORDER BY year
    """, (fips,)).fetchall()

    crops = cur.execute("""
        SELECT crop, year, acres_harvested
          FROM crop_acreage
         WHERE county_fips = ?
         ORDER BY year DESC, acres_harvested DESC NULLS LAST
         LIMIT 20
    """, (fips,)).fetchall()

    total_kg = cur.execute(f"""
        SELECT SUM({col}) FROM pesticide_use
         WHERE county_fips = ? AND year = ?
    """, (fips, year)).fetchone()[0] or 0

    contam = conn.execute(
        """SELECT COUNT(*) AS total,
                  SUM(CASE WHEN status_class='npl' THEN 1 ELSE 0 END) AS npl,
                  MAX(hrs_score) AS max_hrs
             FROM contamination_sites WHERE county_fips = ?""", (fips,)).fetchone()
    contam_sites = conn.execute(
        """SELECT site_name, company, status_class, hrs_score, category
             FROM contamination_sites WHERE county_fips = ?
            ORDER BY hrs_score DESC NULLS LAST, site_name LIMIT 12""", (fips,)).fetchall()
    contamination = {
        "total": contam["total"] or 0,
        "npl": contam["npl"] or 0,
        "max_hrs": contam["max_hrs"],
        "sites": [dict(s) for s in contam_sites],
    }

    lf = conn.execute(
        """SELECT COUNT(*) AS total,
                  SUM(CASE WHEN category='hazardous' THEN 1 ELSE 0 END) AS hazardous
             FROM landfill_sites WHERE county_fips = ?""", (fips,)).fetchone()
    lf_sites = conn.execute(
        """SELECT name, operator, category, type_label, status_class, tri_total_lbs
             FROM landfill_sites WHERE county_fips = ?
            ORDER BY (category='hazardous') DESC, name LIMIT 12""", (fips,)).fetchall()
    landfills = {
        "total": lf["total"] or 0,
        "hazardous": lf["hazardous"] or 0,
        "sites": [dict(s) for s in lf_sites],
    }

    conn.close()
    return lb_jsonify({
        "fips": fips,
        "name": county["name"],
        "area_sq_miles": county["area_sq_miles"],
        "year": year,
        "total_kg": total_kg,
        "kg_per_sq_mile": (total_kg / county["area_sq_miles"]) if county["area_sq_miles"] else None,
        "top_compounds": [dict(r) for r in top_compounds],
        "by_category": [dict(r) for r in by_category],
        "trend": [{"year": r["year"], "kg": r["kg"] or 0} for r in trend],
        "crops": [dict(r) for r in crops],
        "contamination": contamination,
        "landfills": landfills,
        "mdard_inspector_url":
            "https://www.michigan.gov/en/mdard/plant-pest/Pesticides/Pesticide-Regulatory-Info",
    })


@app.route("/api/county/<fips>/export")
def api_county_export(fips: str):
    """Build, on request, a ZIP of one CSV per dataset that has rows in this
    county, plus a README. Generated fresh each time (no caching); see
    app/county_export.py for the dataset catalogue and provenance handling."""
    conn = db()
    try:
        result = county_export.build_county_zip(
            conn, fips,
            geojson_path=GEOJSON_PATH,
            coal_ash_sites=coal_ash_data.COAL_ASH_SITES,
            spraying_payload=spraying_programs.programs_payload(),
            ccr_source=_CCR_DATA_SOURCES[0],
            now=datetime.now(timezone.utc),
        )
    finally:
        conn.close()
    if result is None:
        abort(404, "Unknown county FIPS")
    data, filename, _stats = result
    return send_file(io.BytesIO(data), mimetype="application/zip",
                     as_attachment=True, download_name=filename)


# ---------------------------------------------------------------------------
# EPA AQS ambient air monitoring (measured concentrations from physical monitors).
# Distinct from CAMD (measured stack emissions) and airtoxics (modeled risk) —
# never ranked/compared across them. No FRS/TRI id; county_fips only, no joins.
# ---------------------------------------------------------------------------
# Criteria-pollutant AQS parameter codes -> a canonical key for the sub-toggles.
_AIR_CRITERIA = {
    "44201": "ozone", "88101": "pm25", "88502": "pm25", "81102": "pm10",
    "42401": "so2", "42602": "no2", "42101": "co",
    "14129": "pb", "12128": "pb", "85129": "pb",
}
_AIR_POLL_ORDER = ["pm25", "so2", "ozone", "pm10", "no2", "pb", "co"]
_AIR_POLL_LABEL = {"pm25": "PM2.5", "so2": "SO₂", "ozone": "Ozone",
                   "pm10": "PM10", "no2": "NO₂", "pb": "Lead", "co": "CO"}


@app.route("/api/air/sites")
def api_air_sites():
    """Distinct Michigan monitoring sites that report a criteria pollutant, with
    the set of criteria pollutants each measures (for the sub-toggle filter)."""
    conn = db()
    cur = conn.cursor()
    if not _table_exists(cur, "air_monitor_annual"):
        conn.close()
        return jsonify({"available": False, "sites": []})
    rows = cur.execute(
        """SELECT county_code, site_num, MAX(latitude) lat, MAX(longitude) lng,
                  MAX(county_fips) county_fips, MAX(county_name) county,
                  GROUP_CONCAT(DISTINCT parameter_code) params
             FROM air_monitor_annual
            WHERE latitude IS NOT NULL AND longitude IS NOT NULL
            GROUP BY county_code, site_num""").fetchall()
    sites = []
    for r in rows:
        polls, seen = [], set()
        for pc in (r["params"] or "").split(","):
            k = _AIR_CRITERIA.get(pc)
            if k and k not in seen:
                seen.add(k)
                polls.append(k)
        if not polls:
            continue                       # only criteria-measuring sites are toggle-able
        nm = cur.execute(
            "SELECT local_site_name FROM air_monitors WHERE county_code=? AND site_num=? "
            "AND local_site_name IS NOT NULL AND local_site_name<>'' LIMIT 1",
            (r["county_code"], r["site_num"])).fetchone()
        sites.append({
            "key": f"{r['county_code']}-{r['site_num']}",
            "lat": r["lat"], "lng": r["lng"], "county_fips": r["county_fips"],
            "county": r["county"],
            "name": (nm["local_site_name"] if nm else None) or f"Site {r['county_code']}-{r['site_num']}",
            "pollutants": sorted(polls, key=_AIR_POLL_ORDER.index),
        })
    conn.close()
    return jsonify({"available": True, "sites": sites,
                    "pollutant_labels": _AIR_POLL_LABEL, "pollutant_order": _AIR_POLL_ORDER})


@app.route("/api/air/site/<key>")
def api_air_site(key: str):
    """Popup detail for one monitoring site: metadata + per-pollutant, most-recent-
    year readings filtered to the CURRENT NAAQS (exact pollutant_standard match)."""
    parts = key.split("-", 1)
    if len(parts) != 2:
        abort(404, "bad site key")
    cc, site = parts
    conn = db()
    cur = conn.cursor()
    if not _table_exists(cur, "air_monitor_annual"):
        conn.close()
        return jsonify({"found": False}), 404
    meta = cur.execute(
        """SELECT MAX(local_site_name) name, MAX(address) address, MAX(city_name) city,
                  MAX(county_name) county, MAX(county_fips) county_fips,
                  MIN(first_year_of_data) first_year, MAX(last_sample_date) last_sample
             FROM air_monitors WHERE county_code=? AND site_num=? AND state_code='26'""",
        (cc, site)).fetchone()
    rep = cur.execute(
        """SELECT reporting_agency, monitoring_objective, measurement_scale,
                  naaqs_primary_monitor
             FROM air_monitors WHERE county_code=? AND site_num=? AND state_code='26'
            ORDER BY (monitoring_objective IS NOT NULL AND monitoring_objective<>'') DESC,
                     last_sample_date DESC LIMIT 1""", (cc, site)).fetchone()
    polls, seen = [], set()
    for pr in cur.execute(
            "SELECT DISTINCT parameter_code FROM air_monitor_annual "
            "WHERE county_code=? AND site_num=?", (cc, site)).fetchall():
        k = _AIR_CRITERIA.get(pr["parameter_code"])
        if k and k not in seen:
            seen.add(k)
            polls.append(_AIR_POLL_LABEL[k])
    reads = cur.execute(
        """SELECT a.parameter_name, a.year, a.pollutant_standard, a.metric_used,
                  a.arithmetic_mean, a.units_of_measure, a.primary_exceedance_count,
                  a.certification_indicator, a.first_max_value,
                  n.level naaqs_level, n.units naaqs_units, n.form naaqs_form
             FROM air_monitor_annual a
             JOIN air_naaqs_current n ON a.pollutant_standard = n.pollutant_standard
            WHERE a.county_code=? AND a.site_num=?
              AND a.year=(SELECT MAX(year) FROM air_monitor_annual x
                           WHERE x.county_code=a.county_code AND x.site_num=a.site_num
                             AND x.parameter_code=a.parameter_code)
            ORDER BY a.parameter_name, a.pollutant_standard""", (cc, site)).fetchall()
    conn.close()
    if not meta or (meta["county"] is None and not reads):
        return jsonify({"found": False}), 404
    return jsonify({
        "found": True, "key": key,
        "name": (meta["name"] if meta else None) or f"Site {key}",
        "address": meta["address"] if meta else None,
        "city": meta["city"] if meta else None,
        "county": meta["county"] if meta else None,
        "county_fips": meta["county_fips"] if meta else None,
        "reporting_agency": rep["reporting_agency"] if rep else None,
        "monitoring_objective": rep["monitoring_objective"] if rep else None,
        "measurement_scale": rep["measurement_scale"] if rep else None,
        "naaqs_primary": rep["naaqs_primary_monitor"] if rep else None,
        "first_year": meta["first_year"] if meta else None,
        "last_sample": meta["last_sample"] if meta else None,
        "pollutants": polls,
        "readings": [dict(r) for r in reads],
    })


@app.route("/api/air/coverage")
def api_air_coverage():
    """Per-county air-monitor coverage (which counties have a monitor, which don't)."""
    conn = db()
    cur = conn.cursor()
    if not _table_exists(cur, "air_county_coverage"):
        conn.close()
        return jsonify({"available": False, "counties": []})
    rows = cur.execute(
        "SELECT county_fips, county_name, has_monitor, active_site_count "
        "FROM air_county_coverage").fetchall()
    without = sorted(r["county_name"] for r in rows if not r["has_monitor"])
    with_n = sum(1 for r in rows if r["has_monitor"])
    conn.close()
    return jsonify({"available": True, "counties": [dict(r) for r in rows],
                    "counties_with": with_n, "counties_without": len(without),
                    "without_names": without})


# Exact-normalized key (lowercase, strip whitespace + punctuation) — the same
# rule used at load time to line NASS crops up with the USGS crop groups.
def _norm_crop(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# The four category buckets this view reports; growth_regulator and any other
# pesticide_categories value fold into "other".
_CROP_USE_CAT_ORDER = ["herbicide", "insecticide", "fungicide", "other"]


def _crop_use_bucket(cat: str) -> str:
    return cat if cat in ("herbicide", "insecticide", "fungicide") else "other"


@app.route("/api/crop-use")
def api_crop_use():
    """Michigan statewide estimated pesticide use for the USGS crop group that
    matches a NASS crop, grouped by category, for the most recent year with
    data. Only Corn/Soybeans/Wheat have a NASS counterpart; any other crop
    returns mapped=False so the UI can say no by-crop estimate is published.

    Values are kg in pesticide_use_by_crop; lb_jsonify converts *_kg -> *_lbs
    for display. EPest low and high are returned as a range (never averaged)."""
    crop = (request.args.get("crop") or "").strip()
    if not crop:
        abort(400, "crop is required")
    conn = db()
    cur = conn.cursor()
    groups = [r[0] for r in cur.execute(
        "SELECT DISTINCT crop FROM pesticide_use_by_crop")]
    match = next((g for g in groups if _norm_crop(g) == _norm_crop(crop)), None)
    if not match:
        conn.close()
        # Unmapped crop (e.g. Potatoes, Sugarbeets): no crop-group breakdown.
        return jsonify({"crop": crop, "mapped": False})

    year = cur.execute(
        "SELECT MAX(year) FROM pesticide_use_by_crop WHERE crop = ?", (match,)
    ).fetchone()[0]
    rows = cur.execute("""
        SELECT c.compound,
               COALESCE(pc.category, 'other') AS category,
               c.epest_low_kg, c.epest_high_kg
          FROM pesticide_use_by_crop c
     LEFT JOIN pesticide_categories pc ON pc.compound = c.compound
         WHERE c.crop = ? AND c.year = ?
           AND (c.epest_low_kg > 0 OR c.epest_high_kg > 0)
      ORDER BY COALESCE(c.epest_high_kg, c.epest_low_kg) DESC NULLS LAST
    """, (match, year)).fetchall()
    conn.close()

    buckets: dict = {}
    for r in rows:
        b = _crop_use_bucket(r["category"])
        buckets.setdefault(b, []).append({
            "compound": r["compound"],
            "low_kg": r["epest_low_kg"],
            "high_kg": r["epest_high_kg"],
        })
    categories = []
    tot_low = tot_high = 0.0
    for b in _CROP_USE_CAT_ORDER:
        comps = buckets.get(b)
        if not comps:
            continue
        cl = sum(x["low_kg"] or 0 for x in comps)
        ch = sum(x["high_kg"] or 0 for x in comps)
        tot_low += cl
        tot_high += ch
        categories.append({"category": b, "compounds": comps,
                           "total_low_kg": cl, "total_high_kg": ch})

    return lb_jsonify({
        "crop": crop, "crop_group": match, "mapped": True, "year": year,
        "categories": categories,
        "total_low_kg": tot_low, "total_high_kg": tot_high,
        "compound_count": len(rows),
    })


@app.route("/api/statewide")
def api_statewide():
    """Statewide top-N panels and overall trend."""
    year = request.args.get("year", type=int)
    estimate = request.args.get("estimate", "avg")
    col = estimate_column(estimate)

    conn = db()
    cur = conn.cursor()
    if year is None:
        year = cur.execute("SELECT MAX(year) FROM pesticide_use").fetchone()[0]

    top_counties = cur.execute(f"""
        SELECT c.fips, c.name, SUM({col}) AS kg
          FROM pesticide_use pu
          JOIN counties c ON c.fips = pu.county_fips
         WHERE pu.year = ?
         GROUP BY c.fips, c.name
         ORDER BY kg DESC NULLS LAST
         LIMIT 10
    """, (year,)).fetchall()

    top_compounds = cur.execute(f"""
        SELECT pu.compound, COALESCE(pc.category, 'other') AS category,
               SUM({col}) AS kg
          FROM pesticide_use pu
     LEFT JOIN pesticide_categories pc ON pc.compound = pu.compound
         WHERE pu.year = ?
         GROUP BY pu.compound, pc.category
         ORDER BY kg DESC NULLS LAST
         LIMIT 10
    """, (year,)).fetchall()

    trend = cur.execute(f"""
        SELECT year, SUM({col}) AS kg
          FROM pesticide_use
         GROUP BY year
         ORDER BY year
    """).fetchall()

    by_category = cur.execute(f"""
        SELECT COALESCE(pc.category, 'other') AS category,
               SUM({col}) AS kg
          FROM pesticide_use pu
     LEFT JOIN pesticide_categories pc ON pc.compound = pu.compound
         WHERE pu.year = ?
         GROUP BY category
         ORDER BY kg DESC NULLS LAST
    """, (year,)).fetchall()

    total = cur.execute(
        f"SELECT SUM({col}) FROM pesticide_use WHERE year = ?", (year,)
    ).fetchone()[0] or 0
    distinct_compounds = cur.execute(
        "SELECT COUNT(DISTINCT compound) FROM pesticide_use WHERE year = ?",
        (year,),
    ).fetchone()[0]

    conn.close()
    return lb_jsonify({
        "year": year,
        "estimate": estimate,
        "total_kg": total,
        "distinct_compounds": distinct_compounds,
        "top_counties": [dict(r) for r in top_counties],
        "top_compounds": [dict(r) for r in top_compounds],
        "trend": [{"year": r["year"], "kg": r["kg"] or 0} for r in trend],
        "by_category": [dict(r) for r in by_category],
    })


def _ov_scalar(cur, sql, params=(), default=None):
    """Run a scalar query, tolerating a missing table/column (older DB) by
    returning `default` — so the overview never 500s on a partial database."""
    try:
        row = cur.execute(sql, params).fetchone()
    except sqlite3.OperationalError:
        return default
    return row[0] if row and row[0] is not None else default


def _ov_row(cur, sql, params=()):
    try:
        return cur.execute(sql, params).fetchone()
    except sqlite3.OperationalError:
        return None


def _compact_lbs(n) -> str | None:
    """Compact pounds label matching the app's fmtLbs style (37.9M lbs)."""
    if n is None:
        return None
    n = float(n)
    if abs(n) >= 1e9:
        return f"{n/1e9:.1f}B lbs"
    if abs(n) >= 1e6:
        return f"{n/1e6:.1f}M lbs"
    if abs(n) >= 1e3:
        return f"{n/1e3:.1f}K lbs"
    return f"{n:,.0f} lbs"


@app.route("/api/overview")
def api_overview():
    """Statewide snapshot across EVERY pollution layer the app tracks — computed
    live from the loaded data so the headline counts never go stale or contradict
    the layers. Powers the statewide overview grid + a few honest cross-layer
    callouts. Year-independent (except the pesticide/TRI snapshots, which use the
    latest available year and say so)."""
    conn = db()
    cur = conn.cursor()

    tri_year = _tri_latest_year(conn)
    tri_ct = _ov_scalar(cur, "SELECT COUNT(*) FROM tri_facility", (), 0)
    tri_lbs = _ov_scalar(cur, "SELECT SUM(total_lbs) FROM tri_release WHERE year = ?",
                         (tri_year,), 0) if tri_year else 0

    contam_ct = _ov_scalar(cur, "SELECT COUNT(*) FROM contamination_sites", (), 0)
    ust_open = _ov_scalar(cur, "SELECT COUNT(*) FROM ust_sites WHERE category='leaking_open'", (), 0)
    landfill_ct = _ov_scalar(cur, "SELECT COUNT(*) FROM landfill_sites", (), 0)
    pfas_ct = _ov_scalar(cur, "SELECT COUNT(*) FROM pfas_features WHERE kind IN ('site','aoi')", (), 0)
    golf_ct = _ov_scalar(cur, "SELECT COUNT(*) FROM golf_courses", (), 0)
    coal_ct = len(coal_ash_data.COAL_ASH_SITES)

    water_ct = _ov_scalar(cur, "SELECT COUNT(*) FROM water_quality_sites", (), 0)
    water_det = _ov_scalar(cur, "SELECT COUNT(DISTINCT site_id) FROM water_quality_results WHERE detected=1", (), 0)
    water_exc = _ov_scalar(cur, "SELECT COUNT(DISTINCT site_id) FROM water_quality_results WHERE exceeds_mcl=1", (), 0)

    atx_avg = _ov_scalar(cur, "SELECT value FROM airtoxics_stats WHERE key='mi_avg'")
    atx_top = _ov_row(cur, "SELECT total_risk, county_name FROM airtoxics_tracts "
                           "ORDER BY total_risk DESC LIMIT 1")

    col = estimate_column("avg")
    pest_year = _ov_scalar(cur, "SELECT MAX(year) FROM pesticide_use")
    pest_kg = _ov_scalar(cur, f"SELECT SUM({col}) FROM pesticide_use WHERE year = ?",
                         (pest_year,), 0) if pest_year else 0
    pest_lbs = (pest_kg or 0) * KG_TO_LB

    def _num(n):
        return f"{int(n):,}" if n is not None else "—"

    def _compact(n):
        if n is None:
            return "—"
        n = float(n)
        if abs(n) >= 1e6:
            return f"{n/1e6:.1f}M"
        if abs(n) >= 1e4:
            return f"{n/1e3:.0f}K"
        return f"{int(round(n)):,}"

    def card(key, value, value_display, label, sub, tip, action, undercount=None, year=None):
        return {"key": key, "value": value, "value_display": value_display,
                "label": label, "sub": sub, "tip": tip, "action": action,
                "undercount": undercount, "year": year}

    totals = [
        card("pesticides", round(pest_lbs), _compact(pest_lbs),
             "lbs pesticide applied", (str(pest_year) if pest_year else None),
             "Agricultural pesticide applied statewide (USGS NAWQA EPest, latest year). "
             "A modeled estimate of crop-protection use only — excludes lawn, golf and aquatic use.",
             {"type": "choropleth", "value": "pesticide"}, year=pest_year),
        card("tri", tri_ct, _num(tri_ct), "TRI industrial facilities",
             (f"{_compact_lbs(tri_lbs)} released · {tri_year}" if tri_lbs else None),
             "Facilities that self-report toxic chemical releases under EPA's Toxics "
             "Release Inventory, and total pounds released on-site in the latest year.",
             {"type": "layer", "cb": "tri-sites"},
             undercount="Self-reported; small emitters and non-covered industries are excluded.",
             year=tri_year),
        card("contamination", contam_ct, _num(contam_ct), "Superfund / contamination sites", None,
             "Federal Superfund (NPL) sites plus compiled major contaminated sites (EPA SEMS + curated).",
             {"type": "layer", "cb": "contam-sites"},
             undercount="A curated subset, not every contaminated site in Michigan."),
        card("ust_open", ust_open, _num(ust_open), "leaking storage-tank sites (open releases)", None,
             "Underground storage tank sites with an OPEN confirmed release still under "
             "corrective action (EGLE Part 213). Excludes closed and merely-licensed tanks.",
             {"type": "layer", "cb": "ust-sites"},
             undercount="Regulated tanks only — unregistered residential/home heating-oil tanks are not included."),
        card("landfills", landfill_ct, _num(landfill_ct), "landfills & waste facilities", None,
             "Active/accepting licensed solid-waste landfills + disposal hazardous-waste "
             "facilities (Michigan EGLE Part 115 / Part 111).",
             {"type": "layer", "cb": "landfill-sites"},
             undercount="Active-only — closed/pre-regulation landfills are not in this layer."),
        card("pfas", pfas_ct, _num(pfas_ct), "PFAS sites & areas of interest", None,
             "Confirmed PFAS sites and areas of interest under investigation (Michigan MPART / EGLE).",
             {"type": "layer", "cb": "pfas-sites"},
             undercount="The PFAS list keeps growing as investigation continues."),
        card("coal_ash", coal_ct, _num(coal_ct), "coal ash (CCR) sites", None,
             "Michigan coal combustion residuals facilities (curated directory mirroring EPA's CCR list).",
             {"type": "layer", "cb": "coal-ash-sites"}),
        card("golf", golf_ct, _num(golf_ct), "golf courses", None,
             "Golf-course locations (OpenStreetMap) — an intensive-turf land use the "
             "agricultural pesticide layer excludes. Amounts applied are not public and never shown.",
             {"type": "layer", "cb": "golf-sites"}),
        card("water", water_ct, _num(water_ct), "water monitoring sites",
             (f"{water_det:,} with a detection · {water_exc:,} over an MCL" if water_ct else None),
             "Surface- and ground-water pesticide monitoring stations (USGS/EPA Water "
             "Quality Portal), and how many have any detection or an MCL exceedance.",
             {"type": "layer", "cb": "wq-sites"},
             undercount="Sampling is uneven — absence of detections can reflect a lack of sampling."),
        card("air_toxics", round(atx_avg, 1) if atx_avg is not None else None,
             (f"{atx_avg:.1f}" if atx_avg is not None else "—"),
             "avg air-toxics cancer risk (per million)",
             (f"highest tract {round(atx_top['total_risk'])} · {atx_top['county_name']} Co."
              if atx_top else None),
             "Modeled lifetime cancer risk from air toxics, chance-in-a-million, averaged "
             "over Michigan census tracts, with the single highest-risk tract (EPA AirToxScreen). "
             "A screening estimate, not measured risk at any address.",
             {"type": "choropleth", "value": "air_toxics"}),
    ]

    # ---- honest cross-layer callouts (factual, sourced; medium/standard
    # labelled). Each carries a `target` so the frontend can jump to the exact
    # county / site / facility the number comes from (computed at request time —
    # no schema change). ----
    notable = []
    r = _ov_row(cur, "SELECT co.name, co.fips AS fips, COUNT(*) c FROM ust_sites u "
                     "JOIN counties co ON co.fips = u.county_fips "
                     "WHERE u.category='leaking_open' GROUP BY u.county_fips "
                     "ORDER BY c DESC LIMIT 1")
    if r:
        notable.append({
            "label": "Most open leaking-tank releases",
            "value": f"{r['name']} County — {r['c']:,}",
            "source": "Michigan EGLE RRD (Part 213)",
            "target": {"kind": "county", "fips": r["fips"], "cb": "ust-sites"}})
    r = _ov_row(cur, "SELECT name, site_type, county, county_fips, latitude, longitude, "
                     "max_ppt FROM pfas_features WHERE kind='surface_water' "
                     "AND max_ppt IS NOT NULL ORDER BY max_ppt DESC LIMIT 1")
    if r and r["max_ppt"]:
        wb = (r["site_type"] or "").strip()
        cty = f"{r['county']} Co." if r["county"] else None
        where = " · ".join(x for x in (wb or None, cty) if x) or "a monitored water body"
        tgt = None
        if r["latitude"] is not None and r["longitude"] is not None:
            tgt = {"kind": "feature", "focus": "pfas_water",
                   "lat": r["latitude"], "lng": r["longitude"], "fips": r["county_fips"]}
        notable.append({
            "label": "Highest PFAS in surface water",
            "value": f"{round(r['max_ppt']):,} ppt — {where}",
            "note": "single PFAS analyte in a surface-water sample — surface water, not drinking water",
            "source": "Michigan EGLE surface-water PFAS sampling",
            "target": tgt})
    if tri_year:
        r = _ov_row(cur, "SELECT f.facility_name, f.county, f.facility_id, f.latitude, "
                         "f.longitude, SUM(r.total_lbs) t FROM tri_release r "
                         "JOIN tri_facility f ON f.facility_id = r.facility_id "
                         "WHERE r.year = ? GROUP BY r.facility_id ORDER BY t DESC LIMIT 1",
                    (tri_year,))
        if r and r["t"]:
            loc = f" ({r['county']} Co.)" if r["county"] else ""
            tgt = None
            if r["latitude"] is not None and r["longitude"] is not None:
                tgt = {"kind": "feature", "focus": "tri", "id": r["facility_id"],
                       "lat": r["latitude"], "lng": r["longitude"]}
            notable.append({
                "label": f"Largest single TRI releaser ({tri_year})",
                "value": f"{r['facility_name']}{loc} — {_compact_lbs(r['t'])}",
                "source": "EPA Toxics Release Inventory (self-reported)",
                "target": tgt})

    # ECHO significant noncompliance — the county (or counties) with the most
    # facilities flagged SNC (significant noncompliance) or CAA HPV (high-priority
    # violation). Chosen over the single-facility "most quarters in NC" metric
    # because that ties at 12/12 across many facilities; the county count is the
    # clearer, navigable fact and parallels the UST county call-out above. Ties are
    # named honestly rather than picking an arbitrary single "winner".
    echo_rows = cur.execute(
        "SELECT co.name, co.fips AS fips, COUNT(*) c FROM echo_facilities e "
        "JOIN counties co ON co.fips = e.county_fips "
        "WHERE e.snc_flag = 'Y' OR e.caa_hpv_flag = 'Y' "
        "GROUP BY e.county_fips ORDER BY c DESC, co.name ASC").fetchall()
    if echo_rows and echo_rows[0]["c"]:
        top = echo_rows[0]["c"]
        tied = [r for r in echo_rows if r["c"] == top]
        names = [r["name"] for r in tied]
        if len(names) == 1:
            value = f"{names[0]} County — {top:,}"
        elif len(names) == 2:
            value = f"{names[0]} & {names[1]} counties (tied) — {top:,} each"
        else:
            value = f"{len(names)} counties tied at {top:,} each ({', '.join(names[:3])}…)"
        notable.append({
            "label": "Most facilities flagged in significant noncompliance",
            "value": value,
            "note": "facilities flagged for significant noncompliance (SNC) or a "
                    "high-priority Clean Air Act violation (HPV) over the trailing "
                    "12 federal fiscal quarters",
            "source": "EPA ECHO — EPA/state determinations, alleged not adjudicated",
            "target": {"kind": "county", "fips": tied[0]["fips"], "cb": "echo-sites"}})

    # Orphan oil & gas wells — statewide count plus the county with the most.
    # Computed live using the SAME orphan category the map filters by
    # (_OGW_CATEGORY_SQL), so this stays consistent with the orphan sub-toggle's
    # marker count. (That category count, 214, is smaller than well_status='Orphan'
    # = 223 because a handful of orphan-status wells are also injection/disposal
    # wells and are bucketed under Disposal & injection.) Definition mirrors the
    # app's orphan-well tooltip.
    ot = _ov_row(cur, f"SELECT COUNT(*) c FROM oil_gas_wells WHERE {_OGW_CATEGORY_SQL} = 'orphan'")
    orphan_total = ot["c"] if ot else 0
    if orphan_total:
        rc = _ov_row(cur, f"SELECT co.name, co.fips AS fips, COUNT(*) c FROM oil_gas_wells w "
                          f"JOIN counties co ON co.fips = w.county_fips "
                          f"WHERE {_OGW_CATEGORY_SQL} = 'orphan' GROUP BY w.county_fips "
                          f"ORDER BY c DESC, co.name ASC LIMIT 1")
        value = f"{orphan_total:,} statewide"
        target = None
        if rc and rc["c"]:
            value += f" · most in {rc['name']} County ({rc['c']:,})"
            target = {"kind": "county", "fips": rc["fips"], "cb": "oilgas-sites"}
        notable.append({
            "label": "Orphan oil & gas wells",
            "value": value,
            "note": "wells whose responsible operator EGLE has determined is unknown, "
                    "insolvent, or deceased — so the state's Orphan Well Program "
                    "(NREPA Part 616) becomes responsible for plugging and cleanup",
            "source": "Michigan EGLE Orphan Well Program",
            "target": target})

    # Great Lakes restoration progress — statewide BUI counts across all AOCs.
    # Deliberately a `notable` callout (not a totals-grid card): restoration
    # progress is real content, but an AOC is a use-impairment STATUS, not a
    # count that should be ranked beside the measured/inventoried layers in the
    # grid. The note states that explicitly, and the target just enables the AOC
    # layer (no false "comparison" with Superfund/TRI/ECHO).
    if _table_exists(cur, "aoc_bui"):
        b = _ov_row(cur, "SELECT COUNT(*) total, SUM(status='removed') removed, "
                         "SUM(status='impaired') impaired FROM aoc_bui")
        a = _ov_row(cur, "SELECT SUM(status='active') active, SUM(status='delisted') delisted "
                         "FROM aoc_areas")
        if b and b["total"]:
            notable.append({
                "label": "Great Lakes restoration progress",
                "value": f"{b['removed'] or 0} of {b['total']} beneficial-use impairments "
                         f"removed across {(a['active'] or 0) + (a['delisted'] or 0)} "
                         f"Areas of Concern",
                "note": f"{b['impaired'] or 0} impairments remain; "
                        f"{a['delisted'] or 0} AOCs fully delisted. An AOC is a "
                        "use-impairment STATUS (EPA/EGLE), not a cleanup or emissions "
                        "metric — not comparable to Superfund, TRI, ECHO or measured "
                        "data. Delisting means uses restored to non-AOC conditions, "
                        "not that an area is pristine.",
                "source": "EPA/EGLE Great Lakes Areas of Concern (BUIs transcribed 2026-10-04)",
                "target": {"kind": "layer", "cb": "aoc-areas"}})

    conn.close()
    return jsonify({"totals": totals, "notable": notable,
                    "as_of_years": {"tri": tri_year, "pesticides": pest_year}})


_TREND_CATS = [
    ("herbicide", "Herbicides"),
    ("insecticide", "Insecticides"),
    ("fungicide", "Fungicides"),
    ("other", "Other"),
]
_TREND_TOP_N = 9   # top individual compounds; the rest fold into "All others"


@app.route("/api/trend")
def api_trend():
    """Year-over-year pesticide composition (pounds per year) for the statewide
    total or one county, split by category and by top individual compounds.

    Query params: fips (optional — statewide if omitted), estimate, category
    (optional — scopes the 'top compounds' set to that category).
    Returns years[], categories[] (4 stacked bands), compounds[] (top N + "All
    others"), total[], and a scope label.
    """
    fips = (request.args.get("fips") or "").strip()
    estimate = request.args.get("estimate", "avg")
    category = request.args.get("category", "all")
    col = estimate_column(estimate)

    conn = db()
    cur = conn.cursor()
    base_cond = ""
    base_params: list = []
    scope = "Statewide"
    if fips:
        row = cur.execute("SELECT name FROM counties WHERE fips = ?", (fips,)).fetchone()
        if row:
            base_cond = "WHERE pu.county_fips = ?"
            base_params = [fips]
            scope = f"{row['name']} County"

    years = [r[0] for r in cur.execute(
        f"SELECT DISTINCT year FROM pesticide_use pu {base_cond} ORDER BY year",
        base_params)]
    yi = {y: i for i, y in enumerate(years)}
    n = len(years)

    def to_lbs(kg):
        return (kg or 0.0) * KG_TO_LB

    # --- per-year totals ---
    total = [0.0] * n
    for r in cur.execute(
        f"SELECT pu.year AS y, SUM({col}) AS kg FROM pesticide_use pu "
        f"{base_cond} GROUP BY pu.year", base_params):
        total[yi[r["y"]]] = to_lbs(r["kg"])

    # --- per-year by category (folding growth_regulator etc. into 'other') ---
    cat_series = {k: [0.0] * n for k, _ in _TREND_CATS}
    for r in cur.execute(
        f"""SELECT pu.year AS y, COALESCE(pc.category,'other') AS cat, SUM({col}) AS kg
              FROM pesticide_use pu
         LEFT JOIN pesticide_categories pc ON pc.compound = pu.compound
            {base_cond} GROUP BY pu.year, cat""", base_params):
        bucket = r["cat"] if r["cat"] in ("herbicide", "insecticide", "fungicide") else "other"
        cat_series[bucket][yi[r["y"]]] += to_lbs(r["kg"])
    categories = [{"key": k, "label": lbl,
                   "values": [round(v, 1) for v in cat_series[k]]}
                  for k, lbl in _TREND_CATS]

    # --- top individual compounds (optionally scoped to a category filter) ---
    valid_cat = {"herbicide", "insecticide", "fungicide"}
    if category in valid_cat:
        cat_cond = "AND COALESCE(pc.category,'other') = ?"
        cat_p = [category]
        ref_total = cat_series[category]
    elif category in ("other", "growth_regulator"):
        cat_cond = "AND COALESCE(pc.category,'other') NOT IN ('herbicide','insecticide','fungicide')"
        cat_p = []
        ref_total = cat_series["other"]
    else:
        cat_cond, cat_p, ref_total = "", [], total

    where_for_top = base_cond if base_cond else "WHERE 1=1"
    top = cur.execute(
        f"""SELECT pu.compound AS c, SUM({col}) AS kg
              FROM pesticide_use pu
         LEFT JOIN pesticide_categories pc ON pc.compound = pu.compound
            {where_for_top} {cat_cond}
             GROUP BY pu.compound ORDER BY kg DESC NULLS LAST LIMIT ?""",
        [*base_params, *cat_p, _TREND_TOP_N]).fetchall()
    top_names = [r["c"] for r in top]

    compounds = []
    if top_names:
        comp_series = {name: [0.0] * n for name in top_names}
        placeholders = ",".join("?" * len(top_names))
        comp_cond = f"pu.compound IN ({placeholders})"
        comp_params = list(top_names)
        if fips:
            comp_cond += " AND pu.county_fips = ?"
            comp_params.append(fips)
        for r in cur.execute(
            f"SELECT pu.year AS y, pu.compound AS c, SUM({col}) AS kg "
            f"FROM pesticide_use pu WHERE {comp_cond} GROUP BY pu.year, pu.compound",
            comp_params):
            comp_series[r["c"]][yi[r["y"]]] += to_lbs(r["kg"])
        compounds = [{"name": name.title(),
                      "values": [round(v, 1) for v in comp_series[name]]}
                     for name in top_names]
        others = [max(0.0, ref_total[i] - sum(comp_series[nm][i] for nm in top_names))
                  for i in range(n)]
        if any(v > 0 for v in others):
            compounds.append({"name": "All others",
                              "values": [round(v, 1) for v in others]})

    # --- per-year "Other" breakdown: which specific compounds make up the
    # "Other" band each year (the band is otherwise an opaque catch-all). Pulled
    # straight from the loaded EPest data; each poundage matches the underlying
    # rows. A code-side sub-type lookup (categories.subtype) labels the big
    # drivers — fumigants, PGRs — and leaves the rest unlabelled. ---
    other_breakdown: dict[str, list] = {}
    for r in cur.execute(
        f"""SELECT pu.year AS y, pu.compound AS c, SUM({col}) AS kg
              FROM pesticide_use pu
         LEFT JOIN pesticide_categories pc ON pc.compound = pu.compound
            {where_for_top}
             AND COALESCE(pc.category,'other') NOT IN ('herbicide','insecticide','fungicide')
             GROUP BY pu.year, pu.compound""", base_params):
        lbs = to_lbs(r["kg"])
        if lbs <= 0:
            continue
        other_breakdown.setdefault(str(r["y"]), []).append({
            "compound": r["c"], "lbs": round(lbs, 1),
            "subtype": compound_subtype(r["c"]),
        })
    for lst in other_breakdown.values():
        lst.sort(key=lambda d: d["lbs"], reverse=True)

    conn.close()
    return jsonify({
        "scope": scope,
        "fips": fips or None,
        "category_filter": category if category != "all" else None,
        "years": years,
        "total": [round(v, 1) for v in total],
        "categories": categories,
        "compounds": compounds,
        "other_breakdown": other_breakdown,
    })


@app.route("/api/compound/<compound>")
def api_compound(compound: str):
    """Statewide trend for one compound, plus per-county breakdown for the latest year."""
    conn = db()
    cur = conn.cursor()
    compound = compound.upper()
    estimate = request.args.get("estimate", "avg")
    col = estimate_column(estimate)
    trend = cur.execute(f"""
        SELECT year, SUM({col}) AS kg
          FROM pesticide_use
         WHERE compound = ?
         GROUP BY year
         ORDER BY year
    """, (compound,)).fetchall()
    if not trend:
        conn.close()
        abort(404, "Unknown compound")
    latest = trend[-1]["year"]
    counties = cur.execute(f"""
        SELECT c.fips, c.name, {col} AS kg
          FROM pesticide_use pu
          JOIN counties c ON c.fips = pu.county_fips
         WHERE pu.compound = ? AND pu.year = ?
         ORDER BY kg DESC NULLS LAST
    """, (compound, latest)).fetchall()
    category = cur.execute(
        "SELECT category FROM pesticide_categories WHERE compound = ?",
        (compound,),
    ).fetchone()
    conn.close()
    return lb_jsonify({
        "compound": compound,
        "category": category["category"] if category else "other",
        "trend": [{"year": r["year"], "kg": r["kg"] or 0} for r in trend],
        "latest_year": latest,
        "counties": [dict(r) for r in counties],
    })


# Facility layers searchable by name. Each tuple:
#   (table, name_col, alt_name_col, id_col, county_col, layer, type_label)
# `layer` maps to the frontend's _FOCUS config so selecting a result flies to
# the site and opens its popup. UST is handled specially (its category picks the
# focus layer); coal-ash lives in a Python module, not the DB (handled below).
_FACILITY_TABLES = [
    ("tri_facility",        "facility_name", "parent_company", "facility_id", "county",
     "tri",           "TRI toxic-release facility"),
    ("contamination_sites", "site_name",     "company",        "site_key",    "county",
     "contamination", "Contamination / Superfund site"),
    ("landfill_sites",      "name",          "operator",       "site_key",    "county",
     "landfill",      "Landfill / waste facility"),
    ("pfas_features",       "name",          None,             "feature_key", "county",
     "pfas",          "PFAS site"),
]


def _table_exists(cur, name: str) -> bool:
    return cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _search_places(cur, q: str, limit: int = 12) -> list[dict]:
    """Cities, villages, townships, CDPs and ZIP areas matching `q`, each with its
    type and parent county so the UI can disambiguate duplicate names."""
    if not _table_exists(cur, "places"):
        return []
    qu = q.upper()
    rows = cur.execute(
        """
        SELECT place_id, name, name_full, kind, county_fips, county_name, counties,
               lat, lng, min_lat, min_lng, max_lat, max_lng
          FROM places
         WHERE UPPER(name) LIKE :contains OR UPPER(name_full) LIKE :contains
         ORDER BY
           CASE WHEN UPPER(name) = :exact THEN 0
                WHEN UPPER(name) LIKE :starts THEN 1
                ELSE 2 END,
           CASE kind WHEN 'city' THEN 0 WHEN 'township' THEN 1
                     WHEN 'village' THEN 2 WHEN 'cdp' THEN 3 ELSE 4 END,
           length(name), name
         LIMIT :lim
        """,
        {"contains": f"%{qu}%", "exact": qu, "starts": f"{qu}%", "lim": limit},
    ).fetchall()
    out = []
    for r in rows:
        out.append({
            "place_id": r["place_id"],
            "name": r["name"],
            "name_full": r["name_full"],
            "kind": r["kind"],
            "county_fips": r["county_fips"],
            "county_name": r["county_name"],
            "counties": json.loads(r["counties"]) if r["counties"] else None,
            "lat": r["lat"], "lng": r["lng"],
            "bbox": [r["min_lat"], r["min_lng"], r["max_lat"], r["max_lng"]],
        })
    return out


# Common aliases / nicknames -> canonical site-name substrings the DB actually
# stores, so a search for how people KNOW a site ("green ooze", "Line 6B",
# "stamp sands", "1,4-dioxane") still finds it. Matched when the alias phrase
# appears in the query; the mapped term(s) are searched in addition to the query.
_SEARCH_ALIASES = {
    "green ooze":          ["Electro-Plating Services"],
    "i-696 ooze":          ["Electro-Plating Services"],
    "i696 ooze":           ["Electro-Plating Services"],
    "line 6b":             ["Kalamazoo River"],
    "line 6-b":            ["Kalamazoo River"],
    "marshall oil spill":  ["Kalamazoo River"],
    "enbridge":            ["Kalamazoo River"],
    "dioxane":             ["Gelman"],
    "1,4-dioxane":         ["Gelman"],
    "pall corporation":    ["Gelman"],
    "stamp sands":         ["Torch Lake"],
    "crown vantage":       ["Crown Vantage"],
}


def _search_aocs(cur, q: str, limit: int = 6) -> list[dict]:
    """Great Lakes Areas of Concern by name. Kept a SEPARATE group from facilities
    because an AOC is a polygon (or, for two delisted ones, has no geometry at all)
    — not a point marker — and must stay reachable even without coordinates. Note:
    this is independent of the contamination/Superfund search, so e.g. the Torch
    Lake AOC and the Torch Lake Superfund site surface as distinct results."""
    if not _table_exists(cur, "aoc_areas"):
        return []
    like = f"%{q.upper()}%"
    out = []
    for r in cur.execute(
            "SELECT slug, name, status, delisting_date, geometry FROM aoc_areas "
            "WHERE UPPER(name) LIKE ? ORDER BY status, name LIMIT ?", (like, limit)):
        out.append({"slug": r["slug"], "name": r["name"], "status": r["status"],
                    "delisting_date": r["delisting_date"],
                    "has_geometry": bool(r["geometry"])})
    return out


def _search_facilities(cur, q: str, limit: int = 10) -> list[dict]:
    """Named sites across TRI, Superfund/contamination, landfills, PFAS, UST and
    coal ash — so people who heard about Wurtsmith, Velsicol, Wolverine or Wayne
    Disposal in the news can find them by name (or by a common alias)."""
    qu = q.upper()
    # Expand the search with any alias whose phrase appears in the query.
    ql = q.lower()
    terms = [qu] + [t.upper() for phrase, mapped in _SEARCH_ALIASES.items()
                    if phrase in ql for t in mapped]
    seen_terms, uniq_terms = set(), []
    for t in terms:
        if t not in seen_terms:
            seen_terms.add(t); uniq_terms.append(t)
    found: list[dict] = []

    def _rank(name: str) -> int:
        n = (name or "").upper()
        return 0 if n == qu else (1 if n.startswith(qu) else 2)

    def _collect(term: str):
        contains = f"%{term}%"
        for table, name_col, alt_col, id_col, county_col, layer, type_label in _FACILITY_TABLES:
            if not _table_exists(cur, table):
                continue
            where = f"UPPER({name_col}) LIKE ?"
            params = [contains]
            if alt_col:
                where += f" OR UPPER({alt_col}) LIKE ?"
                params.append(contains)
            sql = (f"SELECT {name_col} AS name, {id_col} AS id, {county_col} AS county, "
                   f"latitude AS lat, longitude AS lng FROM {table} "
                   f"WHERE ({where}) AND latitude IS NOT NULL LIMIT 6")
            for r in cur.execute(sql, params).fetchall():
                found.append({
                    "name": r["name"], "id": r["id"], "county": r["county"],
                    "lat": r["lat"], "lng": r["lng"],
                    "layer": layer, "type_label": type_label,
                })
        # UST: category decides which focus layer (open leak vs other) to fly to.
        if _table_exists(cur, "ust_sites"):
            for r in cur.execute(
                "SELECT facility_name AS name, site_key AS id, county, latitude AS lat, "
                "longitude AS lng, category FROM ust_sites "
                "WHERE UPPER(facility_name) LIKE ? AND latitude IS NOT NULL LIMIT 6",
                (contains,),
            ).fetchall():
                found.append({
                    "name": r["name"], "id": r["id"], "county": r["county"],
                    "lat": r["lat"], "lng": r["lng"],
                    "layer": "ust_open" if r["category"] == "leaking_open" else "ust_other",
                    "type_label": "Storage-tank site",
                })
        # Coal ash lives in a curated Python module, not the DB.
        for s in coal_ash_data.COAL_ASH_SITES:
            nm = s.get("name", "")
            if term in nm.upper():
                found.append({
                    "name": nm, "id": None, "county": s.get("county"),
                    "lat": s.get("lat"), "lng": s.get("lon"),
                    "layer": "coal_ash", "type_label": "Coal ash (CCR) site",
                })

    for t in uniq_terms:
        _collect(t)

    found.sort(key=lambda f: (_rank(f["name"]), len(f["name"] or "")))
    # de-dupe identical name+layer collisions, keep first (best-ranked)
    seen = set()
    deduped = []
    for f in found:
        key = (f["name"], f["layer"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(f)
    return deduped[:limit]


@app.route("/api/search")
def api_search():
    """Free-text search over places, counties, facilities and chemicals.

    Grouped so a mixed result set stays readable: Places (city/village/township/
    CDP/ZIP, each with its parent county for disambiguation), Counties, Facilities
    (named sites across the overlays), and Chemicals (pesticide compounds).
    """
    q = (request.args.get("q") or "").strip()
    if not q:
        return lb_jsonify({"places": [], "counties": [],
                           "facilities": [], "compounds": []})
    like = f"%{q.upper()}%"
    conn = db()
    cur = conn.cursor()
    counties = [dict(r) for r in cur.execute(
        "SELECT fips, name FROM counties WHERE UPPER(name) LIKE ? ORDER BY name LIMIT 8",
        (like,),
    )]
    compounds = [r[0] for r in cur.execute(
        "SELECT DISTINCT compound FROM pesticide_use WHERE compound LIKE ? ORDER BY compound LIMIT 12",
        (like,),
    )]
    places = _search_places(cur, q)
    facilities = _search_facilities(cur, q)
    aocs = _search_aocs(cur, q)
    conn.close()
    return lb_jsonify({"places": places, "counties": counties,
                       "facilities": facilities, "compounds": compounds,
                       "aocs": aocs})


# ---------- Respiratory endpoints ----------


# ---------- Water quality endpoints ----------

def _site_severity(detected: int, exceeds_mcl: int, total: int,
                   exceeds_benchmark: int = 0) -> str:
    """Worst-case severity for a site's marker. A drinking-water MCL violation
    (human-health) outranks an aquatic-life-benchmark exceedance (ecological),
    which outranks a plain detection — so the two standards stay visually
    distinct and an ecological exceedance never looks like a health violation."""
    if total == 0:
        return "no_data"
    if exceeds_mcl > 0:
        return "exceeds_mcl"
    if exceeds_benchmark > 0:
        return "exceeds_benchmark"
    if detected > 0:
        return "detected"
    return "tested_no_detect"


@app.route("/api/water/sites")
def api_water_sites():
    """Monitoring sites with detection counts.
    ?compound=ATRAZINE filters to sites where that compound was detected."""
    compound = (request.args.get("compound") or "").strip().upper()
    medium = (request.args.get("medium") or "").strip().lower()
    conn = db()
    cur = conn.cursor()

    cmp_join = ""
    cmp_args: list = []
    if compound:
        cmp_join = """
            AND EXISTS (
                SELECT 1 FROM water_quality_results r
                 WHERE r.site_id = s.site_id
                   AND r.compound = ? AND r.detected = 1
            )
        """
        cmp_args = [compound]

    med_clause = ""
    med_args: list = []
    if medium in ("water", "groundwater"):
        med_clause = "AND LOWER(r.medium) = ?"
        med_args = [medium]

    rows = cur.execute(f"""
        SELECT s.site_id, s.site_name, s.site_type, s.latitude, s.longitude,
               s.county, s.county_fips, s.huc8, s.organization, s.source,
               COUNT(r.id) AS samples,
               SUM(CASE WHEN r.detected = 1 THEN 1 ELSE 0 END) AS detections,
               SUM(CASE WHEN r.exceeds_mcl = 1 THEN 1 ELSE 0 END) AS exceedances,
               SUM(CASE WHEN r.exceeds_benchmark = 1 THEN 1 ELSE 0 END) AS benchmark_exceedances,
               COUNT(DISTINCT CASE WHEN r.detected = 1 THEN r.compound END) AS compounds
          FROM water_quality_sites s
     LEFT JOIN water_quality_results r ON r.site_id = s.site_id {med_clause}
         WHERE 1=1 {cmp_join}
         GROUP BY s.site_id
    """, (*med_args, *cmp_args)).fetchall()

    out = []
    for r in rows:
        sev = _site_severity(r["detections"] or 0, r["exceedances"] or 0,
                             r["samples"] or 0, r["benchmark_exceedances"] or 0)
        out.append({
            "site_id": r["site_id"], "site_name": r["site_name"],
            "site_type": r["site_type"],
            "latitude": r["latitude"], "longitude": r["longitude"],
            "county": r["county"], "county_fips": r["county_fips"],
            "huc8": r["huc8"], "organization": r["organization"],
            "source": r["source"],
            "samples": r["samples"], "detections": r["detections"],
            "exceedances": r["exceedances"],
            "benchmark_exceedances": r["benchmark_exceedances"],
            "compounds": r["compounds"],
            "severity": sev,
        })
    conn.close()
    return jsonify({"compound": compound or None, "medium": medium or None,
                    "sites": out})


@app.route("/api/water/site/<path:site_id>")
def api_water_site_detail(site_id: str):
    """Full sample-result detail for one site."""
    conn = db()
    cur = conn.cursor()
    site = cur.execute(
        "SELECT * FROM water_quality_sites WHERE site_id = ?", (site_id,)
    ).fetchone()
    if not site:
        conn.close()
        abort(404, "Unknown site")
    rows = cur.execute("""
        SELECT compound, MAX(sample_date) AS latest_date, COUNT(*) AS samples,
               SUM(CASE WHEN detected = 1 THEN 1 ELSE 0 END) AS detections,
               SUM(CASE WHEN exceeds_mcl = 1 THEN 1 ELSE 0 END) AS exceedances,
               SUM(CASE WHEN exceeds_benchmark = 1 THEN 1 ELSE 0 END) AS benchmark_exceedances,
               MAX(CASE WHEN detected = 1 THEN result_value END) AS max_value,
               MAX(unit) AS unit,
               MAX(mcl_value) AS mcl,
               MAX(benchmark_value) AS benchmark
          FROM water_quality_results
         WHERE site_id = ?
         GROUP BY compound
         ORDER BY exceedances DESC, benchmark_exceedances DESC, detections DESC, samples DESC
    """, (site_id,)).fetchall()
    conn.close()
    return jsonify({
        "site": dict(site),
        "compound_summary": [dict(r) for r in rows],
    })


# ---- HUC-8 watershed geometry + point-in-polygon aggregation ----

_HUC_POLYS: list | None = None       # [(huc8, [outer_ring, ...])]
_WS_EXTRA: dict | None = None        # {huc8: {contam, contam_npl, pesticide_kg, total_sites}}
_WS_BASE: list | None = None         # cached simplified display features (built once)

# Douglas-Peucker tolerance in degrees for the display geometry (~222 m). The
# raw HUC-8 file is ~1.2M points / 25 MB; at Michigan statewide zoom that detail
# is invisible, so we simplify to ~3% of the points (~0.8 MB) once and cache it.
_WS_SIMPLIFY_TOL = 0.002


def _dp_simplify(points: list, tol: float) -> list:
    """Iterative Douglas-Peucker line simplification. `points` is [[lon,lat],...];
    keeps the endpoints. Returns the reduced point list."""
    n = len(points)
    if n < 3:
        return points
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        s, e = stack.pop()
        ax, ay = points[s]
        bx, by = points[e]
        dx, dy = bx - ax, by - ay
        seg = dx * dx + dy * dy
        dmax, idx = 0.0, -1
        for i in range(s + 1, e):
            px, py = points[i]
            if seg == 0:
                d = ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / seg
                t = 0.0 if t < 0 else 1.0 if t > 1 else t
                d = ((px - (ax + t * dx)) ** 2 + (py - (ay + t * dy)) ** 2) ** 0.5
            if d > dmax:
                dmax, idx = d, i
        if idx != -1 and dmax > tol:
            keep[idx] = True
            stack.append((s, idx))
            stack.append((idx, e))
    return [points[i] for i in range(n) if keep[i]]


def _simplify_ring(ring: list, tol: float) -> list | None:
    """Simplify one polygon ring; drop it if it collapses below a valid polygon."""
    r = _dp_simplify(ring, tol)
    if len(r) < 4:                    # need >=4 pts (closed ring) to stay valid
        return None
    if r[0] != r[-1]:                 # keep the ring closed
        r = r + [r[0]]
    return r


def _simplify_geometry(geom: dict, tol: float) -> dict | None:
    """Return a new Polygon/MultiPolygon geometry with simplified rings."""
    t = geom.get("type")
    coords = geom.get("coordinates") or []
    if t == "Polygon":
        rings = [rr for rr in (_simplify_ring(r, tol) for r in coords) if rr]
        return {"type": "Polygon", "coordinates": rings} if rings else None
    if t == "MultiPolygon":
        polys = []
        for poly in coords:
            rings = [rr for rr in (_simplify_ring(r, tol) for r in poly) if rr]
            if rings:
                polys.append(rings)
        return {"type": "MultiPolygon", "coordinates": polys} if polys else None
    return geom


_WS_FC: dict | None = None           # cached HUC-8 FC with simplified geometry
MI_HUC8_SIMPLIFIED_PATH = MI_HUC8_GEOJSON_PATH.with_name("mi_huc8.simplified.geojson")


def _ws_simplified_fc() -> dict:
    """The HUC-8 FeatureCollection with display-ready simplified geometry.

    Prefers a prebuilt on-disk simplified file (a fast ~0.8 MB parse). If it's
    missing, simplifies the ~25 MB source ONCE (Douglas-Peucker), writes the
    small file for next time, and caches it in memory. After the first build no
    request ever does runtime simplification, so responses stay fast."""
    global _WS_FC
    if _WS_FC is not None:
        return _WS_FC
    if MI_HUC8_SIMPLIFIED_PATH.exists():
        try:
            _WS_FC = json.loads(MI_HUC8_SIMPLIFIED_PATH.read_text())
            return _WS_FC
        except (OSError, ValueError):
            pass
    if not MI_HUC8_GEOJSON_PATH.exists():
        _WS_FC = {"type": "FeatureCollection", "features": []}
        return _WS_FC
    raw = json.loads(Path(MI_HUC8_GEOJSON_PATH).read_text())
    feats = []
    for f in raw.get("features", []):
        geom = _simplify_geometry(f.get("geometry") or {}, _WS_SIMPLIFY_TOL)
        if not geom:
            continue
        props = f.get("properties") or {}
        feats.append({"type": "Feature",
                      "properties": {"huc8": props.get("huc8"), "name": props.get("name")},
                      "geometry": geom})
    fc = {"type": "FeatureCollection", "features": feats}
    try:
        MI_HUC8_SIMPLIFIED_PATH.write_text(json.dumps(fc))
    except OSError:
        pass
    _WS_FC = fc
    return _WS_FC


def _huc_polys() -> list:
    """Outer rings + bounding box per HUC-8 for point-in-polygon, cached. Built
    from the already-simplified geometry, so there is no runtime DP work and the
    bbox rejects far-away points before the ray-cast even starts."""
    global _HUC_POLYS
    if _HUC_POLYS is not None:
        return _HUC_POLYS
    out: list = []
    for f in _ws_simplified_fc().get("features", []):
        huc = (f.get("properties") or {}).get("huc8")
        geom = f.get("geometry") or {}
        t = geom.get("type")
        coords = geom.get("coordinates") or []
        polys = [coords] if t == "Polygon" else (coords if t == "MultiPolygon" else [])
        outers = []
        for p in polys:
            if not p:
                continue
            ring = p[0]                        # already simplified
            if len(ring) >= 4:
                xs = [pt[0] for pt in ring]
                ys = [pt[1] for pt in ring]
                outers.append((ring, (min(xs), min(ys), max(xs), max(ys))))
        if huc and outers:
            out.append((huc, outers))
    _HUC_POLYS = out
    return out


def _pip(x: float, y: float, ring: list) -> bool:
    """Ray-casting point-in-polygon. ring = [[lon, lat], ...]."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi + 1e-15) + xi):
            inside = not inside
        j = i
    return inside


def _huc_for_point(lon, lat) -> str | None:
    if lon is None or lat is None:
        return None
    for huc, outers in _huc_polys():
        for ring, (minx, miny, maxx, maxy) in outers:
            if lon < minx or lon > maxx or lat < miny or lat > maxy:
                continue                       # bbox reject — skip the ray-cast
            if _pip(lon, lat, ring):
                return huc
    return None


def _watershed_extra(conn) -> dict:
    """Per-watershed aggregates that aren't keyed on huc8 in the DB — computed
    by point-in-polygon and cached. Pesticide is an approximation: each county's
    latest-year total is attributed to the HUC-8 its centroid falls in."""
    global _WS_EXTRA
    if _WS_EXTRA is not None:
        return _WS_EXTRA
    from collections import defaultdict
    extra = defaultdict(lambda: {"contam": 0, "contam_npl": 0,
                                 "pesticide_kg": 0.0, "total_sites": 0})
    # total monitoring sites per watershed (huc8 is stored on the site)
    for r in conn.execute("SELECT huc8, COUNT(*) c FROM water_quality_sites "
                          "WHERE huc8 IS NOT NULL AND huc8 <> '' GROUP BY huc8"):
        extra[r["huc8"]]["total_sites"] = r["c"]
    # contamination / Superfund sites within each watershed (point-in-polygon)
    for r in conn.execute("SELECT latitude lat, longitude lng, status_class "
                          "FROM contamination_sites"):
        huc = _huc_for_point(r["lng"], r["lat"])
        if huc:
            extra[huc]["contam"] += 1
            if r["status_class"] == "npl":
                extra[huc]["contam_npl"] += 1
    # approximate pesticide use per watershed via county centroid → HUC
    latest = conn.execute("SELECT MAX(year) FROM pesticide_use").fetchone()[0]
    pest = {r["county_fips"]: (r["kg"] or 0) for r in conn.execute(
        "SELECT county_fips, SUM((COALESCE(epest_low_kg,0)+COALESCE(epest_high_kg,0))/2.0) kg "
        "FROM pesticide_use WHERE year = ? GROUP BY county_fips", (latest,))}
    for fips, c in _county_centroids().items():
        huc = _huc_for_point(c["lon"], c["lat"])
        if huc and fips in pest:
            extra[huc]["pesticide_kg"] += pest[fips]
    _WS_EXTRA = dict(extra)
    return _WS_EXTRA


def _ws_base_features(conn) -> list:
    """Cached display features: simplified geometry + the static (non-compound)
    properties (name, monitoring-site count, contamination counts, approx
    pesticide use). Built once — the 25 MB source file is read, simplified, and
    merged a single time for the life of the process."""
    global _WS_BASE
    if _WS_BASE is not None:
        return _WS_BASE
    base: list = []
    fc = _ws_simplified_fc()
    if fc.get("features"):
        extra = _watershed_extra(conn)
        for f in fc.get("features", []):
            props = f.get("properties", {}) or {}
            huc = props.get("huc8")
            geom = f.get("geometry")            # already simplified
            if not huc or not geom:
                continue
            e = extra.get(huc, {"contam": 0, "contam_npl": 0,
                                "pesticide_kg": 0.0, "total_sites": 0})
            base.append({
                "huc8": huc, "geometry": geom,
                "static": {
                    "huc8": huc, "name": props.get("name"),
                    "total_sites": e["total_sites"],
                    "contam_sites": e["contam"], "contam_npl": e["contam_npl"],
                    "pesticide_lbs": round((e["pesticide_kg"] or 0) * KG_TO_LB),
                },
            })
    _WS_BASE = base
    return _WS_BASE


@app.route("/api/water/watersheds")
def api_water_watersheds():
    """HUC-8 watershed polygons with per-watershed data for the interactive
    choropleth: pesticide detections/exceedances, monitoring-site counts,
    contamination-site counts, and (approx) upstream pesticide use.

    Geometry is simplified and cached once; each request only re-derives the
    compound-specific detection counts, so responses are small and fast."""
    compound = (request.args.get("compound") or "").strip().upper()
    conn = db()
    cur = conn.cursor()
    where = ["r.detected = 1"]
    args: list = []
    if compound:
        where.append("r.compound = ?")
        args.append(compound)
    counts = {
        row["huc8"]: {"detections": row["detections"],
                      "exceedances": row["exceedances"],
                      "sites_with_detections": row["sites"]}
        for row in cur.execute(f"""
            SELECT s.huc8,
                   COUNT(*) AS detections,
                   SUM(CASE WHEN r.exceeds_mcl = 1 THEN 1 ELSE 0 END) AS exceedances,
                   COUNT(DISTINCT s.site_id) AS sites
              FROM water_quality_results r
              JOIN water_quality_sites s ON s.site_id = r.site_id
             WHERE {' AND '.join(where)} AND s.huc8 IS NOT NULL AND s.huc8 <> ''
             GROUP BY s.huc8
        """, args)
    }
    base = _ws_base_features(conn)
    conn.close()
    if not base:
        return jsonify({"type": "FeatureCollection", "features": [],
                        "note": "Watershed polygons not yet downloaded — run the loader."})
    features = []
    for b in base:
        props = dict(b["static"])          # fresh copy; cached geometry is shared read-only
        props.update(counts.get(b["huc8"],
                                {"detections": 0, "exceedances": 0,
                                 "sites_with_detections": 0}))
        features.append({"type": "Feature", "geometry": b["geometry"],
                         "properties": props})
    return jsonify({"type": "FeatureCollection", "features": features})


@app.route("/api/water/compounds")
def api_water_compounds():
    """List of compounds with detection counts (for the UI dropdown / matchup)."""
    conn = db()
    rows = conn.execute("""
        SELECT compound,
               COUNT(*) AS samples,
               SUM(CASE WHEN detected = 1 THEN 1 ELSE 0 END) AS detections,
               SUM(CASE WHEN exceeds_mcl = 1 THEN 1 ELSE 0 END) AS exceedances,
               MAX(mcl_value) AS mcl_value
          FROM water_quality_results
         GROUP BY compound
         HAVING detections > 0
         ORDER BY detections DESC
    """).fetchall()
    conn.close()
    return jsonify({"compounds": [dict(r) for r in rows]})


# ---------- Wind / pesticide-drift overlay ----------

_COUNTY_CENTROIDS: dict[str, dict] | None = None


def _county_centroids() -> dict[str, dict]:
    """{fips: {name, lat, lon}} — bbox centers from the county GeoJSON, cached.
    Matches the frontend's bounds-center so arrows originate consistently."""
    global _COUNTY_CENTROIDS
    if _COUNTY_CENTROIDS is not None:
        return _COUNTY_CENTROIDS
    out: dict[str, dict] = {}
    geo = json.loads(Path(GEOJSON_PATH).read_text())
    for feat in geo.get("features", []):
        fips = str(feat.get("id", ""))
        name = (feat.get("properties") or {}).get("name", "")
        lats: list[float] = []
        lons: list[float] = []

        def walk(coords):
            if not coords:
                return
            if isinstance(coords[0], (int, float)):
                lons.append(coords[0]); lats.append(coords[1])
            else:
                for c in coords:
                    walk(c)
        walk((feat.get("geometry") or {}).get("coordinates"))
        if lats and lons:
            out[fips] = {"name": name,
                         "lat": (min(lats) + max(lats)) / 2,
                         "lon": (min(lons) + max(lons)) / 2}
    _COUNTY_CENTROIDS = out
    return out


def _wind_stations(conn) -> list[dict]:
    """All loaded wind_data station rows as dicts (growing-season aggregate)."""
    rows = conn.execute(
        "SELECT * FROM wind_data WHERE season='growing' AND month=0"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["direction_counts"] = json.loads(d.get("direction_counts") or "{}")
        d["speed_by_direction"] = json.loads(d.get("speed_by_direction") or "{}")
        out.append(d)
    return out


def _nearest_station(lat: float, lon: float, stations: list[dict]) -> dict | None:
    best = None
    best_d = 1e18
    for s in stations:
        if s.get("latitude") is None or s.get("longitude") is None:
            continue
        d = haversine_mi(lat, lon, s["latitude"], s["longitude"])
        if d < best_d:
            best_d = d
            best = s
    if best is None:
        return None
    return {**best, "distance_mi": round(best_d, 1)}


@app.route("/api/wind/stations")
def api_wind_stations():
    """Per-station growing-season wind roses for the map overlay."""
    conn = db()
    stations = _wind_stations(conn)
    conn.close()
    out = []
    for s in stations:
        prevailing = deg_to_dir16(s["direction_deg"]) if s["direction_deg"] is not None else None
        out.append({
            "station_id": s["station_id"], "station_name": s["station_name"],
            "latitude": s["latitude"], "longitude": s["longitude"],
            "county": s["county"], "county_fips": s["county_fips"],
            "direction_deg": s["direction_deg"],
            "prevailing_from": prevailing,
            "drift_toward": deg_to_dir16(opposite_deg(s["direction_deg"])) if s["direction_deg"] is not None else None,
            "avg_speed_mph": s["avg_speed_mph"],
            "pct_calm": s["pct_calm"],
            "direction_counts": s["direction_counts"],
            "speed_by_direction": s["speed_by_direction"],
            "n_obs": s["n_obs"], "years": s["years"],
        })
    return jsonify({"directions": DIRS_16, "stations": out,
                    "season": "growing (Apr–Sep)"})


@app.route("/api/wind/drift")
def api_wind_drift():
    """Drift arrows for high-application counties (default top 25% by total
    pesticide applied). Each arrow originates at the county centroid, points
    downwind (nearest-station prevailing wind + 180°), colored by application
    intensity and lengthened by wind speed."""
    try:
        pct = float(request.args.get("top_pct", "25"))
    except ValueError:
        pct = 25.0
    conn = db()
    rows = conn.execute("""
        SELECT county_fips, county, total_pesticide_kg, pesticide_per_sq_mile
          FROM correlation_analysis
         WHERE total_pesticide_kg IS NOT NULL
         ORDER BY total_pesticide_kg DESC
    """).fetchall()
    stations = _wind_stations(conn)
    conn.close()
    if not rows or not stations:
        return jsonify({"arrows": [], "cutoff_lbs": 0, "top_pct": pct})

    centroids = _county_centroids()
    n_top = max(1, round(len(rows) * pct / 100.0))
    top = rows[:n_top]
    # Intensity color scale over the selected counties (lbs/mi²).
    intensities = [r["pesticide_per_sq_mile"] or 0 for r in top]
    imax = max(intensities) or 1.0
    speeds = [s["avg_speed_mph"] or 0 for s in stations]
    smax = max(speeds) or 1.0
    cutoff_kg = top[-1]["total_pesticide_kg"]

    arrows = []
    for r in top:
        c = centroids.get(r["county_fips"])
        if not c:
            continue
        st = _nearest_station(c["lat"], c["lon"], stations)
        if not st or st["direction_deg"] is None:
            continue
        from_deg = st["direction_deg"]
        drift_deg = opposite_deg(from_deg)
        intensity = (r["pesticide_per_sq_mile"] or 0) / imax
        arrows.append({
            "county_fips": r["county_fips"], "county": r["county"],
            "lat": c["lat"], "lon": c["lon"],
            "total_lbs": (r["total_pesticide_kg"] or 0) * KG_TO_LB,
            "per_sq_mile_lbs": (r["pesticide_per_sq_mile"] or 0) * KG_TO_LB,
            "intensity": round(intensity, 3),
            "prevailing_from_deg": from_deg,
            "prevailing_from": deg_to_dir16(from_deg),
            "drift_deg": drift_deg,
            "drift_toward": deg_to_dir16(drift_deg),
            "avg_speed_mph": st["avg_speed_mph"],
            "speed_scale": round((st["avg_speed_mph"] or 0) / smax, 3),
            "station_id": st["station_id"], "station_name": st["station_name"],
            "station_distance_mi": st["distance_mi"],
        })
    return jsonify({"arrows": arrows, "cutoff_lbs": cutoff_kg * KG_TO_LB,
                    "top_pct": pct, "count": len(arrows)})


@app.route("/api/wind/drift-zone/<fips>")
def api_wind_drift_zone(fips: str):
    """Fan-shaped downwind drift buffer (near/mid/far bands) for one county."""
    conn = db()
    stations = _wind_stations(conn)
    row = conn.execute(
        "SELECT county_fips, county, total_pesticide_kg, pesticide_per_sq_mile "
        "FROM correlation_analysis WHERE county_fips=?", (fips,)
    ).fetchone()
    conn.close()
    centroids = _county_centroids()
    c = centroids.get(fips)
    if not c or not stations:
        abort(404)
    st = _nearest_station(c["lat"], c["lon"], stations)
    if not st or st["direction_deg"] is None:
        abort(404)
    from_deg = st["direction_deg"]
    drift_deg = opposite_deg(from_deg)
    bands = drift_fan(c["lat"], c["lon"], drift_deg)
    return jsonify({
        "county_fips": fips, "county": c["name"],
        "origin": [c["lat"], c["lon"]],
        "prevailing_from_deg": from_deg,
        "prevailing_from": deg_to_dir16(from_deg),
        "drift_deg": drift_deg,
        "drift_toward": deg_to_dir16(drift_deg),
        "avg_speed_mph": st["avg_speed_mph"],
        "station_id": st["station_id"], "station_name": st["station_name"],
        "station_distance_mi": st["distance_mi"],
        "total_lbs": (row["total_pesticide_kg"] or 0) * KG_TO_LB if row else None,
        "bands": bands,
        "disclaimer": DRIFT_DISCLAIMER,
    })


# ---------- EPA Toxics Release Inventory (TRI) ----------

# Pathway keys shared by the choropleth, county detail, and trend chart. Air =
# fugitive + stack; land = on-site remainder; these four sum to total_lbs.
_TRI_PATHWAYS = [
    ("air", "air_lbs", "Air (fugitive + smokestack)"),
    ("water", "water_lbs", "Water (surface-water discharge)"),
    ("land", "land_lbs", "Land (on-site landfill / disposal)"),
    ("underground", "underground_lbs", "Underground injection"),
]
_TRI_TREND_TOP_N = 8       # top individual chemicals; the rest fold into "All others"


def _tri_latest_year(conn) -> int | None:
    r = conn.execute("SELECT MAX(year) FROM tri_release").fetchone()
    return r[0] if r and r[0] is not None else None


@app.route("/api/tri/sites")
def api_tri_sites():
    """TRI facility markers. Each facility carries its most-recent reporting
    year's pathway breakdown, its top chemicals that year, a per-year total
    sparkline, and an up/down trend flag. Quantities are pounds (no kg convert).
    """
    conn = db()
    latest = _tri_latest_year(conn)
    if latest is None:
        conn.close()
        return jsonify({"latest_year": None, "facilities": [], "stats": {}})

    facs = {r["facility_id"]: dict(r)
            for r in conn.execute("SELECT * FROM tri_facility")}

    yearly: dict = {}     # fid -> {year: {total,air,water,land,underground}}
    for r in conn.execute(
        """SELECT facility_id AS fid, year,
                  SUM(total_lbs) t, SUM(air_lbs) a, SUM(water_lbs) w,
                  SUM(land_lbs) l, SUM(underground_lbs) u
             FROM tri_release GROUP BY facility_id, year"""):
        yearly.setdefault(r["fid"], {})[r["year"]] = {
            "total": r["t"] or 0.0, "air": r["a"] or 0.0, "water": r["w"] or 0.0,
            "land": r["l"] or 0.0, "underground": r["u"] or 0.0}

    chems: dict = {}      # fid -> {year: [ {chemical, lbs, pfas, carcinogen} ]}
    for r in conn.execute(
        """SELECT facility_id AS fid, year, chemical, is_pfas, is_carcinogen,
                  SUM(total_lbs) lbs
             FROM tri_release GROUP BY facility_id, year, chemical
             ORDER BY lbs DESC"""):
        chems.setdefault(r["fid"], {}).setdefault(r["year"], []).append({
            "chemical": (r["chemical"] or "").title(),
            "lbs": round(r["lbs"] or 0.0, 1),
            "pfas": bool(r["is_pfas"]), "carcinogen": bool(r["is_carcinogen"])})
    echo = _echo_enrichment(conn, "matched_tri_ids")
    conn.close()

    out = []
    for fid, f in facs.items():
        yrs = yearly.get(fid)
        if not yrs:
            continue
        fac_latest = max(yrs)
        cur = yrs[fac_latest]
        spark = [{"year": y, "total": round(yrs[y]["total"], 1)}
                 for y in sorted(yrs)]
        vals = [p["total"] for p in spark]
        trend = "flat"
        if len(vals) >= 2 and vals[0] > 0:
            change = (vals[-1] - vals[0]) / vals[0]
            trend = "up" if change > 0.15 else "down" if change < -0.15 else "flat"
        top_chem = (chems.get(fid, {}).get(fac_latest, []))[:6]
        summary = tri_reference.company_summary(
            f["parent_company"], f["facility_name"], f["industry_sector"],
            [c["chemical"] for c in top_chem], fac_latest)
        out.append({
            "facility_id": fid, "name": f["facility_name"],
            "parent_company": f["parent_company"], "city": f["city"],
            "street_address": f["street_address"],
            "county": f["county"], "county_fips": f["county_fips"],
            "lat": f["latitude"], "lng": f["longitude"],
            "naics_code": f["naics_code"], "industry_sector": f["industry_sector"],
            "federal": bool(f["federal_facility"]),
            "company_summary": summary["text"], "summary_sourced": summary["sourced"],
            "year": fac_latest,
            "total_lbs": round(cur["total"], 1),
            "air_lbs": round(cur["air"], 1), "water_lbs": round(cur["water"], 1),
            "land_lbs": round(cur["land"], 1),
            "underground_lbs": round(cur["underground"], 1),
            "top_chemicals": top_chem,
            "spark": spark, "trend": trend,
            "echo": echo.get(fid),       # ECHO compliance, only where ID-joined
        })
    out.sort(key=lambda x: x["total_lbs"], reverse=True)
    stats = {"max_total": out[0]["total_lbs"] if out else 0,
             "facility_count": len(out), "latest_year": latest}
    return jsonify({"latest_year": latest, "facilities": out, "stats": stats})


@app.route("/api/tri/density")
def api_tri_density():
    """Per-county TRI choropleth. ?metric=total|air|water|land|pfas selects the
    pathway; ?year defaults to the latest reporting year."""
    metric = request.args.get("metric", "total")
    year = request.args.get("year", type=int)
    conn = db()
    latest = _tri_latest_year(conn)
    if latest is None:
        conn.close()
        return jsonify({"metric": metric, "year": None, "counties": [], "stats": {}})
    if year is None:
        year = latest
    if metric == "pfas":
        val_expr = "SUM(CASE WHEN r.is_pfas = 1 THEN r.total_lbs ELSE 0 END)"
    else:
        col = {"total": "total_lbs", "air": "air_lbs", "water": "water_lbs",
               "land": "land_lbs"}.get(metric, "total_lbs")
        val_expr = f"SUM(r.{col})"
    rows = conn.execute(
        f"""SELECT c.fips, c.name, {val_expr} AS value,
                   COUNT(DISTINCT r.facility_id) AS facilities
              FROM counties c
         LEFT JOIN tri_facility f ON f.county_fips = c.fips
         LEFT JOIN tri_release r ON r.facility_id = f.facility_id AND r.year = ?
          GROUP BY c.fips, c.name ORDER BY c.name""", (year,)).fetchall()
    conn.close()
    out = [{"fips": r["fips"], "name": r["name"],
            "value": round(r["value"] or 0.0, 1), "facilities": r["facilities"] or 0}
           for r in rows]
    vals = [o["value"] for o in out if o["value"] > 0]
    stats = {"max": max(vals) if vals else 0, "min": min(vals) if vals else 0,
             "mean": (sum(vals) / len(vals)) if vals else 0,
             "counties_with_data": len(vals), "total_counties": len(out),
             "year": year}
    return jsonify({"metric": metric, "year": year, "counties": out, "stats": stats})


@app.route("/api/tri/county")
def api_tri_county():
    """County-click detail for the TRI choropleth: pathway breakdown, top
    facilities, and top chemicals for the given county + year."""
    fips = (request.args.get("fips") or "").strip()
    year = request.args.get("year", type=int)
    conn = db()
    latest = _tri_latest_year(conn)
    if year is None:
        year = latest
    name_row = conn.execute("SELECT name FROM counties WHERE fips = ?", (fips,)).fetchone()
    if not name_row or latest is None:
        conn.close()
        return jsonify({"fips": fips, "name": None, "year": year, "total_lbs": 0,
                        "pathways": [], "top_facilities": [], "top_chemicals": []})
    p = conn.execute(
        """SELECT SUM(r.total_lbs) t, SUM(r.air_lbs) a, SUM(r.water_lbs) w,
                  SUM(r.land_lbs) l, SUM(r.underground_lbs) u,
                  COUNT(DISTINCT r.facility_id) facs
             FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id
            WHERE f.county_fips = ? AND r.year = ?""", (fips, year)).fetchone()
    pathways = [
        {"key": "air", "label": "Air", "lbs": round(p["a"] or 0.0, 1)},
        {"key": "water", "label": "Water", "lbs": round(p["w"] or 0.0, 1)},
        {"key": "land", "label": "Land", "lbs": round(p["l"] or 0.0, 1)},
        {"key": "underground", "label": "Underground", "lbs": round(p["u"] or 0.0, 1)},
    ]
    top_f = [{"facility_id": r["facility_id"], "name": r["facility_name"],
              "industry": r["industry_sector"], "lbs": round(r["t"] or 0.0, 1)}
             for r in conn.execute(
        """SELECT f.facility_id, f.facility_name, f.industry_sector, SUM(r.total_lbs) t
             FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id
            WHERE f.county_fips = ? AND r.year = ?
            GROUP BY r.facility_id ORDER BY t DESC LIMIT 5""", (fips, year))]
    # `key` is the raw chemical name (used to drill into /api/tri/chemical);
    # `chemical` is the title-cased display form.
    top_c = [{"key": r["chemical"], "chemical": (r["chemical"] or "").title(),
              "cas": r["cas"], "lbs": round(r["t"] or 0.0, 1),
              "pfas": bool(r["pf"]), "carcinogen": bool(r["cc"])}
             for r in conn.execute(
        """SELECT r.chemical, MAX(r.cas) cas, MAX(r.is_pfas) pf, MAX(r.is_carcinogen) cc,
                  SUM(r.total_lbs) t
             FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id
            WHERE f.county_fips = ? AND r.year = ?
            GROUP BY r.chemical ORDER BY t DESC LIMIT 6""", (fips, year))]
    conn.close()
    return jsonify({
        "fips": fips, "name": name_row["name"], "year": year,
        "total_lbs": round(p["t"] or 0.0, 1), "facilities": p["facs"] or 0,
        "pathways": pathways, "top_facilities": top_f, "top_chemicals": top_c,
    })


@app.route("/api/tri/chemical")
def api_tri_chemical():
    """Drill-down for one chemical in one county: sourced plain-language profile
    (what it is, uses, health/carcinogen class, typical pathways), the county's
    and the statewide total pounds released, the per-pathway split in the county,
    and the county facilities that release it. ?fips= &chemical= (raw name)."""
    fips = (request.args.get("fips") or "").strip()
    chem = (request.args.get("chemical") or "").strip()
    year = request.args.get("year", type=int)
    conn = db()
    latest = _tri_latest_year(conn)
    if year is None:
        year = latest
    if not chem or latest is None:
        conn.close()
        return jsonify({"chemical": chem, "found": False})

    name_row = conn.execute("SELECT name FROM counties WHERE fips = ?", (fips,)).fetchone()
    # County-level totals + pathway split for this chemical (case-insensitive match).
    c = conn.execute(
        """SELECT MAX(r.cas) cas, MAX(r.is_pfas) pf, MAX(r.is_carcinogen) cc,
                  SUM(r.total_lbs) t, SUM(r.air_lbs) a, SUM(r.water_lbs) w,
                  SUM(r.land_lbs) l, SUM(r.underground_lbs) u
             FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id
            WHERE f.county_fips = ? AND r.year = ? AND UPPER(r.chemical) = UPPER(?)""",
        (fips, year, chem)).fetchone()
    statewide = conn.execute(
        "SELECT SUM(total_lbs) t FROM tri_release WHERE year = ? AND UPPER(chemical) = UPPER(?)",
        (year, chem)).fetchone()
    facilities = [{"name": r["facility_name"], "lbs": round(r["t"] or 0.0, 1)}
                  for r in conn.execute(
        """SELECT f.facility_name, SUM(r.total_lbs) t
             FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id
            WHERE f.county_fips = ? AND r.year = ? AND UPPER(r.chemical) = UPPER(?)
            GROUP BY r.facility_id ORDER BY t DESC""", (fips, year, chem))]
    conn.close()

    is_carc = bool(c["cc"]) if c else False
    profile = tri_reference.chemical_profile(chem, c["cas"] if c else None, is_carc)
    return jsonify({
        "found": True,
        "chemical": chem.title(), "cas": (c["cas"] if c else None),
        "pfas": bool(c["pf"]) if c else False, "carcinogen": is_carc,
        "county": name_row["name"] if name_row else None, "fips": fips, "year": year,
        "county_total_lbs": round((c["t"] or 0.0) if c else 0.0, 1),
        "statewide_total_lbs": round((statewide["t"] or 0.0) if statewide else 0.0, 1),
        "pathways": [
            {"key": "air", "label": "Air", "lbs": round((c["a"] or 0.0) if c else 0.0, 1)},
            {"key": "water", "label": "Water", "lbs": round((c["w"] or 0.0) if c else 0.0, 1)},
            {"key": "land", "label": "Land", "lbs": round((c["l"] or 0.0) if c else 0.0, 1)},
            {"key": "underground", "label": "Underground", "lbs": round((c["u"] or 0.0) if c else 0.0, 1)},
        ],
        "facilities": facilities,
        "profile": profile,
    })


@app.route("/api/chemical")
def api_chemical():
    """General chemical-info lookup, reusable wherever a chemical/compound name
    appears (water-site popups, TRI popups, county compound lists, trends).

    Merges three honest sources: the curated hazard profile (tri_reference),
    reported agricultural pesticide use, and reported industrial TRI releases.
    Whatever isn't available is simply omitted — no health claims are invented.
    ?name= (required), optional ?fips= to add county-level TRI detail."""
    name = (request.args.get("name") or "").strip()
    fips = (request.args.get("fips") or "").strip()
    site = (request.args.get("site") or "").strip()
    if not name:
        return jsonify({"found": False, "name": name})
    conn = db()

    # --- cached PubChem enrichment (real description, formula, CAS, CID) --- #
    chem = conn.execute(
        "SELECT name, cas, pubchem_cid, description, description_source, "
        "       molecular_formula, molecular_weight, iupac_name, synonyms "
        "  FROM chemical_reference WHERE name_key = UPPER(?)", (name,)).fetchone()
    pubchem = None
    if chem and chem["pubchem_cid"]:
        try:
            syns = json.loads(chem["synonyms"]) if chem["synonyms"] else []
        except (TypeError, ValueError):
            syns = []
        pubchem = {
            "cid": chem["pubchem_cid"],
            "description": chem["description"],
            "description_source": chem["description_source"],
            "molecular_formula": chem["molecular_formula"],
            "molecular_weight": chem["molecular_weight"],
            "iupac_name": chem["iupac_name"],
            "synonyms": syns,
            "url": f"https://pubchem.ncbi.nlm.nih.gov/compound/{chem['pubchem_cid']}",
        }

    # --- pesticide side (agricultural use) -------------------------------- #
    pc = conn.execute(
        "SELECT category, toxicity_class FROM pesticide_categories "
        "WHERE UPPER(compound) = UPPER(?)", (name,)).fetchone()
    puse = conn.execute(
        "SELECT year, SUM(epest_high_kg) kg FROM pesticide_use "
        "WHERE UPPER(compound) = UPPER(?) GROUP BY year ORDER BY year", (name,)).fetchall()
    is_pesticide = bool(pc) or bool(puse)
    pest = None
    if is_pesticide:
        latest = puse[-1] if puse else None
        pest = {
            "category": pc["category"] if pc else None,
            "toxicity_class": pc["toxicity_class"] if pc else None,
            "latest_year": latest["year"] if latest else None,
            "statewide_lbs": round((latest["kg"] or 0.0) * KG_TO_LB, 1) if latest else None,
        }
        # County-specific applied amount, same (latest) year as the statewide
        # figure so the two are directly comparable in the popup.
        if fips and latest:
            crow = conn.execute(
                "SELECT SUM(epest_high_kg) kg FROM pesticide_use "
                "WHERE UPPER(compound) = UPPER(?) AND county_fips = ? AND year = ?",
                (name, fips, latest["year"])).fetchone()
            cnm = conn.execute(
                "SELECT name FROM counties WHERE fips = ?", (fips,)).fetchone()
            pest["county"] = cnm["name"] if cnm else None
            pest["county_lbs"] = round((crow["kg"] or 0.0) * KG_TO_LB, 1) if crow else 0.0

    # --- TRI side (industrial releases) ----------------------------------- #
    tri_latest = _tri_latest_year(conn)
    trow = conn.execute(
        "SELECT MAX(cas) cas, MAX(is_pfas) pf, MAX(is_carcinogen) cc, SUM(total_lbs) t "
        "FROM tri_release WHERE year = ? AND UPPER(chemical) = UPPER(?)",
        (tri_latest, name)).fetchone() if tri_latest is not None else None
    is_tri = bool(trow and (trow["t"] or 0) > 0)
    cas = trow["cas"] if trow else None
    carcinogen = bool(trow["cc"]) if trow else False
    pfas = bool(trow["pf"]) if trow else False
    tri = None
    if is_tri:
        tri = {"year": tri_latest, "statewide_lbs": round(trow["t"] or 0.0, 1)}
        if fips:
            cc = conn.execute(
                "SELECT SUM(r.total_lbs) t, SUM(r.air_lbs) a, SUM(r.water_lbs) w, "
                "       SUM(r.land_lbs) l, SUM(r.underground_lbs) u "
                "  FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id "
                " WHERE f.county_fips = ? AND r.year = ? AND UPPER(r.chemical) = UPPER(?)",
                (fips, tri_latest, name)).fetchone()
            nm = conn.execute("SELECT name FROM counties WHERE fips = ?", (fips,)).fetchone()
            tri["county"] = nm["name"] if nm else None
            tri["county_lbs"] = round((cc["t"] or 0.0) if cc else 0.0, 1)
            tri["pathways"] = [
                {"label": "Air", "lbs": round((cc["a"] or 0.0) if cc else 0.0, 1)},
                {"label": "Water", "lbs": round((cc["w"] or 0.0) if cc else 0.0, 1)},
                {"label": "Land", "lbs": round((cc["l"] or 0.0) if cc else 0.0, 1)},
                {"label": "Underground", "lbs": round((cc["u"] or 0.0) if cc else 0.0, 1)},
            ]
            tri["facilities"] = [
                {"name": r["facility_name"], "lbs": round(r["t"] or 0.0, 1)}
                for r in conn.execute(
                    "SELECT f.facility_name, SUM(r.total_lbs) t "
                    "  FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id "
                    " WHERE f.county_fips = ? AND r.year = ? AND UPPER(r.chemical) = UPPER(?) "
                    " GROUP BY r.facility_id ORDER BY t DESC LIMIT 6",
                    (fips, tri_latest, name))]

    # --- water side (monitoring detections) ------------------------------- #
    # When the popup is opened from a water monitoring site, surface how often
    # this compound was found there (and county), for site/county context.
    water = None
    if site:
        rows = conn.execute(
            "SELECT result_value, unit, detected, exceeds_mcl, exceeds_benchmark "
            "  FROM water_quality_results "
            " WHERE site_id = ? AND UPPER(compound) = UPPER(?)",
            (site, name)).fetchall()
        if rows:
            # Highest detection normalised to µg/L — raw result values arrive in
            # mixed units (ng/L, µg/L, …), so a bare MAX(result_value) is
            # meaningless and can pair a value with another row's unit. Convert
            # each detection to µg/L and take the max, so it's comparable to the
            # limits shown beside it.
            max_ugl = None
            for r in rows:
                if r["detected"] and r["result_value"] is not None:
                    ugl = to_ugl(r["result_value"], r["unit"])
                    if ugl is not None and (max_ugl is None or ugl > max_ugl):
                        max_ugl = ugl
            srow = conn.execute(
                "SELECT site_name, county FROM water_quality_sites WHERE site_id = ?",
                (site,)).fetchone()
            water = {
                "scope": "site",
                "site_name": srow["site_name"] if srow else site,
                "county": srow["county"] if srow else None,
                "samples": len(rows),
                "detections": sum(1 for r in rows if r["detected"]),
                # Two SEPARATE standards, reported independently and never merged.
                "mcl_exceedances": sum(1 for r in rows if r["exceeds_mcl"]),
                "benchmark_exceedances": sum(1 for r in rows if r["exceeds_benchmark"]),
                "max_value": round(max_ugl, 4) if max_ugl is not None else None,
                "unit": "µg/L" if max_ugl is not None else None,
                "mcl": mcl_for(name),
                "benchmark": benchmark_for(name),
                "benchmark_source": AQUATIC_BENCHMARK_SOURCE,
            }
    conn.close()

    profile = tri_reference.chemical_profile(name, cas, carcinogen)
    # The curated fallback blurb is TRI-flavored ("tracked by the EPA TRI"); only
    # keep it for chemicals that really are TRI chemicals. For everything else the
    # PubChem description (or the honest no-info note) carries the explanation.
    if not profile.get("sourced") and not is_tri:
        profile = {"what": None, "uses": None, "health": None,
                   "carcinogen": None, "pathways": None, "sourced": False}

    # Fall back to the CAS PubChem resolved when the TRI data didn't carry one.
    if not cas and chem and chem["cas"]:
        cas = chem["cas"]

    # --- PFAS reference (code-side; app/pfas_chem.py) --------------------- #
    # PFAS are labelled by abbreviation (PFOS, GenX, …) that the PubChem cache
    # doesn't hold. Resolve the abbreviation to a full identity + drinking-water
    # limits so the shared popup can explain it — no DB republish required.
    display_name = name.title()
    regulatory = None
    pref = pfas_chem.lookup(name)
    if pref:
        pfas = True
        display_name = pref["display"]
        cas = cas or pref.get("cas")
        regulatory = pref.get("regulatory")
        if not pubchem:
            cid = pref.get("cid")
            pubchem = {
                "cid": cid,
                "description": pref.get("description"),
                "description_source": "EPA / EGLE",
                "molecular_formula": pref.get("formula"),
                "molecular_weight": None,
                "iupac_name": pref.get("name"),
                "synonyms": [],
                # None when no CID — the frontend then omits the PubChem link but
                # still shows the name, CAS, description and limits (graceful).
                "url": f"https://pubchem.ncbi.nlm.nih.gov/compound/{cid}" if cid else None,
            }

    return jsonify({
        "found": True,
        "name": display_name,
        "cas": cas,
        "carcinogen": carcinogen,
        "pfas": pfas,
        "is_pesticide": is_pesticide,
        "pesticide": pest,
        "is_tri": is_tri,
        "tri": tri,
        "water": water,
        "pubchem": pubchem,
        "regulatory": regulatory,
        "profile": profile,
    })


# ========================================================================
# Cross-layer chemical search  (join on pubchem_cid ONLY)
# ========================================================================
# A chemical is identified across layers by its PubChem CID — never by name.
# chemical_reference is the single bridge: it maps every pesticide/TRI/water
# chemical name (name_key = UPPER(name)) and every resolvable CAS to a CID, and
# chemical_reference.load_fracfocus_chemicals extends that to FracFocus's
# real-CAS ingredients. A chemical that doesn't resolve to a CID has no
# cross-layer identity and never appears here — there is NO name fallback,
# fuzzy or exact (this is a deliberate standing rule).
#
# AirToxScreen is intentionally excluded: its 17 pollutants carry no CAS, and
# several ("Coke oven emissions", "Arsenic Compounds (Inorganic Including
# Arsine)") are not single substances, so they can't be keyed to a CID honestly.
#
# HARD UNIT RULE: the four layers report four different physical quantities —
# mass released (lbs), concentration in a sample (µg/L, ng/L, …), mass applied
# (lbs), and fraction of a frack fluid (%). They are listed side by side, each
# with its own unit stated, and are NEVER summed, averaged, combined into a
# total, or ranked against one another. There is no composite score.

_CAS_RE = re.compile(r"^\d{2,7}-\d{2}-\d$")
_XCHEM_LOCK = threading.Lock()
_XCHEM_CACHE = {"mtime": None, "index": None}
# Canonical layer order + labels for the UI.
_XCHEM_LAYERS = ["tri", "water", "pesticide", "fracfocus"]


def _looks_like_cas(cas) -> bool:
    return bool(cas) and bool(_CAS_RE.match(str(cas).strip()))


def _pick_display_name(entry) -> str:
    """Canonical display name for a CID, taken from the names the DATA actually
    uses — never from the PubChem synonym pool (which is full of brand names like
    "Aatrex"/"Bravo"). TRI and FracFocus names are already mixed-case EPA/operator
    names; pesticide/water names are ALL-CAPS systematic strings, title-cased for
    display. Priority: TRI, then FracFocus, then pesticide, then water."""
    def pick(names):
        return min((n for n in names if n), key=lambda n: (len(n), n), default=None)

    tri = pick(entry["tri_names"])
    if tri:
        return tri
    frac = pick(entry["frac_names"])
    if frac:
        return frac
    sysname = pick(entry["pest_names"]) or pick(entry["water_names"])
    if sysname:
        return sysname if any(ch.islower() for ch in sysname) else sysname.title()
    return "?"


def _build_xchem_index(conn) -> dict:
    """cid -> {cid, cas, display, layers:set, match:set(lowercased names),
    tri_names, water_names, pest_names, frac_cas}. Everything keyed off the
    chemical_reference CID bridge."""
    ref_by_name: dict[str, sqlite3.Row] = {}
    ref_by_cas: dict[str, sqlite3.Row] = {}
    cid_meta: dict[int, dict] = {}
    for r in conn.execute(
            "SELECT name_key, name, cas, pubchem_cid, synonyms FROM chemical_reference "
            "WHERE pubchem_cid IS NOT NULL"):
        ref_by_name[r["name_key"]] = r
        if r["cas"]:
            ref_by_cas.setdefault(r["cas"].strip(), r)
        m = cid_meta.setdefault(r["pubchem_cid"], {"names": set(), "cas": None})
        if r["name"]:
            m["names"].add(r["name"])
        if r["cas"] and not m["cas"]:
            m["cas"] = r["cas"].strip()
        try:
            for s in (json.loads(r["synonyms"]) if r["synonyms"] else []):
                if s:
                    m["names"].add(s)
        except (TypeError, ValueError):
            pass

    index: dict[int, dict] = {}

    def entry(cid: int) -> dict:
        e = index.get(cid)
        if e is None:
            meta = cid_meta.get(cid, {"names": set(), "cas": None})
            e = index[cid] = {
                "cid": cid, "cas": meta["cas"],
                "names": set(meta["names"]), "layers": set(),
                "tri_names": set(), "water_names": set(),
                "pest_names": set(), "frac_names": set(), "frac_cas": set(),
            }
        return e

    def resolve(name=None, cas=None):
        if name:
            r = ref_by_name.get(name.strip().upper())
            if r:
                return r
        if _looks_like_cas(cas):
            r = ref_by_cas.get(str(cas).strip())
            if r:
                return r
        return None

    for chem, cas in conn.execute(
            "SELECT DISTINCT chemical, cas FROM tri_release WHERE chemical IS NOT NULL"):
        r = resolve(chem, cas)
        if r:
            e = entry(r["pubchem_cid"]); e["layers"].add("tri")
            e["tri_names"].add(chem); e["names"].add(chem)
    # Water membership means DETECTED at least once — the detail view shows
    # detections (a tested-but-never-found compound has nothing to display).
    for (cmp,) in conn.execute(
            "SELECT DISTINCT compound FROM water_quality_results "
            "WHERE compound IS NOT NULL AND detected = 1"):
        r = resolve(cmp, None)
        if r:
            e = entry(r["pubchem_cid"]); e["layers"].add("water")
            e["water_names"].add(cmp); e["names"].add(cmp)
    # Pesticide membership means a positive estimated application.
    for (cmp,) in conn.execute(
            "SELECT DISTINCT compound FROM pesticide_use "
            "WHERE compound IS NOT NULL AND epest_high_kg > 0"):
        r = resolve(cmp, None)
        if r:
            e = entry(r["pubchem_cid"]); e["layers"].add("pesticide")
            e["pest_names"].add(cmp); e["names"].add(cmp)
    # FracFocus membership excludes trade-secret-masked rows (never resolved).
    for name, cas in conn.execute(
            "SELECT DISTINCT ingredient_name, cas_number FROM fracfocus_ingredients "
            "WHERE ingredient_name IS NOT NULL AND cas_number IS NOT NULL AND is_masked = 0"):
        if not _looks_like_cas(cas):     # trade-secret-masked / placeholder — skip
            continue
        r = resolve(name, cas)
        if r:
            e = entry(r["pubchem_cid"]); e["layers"].add("fracfocus")
            e["frac_cas"].add(cas.strip()); e["frac_names"].add(name)
            e["names"].add(name)

    for e in index.values():
        e["display"] = _pick_display_name(e)
        e["match"] = {n.lower() for n in e["names"]}
        if e["cas"]:
            e["match"].add(e["cas"])
    return index


def _get_xchem(conn) -> dict:
    """Process-lifetime cache of the CID index, rebuilt when the DB file changes
    (a data refresh swaps it), mirroring how the rest of the app derives metadata
    on demand."""
    try:
        mtime = DB_PATH.stat().st_mtime
    except OSError:
        mtime = None
    with _XCHEM_LOCK:
        if _XCHEM_CACHE["index"] is not None and _XCHEM_CACHE["mtime"] == mtime:
            return _XCHEM_CACHE["index"]
        idx = _build_xchem_index(conn)
        _XCHEM_CACHE["mtime"] = mtime
        _XCHEM_CACHE["index"] = idx
        return idx


def _xchem_layers_sorted(layers) -> list:
    return [l for l in _XCHEM_LAYERS if l in layers]


@app.route("/api/chemical-search")
def api_chemical_search():
    """Suggest chemicals for the cross-layer search. With ?q=, substring-matches
    the query against every name/synonym/CAS a CID is known by (so "benzene"
    finds it regardless of how each layer spells it). With no q, returns the
    chemicals that actually span layers. Either way, results are ordered by how
    many layers they appear in (most first) so the cross-layer ones lead."""
    q = (request.args.get("q") or "").strip().lower()
    conn = db()
    idx = _get_xchem(conn)
    conn.close()
    if q:
        hits = [e for e in idx.values() if any(q in n for n in e["match"])]
    else:
        hits = [e for e in idx.values() if len(e["layers"]) >= 2]
    hits.sort(key=lambda e: (-len(e["layers"]), e["display"].lower()))
    out = [{
        "cid": e["cid"], "name": e["display"], "cas": e["cas"],
        "layers": _xchem_layers_sorted(e["layers"]),
        "layer_count": len(e["layers"]),
    } for e in hits[:40]]
    return jsonify({"q": q, "count": len(hits), "results": out})


@app.route("/api/chemical-crosslayer")
def api_chemical_crosslayer():
    """Everywhere one chemical (by PubChem CID) appears across the four joinable
    layers. Each layer is reported with its OWN unit; the four are never combined
    or ranked against each other (they are four different physical quantities)."""
    cid = request.args.get("cid", type=int)
    conn = db()
    idx = _get_xchem(conn)
    e = idx.get(cid) if cid else None
    if not e:
        conn.close()
        return jsonify({"found": False, "cid": cid})

    def _in(names):
        return ",".join("?" for _ in names)

    # --- PubChem header (description, formula, link) --------------------------
    ref = conn.execute(
        "SELECT name, cas, pubchem_cid, description, description_source, "
        "       molecular_formula, molecular_weight FROM chemical_reference "
        "WHERE pubchem_cid = ? ORDER BY (description IS NULL), LENGTH(name) LIMIT 1",
        (cid,)).fetchone()
    pubchem = None
    if ref:
        pubchem = {
            "cid": cid,
            "description": ref["description"],
            "description_source": ref["description_source"],
            "molecular_formula": ref["molecular_formula"],
            "molecular_weight": ref["molecular_weight"],
            "url": f"https://pubchem.ncbi.nlm.nih.gov/compound/{cid}",
        }

    # --- TRI: facilities, pounds released, most recent year ------------------
    tri = None
    if e["tri_names"]:
        names = sorted(e["tri_names"])
        rows = conn.execute(
            f"""SELECT f.facility_id, f.facility_name, f.county, f.county_fips,
                       f.latitude, f.longitude, r.year, SUM(r.total_lbs) lbs
                  FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id
                 WHERE r.chemical IN ({_in(names)})
                 GROUP BY f.facility_id, r.year""", names).fetchall()
        latest = {}   # facility_id -> best (year, lbs, meta)
        for r in rows:
            fid = r["facility_id"]
            cur = latest.get(fid)
            if cur is None or (r["year"] or 0) > cur["year"]:
                latest[fid] = {
                    "facility_id": fid, "name": r["facility_name"],
                    "county": r["county"], "county_fips": r["county_fips"],
                    "lat": r["latitude"], "lng": r["longitude"],
                    "year": r["year"] or 0, "lbs": round(r["lbs"] or 0.0, 1),
                }
        facs = sorted(latest.values(), key=lambda x: x["lbs"], reverse=True)
        if facs:
            tri = {
                "unit": "pounds released (to air, water, land or underground)",
                "unit_short": "lbs",
                "latest_year": max(f["year"] for f in facs) or None,
                "facility_count": len(facs),
                "facilities": facs,
            }

    # --- Water quality: sites, detections, result value + its OWN unit -------
    water = None
    if e["water_names"]:
        names = sorted(e["water_names"])
        rows = conn.execute(
            f"""SELECT s.site_id, s.site_name, s.county, s.latitude, s.longitude,
                       COUNT(*) samples,
                       SUM(CASE WHEN r.detected = 1 THEN 1 ELSE 0 END) detections
                  FROM water_quality_results r
                  JOIN water_quality_sites s ON s.site_id = r.site_id
                 WHERE r.compound IN ({_in(names)})
                 GROUP BY s.site_id
                HAVING detections > 0""", names).fetchall()
        sites = []
        for r in rows:
            # Highest detected value AT THIS SITE, carrying its own reported unit
            # (value and unit always come from the same row — never mismatched;
            # units are not converted or compared across sites).
            top = conn.execute(
                f"""SELECT result_value, unit FROM water_quality_results
                     WHERE site_id = ? AND compound IN ({_in(names)})
                       AND detected = 1 AND result_value IS NOT NULL
                     ORDER BY result_value DESC LIMIT 1""",
                [r["site_id"], *names]).fetchone()
            sites.append({
                "site_id": r["site_id"], "name": r["site_name"],
                "county": r["county"], "lat": r["latitude"], "lng": r["longitude"],
                "samples": r["samples"], "detections": r["detections"],
                "value": round(top["result_value"], 4) if top and top["result_value"] is not None else None,
                "unit": (top["unit"] or "").strip() if top else None,
            })
        sites.sort(key=lambda x: (x["detections"] or 0), reverse=True)
        if sites:
            water = {
                "unit": "concentration in a sample (reported units vary by site)",
                "site_count": len(sites),
                "sites": sites,
            }

    # --- Pesticide use: counties, kg applied (served as lbs), latest year ----
    pesticide = None
    if e["pest_names"]:
        names = sorted(e["pest_names"])
        yr = conn.execute(
            f"SELECT MAX(year) y FROM pesticide_use WHERE compound IN ({_in(names)})",
            names).fetchone()
        latest_year = yr["y"] if yr else None
        counties = []
        if latest_year is not None:
            rows = conn.execute(
                f"""SELECT pu.county_fips, c.name, SUM(pu.epest_high_kg) kg
                      FROM pesticide_use pu JOIN counties c ON c.fips = pu.county_fips
                     WHERE pu.compound IN ({_in(names)}) AND pu.year = ?
                     GROUP BY pu.county_fips
                    HAVING kg > 0
                     ORDER BY kg DESC""", [*names, latest_year]).fetchall()
            counties = [{
                "county_fips": r["county_fips"], "name": r["name"],
                "lbs": round((r["kg"] or 0.0) * KG_TO_LB, 1),
            } for r in rows]
        if counties:
            pesticide = {
                "unit": "pounds applied to farmland (estimated)",
                "unit_short": "lbs",
                "latest_year": latest_year,
                "county_count": len(counties),
                "counties": counties,
            }

    # --- FracFocus: wells, percent of frack job (CAS-bridged only) -----------
    fracfocus = None
    if e["frac_cas"]:
        caslist = sorted(e["frac_cas"])
        rows = conn.execute(
            f"""SELECT d.api_number, d.well_name, d.operator_name, d.county_name,
                       d.latitude, d.longitude, MAX(i.percent_hf_job) pct
                  FROM fracfocus_ingredients i
                  JOIN fracfocus_disclosures d ON d.disclosure_key = i.disclosure_key
                 WHERE i.cas_number IN ({_in(caslist)}) AND i.is_masked = 0
                 GROUP BY i.disclosure_key""", caslist).fetchall()
        wells = [{
            "api_num": r["api_number"],
            "name": r["well_name"] or r["operator_name"] or "Frac disclosure",
            "operator": r["operator_name"], "county": r["county_name"],
            "lat": r["latitude"], "lng": r["longitude"],
            "percent": round(r["pct"], 4) if r["pct"] is not None else None,
        } for r in rows]
        wells.sort(key=lambda x: (x["percent"] or 0), reverse=True)
        if wells:
            fracfocus = {
                "unit": "percent of the hydraulic-fracturing fluid (by mass)",
                "unit_short": "% of frack job",
                "well_count": len(wells),
                "wells": wells,
            }

    conn.close()
    # Source of truth for this chemical: the layers whose block actually has
    # data, so the returned layer list can never claim a layer the UI shows empty.
    blocks = {"tri": tri, "water": water, "pesticide": pesticide, "fracfocus": fracfocus}
    present = [l for l in _XCHEM_LAYERS if blocks[l] is not None]
    return jsonify({
        "found": True,
        "cid": cid,
        "name": e["display"],
        "cas": e["cas"],
        "pubchem": pubchem,
        "layers": present,
        "layer_count": len(present),
        "tri": tri,
        "water": water,
        "pesticide": pesticide,
        "fracfocus": fracfocus,
        # Air toxics is deliberately not searchable here (see note below) — the
        # frontend surfaces this so the omission is explicit, never silent.
        "air_excluded": True,
    })


@app.route("/api/tri/trend")
def api_tri_trend():
    """Year-over-year TRI releases — statewide (no fips) or one county — broken
    down by pathway and by top individual chemicals. Mirrors /api/trend's shape
    so the frontend trend panel can render it the same way."""
    fips = (request.args.get("fips") or "").strip()
    conn = db()
    where, params, scope = "", [], "Statewide"
    if fips:
        row = conn.execute("SELECT name FROM counties WHERE fips = ?", (fips,)).fetchone()
        if row:
            where = "AND f.county_fips = ?"
            params = [fips]
            scope = f"{row['name']} County"

    years = [r[0] for r in conn.execute(
        f"""SELECT DISTINCT r.year FROM tri_release r
              JOIN tri_facility f ON f.facility_id = r.facility_id
             WHERE 1=1 {where} ORDER BY r.year""", params)]
    yi = {y: i for i, y in enumerate(years)}
    n = len(years)

    total = [0.0] * n
    path_series = {k: [0.0] * n for k, _, _ in _TRI_PATHWAYS}
    for r in conn.execute(
        f"""SELECT r.year y, SUM(r.total_lbs) t, SUM(r.air_lbs) a,
                   SUM(r.water_lbs) w, SUM(r.land_lbs) l, SUM(r.underground_lbs) u
              FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id
             WHERE 1=1 {where} GROUP BY r.year""", params):
        i = yi[r["y"]]
        total[i] = round(r["t"] or 0.0, 1)
        path_series["air"][i] = round(r["a"] or 0.0, 1)
        path_series["water"][i] = round(r["w"] or 0.0, 1)
        path_series["land"][i] = round(r["l"] or 0.0, 1)
        path_series["underground"][i] = round(r["u"] or 0.0, 1)
    categories = [{"key": k, "label": lbl, "values": path_series[k]}
                  for k, _, lbl in _TRI_PATHWAYS]

    top = conn.execute(
        f"""SELECT r.chemical c, SUM(r.total_lbs) t
              FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id
             WHERE 1=1 {where} GROUP BY r.chemical
             ORDER BY t DESC NULLS LAST LIMIT ?""", [*params, _TRI_TREND_TOP_N]).fetchall()
    top_names = [r["c"] for r in top]
    compounds = []
    if top_names:
        comp_series = {name: [0.0] * n for name in top_names}
        placeholders = ",".join("?" * len(top_names))
        for r in conn.execute(
            f"""SELECT r.year y, r.chemical c, SUM(r.total_lbs) t
                  FROM tri_release r JOIN tri_facility f ON f.facility_id = r.facility_id
                 WHERE r.chemical IN ({placeholders}) {where}
                 GROUP BY r.year, r.chemical""", [*top_names, *params]):
            comp_series[r["c"]][yi[r["y"]]] += round(r["t"] or 0.0, 1)
        compounds = [{"name": (name or "").title(), "values": comp_series[name]}
                     for name in top_names]
        others = [max(0.0, total[i] - sum(comp_series[nm][i] for nm in top_names))
                  for i in range(n)]
        if any(v > 0 for v in others):
            compounds.append({"name": "All others",
                              "values": [round(v, 1) for v in others]})
    conn.close()
    return jsonify({
        "scope": scope, "fips": fips or None, "years": years,
        "total": total, "categories": categories, "compounds": compounds,
    })


# ---------- Industrial contamination overlay ----------

def _contam_row(r) -> dict:
    """Parse a contamination_sites row into a JSON-friendly dict with the
    marker glyph/color the frontend needs."""
    glyph, cat_label = contamination_data.CATEGORY_META.get(
        r["category"], contamination_data.CATEGORY_META["other"])
    color, status_label = contamination_data.STATUS_COLORS.get(
        r["status_class"], contamination_data.STATUS_COLORS["unknown"])

    def _json(v):
        try:
            return json.loads(v) if v else []
        except (TypeError, ValueError):
            return []

    epa_url = (EPA_SITE_PROFILE.format(epa_id=r["epa_id"])
               if r["epa_id"] else None)
    return {
        "site_key": r["site_key"], "company": r["company"],
        "site_name": r["site_name"], "lat": r["latitude"], "lng": r["longitude"],
        "county": r["county"], "county_fips": r["county_fips"], "city": r["city"],
        "epa_id": r["epa_id"], "status": r["status"],
        "status_class": r["status_class"], "status_label": status_label,
        "status_color": color, "years_active": r["years_active"],
        "contaminants": _json(r["contaminants"]),
        "description": r["description"],
        "impact_area_miles": r["impact_area_miles"],
        "affected_waterways": _json(r["affected_waterways"]),
        "affected_counties": _json(r["affected_counties"]),
        "npl_listed": bool(r["npl_listed"]), "npl_date": r["npl_date"],
        "hrs_score": r["hrs_score"], "category": r["category"],
        "category_label": cat_label, "glyph": glyph, "source": r["source"],
        "epa_profile_url": epa_url,
        "desc_source": (r["desc_source"] if "desc_source" in r.keys() else "narrative"),
        "narrative": (r["narrative"] if "narrative" in r.keys() else None),
        "narrative_source": (r["narrative_source"] if "narrative_source" in r.keys() else None),
        "narrative_refs": _json(r["narrative_refs"]) if "narrative_refs" in r.keys() else [],
    }


@app.route("/api/contamination/sites")
def api_contamination_sites():
    """All contamination sites, optionally filtered by ?category= or ?status=."""
    category = request.args.get("category")
    status = request.args.get("status")   # status_class: npl|proposed|deleted|state
    q = "SELECT * FROM contamination_sites WHERE 1=1"
    params: list = []
    if category and category != "all":
        q += " AND category = ?"
        params.append(category)
    if status and status != "all":
        q += " AND status_class = ?"
        params.append(status)
    q += " ORDER BY hrs_score DESC NULLS LAST, site_name"
    conn = db()
    rows = conn.execute(q, params).fetchall()
    echo = _echo_enrichment(conn, "matched_sems_ids")
    conn.close()
    sites = [_contam_row(r) for r in rows]
    for s in sites:                       # only where an ID join exists (epa_id)
        s["echo"] = echo.get(s["epa_id"])
    return jsonify({
        "count": len(sites),
        "categories": [{"key": k, "glyph": v[0], "label": v[1]}
                       for k, v in contamination_data.CATEGORY_META.items()],
        "statuses": [{"key": k, "color": v[0], "label": v[1]}
                     for k, v in contamination_data.STATUS_COLORS.items()],
        "sites": sites,
    })


@app.route("/api/spraying/programs")
def api_spraying_programs():
    """Curated directory of Michigan's organized pest-control spraying programs
    (spongy moth, mosquito abatement, state arbovirus response). A directory of
    who-runs-what with links to official schedules — not a live spray-date feed.
    Static reference data; no DB access."""
    return jsonify(spraying_programs.programs_payload())


# Generic words that must NOT drive a cross-link match — they collide across
# unrelated facilities ("power plant", "energy company", county/utility words).
_COAL_LINK_STOP = {
    "power", "plant", "station", "generating", "generation", "energy", "electric",
    "company", "the", "and", "facility", "steam", "complex", "development",
    "acquisition", "solutions", "board", "light", "water", "municipal", "city",
    "county", "michigan", "coal", "ash", "former", "site", "unit", "pond",
    "impoundment", "landfill", "legacy", "dte", "consumers",
}


def _link_tokens(name: str) -> set:
    """Distinctive lowercase tokens (len>=4, not a generic word) from a name."""
    cleaned = "".join(c if c.isalnum() else " " for c in (name or "").lower())
    return {t for t in cleaned.split() if len(t) >= 4 and t not in _COAL_LINK_STOP}


def _coal_ash_crosslinks(conn, site: dict) -> dict:
    """Precision-first cross-links from a coal-ash site to the app's TRI, landfill,
    and contamination layers — linking a site to ITS OWN appearance in another
    layer, not to unrelated neighbours. Coordinates alone won't do (dense
    industrial waterfronts) and a name token alone won't either (city-named plants
    like Monroe/River Rouge would match every facility in town). So:

      * If the plant has a DISTINCTIVE name token (Campbell, Karn, Channel, Sims…),
        require that token in common AND proximity <= 1.5 mi (covers the plant's
        own ash landfill/impoundment listed separately).
      * If the plant is named only after its city/county (Monroe, River Rouge,
        St. Clair), there is no distinctive token, so require same-site proximity
        (<= 0.5 mi) — i.e. the co-located facility, not a cross-town namesake.
    """
    out = {"tri": [], "landfill": [], "contamination": []}
    lat, lon = site.get("lat"), site.get("lon")
    if lat is None or lon is None:
        return out
    geo = _link_tokens(site.get("city", "")) | _link_tokens(site.get("county", ""))
    distinctive = _link_tokens(site.get("name", "")) - geo
    if distinctive:
        match_toks, MAX_MI, limit = distinctive, 1.5, 4
    else:
        # City-named plant: no distinctive token, so only the single nearest
        # co-located facility counts (avoid pulling in adjacent-waterfront namesakes).
        match_toks, MAX_MI, limit = _link_tokens(site.get("name", "")), 0.5, 1
    if not match_toks:
        return out

    def scan(sql, id_col, name_col, layer):
        hits = []
        for r in conn.execute(sql):
            rla, rlo = r["latitude"], r["longitude"]
            if rla is None or rlo is None:
                continue
            if not (_link_tokens(r[name_col]) & match_toks):
                continue
            d = haversine_mi(lat, lon, rla, rlo)
            if d <= MAX_MI:
                hits.append({"id": r[id_col], "name": r[name_col],
                             "distance_mi": round(d, 1)})
        hits.sort(key=lambda x: x["distance_mi"])
        out[layer] = hits[:limit]

    scan("SELECT facility_id, facility_name, latitude, longitude FROM tri_facility",
         "facility_id", "facility_name", "tri")
    scan("SELECT site_key, name, latitude, longitude FROM landfill_sites",
         "site_key", "name", "landfill")
    scan("SELECT site_key, site_name, latitude, longitude FROM contamination_sites",
         "site_key", "site_name", "contamination")
    return out


@app.route("/api/coal-ash/sites")
def api_coal_ash_sites():
    """Curated directory of Michigan's coal combustion residuals (coal ash) sites.
    The federal CCR rule is self-implementing — each utility posts its own
    monitoring data on its own site — so this is a directory that links to those
    official pages, enriched with precision-first cross-links to the app's TRI,
    landfill and contamination layers. See app/coal_ash_data.py for the sources."""
    payload = coal_ash_data.sites_payload()
    conn = db()
    for s in payload["sites"]:
        s["crosslinks"] = _coal_ash_crosslinks(conn, s)
    return jsonify(payload)


# ---------------- Drinking water systems (EPA service areas + SDWIS) ----------------
# EPA service area polygons for active community water systems, plus a point for
# the few systems that have a trustworthy coordinate and no polygon. See
# app/water_systems.py. Both routes answer "unavailable" on a database that
# predates the SDWIS or service-area ingests. The layer payload is ~2.5 MB of
# geometry, so it is serialized and gzipped once per database file, not per request.
_CWS_CACHE = {"mtime": None, "payload": None}
_CWS_LOCK = threading.Lock()


def _cws_payload() -> dict:
    try:
        mtime = Path(DB_PATH).stat().st_mtime
    except OSError:
        mtime = None
    with _CWS_LOCK:
        if _CWS_CACHE["payload"] is not None and _CWS_CACHE["mtime"] == mtime:
            return _CWS_CACHE["payload"]
        conn = db()
        try:
            if not (water_systems.available(conn) and water_systems.has_boundaries(conn)):
                payload = {"available": False, "areas": [], "points": [], "coverage": None}
            else:
                payload = water_systems.layer(conn)
                row = conn.execute(
                    "SELECT last_success, notes FROM data_sources WHERE source_id='epa_sdwis'"
                ).fetchone()
                payload["as_of"] = row[0] if row else None
                m = re.search(r"submission quarter (\d{4}Q\d)", (row[1] if row else "") or "")
                payload["submission_quarter"] = m.group(1) if m else None
        finally:
            conn.close()
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        payload = (raw, gzip.compress(raw, 6))
        _CWS_CACHE["mtime"] = mtime
        _CWS_CACHE["payload"] = payload
        return payload


@app.route("/api/water-systems/sites")
def api_water_systems_sites():
    """Service area polygons and location-only points for active community water
    systems, plus the coverage counts that say what is NOT on the map and why."""
    raw, zipped = _cws_payload()
    if "gzip" in request.headers.get("Accept-Encoding", "").lower():
        resp = app.response_class(zipped, mimetype="application/json")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
        return resp
    return app.response_class(raw, mimetype="application/json")


@app.route("/api/water-systems/system/<pwsid>")
def api_water_system(pwsid: str):
    """Popup detail for one system: who it serves, its source, how EPA made its
    boundary, and its violations split into health-based and paperwork."""
    if not re.fullmatch(r"[A-Za-z0-9]{9}", pwsid):
        abort(404, "bad PWSID")
    conn = db()
    try:
        if not water_systems.available(conn):
            return jsonify({"found": False, "available": False}), 404
        d = water_systems.detail(conn, pwsid.upper())
    finally:
        conn.close()
    if d is None:
        return jsonify({"found": False}), 404
    d["found"] = True
    return jsonify(d)


@app.route("/api/contamination/county/<fips>")
def api_contamination_county(fips: str):
    conn = db()
    rows = conn.execute(
        "SELECT * FROM contamination_sites WHERE county_fips = ? "
        "ORDER BY hrs_score DESC NULLS LAST, site_name", (fips,)).fetchall()
    conn.close()
    return jsonify({"fips": fips, "count": len(rows),
                    "sites": [_contam_row(r) for r in rows]})


@app.route("/api/contamination/density")
def api_contamination_density():
    """Per-county site counts for the density choropleth."""
    conn = db()
    rows = conn.execute("""
        SELECT c.fips, c.name,
               COUNT(cs.id) AS total,
               SUM(CASE WHEN cs.status_class='npl' THEN 1 ELSE 0 END) AS npl,
               SUM(CASE WHEN cs.contaminants LIKE '%PFAS%' THEN 1 ELSE 0 END) AS pfas,
               MAX(cs.hrs_score) AS max_hrs
          FROM counties c
     LEFT JOIN contamination_sites cs ON cs.county_fips = c.fips
      GROUP BY c.fips, c.name
      ORDER BY c.name
    """).fetchall()
    conn.close()
    out = [{"fips": r["fips"], "name": r["name"], "value": r["total"],
            "total": r["total"], "npl": r["npl"] or 0, "pfas": r["pfas"] or 0,
            "max_hrs": r["max_hrs"]} for r in rows]
    counts = [r["value"] for r in out if r["value"]]
    return jsonify({
        "counties": out,
        "stats": {"max": max(counts) if counts else 0,
                  "counties_with_sites": len(counts),
                  "total_sites": sum(counts)},
    })


# ---------- Landfills & waste facilities overlay ----------

def _landfill_row(r) -> dict:
    """Parse a landfill_sites row into a JSON-friendly dict with marker
    glyph/color, monitoring context, and TRI/contamination cross-links."""
    def _json(v):
        try:
            return json.loads(v) if v else []
        except (TypeError, ValueError):
            return []
    row = {
        "site_key": r["site_key"], "program": r["program"],
        "name": r["name"], "operator": r["operator"],
        "category": r["category"], "type_label": r["type_label"],
        "facility_types": _json(r["facility_types"]),
        "status_class": r["status_class"], "status_label": r["status_label"],
        "license_id": r["license_id"],
        "alt_id": r["alt_id"], "alt_id_label": r["alt_id_label"],
        "address": r["address"],
        "city": r["city"], "zip": r["zip"], "county": r["county"],
        "county_fips": r["county_fips"], "lat": r["latitude"], "lng": r["longitude"],
        "egle_url": r["egle_url"],
        "federal_regulated": bool(r["federal_regulated"]),
        "commercial": bool(r["commercial"]),
        "tri_facility_id": r["tri_facility_id"],
        "tri_total_lbs": r["tri_total_lbs"], "tri_year": r["tri_year"],
        "contam_site_key": r["contam_site_key"],
        "contam_status": r["contam_status"],
    }
    return landfill_data.augment_row(row)


@app.route("/api/landfill/sites")
def api_landfill_sites():
    """All Michigan landfills & disposal-capable hazardous-waste facilities,
    optionally filtered by ?category=. Includes the type/status legend."""
    category = request.args.get("category")
    q = "SELECT * FROM landfill_sites WHERE 1=1"
    params: list = []
    if category and category != "all":
        q += " AND category = ?"
        params.append(category)
    q += " ORDER BY (category='hazardous') DESC, name"
    conn = db()
    rows = conn.execute(q, params).fetchall()
    echo = _echo_enrichment(conn, "matched_rcra_ids")
    conn.close()
    sites = [_landfill_row(r) for r in rows]
    for s in sites:                       # Part 111 TSDFs only — Part 115 has no join
        s["echo"] = echo.get(s["license_id"]) if s.get("program") == "part111" else None
    return jsonify({
        "count": len(sites),
        "legend": landfill_data.legend_payload(),
        "sites": sites,
    })


@app.route("/api/landfill/county/<fips>")
def api_landfill_county(fips: str):
    conn = db()
    rows = conn.execute(
        "SELECT * FROM landfill_sites WHERE county_fips = ? "
        "ORDER BY (category='hazardous') DESC, name", (fips,)).fetchall()
    conn.close()
    return jsonify({"fips": fips, "count": len(rows),
                    "sites": [_landfill_row(r) for r in rows]})


@app.route("/api/landfill/density")
def api_landfill_density():
    """Per-county landfill counts for the density choropleth."""
    conn = db()
    rows = conn.execute("""
        SELECT c.fips, c.name,
               COUNT(l.id) AS total,
               SUM(CASE WHEN l.category='hazardous' THEN 1 ELSE 0 END) AS hazardous,
               SUM(CASE WHEN l.category='msw' THEN 1 ELSE 0 END) AS msw
          FROM counties c
     LEFT JOIN landfill_sites l ON l.county_fips = c.fips
      GROUP BY c.fips, c.name
      ORDER BY c.name
    """).fetchall()
    conn.close()
    out = [{"fips": r["fips"], "name": r["name"], "value": r["total"],
            "total": r["total"], "hazardous": r["hazardous"] or 0,
            "msw": r["msw"] or 0} for r in rows]
    counts = [r["value"] for r in out if r["value"]]
    return jsonify({
        "counties": out,
        "stats": {"max": max(counts) if counts else 0,
                  "counties_with_sites": len(counts),
                  "total_sites": sum(counts)},
    })


# ---------- EPA ECHO enforcement & compliance overlay ----------
#
# Enforcement/compliance snapshots from echo_facilities (app.data_loader.load_echo).
# 81,934 MI facilities, so the map layer NEVER plots them all by default — the
# frontend requests a filtered slice (SNC/HPV-flagged, or rollup status
# 'Violation Identified'); only the opt-in "all" sub-toggle pulls the full set.
# FAC_COMPLIANCE_STATUS strings are served EXACTLY as EPA stores them; the colors
# below are categorical (for marker distinction) and are NOT a severity scale.

# Categorical marker colors keyed to the verbatim FAC_COMPLIANCE_STATUS string.
ECHO_STATUS_COLORS = {
    "Significant Violation":   "#b91c1c",
    "Violation Identified":    "#d97706",
    "Violation":               "#ea580c",
    "No Violation Identified":  "#2f6f3e",
    "Inactive":                "#6b7280",
    "Unknown":                 "#7c3aed",
}
ECHO_STATUS_NULL_COLOR = "#9ca3af"   # FAC_COMPLIANCE_STATUS is NULL / not reported

# Columns pulled for every compliance payload (popup + popup-enrichment sections).
_ECHO_COLS = (
    "registry_id, facility_name, compliance_status, caa_compliance_status, "
    "cwa_compliance_status, rcra_compliance_status, sdwa_compliance_status, "
    "snc_flag, caa_hpv_flag, programs_with_snc, qtrs_with_nc, inspection_count, "
    "date_last_inspection, penalty_count, total_penalties, total_penalties_usd, "
    "formal_action_count, "
    "caa_formal_action_count, cwa_formal_action_count, rcra_formal_action_count, "
    "sdwa_formal_action_count"
)


def _echo_status_color(status):
    return ECHO_STATUS_NULL_COLOR if not status else \
        ECHO_STATUS_COLORS.get(status, ECHO_STATUS_NULL_COLOR)


def _echo_shared_penalties(conn) -> dict:
    """Map each non-zero total_penalties_usd value -> the number of MI facilities
    carrying that EXACT value. FAC_TOTAL_PENALTIES is recorded against every
    facility named in an enforcement action, so a single multi-facility settlement
    (e.g. a national corporate case) stamps the same dollar amount onto many
    distinct FRS records. When a value appears on >1 facility we flag it so the UI
    can warn that the figure is NOT a penalty against that one site alone. Detection
    is purely by shared value — no facility- or company-specific rule."""
    out: dict = {}
    for row in conn.execute(
        "SELECT total_penalties_usd AS v, COUNT(*) AS n FROM echo_facilities "
        "WHERE total_penalties_usd IS NOT NULL AND total_penalties_usd > 0 "
        "GROUP BY total_penalties_usd HAVING COUNT(*) > 1"):
        out[row["v"]] = row["n"]
    return out


def _echo_compliance_payload(r, shared: dict = None) -> dict:
    """Shape one echo_facilities row into the compliance object used by both the
    ECHO layer popup and the enrichment section on TRI/Superfund/TSDF popups.
    Every value is served exactly as EPA stores it — no recoding or ranking.
    `shared` (from _echo_shared_penalties) lets us flag a total_penalties value
    that is replicated across multiple facilities WITHOUT altering the value."""
    usd = r["total_penalties_usd"] if "total_penalties_usd" in r.keys() else None
    shared_n = shared.get(usd) if (shared and usd) else None
    return {
        "registry_id": r["registry_id"], "name": r["facility_name"],
        "compliance_status": r["compliance_status"],
        "status_color": _echo_status_color(r["compliance_status"]),
        "caa_status": r["caa_compliance_status"],
        "cwa_status": r["cwa_compliance_status"],
        "rcra_status": r["rcra_compliance_status"],
        "sdwa_status": r["sdwa_compliance_status"],
        "snc_flag": r["snc_flag"], "caa_hpv_flag": r["caa_hpv_flag"],
        "programs_with_snc": r["programs_with_snc"],
        "qtrs_with_nc": r["qtrs_with_nc"],
        "inspection_count": r["inspection_count"],
        "date_last_inspection": r["date_last_inspection"],
        "penalty_count": r["penalty_count"],
        "total_penalties": r["total_penalties"],
        # True when this exact penalty total is shared by >1 facility (a single
        # enforcement action covering multiple sites); value itself is unchanged.
        "penalty_multi_facility": bool(shared_n),
        "penalty_facility_count": shared_n,
        "formal_action_count": r["formal_action_count"],
        "caa_formal_action_count": r["caa_formal_action_count"],
        "cwa_formal_action_count": r["cwa_formal_action_count"],
        "rcra_formal_action_count": r["rcra_formal_action_count"],
        "sdwa_formal_action_count": r["sdwa_formal_action_count"],
    }


def _echo_enrichment(conn, matched_col: str) -> dict:
    """Map each of OUR record ids that ECHO matched -> its compliance payload, for
    enriching the existing TRI / Superfund / Part-111 popups. `matched_col` is one
    of matched_tri_ids | matched_sems_ids | matched_rcra_ids. Returns {} when the
    ECHO table is absent so the other layers degrade gracefully (no section)."""
    if not _table_exists(conn.cursor(), "echo_facilities"):
        return {}
    shared = _echo_shared_penalties(conn)
    out: dict = {}
    for r in conn.execute(
        f"SELECT {_ECHO_COLS}, {matched_col} AS _ids FROM echo_facilities "
        f"WHERE {matched_col} IS NOT NULL AND {matched_col} != ''"):
        payload = _echo_compliance_payload(r, shared)
        for our_id in (r["_ids"] or "").split():
            out.setdefault(our_id, payload)
    return out


@app.route("/api/echo/sites")
def api_echo_sites():
    """ECHO markers for the map layer. ?filter selects the slice so we never ship
    all 81,934 facilities unless explicitly asked:
      * filter=snc       — SNC or HPV flagged (~349); a default sub-layer
      * filter=violation — rollup FAC_COMPLIANCE_STATUS='Violation Identified'
      * filter=all       — every facility with coordinates (~82k; opt-in only)
    Markers carry only what the map needs; full popup detail is lazy-loaded per
    facility from /api/echo/facility/<registry_id>."""
    filt = request.args.get("filter", "snc")
    conn = db()
    if not _table_exists(conn.cursor(), "echo_facilities"):
        conn.close()
        return jsonify({"filter": filt, "count": 0, "facilities": [],
                        "statuses": [], "available": False})
    where = "latitude IS NOT NULL AND longitude IS NOT NULL"
    if filt == "snc":
        where += " AND (snc_flag='Y' OR caa_hpv_flag='Y')"
    elif filt == "violation":
        where += " AND compliance_status='Violation Identified'"
    elif filt != "all":
        conn.close()
        return jsonify({"filter": filt, "count": 0, "facilities": [],
                        "error": "unknown filter"}), 400
    rows = conn.execute(
        f"""SELECT registry_id, facility_name, latitude, longitude, county_fips,
                   compliance_status, snc_flag, caa_hpv_flag
              FROM echo_facilities WHERE {where}""").fetchall()
    # Centroid-parked rows (no usable location) — flagged so the UI can label them
    # and keep them out of distance-based features (the "what's here" picker).
    badcoords = _echo_no_location_coords(conn)
    conn.close()
    facs = [{
        "registry_id": r["registry_id"], "name": r["facility_name"],
        "lat": r["latitude"], "lng": r["longitude"],
        "status": r["compliance_status"],
        "color": _echo_status_color(r["compliance_status"]),
        "snc": r["snc_flag"] == "Y", "hpv": r["caa_hpv_flag"] == "Y",
        "no_location": _echo_is_no_location(r, badcoords),
    } for r in rows]
    statuses = [{"label": k, "color": v} for k, v in ECHO_STATUS_COLORS.items()]
    statuses.append({"label": "No status reported", "color": ECHO_STATUS_NULL_COLOR})
    return jsonify({"filter": filt, "count": len(facs), "facilities": facs,
                    "statuses": statuses, "available": True})


def _echo_no_location_coords(conn, min_cluster: int = 25) -> set:
    """Coordinates where many ECHO rows WITHOUT a Michigan county_fips are stacked.
    These are EPA FRS placeholders — facilities 'parked' at a state/area centroid
    (non-physical, mobile, or multi-site registrations: city None/UNKNOWN/VARIOUS
    LOCATIONS/GREAT LAKES, no county), not real locations. Detected by PATTERN
    (no county + a large same-coordinate cluster), never by hardcoding a specific
    coordinate, so any future centroid is caught automatically. Returns a set of
    (round(lat,4), round(lng,4)). The dominant one is the Lower-Peninsula centroid
    with ~8,783 rows; a few smaller agency-address stacks also qualify."""
    rows = conn.execute(
        "SELECT ROUND(latitude,4) la, ROUND(longitude,4) lo "
        "FROM echo_facilities "
        "WHERE latitude IS NOT NULL AND longitude IS NOT NULL "
        "AND (county_fips IS NULL OR county_fips IN ('','0','00000')) "
        "GROUP BY la, lo HAVING COUNT(*) >= ?", (min_cluster,)).fetchall()
    return {(r["la"], r["lo"]) for r in rows}


def _echo_is_no_location(r, badcoords: set) -> bool:
    """True when this ECHO row has no usable location: no Michigan county AND its
    coordinate sits on one of the detected centroid clusters (see above)."""
    if r["county_fips"] not in (None, "", "0", "00000"):
        return False
    la, lo = r["latitude"], r["longitude"]
    if la is None or lo is None:
        return False
    return (round(la, 4), round(lo, 4)) in badcoords


def _echo_crosslinks(conn, r) -> list:
    """Resolve this ECHO facility's already-loaded ID joins to the app's own
    records so the popup can link to them. Only returns records that actually
    joined (exact ID match); `kind` matches the data-lf-focus handler. `lat`/`lng`
    let the UI fly to and open the target record on its own layer."""
    out = []
    for tid in (r["matched_tri_ids"] or "").split():
        row = conn.execute(
            "SELECT facility_name, latitude, longitude FROM tri_facility "
            "WHERE facility_id=?", (tid,)).fetchone()
        if row:
            out.append({"kind": "tri", "layer": "TRI facility", "id": tid,
                        "name": row["facility_name"], "lat": row["latitude"],
                        "lng": row["longitude"]})
    for sid in (r["matched_sems_ids"] or "").split():
        row = conn.execute(
            "SELECT site_name, latitude, longitude FROM contamination_sites "
            "WHERE epa_id=?", (sid,)).fetchone()
        if row:
            out.append({"kind": "contam", "layer": "Superfund / contamination site",
                        "id": sid, "name": row["site_name"], "lat": row["latitude"],
                        "lng": row["longitude"]})
    for rid in (r["matched_rcra_ids"] or "").split():
        row = conn.execute(
            "SELECT name, latitude, longitude FROM landfill_sites "
            "WHERE program='part111' AND license_id=?", (rid,)).fetchone()
        if row:
            out.append({"kind": "landfill", "layer": "Part 111 hazardous-waste facility",
                        "id": rid, "name": row["name"], "lat": row["latitude"],
                        "lng": row["longitude"]})
    return out


@app.route("/api/echo/facility/<registry_id>")
def api_echo_facility(registry_id: str):
    """Full compliance/enforcement detail for one ECHO facility, lazy-loaded when a
    marker popup opens. Includes the EPA Detailed Facility Report link key (the
    FRS Registry ID), the county for navigation, and any already-loaded cross-links
    to our own TRI / Superfund / Part-111 records."""
    conn = db()
    if not _table_exists(conn.cursor(), "echo_facilities"):
        conn.close()
        return jsonify({"found": False}), 404
    r = conn.execute(
        f"SELECT {_ECHO_COLS}, county, county_fips, latitude, longitude, "
        f"matched_tri_ids, matched_sems_ids, matched_rcra_ids "
        f"FROM echo_facilities WHERE registry_id=?",
        (registry_id,)).fetchone()
    if not r:
        conn.close()
        return jsonify({"found": False}), 404
    payload = _echo_compliance_payload(r, _echo_shared_penalties(conn))
    payload["found"] = True
    payload["county"] = r["county"]
    payload["county_fips"] = r["county_fips"]
    payload["no_location"] = _echo_is_no_location(r, _echo_no_location_coords(conn))
    # EPA's Detailed Facility Report, keyed on the FRS Registry ID (verified live).
    payload["dfr_url"] = ("https://echo.epa.gov/detailed-facility-report?fid="
                          + str(r["registry_id"]))
    payload["crosslinks"] = _echo_crosslinks(conn, r)
    conn.close()
    return jsonify(payload)


# ---------- Oil & gas wells (EGLE) + FracFocus disclosures ----------
#
# 92,577 EGLE wells, so the layer never plots them all by default — the frontend
# requests category slices (active / injection / orphan / plugged). WellStatus is
# served VERBATIM; the colors below are categorical (for marker distinction) and
# are NOT a severity ranking. FracFocus (the ~26 wells that carry an HVHF chemical
# disclosure) is a SEPARATE layer keyed to wells by exact api_num = APINumber only.
# There is NO facility-level link to any other overlay.

# Assigns every well exactly one category (null status falls through to 'active').
_OGW_CATEGORY_SQL = (
    "CASE "
    "WHEN (UPPER(COALESCE(well_type,'')) LIKE '%DISP%' "
    "      OR UPPER(COALESCE(well_type,'')) LIKE '%INJ%') THEN 'injection' "
    "WHEN well_status='Orphan' THEN 'orphan' "
    "WHEN COALESCE(well_status,'') LIKE '%Plug%' "
    "     OR well_status='Terminated Permit' THEN 'plugged' "
    "ELSE 'active' END"
)

# Categorical marker colors keyed to the verbatim WellStatus (NOT a severity
# scale). Unlisted statuses use the neutral default.
OGW_STATUS_COLORS = {
    "Producing": "#2f9e44",
    "Active": "#40c057",
    "Shut_In": "#1c7ed6",
    "Temporarily Abandoned": "#f08c00",
    "Permitted Well": "#74c0fc",
    "Well Completed": "#63e6be",
    "Drilling Completed": "#38d9a9",
    "Orphan": "#e03131",
    "Injection Suspended": "#9775fa",
    "Plugging Approved": "#868e96",
    "Plugging Approved - Part 616": "#adb5bd",
    "Plugging Completed": "#495057",
    "Plugging Completed- Part 616": "#343a40",
    "Plugged Back": "#6c757d",
    "Terminated Permit": "#ced4da",
}
OGW_STATUS_DEFAULT_COLOR = "#adb5bd"


def _ogw_color(status):
    return OGW_STATUS_COLORS.get(status, OGW_STATUS_DEFAULT_COLOR)


@app.route("/api/oil-gas/wells")
def api_oil_gas_wells():
    """EGLE oil/gas well markers by category so we never ship all 92,577 at once.
    ?cats=active,injection,orphan (comma list; 'plugged' is opt-in). Markers carry
    only id/lat/lng/status; full popup detail is lazy-loaded per well."""
    conn = db()
    if not _table_exists(conn.cursor(), "oil_gas_wells"):
        conn.close()
        return jsonify({"available": False, "wells": [], "counts": {}, "statuses": []})
    counts = {row["c"]: row["n"] for row in conn.execute(
        f"SELECT {_OGW_CATEGORY_SQL} c, COUNT(*) n FROM oil_gas_wells GROUP BY c")}
    counts["total"] = sum(counts.values())
    valid = {"active", "injection", "orphan", "plugged"}
    cats = [c for c in request.args.get("cats", "active,injection,orphan").split(",")
            if c in valid]
    wells = []
    if cats:
        ph = ",".join("?" * len(cats))
        rows = conn.execute(
            f"""SELECT id, latitude, longitude, well_status, {_OGW_CATEGORY_SQL} AS cat
                  FROM oil_gas_wells
                 WHERE latitude IS NOT NULL AND longitude IS NOT NULL
                   AND {_OGW_CATEGORY_SQL} IN ({ph})""", cats).fetchall()
        wells = [{"id": r["id"], "lat": r["latitude"], "lng": r["longitude"],
                  "status": r["well_status"], "color": _ogw_color(r["well_status"]),
                  "cat": r["cat"]} for r in rows]
    conn.close()
    statuses = [{"label": k, "color": v} for k, v in OGW_STATUS_COLORS.items()]
    return jsonify({"available": True, "counts": counts, "statuses": statuses,
                    "wells": wells})


@app.route("/api/oil-gas/well/<int:well_id>")
def api_oil_gas_well(well_id: int):
    """Full popup detail for one EGLE well (lazy-loaded on marker click)."""
    conn = db()
    if not _table_exists(conn.cursor(), "oil_gas_wells"):
        conn.close()
        return jsonify({"found": False}), 404
    r = conn.execute("SELECT * FROM oil_gas_wells WHERE id=?", (well_id,)).fetchone()
    conn.close()
    if not r:
        return jsonify({"found": False}), 404
    return jsonify({
        "found": True,
        "well_name_full": r["well_name_full"], "well_name": r["well_name"],
        "operator": r["company_name"], "well_type": r["well_type"],
        "well_status": r["well_status"], "status_color": _ogw_color(r["well_status"]),
        "producing_formation": r["producing_formation"],
        "dtd": r["dtd"], "tvd": r["tvd"],
        "permit_date": r["permit_date"], "plugging_date": r["plugging_date"],
        "h2s": r["concentration_h2s"], "api_num": r["api_num"],
        "county_fips": r["county_fips"],
    })


@app.route("/api/oil-gas/fracfocus")
def api_oil_gas_fracfocus():
    """Michigan wells that carry a FracFocus HVHF chemical disclosure, matched to
    EGLE wells by exact api_num = APINumber. Markers only; per-well disclosure +
    ingredient detail is lazy-loaded. Also returns the dataset-wide masked share."""
    conn = db()
    if not _table_exists(conn.cursor(), "fracfocus_disclosures"):
        conn.close()
        return jsonify({"available": False, "wells": [], "count": 0})
    rows = conn.execute("""
        SELECT w.api_num, MIN(w.latitude) lat, MIN(w.longitude) lng,
               MIN(w.well_name_full) name, MIN(w.company_name) operator,
               COUNT(DISTINCT d.disclosure_key) disclosures
          FROM oil_gas_wells w
          JOIN fracfocus_disclosures d ON d.matched_api_num = w.api_num
         WHERE w.latitude IS NOT NULL AND w.longitude IS NOT NULL
      GROUP BY w.api_num""").fetchall()
    ing_total = conn.execute("SELECT COUNT(*) FROM fracfocus_ingredients").fetchone()[0]
    ing_masked = conn.execute(
        "SELECT COUNT(*) FROM fracfocus_ingredients WHERE is_masked=1").fetchone()[0]
    conn.close()
    wells = [{"api_num": r["api_num"], "lat": r["lat"], "lng": r["lng"],
              "name": r["name"], "operator": r["operator"],
              "disclosures": r["disclosures"]} for r in rows]
    masked_pct = round(100.0 * ing_masked / ing_total, 1) if ing_total else 0.0
    return jsonify({"available": True, "count": len(wells), "wells": wells,
                    "ingredient_total": ing_total, "ingredient_masked": ing_masked,
                    "masked_pct": masked_pct})


@app.route("/api/oil-gas/fracfocus/<api_num>")
def api_oil_gas_fracfocus_well(api_num: str):
    """Disclosure(s) + ingredient records for one FracFocus-matched well. Trade-
    secret masking is returned VERBATIM (never hidden or guessed); is_masked is a
    flag for the UI, not a replacement of the published value."""
    conn = db()
    if not _table_exists(conn.cursor(), "fracfocus_disclosures"):
        conn.close()
        return jsonify({"found": False}), 404
    discs = conn.execute("""
        SELECT disclosure_key, operator_name, well_name, total_base_water_volume,
               tvd, job_start_date, job_end_date, county_name
          FROM fracfocus_disclosures WHERE matched_api_num=?
      ORDER BY job_start_date""", (api_num,)).fetchall()
    if not discs:
        conn.close()
        return jsonify({"found": False}), 404
    keys = [d["disclosure_key"] for d in discs]
    ph = ",".join("?" * len(keys))
    ing: dict = {}
    for r in conn.execute(
        f"""SELECT disclosure_key, ingredient_name, cas_number, percent_hf_job,
                   mass_ingredient, is_masked
              FROM fracfocus_ingredients WHERE disclosure_key IN ({ph})
          ORDER BY is_masked, cas_number""", keys):
        ing.setdefault(r["disclosure_key"], []).append({
            "name": r["ingredient_name"], "cas": r["cas_number"],
            "pct": r["percent_hf_job"], "mass": r["mass_ingredient"],
            "masked": bool(r["is_masked"])})
    conn.close()
    out, total, masked = [], 0, 0
    for d in discs:
        rows = ing.get(d["disclosure_key"], [])
        total += len(rows)
        masked += sum(1 for x in rows if x["masked"])
        out.append({
            "operator": d["operator_name"], "well_name": d["well_name"],
            "water_volume": d["total_base_water_volume"], "tvd": d["tvd"],
            "job_start": d["job_start_date"], "job_end": d["job_end_date"],
            "county": d["county_name"], "ingredients": rows})
    return jsonify({"found": True, "api_num": api_num, "disclosures": out,
                    "ingredient_total": total, "ingredient_masked": masked})


# ========================================================================
# Great Lakes Areas of Concern (EPA/EGLE)
# ========================================================================
# Polygon overlay of Michigan's 14 AOCs: 10 still Active, 4 Delisted. Active vs
# delisted is a STATUS distinction, NOT a severity ramp — delisting is a change
# of status, not a "better score". Two delisted AOCs (White Lake, Muskegon Lake)
# have NO EPA boundary file, so they carry NULL geometry: they are returned in a
# separate `no_geometry` list (so the UI can list + search them) and are NEVER
# drawn or approximated.
#
# FRAMING carried to the UI (never dropped):
#  * Delisting does NOT mean clean — EPA delists when beneficial uses are restored
#    to conditions comparable to non-AOC Great Lakes waters; residual conditions
#    (capped sediments, standing fish-consumption advisories) can persist.
#  * These polygons are EPA drainage-BASIN extents, not the impaired corridor
#    itself — Saginaw River & Bay spans 24 counties as a watershed.
#  * Boundaries are a 2020 snapshot (some 2013-2015); BUI status transcribed from
#    EPA pages on 2026-10-04.
#  * An AOC is a use-impairment STATUS, not a cleanup metric or emissions measure;
#    never ranked against Superfund / TRI / ECHO / measured data.
#  * Torch Lake's EPA page lists only 3 BUIs (possibly incomplete) — surfaced as a
#    per-AOC caveat (aoc_areas.note), never presented as a definitive set.

_AOC_SNAPSHOT = aoc_data.SNAPSHOT
_AOC_TRANSCRIBED_ON = aoc_data.TRANSCRIBED_ON


def _aoc_counties(raw):
    try:
        return json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []


def _aoc_bui_counts(conn):
    """{slug: (impaired, removed)} across all AOCs in one pass."""
    out: dict = {}
    for slug, st, n in conn.execute(
            "SELECT aoc_slug, status, COUNT(*) FROM aoc_bui GROUP BY aoc_slug, status"):
        imp, rem = out.get(slug, (0, 0))
        if st == "removed":
            rem += n
        else:                      # 'impaired' (and any 'unconfirmed') count as not-yet-removed
            imp += n
        out[slug] = (imp, rem)
    return out


@app.route("/api/aoc/features")
def api_aoc_features():
    """AOC polygons (those EPA publishes a boundary for) as GeoJSON, plus a
    `no_geometry` list for the two with no boundary file, plus statewide BUI
    restoration totals and the snapshot/transcription provenance."""
    conn = db()
    cur = conn.cursor()
    if not _table_exists(cur, "aoc_areas"):
        conn.close()
        return jsonify({"type": "FeatureCollection", "features": [],
                        "no_geometry": [], "available": False})
    counts = _aoc_bui_counts(conn)
    features, no_geometry = [], []
    for r in conn.execute(
            "SELECT slug, name, status, delisting_date, counties, geometry, epa_url, note "
            "FROM aoc_areas ORDER BY status, name"):
        imp, rem = counts.get(r["slug"], (0, 0))
        counties = _aoc_counties(r["counties"])
        summary = {
            "slug": r["slug"], "name": r["name"], "status": r["status"],
            "delisting_date": r["delisting_date"],
            "county_span": len(counties),
            "counties": [c.get("name") for c in counties],
            "bui_impaired": imp, "bui_removed": rem, "bui_total": imp + rem,
            "epa_url": r["epa_url"], "note": r["note"],
        }
        geom = None
        if r["geometry"]:
            try:
                geom = json.loads(r["geometry"])
            except (TypeError, ValueError):
                geom = None
        if geom:
            features.append({"type": "Feature", "geometry": geom, "properties": summary})
        else:
            no_geometry.append(summary)
    tot = conn.execute(
        "SELECT COUNT(*), SUM(status='removed'), SUM(status='impaired') FROM aoc_bui").fetchone()
    aoc_n = conn.execute(
        "SELECT COUNT(*), SUM(status='active'), SUM(status='delisted') FROM aoc_areas").fetchone()
    conn.close()
    return jsonify({
        "type": "FeatureCollection", "features": features, "no_geometry": no_geometry,
        "available": True,
        "statewide": {"bui_total": tot[0] or 0, "bui_removed": tot[1] or 0,
                      "bui_impaired": tot[2] or 0, "aoc_total": aoc_n[0] or 0,
                      "active": aoc_n[1] or 0, "delisted": aoc_n[2] or 0},
        "meta": {"snapshot": _AOC_SNAPSHOT, "transcribed_on": _AOC_TRANSCRIBED_ON},
    })


@app.route("/api/aoc/<slug>")
def api_aoc_detail(slug):
    """One AOC: status, delisting date, counties, EPA page, per-AOC caveat, and the
    BUI list split into impaired vs removed (with removal dates where published)."""
    conn = db()
    cur = conn.cursor()
    if not _table_exists(cur, "aoc_areas"):
        conn.close()
        return jsonify({"found": False}), 404
    a = conn.execute(
        "SELECT slug, name, status, delisting_date, counties, geometry, epa_url, note "
        "FROM aoc_areas WHERE slug=?", (slug,)).fetchone()
    if not a:
        conn.close()
        return jsonify({"found": False}), 404
    impaired, removed = [], []
    for r in conn.execute(
            "SELECT bui, status, removal_date, note, source_url FROM aoc_bui "
            "WHERE aoc_slug=? ORDER BY status, bui", (slug,)):
        item = {"bui": r["bui"], "removal_date": r["removal_date"],
                "note": r["note"], "source_url": r["source_url"]}
        (removed if r["status"] == "removed" else impaired).append(item)
    counties = _aoc_counties(a["counties"])
    conn.close()
    return jsonify({
        "found": True, "slug": a["slug"], "name": a["name"], "status": a["status"],
        "delisting_date": a["delisting_date"], "has_geometry": bool(a["geometry"]),
        "counties": [c.get("name") for c in counties], "county_span": len(counties),
        "epa_url": a["epa_url"], "note": a["note"],
        "bui_impaired": impaired, "bui_removed": removed,
        "bui_counts": {"impaired": len(impaired), "removed": len(removed),
                       "total": len(impaired) + len(removed)},
        "snapshot": _AOC_SNAPSHOT, "transcribed_on": _AOC_TRANSCRIBED_ON,
    })


# ---------- Power plants (EIA-860 inventory + EPA CAMD emissions) ----------
#
# 289 EIA plants. Grouped into obvious fuel families (fossil / nuclear / renewable
# / storage / other) from EIA's verbatim energy_source_code — families are for
# categorical filtering + coloring, NOT a harm ranking. Only the 33 plants that
# join to CAMD by exact ORIS carry measured emissions; the rest state plainly they
# do not report to CAMD (and why). No facility-level link to any other layer.

# EIA energy_source_code -> fuel family. Extra codes included defensively so a
# future refresh never silently drops a fuel into "other".
_PP_FUEL_FAMILY = {
    # fossil combustion
    "NG": "fossil", "DFO": "fossil", "BIT": "fossil", "SUB": "fossil",
    "LIG": "fossil", "RC": "fossil", "PC": "fossil", "BFG": "fossil",
    "RFO": "fossil", "KER": "fossil", "JF": "fossil", "WO": "fossil", "SGC": "fossil",
    # nuclear
    "NUC": "nuclear",
    # renewable (incl biomass / waste-to-energy, per EIA's renewable convention)
    "SUN": "renewable", "WND": "renewable", "WAT": "renewable", "GEO": "renewable",
    "LFG": "renewable", "WDS": "renewable", "BLQ": "renewable", "OBG": "renewable",
    "MSW": "renewable", "MSB": "renewable", "AB": "renewable", "OBL": "renewable",
    "WDL": "renewable", "SLW": "renewable", "WH": "renewable", "OBS": "renewable",
    # storage
    "MWH": "storage", "PS": "storage",
}
# Non-combustion primary fuels — used only to word the "why no CAMD data" note.
_PP_NONCOMBUSTION = {"SUN", "WND", "WAT", "NUC", "MWH", "PS", "GEO"}
# Family display metadata (categorical colors, NOT a severity/harm scale).
_PP_FAMILY_META = {
    "fossil":    ("#8c7a6b", "Fossil (coal, gas, oil)"),
    "nuclear":   ("#845ef7", "Nuclear"),
    "renewable": ("#2f9e44", "Renewable (wind, solar, hydro, biomass)"),
    "storage":   ("#1c7ed6", "Storage"),
    "other":     ("#adb5bd", "Other"),
}


def _pp_family(code):
    return _PP_FUEL_FAMILY.get(code, "other")


@app.route("/api/power-plants")
def api_power_plants():
    """One marker per EIA plant (generators grouped by plant_code). Carries the
    fuel family (for the sub-toggles + categorical color) and in_camd (whether the
    plant reports measured emissions to CAMD). Full detail is lazy-loaded."""
    conn = db()
    if not _table_exists(conn.cursor(), "power_plants"):
        conn.close()
        return jsonify({"available": False, "plants": [], "families": [], "counts": {}})
    rows = conn.execute("SELECT * FROM power_plants").fetchall()
    conn.close()
    plants: dict = {}
    for r in rows:
        p = plants.setdefault(r["plant_code"], {
            "code": r["plant_code"], "name": r["plant_name"],
            "lat": r["latitude"], "lng": r["longitude"], "county": r["county"],
            "in_camd": bool(r["in_camd"]), "gens": []})
        if p["lat"] is None and r["latitude"] is not None:
            p["lat"], p["lng"] = r["latitude"], r["longitude"]
        if not p["county"] and r["county"]:
            p["county"] = r["county"]
        p["gens"].append(r)
    out = []
    for p in plants.values():
        dom = max(p["gens"], key=lambda g: (g["nameplate_capacity_mw"] or 0))
        fam = _pp_family(dom["energy_source_code"])
        out.append({
            "code": p["code"], "name": p["name"], "lat": p["lat"], "lng": p["lng"],
            "county": p["county"], "family": fam,
            "color": _PP_FAMILY_META[fam][0],
            "energy_source": dom["energy_source_desc"],
            "total_mw": round(sum((g["nameplate_capacity_mw"] or 0) for g in p["gens"]), 1),
            "in_camd": p["in_camd"]})
    counts = {"total": len(out), "camd": sum(1 for p in out if p["in_camd"])}
    for p in out:
        counts[p["family"]] = counts.get(p["family"], 0) + 1
    families = [{"key": k, "label": v[1], "color": v[0]}
                for k, v in _PP_FAMILY_META.items()]
    return jsonify({"available": True, "plants": out, "families": families,
                    "counts": counts})


@app.route("/api/power-plants/<plant_code>")
def api_power_plant(plant_code: str):
    """Full popup detail for one plant: generator attributes, and — only for the
    plants that join CAMD by exact ORIS — the measured (CEMS, 40 CFR Part 75)
    annual SO2/NOx/CO2 for the most recent COMPLETE year plus a trend. Never
    fabricates zeros for non-CAMD plants."""
    conn = db()
    if not _table_exists(conn.cursor(), "power_plants"):
        conn.close()
        return jsonify({"found": False}), 404
    gens = conn.execute("SELECT * FROM power_plants WHERE plant_code=?",
                        (plant_code,)).fetchall()
    if not gens:
        conn.close()
        return jsonify({"found": False}), 404
    dom = max(gens, key=lambda g: (g["nameplate_capacity_mw"] or 0))
    fam = _pp_family(dom["energy_source_code"])
    combustion = dom["energy_source_code"] not in _PP_NONCOMBUSTION
    in_camd = bool(dom["in_camd"])
    retires = [g["planned_retirement"] for g in gens if g["planned_retirement"]]
    payload = {
        "found": True, "code": plant_code, "name": dom["plant_name"],
        "operator": dom["entity_name"],
        "county": next((g["county"] for g in gens if g["county"]), None),
        "lat": dom["latitude"], "lng": dom["longitude"],
        "family": fam, "family_label": _PP_FAMILY_META[fam][1],
        "combustion": combustion, "in_camd": in_camd,
        "total_mw": round(sum((g["nameplate_capacity_mw"] or 0) for g in gens), 1),
        "energy_sources": sorted({g["energy_source_desc"] for g in gens if g["energy_source_desc"]}),
        "statuses": sorted({g["status_description"] for g in gens if g["status_description"]}),
        "planned_retirement": min(retires) if retires else None,
        "generators": [{
            "id": g["generator_id"], "energy_source": g["energy_source_desc"],
            "technology": g["technology"], "mw": g["nameplate_capacity_mw"],
            "status": g["status_description"],
            "planned_retirement": g["planned_retirement"]} for g in gens],
        "emissions": None,
    }
    if in_camd and plant_code.isdigit():
        erows = conn.execute(
            """SELECT year, SUM(so2_mass) so2, SUM(nox_mass) nox, SUM(co2_mass) co2
                 FROM power_plant_emissions WHERE facility_id=?
             GROUP BY year ORDER BY year""", (int(plant_code),)).fetchall()
        cur_year = datetime.now(timezone.utc).year
        allyrs = [{"year": r["year"], "so2": r["so2"], "nox": r["nox"], "co2": r["co2"]}
                  for r in erows]
        complete = [y for y in allyrs if y["year"] < cur_year]
        payload["emissions"] = {
            "latest": (complete[-1] if complete else (allyrs[-1] if allyrs else None)),
            "trend": complete,
            "current_year_partial": any(y["year"] == cur_year for y in allyrs),
        }
    conn.close()
    return jsonify(payload)


# ---------- Golf courses overlay (OpenStreetMap) ----------

def _golf_row(r) -> dict:
    """Parse a golf_courses row into a JSON-friendly dict with marker glyph/color,
    ownership label, footprint geometry, and context-only cross-refs. No pesticide
    amounts — Michigan publishes none for golf courses (see app/golf_data.py)."""
    geom = None
    if r["geometry"]:
        try:
            geom = json.loads(r["geometry"])
        except (TypeError, ValueError):
            geom = None
    row = {
        "course_key": r["course_key"], "osm_type": r["osm_type"],
        "name": r["name"], "operator": r["operator"],
        "ownership_class": r["ownership_class"],
        "ownership_label": r["ownership_label"], "access": r["access"],
        "address": r["address"], "city": r["city"], "zip": r["zip"],
        "county": r["county"], "county_fips": r["county_fips"],
        "lat": r["latitude"], "lng": r["longitude"],
        "acres": r["acres"], "has_polygon": bool(r["has_polygon"]),
        "geometry": geom, "website": r["website"],
        "high_ag_use": bool(r["high_ag_use"]),
        "county_ag_rank": r["county_ag_rank"],
        "county_ag_total_lbs": r["county_ag_total_lbs"],
        "water_site_id": r["water_site_id"],
        "water_site_name": r["water_site_name"],
        "water_site_km": r["water_site_km"],
        "water_compounds": r["water_compounds"],
    }
    return golf_data.augment_row(row)


@app.route("/api/golf/sites")
def api_golf_sites():
    """All Michigan golf courses from OpenStreetMap, plus the ownership legend and
    the shared (sourced) turf-management context. Optional ?ownership= filter."""
    ownership = request.args.get("ownership")
    q = "SELECT * FROM golf_courses WHERE 1=1"
    params: list = []
    if ownership and ownership != "all":
        q += " AND ownership_class = ?"
        params.append(ownership)
    q += " ORDER BY name"
    conn = db()
    rows = conn.execute(q, params).fetchall()
    conn.close()
    sites = [_golf_row(r) for r in rows]
    return jsonify({
        "count": len(sites),
        "legend": golf_data.legend_payload(),
        "sites": sites,
    })


# ---------- PFAS overlay (Michigan MPART / EGLE) ----------

def _pfas_row(r) -> dict:
    row = {
        "feature_key": r["feature_key"], "kind": r["kind"], "name": r["name"],
        "site_type": r["site_type"], "address": r["address"], "city": r["city"],
        "zip": r["zip"], "county": r["county"], "county_fips": r["county_fips"],
        "lat": r["latitude"], "lng": r["longitude"], "geometry": r["geometry"],
        "residential_wells": r["residential_wells"], "hyperlink": r["hyperlink"],
        "site_lead": r["site_lead"], "site_lead_email": r["site_lead_email"],
        "site_lead_phone": r["site_lead_phone"], "max_ppt": r["max_ppt"],
        "sample_date": r["sample_date"], "props": r["props"],
        "contam_site_key": r["contam_site_key"], "tri_facility_id": r["tri_facility_id"],
        "landfill_site_key": r["landfill_site_key"],
    }
    # Optional curated narrative layer (app/pfas_narratives.py) — guarded so an
    # older DB without the columns, or a malformed value, still serves fine (a bad
    # JSON blob degrades that one field, never 500s the whole feed).
    def _safe_json(v, default):
        try:
            return json.loads(v) if v else default
        except (TypeError, ValueError):
            return default
    keys = r.keys()
    if "narrative" in keys and r["narrative"]:
        row["narrative"] = r["narrative"]
        row["narrative_title"] = r["narrative_title"] if "narrative_title" in keys else None
        row["narrative_facts"] = _safe_json(r["narrative_facts"], {})
        row["narrative_refs"] = _safe_json(r["narrative_refs"], [])
    # Drop null columns before serializing. Most fields are kind-specific (a pws
    # hexbin has no address/site_lead/hyperlink, etc.), and 1,449 hexbins each
    # carrying a dozen "key": null pairs is pure payload weight. The client reads
    # missing keys as absent (JS `undefined == null`), so behavior is unchanged.
    row = {k: v for k, v in row.items() if v is not None}
    return pfas_data.augment_row(row)


@app.route("/api/pfas/features")
def api_pfas_features():
    """Michigan PFAS features (MPART/EGLE), optionally filtered by ?kind= (a
    comma-separated list). Includes the legend + caveat."""
    kinds = request.args.get("kind")
    q = "SELECT * FROM pfas_features WHERE 1=1"
    params: list = []
    if kinds and kinds != "all":
        wanted = [k.strip() for k in kinds.split(",") if k.strip()]
        if wanted:
            q += " AND kind IN (%s)" % ",".join("?" * len(wanted))
            params += wanted
    q += " ORDER BY (kind IN ('site','aoi')) DESC, max_ppt DESC NULLS LAST, name"
    conn = db()
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return jsonify({"count": len(rows), "legend": pfas_data.legend_payload(),
                    "features": [_pfas_row(r) for r in rows]})


@app.route("/api/pfas/density")
def api_pfas_density():
    """Per-county PFAS Site + Area-of-Interest count for the choropleth option."""
    conn = db()
    rows = conn.execute("""
        SELECT c.fips, c.name,
               COUNT(p.id) AS total,
               SUM(CASE WHEN p.kind='site' THEN 1 ELSE 0 END) AS sites,
               SUM(CASE WHEN p.kind='aoi'  THEN 1 ELSE 0 END) AS aois
          FROM counties c
     LEFT JOIN pfas_features p ON p.county_fips = c.fips AND p.kind IN ('site','aoi')
      GROUP BY c.fips, c.name ORDER BY c.name
    """).fetchall()
    conn.close()
    out = [{"fips": r["fips"], "name": r["name"], "value": r["total"],
            "total": r["total"], "sites": r["sites"] or 0, "aois": r["aois"] or 0}
           for r in rows]
    vals = [r["value"] for r in out if r["value"]]
    return jsonify({"counties": out,
                    "stats": {"max": max(vals) if vals else 0,
                              "counties_with_sites": len(vals),
                              "total_sites": sum(vals)}})


# ---------- EPA air toxics risk (NATA / AirToxScreen) ----------
def _airtoxics_stats(conn) -> dict:
    return {r["key"]: r["value"]
            for r in conn.execute("SELECT key, value FROM airtoxics_stats")}


@app.route("/api/airtoxics/features")
def api_airtoxics_features():
    """Michigan census-tract air toxics cancer-risk polygons for the choropleth.

    Returns one lightweight feature per tract (geometry already generalized and
    5-dp rounded) with total risk, the eight-category source breakdown, and the
    top contributing pollutants — enough for the popup without a second request.
    Colors are assigned client-side from the value + palette so the legend and the
    fill stay consistent. The response is gzipped by the after_request hook."""
    conn = db()
    rows = conn.execute(
        "SELECT tract_geoid, county_name, total_risk, sources, pollutants, "
        "hi_respiratory, hi_neurological, hi_immunological, hi_kidney, hi_liver, "
        "geometry FROM airtoxics_tracts").fetchall()
    stats = _airtoxics_stats(conn)
    conn.close()
    tracts, mx = [], 0.0
    for r in rows:
        try:
            geom = json.loads(r["geometry"]) if r["geometry"] else None
        except (TypeError, ValueError):
            geom = None
        if not geom:
            continue
        risk = r["total_risk"] or 0
        if risk > mx:
            mx = risk
        tracts.append({
            "g": r["tract_geoid"], "c": r["county_name"], "r": risk,
            "src": json.loads(r["sources"] or "{}"),
            "poll": json.loads(r["pollutants"] or "[]"),
            # Noncancer hazard index per target organ (new in the 2019 assessment).
            "hi": {organ: r[f"hi_{organ}"]
                   for organ, _lbl in airtoxics_data.HAZARD_ORGANS},
            "geometry": geom,
        })
    legend = airtoxics_data.legend_payload(stats.get("national_avg"), stats.get("mi_avg"))
    return jsonify({
        "count": len(tracts), "tracts": tracts, "legend": legend,
        "stats": {"max": round(mx, 1), "national_avg": stats.get("national_avg"),
                  "mi_avg": stats.get("mi_avg")},
    })


# ---------- Underground Storage Tanks overlay (EGLE RRD) ----------

def _ust_row(r) -> dict:
    # Lean payload: there can be ~32k of these, so we omit per-row label strings
    # (glyph/color/category label/program label/accuracy note) and let the client
    # derive them from the legend + a couple of fields. Null fields are dropped.
    row = {
        "k": r["site_key"], "id": r["facility_id"], "n": r["facility_name"],
        "c": r["category"], "pg": r["regulatory_program"],
        "a": r["address"], "ci": r["city"], "co": r["county"],
        "lat": r["latitude"], "lng": r["longitude"],
        "pm": r["project_manager"], "wu": r["work_unit"],
        "tt": r["total_tanks"], "at": r["active_tanks"],
        "tr": r["total_release"], "orl": r["open_release"], "cr": r["closed_release"],
        "rs": r["release_status"], "cc": r["current_classification"],
        "rk": r["risk_condition"], "ha": r["horizontal_accuracy"],
        "am": 1 if r["address_matched"] else 0, "lu": r["last_updated"],
        "xc": r["contam_site_key"],
    }
    return {k: v for k, v in row.items() if v is not None and v != ""}


@app.route("/api/ust/sites")
def api_ust_sites():
    """Underground storage tanks (EGLE RRD). Given the volume (~32k), the frontend
    lazy-loads by ?category= (comma-separated: leaking_open, leaking_closed,
    licensed) so only the toggled-on categories are fetched."""
    cats = request.args.get("category")
    q = "SELECT * FROM ust_sites WHERE 1=1"
    params: list = []
    if cats and cats != "all":
        wanted = [c.strip() for c in cats.split(",") if c.strip()]
        if wanted:
            q += " AND category IN (%s)" % ",".join("?" * len(wanted))
            params += wanted
    # Prominent (open leaking) first; within a category, higher risk first.
    q += (" ORDER BY (category='leaking_open') DESC, open_release DESC, "
          "facility_name")
    conn = db()
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return jsonify({"count": len(rows), "legend": ust_data.legend_payload(),
                    "sites": [_ust_row(r) for r in rows]})


@app.route("/api/ust/density")
def api_ust_density():
    """Per-county OPEN leaking-release count for the choropleth (Wayne leads)."""
    conn = db()
    rows = conn.execute("""
        SELECT c.fips, c.name,
               COALESCE(SUM(u.open_release), 0) AS open_releases,
               SUM(CASE WHEN u.category='leaking_open' THEN 1 ELSE 0 END) AS open_sites
          FROM counties c
     LEFT JOIN ust_sites u ON u.county_fips = c.fips
      GROUP BY c.fips, c.name ORDER BY c.name
    """).fetchall()
    conn.close()
    out = [{"fips": r["fips"], "name": r["name"], "value": r["open_releases"],
            "open_releases": r["open_releases"], "open_sites": r["open_sites"] or 0}
           for r in rows]
    vals = [r["value"] for r in out if r["value"]]
    return jsonify({"counties": out,
                    "stats": {"max": max(vals) if vals else 0,
                              "counties_with_sites": len(vals),
                              "total_sites": sum(vals)}})


# ---------------------------------------------------------------------------
# Part 201 state cleanup sites (EGLE RRD). RiskCondition is EGLE's own cleanup-
# status wording and is NEVER recoded, ranked, or collapsed into a severity
# scale — the slug keys below exist only so sub-toggles/URLs stay compact, and
# the verbatim string always travels with them. Three values are explicitly
# NOT risk determinations (EGLE recorded no assessment) and are grouped apart.
# ---------------------------------------------------------------------------

# (slug key, verbatim EGLE RiskCondition, group). Order here is the DISPLAY
# order of the sub-toggles; within each group it follows EGLE's own wording
# families, not any ranking of ours.
_P201_RISK_KEYS = [
    ("immediate",          "Risks Present and Immediate",                    "determination"),
    ("short_term",         "Risks Present and Require Action in Short-term", "determination"),
    ("long_term",          "Risks Present and Require Action in Long-term",  "determination"),
    ("controlled_interim", "Risks Controlled-Interim",                       "determination"),
    ("risk_controlled",    "Risk Controlled",                                "determination"),
    ("res_closure",        "Residential Closure (under Section 20101(1)(tt))", "determination"),
    ("inadequate_data",    "Inadequate Data to Assign Risk",                 "not_assessed"),
    ("contact_lead",       "Contact Lead Division",                          "not_assessed"),
    ("not_determined",     "Risks Not Determined",                           "not_assessed"),
]
_P201_KEY_BY_VALUE = {v: k for k, v, _g in _P201_RISK_KEYS}

# Plain-language meaning of the three non-determinations (what each actually
# says — not what the site's risk is, which EGLE has not stated).
_P201_NOT_ASSESSED_PLAIN = {
    "inadequate_data": "EGLE does not have enough data on this site to assign "
                       "a risk condition.",
    "contact_lead":    "EGLE's record directs inquiries to the division leading "
                       "this site for its current status.",
    "not_determined":  "No risk determination is recorded for this site.",
}

# EGLE's own completeness caveat, verbatim from the dataset description
# (ArcGIS item 2bb7f2d4a9b4459bac03d7f73a7fc399, owner EgleAdmin).
_P201_EGLE_CAVEAT = (
    'This data layer does not include all of the facilities that are subject '
    'to regulation under Part 201 because owners are not required to inform '
    'EGLE about the facilities and can pursue cleanup independently. '
    'Facilities that are not known to EGLE are not on the Inventory, nor are '
    'locations with releases that resulted in low environmental impact.'
)


def _p201_risk_key(value):
    """Verbatim RiskCondition -> compact slug. Unknown/new EGLE values fall into
    'other' so they are never silently dropped (the legend shows them)."""
    if not value:
        return "other"
    return _P201_KEY_BY_VALUE.get(value.strip(), "other")


def _p201_restriction_index(conn) -> dict:
    """site_id -> list of that site's land-use-restriction summaries (Part 201
    program rows only — the ID join documented in the schema: location_id =
    site_id for ProgramType 'Part 201')."""
    idx: dict = {}
    for r in conn.execute(
            """SELECT location_id, land_use_restriction_type, deed_date, acres,
                      layer, kermit_id
                 FROM part201_restrictions
                WHERE program_type = 'Part 201' AND location_id IS NOT NULL"""):
        idx.setdefault(r["location_id"], []).append({
            "lur": r["land_use_restriction_type"], "deed": r["deed_date"],
            "acres": r["acres"], "layer": r["layer"], "kid": r["kermit_id"]})
    return idx


@app.route("/api/part201/sites")
def api_part201_sites():
    """All Part 201 sites in one payload (the layer is off by default and the
    fetch is lazy; 19k compact rows cluster well under the canvas renderer).
    RiskCondition travels as a slug key + the verbatim string in the legend."""
    conn = db()
    cur = conn.cursor()
    if not _table_exists(cur, "part201_sites"):
        conn.close()
        return jsonify({"available": False, "sites": [], "legend": None})
    restr = _p201_restriction_index(conn)
    rows = cur.execute(
        """SELECT site_key, site_id, site_name, address, city, county,
                  county_fips, latitude, longitude, business_type,
                  risk_condition, contaminants, has_bea_or_nom, last_updated
             FROM part201_sites ORDER BY site_name""").fetchall()
    counts: dict = {}
    sites = []
    for r in rows:
        key = _p201_risk_key(r["risk_condition"])
        counts[key] = counts.get(key, 0) + 1
        rr = restr.get(r["site_id"]) if r["site_id"] else None
        sites.append({
            "k": r["site_key"], "id": r["site_id"], "n": r["site_name"],
            "a": r["address"], "ci": r["city"], "co": r["county"],
            "cf": r["county_fips"], "lat": r["latitude"], "lng": r["longitude"],
            "bt": r["business_type"], "rc": key,
            # Verbatim EGLE strings — the popup shows these untouched.
            "rcv": r["risk_condition"], "cont": r["contaminants"],
            "bea": r["has_bea_or_nom"], "lu": r["last_updated"],
            "r": rr,
        })
    conn.close()
    legend = {
        "groups": [
            {"key": g, "label": ("EGLE risk condition — their wording, verbatim"
                                 if g == "determination" else
                                 "No determination recorded"),
             "values": [{"key": k, "label": v, "count": counts.get(k, 0),
                         "plain": _P201_NOT_ASSESSED_PLAIN.get(k)}
                        for k, v, gg in _P201_RISK_KEYS if gg == g]}
            for g in ("determination", "not_assessed")],
        "other_count": counts.get("other", 0),
        "caveat": _P201_EGLE_CAVEAT,
    }
    return jsonify({"available": True, "count": len(sites),
                    "legend": legend, "sites": sites})


@app.route("/api/part201/restrictions")
def api_part201_restrictions():
    """Land Resource Use Restriction points + polygons (institutional controls /
    deed restrictions), all programs, geometry included. Where a Part 201 row's
    location_id matches a loaded site, the site's name/ID ride along so the
    popup can say which site the restriction is recorded against."""
    conn = db()
    cur = conn.cursor()
    if not _table_exists(cur, "part201_restrictions"):
        conn.close()
        return jsonify({"available": False, "restrictions": []})
    site_by_id = {r["site_id"]: r["site_name"] for r in cur.execute(
        "SELECT site_id, site_name FROM part201_sites WHERE site_id IS NOT NULL")}
    out = []
    for r in cur.execute(
            """SELECT restriction_key, layer, restriction_type,
                      land_use_restriction_type, restriction_status,
                      facility_name, address, city, egle_reference_number,
                      program_type, deed_date, acres, location_id,
                      latitude, longitude, geometry, kermit_id
                 FROM part201_restrictions"""):
        geom = None
        if r["geometry"]:
            try:
                geom = json.loads(r["geometry"])
            except (TypeError, ValueError):
                geom = None
        linked = (site_by_id.get(r["location_id"])
                  if r["program_type"] == "Part 201" else None)
        out.append({
            "k": r["restriction_key"], "ly": r["layer"],
            "rt": r["restriction_type"], "lur": r["land_use_restriction_type"],
            "rs": r["restriction_status"], "n": r["facility_name"],
            "a": r["address"], "ci": r["city"], "ref": r["egle_reference_number"],
            "pg": r["program_type"], "deed": r["deed_date"], "ac": r["acres"],
            "loc": r["location_id"], "site": linked, "kid": r["kermit_id"],
            "lat": r["latitude"], "lng": r["longitude"], "geom": geom,
        })
    conn.close()
    return jsonify({"available": True, "count": len(out), "restrictions": out})


# ==========================================================================
# "Check an address" — homebuyer environmental report
# ==========================================================================
#
# PRIVACY (built in, not bolted on): the entered address is used ONLY to geocode
# and build the report, then discarded. It is NEVER stored, NEVER written to any
# database, NEVER logged, and NEVER placed in a URL or query string — the browser
# sends it in a POST body, and the server's access log records only method+path.
# Geocoding is server-side because the US Census geocoder sends no CORS headers
# and the app CSP is connect-src 'self', so the browser cannot call it directly.
#
# HONESTY: two clearly separated sections (point-based "near this address" with
# real haversine distances, vs "county-wide context"), a monitoring-coverage
# safeguard so "no data" is never read as "clean", and qualitative rating bands
# only (never a numeric score, never the words safe/clean/healthy).

_GEOCODE_UA = "MichiganPollutionMap/1.0 (environmental due-diligence research tool; contact via app)"
_ADDR_LOCATOR = None


def _address_locator():
    """Cached point-in-polygon county locator (built once from the counties
    GeoJSON). Reuses the same ray-casting locator the data loader uses."""
    global _ADDR_LOCATOR
    if _ADDR_LOCATOR is None:
        from app.data_loader import _build_county_locator
        _ADDR_LOCATOR = _build_county_locator()
    return _ADDR_LOCATOR


# --- per-IP rate limiter (fixed window). Stores IPs + timestamps only, never the
# address. In-memory; fine for a single-process deployment. ---
_RL_LOCK = threading.Lock()
_RL_HITS: dict = {}
_RL_WINDOW_S = 300
_RL_MAX = 20


def _rate_ok(ip: str) -> bool:
    now = time.time()
    with _RL_LOCK:
        hits = [t for t in _RL_HITS.get(ip, ()) if now - t < _RL_WINDOW_S]
        if len(hits) >= _RL_MAX:
            _RL_HITS[ip] = hits
            return False
        hits.append(now)
        _RL_HITS[ip] = hits
        if len(_RL_HITS) > 4096:            # bound memory
            for k in [k for k, v in list(_RL_HITS.items())
                      if all(now - t > _RL_WINDOW_S for t in v)]:
                _RL_HITS.pop(k, None)
    return True


def _geocode(address: str):
    """US Census geocoder (primary) with OSM Nominatim fallback. Returns
    {lat, lng, matched, source} or None. The address is used only for the
    outbound geocoder request — never stored, never logged here."""
    addr = " ".join(str(address).split()).strip()
    if len(addr) < 3:
        return None
    try:
        q = urllib.parse.urlencode({"address": addr,
                                    "benchmark": "Public_AR_Current", "format": "json"})
        url = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress?" + q
        req = urllib.request.Request(url, headers={"User-Agent": _GEOCODE_UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read())
        m = (d.get("result") or {}).get("addressMatches") or []
        if m:
            c = m[0]["coordinates"]
            return {"lat": float(c["y"]), "lng": float(c["x"]),
                    "matched": m[0].get("matchedAddress"),
                    "source": "US Census Bureau Geocoder"}
    except Exception:                        # noqa: BLE001 — fall through to Nominatim
        pass
    try:
        q = urllib.parse.urlencode({"q": addr, "format": "json", "countrycodes": "us",
                                    "limit": 1, "addressdetails": 0})
        url = "https://nominatim.openstreetmap.org/search?" + q
        req = urllib.request.Request(url, headers={"User-Agent": _GEOCODE_UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read())
        if d:
            return {"lat": float(d[0]["lat"]), "lng": float(d[0]["lon"]),
                    "matched": d[0].get("display_name"),
                    "source": "OpenStreetMap Nominatim"}
    except Exception:                        # noqa: BLE001
        pass
    return None


def _bearing_deg(lat1, lon1, lat2, lon2):
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(math.radians(lat2))
    x = (math.cos(math.radians(lat1)) * math.sin(math.radians(lat2))
         - math.sin(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.cos(dl))
    return (math.degrees(math.atan2(y, x)) + 360) % 360


_RINGS_MI = (1, 3, 5)


def _layer_block(sorted_pairs, alat, alng, layer, build, radius=5, cap=12):
    """sorted_pairs: [(distance_mi, row), ...] ascending. build(row,dist)->dict of
    layer-specific fields. Returns {within(<=radius mi, enriched, capped at `cap`),
    nearest(any dist), rings{1,3,5 counts}, count_5mi, count_within, radius_mi}.

    Defaults (radius=5, cap=12) keep the address report's behavior byte-for-byte;
    the "what's here?" panel passes a wider radius + its own cap. The extra return
    keys (count_within, radius_mi) are ignored by callers that don't read them."""
    def mk(dist, row):
        base = {"layer": layer, "distance_mi": round(dist, 1),
                "direction": deg_to_dir16(_bearing_deg(alat, alng,
                                                       row["latitude"], row["longitude"])),
                "lat": row["latitude"], "lng": row["longitude"]}
        base.update(build(row, dist))
        return base
    # Slice to the cap BEFORE building — build() can run per-item subqueries
    # (TRI trend, water aggregates), so building every within-radius row before
    # trimming is what made a 10-mile dense-county query slow. sorted_pairs is
    # ascending, so the first `cap` are the nearest `cap` (identical result).
    within_pairs = [p for p in sorted_pairs if p[0] <= radius][:cap]
    within = [mk(d, r) for d, r in within_pairs]
    nearest = mk(sorted_pairs[0][0], sorted_pairs[0][1]) if sorted_pairs else None
    rings = {str(k): sum(1 for d, _ in sorted_pairs if d <= k) for k in _RINGS_MI}
    count_within = sum(1 for d, _ in sorted_pairs if d <= radius)
    return {"within": within, "nearest": nearest, "rings": rings,
            "count_5mi": rings["5"], "count_within": count_within, "radius_mi": radius}


def _sorted_by_distance(rows, alat, alng):
    out = []
    for r in rows:
        la, lo = r["latitude"], r["longitude"]
        if la is None or lo is None:
            continue
        out.append((haversine_mi(alat, alng, la, lo), r))
    out.sort(key=lambda x: x[0])
    return out


def _band(n):
    return "multiple" if n >= 3 else "some" if n >= 1 else "few"


_BAND_LABEL = {
    "few": "Few documented concerns nearby",
    "some": "Some documented concerns nearby",
    "multiple": "Multiple documented concerns nearby",
    "insufficient": "Insufficient data to assess",
}

_REPORT_DISCLAIMERS = [
    "This is not a substitute for a Phase I Environmental Site Assessment — the "
    "professional environmental due-diligence product used in real-estate "
    "transactions. Consult a qualified environmental professional before making a "
    "purchase decision.",
    "For educational purposes only. Not legal, real-estate, medical, or "
    "environmental advice.",
    "Absence of documented hazards does not mean absence of hazards. Closed and "
    "pre-regulation landfills, private agricultural spraying, and many "
    "contamination sources are not comprehensively mapped in public data.",
    "This reflects only what is documented in public datasets. Many hazards are "
    "not publicly mapped, and each underlying dataset has its own coverage limits "
    "(see the layer caveats and Data Sources in the app).",
    "Facility locations come from EPA's Facility Registry Service (FRS) and the "
    "source feeds, whose geocoding varies in precision. A facility may be plotted "
    "some distance from its actual site, and distances here are approximate. "
    "Records EPA could not place are excluded from the distance results rather than "
    "shown at a false location.",
]

_REPORT_SOURCES = [
    "US Census Bureau Geocoder / OpenStreetMap Nominatim (address → coordinates)",
    "EPA Superfund (SEMS/NPL) — contamination sites",
    "EPA Toxics Release Inventory (TRI) — industrial releases",
    "EPA ECHO (Enforcement & Compliance History Online) — facility compliance & enforcement",
    "Michigan EGLE Materials Management — landfills & hazardous-waste facilities",
    "EPA CCR rule / operator CCR pages / EGLE / Earthjustice-EIP Ashtracker — coal ash sites",
    "USGS/EPA Water Quality Portal — water monitoring & pesticide detections",
    "OpenStreetMap — golf courses (locations only)",
    "USGS NAWQA EPest — county agricultural pesticide use (excludes non-agricultural use)",
    "NCI State Cancer Profiles; CDC Tracking / MDHHS — cancer & respiratory rates",
    "Iowa Environmental Mesonet (ASOS) — growing-season prevailing wind",
]


def _report_near(conn, lat, lng, *, radius=5, cap=12):
    """Point-based section: real haversine distances to every layer that supports
    genuine per-facility distance. Returns a dict of layer blocks.

    `radius`/`cap` default to the address report's 5-mile / 12-item behavior; the
    "what's here?" panel passes a wider radius. `_lb` is a thin wrapper that injects
    them into every _layer_block call so the call sites stay readable."""
    def _lb(pairs, layer, build):
        return _layer_block(pairs, lat, lng, layer, build, radius=radius, cap=cap)

    # --- Contamination / Superfund ---
    rows = conn.execute(
        "SELECT site_key, site_name, latitude, longitude, county, city, status, "
        "status_class, category, npl_listed, hrs_score FROM contamination_sites").fetchall()
    contam = _lb(_sorted_by_distance(rows, lat, lng), "contamination",
        lambda r, d: {"id": r["site_key"], "name": r["site_name"], "county": r["county"],
                      "status": r["status"], "status_class": r["status_class"],
                      "npl": bool(r["npl_listed"]), "hrs_score": r["hrs_score"]})

    # --- TRI industrial facilities (with latest-year total + multi-year trend) ---
    rows = conn.execute(
        "SELECT facility_id, facility_name, latitude, longitude, county, city, "
        "industry_sector FROM tri_facility").fetchall()

    def _tri_build(r, d):
        py = conn.execute("SELECT year, SUM(total_lbs) t FROM tri_release "
                          "WHERE facility_id=? GROUP BY year ORDER BY year",
                          (r["facility_id"],)).fetchall()
        vals = [p["t"] or 0 for p in py]
        trend = "flat"
        if len(vals) >= 2 and vals[0] > 0:
            ch = (vals[-1] - vals[0]) / vals[0]
            trend = "up" if ch > 0.15 else "down" if ch < -0.15 else "flat"
        return {"id": r["facility_id"], "name": r["facility_name"], "county": r["county"],
                "sector": r["industry_sector"],
                "latest_release_lbs": round(vals[-1]) if vals else 0,
                "latest_year": py[-1]["year"] if py else None, "trend": trend}
    tri = _lb(_sorted_by_distance(rows, lat, lng),"tri", _tri_build)

    # --- EPA ECHO enforcement & compliance. Only facilities with a CURRENT
    # violation determination (Significant Violation / SNC / HPV, or "Violation
    # Identified") — the other ~79k routine, compliant regulated sites are noise in
    # a homebuyer report. Centroid-parked records with no usable location are
    # excluded via the shared detector (none carry a violation anyway). ECHO is a
    # DISPLAYED section only — it is deliberately NOT fed into the qualitative
    # rating, so it never introduces a numeric score. ---
    echo_rows = conn.execute(
        f"SELECT {_ECHO_COLS}, latitude, longitude, county, county_fips "
        "FROM echo_facilities WHERE latitude IS NOT NULL AND longitude IS NOT NULL "
        "AND (snc_flag='Y' OR caa_hpv_flag='Y' "
        "     OR compliance_status IN ('Significant Violation','Violation Identified'))"
    ).fetchall()
    _echo_bad = _echo_no_location_coords(conn)
    echo_rows = [r for r in echo_rows if not _echo_is_no_location(r, _echo_bad)]

    def _echo_build(r, d):
        progs = [{"label": lbl, "status": r[col]} for col, lbl in (
            ("caa_compliance_status", "Clean Air Act"),
            ("cwa_compliance_status", "Clean Water Act"),
            ("rcra_compliance_status", "RCRA (hazardous waste)"),
            ("sdwa_compliance_status", "Safe Drinking Water")) if r[col]]
        fa = [f"{lbl} {r[col]}" for col, lbl in (
            ("caa_formal_action_count", "CAA"), ("cwa_formal_action_count", "CWA"),
            ("rcra_formal_action_count", "RCRA"), ("sdwa_formal_action_count", "SDWA"))
            if r[col]]
        return {"id": r["registry_id"], "name": r["facility_name"], "county": r["county"],
                "compliance_status": r["compliance_status"], "programs": progs,
                "snc": r["snc_flag"] == "Y", "hpv": r["caa_hpv_flag"] == "Y",
                "qtrs_with_nc": r["qtrs_with_nc"],
                "inspection_count": r["inspection_count"],
                "date_last_inspection": r["date_last_inspection"],
                "penalty_count": r["penalty_count"], "total_penalties": r["total_penalties"],
                "formal_actions": fa,
                "dfr_url": "https://echo.epa.gov/detailed-facility-report?fid="
                           + str(r["registry_id"])}
    echo = _lb(_sorted_by_distance(echo_rows, lat, lng), "echo", _echo_build)

    # --- Landfills & waste facilities ---
    rows = conn.execute(
        "SELECT site_key, name, latitude, longitude, county, category, type_label, "
        "status_class, status_label FROM landfill_sites").fetchall()
    landfill = _lb(_sorted_by_distance(rows, lat, lng),"landfill",
        lambda r, d: {"id": r["site_key"], "name": r["name"], "county": r["county"],
                      "category": r["category"], "type_label": r["type_label"],
                      "status": r["status_label"]})

    # --- Water monitoring sites (with detection/exceedance summary) ---
    rows = conn.execute(
        "SELECT site_id, site_name, latitude, longitude, county, water_body, site_type "
        "FROM water_quality_sites WHERE latitude IS NOT NULL").fetchall()

    def _water_build(r, d):
        agg = conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(detected),0) det, "
            "COALESCE(SUM(exceeds_mcl),0) mcl, COALESCE(SUM(exceeds_benchmark),0) bench, "
            "MAX(sample_date) latest FROM water_quality_results WHERE site_id=?",
            (r["site_id"],)).fetchone()
        sev = _site_severity(agg["det"], agg["mcl"], agg["n"], agg["bench"])
        comps = [c["compound"] for c in conn.execute(
            "SELECT compound FROM water_quality_results WHERE site_id=? AND detected=1 "
            "GROUP BY compound ORDER BY SUM(exceeds_mcl) DESC, SUM(exceeds_benchmark) DESC, "
            "COUNT(*) DESC LIMIT 4", (r["site_id"],)).fetchall()]
        return {"id": r["site_id"], "name": r["site_name"], "county": r["county"],
                "water_body": r["water_body"], "severity": sev,
                "detections": agg["det"], "mcl_exceedances": agg["mcl"],
                "benchmark_exceedances": agg["bench"], "latest_sample": agg["latest"],
                "top_compounds": comps}
    water = _lb(_sorted_by_distance(rows, lat, lng),"water", _water_build)

    # --- Golf courses ---
    rows = conn.execute(
        "SELECT course_key, name, latitude, longitude, county, ownership_class, "
        "ownership_label, acres FROM golf_courses").fetchall()
    golf = _lb(_sorted_by_distance(rows, lat, lng),"golf",
        lambda r, d: {"id": r["course_key"], "name": r["name"], "county": r["county"],
                      "ownership_class": r["ownership_class"], "acres": r["acres"]})

    # --- PFAS sites & Areas of Interest (AOIs flag areas where residential wells
    # may be affected — especially relevant to a homebuyer) ---
    rows = conn.execute(
        "SELECT feature_key, kind, name, latitude, longitude, county, site_type, "
        "residential_wells, hyperlink FROM pfas_features WHERE kind IN ('site','aoi')").fetchall()
    pfas = _lb(_sorted_by_distance(rows, lat, lng),"pfas",
        lambda r, d: {"id": r["feature_key"], "name": r["name"], "county": r["county"],
                      "kind": r["kind"], "site_type": r["site_type"],
                      "residential_wells": r["residential_wells"], "hyperlink": r["hyperlink"]})

    # --- PFAS surface-water sampling ---
    rows = conn.execute(
        "SELECT feature_key, name, latitude, longitude, county, max_ppt, sample_date, props "
        "FROM pfas_features WHERE kind='surface_water'").fetchall()
    def _pfas_water(r, d):
        try:
            p = json.loads(r["props"] or "{}")
        except (TypeError, ValueError):
            p = {}
        return {"id": r["feature_key"], "name": r["name"], "county": r["county"],
                "max_ppt": r["max_ppt"], "sample_date": r["sample_date"],
                "waterbody": p.get("waterbody"), "detected": p.get("detected")}
    pfas_water = _lb(_sorted_by_distance(rows, lat, lng), "pfas_water", _pfas_water)

    # --- Underground storage tanks. Open leaking releases are called out
    # separately and prominently from closed/licensed tanks (the whole point:
    # an old leaking gas station nearby is real information a buyer rarely gets). ---
    def _ust_build(r, d):
        return {"id": r["site_key"], "name": r["facility_name"], "county": r["county"],
                "category": r["category"], "address": r["address"], "city": r["city"],
                "open_release": r["open_release"], "total_release": r["total_release"],
                "classification": r["current_classification"],
                "address_matched": bool(r["address_matched"]),
                "program": r["regulatory_program"]}
    rows = conn.execute(
        "SELECT site_key, facility_name, latitude, longitude, county, category, "
        "address, city, open_release, total_release, current_classification, "
        "address_matched, regulatory_program FROM ust_sites "
        "WHERE category='leaking_open'").fetchall()
    ust_open = _lb(_sorted_by_distance(rows, lat, lng), "ust_open", _ust_build)
    rows = conn.execute(
        "SELECT site_key, facility_name, latitude, longitude, county, category, "
        "address, city, open_release, total_release, current_classification, "
        "address_matched, regulatory_program FROM ust_sites "
        "WHERE category IN ('leaking_closed','licensed')").fetchall()
    ust_other = _lb(_sorted_by_distance(rows, lat, lng), "ust_other", _ust_build)

    # --- Part 201 state cleanup sites. RiskCondition is passed through verbatim
    # (a cleanup-status record, not a measurement) and the land-use-restriction
    # ID join (own dataset only) flags "deed restriction on file". ---
    p201_restr = _p201_restriction_index(conn)

    def _p201_build(r, d):
        rr = p201_restr.get(r["site_id"]) if r["site_id"] else None
        return {"id": r["site_key"], "site_id": r["site_id"], "name": r["site_name"],
                "county": r["county"], "city": r["city"], "address": r["address"],
                "risk_condition": r["risk_condition"],
                "risk_key": _p201_risk_key(r["risk_condition"]),
                "not_assessed": _p201_risk_key(r["risk_condition"]) in _P201_NOT_ASSESSED_PLAIN,
                "contaminants": r["contaminants"], "bea": r["has_bea_or_nom"],
                "restrictions": rr}
    rows = conn.execute(
        "SELECT site_key, site_id, site_name, latitude, longitude, county, city, "
        "address, risk_condition, contaminants, has_bea_or_nom FROM part201_sites "
        "WHERE latitude IS NOT NULL AND longitude IS NOT NULL").fetchall()
    part201 = _lb(_sorted_by_distance(rows, lat, lng), "part201", _p201_build)

    return {"contamination": contam, "tri": tri, "echo": echo, "landfill": landfill,
            "water": water, "golf": golf, "pfas": pfas, "pfas_water": pfas_water,
            "ust_open": ust_open, "ust_other": ust_other, "part201": part201}


def _report_spraying(alat, alng, fips, locate):
    """Spraying programs whose coverage includes this address: statewide programs
    always apply; a county program applies if its point is in this county; other
    scopes are included when within ~25 mi (their point is a representative
    location, not a boundary)."""
    out = []
    for p in spraying_programs.programs_payload().get("programs", []):
        pl, po, scope = p.get("lat"), p.get("lon"), p.get("scope")
        covered, dist = False, None
        if scope == "statewide":
            covered = True
        elif pl is not None and po is not None:
            dist = haversine_mi(alat, alng, pl, po)
            pfips, _ = locate(po, pl)
            if scope == "county" and pfips and pfips == fips:
                covered = True
            elif dist <= 25:
                covered = True
        if covered:
            item = {"layer": "spraying", "id": p.get("id"), "name": p.get("name"),
                    "type": p.get("type"), "scope": scope, "area": p.get("area"),
                    "url": p.get("url"), "lat": pl, "lng": po}
            if dist is not None:
                item["distance_mi"] = round(dist, 1)
                item["direction"] = deg_to_dir16(_bearing_deg(alat, alng, pl, po))
            out.append(item)
    out.sort(key=lambda x: (x.get("scope") != "statewide", x.get("distance_mi") or 0))
    return out


def _report_coal_ash(alat, alng):
    """Coal ash (CCR) sites near this address. These curated sites carry real
    per-facility coordinates, so this is a genuine distance section. Several sit
    on populated waterfronts, so we surface any within ~10 miles (with the 5-mile
    ring count feeding the same 'nearby concerns' framing as the other layers)."""
    pairs = []
    for s in coal_ash_data.sites_payload()["sites"]:
        la, lo = s.get("lat"), s.get("lon")
        if la is None or lo is None:
            continue
        pairs.append((haversine_mi(alat, alng, la, lo), s))
    pairs.sort(key=lambda x: x[0])

    def mk(dist, s):
        return {"layer": "coal_ash", "id": s["id"], "name": s["name"],
                "operator": s["operator"], "county": s["county"],
                "status": s["status"], "status_label": s["status_label"],
                "unlined": s["unlined"], "unit_type_label": s["unit_type_label"],
                "url": s["ccr_url"], "distance_mi": round(dist, 1),
                "direction": deg_to_dir16(_bearing_deg(alat, alng, s["lat"], s["lon"])),
                "lat": s["lat"], "lng": s["lon"]}

    within = [mk(d, s) for d, s in pairs if d <= 10][:8]
    nearest = mk(pairs[0][0], pairs[0][1]) if pairs else None
    rings = {str(k): sum(1 for d, _ in pairs if d <= k) for k in _RINGS_MI}
    return {"within": within, "nearest": nearest, "rings": rings,
            "count_5mi": rings["5"]}


def _report_county_context(conn, fips):
    """County-wide context — describes the WHOLE county, not the parcel."""
    ctx = {}
    # Agricultural pesticide use (latest EPest year) + per-acre + statewide rank.
    yr = conn.execute("SELECT MAX(year) FROM pesticide_use").fetchone()[0]
    ctx["pesticide_year"] = yr
    if yr is not None:
        avg = ("(COALESCE(epest_low_kg,epest_high_kg)+COALESCE(epest_high_kg,epest_low_kg))/2.0")
        totals = conn.execute(
            f"SELECT county_fips, SUM({avg}) kg FROM pesticide_use WHERE year=? "
            "GROUP BY county_fips HAVING kg>0 ORDER BY kg DESC", (yr,)).fetchall()
        rank_by = {r["county_fips"]: i + 1 for i, r in enumerate(totals)}
        kg_by = {r["county_fips"]: r["kg"] for r in totals}
        acres = _cropland_acres_by_fips(conn).get(fips)
        county_lbs = kg_by[fips] * KG_TO_LB if fips in kg_by else None
        ctx["pesticide"] = {
            "total_lbs": round(county_lbs) if county_lbs else None,
            "per_acre_lbs": round(county_lbs / acres, 2)
                            if (county_lbs and acres and acres >= 10000) else None,
            "cropland_acres": round(acres) if acres else None,
            "statewide_rank": rank_by.get(fips), "counties_ranked": len(totals),
            "note": ("EPest estimates AGRICULTURAL use only — golf courses, lawns, "
                     "and other non-agricultural use are excluded from these totals."),
        }
    # Densities: contamination, landfills, TRI totals.
    cd = conn.execute("SELECT COUNT(*) t, COALESCE(SUM(CASE WHEN status_class='npl' "
                      "THEN 1 ELSE 0 END),0) npl FROM contamination_sites WHERE county_fips=?",
                      (fips,)).fetchone()
    ld = conn.execute("SELECT COUNT(*) t, COALESCE(SUM(CASE WHEN category='hazardous' "
                      "THEN 1 ELSE 0 END),0) haz FROM landfill_sites WHERE county_fips=?",
                      (fips,)).fetchone()
    triy = conn.execute("SELECT MAX(year) FROM tri_release").fetchone()[0]
    tri_total = conn.execute(
        "SELECT COALESCE(SUM(rl.total_lbs),0) FROM tri_release rl "
        "JOIN tri_facility f ON f.facility_id=rl.facility_id "
        "WHERE f.county_fips=? AND rl.year=?", (fips, triy)).fetchone()[0]
    tri_count = conn.execute("SELECT COUNT(*) FROM tri_facility WHERE county_fips=?",
                             (fips,)).fetchone()[0]
    ctx["density"] = {
        "contamination_sites": cd["t"], "npl_sites": cd["npl"],
        "landfills": ld["t"], "hazardous_landfills": ld["haz"],
        "tri_facilities": tri_count, "tri_total_lbs": round(tri_total),
        "tri_year": triy}
    return ctx


# Cached point-in-tract index for the air toxics section of the address report.
# Built once from the tract geometries (same "cache until restart" pattern the
# county/watershed locators use; a refresh + restart rebuilds it).
_ATX_INDEX = None


def _atx_index():
    global _ATX_INDEX
    if _ATX_INDEX is not None:
        return _ATX_INDEX
    conn = db()
    try:
        rows = conn.execute(
            "SELECT tract_geoid, county_name, total_risk, sources, pollutants, "
            "hi_respiratory, hi_neurological, hi_immunological, hi_kidney, hi_liver, "
            "geometry FROM airtoxics_tracts").fetchall()
    finally:
        conn.close()
    idx = []
    for r in rows:
        try:
            geom = json.loads(r["geometry"]) if r["geometry"] else None
        except (TypeError, ValueError):
            geom = None
        if not geom:
            continue
        if geom["type"] == "Polygon":
            outer_rings = [geom["coordinates"][0]]
        elif geom["type"] == "MultiPolygon":
            outer_rings = [poly[0] for poly in geom["coordinates"]]
        else:
            continue
        boxed = []
        for ring in outer_rings:
            xs = [p[0] for p in ring]
            ys = [p[1] for p in ring]
            boxed.append((min(xs), min(ys), max(xs), max(ys), ring))
        hi = {organ: r[f"hi_{organ}"] for organ, _lbl in airtoxics_data.HAZARD_ORGANS}
        idx.append((r["tract_geoid"], r["county_name"], r["total_risk"],
                    r["sources"], r["pollutants"], hi, boxed))
    _ATX_INDEX = idx
    return idx


def _report_airtoxics(lat, lng, stats):
    """The air toxics section of the homebuyer report: the modeled cancer risk for
    the census tract containing this point, how it compares to the Michigan and
    national tract averages, and the dominant source category — framed as
    AREA-LEVEL context with EPA's screening caveats, never a property finding."""
    hit = None
    for geoid, cty, total, srcjson, polljson, hi, boxed in _atx_index():
        for (minx, miny, maxx, maxy, ring) in boxed:
            if minx <= lng <= maxx and miny <= lat <= maxy and _pip(lng, lat, ring):
                hit = (geoid, cty, total, srcjson, polljson, hi)
                break
        if hit:
            break
    if not hit:
        return None
    geoid, cty, total, srcjson, polljson, hi = hit
    try:
        sources = json.loads(srcjson or "{}")
    except (TypeError, ValueError):
        sources = {}
    try:
        polls = json.loads(polljson or "[]")
    except (TypeError, ValueError):
        polls = []
    ssum = sum(sources.values()) or 1.0
    src_list = sorted(
        ({"key": k, "label": airtoxics_data.SOURCE_META.get(k, {}).get("label", k),
          "color": airtoxics_data.SOURCE_META.get(k, {}).get("color", "#8a94a3"),
          "gloss": airtoxics_data.SOURCE_META.get(k, {}).get("gloss", ""),
          "risk": round(v, 2), "pct": round(v / ssum * 100)}
         for k, v in sources.items()), key=lambda s: s["risk"], reverse=True)
    dominant = src_list[0] if src_list else None
    mi_avg = stats.get("mi_avg")
    vs_mi = round((total - mi_avg) / mi_avg * 100) if mi_avg else None
    return {
        "tract_geoid": geoid, "county": cty, "total_risk": round(total, 1),
        "mi_avg": mi_avg, "national_avg": stats.get("national_avg"),
        "vs_mi_pct": vs_mi, "dominant": dominant, "sources": src_list,
        "pollutants": polls, "assessment": airtoxics_data.ASSESSMENT_LABEL,
        "caveats": airtoxics_data.CAVEATS,
        "hazard": [{"key": k, "label": lbl, "value": hi.get(k)}
                   for k, lbl in airtoxics_data.HAZARD_ORGANS],
        "hazard_note": airtoxics_data.HAZARD_INDEX_NOTE,
    }


@app.route("/api/address-report", methods=["POST"])
def api_address_report():
    """Homebuyer environmental report for one address. PRIVACY: the address is
    read from the POST body, used only to geocode + build the report, and then
    discarded — never stored, never logged, never echoed into a URL."""
    ip = request.remote_addr or "unknown"
    if not _rate_ok(ip):
        return jsonify({"error": "rate_limited",
                        "message": "Too many lookups from your connection. Please wait "
                        "a few minutes and try again."}), 429
    body = request.get_json(silent=True) or {}
    # Two ways in: a typed address (geocoded), or a map point the user already
    # clicked (lat/lng) — the "what's here?" panel's "full report" link passes the
    # point so nobody re-types a location. Coordinates skip the geocoder entirely.
    lat_in, lng_in = body.get("lat"), body.get("lng")
    is_num = (lambda v: isinstance(v, (int, float)) and not isinstance(v, bool))
    if is_num(lat_in) and is_num(lng_in) and -90 <= lat_in <= 90 and -180 <= lng_in <= 180:
        geo = {"lat": float(lat_in), "lng": float(lng_in),
               "matched": f"Pinned map location ({float(lat_in):.5f}, {float(lng_in):.5f})",
               "source": "map pin"}
        del body
    else:
        address = body.get("address")
        if not isinstance(address, str) or not (3 <= len(address.strip()) <= 250):
            return jsonify({"error": "bad_address",
                            "message": "Please enter a street address, city, and ZIP."}), 400
        geo = _geocode(address)
        del address, body                  # drop the address ASAP; never persisted
        if not geo:
            return jsonify({"error": "geocode_failed",
                            "message": "Couldn't find that address — try including the "
                            "city and ZIP code."}), 422

    lat, lng = geo["lat"], geo["lng"]
    locate = _address_locator()
    fips, county = locate(lng, lat)
    location = {"lat": round(lat, 6), "lng": round(lng, 6),
                "matched_address": geo.get("matched"), "geocoder": geo.get("source"),
                "county": county, "county_fips": fips}
    if not fips:
        return jsonify({"location": location, "in_michigan": False,
                        "message": "This location does not appear to be in Michigan. "
                        "This tool only covers Michigan environmental data.",
                        "disclaimers": _REPORT_DISCLAIMERS}), 200

    conn = db()
    try:
        near = _report_near(conn, lat, lng)
        near["spraying"] = _report_spraying(lat, lng, fips, locate)
        near["coal_ash"] = _report_coal_ash(lat, lng)
        ctx = _report_county_context(conn, fips)

        # --- Monitoring coverage (the "no data != clean" safeguard) ---
        # "No data" must never read as "clean". We surface how well-monitored this
        # location actually is, and warn prominently when it is not.
        water_nearest = near["water"]["nearest"]
        water_nearest_mi = water_nearest["distance_mi"] if water_nearest else None
        contam_nearest = near["contamination"]["nearest"]
        landfill_nearest = near["landfill"]["nearest"]
        contam_mi = contam_nearest["distance_mi"] if contam_nearest else None
        landfill_mi = landfill_nearest["distance_mi"] if landfill_nearest else None
        county_water_sites = conn.execute(
            "SELECT COUNT(*) FROM water_quality_sites WHERE county_fips=?", (fips,)).fetchone()[0]
        county_has_tri = ctx["density"]["tri_facilities"] > 0

        # Water is the primary local-monitoring signal; >10 mi (or a county with
        # ≤1 site) means genuinely limited local water data.
        water_sparse = (water_nearest_mi is None) or (water_nearest_mi > 10) \
            or (county_water_sites <= 1)
        notes = []
        if water_nearest_mi is None:
            notes.append("No water-quality monitoring sites are mapped near this address.")
        elif water_nearest_mi > 10:
            notes.append(f"The nearest water-sampling site is {round(water_nearest_mi)} "
                         "miles away, so local water-quality data is limited.")
        if county_water_sites <= 1:
            notes.append(f"This county has {'no' if county_water_sites == 0 else 'only one'} "
                         "mapped water-monitoring site.")
        if not county_has_tri:
            notes.append("No TRI-reporting industrial facilities are registered in this "
                         "county; facilities below federal reporting thresholds are never "
                         "listed anywhere.")
        if contam_mi is not None and contam_mi > 15:
            notes.append(f"The nearest mapped contamination/Superfund site is "
                         f"{round(contam_mi)} miles away — note that closed and "
                         "pre-regulation sites are not comprehensively mapped.")
        # Overall coverage is sparse when water data is limited, or when the whole
        # neighbourhood is far from any mapped facility of every kind.
        sparse = water_sparse or (
            (contam_mi is None or contam_mi > 25)
            and (landfill_mi is None or landfill_mi > 25)
            and (water_nearest_mi is None or water_nearest_mi > 10))
        coverage = {
            "nearest_water_site_mi": water_nearest_mi,
            "nearest_water_site_name": water_nearest["name"] if water_nearest else None,
            "nearest_contamination_mi": contam_mi,
            "nearest_landfill_mi": landfill_mi,
            "county_water_sites": county_water_sites,
            "county_has_tri": county_has_tri,
            "sparse": sparse, "water_sparse": water_sparse,
            "notes": notes, "warning": None,
        }
        if water_nearest_mi is not None and water_nearest_mi > 10:
            coverage["warning"] = (
                f"Limited local monitoring data — the nearest water-sampling site is "
                f"{round(water_nearest_mi)} miles away. Absence of detections here does "
                f"not mean absence of contamination.")
        elif water_sparse:
            coverage["warning"] = (
                "Limited local monitoring data — few or no water-sampling sites cover "
                "this area. Absence of detections does not mean absence of contamination.")

        # --- Downwind check (prevailing growing-season wind only) ---
        stations = _wind_stations(conn)
        ns = _nearest_station(lat, lng, stations)
        downwind = None
        if ns and ns.get("direction_deg") is not None:
            from_deg = float(ns["direction_deg"])
            upwind = []
            for it in (near["tri"]["within"] + near["landfill"]["within"]):
                b = _bearing_deg(lat, lng, it["lat"], it["lng"])
                diff = abs((b - from_deg + 180) % 360 - 180)
                if diff <= 45:
                    upwind.append({"name": it["name"], "layer": it["layer"],
                                   "distance_mi": it["distance_mi"], "id": it["id"],
                                   "lat": it["lat"], "lng": it["lng"]})
            upwind.sort(key=lambda x: x["distance_mi"])
            downwind = {
                "prevailing_from": deg_to_dir16(from_deg), "from_deg": round(from_deg),
                "station": ns.get("station_name"), "station_mi": ns.get("distance_mi"),
                "upwind": upwind[:6],
                "note": ("Prevailing growing-season (Apr–Sep) wind direction only — "
                         "this is directional context, not a dispersion or plume model."),
            }

        # --- Qualitative rating (bands only; never a number, never safe/clean) ---
        water_near_conc = sum(1 for it in near["water"]["within"]
                              if it.get("severity") in ("exceeds_mcl", "exceeds_benchmark"))
        rank = (ctx.get("pesticide") or {}).get("statewide_rank")
        n_co = (ctx.get("pesticide") or {}).get("counties_ranked") or 83
        cats = {
            "contamination": _band(near["contamination"]["count_5mi"]),
            "industrial": _band(near["tri"]["count_5mi"]),
            "waste": _band(near["landfill"]["count_5mi"]),
            # Water is graded on documented exceedances, but only when there is
            # enough local sampling to say anything — otherwise "insufficient".
            "water": "insufficient" if water_sparse else _band(water_near_conc),
            "pesticides": ("multiple" if (rank and rank <= max(1, n_co // 4))
                           else "some" if (rank and rank <= n_co // 2) else "few"),
        }
        near_total = (near["contamination"]["count_5mi"] + near["tri"]["count_5mi"]
                      + near["landfill"]["count_5mi"] + water_near_conc)
        contam_far = (contam_mi is None or contam_mi > 20)
        # Overall is "insufficient" only when coverage is sparse AND nothing was
        # documented nearby — i.e. we genuinely cannot say either way.
        if sparse and near_total == 0 and contam_far:
            overall = "insufficient"
        else:
            order = {"few": 0, "some": 1, "multiple": 2}
            concrete = [v for v in cats.values() if v != "insufficient"]
            overall = max(concrete, key=lambda v: order[v]) if concrete else "insufficient"
        rating = {
            "overall": overall, "overall_label": _BAND_LABEL[overall],
            "categories": {k: {"band": v, "label": _BAND_LABEL[v]} for k, v in cats.items()},
            "adjacent_note": ("This reflects only what is documented in public "
                              "datasets. Many hazards are not publicly mapped."),
        }

        air_toxics = _report_airtoxics(lat, lng, _airtoxics_stats(conn))

        report = {
            "location": location, "in_michigan": True,
            "near": near, "county_context": ctx, "monitoring": coverage,
            "air_toxics": air_toxics,
            "downwind": downwind, "rating": rating,
            "rings_mi": list(_RINGS_MI),
            "disclaimers": _REPORT_DISCLAIMERS, "sources": _REPORT_SOURCES,
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        }
    finally:
        conn.close()
    return jsonify(report)


# ========================================================================
# "What's here?" — a lightweight look at records near ANY clicked point
# ========================================================================
# A quick-look companion to the full address report: right-click / long-press
# anywhere (empty map included) and see what's within a short radius, grouped by
# category. It REUSES _report_near (same radius queries, same haversine), so the
# counts/distances are identical to the full report — this endpoint just trims to
# a short radius and formats a compact per-category summary. No-location ECHO
# records are already excluded inside _report_near (its ECHO query filters them
# with _echo_is_no_location), so they can never appear here.

_WH_ALLOWED_RADII = (3, 5, 10)   # miles the panel offers
_WH_DEFAULT_RADIUS = 3           # default; aligns with _report_near's 3-mile ring
_WH_CAP = 12                     # max records listed per category (then "+N more")

# (layer key in _report_near) -> (display label, short-subtitle builder). The
# builders read ONLY fields _report_near already put on each item.
def _wh_sub(layer, it):
    if layer == "contamination":
        return "NPL Superfund site" if it.get("npl") else (it.get("status") or "contamination site")
    if layer == "part201":
        base = it.get("risk_condition") or "state cleanup site"
        return base + (" · land use restriction on file" if it.get("restrictions") else "")
    if layer == "ust_open":
        return "open leaking release (Part 213)"
    if layer == "ust_other":
        return "licensed storage tank" if it.get("category") == "licensed" else "closed release"
    if layer == "tri":
        return it.get("sector") or "TRI-reporting facility"
    if layer == "echo":
        tags = []
        if it.get("snc"):
            tags.append("SNC")
        if it.get("hpv"):
            tags.append("CAA HPV")
        base = it.get("compliance_status") or "under enforcement review"
        return f"{base}" + (f" · {', '.join(tags)}" if tags else "")
    if layer == "landfill":
        return it.get("type_label") or it.get("category") or "waste facility"
    if layer == "pfas":
        return "PFAS area of interest" if it.get("kind") == "aoi" else (it.get("site_type") or "PFAS site")
    if layer == "pfas_water":
        return f"max {round(it['max_ppt'])} ppt PFAS" if it.get("max_ppt") else "PFAS surface-water sample"
    if layer == "water":
        return {"exceeds_mcl": "exceeds a drinking-water MCL",
                "exceeds_benchmark": "exceeds an aquatic-life benchmark",
                "detected": "pesticides detected, within limits",
                "tested_no_detect": "tested, none detected",
                "no_data": "monitoring site"}.get(it.get("severity"), "monitoring site")
    if layer == "golf":
        return (f"{it['ownership_class']} golf course" if it.get("ownership_class")
                else "golf course")
    return ""


_WH_CATEGORIES = [
    ("contamination", "Contamination & Superfund sites"),
    ("part201",       "State cleanup sites (EGLE Part 201)"),
    ("ust_open",      "Leaking storage tanks (open releases)"),
    ("pfas",          "PFAS sites & areas of interest"),
    ("tri",           "Industrial toxic releases (TRI)"),
    ("echo",          "Enforcement & compliance (ECHO)"),
    ("landfill",      "Landfills & waste facilities"),
    ("water",         "Water-quality monitoring sites"),
    ("pfas_water",    "PFAS surface-water samples"),
    ("ust_other",     "Other storage tanks (closed / licensed)"),
    ("golf",          "Golf courses"),
]


@app.route("/api/whats-here")
def api_whats_here():
    """Records within a chosen radius (3/5/10 mi) of a clicked point, grouped by
    category and capped per category (then "+N more"). Each empty category carries
    its single nearest record beyond the radius, so an empty-map click is still
    informative. Reuses _report_near (same radius queries) with the radius + cap
    threaded in. No-location ECHO records are excluded at every radius."""
    lat = request.args.get("lat", type=float)
    lng = request.args.get("lng", type=float)
    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        return jsonify({"error": "bad_point"}), 400
    radius = request.args.get("radius", type=int)
    if radius not in _WH_ALLOWED_RADII:
        radius = _WH_DEFAULT_RADIUS

    conn = db()
    try:
        near = _report_near(conn, lat, lng, radius=radius, cap=_WH_CAP)
    finally:
        conn.close()

    categories = []
    total_within = 0
    echo_no_location = 0
    for key, label in _WH_CATEGORIES:
        block = near.get(key) or {}
        within_items = list(block.get("within") or [])   # already <= radius, capped at _WH_CAP
        count_within = block.get("count_within", len(within_items))
        # Belt-and-suspenders: no-location ECHO rows are filtered upstream, but
        # verify here too so a bad coordinate can never leak into the panel.
        if key == "echo":
            before = len(within_items)
            within_items = [it for it in within_items if not it.get("no_location")]
            dropped = before - len(within_items)
            echo_no_location += dropped
            count_within = max(0, count_within - dropped)
        within = [{"name": it["name"], "sub": _wh_sub(key, it),
                   "distance_mi": it["distance_mi"], "direction": it["direction"]}
                  for it in within_items]
        total_within += len(within)
        nearest_beyond = None
        nb = block.get("nearest")
        if not within and nb and nb.get("distance_mi", 0) > radius:
            nearest_beyond = {"name": nb["name"], "sub": _wh_sub(key, nb),
                              "distance_mi": nb["distance_mi"], "direction": nb["direction"]}
        if not within and not nearest_beyond:
            continue                        # category has no records at all — skip it
        rings = block.get("rings") or {}
        categories.append({
            "key": key, "label": label,
            "within": within, "nearest_beyond": nearest_beyond,
            "count_within": count_within,          # true total within the radius
            "count_1mi": rings.get("1", 0),
            "more": max(0, count_within - len(within)),
        })

    return jsonify({
        "lat": lat, "lng": lng, "radius_mi": radius,
        # Only the 3-mi radius lines up with a _report_near ring tier; 5 and 10 are
        # this panel's own wider queries, so the UI must not claim report parity.
        "matches_report_ring": radius == _WH_DEFAULT_RADIUS,
        "allowed_radii": list(_WH_ALLOWED_RADII),
        "categories": categories, "total_within": total_within,
        "any_within": total_within > 0,
        "echo_excluded_no_location": echo_no_location,
    })


# ---------- entrypoint ----------

if __name__ == "__main__":
    from app.config import require_db
    require_db()  # fail fast if the DB wasn't fetched/built (serves empty otherwise)
    print(f" * Michigan Pollution Map serving on http://{HOST}:{PORT}")
    app.run(host=HOST, port=PORT, debug=False)
