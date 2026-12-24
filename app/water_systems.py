"""Drinking water systems map layer: EPA service area polygons, plus a few points.

The layer is EPA's service area polygon for each active community water system
(sab_service_areas, joined on the exact PWSID). Polygons flagged map_exclude are
left out. Most polygons are EPA model estimates, and the layer says so per system.

A system with no polygon at all is drawn as a point ONLY if EPA's coordinate for
it passes every placeholder test below. That is a few dozen systems; the rest
are counted in the coverage figures and not drawn.

About those coordinates: SDWIS holds none. The only location for a system is the one on its
ECHO/FRS facility row, reached through the exact PWSID link the ingest stores in
echo_facilities.matched_sdwa_ids. Most of those coordinates are NOT a surveyed
location: EPA stacks hundreds of systems on one placeholder point per county, or
geocodes the owner's mailing address (a management company two counties away).

So every coordinate is tested, and a system is mapped only when nothing marks
its point as a placeholder. A system that fails is left off the map and counted
in the coverage figures the layer shows - it is never plotted with a warning.

Nothing here matches on a name. The join is PWSID = PWSID. The cities and
counties a system serves are display text; the only use made of county_served
beyond display is the wrong-county test below, against the closed list of 83
Michigan county names.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict

from . import sdwis_plain

from .config import GEOJSON_PATH

# Reasons a coordinate is rejected, in the order they are reported.
REASONS = (
    ("outside_michigan", "falls outside every Michigan county"),
    ("shared_with_system", "identical coordinate to another water system"),
    ("shared_with_facility", "identical coordinate to an unrelated facility at a different address"),
    ("county_centroid", "sits on a county centre point"),
    ("place_centroid", "sits on a city, township or ZIP-area centre point"),
    ("wrong_county", "more than 3 km from any county the system serves"),
)

COUNTY_CENTROID_KM = 0.5
PLACE_CENTROID_KM = 0.1
WRONG_COUNTY_KM = 3.0

# EPA primary source code -> plain words. The EPA label is shown beside it.
SOURCE_PLAIN = {
    "GW": ("ground", "Pumps its own water from groundwater wells."),
    "GU": ("ground", "Pumps its own water from wells that are directly influenced by "
                     "surface water, so it is regulated like a surface water source."),
    "SW": ("surface", "Draws its own water from surface water: a lake or river."),
    "GWP": ("purchased", "Buys treated water from another water system. "
                         "That water comes from groundwater wells."),
    "SWP": ("purchased", "Buys treated water from another water system. "
                         "That water comes from surface water: a lake or river."),
    "GUP": ("purchased", "Buys treated water from another water system. That water comes "
                         "from wells that are directly influenced by surface water."),
}

# EPA compliance status codes that mean a violation is not yet resolved.
UNRESOLVED = ("O", "K")


def _table_exists(cur, name: str) -> bool:
    return cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def available(conn: sqlite3.Connection) -> bool:
    """True only when the database carries the SDWIS ingest AND the ECHO PWSID
    link. A database published before the ingest has neither; the layer then
    reports itself unavailable instead of failing."""
    cur = conn.cursor()
    if not (_table_exists(cur, "sdwis_water_systems") and _table_exists(cur, "sdwis_violations")
            and _table_exists(cur, "echo_facilities")):
        return False
    cols = {r[1] for r in cur.execute("PRAGMA table_info(echo_facilities)")}
    return "matched_sdwa_ids" in cols and "sdwa_ids" in cols


def _km(lng1, lat1, lng2, lat2) -> float:
    return math.hypot((lng1 - lng2) * 111.32 * math.cos(math.radians(lat1)),
                      (lat1 - lat2) * 110.57)


def _norm_county(s: str) -> str:
    s = (s or "").upper().replace(".", "").replace("SAINT ", "ST ")
    return re.sub(r"\s+COUNTY$", "", s).strip()


def _county_centres() -> list:
    """(lng, lat) of each county's area centroid and bounding-box centre."""
    try:
        gj = json.loads(GEOJSON_PATH.read_text(encoding="utf-8"))
    except OSError:
        return []
    out = []
    for feat in gj.get("features", []):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        rings = coords[:1] if geom.get("type") == "Polygon" else [p[0] for p in coords if p]
        area = cx = cy = 0.0
        xs, ys = [], []
        for ring in rings:
            for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
                c = x1 * y2 - x2 * y1
                area += c
                cx += (x1 + x2) * c
                cy += (y1 + y2) * c
            xs += [p[0] for p in ring]
            ys += [p[1] for p in ring]
        if area:
            out.append((cx / (3 * area), cy / (3 * area)))
        if xs:
            out.append(((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2))
    return out


def _street_number(street) -> str:
    """Leading house number of a real street address, else ''. A PO box, a blank
    or 'UNKNOWN' is not an address a point can be geocoded to."""
    m = re.match(r"\s*(\d+)\s+\S", street or "")
    return m.group(1) if m and not re.match(r"\s*P\.?\s*O\.?\s*BOX", street or "", re.I) else ""


def _near_served_county(locate, lng, lat, served: set) -> bool:
    """Is the point in, or within WRONG_COUNTY_KM of, a county the system serves?
    The tolerance keeps towns that straddle a county line."""
    dlat = WRONG_COUNTY_KM / 110.57
    dlng = WRONG_COUNTY_KM / (111.32 * math.cos(math.radians(lat)))
    for fx, fy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1),
                   (.7, .7), (.7, -.7), (-.7, .7), (-.7, -.7)):
        name = locate(lng + fx * dlng, lat + fy * dlat)[1]
        if name and _norm_county(name) in served:
            return True
    return False


def build(conn: sqlite3.Connection) -> dict:
    """Classify every active community water system's coordinate and return the
    mappable points plus the coverage counts. Callers cache the result."""
    from .data_loader import _build_county_locator   # lazy: heavy module

    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    systems = {r["pwsid"]: r for r in cur.execute(
        "SELECT pwsid, pws_name, population_served_count, service_connections_count, "
        "primary_source_code, is_tribal FROM sdwis_water_systems "
        "WHERE pws_type_code='CWS' AND pws_activity_code='A'")}

    # Every located ECHO row, piled by exact coordinate.
    piles = defaultdict(list)
    rows_for = defaultdict(list)
    for r in cur.execute(
            "SELECT registry_id, street, latitude, longitude, sdwa_ids, matched_sdwa_ids "
            "FROM echo_facilities WHERE latitude IS NOT NULL AND longitude IS NOT NULL"):
        piles[(r["latitude"], r["longitude"])].append(r)
        for p in (r["matched_sdwa_ids"] or "").split():
            if p in systems:
                rows_for[p].append(r)

    served = defaultdict(set)
    places = defaultdict(list)
    for r in cur.execute("SELECT pwsid, county_served FROM sdwis_geographic_areas "
                         "WHERE county_served IS NOT NULL"):
        if r["pwsid"] in systems:
            for part in r["county_served"].split(","):   # one row reads "KALAMAZOO,SCHOOLCRAFT"
                served[r["pwsid"]].add(_norm_county(part))
    if _table_exists(cur, "places"):
        for r in cur.execute("SELECT lat, lng FROM places WHERE lat IS NOT NULL AND lng IS NOT NULL"):
            places[(round(r["lat"], 1), round(r["lng"], 1))].append((r["lng"], r["lat"]))

    viol = {r["pwsid"]: r for r in cur.execute(
        "SELECT pwsid, SUM(is_health_based_ind='Y') AS hb, "
        "SUM(is_health_based_ind='Y' AND compliance_status_code IN ('O','K')) AS hb_open, "
        "SUM(is_health_based_ind IS NOT 'Y') AS other FROM sdwis_violations GROUP BY pwsid")}

    locate = _build_county_locator()
    centres = _county_centres()
    tally = {k: 0 for k, _ in REASONS}        # every reason a point trips
    first = {k: 0 for k, _ in REASONS}        # the first reason only (sums to excluded)
    no_coord = 0
    pts = []
    for pwsid, s in systems.items():
        rows = rows_for.get(pwsid, [])
        if len(rows) != 1:                    # none, or an ambiguous pair
            no_coord += 1
            continue
        e = rows[0]
        lat, lng = e["latitude"], e["longitude"]
        why = []
        if not locate(lng, lat)[0]:
            why.append("outside_michigan")
        others = [o for o in piles[(lat, lng)] if o["registry_id"] != e["registry_id"]]
        if len((e["sdwa_ids"] or "").split()) > 1 or any(o["sdwa_ids"] for o in others):
            why.append("shared_with_system")
        elif others:
            mine = _street_number(e["street"])
            if not mine or any(_street_number(o["street"]) != mine for o in others):
                why.append("shared_with_facility")
        if any(_km(lng, lat, x, y) < COUNTY_CENTROID_KM for x, y in centres):
            why.append("county_centroid")
        cell = (round(lat, 1), round(lng, 1))
        if any(_km(lng, lat, x, y) < PLACE_CENTROID_KM
               for dy in (-.1, 0, .1) for dx in (-.1, 0, .1)
               for x, y in places.get((round(cell[0] + dy, 1), round(cell[1] + dx, 1)), ())):
            why.append("place_centroid")
        if served[pwsid] and "outside_michigan" not in why \
                and not _near_served_county(locate, lng, lat, served[pwsid]):
            why.append("wrong_county")
        if why:
            for k in why:
                tally[k] += 1
            first[why[0]] += 1
            continue
        v = viol.get(pwsid)
        pts.append({
            "pwsid": pwsid, "name": s["pws_name"], "lat": lat, "lng": lng,
            "pop": s["population_served_count"],
            "src": SOURCE_PLAIN.get(s["primary_source_code"], ("unknown", ""))[0],
            "hb": (v["hb"] if v else 0) or 0,
            "hb_open": (v["hb_open"] if v else 0) or 0,
            "other": (v["other"] if v else 0) or 0,
        })

    # Why the other system types are not on the map at all.
    other_types = {}
    for code in ("NTNCWS", "TNCWS"):
        ids = {r[0] for r in cur.execute(
            "SELECT pwsid FROM sdwis_water_systems WHERE pws_type_code=? AND pws_activity_code='A'",
            (code,))}
        located = set()
        for r in cur.execute("SELECT matched_sdwa_ids FROM echo_facilities "
                             "WHERE matched_sdwa_ids IS NOT NULL AND latitude IS NOT NULL"):
            located.update(p for p in r[0].split() if p in ids)
        other_types[code] = {"active": len(ids), "with_coordinate": len(located)}

    total_active = cur.execute(
        "SELECT COUNT(*) FROM sdwis_water_systems WHERE pws_activity_code='A'").fetchone()[0]
    pop_all = sum(s["population_served_count"] or 0 for s in systems.values())
    with_coord = len(systems) - no_coord
    coverage = {
        "active_systems_all_types": total_active,
        "community_active": len(systems),
        "community_with_coordinate": with_coord,
        "community_no_coordinate": no_coord,
        "community_mapped": len(pts),
        "community_excluded": with_coord - len(pts),
        "excluded_by_first_reason": [{"key": k, "label": lbl, "n": first[k]} for k, lbl in REASONS],
        "tripped_each_check": [{"key": k, "label": lbl, "n": tally[k]} for k, lbl in REASONS],
        "population_mapped": sum(p["pop"] or 0 for p in pts),
        "population_all_community": pop_all,
        "non_transient": other_types["NTNCWS"],
        "transient": other_types["TNCWS"],
        "mapped_with_unresolved_health": sum(1 for p in pts if p["hb_open"]),
        "mapped_with_past_health": sum(1 for p in pts if p["hb"] and not p["hb_open"]),
    }
    return {"available": True, "systems": pts, "coverage": coverage}


def has_boundaries(conn: sqlite3.Connection) -> bool:
    return _table_exists(conn.cursor(), "sab_service_areas")


def layer(conn: sqlite3.Connection) -> dict:
    """The whole map layer: usable service area polygons for active community
    systems, the location-only points, and the counts of what is not drawn."""
    base = build(conn)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    viol = {r["pwsid"]: r for r in cur.execute(
        "SELECT pwsid, SUM(is_health_based_ind='Y') AS hb, "
        "SUM(is_health_based_ind='Y' AND compliance_status_code IN ('O','K')) AS hb_open "
        "FROM sdwis_violations GROUP BY pwsid")}
    areas = []
    n_active_poly = 0
    for r in cur.execute(
            "SELECT s.pwsid, s.pws_name, s.population_served_count, s.primary_source_code, "
            "       a.symbology_field, a.geometry_geojson, a.map_exclude, a.epa_area_sqkm, "
            "       a.min_lng, a.min_lat, a.max_lng, a.max_lat "
            "FROM sab_service_areas a JOIN sdwis_water_systems s ON s.pwsid = a.pwsid "
            "WHERE s.pws_type_code='CWS' AND s.pws_activity_code='A' "
            "ORDER BY a.epa_area_sqkm DESC"):          # big first, so small ones draw on top
        n_active_poly += 1
        if r["map_exclude"] or not r["geometry_geojson"]:
            continue
        v = viol.get(r["pwsid"])
        areas.append({
            "pwsid": r["pwsid"], "name": r["pws_name"], "pop": r["population_served_count"],
            # 'm' = EPA model estimate; 's' = system sourced. Anything else is
            # treated as an estimate on the map; the popup shows EPA's own words.
            "sym": "s" if r["symbology_field"] == "System Sourced" else "m",
            "hb": (v["hb"] if v else 0) or 0,
            "hb_open": (v["hb_open"] if v else 0) or 0,
            "km2": round(r["epa_area_sqkm"] or 0, 3),
            "bbox": [r["min_lng"], r["min_lat"], r["max_lng"], r["max_lat"]],
            "geom": json.loads(r["geometry_geojson"]),
        })
    with_any_polygon = {r[0] for r in cur.execute("SELECT pwsid FROM sab_service_areas")}
    points = [p for p in base["systems"] if p["pwsid"] not in with_any_polygon]
    missing = cur.execute("SELECT COUNT(*) FROM sab_missing_active_cws").fetchone()[0]
    tol = cur.execute("SELECT MAX(simplify_tolerance_m), MAX(simplify_max_deviation_m) "
                      "FROM sab_service_areas").fetchone()
    c = base["coverage"]
    coverage = {
        "active_systems_all_types": c["active_systems_all_types"],
        "community_active": c["community_active"],
        "areas_drawn": len(areas),
        "areas_modeled": sum(1 for a in areas if a["sym"] == "m"),
        "areas_sourced": sum(1 for a in areas if a["sym"] == "s"),
        "areas_excluded": n_active_poly - len(areas),
        "no_boundary": missing,
        "location_only": len(points),
        "not_drawn_at_all": missing - len(points),
        "population_drawn": sum(a["pop"] or 0 for a in areas),
        "population_all_community": c["population_all_community"],
        "unresolved_health_drawn": sum(1 for a in areas if a["hb_open"])
                                   + sum(1 for p in points if p["hb_open"]),
        "simplify_tolerance_m": tol[0], "simplify_max_deviation_m": tol[1],
        "non_transient": c["non_transient"], "transient": c["transient"],
    }
    return {"available": True, "areas": areas, "points": points, "coverage": coverage}


def _boundary(cur, pwsid: str):
    """How EPA made this system's boundary, in EPA's own words (verbatim)."""
    if not _table_exists(cur, "sab_service_areas"):
        return None
    r = cur.execute(
        "SELECT symbology_field, model_method, modification_method, feature_type, data_source, "
        "original_data_provider, data_provider_type, verification_status, confirmed, "
        "geometry_status, simplify_tolerance_m, epa_area_sqkm, map_exclude, map_exclude_reason, "
        "source_edit_date FROM sab_service_areas WHERE pwsid=?", (pwsid,)).fetchone()
    return dict(r) if r else None


def _ref(cur) -> dict:
    """EPA's code descriptions. Two EPA tables are read: Envirofacts' first, then
    ECHO's on top, because ECHO's is complete and spells names out. A code is
    'undescribed' only when neither has it."""
    types = ("('VIOLATION_CODE','CONTAMINANT_CODE','VIOLATION_CATEGORY_CODE','RULE_CODE',"
             "'DRINKING_WATER_RULE_CODE','COMPLIANCE_STATUS_CODE','PRIMARY_SOURCE_CODE','OWNER_TYPE_CODE')")
    out = defaultdict(dict)
    tables = ["sdwis_ref_codes"]
    if _table_exists(cur, "sdwa_ref_codes_echo"):
        tables.append("sdwa_ref_codes_echo")
    for i, table in enumerate(tables):
        for t, c, d in cur.execute(
                f"SELECT value_type, value_code, value_description FROM {table} WHERE value_type IN {types}"):
            d = (d or "").strip()
            # ECHO's rule names replace Envirofacts' abbreviations (SWTR, LCR);
            # the two-step abbreviation lookup below is then not needed.
            if d and not (i == 1 and t in ("COMPLIANCE_STATUS_CODE", "PRIMARY_SOURCE_CODE", "OWNER_TYPE_CODE")
                          and c in out[t]):
                out[t][c] = d
    return out


def _coded(ref: dict, kind: str, code):
    """A code with EPA's description, or described: None when EPA publishes none.
    Never a description of our own."""
    if code is None or code == "":
        return None
    return {"code": code, "described": ref[kind].get(code) or None}


def detail(conn: sqlite3.Connection, pwsid: str):
    """Everything the popup shows for one system, or None if unknown."""
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    s = cur.execute("SELECT * FROM sdwis_water_systems WHERE pwsid=?", (pwsid,)).fetchone()
    if s is None:
        return None
    ref = _ref(cur)

    cities, counties = [], []
    for r in cur.execute("SELECT city_served, county_served FROM sdwis_geographic_areas "
                         "WHERE pwsid=? ORDER BY rowid", (pwsid,)):
        for val, bucket in ((r["city_served"], cities), (r["county_served"], counties)):
            val = (val or "").strip()
            if val and val not in bucket:
                bucket.append(val)

    code = s["primary_source_code"]
    kind, plain = SOURCE_PLAIN.get(code, ("unknown", ""))

    groups = {}
    paperwork = defaultdict(int)
    hb = hb_open = other = 0
    first_date = last_date = None
    for v in cur.execute(
            "SELECT violation_code, violation_category_code, is_health_based_ind, contaminant_code, "
            "rule_code, compliance_status_code, compl_per_begin_date, rtc_date, "
            "viol_measure, unit_of_measure, state_mcl "
            "FROM sdwis_violations WHERE pwsid=?", (pwsid,)):
        d = v["compl_per_begin_date"]
        if d and d >= "1974":
            first_date = d if first_date is None or d < first_date else first_date
            last_date = d if last_date is None or d > last_date else last_date
        if v["is_health_based_ind"] != "Y":
            other += 1
            paperwork[v["violation_code"]] += 1
            continue
        hb += 1
        open_ = v["compliance_status_code"] in UNRESOLVED
        hb_open += open_
        key = (v["contaminant_code"], v["violation_code"], v["rule_code"])
        g = groups.get(key)
        if g is None:
            rule = ref["RULE_CODE"].get(v["rule_code"] or "")
            is_limit = v["violation_category_code"] in sdwis_plain.LIMIT_CATEGORIES
            g = groups[key] = {
                # What went wrong in plain words, from EPA's documentation, or
                # None when no sourced explanation exists for these codes.
                "plain": sdwis_plain.explain(v["violation_code"], v["contaminant_code"],
                                             v["rule_code"], v["violation_category_code"]),
                "is_limit": is_limit, "_levels": [],
                "contaminant": _coded(ref, "CONTAMINANT_CODE", v["contaminant_code"]),
                "violation": _coded(ref, "VIOLATION_CODE", v["violation_code"]),
                "category": _coded(ref, "VIOLATION_CATEGORY_CODE", v["violation_category_code"]),
                # EPA's own rule name, e.g. code 350 -> LCR -> Lead and Copper Rule.
                "rule": (ref["DRINKING_WATER_RULE_CODE"].get(rule) or rule or None) if rule else None,
                "n": 0, "unresolved": 0, "first": None, "last": None,
                "last_resolved": None, "unresolved_status": [],
            }
        g["n"] += 1
        if g["is_limit"]:
            g["_levels"].append((v["viol_measure"], v["unit_of_measure"], v["state_mcl"]))
        if d and d >= "1974":
            g["first"] = d if g["first"] is None or d < g["first"] else g["first"]
            g["last"] = d if g["last"] is None or d > g["last"] else g["last"]
        if open_:
            g["unresolved"] += 1
            label = ref["COMPLIANCE_STATUS_CODE"].get(v["compliance_status_code"]) or v["compliance_status_code"]
            if label not in g["unresolved_status"]:
                g["unresolved_status"].append(label)
        elif v["rtc_date"] and (g["last_resolved"] is None or v["rtc_date"] > g["last_resolved"]):
            g["last_resolved"] = v["rtc_date"]

    for g in groups.values():
        # Measured level and limit, only where EPA's record carries them.
        g["level"] = sdwis_plain.level(g.pop("_levels")) if g["is_limit"] else None
    # Unresolved first, then most recent.
    health = sorted(groups.values(), key=lambda g: g["last"] or "", reverse=True)
    health.sort(key=lambda g: g["unresolved"] == 0)
    top_paper = sorted(paperwork.items(), key=lambda kv: -kv[1])[:4]

    return {
        "pwsid": pwsid,
        "name": s["pws_name"],
        "active": s["pws_activity_code"] == "A",
        "is_tribal": bool(s["is_tribal"]),
        "cities_served": cities,
        "counties_served": counties,
        "population": s["population_served_count"],
        "connections": s["service_connections_count"],
        "source": {"code": code, "kind": kind, "plain": plain,
                   "epa_label": ref["PRIMARY_SOURCE_CODE"].get(code or "") or None},
        "owner": ref["OWNER_TYPE_CODE"].get(s["owner_type_code"] or "") or None,
        "wholesaler": s["is_wholesaler_ind"] == "Y",
        "boundary": _boundary(cur, pwsid),
        "violations": {
            "total": hb + other, "health": hb, "health_unresolved": hb_open, "other": other,
            "first": first_date, "last": last_date,
            "health_groups": health,
            "other_top": [{"violation": _coded(ref, "VIOLATION_CODE", c), "n": n,
                           "plain": sdwis_plain.violation_plain(c)} for c, n in top_paper],
        },
    }
