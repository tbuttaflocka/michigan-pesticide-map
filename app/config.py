"""Configuration constants for the Michigan Pesticide Heat Map app."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"


def _load_dotenv(path: Path) -> None:
    """Minimal, dependency-free .env loader.

    Reads KEY=VALUE lines from a .env file at the project root and puts them in
    the process environment. Secrets (e.g. NASS_API_KEY) live there — the file
    is gitignored — instead of being hardcoded into tracked source. Real
    environment variables always win, so `.env` never overrides them.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, val)


_load_dotenv(BASE_DIR / ".env")
DB_PATH = DATA_DIR / "michigan_pesticides.sqlite"
GEOJSON_PATH = DATA_DIR / "michigan_counties.geojson"

MICHIGAN_STATE_FIPS = "26"

# USGS NAWQA EPest county-level files.
#
# 1992-2012 — finalized, one TXT file per year at the legacy "PesticideUseEstimates"
# directory.
# 2013-2017 — finalized v2.0 bundle published via ScienceBase DOI 10.5066/P9F2SRYH.
# 2018      — preliminary release, DOI 10.5066/P920L09S.
# 2019      — preliminary release, DOI 10.5066/P9EDTHQL.
# 2020-2022 — USGS plans to publish final estimates in 2026; not yet available.
USGS_BASE = "https://water.usgs.gov/nawqa/pnsp/usage/maps/county-level/PesticideUseEstimates"
USGS_YEARS = list(range(1992, 2013))

# Each entry is (label, source_url, ScienceBase file-get URL, local filename).
USGS_SCIENCEBASE_DATASETS = [
    (
        "2013-2017 (finalized v2.0)",
        "https://doi.org/10.5066/P9F2SRYH",
        "https://www.sciencebase.gov/catalog/file/get/5e95c12282ce172707f2524e"
        "?f=__disk__62%2F83%2Fd3%2F6283d3501f1028b1ccc3976ea2e6de848bc2fef8",
        "EPest_county_estimates_2013_2017_v2.txt",
    ),
    (
        "2018 (preliminary)",
        "https://doi.org/10.5066/P920L09S",
        "https://www.sciencebase.gov/catalog/file/get/6081a706d34e8564d686618e"
        "?f=__disk__58%2F6a%2Fed%2F586aed9a844eac0174a0600c8a7293ec4cda0265",
        "EPest_county_estimates_2018.txt",
    ),
    (
        "2019 (preliminary)",
        "https://doi.org/10.5066/P9EDTHQL",
        "https://www.sciencebase.gov/catalog/file/get/6081a924d34e8564d68661a1"
        "?f=__disk__08%2F42%2Fcd%2F0842cdac3a7d8b5056645a4dc08d1da96ad4e0b7",
        "EPest_county_estimates_2019.txt",
    ),
]

# ---- USGS state-level pesticide use by MAJOR CROP or CROP GROUP ----
# "Estimated annual agricultural pesticide use by major crop or crop group for
# states of the conterminous United States, 1992-2019" (DOI 10.5066/P900FZ6Y,
# ScienceBase item 6081ae7cd34e8564d6866222, CC0). Same Thelin & Stone / Baker
# & Stone EPest methodology as the county files above, but aggregated to
# STATE x compound x year, with one column per crop group. The EPest-LOW and
# EPest-HIGH estimates ship as two separate wide-format tab-delimited files.
USGS_CROP_USE_DOI = "https://doi.org/10.5066/P900FZ6Y"
USGS_CROP_USE_ITEM = "6081ae7cd34e8564d6866222"
# {estimate: (ScienceBase file-get URL, local filename)}
USGS_CROP_USE_FILES = {
    "low": (
        "https://www.sciencebase.gov/catalog/file/get/6081ae7cd34e8564d6866222"
        "?f=__disk__40%2F88%2F9c%2F40889cb98036f6e8c479a6a8fc656923843dc6ba",
        "LowEstimate_AgPestUsebyCropGroup92to19.txt",
    ),
    "high": (
        "https://www.sciencebase.gov/catalog/file/get/6081ae7cd34e8564d6866222"
        "?f=__disk__57%2F0f%2F3a%2F570f3a82a4fdd00693e4486ba62f9ac943ad539e",
        "HighEstimate_AgPestUsebyCropGroup92to19.txt",
    ),
}
# The 10 crop-group value columns in each file, in the published header order.
USGS_CROP_GROUPS = [
    "Corn", "Soybeans", "Wheat", "Cotton", "Vegetables_and_fruit", "Rice",
    "Orchards_and_grapes", "Alfalfa", "Pasture_and_hay", "Other_crops",
]

# Plotly counties GeoJSON (TIGER/Line derived)
COUNTIES_GEOJSON_URL = (
    "https://raw.githubusercontent.com/plotly/datasets/master/geojson-counties-fips.json"
)

# ---- US Census TIGER Gazetteer (places / county subdivisions / ZCTAs) ----
# Tiny, stable, pipe-delimited text tables of every place, county subdivision
# (township), and ZIP-code tabulation area, each with a name, an internal point
# (lat/lng guaranteed inside the polygon), and land area. No API key. These
# power the search box's city / village / township / CDP / ZIP lookup — loaded
# once into the `places` table, never queried live per keystroke. Michigan is
# state FIPS 26: the place + cousub files are per-state; ZCTAs are national only
# (filtered to MI at load time). Cousub GEOIDs embed the county FIPS (chars 0-4),
# so a township's parent county is exact; place/ZCTA counties are resolved by
# point-in-polygon against the county boundaries.
CENSUS_GAZ_YEAR = 2025
CENSUS_GAZ_BASE = ("https://www2.census.gov/geo/docs/maps-data/data/gazetteer/"
                   f"{CENSUS_GAZ_YEAR}_Gazetteer")
CENSUS_GAZ_PLACE_URL = f"{CENSUS_GAZ_BASE}/{CENSUS_GAZ_YEAR}_gaz_place_26.txt"
CENSUS_GAZ_COUSUB_URL = f"{CENSUS_GAZ_BASE}/{CENSUS_GAZ_YEAR}_gaz_cousubs_26.txt"
CENSUS_GAZ_ZCTA_URL = f"{CENSUS_GAZ_BASE}/{CENSUS_GAZ_YEAR}_Gaz_zcta_national.zip"
CENSUS_GAZ_CACHE_DIR = DATA_DIR / "gazetteer"

# Optional USDA NASS Quick Stats — set NASS_API_KEY env var to enable
NASS_API_KEY = os.environ.get("NASS_API_KEY", "").strip()
NASS_API_URL = "https://quickstats.nass.usda.gov/api/api_GET/"

# EPA CAMD / Clean Air Markets (CAMPD) API key — free from api.data.gov (register
# via epa.gov/power-sector/cam-api-portal). Powers the power_plant_emissions
# source. Loaders that need it skip cleanly when it is unset.
CAMD_API_KEY = os.environ.get("CAMD_API_KEY", "").strip()
# U.S. EIA Open Data API key — free from eia.gov/opendata. Powers the EIA Form
# 860 power_plants inventory source.
EIA_API_KEY = os.environ.get("EIA_API_KEY", "").strip()
# CARTO basemap API key — free from carto.com/basemaps/apikey. As of Aug 2026
# CARTO watermarks keyless basemap tiles ("API KEY REQUIRED"); the key removes
# it. Served to the frontend at runtime via a <meta> tag (templates/index.html),
# not hardcoded in app.js — the CSP forbids inline scripts. This is a public,
# domain-restrictable key, not a server secret.
CARTO_API_KEY = os.environ.get("CARTO_API_KEY", "").strip()

# ---- Power plants: EPA CAMD (CAMPD) emissions + EIA-860 inventory ----
# CAMD "easey" API: facilities (ORIS-keyed), facility attributes (lat/lon, county,
# controls, operating status — NOT on the emissions rows), and annual apportioned
# emissions (CEMS SO2/NOx/CO2 under 40 CFR Part 75). Emissions require a `year`;
# attributes are paginated (page/perPage 1-500). SO2/NOx/CO2 reporting began 1995
# for the largest coal EGUs and 2000 for the remaining fossil EGUs.
CAMD_BASE = "https://api.epa.gov/easey"
CAMD_FACILITIES_URL = CAMD_BASE + "/facilities-mgmt/facilities"
CAMD_FAC_ATTRIBUTES_URL = CAMD_BASE + "/facilities-mgmt/facilities/attributes"
CAMD_EMISSIONS_ANNUAL_URL = CAMD_BASE + "/streaming-services/emissions/apportioned/annual"
CAMD_EMISSIONS_START_YEAR = 1995
# EIA Form 860 generator inventory (from EIA-860M) via EIA API v2. plantid = the
# EIA Plant Code = EPA ORIS code (the exact CAMD join key). Latest monthly
# snapshot only (the loader resolves the newest period).
EIA_OGC_URL = "https://api.eia.gov/v2/electricity/operating-generator-capacity/data/"
EIA_STATE = "MI"

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8080"))

# The prebuilt SQLite database is not committed to git (it outgrew GitHub's
# size limits); it is fetched from a Release asset by scripts/fetch_db.py. A
# missing DB path would make sqlite3 silently create an EMPTY database and the
# app would boot serving no data — worse than a clear error. Entry points call
# require_db() to fail fast with instructions instead.
DB_MIN_BYTES = 50 * 1024 * 1024  # sanity floor; the real DB is ~90 MB and grows


def db_is_present() -> bool:
    """True only if the database exists AND is plausibly complete (not truncated)."""
    try:
        return DB_PATH.exists() and DB_PATH.stat().st_size >= DB_MIN_BYTES
    except OSError:
        return False


def require_db() -> None:
    """Abort with a helpful message if the database is missing or truncated."""
    if db_is_present():
        return
    import sys
    size = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    print(
        "\nERROR: the pesticide database is missing or incomplete.\n"
        f"  path: {DB_PATH}\n"
        f"  size: {size:,} bytes (need >= {DB_MIN_BYTES:,})\n\n"
        "It is no longer committed to git. Fetch the prebuilt copy with:\n"
        "  python scripts/fetch_db.py --if-missing\n\n"
        "Or rebuild it from source datasets with:\n"
        "  python -m app.data_loader\n",
        file=sys.stderr,
    )
    sys.exit(1)

# ---- Water Quality Portal (USGS/EPA) ----
WQP_BASE = "https://www.waterqualitydata.us/data"
WQP_STATION_URL = (
    f"{WQP_BASE}/Station/search?"
    "statecode=US%3A26&characteristicType=Organics%2C%20Pesticide&mimeType=csv"
)
WQP_RESULT_URL = (
    f"{WQP_BASE}/Result/search?"
    "statecode=US%3A26&characteristicType=Organics%2C%20Pesticide"
    "&mimeType=csv&dataProfile=resultPhysChem"
)

# ---- EPA Superfund NPL sites (ArcGIS Feature Service) ----
# NOTE: EPA's ArcGIS org id changed from the one in older docs
# (cJ9YHowT8TkDC48t) to cJ9YHowT8TU7DUyn, and the STATE field stores full
# names ("Michigan"), not the "MI" abbreviation. ~90 MI sites (66 active NPL,
# 22 deleted, 2 proposed) with coordinates + HRS score + status.
EPA_NPL_QUERY = (
    "https://services.arcgis.com/cJ9YHowT8TU7DUyn/arcgis/rest/services/"
    "Superfund_National_Priorities_List_(NPL)_Sites_with_Status_Information/"
    "FeatureServer/0/query?where=State%3D%27Michigan%27&outFields="
    "Site_Name,Site_EPA_ID,Site_Score,City,County,Status,Latitude,Longitude,"
    "Proposed_Date,Listing_Date,Deletion_Date,Site_Listing_Narrative"
    "&returnGeometry=false&outSR=4326&f=json"
)
EPA_SITE_PROFILE = (
    "https://cumulis.epa.gov/supercpad/SiteProfiles/index.cfm"
    "?fuseaction=second.cleanup&id={epa_id}"
)

# ---- EPA Toxics Release Inventory (TRI) via Envirofacts ----
# The `mv_tri_basic_download` materialized view is a fully denormalized, flat
# per-facility/chemical/year row carrying county, lat/lng, primary NAICS + a
# plain-language "industry sector" label, PFAS/carcinogen flags, and every
# release pathway broken out (5.1 fugitive air, 5.2 stack air, 5.3 water,
# 5.4 underground, 5.5.x land). No API key required. Filter columns are `st`
# (2-letter state) and `year`. One filtered CSV per year (~3k MI rows/yr).
TRI_MV_URL = ("https://data.epa.gov/efservice/mv_tri_basic_download/"
              "st/{state}/year/{year}/CSV")
TRI_STATE_ABBR = "MI"
TRI_START_YEAR = 2013          # pull >= 10 years so trends have depth
TRI_END_YEAR = 2025            # probe downward from here; skip empty years
TRI_CACHE_DIR = DATA_DIR / "tri"

# ---- Michigan EGLE Materials Management Open Data (ArcGIS MapServer) ----
# Solid-waste + hazardous-waste facility layers published by EGLE. We use two:
#   * Layer 6 — Part 115 Solid Waste Landfills (Type II municipal + Type III
#     industrial / C&D / coal-ash). NOTE: this open-data layer only carries
#     currently ACTIVE / accepting licensed facilities — closed / post-closure /
#     pre-regulation landfills are NOT in it (see app/landfill_data.py).
#   * Layer 7 — Part 111 Treatment, Storage & Disposal Facilities (hazardous
#     waste, e.g. Wayne Disposal). We keep only disposal-capable TSDFs (a
#     FacilityType containing "D") — the actual hazardous-waste land-disposal
#     sites — not the many storage/treatment-only generator locations.
# Coordinates come back as WGS84 (latdeccord/longdeccord strings on L6,
# Latitude/Longitude doubles on L7).
EGLE_MMD_BASE = ("https://gisagoegle.state.mi.us/arcgis/rest/services/"
                 "EGLE/MmdOpenData/MapServer")
EGLE_LANDFILL_QUERY = (
    EGLE_MMD_BASE + "/6/query?where=1%3D1&outFields=*&returnGeometry=false&f=json"
)
EGLE_TSDF_QUERY = (
    EGLE_MMD_BASE + "/7/query?where=1%3D1&outFields=*&returnGeometry=false&f=json"
)
# EGLE FOIA — monitoring RESULTS (groundwater/air/leachate) are not published as
# open data and must be requested here. FOIA_URL is EGLE's procedures/summary
# page; SUBMIT_URL is the EGLE FOIA Request Center portal (GovQA) where a request
# is actually filed. Both verified live from michigan.gov/egle/contact/foia.
EGLE_FOIA_URL = "https://www.michigan.gov/egle/contact/foia/summary"
EGLE_FOIA_SUBMIT_URL = "https://michiganegle.govqa.us/WEBAPP/_rs/SupportHome.aspx"

# ---- EPA ECHO enforcement & compliance (All-Data REST web service) ----
# ECHO's "Facility Search - All Data" service, filtered server-side to Michigan.
# We use the recommended REST pattern rather than the 392 MB national bulk
# "ECHO Exporter" zip: get_facilities builds the MI query (and returns summary
# counts + a QueryID), then get_download streams the whole result set as ONE CSV
# with only the columns we ask for (a few MB, no row-by-row pagination). The
# metadata service is the authoritative field dictionary — the loader reads it
# at run time to resolve every column name below to its numeric ColumnID (for the
# request) and its CSV ObjectName (for parsing), so NO column id/name is hardcoded
# and a name that ever disappears fails the load loudly instead of silently.
# NOTE: ECHO refreshes weekly EXCEPT SDWA (quarterly), and lags the underlying
# source databases by up to three months; compliance history is the trailing
# 3 years (12 federal-fiscal-year quarters). Data quality prior to Nov 2000 is,
# per EPA, "unknown"; violation flags are alleged, not adjudicated.
ECHO_BASE = "https://echodata.epa.gov/echo"
ECHO_METADATA_URL = ECHO_BASE + "/echo_rest_services.metadata?output=JSON"
ECHO_GET_FACILITIES_URL = ECHO_BASE + "/echo_rest_services.get_facilities"
ECHO_GET_DOWNLOAD_URL = ECHO_BASE + "/echo_rest_services.get_download"
ECHO_STATE = "MI"
# The columns to pull, given as ECHO ColumnNames (verified present in the live
# metadata endpoint). Resolved to ColumnIDs + ObjectNames at load time.
ECHO_COLUMNS = [
    # identity + location
    "REGISTRY_ID", "FAC_NAME", "FAC_STREET", "FAC_CITY", "FAC_STATE", "FAC_ZIP",
    "FAC_COUNTY", "FAC_LAT", "FAC_LONG",
    # current compliance status (rollup + per program) — stored verbatim
    "FAC_COMPLIANCE_STATUS", "CAA_COMPLIANCE_STATUS", "CWA_COMPLIANCE_STATUS",
    "RCRA_COMPLIANCE_STATUS", "SDWA_COMPLIANCE_STATUS",
    # significant-noncompliance / high-priority-violator flags
    "FAC_SNC_FLG", "CAA_HPV_FLAG", "FAC_PROGRAMS_WITH_SNC",
    # inspections
    "FAC_INSPECTION_COUNT", "FAC_DATE_LAST_INSPECTION", "FAC_DAYS_LAST_INSPECTION",
    # penalties
    "FAC_PENALTY_COUNT", "FAC_TOTAL_PENALTIES", "FAC_DATE_LAST_PENALTY",
    # formal enforcement action counts (rollup + per program)
    "FAC_FORMAL_ACTION_COUNT", "CAA_FORMAL_ACTION_COUNT", "CWA_FORMAL_ACTION_COUNT",
    "RCRA_FORMAL_ACTION_COUNT", "SDWA_FORMAL_ACTION_COUNT",
    # timeframe of the status
    "FAC_QTRS_WITH_NC", "FAC_3YR_COMPLIANCE_HISTORY",
    # program identifiers for cross-linking (space-delimited lists)
    "TRI_IDS", "SEMS_IDS", "RCRA_IDS", "NPDES_IDS",
    # public-water-system IDs (PWSIDs) — the exact-ID link to sdwis_water_systems
    "SDWA_IDS",
]

# ---- EPA SDWIS — public water systems + violations (Envirofacts REST; NO key) ----
# URL grammar: {base}/{TABLE}/{COLUMN}/{operator}/{value}/ROWS/{first}:{last}/JSON
# and .../COUNT/JSON for the row count. SDWIS is refreshed QUARTERLY, and a
# violation reaches it roughly 4-5 months after it occurs.
#
# "Michigan" is selected by PRIMACY AGENCY, never by WATER_SYSTEM.STATE_CODE:
# STATE_CODE is the state of the administrative contact's MAILING ADDRESS (a
# Michigan supply owned by a Tennessee company carries STATE_CODE=TN, and an
# Indiana supply with a Michigan mailing address carries STATE_CODE=MI). Every
# system Michigan regulates has a PWSID beginning "MI". Tribal systems are
# regulated directly by EPA Region 5 (primacy agency "05", PWSIDs beginning "05",
# shared with Wisconsin and Minnesota tribes); SDWIS publishes no located-in-state
# field for them, so the mailing-address state is the only selector available —
# it is the one ECHO itself uses, and it is recorded per row in
# sdwis_water_systems.mi_basis so that weaker basis is never hidden.
SDWIS_BASE = "https://data.epa.gov/efservice"
SDWIS_STATE_PREFIX = "MI"            # PWSID prefix of Michigan-primacy systems
SDWIS_TRIBAL_PRIMACY = "05"          # EPA Region 5 direct implementation
SDWIS_TRIBAL_ADDRESS_STATE = "MI"
SDWIS_PAGE_ROWS = 10000

# EPA's reference-code table from ECHO's SDWA bulk download. Envirofacts'
# REF_CODE_VALUE is incomplete (it has no description for violation code 3A, the
# Revised Total Coliform Rule codes, or the Lead and Copper Rule Revisions); this
# one describes every code in live use. The zip is ~560 MB, so only this one
# member is read, with HTTP range requests (about 1 MB transferred).
SDWA_REF_ZIP_URL = "https://echo.epa.gov/files/echodownloads/SDWA_latest_downloads.zip"
SDWA_REF_MEMBER = "SDWA_REF_CODE_VALUES.csv"
SDWA_REF_SUMMARY_URL = "https://echo.epa.gov/tools/data-downloads/sdwa-download-summary"

# EPA Community Water System Service Area Boundaries (ArcGIS feature service,
# keyless). Layer 0 = one polygon per community water system, national.
SAB_LAYER = ("https://services.arcgis.com/cJ9YHowT8TU7DUyn/arcgis/rest/services/"
             "Water_System_Boundaries/FeatureServer/0")
SAB_PAGE = 100                       # features per geometry request
# Stored geometry is simplified for map serving. ~11 m: most of these boundaries
# are modeled estimates, so finer detail carries no information.
SAB_SIMPLIFY_DEG = 0.0001
SAB_SIMPLIFY_M = 11
SAB_COORD_DECIMALS = 5               # stored coordinates rounded to ~1 m
SAB_OFF_LAND_FRACTION = 0.25         # flag when more than this share is off Michigan land

# ---- EGLE Oil, Gas & Minerals — well surface locations (ArcGIS) ----
# EGLE Geologic Resources Management Division (GRMD) publishes the RBDMS well
# database as ArcGIS "GrmdOpenData" on the same host as the landfills layer.
# Layer 10 = surface (wellhead) locations for ALL oil/gas/mineral wells
# (~92,577), refreshed weekly from RBDMS. Fields include api_num (14-digit API),
# PermitNumber, WellType/WellStatus, ProducingFormation, DTD/TVD, PermitDate/
# PluggingDate, County_fips (3-digit), and X/Y (WGS84 lon/lat). maxRecordCount is
# 2000 and the layer supports pagination (see dl._arcgis_all). NOTE: there is NO
# hydraulic-fracturing flag or fluid-volume field here — HVHF is FracFocus-only.
EGLE_GRMD_BASE = ("https://gisagoegle.state.mi.us/arcgis/rest/services/"
                  "EGLE/GrmdOpenData/MapServer")
EGLE_OIL_GAS_WELLS_LAYER = EGLE_GRMD_BASE + "/10"

# ---- FracFocus — national hydraulic-fracturing chemical disclosure registry ----
# One national bulk zip (~419 MB), refreshed 5 days/week. Members: DisclosureList_*
# (one row per disclosure) and FracFocusRegistry_* (denormalized: one row per
# chemical ingredient with the disclosure header repeated). Michigan required
# disclosure only for High Volume Hydraulic Fracturing (100,000+ gal) from April
# 2015, so MI records are few (the ~30 HVHF wells) — the 12,000+ shallow Antrim
# fracks are NOT here. Trade-secret ingredients appear as literal "Proprietary" /
# "Trade Secret" / "TS" / "Confidential" / "CBI" in place of a CAS number and are
# preserved verbatim. Large + mutable, so the zip is cached and only re-downloaded
# on force-refresh (like the WQP result set).
FRACFOCUS_BULK_URL = "https://www.fracfocusdata.org/digitaldownload/fracfocuscsv.zip"
FRACFOCUS_CACHE_DIR = DATA_DIR / "fracfocus"
FRACFOCUS_STATE_NAME = "Michigan"
FRACFOCUS_STATE_NUMBER = "26"

# ---- EPA AQS ambient air monitoring (AirData pre-generated files; NO API key) ----
# Measured ambient concentrations from physical monitors. Distinct from our CAMD
# stack-emission data and our modeled NATA/AirToxScreen risk. AirData files refresh
# TWICE a year (June = complete prior year, December = ozone season) and agencies
# have up to 6 months to report, so the latest COMPLETE annual is 2024.
AQS_AIRDATA_BASE = "https://aqs.epa.gov/aqsweb/airdata"
AQS_MONITORS_URL = f"{AQS_AIRDATA_BASE}/aqs_monitors.zip"
AQS_ANNUAL_URL_TMPL = AQS_AIRDATA_BASE + "/annual_conc_by_monitor_{year}.zip"
AQS_YEARS = [2020, 2021, 2022, 2023, 2024]   # multiple years so trends are possible
AQS_CACHE_DIR = DATA_DIR / "aqs"
# A monitor counts as "active" (for the county-coverage gap) if it reported a
# sample in the latest complete year or later.
AQS_ACTIVE_CUTOFF = f"{AQS_YEARS[-1]}-01-01"

# ---- USGS Watershed Boundary Dataset (HUC-8 polygons) ----
WBD_HUC8_QUERY = (
    "https://hydro.nationalmap.gov/arcgis/rest/services/wbd/MapServer/4/query"
    "?where=states%20LIKE%20%27%25MI%25%27"
    "&outFields=huc8,name,states,areasqkm"
    "&returnGeometry=true&outSR=4326&f=geojson"
)
MI_HUC8_GEOJSON_PATH = DATA_DIR / "mi_huc8.geojson"

# ---- Iowa Environmental Mesonet (IEM) ASOS hourly wind ----
# Free CSV of hourly wind direction (drct, deg) + speed (sped, mph) per station.
# We pull growing-season (Apr-Sep) observations across WIND_YEARS and build
# per-station wind roses. report_type 3+4 = routine + special METARs.
IEM_ASOS_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
WIND_YEARS = [2021, 2022, 2023]
WIND_SEASON_MONTHS = (4, 9)   # April through September, inclusive
WIND_CACHE_DIR = DATA_DIR / "wind"

# ---- Golf courses (OpenStreetMap via the Overpass API) ----
#
# Michigan has no golf-course-specific public pesticide-use reporting, so no
# agency publishes course footprints. OpenStreetMap tags golf courses well
# (leisure=golf_course, as closed ways and multipolygon relations) and has good
# Michigan coverage, so we pull course LOCATIONS from Overpass. We never pull or
# infer pesticide amounts — that data is not public (see app/golf_data.py).
#
# The query is bounded to Michigan's admin boundary (area, admin_level=4) rather
# than a bbox so we don't pick up courses in neighbouring states/Ontario, and
# `out geom` returns full polygon geometry so we can render course footprints.
# Multiple public mirrors are tried in order — the main instance rate-limits.
OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
# ---- Underground Storage Tanks (EGLE RRD, regularly updated) ----
#
# The single richest source of everyday near-home contamination: EGLE's UST layer
# carries BOTH tanks merely licensed under Part 211 (LARA — a working gas
# station, not necessarily a problem) AND leaking tanks regulated under Part 213
# (EGLE — confirmed releases needing corrective action). RegulatoryProgram
# (211 vs 213) + Open_Release/Total_Release distinguish them; the layer already
# includes release status/classification, so no fragile RIDE join is needed. RIDE
# Mapper is cited as the per-site reference viewer.
UST_URL = ("https://gisagoegle.state.mi.us/arcgis/rest/services/"
           "EGLE/RRDOpenData/MapServer/1")
EGLE_RIDE_URL = "https://www.egle.state.mi.us/RIDE/"
EGLE_UST_HOME_URL = ("https://www.michigan.gov/egle/about/organization/"
                     "remediation-and-redevelopment/storage-tanks")

# ---- Part 201 contaminated sites (EGLE RRD, live ArcGIS) ----
#
# The state-level contaminated-sites inventory (NREPA Part 201) — thousands of
# sites beyond the federal NPL. Same RRDOpenData service as the UST layer:
# layer 0 = sites (multipoint, but Latitude/Longitude attributes are published,
# so geometry is never requested), layers 4/5 = Land Resource Use Restriction
# points/polygons (institutional controls: restrictive covenants etc.).
# Restrictions link to sites by ID, not spatially: LocationId on layers 4/5
# equals the layer-0 SiteID when ProgramType is 'Part 201' (Part 213 rows
# carry UST facility IDs instead).
PART201_SITES_URL = ("https://gisagoegle.state.mi.us/arcgis/rest/services/"
                     "EGLE/RRDOpenData/MapServer/0")
PART201_LUR_POINTS_URL = ("https://gisagoegle.state.mi.us/arcgis/rest/services/"
                          "EGLE/RRDOpenData/MapServer/4")
PART201_LUR_POLYS_URL = ("https://gisagoegle.state.mi.us/arcgis/rest/services/"
                         "EGLE/RRDOpenData/MapServer/5")
PART201_HOME_URL = ("https://gis-michigan.opendata.arcgis.com/datasets/"
                    "egle::part-201-environmental-contamination-sites/about")

# ---- PFAS (Michigan PFAS Action Response Team / EGLE, live ArcGIS) ----
#
# Michigan runs the most aggressive state PFAS program in the country; MPART
# publishes five live feeds. Two orgs host them: EGLE's ArcGIS Online org
# (services1.arcgis.com/FNjlrOFR0aGJ71Tg) and EGLE's on-prem server
# (gisagoegle.state.mi.us). The Public Water Supply results are published as
# HEXBINS (not precise locations) by EGLE's design to protect critical
# infrastructure — we render the hexbins as provided and never pinpoint systems.
PFAS_AGO_BASE = "https://services1.arcgis.com/FNjlrOFR0aGJ71Tg/arcgis/rest/services"
PFAS_EGLE_BASE = "https://gisagoegle.state.mi.us/arcgis/rest/services/EGLE"
PFAS_SITES_URL = (PFAS_AGO_BASE
    + "/Michigan_PFAS_Sites_and_Areas_of_Interest_PUBLIC_view/FeatureServer/1")
PFAS_SURFACE_WATER_URL = PFAS_EGLE_BASE + "/PfasOpenData/MapServer/0"
PFAS_PWS_HEXBIN_URL = PFAS_EGLE_BASE + "/PublicWaterSupplySamplingOpenData/FeatureServer/0"
PFAS_PWS_RESULTS_URL = PFAS_EGLE_BASE + "/PublicWaterSupplySamplingOpenData/FeatureServer/1"
PFAS_FISH_SITES_URL = PFAS_EGLE_BASE + "/FcmpOpenData/FeatureServer/0"
PFAS_FISH_DATA_URL = PFAS_EGLE_BASE + "/FcmpOpenData/FeatureServer/1"
PFAS_POTW_URL = (PFAS_AGO_BASE
    + "/Industrial_Pretreatment_Program_Waste_Water_Treatment_Plants_Public_View/FeatureServer/0")
# EPA air toxics risk (NATA / AirToxScreen) — census-tract cancer-risk screening.
# Served from EPA's OAR/OAQPS ArcGIS Online org (the same org we already use for
# contamination). ATS_Risk_View exposes tract polygons with total + per-pollutant
# cancer risk AND the source-category breakdown in a single queryable layer.
EPA_ATS_ORG = "https://services.arcgis.com/cJ9YHowT8TU7DUyn/arcgis/rest/services"
# ATS_Risk_View is the 2017 NATA tract layer. We no longer read RISK from it, but
# it is retained as a reproducible GEOMETRY source (2010 census tracts, keyed by
# FIPS = 11-digit tract GEOID) for fresh builds that have no geometry cached yet.
AIRTOXICS_RISK_URL = EPA_ATS_ORG + "/ATS_Risk_View/FeatureServer/0"
AIRTOXICS_HOME_URL = "https://www.epa.gov/AirToxScreen"

# EPA AirToxScreen 2019 national, census-tract result files (the "verify first"
# source). The service above has no hazard-index fields; these downloadable files
# carry cancer risk by source subgroup + by pollutant AND the noncancer hazard
# index for five target organs, all keyed by the 11-digit tract GEOID ("Tract"
# column). Risk/HI columns beyond the geographic reference sum to the tract total;
# EPA's own rounded "Total ..." column is NOT trusted (same caveat as NATA 2017).
# Each file is ~22-62 MB. EPA cautions assessments are NOT comparable across years.
AIRTOXICS_YEAR = "2019"
AIRTOXICS_CACHE_DIR = DATA_DIR / "airtoxics"
AIRTOXICS_FILE_BASE = "https://www.epa.gov/system/files/documents/2022-12"
AIRTOXICS_CANCER_SRCGRP_FILE = "2019_National_CancerRisk_by_tract_srcgrp.xlsx"
AIRTOXICS_CANCER_POLL_FILE = "2019_National_CancerRisk_by_tract_poll.xlsx"
# target-organ key -> noncancer hazard-index-by-source-group file
AIRTOXICS_HI_FILES = {
    "respiratory":   "2019_National_RespHI_by_tract_srcgrp.xlsx",
    "neurological":  "2019_National_NeurHI_by_tract_srcgrp.xlsx",
    "immunological": "2019_National_ImmuHI_by_tract_srcgrp.xlsx",
    "kidney":        "2019_National_KidneyHI_by_tract_srcgrp.xlsx",
    "liver":         "2019_National_LiverHI_by_tract_srcgrp.xlsx",
}

# Official landing pages (Data Sources modal + popups).
MPART_HUB_URL = "https://gis-egle.hub.arcgis.com/search?tags=pfas"
MPART_HOME_URL = "https://www.michigan.gov/pfasresponse"
MDHHS_EAT_SAFE_FISH_URL = ("https://www.michigan.gov/mdhhs/safety-injury-prev/"
                           "environmental-health/topics/eat-safe-fish")

OVERPASS_GOLF_QUERY = (
    "[out:json][timeout:180];"
    'area["name"="Michigan"]["admin_level"="4"]["boundary"="administrative"]->.mi;'
    "("
    '  way["leisure"="golf_course"](area.mi);'
    '  relation["leisure"="golf_course"](area.mi);'
    '  way["landuse"="recreation_ground"]["sport"="golf"](area.mi);'
    '  relation["landuse"="recreation_ground"]["sport"="golf"](area.mi);'
    ");"
    "out geom tags;"
)
