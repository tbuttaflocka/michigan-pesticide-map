// Main app — Michigan Pesticide Heat Map.
(function () {
  const $ = (id) => document.getElementById(id);

  // Charts are a PROGRESSIVE ENHANCEMENT. If charts.js or the Chart.js CDN fails
  // to load (a flaky network, an ad-blocker, an offline reload), the map,
  // overlays, legends, popups, and the address report must ALL still work — a
  // single failed <script> must never blank the whole app. So we never hard-
  // depend on window.PMCharts: we supply local number formatters (identical to
  // charts.js) plus no-op chart stubs, fill any gaps on the global, and neutralise
  // the chart-drawing functions if the Chart library itself is missing — so every
  // existing PMCharts.* call degrades to a no-op instead of throwing.
  (function ensureCharts() {
    const _fmtLbs = (v) => {
      if (v == null) return '—';
      const n = Number(v);
      if (n >= 1e9) return (n / 1e9).toFixed(2) + ' B lbs';
      if (n >= 1e6) return (n / 1e6).toFixed(2) + ' M lbs';
      if (n >= 1e3) return (n / 1e3).toFixed(1) + ' k lbs';
      return n.toFixed(1) + ' lbs';
    };
    const _fmtCount = (v) => (v == null ? '—' : Number(v).toLocaleString());
    const _fmtNum = (v) => {
      if (v == null) return '—';
      const n = Number(v);
      return (Math.abs(n) >= 100 ? n.toFixed(0) : n.toFixed(1));
    };
    const _noop = () => null;
    const fallback = {
      fmtKg: _fmtLbs, fmtLbs: _fmtLbs, fmtCount: _fmtCount, fmtNum: _fmtNum,
      horizontalBar: _noop, doughnut: _noop, lineChart: _noop, scatter: _noop,
      verticalBar: _noop, destroyIfExists: _noop,
      CATEGORY_COLORS: { herbicide: '#3fb950', insecticide: '#f85149',
        fungicide: '#58a6ff', growth_regulator: '#bc8cff', other: '#f0b429' },
    };
    const pc = window.PMCharts || {};
    for (const k of Object.keys(fallback)) {
      if (typeof pc[k] === 'undefined') pc[k] = fallback[k];   // fill gaps
    }
    if (typeof window.Chart === 'undefined') {                 // Chart.js missing
      for (const k of ['horizontalBar', 'doughnut', 'lineChart', 'scatter', 'verticalBar']) {
        pc[k] = _noop;
      }
    }
    window.PMCharts = pc;
  })();

  const fmtLbs = window.PMCharts.fmtLbs;
  // Phone / portrait-tablet layout (matches the CSS mobile breakpoint).
  const isMobile = () => window.matchMedia('(max-width: 768px)').matches;

  // ---------- state ----------
  const state = {
    meta: null,
    geojson: null,
    year: null,
    years: [],
    category: 'all',
    compound: '',
    estimate: 'avg',
    normalize: 'total',
    choropleth: null,
    geoLayer: null,
    map: null,
    // Which layer colors the county fills. Exactly one at a time (radio group).
    // Default is 'none' so the app opens clean (no coloring); a deep link with a
    // ?ch= param overrides this during boot (see applyViewState/applyViewLayers).
    activeChoropleth: 'none',
    countyByFips: new Map(),
    breaks: [],
    pestStats: null,
    palette: [],
    playInterval: null,
    charts: {},
    explore: { vars: null, wired: false, chart: null },
    trend: { sw: null, cty: null },
    water: {
      sitesLayer: null, wsLayer: null,
      showSites: false, showWatersheds: false,
      compound: '',          // current dropdown selection (override)
      matchMain: false,      // mirror main-map compound filter
      compounds: [],         // dropdown options
    },
    aoc: {                         // Great Lakes Areas of Concern (EPA/EGLE)
      loaded: false,
      showAreas: false,
      layer: null,                 // single persistent L.geoJSON of AOC polygons
      _renderer: null,             // SVG renderer bound to the 'aoc' pane
      fc: null,                    // cached /api/aoc/features response
      byId: {},                    // slug -> polygon layer (for list/search focus)
      noGeom: [],                  // the two AOCs with no boundary file
      _detail: {},                 // slug -> lazy-loaded /api/aoc/<slug>
    },
    inspect: {                     // "what's here?" pin + query-radius circle
      layer: null,                 // L.layerGroup holding the pin + circle
      pin: null, circle: null,
      latlng: null, radius: 3,     // current query point + radius (mi)
      popup: null,
    },
    contam: {
      loaded: false,
      sites: [],                   // all sites from /api/contamination/sites
      showSites: false,
      showZones: false,
      showDensity: false,
      filters: { npl: true, state: true, deleted: false },
      markers: null,               // L.featureGroup
      zones: null,                 // L.layerGroup
      density: null,               // L.geoJSON
      densityByFips: new Map(),
    },
    pfas: {
      loaded: false,
      features: [],                // from /api/pfas/features
      legend: null,
      showSites: false,
      filters: { site: true, aoi: true, surface_water: true,
                 pws: false, fish: false, potw: false },
      markers: null,               // L.markerClusterGroup (points)
      polys: null,                 // (legacy) not used since hexbins moved to _polyLayer
      _polyLayer: null,            // single persistent L.geoJSON of PWS hexbins (canvas)
      _canvas: null,               // dedicated L.canvas() renderer for the hexbins
      densityByFips: new Map(),    // county Site+AOI counts (choropleth)
      _densityMax: 1,
    },
    airToxics: {                   // EPA AirToxScreen 2019 census-tract risk choropleth
      loaded: false,
      tracts: [],                  // from /api/airtoxics/features
      legend: null,
      stats: null,                 // {max, mi_avg, national_avg}
      metric: 'cancer',            // selectable metric (hazard index deferred)
      _max: 1,
      _canvas: null,               // dedicated L.canvas() renderer for the tracts
      _polyLayer: null,            // single persistent L.geoJSON of tract polygons
    },
    ust: {
      legend: null,
      showSites: false,
      // Open leaking releases on by default; closed & licensed are lazy (loaded
      // only when their sub-toggle is switched on — the payload is large).
      filters: { leaking_open: true, leaking_closed: false, licensed: false },
      byCat: {},                   // category -> features[] (lazy-loaded)
      loaded: {},                  // category -> true once fetched
      markers: null,               // L.markerClusterGroup
      densityByFips: new Map(),    // county open-release counts (choropleth)
      _densityMax: 1,
    },
    part201: {                     // EGLE Part 201 state cleanup sites (19k) +
                                   // land use restrictions (institutional controls)
      loaded: false,
      sites: [],                   // from /api/part201/sites (single lazy fetch)
      legend: null,                // risk-condition groups, verbatim labels, caveat
      showSites: false,
      // One filter per VERBATIM EGLE RiskCondition value (slug keys only for
      // compactness — never a ranking). All on by default; 'other' catches any
      // value EGLE adds later so nothing is silently dropped.
      filters: { immediate: true, short_term: true, long_term: true,
                 controlled_interim: true, risk_controlled: true,
                 res_closure: true, inadequate_data: true, contact_lead: true,
                 not_determined: true, other: true },
      showRestrictions: true,      // land-use-restriction sub-layer (lazy)
      restrLoaded: false,
      restrictions: [],            // from /api/part201/restrictions
      layer: null,                 // L.layerGroup of canvas circleMarkers
      restrLayer: null,            // L.layerGroup (polygons + points)
      // ONE shared canvas renderer for BOTH sub-layers (canvas rule applies).
      // Two stacked canvases made polygons unclickable — see part201Canvas().
      _canvas: null,
    },
    spraying: {
      loaded: false,
      programs: [],                // from /api/spraying/programs
      types: [],                   // type legend (key/glyph/color/label)
      showMarkers: false,
      markers: null,               // L.markerClusterGroup / layerGroup
    },
    cws: {                         // drinking water systems (EPA service areas + SDWIS)
      loaded: false, available: true, on: false,
      areas: [],                   // service area polygons from /api/water-systems/sites
      points: [],                  // location-only systems (a coordinate, no polygon)
      coverage: null,              // counts of what is and is not mapped
      detail: {},                  // popup records by PWSID
      layer: null,                 // L.featureGroup of polygons on _canvas
      markers: null,               // L.layerGroup of location-only rings
      _canvas: null,               // dedicated L.canvas() renderer (removed on hide)
      _sel: null, _popup: null,    // outline + popup of the selected system
      _hover: null, _hoverA: null, // hover outline and the area it is for
    },
    coalAsh: {
      loaded: false,
      sites: [],                   // from /api/coal-ash/sites
      statuses: [],                // status legend (key/color/label)
      unitTypes: [],               // unit-type legend (key/letter/label)
      showMarkers: false,
      markers: null,               // L.markerClusterGroup / layerGroup
    },
    tri: {
      loaded: false,
      facilities: [],              // /api/tri/sites facilities
      showSites: false,
      markers: null,               // L.markerClusterGroup / layerGroup
      latestYear: null,
      maxTotal: 1,
      metric: 'total',             // choropleth pathway sub-option
      densityByFips: new Map(),    // per-metric county values (cache keyed by metric)
      _densityMetric: null,        // which metric densityByFips currently holds
      _densityMax: 1,
      trendSw: null,
      trendCty: null,
    },
    landfill: {
      loaded: false,
      sites: [],                   // from /api/landfill/sites
      legend: null,                // category/status legend payload
      showSites: false,
      filters: { msw: true, industrial: true, coal_ash: true, hazardous: true },
      markers: null,               // L.markerClusterGroup / layerGroup
      densityByFips: new Map(),
      _densityMax: 1,
    },
    echo: {                        // EPA ECHO enforcement & compliance (81,934 MI
                                   // facilities — never all plotted by default)
      showSites: false,
      // Sub-toggles: SNC/HPV-flagged + rollup 'Violation Identified' on by
      // default; the ~82k "all" slice is opt-in only.
      filters: { snc: true, violation: true, all: false },
      data: {},                    // filter -> facilities[] (cached slice)
      loading: {},                 // filter -> in-flight Promise (dedupe)
      statuses: [],                // legend [{label,color}] (verbatim EPA strings)
      layer: null,                 // L.layerGroup of circleMarkers
      _canvas: null,               // dedicated L.canvas() renderer (removed on hide)
      _detail: {},                 // registry_id -> lazy-loaded full popup detail
    },
    oilGas: {                      // EGLE oil & gas wells (92,577 — never all by
                                   // default; category slices)
      showSites: false,
      // Sub-toggles by category: active/injection/orphan on; plugged (~74k) opt-in.
      filters: { active: true, injection: true, orphan: true, plugged: false },
      data: {},                    // category -> wells[] (cached slice)
      loading: {},                 // category -> in-flight Promise (dedupe)
      counts: {},                  // per-category totals
      statuses: [],                // legend [{label,color}] (verbatim WellStatus)
      layer: null,                 // L.layerGroup of circleMarkers
      _canvas: null,               // dedicated L.canvas() renderer (removed on hide)
      _detail: {},                 // well id -> lazy-loaded popup detail
    },
    fracfocus: {                   // FracFocus HVHF chemical disclosures (~26 wells)
      loaded: false,
      showSites: false,
      wells: [],                   // from /api/oil-gas/fracfocus
      maskedPct: null,             // dataset-wide masked share (~12.5%)
      layer: null,                 // L.layerGroup of divIcon markers (small, no canvas)
      _detail: {},                 // api_num -> lazy-loaded disclosures+ingredients
    },
    powerPlants: {                 // EIA-860 plants (289) + CAMD measured emissions
      loaded: false,
      showSites: false,
      // Fuel-family sub-toggles (all on by default). CAMD-reporting distinction is
      // a marker style, not a filter.
      filters: { fossil: true, nuclear: true, renewable: true, storage: true, other: true },
      plants: [],                  // from /api/power-plants
      families: [],                // legend [{key,label,color}]
      counts: {},
      layer: null,                 // L.layerGroup of circleMarkers
      _canvas: null,               // dedicated L.canvas() renderer (removed on hide)
      _detail: {},                 // plant code -> lazy-loaded popup detail
    },
    air: {                         // EPA AQS ambient air monitors (MEASURED
                                   // concentrations — distinct from CAMD stack
                                   // emissions and airtoxics modeled risk)
      loaded: false,
      showSites: false,
      // Sub-toggles by criteria pollutant (all on by default). A site measuring
      // several pollutants shows whenever any of its pollutants is toggled on.
      filters: { pm25: true, so2: true, ozone: true, pm10: true, no2: true, pb: true, co: true },
      sites: [],                   // from /api/air/sites (criteria-measuring sites)
      labels: {},                  // pollutant key -> display label
      layer: null,                 // L.layerGroup of circleMarkers
      _canvas: null,               // dedicated L.canvas() renderer (removed on hide)
      _detail: {},                 // site key -> lazy-loaded popup detail
      coverageByFips: new Map(),   // county_fips -> {has_monitor, active_site_count}
      coverageLoaded: false,
      coverageSummary: null,       // {counties_with, counties_without, without_names}
    },
    golf: {
      loaded: false,
      sites: [],                   // from /api/golf/sites
      legend: null,                // ownership legend + sourced turf context
      showSites: false,
      filters: { municipal: true, private: true, unknown: true },
      markers: null,               // L.markerClusterGroup / layerGroup (centroid pins)
      polys: null,                 // L.layerGroup of course footprint polygons
    },
    historicTopo: {               // USGS 1905-1906 sheets, self-hosted tiles
      on: false,
      opacity: 0.7,
      layer: null,                // L.tileLayer over /static/tiles/historic_topo
    },
    historicWater: {              // water ink only, color-extracted from the
      on: false,                  // same sheets — independent of historicTopo
      opacity: 0.9,
      layer: null,                // L.tileLayer over /static/tiles/historic_water
    },
    cdl: {
      on: false,                   // USDA Cropland Data Layer WMS overlay
      layer: null,                 // L.tileLayer.wms instance
      year: null,                  // selected CDL year (defaults to newest)
      opacity: 0.7,                // ~70% so markers/choropleths read on top
      clipRings: null,             // cached [lat,lng] rings (MI outline, simplified)
      clipPathEl: null,            // the <path> inside the pane's SVG clipPath
      crop: null,                  // selected CDL class value to filter to (null = all crops)
      classes: null,               // USDA CDL classes [{value,name,color}] (fetched)
      classByValue: null,          // Map value -> class
      classByName: null,           // Map lowercased name -> class
    },
    wind: {
      showRoses: false,
      showDrift: false,
      driftZoneOnClick: false,
      roseLayer: null,             // L.layerGroup of wind-rose divIcons
      driftLayer: null,            // L.layerGroup of drift arrows
      zoneLayer: null,             // L.layerGroup for the clicked-county fan
      stations: null,              // cached /api/wind/stations payload
    },
  };

  // ---------- color palette (dark-friendly) ----------
  // green -> amber -> red, matching theme accents
  const PALETTE = ['#0d2818', '#194d2c', '#2d7339', '#5b9f3b', '#a3c93b',
                   '#e8c440', '#e89a3c', '#d96b35', '#bf3b2c', '#8b1f1f'];
  state.palette = PALETTE;

  // ---------- helpers ----------
  function show(el)   { el.classList.remove('hidden'); }
  function hide(el)   { el.classList.add('hidden'); }

  async function api(path, params) {
    const url = new URL(path, window.location.origin);
    if (params) {
      for (const [k, v] of Object.entries(params)) {
        if (v !== null && v !== undefined && v !== '') url.searchParams.set(k, v);
      }
    }
    const r = await fetch(url);
    if (!r.ok) throw new Error(`${r.status} ${r.statusText} for ${url}`);
    return r.json();
  }

  // POST a JSON body. Used for the address report so the address travels in the
  // request body (never a URL/query string) and leaves no shareable link.
  async function apiPost(path, body) {
    const r = await fetch(path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await r.json(); } catch (e) { /* non-JSON error */ }
    return { ok: r.ok, status: r.status, data };
  }

  // HTML-escape for text interpolated into popup/report markup.
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function loading(on) {
    on ? show($('loading')) : hide($('loading'));
  }

  // Compute jenks-ish quantile breaks from a sorted positive array.
  function computeBreaks(values, n) {
    const v = values.filter((x) => x > 0).sort((a, b) => a - b);
    if (v.length === 0) return [];
    const breaks = [];
    for (let i = 1; i < n; i++) {
      const q = v[Math.floor((i / n) * v.length)];
      breaks.push(q);
    }
    return breaks;
  }

  function bucketIndex(v, breaks) {
    if (v <= 0 || v == null) return -1;
    for (let i = 0; i < breaks.length; i++) {
      if (v <= breaks[i]) return i;
    }
    return breaks.length;
  }

  function colorFor(v, breaks, palette) {
    const i = bucketIndex(v, breaks);
    if (i < 0) return '#26303f';   // no data / zero
    return palette[Math.min(i, palette.length - 1)];
  }

  // ---------- map setup ----------
  function initMap() {
    state.map = L.map('map', {
      zoomControl: true,
      attributionControl: true,
      minZoom: 5,
      // 19 matches the CARTO tile layer below. The old cap of 11 made the
      // parcel-scale Part 201 restriction polygons (~1 px at z11) impossible
      // to see or click at any permitted zoom.
      maxZoom: 19,
    }).setView([44.7, -85.2], 6);

    // CARTO now requires an API key on its basemap tiles (keyless ones are
    // watermarked). The key is served at runtime via a <meta> tag, not baked in.
    const cartoKey = document.querySelector('meta[name="carto-api-key"]')?.content || '';
    L.tileLayer(
      'https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png' +
        (cartoKey ? '?key=' + encodeURIComponent(cartoKey) : ''),
      {
        attribution:
          '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> ' +
          '&copy; <a href="https://carto.com/attributions">CARTO</a>',
        subdomains: 'abcd',
        maxZoom: 19,
      },
    ).addTo(state.map);

    // Clicking empty map (not a county polygon) returns to the statewide view.
    // County-polygon clicks stamp state._skipMapClick so the accompanying map
    // 'click' event doesn't undo the selection that click just made.
    state.map.on('click', () => {
      if (state._skipMapClick && Date.now() - state._skipMapClick < 150) return;
      if (state.selectedFips) closeCountyPanel();
    });

    // "What's here?" — right-click (desktop) or long-press (touch) ANY point,
    // empty map included. Leaflet 1.9 routes a touch long-press to the same
    // 'contextmenu' event, so one handler covers both. It fires on neither a
    // plain click (deselect) nor a drag (pan), so it never hijacks normal use.
    state.map.on('contextmenu', (e) => {
      if (e.originalEvent) {
        e.originalEvent.preventDefault();      // suppress the browser's own menu
        e.originalEvent.stopPropagation();
      }
      whatsHere(e.latlng);
    });
    // When the "what's here?" popup closes (×, map click, Esc, or another popup
    // opening), clear its pin + circle. Guarded on identity so the close fired by
    // openOn() replacing an old popup during a NEW right-click doesn't wipe the
    // graphics we just drew for the new point.
    state.map.on('popupclose', (e) => {
      if (state.inspect.popup && e.popup === state.inspect.popup) {
        state.inspect.popup = null;
        clearInspectGraphics();
      }
    });
    showInspectHint();

    // Watershed polygons sit just above the county choropleth (overlayPane
    // z400) so their fill is visible and they receive hover/click, but below
    // the marker panes so point overlays stay clickable on top.
    state.map.createPane('watersheds');
    state.map.getPane('watersheds').style.zIndex = 410;

    // AOC drainage-basin polygons sit just above the watersheds (both are area
    // overlays above the county choropleth, below the marker panes).
    state.map.createPane('aoc');
    state.map.getPane('aoc').style.zIndex = 415;

    // "What's here?" pin + radius circle. pointer-events:none on the whole pane
    // guarantees the pin and circle never intercept clicks on markers underneath
    // and never reach the cross-layer picker's hit-test. Above markers (z600),
    // below popups (z700).
    state.map.createPane('inspect');
    const _ipane = state.map.getPane('inspect');
    _ipane.style.zIndex = 680;
    _ipane.style.pointerEvents = 'none';

    // Dedicated pane for water-monitoring markers, above the choropleth
    // (overlayPane z400) and default markerPane (z600) so county polygons can
    // never intercept clicks meant for the site markers.
    state.map.createPane('water');
    state.map.getPane('water').style.zIndex = 620;

    // Floating "Currently showing: <layer>" badge over the map.
    const badge = L.control({ position: 'topright' });
    badge.onAdd = () => {
      const d = L.DomUtil.create('div', 'active-layer-badge');
      d.id = 'active-layer-badge';
      return d;
    };
    badge.addTo(state.map);

    // Keep the CDL state-outline clip aligned with the raster on any view
    // change (recomputed on zoom + move). rAF-throttled to at most once per
    // frame, and a no-op unless the CDL layer is on, so it never costs anything
    // when the layer is off.
    let _cdlClipRAF = null;
    state.map.on('viewreset zoom move zoomend moveend', () => {
      if (!state.cdl.on || _cdlClipRAF) return;
      _cdlClipRAF = requestAnimationFrame(() => { _cdlClipRAF = null; updateCdlClip(); });
    });

    // --- Popup fixes (mobile + desktop) --------------------------------------
    // FIX C: Leaflet's popupPane defaults to z-index 700, below the zoom control
    // (.leaflet-top, z 1000), so popup titles rendered behind the +/- buttons.
    // Lift the whole popup pane above the controls. Controls stay fully usable
    // when no popup is open (nothing in the pane overlaps them then).
    state.map.getPane('popupPane').style.zIndex = 1100;

    // FIX A: no bindPopup call sets maxHeight, so Leaflet never builds its
    // scrollable container and tall popups overflowed the screen with no way to
    // scroll. Size maxHeight to the live MAP height (not a fixed pixel value, so
    // it adapts to phone and desktop and to orientation changes) at open time,
    // which makes Leaflet wrap the content in a single scrollable region and also
    // shrinks the autoPan distance. Recomputed on every open, so rotation/resize
    // are handled naturally.
    // FIX B: on mobile the floating FABs (z 1500) sat on top of popup text — mark
    // the body while a popup is open so CSS can hide them, and clear it on close.
    state.map.on('popupopen', (e) => {
      cwsHideNotice();               // a popup replaces the passing water-system note
      document.body.classList.add('popup-open');
      const p = e.popup;
      if (!p || !p.options) return;
      const max = Math.max(160, Math.round(state.map.getSize().y * 0.72) - 24);
      if (p.options.maxHeight !== max) {
        p.options.maxHeight = max;
        if (p.update) p.update();   // re-lays-out: wraps content + re-runs autoPan
      }
    });
    state.map.on('popupclose', () => document.body.classList.remove('popup-open'));

    // --- "What's here" cross-layer marker picker -----------------------------
    // When markers from 2+ different visible layers overlap on screen, the top
    // pane's marker eats the click and the others are unreachable (coal ash over
    // power plants, power plants over ECHO, etc.). Rather than reorder panes
    // (which just moves the problem), intercept the click in the CAPTURE phase on
    // the map container — before Leaflet's own container-level DOM handler and the
    // canvas renderer's handler run — and, only when there is a genuine cross-layer
    // overlap, stop the event and show a chooser instead. Single markers are left
    // completely untouched: the event propagates and opens the popup as before.
    state.map.getContainer().addEventListener('click', onMapContainerClickCapture, true);
  }

  // ~pixel radius around a tap that counts as "on top of" a marker.
  const PICK_RADIUS_PX = 18;

  // Layers that drop individually-clickable point markers, with the display name
  // shown in the chooser. Each entry resolves the layer's CURRENT group live
  // (groups are rebuilt on every render), so hidden layers resolve to null.
  function pickableLayers() {
    return [
      ['Coal ash', state.coalAsh.markers],
      ['Water system (location only)', state.cws.markers],
      ['Power plants', state.powerPlants.layer],
      ['Enforcement & compliance (ECHO)', state.echo.layer],
      ['TRI industrial facilities', state.tri.markers],
      ['Contamination sites', state.contam.markers],
      ['Part 201 cleanup sites', state.part201.layer],
      ['PFAS sites', state.pfas.markers],
      ['Landfills & waste', state.landfill.markers],
      ['Underground storage tanks', state.ust.markers],
      ['Oil & gas wells', state.oilGas.layer],
      ['Air monitors (EPA AQS)', state.air.layer],
      ['Golf courses', state.golf.markers],
      ['Spraying programs', state.spraying.markers],
      ['Frac disclosures', state.fracfocus.layer],
      ['Water-quality sites', state.water.sitesLayer],
    ];
  }

  // Collect every individually-visible marker whose PROJECTED screen position is
  // within PICK_RADIUS_PX of the click point. Hit-testing is done on the marker's
  // latlng projected to container pixels — identical for DOM divIcons and canvas
  // circleMarkers, so it works regardless of marker/renderer type and needs no
  // per-type hit-testing. Markers currently collapsed inside a cluster are skipped
  // so clicking a cluster still zooms/spiderfies as before.
  function collectPicksAt(containerPt) {
    const R = PICK_RADIUS_PX;
    const map = state.map;
    // coarse latlng box around the tap to skip far-away markers cheaply before
    // the (slightly costlier) projection — matters for big layers like ECHO.
    const box = L.latLngBounds(
      map.containerPointToLatLng([containerPt.x - R, containerPt.y - R]),
      map.containerPointToLatLng([containerPt.x + R, containerPt.y + R]));
    const found = [];
    for (const [layerName, group] of pickableLayers()) {
      if (!group || !map.hasLayer(group)) continue;
      const isCluster = typeof group.getVisibleParent === 'function';
      group.eachLayer((m) => {
        if (!m.getLatLng) return;                 // skip polygons / non-point layers
        if (m._noLocation) return;                // centroid-parked record: no real location
        const ll = m.getLatLng();
        if (!box.contains(ll)) return;
        if (isCluster) {
          const vis = group.getVisibleParent(m);
          if (vis && vis !== m) return;           // collapsed into a cluster right now
        }
        if (map.latLngToContainerPoint(ll).distanceTo(containerPt) <= R) {
          found.push({ layer: layerName, name: m._pickName || '(unnamed site)', marker: m });
        }
      });
    }
    return found;
  }

  function onMapContainerClickCapture(ev) {
    // Never intercept clicks on controls, an open popup, the chooser itself, or a
    // cluster badge (those must keep their normal behavior).
    if (ev.target.closest &&
        ev.target.closest('.leaflet-control, .leaflet-popup, .marker-picker, .marker-cluster')) return;
    const pt = state.map.mouseEventToContainerPoint(ev);
    const found = collectPicksAt(pt);
    const layers = new Set(found.map((f) => f.layer));
    // Only take over when 2+ markers from DIFFERENT layers overlap. One marker (or
    // several from the same layer, which cluster) falls through to normal handling.
    if (found.length >= 2 && layers.size >= 2) {
      ev.stopImmediatePropagation();
      ev.preventDefault();
      showMarkerPicker(found, pt);
      return;
    }
    // Water system service areas are a background area layer: a point marker
    // under the click always wins. Only when there is none does the click go to
    // the system(s) whose polygon contains it.
    if (!found.length && cwsHandleClick(ev, pt)) {
      ev.stopImmediatePropagation();
      ev.preventDefault();
    }
  }

  function showMarkerPicker(found, containerPt, headText) {
    const rows = found.map((f, i) =>
      `<button class="mp-item" type="button" data-i="${i}">`
      + `<span class="mp-layer">${esc(f.layer)}</span>`
      + `<span class="mp-name">${esc(f.name)}</span></button>`).join('');
    const html = `<div class="marker-picker">`
      + `<div class="mp-head">${esc(headText || `${found.length} overlapping sites — pick one`)}</div>`
      + rows + `</div>`;
    const popup = L.popup({ className: 'marker-picker-popup', maxWidth: 300, closeButton: true, autoPan: true })
      .setLatLng(state.map.containerPointToLatLng(containerPt))
      .setContent(html)
      .openOn(state.map);
    const el = popup.getElement();
    if (!el) return;
    el.querySelectorAll('.mp-item').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        const chosen = found[+btn.getAttribute('data-i')];
        state.map.closePopup(popup);
        if (chosen && chosen.marker && chosen.marker.openPopup) chosen.marker.openPopup();
      });
    });
  }

  // ========================================================================
  // "What's here?" — quick look at records near a right-clicked / long-pressed
  // point (see /api/whats-here). A lighter companion to the full address report.
  // ========================================================================
  // Show the right-click/long-press hint once per browser (it's a discoverable-
  // -only-if-told gesture). Dismissed by click, timeout, or the first use.
  const INSPECT_HINT_KEY = 'pm_inspect_hint_v1';
  function showInspectHint() {
    let seen = false;
    try { seen = !!localStorage.getItem(INSPECT_HINT_KEY); } catch (e) { /* noop */ }
    if (seen) return;
    const el = $('inspect-hint');
    if (!el) return;
    const dismiss = () => {
      hide(el);
      try { localStorage.setItem(INSPECT_HINT_KEY, '1'); } catch (e) { /* noop */ }
    };
    setTimeout(() => show(el), 1800);
    setTimeout(dismiss, 10000);
    const btn = el.querySelector('.ih-dismiss');
    if (btn) btn.addEventListener('click', dismiss);
    if (state.map) state.map.once('contextmenu', dismiss);
  }

  // The pin + query-radius circle. Both live in the 'inspect' pane, which has
  // pointer-events:none, so neither intercepts clicks on markers underneath nor
  // reaches the cross-layer picker. The pin is a centred crosshair (distinct from
  // the 📍 place-pin at zIndexOffset 1500 and the 📍 report-pin at 1000).
  function drawInspectGraphics(latlng, radiusMi) {
    clearInspectGraphics();
    const g = L.layerGroup();
    L.circle(latlng, {
      pane: 'inspect', interactive: false,
      radius: radiusMi * 1609.34,
      color: '#22d3ee', weight: 1.5, opacity: 0.9, dashArray: '4 4',
      fillColor: '#22d3ee', fillOpacity: 0.06,
    }).addTo(g);
    const pin = L.marker(latlng, {
      pane: 'inspect', interactive: false, keyboard: false, zIndexOffset: 2000,
      icon: L.divIcon({ className: 'inspect-pin-icon',
        html: '<div class="inspect-pin"></div>', iconSize: [22, 22], iconAnchor: [11, 11] }),
    }).addTo(g);
    g.addTo(state.map);
    state.inspect.layer = g;
    state.inspect.pin = pin;
    state.inspect.latlng = latlng;
    state.inspect.radius = radiusMi;
  }

  function clearInspectGraphics() {
    if (state.inspect.layer) state.map.removeLayer(state.inspect.layer);
    state.inspect.layer = null;
    state.inspect.pin = null;
    state.inspect.circle = null;
  }

  // A fresh right-click: drop the pin + circle, reset to the default 3-mi radius,
  // and open the panel. The pin/circle clear automatically when the popup closes.
  function whatsHere(latlng) {
    state.inspect.radius = 3;                         // default stays 3 on a new point
    const popup = L.popup({ className: 'wh-popup-wrap', maxWidth: 320,
                            minWidth: 264, autoPan: true, closeButton: true })
      .setLatLng(latlng)
      .setContent('<div class="wh-popup"><div class="wh-loading">Looking around this point…</div></div>');
    popup.openOn(state.map);          // closes any prior popup (its popupclose nulls inspect.popup)
    state.inspect.popup = popup;      // adopt the new popup AFTER the old one closed
    inspectQuery(latlng, popup);
  }

  // Query (or re-query, on a radius change) the SAME point at the current radius,
  // redraw the circle to match, and render into the existing popup. The pin does
  // not move.
  async function inspectQuery(latlng, popup) {
    const radius = state.inspect.radius;
    drawInspectGraphics(latlng, radius);
    let d;
    try {
      d = await api('/api/whats-here', { lat: latlng.lat.toFixed(6),
                                         lng: latlng.lng.toFixed(6), radius });
    } catch (e) {
      if (state.inspect.popup === popup) {
        popup.setContent('<div class="wh-popup"><p class="muted small">Could not look up this point.</p></div>');
      }
      return;
    }
    if (state.inspect.popup !== popup || !state.map.hasLayer(popup)) return;  // moved on
    popup.setContent(whatsHereHtml(d));
    const el = popup.getElement();
    if (!el) return;
    el.querySelectorAll('.wh-r').forEach((b) => b.addEventListener('click', (ev) => {
      ev.preventDefault();
      const r = Number(b.dataset.r);
      if (r === state.inspect.radius) return;
      state.inspect.radius = r;
      inspectQuery(latlng, popup);     // same point, new radius → redraw + re-query
    }));
    const full = el.querySelector('.wh-full');
    if (full) full.addEventListener('click', (ev) => {
      ev.preventDefault();
      state.map.closePopup(popup);
      openReportForPoint(Number(full.dataset.lat), Number(full.dataset.lng));
    });
  }

  function _whRow(it) {
    const sub = it.sub ? `<span class="wh-sub">${esc(it.sub)}</span>` : '';
    return `<div class="wh-row"><span class="wh-dist">${it.distance_mi} mi ${esc(it.direction || '')}</span>`
      + `<span class="wh-main"><span class="wh-name">${esc(it.name)}</span>${sub}</span></div>`;
  }

  function whatsHereHtml(d) {
    const cats = d.categories || [];
    let body = '';
    for (const c of cats) {
      const within = c.within || [];
      let rows;
      if (within.length) {
        rows = within.map(_whRow).join('');
        if (c.more > 0) rows += `<div class="wh-more">+ ${c.more} more within ${d.radius_mi} mi</div>`;
      } else if (c.nearest_beyond) {
        rows = `<div class="wh-nearest">Nearest is ${_whRowInline(c.nearest_beyond)} `
          + `<span class="wh-beyond">(beyond ${d.radius_mi} mi)</span></div>`;
      } else {
        continue;
      }
      body += `<div class="wh-cat"><div class="wh-cat-head">${esc(c.label)}`
        + (within.length ? `<span class="wh-cat-n">${c.count_within}</span>` : '')
        + `</div>${rows}</div>`;
    }
    const radii = d.allowed_radii || [3, 5, 10];
    const radiusSel = `<div class="wh-radius"><span class="wh-radius-k">Radius</span>`
      + radii.map((r) => `<button type="button" class="wh-r${r === d.radius_mi ? ' active' : ''}" data-r="${r}">${r} mi</button>`).join('')
      + `</div>`;
    const headline = d.any_within
      ? `${d.total_within} shown within ${d.radius_mi} miles of this point`
      : `Nothing within ${d.radius_mi} miles — showing the nearest in each category`;
    // Only 3 mi lines up with a _report_near ring; say so, and don't claim parity
    // for the wider radii.
    const ringNote = d.matches_report_ring
      ? `<div class="wh-ringnote">3 mi matches the full report’s ring — these counts line up with it.</div>`
      : `<div class="wh-ringnote">${d.radius_mi} mi is this panel’s own radius (wider than the report’s 3-mi ring), so these counts don’t match the address report.</div>`;
    const framing =
      `<div class="wh-framing">Records near this point from the datasets in this app. `
      + `<b>Absence of nearby records does not mean an area is clean</b> — many places have never been `
      + `sampled or inspected. Facility locations come from EPA FRS and are approximate.</div>`;
    return `<div class="wh-popup">`
      + `<div class="wh-head">What’s near here</div>`
      + radiusSel
      + `<div class="wh-headline">${headline}</div>`
      + ringNote
      + (body || '<div class="wh-empty muted">No mapped records in any category.</div>')
      + framing
      + `<button type="button" class="wh-full" data-lat="${d.lat}" data-lng="${d.lng}">`
      + `Full environmental report for this point →</button>`
      + `</div>`;
  }

  function _whRowInline(it) {
    const sub = it.sub ? ` — ${esc(it.sub)}` : '';
    return `<b>${esc(it.name)}</b>${sub}, ${it.distance_mi} mi ${esc(it.direction || '')}`;
  }

  // Run the existing "Check an address" report for a clicked point, passing the
  // coordinates so the user never re-types a location. Reuses the full renderer.
  async function openReportForPoint(lat, lng) {
    if (Number.isNaN(lat) || Number.isNaN(lng)) return;
    loading(true);
    try {
      const res = await apiPost('/api/address-report', { lat, lng });
      if (!res.ok || !res.data) {
        const msg = (res.data && res.data.message)
          || (res.status === 429 ? 'Too many lookups — please wait a few minutes.'
              : 'Could not generate a report for this point.');
        openAddressModal();
        const errEl = $('address-error');
        if (errEl) { errEl.textContent = msg; show(errEl); }
        return;
      }
      const data = res.data;
      if (data.in_michigan === false) {
        openAddressModal();
        const errEl = $('address-error');
        if (errEl) { errEl.textContent = data.message || 'That point is outside Michigan.'; show(errEl); }
        return;
      }
      _report = data;
      hide($('address-modal'));
      renderReport(data);
    } catch (e) {
      openAddressModal();
    } finally {
      loading(false);
    }
  }

  // Detach a dedicated L.canvas RENDERER from the map. Vector layers that use a
  // private canvas renderer (air toxics, PFAS hexbins) must call this when hidden:
  // removing the vector layer alone leaves the renderer — and thus a blank,
  // full-map <canvas> — sitting in its pane. Because those panes sit above the
  // county overlay pane with pointer-events:auto, the leftover canvas silently
  // intercepts every county click until a full page refresh. Leaflet re-attaches
  // the renderer automatically when the layer is shown again, so this is safe.
  function removeCanvasRenderer(renderer) {
    if (renderer && state.map && state.map.hasLayer(renderer)) renderer.remove();
  }

  // ---------- USDA Cropland Data Layer (CDL) WMS overlay ----------
  // External WMS raster from USDA NASS / GMU CropScape. Verified via
  // GetCapabilities: cdl_1997 … cdl_2025, and each cdl_<year> layer advertises
  // EPSG:4326 (confirmed with a live GetMap over Michigan). The service does NOT
  // serve the map's native EPSG:3857, so the WMS layer is pinned to CRS 4326 and
  // Leaflet reprojects each tile's bbox. No database, no ingest — tiles are
  // fetched straight from the endpoint.
  const CDL_WMS_URL = 'https://nassgeodata.gmu.edu/CropScapeService/wms_cdlall.cgi';
  const CDL_NEWEST_YEAR = 2025;                 // newest layer confirmed in caps
  const CDL_OLDEST_YEAR = 1997;
  const CDL_YEARS = [];
  for (let y = CDL_NEWEST_YEAR; y >= CDL_OLDEST_YEAR; y--) CDL_YEARS.push(y);
  // Michigan bounding box — Leaflet only requests CDL tiles that intersect it,
  // so the raster never renders nationwide (the WMS itself covers all of CONUS).
  const CDL_BOUNDS = L.latLngBounds([[41.6, -90.5], [48.4, -82.5]]);

  // Dedicated pane so the raster sits ABOVE the basemap tiles (z200) but BELOW
  // the county choropleth/overlays (overlayPane z400) and every marker pane
  // (z600+). pointer-events:none guarantees it never intercepts a click meant
  // for a layer above it.
  function cdlPane() {
    if (!state.map.getPane('cdl')) {
      const p = state.map.createPane('cdl');
      p.style.zIndex = 250;
      p.style.pointerEvents = 'none';
    }
    return 'cdl';
  }

  // The USDA CDL class currently filtered to, or null for "All crops".
  function cdlSelectedClass() {
    if (state.cdl.crop == null || !state.cdl.classByValue) return null;
    return state.cdl.classByValue.get(state.cdl.crop) || null;
  }

  // Server-side single-crop filter: a RasterSymbolizer ColorMap that draws only
  // the selected pixel value, in that crop's own USDA color. Unlisted values
  // render transparent, so the layer shows just that crop (verified viable
  // against the live WMS). NamedLayer must match the current year's layer.
  function cdlSld(cls) {
    return '<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld">'
      + '<NamedLayer><Name>cdl_' + state.cdl.year + '</Name><UserStyle><FeatureTypeStyle><Rule>'
      + '<RasterSymbolizer><Opacity>1.0</Opacity>'
      + '<ColorMap type="values"><ColorMapEntry color="' + cls.color
      + '" quantity="' + cls.value + '" opacity="1"/></ColorMap>'
      + '</RasterSymbolizer></Rule></FeatureTypeStyle></UserStyle></NamedLayer>'
      + '</StyledLayerDescriptor>';
  }

  function buildCdlLayer() {
    // Extra WMS params (SLD_BODY) not in Leaflet's option set pass straight
    // through to the tile request; omitted entirely for "All crops".
    const opts = {
      layers: 'cdl_' + state.cdl.year,
      format: 'image/png',
      transparent: true,
      version: '1.1.1',
      crs: L.CRS.EPSG4326,          // CDL serves 4326, not the map's 3857
      opacity: state.cdl.opacity,
      pane: cdlPane(),
      bounds: CDL_BOUNDS,           // only request tiles intersecting Michigan
      attribution: 'USDA NASS Cropland Data Layer',
    };
    const cls = cdlSelectedClass();
    if (cls) {
      opts.SLD_BODY = cdlSld(cls);
    } else if (state.cdl.crop != null) {
      // Crop chosen (e.g. from a shared link) but the class table isn't loaded
      // yet — fetch it, then rebuild so the filter applies.
      loadCdlClasses().then(() => { if (state.cdl.on) refreshCdl(); });
    }
    return L.tileLayer.wms(CDL_WMS_URL, opts);
  }

  // Rebuild the layer (year / crop change the WMS params, so we recreate it).
  function refreshCdl() {
    if (state.cdl.layer) { state.cdl.layer.remove(); state.cdl.layer = null; }
    if (!state.cdl.on) { clearCdlClip(); return; }
    if (!state.cdl.year) state.cdl.year = CDL_NEWEST_YEAR;   // e.g. a shared ?ly=cdl before the selector inits
    state.cdl.layer = buildCdlLayer().addTo(state.map);
    updateCdlClip();   // clip the fresh layer to the MI outline right away
  }

  // Load USDA's CDL class table (static JSON in the repo — sourced, not
  // hardcoded). Populates the searchable datalist and value/name lookups.
  async function loadCdlClasses() {
    if (state.cdl.classes) return state.cdl.classes;
    try {
      const r = await fetch('/static/data/cdl_classes.json');
      const j = await r.json();
      const classes = (j.classes || []).filter((c) => c.value > 0);  // drop Background (0)
      state.cdl.classes = classes;
      state.cdl.classByValue = new Map(classes.map((c) => [c.value, c]));
      state.cdl.classByName = new Map(classes.map((c) => [c.name.toLowerCase(), c]));
      const dl = $('cdl-crop-datalist');
      if (dl) dl.innerHTML = classes.map((c) => `<option value="${esc(c.name)}"></option>`).join('');
      // A crop was already chosen (e.g. from a shared ?cdlc= link) before the
      // table loaded — sync the input, clear button, legend and layer now.
      if (state.cdl.crop != null) setCdlCrop(state.cdl.crop);
    } catch (e) { /* filter stays empty; the layer still works as All crops */ }
    return state.cdl.classes;
  }

  // Apply a crop selection (value or null=all): rebuild the WMS layer and swap
  // the legend. Reflected in the input + clear button.
  function setCdlCrop(value) {
    state.cdl.crop = value;
    const input = $('cdl-crop-filter');
    const cls = value != null && state.cdl.classByValue ? state.cdl.classByValue.get(value) : null;
    if (input) input.value = cls ? cls.name : '';
    const clr = $('cdl-crop-clear');
    if (clr) clr.classList.toggle('hidden', value == null);
    refreshCdl();
    updateCdlLegend();
  }

  // The service's own legend (GetLegendGraphic) — the authoritative CDL color
  // scheme. We never hardcode a color->crop mapping; the image comes from USDA.
  function cdlLegendUrl(year) {
    return CDL_WMS_URL + '?SERVICE=WMS&VERSION=1.1.1&REQUEST=GetLegendGraphic'
      + '&LAYER=cdl_' + (year || CDL_NEWEST_YEAR) + '&FORMAT=image/png';
  }

  // Legend: for "All crops" show the service's full GetLegendGraphic PNG; for a
  // single crop hide that PNG and show just that crop's name + color swatch.
  function updateCdlLegend() {
    const img = $('cdl-legend-img');
    const scroll = document.querySelector('.cdl-legend-scroll');
    const single = $('cdl-legend-single');
    if (!img) return;
    const cls = cdlSelectedClass();
    if (cls) {
      if (single) {
        single.innerHTML = `<span class="cdl-swatch" style="background:${esc(cls.color)}"></span>`
          + `<span class="cdl-swatch-name">${esc(cls.name)}</span>`;
        show(single);
      }
      if (scroll) hide(scroll);
      img.removeAttribute('src');   // don't fetch the full 2,210px legend when filtered
    } else {
      if (single) hide(single);
      if (scroll) show(scroll);
      const url = cdlLegendUrl(state.cdl.year);
      if (img.getAttribute('src') !== url) img.setAttribute('src', url);
    }
  }

  // ---- Clip the CDL raster to the Michigan state outline ----
  // The `bounds` option keeps tile REQUESTS inside a Michigan rectangle; this
  // additionally clips the RENDERED raster to the actual state shape so it no
  // longer bleeds into Wisconsin / Illinois / Iowa / Minnesota / Ontario. The
  // clip is an SVG clipPath applied to the dedicated 'cdl' pane ONLY — the
  // basemap, county polygons, markers and every other pane are untouched, and
  // surrounding states still show as normal basemap.
  const CDL_CLIP_ID = 'cdl-state-clip';
  const CDL_CLIP_TOL = 0.01;   // Douglas-Peucker tolerance in degrees (~1 km)

  // Perpendicular distance point->segment (planar; fine at Michigan scale).
  function _perpDist(p, a, b) {
    const dx = b[0] - a[0], dy = b[1] - a[1];
    if (dx === 0 && dy === 0) return Math.hypot(p[0] - a[0], p[1] - a[1]);
    let t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy);
    t = Math.max(0, Math.min(1, t));
    return Math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy));
  }
  function _dpSimplify(pts, tol) {
    if (pts.length < 3) return pts.slice();
    let dmax = 0, idx = 0;
    for (let i = 1; i < pts.length - 1; i++) {
      const d = _perpDist(pts[i], pts[0], pts[pts.length - 1]);
      if (d > dmax) { dmax = d; idx = i; }
    }
    if (dmax > tol) {
      const l = _dpSimplify(pts.slice(0, idx + 1), tol);
      const r = _dpSimplify(pts.slice(idx), tol);
      return l.slice(0, -1).concat(r);
    }
    return [pts[0], pts[pts.length - 1]];
  }

  // The Michigan outline for the clip: the UNION of the county polygons (drawn
  // as nonzero-fill subpaths, which dissolves the internal borders visually).
  // Rings are cached as simplified [lat,lng] arrays, reprojected per view change.
  function cdlClipRings() {
    if (state.cdl.clipRings) return state.cdl.clipRings;
    if (!state.geojson) return null;
    const rings = [];
    for (const f of state.geojson.features) {
      const g = f.geometry;
      if (!g) continue;
      const parts = g.type === 'Polygon' ? [g.coordinates]
        : g.type === 'MultiPolygon' ? g.coordinates : [];
      for (const poly of parts) {
        const outer = poly[0];             // outer ring (MI counties have no holes)
        if (!outer || outer.length < 4) continue;
        // GeoJSON is [lng,lat]; store [lat,lng] for latLngToLayerPoint.
        rings.push(_dpSimplify(outer.map((c) => [c[1], c[0]]), CDL_CLIP_TOL));
      }
    }
    state.cdl.clipRings = rings;
    return rings;
  }

  // A 0-size SVG holding the clipPath def. Lives in the map container; the
  // clipPath resolves by id no matter where it sits in the DOM.
  function ensureCdlClipSvg() {
    if (state.cdl.clipPathEl) return state.cdl.clipPathEl;
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('width', '0');
    svg.setAttribute('height', '0');
    svg.setAttribute('aria-hidden', 'true');
    svg.style.position = 'absolute';
    svg.style.pointerEvents = 'none';
    const defs = document.createElementNS(NS, 'defs');
    const clip = document.createElementNS(NS, 'clipPath');
    clip.setAttribute('id', CDL_CLIP_ID);
    clip.setAttribute('clipPathUnits', 'userSpaceOnUse');  // coords = layer points
    const path = document.createElementNS(NS, 'path');
    clip.appendChild(path); defs.appendChild(clip); svg.appendChild(defs);
    state.map.getContainer().appendChild(svg);
    state.cdl.clipPathEl = path;
    return path;
  }

  // Recompute the clip path in LAYER-POINT space and apply it to the 'cdl' pane.
  // Layer points share the mapPane coordinate system, so the clip pans/zooms in
  // lockstep with the raster; we still recompute on view changes to stay exact.
  function updateCdlClip() {
    if (!state.cdl.on || !state.map) return;
    const pane = state.map.getPane('cdl');
    const rings = cdlClipRings();
    if (!pane || !rings || !rings.length) return;   // no geometry -> leave rect bounds as the only limit
    const path = ensureCdlClipSvg();
    let d = '';
    for (const ring of rings) {
      for (let i = 0; i < ring.length; i++) {
        const p = state.map.latLngToLayerPoint(ring[i]);
        d += (i === 0 ? 'M' : 'L') + p.x.toFixed(1) + ' ' + p.y.toFixed(1) + ' ';
      }
      d += 'Z ';
    }
    path.setAttribute('d', d);
    pane.style.clipPath = 'url(#' + CDL_CLIP_ID + ')';
    pane.style.webkitClipPath = 'url(#' + CDL_CLIP_ID + ')';
  }

  function clearCdlClip() {
    const pane = state.map && state.map.getPane('cdl');
    if (pane) { pane.style.clipPath = ''; pane.style.webkitClipPath = ''; }
  }

  // Fill color for a county under whichever choropleth is currently active.
  // Only one choropleth ever paints the base layer, so scales never blend.
  const NO_DATA = '#26303f';
  function fillColorForActive(fips) {
    switch (state.activeChoropleth) {
      case 'contam_density': {
        const c = state.contam.densityByFips.get(fips);
        const v = c ? c.value : 0;
        if (!v) return NO_DATA;
        const max = state.contam._densityMax || 1;
        const idx = Math.min(CONTAM_PALETTE.length - 1,
          Math.floor(Math.sqrt(v / max) * CONTAM_PALETTE.length));
        return CONTAM_PALETTE[idx];
      }
      case 'tri': {
        const c = state.tri.densityByFips.get(fips);
        const v = c ? c.value : 0;
        if (!v) return NO_DATA;
        const max = state.tri._densityMax || 1;
        const idx = Math.min(TRI_PALETTE.length - 1,
          Math.floor(Math.sqrt(v / max) * TRI_PALETTE.length));
        return TRI_PALETTE[idx];
      }
      case 'landfill_density': {
        const c = state.landfill.densityByFips.get(fips);
        const v = c ? c.value : 0;
        if (!v) return NO_DATA;
        const max = state.landfill._densityMax || 1;
        const idx = Math.min(LANDFILL_PALETTE.length - 1,
          Math.floor(Math.sqrt(v / max) * LANDFILL_PALETTE.length));
        return LANDFILL_PALETTE[idx];
      }
      case 'pfas_density': {
        const c = state.pfas.densityByFips.get(fips);
        const v = c ? c.value : 0;
        if (!v) return NO_DATA;
        const max = state.pfas._densityMax || 1;
        const idx = Math.min(PFAS_PALETTE.length - 1,
          Math.floor(Math.sqrt(v / max) * PFAS_PALETTE.length));
        return PFAS_PALETTE[idx];
      }
      case 'ust_density': {
        const c = state.ust.densityByFips.get(fips);
        const v = c ? c.value : 0;
        if (!v) return NO_DATA;
        const max = state.ust._densityMax || 1;
        const idx = Math.min(UST_PALETTE.length - 1,
          Math.floor(Math.sqrt(v / max) * UST_PALETTE.length));
        return UST_PALETTE[idx];
      }
      case 'air_coverage': {   // binary: has an air monitor vs the coverage gap
        const c = state.air.coverageByFips.get(fips);
        if (!c) return NO_DATA;
        return c.has_monitor ? AIR_COV_HAS : AIR_COV_NONE;
      }
      default: {   // pesticide
        const c = state.countyByFips.get(fips);
        return colorFor(c ? c.value : 0, state.breaks, state.palette);
      }
    }
  }

  // Choropleths that are painted by their OWN polygon layer (not the county base):
  // the county fills must be transparent so that layer reads through.
  function paintsCountiesTransparent(which) {
    return which === 'none' || which === 'air_toxics';
  }

  function styleFor(feature) {
    // "None" (and the tract-level air-toxics layer) = no county fill: transparent
    // so the base map, point overlays, or tract polygons read cleanly.
    if (paintsCountiesTransparent(state.activeChoropleth)) {
      return { fillColor: NO_DATA, fillOpacity: 0, color: '#2a3344', weight: 0.5 };
    }
    return {
      fillColor: fillColorForActive(feature.id),
      fillOpacity: 0.82,
      color: '#0d1117',
      weight: 0.7,
    };
  }

  function highlightStyle() {
    // Under "None", highlight the outline only — don't paint a fill that would
    // cover the point overlays the user is trying to see.
    if (paintsCountiesTransparent(state.activeChoropleth)) {
      return { weight: 2.0, color: '#f0b429', fillOpacity: 0 };
    }
    return { weight: 2.2, color: '#f0b429', fillOpacity: 0.92 };
  }

  // ---------- Historic topographic maps (USGS HTMC, 1905-1906) ----------
  //
  // Self-hosted XYZ tiles built from two public-domain USGS Historical
  // Topographic Map Collection GeoTIFFs (Wyandotte 1906, Detroit 1905) by
  // scripts/build_historic_topo_tiles.py — collar-clipped to the quad
  // neatlines and reprojected to the slippy grid. Deliberately NOT Esri's
  // USGS_Historical_Topographic_Maps ImageServer: it answers anonymously
  // today but its item is tagged "Requires Subscription", so we never ship
  // a dependency on it.
  //
  // FRAMING (load-bearing): these sheets show where water WAS in 1905-1906.
  // That is ALL this layer shows. It is not a contamination layer; nothing
  // here may imply fill, dumping, or an inferred link between historic water
  // and any modern record. The pane sits below every polygon/marker pane and
  // never receives pointer events.
  const HTOPO_URL = '/static/tiles/historic_topo/{z}/{x}/{y}.png';
  // Exact extent of the clipped two-quad mosaic (from the build's meta.json);
  // Leaflet requests no tiles outside it.
  const HTOPO_BOUNDS = L.latLngBounds([[41.99216, -83.265381], [42.504503, -82.990723]]);
  const HTOPO_ATTR = 'Historic topo: <a href="https://www.usgs.gov/programs/national-geospatial-program/historical-topographic-maps-preserving-past" target="_blank" rel="noopener">USGS HTMC</a> (Wyandotte 1906, Detroit 1905), public domain';

  function historicTopoPane() {
    if (!state.map.getPane('historictopo')) {
      const p = state.map.createPane('historictopo');
      p.style.zIndex = 350;             // above basemap (200), below the county
                                        // overlay pane (400) and all marker panes
      p.style.pointerEvents = 'none';   // never intercept a click
    }
    return 'historictopo';
  }

  function renderHistoricTopo() {
    if (state.historicTopo.layer) {
      state.historicTopo.layer.remove();
      state.historicTopo.layer = null;
    }
    if (!state.historicTopo.on) return;
    state.historicTopo.layer = L.tileLayer(HTOPO_URL, {
      pane: historicTopoPane(),
      bounds: HTOPO_BOUNDS,
      minNativeZoom: 9, maxNativeZoom: 15,    // z15 ≈ the sheets' ~5 m/px scan
      minZoom: 5, maxZoom: 19,
      opacity: state.historicTopo.opacity,
      attribution: HTOPO_ATTR,
    }).addTo(state.map);
  }

  // Water-only companion layer: the blue ink color-extracted from the same
  // sheets (graded alpha, tinted cyan — the actual lithography, nothing
  // traced). Fully independent of the topo layer: its own tiles, pane,
  // toggle, opacity and deep-link code, and it works with the sheets off.
  const HWATER_URL = '/static/tiles/historic_water/{z}/{x}/{y}.png';
  const HWATER_ATTR = 'Historic water: color-extracted from <a href="https://www.usgs.gov/programs/national-geospatial-program/historical-topographic-maps-preserving-past" target="_blank" rel="noopener">USGS HTMC</a> sheets (1905–1906), public domain';

  function historicWaterPane() {
    if (!state.map.getPane('historicwater')) {
      const p = state.map.createPane('historicwater');
      p.style.zIndex = 360;             // above the topo sheets (350), still far
                                        // below overlay polygons (400) + markers
      p.style.pointerEvents = 'none';   // never intercept a click
    }
    return 'historicwater';
  }

  function renderHistoricWater() {
    if (state.historicWater.layer) {
      state.historicWater.layer.remove();
      state.historicWater.layer = null;
    }
    if (!state.historicWater.on) return;
    state.historicWater.layer = L.tileLayer(HWATER_URL, {
      pane: historicWaterPane(),
      bounds: HTOPO_BOUNDS,             // same two-quad mosaic grid as the sheets
      minNativeZoom: 9, maxNativeZoom: 15,
      minZoom: 5, maxZoom: 19,
      opacity: state.historicWater.opacity,
      attribution: HWATER_ATTR,
    }).addTo(state.map);
  }

  // ---------- persistent selected-county outline ----------
  // Distinct from the hover highlight: a brighter, thicker gold border that
  // stays until another county is clicked (or the same one clicked again).
  const SELECTED_STYLE = { color: '#ffd23f', weight: 4, opacity: 1, dashArray: null };

  function layerForFips(fips) {
    let found = null;
    if (state.geoLayer) {
      state.geoLayer.eachLayer((l) => {
        if (l.feature && l.feature.id === fips) found = l;
      });
    }
    return found;
  }

  // Reset to the base choropleth style, then draw the bold selection border on
  // top and raise it so the outline is always visible above the fill.
  function applySelectedBorder(layer) {
    if (!layer || !state.geoLayer) return;
    state.geoLayer.resetStyle(layer);
    layer.setStyle(SELECTED_STYLE);
    layer.bringToFront();
  }

  // Re-apply the selection after any full restyle (setStyle wipes it).
  function restyleSelection() {
    if (state.selectedFips) applySelectedBorder(layerForFips(state.selectedFips));
  }

  function selectCounty(fips) {
    const prev = state.selectedFips;
    if (prev && prev !== fips) {
      const pl = layerForFips(prev);
      if (pl) state.geoLayer.resetStyle(pl);
    }
    state.selectedFips = fips;
    applySelectedBorder(layerForFips(fips));
  }

  function clearSelectedCounty() {
    const prev = state.selectedFips;
    state.selectedFips = null;
    if (prev) {
      const pl = layerForFips(prev);
      if (pl) state.geoLayer.resetStyle(pl);
    }
  }

  // Make the county panel the primary sidebar view (replacing the statewide
  // panel) and bring it clearly into view, so clicking a county immediately
  // shows that county — no scrolling to find it.
  function showCountyPanel() {
    hide($('statewide-panel'));
    show($('county-panel'));
    const p = $('county-panel');
    if (isMobile()) {
      // Phone: the county detail slides up as a bottom sheet over the map.
      document.body.classList.remove('m-layers-open');
      document.body.classList.add('m-detail-open');
      p.scrollTop = 0;
      if (window._mPushSheet) window._mPushSheet();   // back gesture closes the sheet
    } else if (window.innerWidth <= 900) {
      // Small stacked window: the right sidebar is below the map — scroll to it.
      try { p.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (e) {}
    } else {
      const sb = p.closest('.sidebar');
      if (sb) sb.scrollTop = 0;   // county panel is now first in the sidebar
    }
    // Brief header flash so it's obvious where attention should go.
    p.classList.remove('flash');
    void p.offsetWidth;           // reflow to restart the animation
    p.classList.add('flash');
  }

  // Return to the statewide overview and clear the county selection.
  function closeCountyPanel() {
    hide($('county-panel'));
    show($('statewide-panel'));
    document.body.classList.remove('m-detail-open');   // close the mobile sheet
    clearSelectedCounty();
    clearDriftZone();
    clearPlacePin();                                    // remove any place-search pin
    hide($('place-context'));
  }

  // Download the per-county data export (a ZIP of one CSV per dataset + README),
  // built server-side on request. Shows a loading state while the ZIP builds and
  // surfaces a clear message on failure rather than failing silently.
  async function downloadCountyExport() {
    const fips = state.selectedFips;
    if (!fips) return;
    const btn = $('county-export');
    const status = $('county-export-status');
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = '⏳ Preparing ZIP…';
    if (status) { status.className = 'county-export-status'; status.textContent = 'Building your download — this can take a few seconds for large counties.'; }
    try {
      const resp = await fetch(`/api/county/${encodeURIComponent(fips)}/export`);
      if (!resp.ok) throw new Error(`server returned ${resp.status}`);
      const blob = await resp.blob();
      // filename from Content-Disposition, falling back to a sensible default
      let name = `county-${fips}-data.zip`;
      const cd = resp.headers.get('Content-Disposition') || '';
      const mm = cd.match(/filename="?([^"]+)"?/i);
      if (mm) name = mm[1];
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
      if (status) { status.className = 'county-export-status ok'; status.textContent = `Downloaded ${name} (${(blob.size / 1024).toFixed(0)} KB).`; }
    } catch (err) {
      if (status) { status.className = 'county-export-status err'; status.textContent = 'Sorry — the export could not be generated. Please try again in a moment.'; }
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  }

  // Clicking the map polygon toggles selection; search/list clicks call
  // openCounty directly (which also selects).
  function onCountyClick(fips) {
    // Mark the moment so the map-background 'click' that also fires for this
    // same tap doesn't immediately deselect the county (see initMap).
    state._skipMapClick = Date.now();
    if (state.selectedFips === fips) {
      closeCountyPanel();          // clicking the selected county again → back to statewide
    } else {
      openCounty(fips);
    }
  }

  function renderChoropleth() {
    if (!state.geojson) return;
    if (state.geoLayer) state.geoLayer.remove();
    state.geoLayer = L.geoJSON(state.geojson, {
      style: styleFor,
      onEachFeature: (feature, layer) => {
        layer.on('mouseover', (e) => {
          // Don't hover-highlight the selected county — keep its bold outline.
          if (feature.id !== state.selectedFips) {
            e.target.setStyle(highlightStyle());
            e.target.bringToFront();
          }
          showTooltip(feature, e.originalEvent);
        });
        layer.on('mousemove', (e) => showTooltip(feature, e.originalEvent));
        layer.on('mouseout', (e) => {
          if (feature.id === state.selectedFips) applySelectedBorder(e.target);
          else state.geoLayer.resetStyle(e.target);
          hide($('tooltip'));
        });
        layer.on('click', () => onCountyClick(feature.id));
      },
    }).addTo(state.map);
    state.map.fitBounds(state.geoLayer.getBounds(), { padding: [10, 10] });
    restyleSelection();
  }

  // Tooltip shows only the metric for the active choropleth, so the county
  // name is always followed by exactly one relevant value.
  function tooltipBody(fips) {
    switch (state.activeChoropleth) {
      case 'none':
        return '';   // county name only — coloring is off
      case 'contam_density': {
        const c = state.contam.densityByFips.get(fips);
        return (c && c.value)
          ? `<div><span class="muted">Contamination sites in county:</span> <span class="v">${c.value}</span></div>`
          : '<div class="muted">No mapped sites</div>';
      }
      case 'tri': {
        const c = state.tri.densityByFips.get(fips);
        if (!c || !c.value) return '<div class="muted">No TRI releases reported</div>';
        return `<div><span class="muted">${triMetricLabel(state.tri.metric)}:</span> <span class="v">${fmtLbs(c.value)}</span><span class="muted">/yr</span></div>
             <div><span class="muted">TRI facilities:</span> <span class="v">${c.facilities || 0}</span></div>`;
      }
      case 'landfill_density': {
        const c = state.landfill.densityByFips.get(fips);
        if (!c || !c.value) return '<div class="muted">No mapped landfills</div>';
        const haz = c.hazardous ? ` <span class="muted">(${c.hazardous} hazardous)</span>` : '';
        return `<div><span class="muted">Landfills &amp; waste facilities:</span> <span class="v">${c.value}</span>${haz}</div>`;
      }
      case 'pfas_density': {
        const c = state.pfas.densityByFips.get(fips);
        if (!c || !c.value) return '<div class="muted">No mapped PFAS sites</div>';
        const aoi = c.aois ? ` <span class="muted">(${c.aois} area${c.aois > 1 ? 's' : ''} of interest)</span>` : '';
        return `<div><span class="muted">PFAS sites &amp; AOIs:</span> <span class="v">${c.value}</span>${aoi}</div>`;
      }
      case 'ust_density': {
        const c = state.ust.densityByFips.get(fips);
        if (!c || !c.value) return '<div class="muted">No open leaking releases</div>';
        const s = c.open_sites ? ` <span class="muted">(${c.open_sites} site${c.open_sites > 1 ? 's' : ''})</span>` : '';
        return `<div><span class="muted">Open leaking UST releases:</span> <span class="v">${c.value}</span>${s}</div>`;
      }
      case 'air_coverage': {
        const c = state.air.coverageByFips.get(fips);
        if (c && c.has_monitor) {
          return `<div><span class="muted">Air monitors:</span> <span class="v">${c.active_site_count || 1}</span> <span class="muted">active site${(c.active_site_count || 1) > 1 ? 's' : ''}</span></div>`;
        }
        return '<div class="muted">No air monitor — this county is not measured</div>';
      }
      default: {   // pesticide
        const c = state.countyByFips.get(fips);
        if (!c) return '<div class="muted">No pesticide data</div>';
        const compounds = `<div><span class="muted">Compounds applied:</span> <span class="v">${c.compound_count}</span></div>`;
        if (state.normalize === 'per_sq_mile') {
          return `<div><span class="muted">Pesticide applied:</span> <span class="v">${fmtLbs(c.value)}/mi²</span></div>
             <div><span class="muted">Total applied:</span> <span class="v">${fmtLbs(c.total_lbs)}</span></div>
             ${compounds}`;
        }
        if (state.normalize === 'per_acre') {
          const acreLine = c.cropland_acres
            ? `<div><span class="muted">Cropland:</span> <span class="v">${Math.round(c.cropland_acres).toLocaleString()} ac</span></div>` : '';
          return `<div><span class="muted">Pesticide intensity:</span> <span class="v">${fmtLbs(c.value)}/acre</span></div>
             <div><span class="muted">Total applied:</span> <span class="v">${fmtLbs(c.total_lbs)}</span></div>
             ${acreLine}
             ${compounds}`;
        }
        return `<div><span class="muted">Pesticide applied:</span> <span class="v">${fmtLbs(c.value)}</span></div>
             ${compounds}`;
      }
    }
  }

  function showTooltip(feature, evt) {
    const tt = $('tooltip');
    tt.innerHTML = `<strong>${feature.properties.name} County</strong>${tooltipBody(feature.id)}`;
    tt.style.left = (evt.pageX + 14) + 'px';
    tt.style.top  = (evt.pageY + 12) + 'px';
    show(tt);
  }

  // ---------- legend ----------
  // Labels shown in the "Currently showing" indicator + legend heading.
  function activeChoroplethLabel() {
    switch (state.activeChoropleth) {
      case 'none':   return 'None (no county coloring)';
      case 'contam_density': return 'Contamination site density';
      case 'tri':    return `TRI toxic releases — ${triMetricLabel(state.tri.metric).toLowerCase()}`;
      case 'landfill_density': return 'Landfill density';
      case 'pfas_density': return 'PFAS site density';
      case 'ust_density': return 'Open leaking storage-tank releases';
      case 'air_toxics': return 'Air toxics cancer risk';
      case 'air_coverage': return 'Air monitor coverage (which counties are measured)';
      default:       return `Pesticide — ${pestFilterLabel()}`;
    }
  }

  // Plain-language label for the current TRI choropleth pathway sub-option.
  function triMetricLabel(m) {
    return ({
      total: 'Total releases', air: 'Air releases', water: 'Water releases',
      land: 'Land releases', pfas: 'PFAS releases',
    })[m] || 'Total releases';
  }

  function pestFilterLabel() {
    if (state.compound) return state.compound;
    const cat = { all: 'all compounds', herbicide: 'herbicides', insecticide: 'insecticides',
      fungicide: 'fungicides', growth_regulator: 'growth regulators', other: 'other / fumigants' };
    return cat[state.category] || 'all compounds';
  }

  // A simple low→high swatch strip (used by layers whose units aren't lbs).
  function paletteStrip(el, palette) {
    for (let i = 0; i < palette.length; i++) {
      const div = document.createElement('div');
      div.className = 'bucket plain';
      div.style.background = palette[i];
      el.appendChild(div);
    }
  }

  function renderLegend() {
    const el = $('legend');
    const note = $('legend-units');
    el.innerHTML = '';
    switch (state.activeChoropleth) {
      case 'none':
        note.textContent = 'County coloring off — showing point overlays only';
        break;
      case 'pesticide': {
        const max = state.pestStats ? state.pestStats.max : 0;
        if (!state.breaks.length) {
          el.innerHTML = '<div class="muted small">No data for this year/filter</div>';
        } else {
          const edges = [0, ...state.breaks, max];
          for (let i = 0; i < state.palette.length; i++) {
            const lo = edges[i], hi = edges[i + 1];
            const div = document.createElement('div');
            div.className = 'bucket';
            div.style.background = state.palette[i];
            div.textContent = fmtLbs(hi).replace(' lbs', '');
            div.title = `${fmtLbs(lo)} – ${fmtLbs(hi)}`;
            el.appendChild(div);
          }
        }
        note.textContent = state.normalize === 'per_sq_mile'
          ? 'lbs per square mile (lower → higher)'
          : state.normalize === 'per_acre'
          ? 'lbs per cropland acre — urban counties blank (lower → higher)'
          : 'lbs applied (lower → higher)';
        break;
      }
      case 'contam_density':
        paletteStrip(el, CONTAM_PALETTE);
        note.textContent = 'contamination sites per county (lower → higher)';
        break;
      case 'tri':
        paletteStrip(el, TRI_PALETTE);
        note.textContent = `${triMetricLabel(state.tri.metric).toLowerCase()} · lbs/yr` +
          (state.tri.latestYear ? ` (${state.tri.latestYear})` : '') + ' (lower → higher)';
        break;
      case 'landfill_density':
        paletteStrip(el, LANDFILL_PALETTE);
        note.textContent = 'active landfills & waste facilities per county (lower → higher)';
        break;
      case 'pfas_density':
        paletteStrip(el, PFAS_PALETTE);
        note.textContent = 'PFAS sites & areas of interest per county (lower → higher)';
        break;
      case 'ust_density':
        paletteStrip(el, UST_PALETTE);
        note.textContent = 'open leaking storage-tank releases per county (lower → higher)';
        break;
      case 'air_toxics': {
        const pal = (state.airToxics.legend && state.airToxics.legend.palette) || [];
        if (pal.length) paletteStrip(el, pal);
        note.textContent = 'modeled air toxics cancer risk per census tract, in a million '
          + '(lower → higher) · SCREENING estimate, not measured air';
        break;
      }
      case 'air_coverage': {
        el.innerHTML =
          `<div class="bucket" style="background:${AIR_COV_HAS}">Has monitor</div>`
          + `<div class="bucket" style="background:${AIR_COV_NONE}">No monitor</div>`;
        const s = state.air.coverageSummary;
        note.textContent = s
          ? `${s.without} of 83 counties have NO air monitor — not measured (a gap, not clean air)`
          : 'which counties have an air monitor vs. none';
        break;
      }
    }
    renderMarkerKeys();
  }

  // Small key entries for whatever point/marker overlays are stacked on top.
  const MARKER_KEYS = [
    { on: () => state.water.showSites,       c: '#f0b429', t: 'Water monitoring sites' },
    { on: () => state.water.showWatersheds,  c: '#8db0ff', t: 'HUC-8 watersheds' },
    { on: () => state.contam.showSites,      c: '#f85149', t: 'Contamination sites' },
    { on: () => state.contam.showZones,      c: '#e8873c', t: 'Contamination impact zones' },
    { on: () => state.spraying.showMarkers,  c: '#5dbb63', t: 'Spraying programs (directory)' },
    { on: () => state.cws.on,                c: '#4aa3ff', t: 'Drinking water systems (dashed = EPA estimate, solid = from records; red = unresolved health-based violation)' },
    { on: () => state.coalAsh.showMarkers,   c: '#e3a008', t: 'Coal ash sites (color = closure status; ⚠ = unlined)' },
    { on: () => state.tri.showSites,         c: '#d9772f', t: 'TRI facilities (size/red = more released)' },
    { on: () => state.landfill.showSites,    c: '#d96b35', t: 'Landfills & waste facilities (by type)' },
    { on: () => state.air.showSites,         c: '#2dd4bf', t: 'Air monitors (EPA AQS — measured concentrations)' },
    { on: () => state.wind.showRoses,        c: '#3fb950', t: 'Wind roses (Apr–Sep)' },
    { on: () => state.wind.showDrift,        c: '#e8873c', t: 'Drift arrows (downwind)' },
  ];
  function renderMarkerKeys() {
    let mk = $('legend-markers');
    if (!mk) {
      mk = document.createElement('div');
      mk.id = 'legend-markers';
      mk.className = 'legend-markers';
      $('legend-units').after(mk);
    }
    const active = MARKER_KEYS.filter((k) => k.on());
    let html = active.length
      ? '<div class="mk-title">Overlays on top</div>' + active.map((k) =>
          `<div class="mk"><span class="mk-dot" style="background:${k.c}"></span>${k.t}</div>`).join('')
      : '';
    // Water-site severity key — makes the two DISTINCT standards explicit so
    // the violet aquatic-life color is never read as a red drinking-water one.
    if (state.water.showSites) {
      html += '<div class="mk-title" style="margin-top:8px">Water sites</div>' +
        `<div class="mk"><span class="mk-dot" style="background:${WQ_COLOR.exceeds_mcl}"></span>exceeds drinking-water MCL (human)</div>` +
        `<div class="mk"><span class="mk-dot" style="background:${WQ_COLOR.exceeds_benchmark}"></span>exceeds aquatic-life benchmark (ecological)</div>` +
        `<div class="mk"><span class="mk-dot" style="background:${WQ_COLOR.detected}"></span>detected, within limits</div>` +
        `<div class="mk"><span class="mk-dot" style="background:${WQ_COLOR.tested_no_detect}"></span>tested, none detected</div>`;
    }
    // Landfill type/status key — markers are colored by facility type.
    if (state.landfill.showSites && state.landfill.legend) {
      html += '<div class="mk-title" style="margin-top:8px">Landfills · by type</div>' +
        state.landfill.legend.categories.map((t) =>
          `<div class="mk"><span class="mk-dot" style="background:${t.color}"></span>${t.glyph} ${t.label}</div>`
        ).join('');
    }
    // Golf-course ownership key — pins/footprints are colored by ownership,
    // which is what determines records access (public = FOIA-able).
    if (state.golf.showSites && state.golf.legend) {
      html += '<div class="mk-title" style="margin-top:8px">Golf courses · ownership</div>' +
        state.golf.legend.ownership.map((o) =>
          `<div class="mk"><span class="mk-dot" style="background:${o.color}"></span>${o.glyph} ${o.label}</div>`
        ).join('') +
        '<div class="mk mk-sub">Footprint = land under turf management · locations only, no pesticide amounts</div>';
    }
    // Part 201 key — ONE color for all EGLE determinations (their wording is a
    // status, not a scale) + grey for "no determination" + the restriction gold.
    if (state.part201.showSites) {
      html += '<div class="mk-title" style="margin-top:8px">Part 201 state cleanup sites</div>' +
        `<div class="mk"><span class="mk-dot" style="background:${P201_COLOR}"></span>EGLE risk condition recorded (verbatim in popup — not a severity scale)</div>` +
        `<div class="mk"><span class="mk-dot" style="background:${P201_NA_COLOR}"></span>no determination recorded</div>` +
        (state.part201.showRestrictions
          ? `<div class="mk"><span class="mk-dot" style="background:${P201_LUR_COLOR}"></span>🔒 land use restriction (deed restriction on file)</div>` : '');
    }
    // PFAS key — confirmed Sites vs Areas of Interest and the sampling kinds.
    if (state.pfas.showSites && state.pfas.legend) {
      html += '<div class="mk-title" style="margin-top:8px">PFAS · MPART</div>' +
        state.pfas.legend.kinds.filter((k) => state.pfas.filters[k.key] !== false).map((k) =>
          `<div class="mk"><span class="mk-dot" style="background:${k.color}"></span>${k.glyph} ${k.label}</div>`
        ).join('') +
        '<div class="mk mk-sub">AOI = area under investigation · public water shown as hexbin areas</div>';
    }
    // UST key — open leaking (prominent) vs closed vs licensed (muted).
    if (state.ust.showSites && state.ust.legend) {
      html += '<div class="mk-title" style="margin-top:8px">Storage tanks · EGLE</div>' +
        state.ust.legend.categories.filter((c) => state.ust.filters[c.key] !== false).map((c) =>
          `<div class="mk"><span class="mk-dot" style="background:${c.color}"></span>${c.glyph} ${c.short}</div>`
        ).join('') +
        '<div class="mk mk-sub">Part 213 leaking ≠ Part 211 licensed · locations vary in accuracy</div>';
    }
    // Spraying-programs type key — the markers are colored by program type.
    if (state.spraying.showMarkers && state.spraying.types.length) {
      html += '<div class="mk-title" style="margin-top:8px">Spraying programs · by type</div>' +
        state.spraying.types.map((t) =>
          `<div class="mk"><span class="mk-dot" style="background:${t.color}"></span>${t.glyph} ${t.label}</div>`
        ).join('');
    }
    // Watershed color-scale legend (the layer is a choropleth by detections).
    if (state.water.showWatersheds) {
      html += '<div class="mk-title" style="margin-top:8px">Watersheds · pesticide detections</div>' +
        '<div class="ws-legend">' +
        '<span class="ws-sw" style="background:rgba(110,118,129,0.35)"></span>none' +
        '<span class="ws-sw" style="background:rgba(56,142,201,0.45)"></span>low' +
        '<span class="ws-sw" style="background:rgba(56,142,201,0.8)"></span>high' +
        '<span class="ws-sw" style="background:rgba(248,81,73,0.72)"></span>MCL exc.' +
        '</div>';
    }
    // AOC key — Active vs Delisted is a STATUS distinction (hue + dashed outline),
    // deliberately NOT a severity ramp. Delisted is not a "better" color.
    if (state.aoc.showAreas) {
      html += '<div class="mk-title" style="margin-top:8px">Areas of Concern · status</div>' +
        `<div class="mk"><span class="mk-dot" style="background:${AOC_COLOR.active}"></span>Active AOC</div>` +
        `<div class="mk"><span class="mk-dot" style="background:${AOC_COLOR.delisted};border:1px dashed #cbd5e1"></span>Delisted (status change, not "clean")</div>` +
        '<div class="mk mk-sub">Shaded area = EPA drainage-basin extent, not the impaired corridor</div>';
    }
    mk.innerHTML = html;
  }

  // "Currently showing" indicator — in the layer panel and floating over the map.
  function updateActiveIndicator() {
    const label = activeChoroplethLabel();
    const panel = $('active-layer-name');
    if (panel) panel.textContent = label;
    const badge = $('active-layer-badge');
    if (badge) badge.innerHTML = `<span class="alb-k">Currently showing</span> ${label}`;
    // On mobile the "Layers & filters" button doubles as the current-layer
    // indicator, so keep its label in sync.
    const fabLabel = $('m-fab-label');
    if (fabLabel) fabLabel.textContent = label;
    updateMapHint();          // the "press & hold" hint names the active layer
  }

  // Short plain-language phrase for what long-pressing a county reveals, keyed
  // to the active choropleth (used in the mobile map hint). null = coloring off.
  function layerPeekLabel() {
    switch (state.activeChoropleth) {
      case 'none':           return null;
      case 'contam_density': return 'contamination-site counts';
      case 'tri':            return 'toxic-release amounts';
      case 'landfill_density': return 'landfill counts';
      case 'pfas_density':   return 'PFAS site counts';
      case 'ust_density':    return 'open leaking-tank counts';
      case 'air_toxics':     return null;   // tract-level; not a county peek
      default:               return 'pesticide amounts';
    }
  }

  // Fill the mobile "how to use the map" hint, referencing the active layer so
  // it always tells the user exactly what press-and-hold will show them.
  function updateMapHint() {
    const el = $('map-hint-text');
    if (!el) return;
    const peek = layerPeekLabel();
    el.innerHTML = peek
      ? `👆 <b>Tap</b> a county for full details · ✋ <b>press &amp; hold</b> to see its <b>${peek}</b>`
      : `👆 <b>Tap</b> a county for full details · turn on county coloring, then <b>press &amp; hold</b> to compare values`;
  }

  // Show only the filter panel(s) that belong to the active choropleth. Panels
  // tag themselves with data-layer-filters="pesticide|resp|cancer|contam_density|tri"
  // (space-separated for multiple). The point-overlay section and universal
  // controls (Legend, Water contamination) have no such tag and stay visible,
  // so stackable overlays remain toggleable regardless of the active layer.
  function applyLayerFilterVisibility() {
    const active = state.activeChoropleth;
    document.querySelectorAll('[data-layer-filters]').forEach((el) => {
      const owns = el.getAttribute('data-layer-filters').split(/\s+/).includes(active);
      el.classList.toggle('hidden', !owns);
    });
  }

  // ---------- active choropleth switching (mutually exclusive) ----------
  async function setActiveChoropleth(which) {
    if (!which) return;
    state.activeChoropleth = which;
    // Keep the legacy per-layer flags in sync (county cards + meta text use them).
    state.contam.showDensity = (which === 'contam_density');

    // Show the TRI pathway sub-options only while the TRI choropleth is active.
    const triSub = $('tri-suboptions');
    if (triSub) triSub.classList.toggle('hidden', which !== 'tri');

    loading(true);
    try {
      if (which === 'contam_density') await loadContamDensity();
      if (which === 'tri') await loadTriDensity(state.tri.metric);
      if (which === 'landfill_density') await loadLandfillDensity();
      if (which === 'pfas_density') await loadPfasDensity();
      if (which === 'ust_density') await loadUstDensity();
      if (which === 'air_coverage') await loadAirCoverage();
      // Air toxics is a tract-level canvas layer (not county coloring): lazy-load
      // + show it when selected, and detach it whenever another choropleth is.
      if (which === 'air_toxics') { await loadAirToxics(); showAirToxicsLayer(); }
      else hideAirToxicsLayer();
    } catch (e) {
      console.error(e);
    } finally {
      loading(false);
    }

    if (state.geoLayer) state.geoLayer.setStyle(styleFor);
    restyleSelection();   // setStyle wiped the selection border — re-apply it
    renderLegend();
    updateActiveIndicator();
    refreshCountyHeadline();   // keep an open county's headline in sync
    applyLayerFilterVisibility();

    // Reflect state in the radio group (covers programmatic calls).
    const radio = document.querySelector(`input[name="choropleth"][value="${which}"]`);
    if (radio) radio.checked = true;
    _refreshSectionBadges();
    refreshOverviewCardStates();   // keep the overview grid's on/off styling in sync
  }

  // ---------- choropleth refresh ----------
  async function refreshChoropleth() {
    loading(true);
    try {
      const data = await api('/api/choropleth', {
        year: state.year, category: state.category, compound: state.compound,
        estimate: state.estimate, normalize: state.normalize,
      });
      state.countyByFips.clear();
      const values = [];
      for (const c of data.counties) {
        state.countyByFips.set(c.fips, c);
        if (c.value > 0) values.push(c.value);
      }
      state.breaks = computeBreaks(values, state.palette.length);
      state.pestStats = data.stats;
      if (state.geoLayer) state.geoLayer.setStyle(styleFor);
      restyleSelection();
      renderLegend();
      updateActiveIndicator();
      refreshCountyHeadline();   // pesticide filter changed → refresh headline
    } catch (e) {
      console.error(e);
    } finally {
      loading(false);
    }
  }

  // ---------- Water-quality overlay ----------
  // Red is reserved for human drinking-water (MCL) violations. Aquatic-life
  // benchmark exceedances get a distinct violet so an ecological exceedance is
  // never mistaken for a drinking-water violation.
  const WQ_COLOR = {
    exceeds_mcl:       '#f85149',   // above human drinking-water limit (MCL)
    exceeds_benchmark: '#bc8cff',   // above aquatic-life benchmark (ecological)
    detected:          '#f0b429',
    tested_no_detect:  '#3fb950',
    no_data:           '#6e7681',
  };

  function activeWaterCompound() {
    if (state.water.matchMain && state.compound) return state.compound.toUpperCase();
    return state.water.compound || '';
  }

  // Michigan has thousands of WQP sites, many stacked on the same river reach.
  // Cluster them so dense areas collapse into a count badge and expand into
  // individually-clickable markers as you zoom in / click the cluster.
  function newWaterSiteLayer() {
    if (typeof L.markerClusterGroup === 'function') {
      return L.markerClusterGroup({
        clusterPane: 'water',
        maxClusterRadius: 50,
        chunkedLoading: true,
        showCoverageOnHover: false,
        // Keep clustering active at every zoom so co-located sites collapse into
        // a cluster that *spiderfies* (fans out) on click — otherwise stacked
        // markers on the same river reach would still hide each other and only
        // the top one would be clickable.
        spiderfyOnMaxZoom: true,
        removeOutsideVisibleBounds: true,
      });
    }
    return L.layerGroup();   // graceful fallback if the plugin failed to load
  }

  async function refreshWaterSites() {
    if (state.water.sitesLayer) state.water.sitesLayer.remove();
    state.water.sitesLayer = null;
    if (!state.water.showSites) return;
    const compound = activeWaterCompound();
    const data = await api('/api/water/sites', compound ? { compound } : {});
    const grp = newWaterSiteLayer();
    let detected = 0, exceeds = 0, benchmark = 0, tested = 0;
    for (const s of data.sites) {
      if (s.latitude == null || s.longitude == null) continue;
      if (compound && s.detections === 0) continue;   // filter-mode hides non-detect sites
      const radius = s.exceedances > 0 ? 8
        : (s.benchmark_exceedances > 0 ? 7 : (s.detections > 0 ? 6 : 4));
      const m = L.circleMarker([s.latitude, s.longitude], {
        pane: 'water',                 // render above the choropleth so clicks land
        radius,
        color: '#0d1117', weight: 0.8,
        fillColor: WQ_COLOR[s.severity] || WQ_COLOR.no_data,
        fillOpacity: 0.92,
      });
      // Bind a popup once (with a placeholder) and fill it with the fetched
      // detail each time it opens. Leaflet then owns open/close/reopen, so the
      // same marker reopens reliably instead of only working on the first click.
      m.bindPopup('<div class="wq-popup muted">Loading…</div>', { maxWidth: 340 });
      m._pickName = s.site_name || s.site_id;
      m.on('popupopen', () => openWaterPopup(m, s));
      grp.addLayer(m);
      if (s.severity === 'exceeds_mcl') exceeds++;
      else if (s.severity === 'exceeds_benchmark') benchmark++;
      else if (s.severity === 'detected') detected++;
      else if (s.severity === 'tested_no_detect') tested++;
    }
    grp.addTo(state.map);
    state.water.sitesLayer = grp;
    const lbl = compound ? `${compound} only` : 'all pesticides';
    $('wq-stats').textContent =
      `${exceeds} exceed drinking-water MCL · ${benchmark} exceed aquatic-life benchmark · `
      + `${detected} detected · ${tested} clean (${lbl})`;
  }

  async function openWaterPopup(layer, site) {
    // Reuse already-fetched detail on reopen (no refetch, no "Loading…" flash).
    if (layer._wqBody) { layer.setPopupContent(layer._wqBody); return; }
    const detail = await api(`/api/water/site/${encodeURIComponent(site.site_id)}`);
    const rows = (detail.compound_summary || []).slice(0, 8);
    const body =
      `<div class="wq-popup">
        <h4>${site.site_name || site.site_id}</h4>
        <div class="wq-meta">
          ${site.site_type || 'site'} · ${site.huc8 ? 'HUC-8 ' + site.huc8 + ' · ' : ''}
          ${site.latitude.toFixed(3)}, ${site.longitude.toFixed(3)}
        </div>
        <table>
          <tr><th></th>
            <th class="right" data-tip="How many water samples were tested for this chemical.">Samp.</th>
            <th class="right" data-tip="How many of those samples actually contained the chemical (above the detection limit).">Det.</th>
            <th class="right wq-mcl-h" data-tip="Samples above the EPA legal human drinking-water limit (MCL).">MCL&nbsp;✗</th>
            <th class="right wq-bench-h" data-gloss="aquatic-life benchmark" data-tip="Samples above the USGS/EPA aquatic-life benchmark — a threshold for ecological harm to fish and aquatic insects, not a drinking-water limit.">Aq.&nbsp;life&nbsp;✗</th></tr>
          ${rows.map((r) => {
            const cls = r.exceedances ? 'exceeds' : (r.benchmark_exceedances ? 'exceeds-bench' : (r.detections ? 'detected' : ''));
            const lim = [];
            if (r.mcl) lim.push(`<span class="wq-meta" data-gloss="MCL">MCL ${r.mcl}</span>`);
            if (r.benchmark) lim.push(`<span class="wq-meta wq-bench" data-gloss="aquatic-life benchmark">aq-life ${r.benchmark}</span>`);
            return `
            <tr class="${cls}">
              <td>${chemLink(r.compound, { site: site.site_id, fips: site.county_fips })}${lim.length ? ` <span class="wq-lims">(${lim.join(' · ')} <span class="gloss-term" data-gloss="µg/L" tabindex="0">µg/L</span>)</span>` : ''}</td>
              <td class="right">${r.samples}</td>
              <td class="right">${r.detections}</td>
              <td class="right wq-mcl-c">${r.exceedances || '·'}</td>
              <td class="right wq-bench-c">${r.benchmark_exceedances || '·'}</td>
            </tr>`;
          }).join('')}
        </table>
        <div class="wq-meta wq-legend"><span class="dot mcl"></span>MCL = human drinking-water limit ·
          <span class="dot bench"></span>aquatic-life = ecological (fish/insects), often far lower</div>
        <div class="wq-meta" style="margin-top:6px">
          ${site.organization || ''} · source ${site.source}
        </div>
      </div>`;
    layer._wqBody = body;
    // The popup is already open (bound with a placeholder); just fill it in.
    layer.setPopupContent(body);
  }

  // Fill a watershed by pesticide detections in its water samples (red tint
  // when there are MCL exceedances); grey when nothing was detected.
  function watershedFill(d, e, maxDet) {
    const intensity = maxDet > 0 ? Math.sqrt(d / maxDet) : 0;
    if (e > 0) return `rgba(248,81,73,${(0.35 + 0.5 * intensity).toFixed(2)})`;
    if (d > 0) return `rgba(56,142,201,${(0.28 + 0.5 * intensity).toFixed(2)})`;
    return 'rgba(110,118,129,0.10)';
  }

  function watershedPopupHtml(p) {
    const row = (k, v) => `<div class="row"><span class="k">${k}</span> ${v}</div>`;
    const exc = p.exceedances || 0;
    return `<div class="ws-popup">
      <h4>${p.name || 'Watershed'}</h4>
      <div class="ws-meta">HUC-8 ${p.huc8}</div>
      ${row('Pesticide detections (water):', `<b>${p.detections || 0}</b>` +
        (exc ? ` · <span class="exc">${exc} MCL exceedance${exc > 1 ? 's' : ''}</span>` : ''))}
      ${row('Monitoring sites:', `${p.total_sites || 0} (${p.sites_with_detections || 0} with detections)`)}
      ${row('Contamination sites:', `${p.contam_sites || 0}${p.contam_npl ? ` (${p.contam_npl} Superfund NPL)` : ''}`)}
      ${row('Pesticide applied (approx):', fmtLbs(p.pesticide_lbs || 0))}
      <div class="ws-note">Detections/exceedances are exact; pesticide use is
        approximated from the counties overlapping this watershed.</div>
    </div>`;
  }

  // A SINGLE persistent watershed layer. Toggling just adds/removes it; it is
  // (re)built only when first shown or when the compound filter changes. This
  // avoids the old ghost-layer bug where two overlapping async builds each
  // added an L.geoJSON and only the newest reference could be removed.
  async function refreshWaterWatersheds() {
    // Toggle OFF — synchronous remove, no async gap that could race a toggle-on.
    if (!state.water.showWatersheds) {
      if (state.water.wsLayer && state.map.hasLayer(state.water.wsLayer)) {
        state.map.removeLayer(state.water.wsLayer);
      }
      renderMarkerKeys();
      return;
    }
    const compound = activeWaterCompound();
    // Reuse the already-built layer when the compound is unchanged — instant.
    if (state.water.wsLayer && state.water._wsCompound === compound) {
      if (!state.map.hasLayer(state.water.wsLayer)) state.water.wsLayer.addTo(state.map);
      renderMarkerKeys();
      return;
    }
    // Build for this compound. A monotonically increasing id lets a newer build
    // cancel an older in-flight one, so overlapping builds never each add a layer.
    const buildId = (state.water._wsBuildId = (state.water._wsBuildId || 0) + 1);
    try {
      state.water._wsCache = state.water._wsCache || {};
      const key = compound || '__all__';
      let fc = state.water._wsCache[key];
      if (!fc) {
        fc = await api('/api/water/watersheds', compound ? { compound } : {});
        state.water._wsCache[key] = fc;          // cache so toggles never refetch
      }
      if (buildId !== state.water._wsBuildId) return;   // superseded by a newer build
      // Replace any existing layer with the single new reference.
      if (state.water.wsLayer) { state.map.removeLayer(state.water.wsLayer); state.water.wsLayer = null; }
      if (!fc.features || !fc.features.length) { renderMarkerKeys(); return; }
      let maxDet = 1;
      for (const f of fc.features) maxDet = Math.max(maxDet, f.properties.detections || 0);
      state.water._wsMaxDet = maxDet;
      const baseStyle = (f) => ({
        fillColor: watershedFill(f.properties.detections || 0, f.properties.exceedances || 0, maxDet),
        fillOpacity: 1.0, color: '#8db0ff', weight: 1, dashArray: '3 3',
      });
      // Explicit renderer bound to the watersheds pane so the SVG paths land
      // there (above the county fill, below markers) and remain clickable.
      if (!state.water._wsRenderer) state.water._wsRenderer = L.svg({ pane: 'watersheds' });
      const layer = L.geoJSON(fc, {
        pane: 'watersheds',
        renderer: state.water._wsRenderer,
        style: baseStyle,
        onEachFeature: (feat, lyr) => {
          const p = feat.properties;
          lyr.bindPopup(watershedPopupHtml(p), { maxWidth: 300, className: 'ws-popup-wrap' });
          lyr.on('mouseover', () => lyr.setStyle({ weight: 3, color: '#ffd23f', dashArray: null }));
          lyr.on('mouseout', () => { if (state.water.wsLayer === layer) layer.resetStyle(lyr); });
        },
      });
      state.water.wsLayer = layer;
      state.water._wsCompound = compound;
      // Only display it if still wanted (user may have toggled off during fetch).
      if (state.water.showWatersheds) layer.addTo(state.map);
    } catch (e) {
      console.error('watershed layer failed:', e && e.message, e);
    }
    renderMarkerKeys();
  }

  function refreshAllWaterLayers() {
    refreshWaterSites();
    refreshWaterWatersheds();
  }

  // ========================================================================
  // Great Lakes Areas of Concern (EPA/EGLE) — polygon overlay (see /api/aoc/*)
  // ========================================================================
  // Active vs Delisted is a STATUS distinction (hue + dashed outline), NOT a
  // severity ramp — delisting is a change of status, not a better score. Two
  // delisted AOCs (White Lake, Muskegon Lake) have no EPA boundary file: they are
  // never drawn, but ARE listed in the panel and searchable, opening a detail
  // modal that states plainly no boundary exists. Framing (delisting ≠ clean,
  // basin-extent ≠ impaired corridor, snapshot dates, status-not-a-metric) rides
  // on every popup/modal and is never dropped.
  const AOC_COLOR = { active: '#e8873c', delisted: '#8aa0c8' };

  function aocStyle(status) {
    if (status === 'delisted') {
      return { color: AOC_COLOR.delisted, weight: 2, dashArray: '5 4',
               fillColor: AOC_COLOR.delisted, fillOpacity: 0.10 };
    }
    return { color: AOC_COLOR.active, weight: 2, dashArray: null,
             fillColor: AOC_COLOR.active, fillOpacity: 0.18 };
  }

  async function loadAoc() {
    if (state.aoc.loaded) return;
    const d = await api('/api/aoc/features');
    state.aoc.fc = d;
    state.aoc.noGeom = d.no_geometry || [];
    state.aoc.statewide = d.statewide || null;
    state.aoc.meta = d.meta || null;
    state.aoc.loaded = true;
    renderAocList();
  }

  // Lazy per-AOC detail (BUIs split impaired/removed) loaded on popup open, like
  // the FracFocus wells — keeps the features payload small.
  async function aocDetail(slug) {
    if (state.aoc._detail[slug]) return state.aoc._detail[slug];
    const d = await api('/api/aoc/' + encodeURIComponent(slug));
    state.aoc._detail[slug] = d;
    return d;
  }

  function _aocStatusChip(d) {
    if (d.status === 'delisted') {
      const when = d.delisting_date ? ` ${d.delisting_date}` : '';
      return `<span class="aoc-chip aoc-chip-delisted" data-gloss="delisted" tabindex="0">Delisted${when}</span>`;
    }
    return `<span class="aoc-chip aoc-chip-active" data-gloss="AOC" tabindex="0">Active AOC</span>`;
  }

  function _aocBuiList(items, kind) {
    if (!items || !items.length) {
      return `<div class="aoc-bui-none muted">None ${kind === 'removed' ? 'removed yet' : 'still impaired'}.</div>`;
    }
    return '<ul class="aoc-bui-list">' + items.map((b) => {
      const date = kind === 'removed'
        ? `<span class="aoc-bui-date">${b.removal_date ? 'removed ' + esc(b.removal_date) : 'removed (date not published)'}</span>`
        : '';
      const note = b.note ? ` <span class="aoc-bui-note">(${esc(b.note)})</span>` : '';
      return `<li>${glossSpan(b.bui, b.bui)}${date}${note}</li>`;
    }).join('') + '</ul>';
  }

  // Shared detail markup for both the map popup and the (geometry-less) modal.
  function aocDetailHtml(d) {
    const imp = d.bui_impaired || [], rem = d.bui_removed || [];
    const counties = d.counties || [];
    // Basin-extent caveat, emphasised for the big multi-county basins.
    const basin = d.has_geometry
      ? `<div class="aoc-basin">The shaded area is EPA's <b>drainage-basin extent</b>`
        + (d.county_span > 1 ? ` spanning <b>${d.county_span} counties</b>` : '')
        + ` — not the impaired shoreline/corridor itself. A shaded county is within the basin EPA delineated; it does not mean everywhere inside is contaminated.</div>`
      : `<div class="aoc-basin aoc-nogeom">EPA publishes <b>no boundary file</b> for this AOC in its snapshot, so it is <b>not drawn on the map</b> (and not approximated). Its record and restoration history are shown here.</div>`;
    // Delisting ≠ clean — EPA's own standard, shown wherever an AOC is delisted.
    const delistFrame = d.status === 'delisted'
      ? `<div class="aoc-delist-note"><b>Delisted does not mean clean.</b> EPA delists an AOC when beneficial uses are restored to conditions <i>comparable to non-AOC Great Lakes waters</i>. Residual conditions — capped sediments, standing fish-consumption advisories — can persist.</div>`
      : '';
    // Per-AOC transcription caveat (e.g. Torch Lake's possibly-incomplete list).
    const caveat = d.note ? `<div class="aoc-caveat">⚠ ${esc(d.note)}</div>` : '';
    const countyLine = counties.length
      ? `<div class="aoc-counties"><span class="aoc-k">Counties in basin</span> ${counties.map(esc).join(', ')}</div>`
      : '';
    const prov = `<div class="aoc-prov">Boundaries: ${esc(d.snapshot || 'EPA GLNPO snapshot')} · BUI status transcribed from EPA pages on ${esc(d.transcribed_on || '')}. `
      + `An AOC is a use-impairment <b>status</b>, not a cleanup metric or emissions measure — not comparable to Superfund, TRI, ECHO or measured data.</div>`;
    return `
      <div class="aoc-detail">
        <div class="aoc-head"><h3>${esc(d.name)}</h3> ${_aocStatusChip(d)}</div>
        ${delistFrame}
        ${caveat}
        ${basin}
        ${countyLine}
        <div class="aoc-bui-head"><span class="gloss-term" data-gloss="beneficial use impairment" tabindex="0">Beneficial Use Impairments</span>
          <span class="aoc-bui-counts">${imp.length} impaired · ${rem.length} removed</span></div>
        <div class="aoc-bui-split">
          <div class="aoc-bui-col"><div class="aoc-bui-sub impaired">Still impaired (${imp.length})</div>${_aocBuiList(imp, 'impaired')}</div>
          <div class="aoc-bui-col"><div class="aoc-bui-sub removed">Removed (${rem.length})</div>${_aocBuiList(rem, 'removed')}</div>
        </div>
        ${d.epa_url ? `<a class="aoc-epa" href="${esc(d.epa_url)}" target="_blank" rel="noopener">EPA Area of Concern page ↗</a>` : ''}
        ${prov}
      </div>`;
  }

  function bindAocDetail(lyr, slug, name) {
    lyr.on('popupopen', async () => {
      if (lyr._aocLoaded) return;
      try {
        const d = await aocDetail(slug);
        lyr._aocLoaded = true;
        lyr.setPopupContent(aocDetailHtml(d));
      } catch (e) {
        lyr.setPopupContent(`<div class="aoc-popup"><h3>${esc(name || 'Area of Concern')}</h3>`
          + '<p class="muted small">Could not load AOC detail.</p></div>');
      }
    });
  }

  function renderAoc() {
    if (state.aoc.layer) { state.map.removeLayer(state.aoc.layer); state.aoc.layer = null; }
    state.aoc.byId = {};
    if (!state.aoc.showAreas || !state.aoc.fc || !(state.aoc.fc.features || []).length) {
      renderMarkerKeys();
      return;
    }
    if (!state.aoc._renderer) state.aoc._renderer = L.svg({ pane: 'aoc' });
    const layer = L.geoJSON(state.aoc.fc, {
      pane: 'aoc',
      renderer: state.aoc._renderer,
      style: (f) => aocStyle(f.properties.status),
      onEachFeature: (feat, lyr) => {
        const p = feat.properties;
        state.aoc.byId[p.slug] = lyr;
        lyr.bindPopup('<div class="aoc-popup"><div class="ogw-loading">Loading…</div></div>',
          { maxWidth: 360, className: 'aoc-popup-wrap' });
        bindAocDetail(lyr, p.slug, p.name);
        lyr.on('mouseover', () => lyr.setStyle({ weight: 4 }));
        lyr.on('mouseout', () => { if (state.aoc.layer === layer) layer.resetStyle(lyr); });
      },
    });
    state.aoc.layer = layer;
    if (state.aoc.showAreas) layer.addTo(state.map);
    renderMarkerKeys();
  }

  // Open one AOC by slug (from the panel list, search, or a deep link). A drawn
  // AOC flies to its polygon and opens the popup; a geometry-less one opens the
  // detail modal (there is nothing to fly to, and we never approximate one).
  async function openAocBySlug(slug) {
    state.aoc._shared = slug;           // remembered for "Share this view"
    if (!state.aoc.loaded) await loadAoc();
    const drawn = state.aoc.fc && (state.aoc.fc.features || [])
      .some((f) => f.properties.slug === slug);
    if (!drawn) { openAocModal(slug); return; }
    const cb = $('aoc-areas');
    if (cb) cb.checked = true;
    _refreshSectionBadges();
    state.aoc.showAreas = true;
    renderAoc();
    const lyr = state.aoc.byId[slug];
    if (lyr) {
      if (isMobile()) document.body.classList.remove('m-detail-open', 'm-layers-open');
      try { state.map.fitBounds(lyr.getBounds(), { padding: [30, 30], maxZoom: 11 }); } catch (e) { /* noop */ }
      lyr.openPopup();
    }
    renderMarkerKeys();
  }

  async function openAocModal(slug) {
    const modal = $('aoc-modal');
    const body = $('aoc-modal-body');
    if (!modal || !body) return;
    body.innerHTML = '<p class="muted">Loading…</p>';
    show(modal);
    try {
      const d = await aocDetail(slug);
      body.innerHTML = aocDetailHtml(d);
    } catch (e) {
      body.innerHTML = '<p class="muted">Could not load this Area of Concern.</p>';
    }
  }

  // The panel list — EVERY AOC incl. the two with no boundary file, so they stay
  // reachable. Grouped Active / Delisted; geometry-less ones tagged "no map".
  function renderAocList() {
    const box = $('aoc-list');
    if (!box || !state.aoc.fc) return;
    const items = [];
    (state.aoc.fc.features || []).forEach((f) => items.push({ ...f.properties, has_geometry: true }));
    (state.aoc.noGeom || []).forEach((p) => items.push({ ...p, has_geometry: false }));
    const row = (a) => {
      const sub = a.status === 'delisted'
        ? `delisted${a.delisting_date ? ' ' + esc(a.delisting_date) : ''}`
        : `${a.bui_impaired} of ${a.bui_total} BUIs still impaired`;
      const noMap = a.has_geometry ? '' : '<span class="aoc-li-tag" title="EPA publishes no boundary file">no map</span>';
      return `<button type="button" class="aoc-li" data-aoc="${esc(a.slug)}">`
        + `<span class="aoc-li-dot ${a.status}"></span>`
        + `<span class="aoc-li-main"><span class="aoc-li-name">${esc(a.name)}</span>`
        + `<span class="aoc-li-sub">${sub}</span></span>${noMap}</button>`;
    };
    const active = items.filter((a) => a.status === 'active').sort((a, b) => a.name.localeCompare(b.name));
    const delisted = items.filter((a) => a.status === 'delisted').sort((a, b) => a.name.localeCompare(b.name));
    const sw = state.aoc.statewide;
    const progress = sw
      ? `<div class="aoc-progress">${sw.bui_removed} of ${sw.bui_total} beneficial-use impairments removed statewide · ${sw.bui_impaired} remain</div>`
      : '';
    box.innerHTML = progress
      + `<div class="aoc-li-group">Active (${active.length})</div>` + active.map(row).join('')
      + `<div class="aoc-li-group">Delisted (${delisted.length})</div>` + delisted.map(row).join('');
  }

  async function loadWaterCompounds() {
    const d = await api('/api/water/compounds');
    state.water.compounds = d.compounds;
    const sel = $('wq-compound');
    sel.innerHTML = '<option value="">— all pesticides —</option>';
    for (const c of d.compounds.slice(0, 60)) {
      const o = document.createElement('option');
      o.value = c.compound;
      o.textContent = `${c.compound} (${c.detections} det${c.exceedances ? ', ' + c.exceedances + ' exc.' : ''})`;
      sel.appendChild(o);
    }
  }

  // ---------- composition trend chart (statewide + county) ----------
  const TREND_CAT_COLORS = {
    herbicide: '#3fb950', insecticide: '#f85149',
    fungicide: '#58a6ff', other: '#f0b429',
  };
  const TREND_COMPOUND_COLORS = [
    '#3fb950', '#f85149', '#58a6ff', '#f0b429', '#bc8cff',
    '#ff9e64', '#2ac3de', '#e0af68', '#9ece6a', '#f7768e',
  ];
  const TREND_OTHER_COLOR = '#6b7280';

  function hexA(hex, a) {
    const h = hex.replace('#', '');
    const r = parseInt(h.slice(0, 2), 16);
    const g = parseInt(h.slice(2, 4), 16);
    const b = parseInt(h.slice(4, 6), 16);
    return `rgba(${r},${g},${b},${a})`;
  }

  // A self-contained trend panel: fetches /api/trend for a scope (statewide or a
  // county fips) and renders it in one of four view modes, with a mode toggle,
  // clickable legend, and a breakdown tooltip. Reused for both trend charts.
  // Readable compound name for the "Other" breakdown ("METAM-SODIUM" ->
  // "Metam-Sodium", "1,3-DICHLOROPROPENE" -> "1,3-Dichloropropene").
  const prettyCompound = (s) => String(s || '').toLowerCase().replace(/\b[a-z]/g, (m) => m.toUpperCase());

  // Short, factual context shown with the "Other" breakdown.
  const OTHER_WHY =
    'A high “Other” share usually reflects heavy soil <b>fumigation</b> tied to '
    + 'specific crops (potatoes, carrots, mint) — fumigants are applied at very high '
    + 'rates, so a little acreage produces a lot of poundage. It is rarely a junk category.';
  const OTHER_EXPLAIN =
    '“Other” is the USGS EPest catch-all for pesticide types outside herbicide / '
    + 'insecticide / fungicide:'
    + '<ul>'
    + '<li><b>Fumigants</b> — high-rate soil sterilants applied before planting '
    + '(metam-sodium, metam-potassium, dazomet, chloropicrin, 1,3-dichloropropene); '
    + 'usually the biggest driver of a high “Other” share.</li>'
    + '<li><b>Nematicides</b> — target soil nematodes.</li>'
    + '<li><b>Soil sterilants &amp; desiccants</b> — kill plant matter or dry a crop down pre-harvest.</li>'
    + '<li><b>Plant growth regulators</b> — alter plant growth rather than kill pests (e.g. mepiquat).</li>'
    + '<li><b>Miscellaneous</b> — molluscicides, adjuvants, and anything not in the primary three.</li>'
    + '</ul>';

  function createTrendPanel(opts) {
    const { canvasId, modesId, scopeId, chartKey } = opts;
    const endpoint = opts.endpoint || '/api/trend';
    const catColors = opts.catColors || TREND_CAT_COLORS;
    const totalLabel = opts.totalLabel || 'Total pesticide';
    const totalColor = opts.totalColor || '#3fb950';
    // Params for the fetch; pesticide passes estimate+category, TRI just fips.
    const paramsFor = opts.paramsFor || ((fips) => ({
      fips: fips || '', estimate: state.estimate, category: state.category,
    }));
    let mode = 'category';
    let data = null;

    // "Other" breakdown panel (pesticide trend only — present when the response
    // carries other_breakdown). Created lazily right after the chart box.
    function breakdownEl(create) {
      const existing = document.getElementById(canvasId + '-other');
      if (existing || !create) return existing;
      const canvas = document.getElementById(canvasId);
      if (!canvas) return null;
      const box = canvas.closest('.chart-box') || canvas.parentElement;
      const el = document.createElement('div');
      el.id = canvasId + '-other';
      el.className = 'trend-other hidden';
      box.parentNode.insertBefore(el, box.nextSibling);
      return el;
    }
    function hideBreakdown() {
      const el = breakdownEl(false);
      if (el) el.classList.add('hidden');
    }
    function showOtherBreakdown(year) {
      if (!data || !data.other_breakdown) return;
      const list = data.other_breakdown[String(year)] || [];
      const el = breakdownEl(true);
      if (!el) return;
      if (!list.length) { el.classList.add('hidden'); return; }
      const tot = list.reduce((s, c) => s + c.lbs, 0) || 1;
      const rows = list.map((c) => {
        const pct = c.lbs / tot * 100;
        const sub = c.subtype ? `<span class="to-sub">${esc(c.subtype)}</span>` : '';
        return `<li>${chemLink(c.compound, { label: esc(prettyCompound(c.compound)) })}${sub}`
          + `<span class="to-v">${PMCharts.fmtLbs(c.lbs)} · ${pct.toFixed(pct < 1 ? 1 : 0)}%</span></li>`;
      }).join('');
      el.innerHTML =
        `<div class="to-head"><strong>What’s in “Other” — ${esc(String(year))}`
        + `<span class="muted"> · ${esc((data.scope || '').trim())}</span></strong>`
        + '<button class="to-close" type="button" aria-label="Close">×</button></div>'
        + `<p class="to-note">${OTHER_WHY}</p>`
        + `<ul class="to-list">${rows}</ul>`
        + `<details class="to-what"><summary>What counts as “Other”?</summary>`
        + `<div class="to-what-body">${OTHER_EXPLAIN}</div></details>`;
      el.classList.remove('hidden');
      const x = el.querySelector('.to-close');
      if (x) x.addEventListener('click', hideBreakdown);
      try { el.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch (e) { /* noop */ }
    }

    // Discoverable prompt (pesticide trend only) so users know the bands are
    // clickable/tappable. Shown for the category/percent views (where the click
    // reveals the "Other" breakdown); hidden for the other modes and the TRI trend.
    function updateHint() {
      const canvas = document.getElementById(canvasId);
      if (!canvas) return;
      const box = canvas.closest('.chart-box') || canvas.parentElement;
      let el = document.getElementById(canvasId + '-hint');
      const show = !!(data && data.other_breakdown) && (mode === 'category' || mode === 'percent');
      if (!show) { if (el) el.classList.add('hidden'); return; }
      if (!el) {
        el = document.createElement('p');
        el.id = canvasId + '-hint';
        el.className = 'trend-hint';
        box.parentNode.insertBefore(el, box);   // sits just above the chart
      }
      const verb = isMobile() ? 'Tap' : 'Click';
      el.innerHTML = `<span class="th-ico" aria-hidden="true">👆</span> ${verb} a category band `
        + '(e.g. “Other”) to see which compounds make it up.';
      el.classList.remove('hidden');
    }

    function buildSpec() {
      if (mode === 'total') {
        return {
          stacked: false, pct: false,
          datasets: [{
            label: totalLabel, data: data.total,
            borderColor: totalColor, backgroundColor: hexA(totalColor, 0.15),
            fill: true, borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, tension: 0.25,
          }],
        };
      }
      if (mode === 'compounds') {
        const ds = data.compounds.map((c, i) => {
          const color = c.name === 'All others'
            ? TREND_OTHER_COLOR
            : TREND_COMPOUND_COLORS[i % TREND_COMPOUND_COLORS.length];
          return {
            label: c.name, data: c.values, borderColor: color,
            backgroundColor: hexA(color, 0.5),
            fill: i === 0 ? 'origin' : '-1',
            borderWidth: 1, pointRadius: 0, tension: 0.2,
          };
        });
        return { stacked: true, pct: false, datasets: ds };
      }
      // category or percent (both built from the 4 category bands)
      const cats = data.categories;
      const pct = mode === 'percent';
      const ds = cats.map((c, i) => {
        const vals = pct
          ? c.values.map((v, yr) => {
              const denom = cats.reduce((s, cc) => s + cc.values[yr], 0);
              return denom ? (v / denom * 100) : 0;
            })
          : c.values;
        const color = catColors[c.key] || '#9aa4b2';
        // When a breakdown is available (pesticide trend), thicken the band's
        // outline on hover as a subtle "this is clickable" cue.
        const clickable = !!(data.other_breakdown);
        return {
          label: c.label, data: vals, borderColor: color,
          backgroundColor: hexA(color, 0.5),
          fill: i === 0 ? 'origin' : '-1',
          borderWidth: 1.2, pointRadius: 0, tension: 0.2,
          hoverBorderWidth: clickable ? 3 : 1.2,
          pointHoverRadius: clickable ? 4 : 0,
        };
      });
      return { stacked: true, pct, datasets: ds };
    }

    function render() {
      const ctx = document.getElementById(canvasId);
      if (!ctx || !data) return;
      updateHint();   // keep the "click a band" prompt in sync with the mode
      // Charts are a progressive enhancement — if the Chart.js library failed to
      // load, skip drawing rather than throwing (the data tables still render).
      if (typeof Chart === 'undefined') return;
      const spec = buildSpec();
      const totals = data.total;
      PMCharts.destroyIfExists(state.charts[chartKey]);
      state.charts[chartKey] = new Chart(ctx, {
        type: 'line',
        data: { labels: data.years, datasets: spec.datasets },
        options: {
          responsive: true, maintainAspectRatio: false,
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: {
              display: mode !== 'total', position: 'bottom',
              labels: { boxWidth: 10, boxHeight: 10, padding: 6,
                        font: { size: 10 }, usePointStyle: true },
            },
            tooltip: {
              callbacks: {
                title: (items) => `${items[0].label}`,
                label: (item) => {
                  const v = item.parsed.y;
                  if (spec.pct) return `${item.dataset.label}: ${v.toFixed(1)}%`;
                  const yt = totals[item.dataIndex] || 0;
                  const p = yt ? (v / yt * 100) : 0;
                  return `${item.dataset.label}: ${PMCharts.fmtLbs(v)} (${p.toFixed(0)}%)`;
                },
                footer: (items) => spec.pct ? ''
                  : `Total: ${PMCharts.fmtLbs(totals[items[0].dataIndex])}`,
                // When hovering the "Other" band, reveal its top contributors.
                afterLabel: (item) => {
                  if (!data.other_breakdown || (mode !== 'category' && mode !== 'percent')) return undefined;
                  if (((data.categories[item.datasetIndex] || {}).key) !== 'other') return undefined;
                  const list = data.other_breakdown[String(data.years[item.dataIndex])] || [];
                  if (!list.length) return undefined;
                  const t = list.reduce((s, c) => s + c.lbs, 0) || 1;
                  const lines = list.slice(0, 3).map(
                    (c) => `  • ${prettyCompound(c.compound)} ${(c.lbs / t * 100).toFixed(0)}%`);
                  lines.push(list.length > 3 ? `  +${list.length - 3} more — click to see all`
                                             : '  click to see all');
                  return ['What’s in “Other”:', ...lines];
                },
              },
            },
          },
          // Click a year in the category/percent view to reveal the full "Other"
          // breakdown (with clickable compounds) below the chart.
          onClick: (evt, els, chart) => {
            if (!data.other_breakdown || (mode !== 'category' && mode !== 'percent')) return;
            const pts = chart.getElementsAtEventForMode(evt, 'index', { intersect: false }, false);
            if (!pts.length) return;
            showOtherBreakdown(data.years[pts[0].index]);
          },
          // Pointer cursor over the interactive category bands, so it reads as
          // clickable/tappable (no effect on the non-clickable modes/TRI trend).
          onHover: (evt, els) => {
            const target = evt && evt.native && evt.native.target;
            if (!target) return;
            const interactive = !!data.other_breakdown
              && (mode === 'category' || mode === 'percent') && els.length > 0;
            target.style.cursor = interactive ? 'pointer' : '';
          },
          scales: {
            x: { grid: { color: 'rgba(154,164,178,.08)' },
                 ticks: { maxRotation: 0, autoSkip: true, font: { size: 10 } } },
            y: { stacked: spec.stacked, beginAtZero: true,
                 grid: { color: 'rgba(154,164,178,.08)' },
                 ...(spec.pct ? { min: 0, max: 100 } : {}),
                 ticks: { font: { size: 10 },
                   callback: (v) => spec.pct ? v + '%' : PMCharts.fmtLbs(v) } },
          },
        },
      });
    }

    // Wire the mode toggle once.
    const bar = $(modesId);
    if (bar && !bar._wired) {
      bar._wired = true;
      bar.querySelectorAll('button').forEach((b) => {
        b.addEventListener('click', () => {
          mode = b.dataset.mode;
          bar.querySelectorAll('button').forEach((x) => x.classList.toggle('active', x === b));
          hideBreakdown();   // the "Other" breakdown is category/year-specific
          render();
        });
      });
    }

    async function load(fips) {
      data = await api(endpoint, paramsFor(fips));
      hideBreakdown();   // clear any stale breakdown from a previous scope
      if (scopeId) {
        $(scopeId).textContent = data.scope
          + (data.category_filter ? ` · ${data.category_filter}` : '');
      }
      render();
    }
    return { load };
  }

  // ---------- statewide panel ----------
  // Cross-layer statewide overview grid + highlights. Counts are year-independent,
  // so fetch once and cache; the pesticide detail below still tracks the slider.
  const OV_NUM = (v) => (v == null ? '—' : Number(v).toLocaleString());
  async function renderOverview() {
    const grid = $('overview-grid');
    if (!grid || state._overview) return;   // already rendered
    let d;
    try { d = await api('/api/overview'); } catch (e) { return; }
    state._overview = d;
    state._overviewCards = [];
    grid.innerHTML = '';
    for (const t of d.totals) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ov-card';
      btn.setAttribute('aria-pressed', 'false');
      if (t.tip) btn.setAttribute('data-tip', t.tip + (t.undercount ? ' — ' + t.undercount : ''));
      btn.innerHTML =
        `<span class="ov-val">${esc(t.value_display != null ? t.value_display : OV_NUM(t.value))}</span>`
        + `<span class="ov-label">${esc(t.label)}</span>`
        + (t.sub ? `<span class="ov-sub">${esc(t.sub)}</span>` : '')
        + (t.undercount ? '<span class="ov-flag" aria-hidden="true">†</span>' : '')
        + '<span class="ov-on" aria-hidden="true">on</span>';
      btn.addEventListener('click', () => runOverviewAction(t.action));
      grid.appendChild(btn);
      state._overviewCards.push({ el: btn, action: t.action });
    }
    // The map's layer controls are the source of truth: whenever one changes
    // (from the grid OR the layers panel), re-sync the grid's on/off styling.
    if (!state._overviewSyncWired) {
      state._overviewSyncWired = true;
      document.addEventListener('change', (e) => {
        const t = e.target;
        if (t && (t.name === 'choropleth' || (t.type === 'checkbox' && t.id))) {
          refreshOverviewCardStates();
        }
      });
      const clearBtn = $('overview-clear');
      if (clearBtn) clearBtn.addEventListener('click', clearOverviewLayers);
    }
    refreshOverviewCardStates();
    // highlights
    const wrap = $('overview-notable-wrap');
    const ul = $('overview-notable');
    if (ul && (d.notable || []).length) {
      ul.innerHTML = '';
      for (const n of d.notable) {
        const li = document.createElement('li');
        const clickable = !!n.target;
        if (clickable) {
          li.className = 'clickable';
          li.setAttribute('role', 'button');
          li.setAttribute('tabindex', '0');
          li.title = 'Show this on the map';
        }
        li.innerHTML = `<span class="nt-k">${esc(n.label)}${clickable ? ' <span class="nt-go" aria-hidden="true">→ show on map</span>' : ''}</span>`
          + `<span class="nt-v">${esc(n.value)}</span>`
          + (n.note ? `<span class="nt-note">${esc(n.note)}</span>` : '')
          + (n.source ? `<span class="nt-src">Source: ${esc(n.source)}</span>` : '');
        if (clickable) {
          const go = () => runHighlightAction(n.target);
          li.addEventListener('click', go);
          li.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); }
          });
        }
        ul.appendChild(li);
      }
      if (wrap) show(wrap);
    }
    // Tooltips use document-level delegation, so the new [data-tip] cards are
    // already covered — no re-scan needed.
  }

  // Is the layer/choropleth behind a grid card currently active on the map?
  function overviewActionActive(action) {
    if (!action) return false;
    if (action.type === 'layer') { const cb = $(action.cb); return !!(cb && cb.checked); }
    if (action.type === 'choropleth') return state.activeChoropleth === action.value;
    return false;
  }

  // Sync each card's on/off styling to what's actually on the map (single source
  // of truth = the layer controls), and show "Clear layers" when any stackable
  // marker overlay is on. Called after every grid click, after a choropleth
  // change, and on any layer-control change from the panel.
  function refreshOverviewCardStates() {
    for (const c of (state._overviewCards || [])) {
      const on = overviewActionActive(c.action);
      c.el.classList.toggle('active', on);
      c.el.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
    const clearBtn = $('overview-clear');
    if (clearBtn) {
      const anyOverlay = (state._overviewCards || []).some(
        (c) => c.action && c.action.type === 'layer' && $(c.action.cb) && $(c.action.cb).checked);
      clearBtn.classList.toggle('hidden', !anyOverlay);
    }
  }

  // A stat card is a proper toggle: a marker-overlay card flips its layer on/off
  // (leaving others alone); a choropleth card selects that choropleth, and
  // re-clicking the tile whose choropleth is ALREADY active deselects it to
  // "None" — the same toggle the county-coloring radios have.
  function runOverviewAction(action) {
    if (!action) return;
    if (isMobile()) document.body.classList.remove('m-detail-open');  // reveal the map
    if (action.type === 'layer') {
      const cb = $(action.cb);
      if (cb) { cb.checked = !cb.checked; cb.dispatchEvent(new Event('change', { bubbles: true })); }
    } else if (action.type === 'choropleth') {
      // Re-click of the already-active choropleth tile -> turn coloring off.
      const next = (state.activeChoropleth === action.value) ? 'none' : action.value;
      // setActiveChoropleth also checks the matching radio in the county-coloring
      // panel (incl. "none"), keeping the grid tiles and the panel in sync.
      setActiveChoropleth(next);
    }
    refreshOverviewCardStates();
  }

  // Clear/reset: turn OFF every stackable marker overlay that's currently on
  // (whether enabled from the grid or the layers panel), so the map can be
  // decluttered in one tap. Leaves the base county choropleth as-is.
  function clearOverviewLayers() {
    for (const L of SHARE_LAYERS) {
      const cb = $(L.cb);
      if (cb && cb.checked) { cb.checked = false; cb.dispatchEvent(new Event('change', { bubbles: true })); }
    }
    refreshOverviewCardStates();
  }

  function zoomToCounty(fips) {
    const layer = layerForFips(fips);
    if (layer && layer.getBounds && state.map) {
      try { state.map.fitBounds(layer.getBounds(), { padding: [30, 30], maxZoom: 10 }); } catch (e) { /* noop */ }
    }
  }

  // Which layer/choropleth id a highlight points at, so we can read its current
  // on/off state (single source of truth = the layer controls) rather than
  // assuming the highlight owns it. Returns {choropleth} or {cb}.
  function highlightLayer(target) {
    if (!target) return {};
    if (target.choropleth) return { choropleth: target.choropleth };
    if (target.kind === 'feature') {
      const cfg = _FOCUS[target.focus];
      return { cb: cfg && cfg.cb };
    }
    if (target.kind === 'county') return { cb: target.cb };
    if (target.kind === 'layer') return { cb: target.cb };
    return {};
  }

  // Is the layer/choropleth behind a highlight already showing on the map?
  function highlightActive(target) {
    const L = highlightLayer(target);
    if (L.choropleth) return state.activeChoropleth === L.choropleth;
    if (L.cb) { const cb = $(L.cb); return !!(cb && cb.checked); }
    return false;
  }

  // A "Statewide highlight" click jumps to the exact county / site / facility the
  // number came from: turns on the relevant layer (which flows through the same
  // controls, so the layer panel + totals grid stay in sync) and pans/zooms —
  // opening the feature's popup for a specific site/facility, or zooming to and
  // highlighting the county for a county-level stat. Reveals the map on mobile,
  // where the summary sheet otherwise covers it.
  //
  // Re-clicking a highlight whose layer is ALREADY on toggles it back off — the
  // same click-again-to-deselect behavior the totals-grid tiles have. For a
  // choropleth that means setActiveChoropleth('none'); for a marker overlay it
  // means unchecking its box. We check current state first (never blindly
  // re-activate) so the highlight, totals grid, and layer panel stay in sync.
  async function runHighlightAction(target) {
    if (!target) return;
    if (isMobile()) document.body.classList.remove('m-detail-open', 'm-layers-open');
    if (highlightActive(target)) {
      // OFF re-click: clear the layer/choropleth only, no re-navigation.
      const L = highlightLayer(target);
      if (L.choropleth) {
        setActiveChoropleth('none');   // also unchecks in the county-coloring panel
      } else if (L.cb) {
        const cb = $(L.cb);
        if (cb && cb.checked) { cb.checked = false; cb.dispatchEvent(new Event('change', { bubbles: true })); }
      }
      refreshOverviewCardStates();
      return;
    }
    // ON click: turn the layer on and navigate (existing behavior).
    if (target.choropleth && state.activeChoropleth !== target.choropleth) {
      setActiveChoropleth(target.choropleth);
    }
    if (target.kind === 'feature') {
      // focusFinding enables the site's layer (dispatching `change`, so the panel
      // + grid update), flies to it, and opens its popup.
      await focusFinding(target.focus, target.id || null, Number(target.lat), Number(target.lng));
    } else if (target.kind === 'county') {
      if (target.cb) {
        const cb = $(target.cb);
        if (cb && !cb.checked) { cb.checked = true; cb.dispatchEvent(new Event('change', { bubbles: true })); }
      }
      zoomToCounty(target.fips);
      selectCounty(target.fips);   // persistent gold outline on the county
    } else if (target.kind === 'layer') {
      // Statewide fact that just enables a layer (no single point to fly to),
      // e.g. the AOC restoration-progress callout. Turning the box on flows
      // through the layer controls so the panel + grid stay in sync.
      if (target.cb) {
        const cb = $(target.cb);
        if (cb && !cb.checked) { cb.checked = true; cb.dispatchEvent(new Event('change', { bubbles: true })); }
      }
    }
    refreshOverviewCardStates();
  }

  async function refreshStatewide() {
    renderOverview();   // cross-layer grid (cached; independent of the year slider)
    const data = await api('/api/statewide', { year: state.year, estimate: state.estimate });
    $('state-heading').textContent = 'Statewide overview';
    $('stat-total').textContent      = fmtLbs(data.total_lbs);
    $('stat-compounds').textContent  = data.distinct_compounds.toLocaleString();
    $('stat-counties').textContent   = data.top_counties.length ? '83' : '0';

    const topC = $('top-counties'); topC.innerHTML = '';
    for (const r of data.top_counties) {
      const li = document.createElement('li');
      li.classList.add('clickable');
      li.innerHTML = `<span>${r.name}</span><span class="v">${fmtLbs(r.lbs)}</span>`;
      li.addEventListener('click', () => openCounty(r.fips));
      topC.appendChild(li);
    }

    const topX = $('top-compounds'); topX.innerHTML = '';
    for (const r of data.top_compounds) {
      const li = document.createElement('li');
      li.classList.add('clickable');
      li.innerHTML =
        `<span>${chemLink(r.compound)} <span class="muted small">${r.category}</span></span>` +
        `<span class="v">${fmtLbs(r.lbs)}</span>`;
      li.addEventListener('click', () => {
        $('filter-compound').value = r.compound;
        state.compound = r.compound;
        markFeatured(r.compound);
        refreshAll();
      });
      topX.appendChild(li);
    }

    if (!state.trend.sw) {
      state.trend.sw = createTrendPanel({
        canvasId: 'chart-statewide-trend', modesId: 'trend-modes-sw',
        scopeId: 'trend-scope-sw', chartKey: 'statewideTrend',
      });
    }
    state.trend.sw.load(null);

    // Statewide industrial-releases (TRI) trend — only if the layer has data.
    if (triHasData()) {
      if (!state.tri.trendSw) {
        state.tri.trendSw = createTrendPanel({
          canvasId: 'chart-tri-trend-sw', modesId: 'tri-trend-modes-sw',
          scopeId: 'tri-trend-scope-sw', chartKey: 'triTrendSw',
          endpoint: '/api/tri/trend', catColors: TRI_PATH_COLORS,
          totalLabel: 'Total on-site releases', totalColor: '#d9772f',
          paramsFor: (fips) => ({ fips: fips || '' }),
        });
      }
      state.tri.trendSw.load(null);
    }

    PMCharts.destroyIfExists(state.charts.category);
    const catLabels = data.by_category.map((r) => r.category);
    const catVals   = data.by_category.map((r) => r.lbs || 0);
    const catCols   = catLabels.map((c) => PMCharts.CATEGORY_COLORS[c] || '#9aa4b2');
    state.charts.category = PMCharts.doughnut(
      'chart-category', catLabels, catVals, catCols,
    );
  }

  // ---------- county detail ----------
  // Full "show all N compounds" list under the top-10 chart (collapsed default).
  function renderCountyCompoundsList(compounds) {
    const list = $('county-compounds-all');
    const btn = $('county-compounds-toggle');
    if (!list || !btn) return;
    const n = compounds.length;
    list.innerHTML = compounds.map((r) => {
      const col = PMCharts.CATEGORY_COLORS[r.category] || '#9aa4b2';
      return `<div class="cl-row"><span class="cl-dot" style="background:${col}"></span>` +
        `<span class="cl-name">${chemLink(r.compound, { fips: state.selectedFips })}</span>` +
        `<span class="cl-val">${fmtLbs(r.lbs || 0)}</span></div>`;
    }).join('');
    list.classList.add('hidden');
    const setLabel = (open) => {
      btn.textContent = open ? 'Hide full compound list' : `Show all ${n} compounds ▾`;
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    };
    setLabel(false);
    // Chart already shows the top 10; only offer the toggle when there's more.
    btn.style.display = n > 10 ? '' : 'none';
    btn.onclick = () => {
      const nowHidden = list.classList.toggle('hidden');
      setLabel(!nowHidden);
    };
  }

  // The two "big stat" cards at the top of the county panel reflect whatever
  // layer is currently coloring the map, each clearly labeled with what it is
  // and its units — never a bare number. `data` is the pesticide county payload.
  function renderCountyHeadline(fips, data) {
    const v1 = $('county-total'),   l1 = $('county-total-label');
    const v2 = $('county-density'), l2 = $('county-density-label');
    const card2 = $('county-stat-2');
    const showCard2 = (on) => { if (card2) card2.style.display = on ? '' : 'none'; };
    switch (state.activeChoropleth) {
      case 'contam_density': {
        const c = state.contam.densityByFips.get(fips);
        v1.textContent = (c && c.value) ? String(c.value) : '0';
        l1.textContent = 'Known contamination sites';
        showCard2(false);
        break;
      }
      case 'pfas_density': {
        const c = state.pfas.densityByFips.get(fips);
        v1.textContent = (c && c.value) ? String(c.value) : '0';
        l1.textContent = 'PFAS sites & areas of interest';
        v2.textContent = (c && c.aois) ? String(c.aois) : '0';
        l2.textContent = 'Areas of interest';
        showCard2(true);
        break;
      }
      case 'ust_density': {
        const c = state.ust.densityByFips.get(fips);
        v1.textContent = (c && c.value) ? String(c.value) : '0';
        l1.textContent = 'Open leaking UST releases';
        v2.textContent = (c && c.open_sites) ? String(c.open_sites) : '0';
        l2.textContent = 'Sites with an open release';
        showCard2(true);
        break;
      }
      case 'air_coverage': {
        const c = state.air.coverageByFips.get(fips);
        const has = c && c.has_monitor;
        v1.textContent = has ? String(c.active_site_count || 1) : 'None';
        l1.textContent = has ? 'Active air monitoring sites' : 'No air monitor (not measured)';
        showCard2(false);
        break;
      }
      case 'tri': {
        const c = state.tri.densityByFips.get(fips);
        v1.textContent = (c && c.value) ? fmtLbs(c.value) + '/yr' : '—';
        l1.textContent = `Industrial toxic releases · ${triMetricLabel(state.tri.metric).toLowerCase()} (TRI)`;
        v2.textContent = (c && c.facilities) ? String(c.facilities) : '0';
        l2.textContent = 'TRI facilities';
        showCard2(true);
        break;
      }
      default: {   // pesticide (also when coloring is off)
        v1.textContent = fmtLbs(data.total_lbs);
        l1.textContent = 'Pesticide applied (total)';
        v2.textContent = data.lbs_per_sq_mile != null ? fmtLbs(data.lbs_per_sq_mile) + '/mi²' : '—';
        l2.textContent = 'Pesticide per square mile';
        showCard2(true);
        break;
      }
    }
  }

  // Re-render the headline in place if a county panel is already open (e.g. the
  // user switched the active layer while viewing a county).
  function refreshCountyHeadline() {
    if (!state.selectedFips || !state._countyData) return;
    const panel = $('county-panel');
    if (!panel || panel.classList.contains('hidden')) return;
    renderCountyHeadline(state.selectedFips, state._countyData);
  }

  async function openCounty(fips) {
    showCountyPanel();     // county panel becomes the primary view, brought into view
    renderPlaceContext(fips);  // show/clear the "place is in X County" banner
    selectCounty(fips);    // persistent gold outline
    showDriftZone(fips);   // no-op unless the drift-zone toggle is on
    const data = await api(`/api/county/${fips}`, { year: state.year, estimate: state.estimate });
    $('county-name').textContent = `${data.name} County`;
    $('county-fips').textContent = `FIPS ${data.fips}`;
    $('county-area').textContent = data.area_sq_miles
      ? `${data.area_sq_miles.toFixed(0)} mi²` : '';
    state._countyData = data;
    renderCountyHeadline(fips, data);
    $('county-inspector').href = data.mdard_inspector_url;

    // Industrial contamination list
    renderCountyContamination(data.contamination);
    // Landfills & waste facilities rollup
    renderCountyLandfills(data.landfills);
    // Industrial toxic releases (TRI) — fetched separately (own tables).
    renderCountyTri(fips);

    PMCharts.destroyIfExists(state.charts.countyCompounds);
    state.charts.countyCompounds = PMCharts.horizontalBar(
      'chart-county-compounds',
      data.top_compounds.slice(0, 10).map((r) => r.compound),
      data.top_compounds.slice(0, 10).map((r) => r.lbs || 0),
      data.top_compounds.slice(0, 10).map(
        (r) => PMCharts.CATEGORY_COLORS[r.category] || '#9aa4b2',
      ),
    );
    renderCountyCompoundsList(data.top_compounds);

    PMCharts.destroyIfExists(state.charts.countyCategory);
    state.charts.countyCategory = PMCharts.doughnut(
      'chart-county-category',
      data.by_category.map((r) => r.category),
      data.by_category.map((r) => r.lbs || 0),
      data.by_category.map((r) => PMCharts.CATEGORY_COLORS[r.category] || '#9aa4b2'),
    );

    if (!state.trend.cty) {
      state.trend.cty = createTrendPanel({
        canvasId: 'chart-county-trend', modesId: 'trend-modes-cty',
        scopeId: 'trend-scope-cty', chartKey: 'countyTrend',
      });
    }
    state.trend.cty.load(fips);

    const tbl = $('county-crops');
    if (data.crops.length === 0) {
      tbl.innerHTML = '<tr><td class="muted small">No NASS crop data loaded — set NASS_API_KEY to enable.</td></tr>';
    } else {
      tbl.innerHTML = data.crops.map((c) => `
        <tr class="crop-row clickable" role="button" tabindex="0"
            data-crop="${esc(c.crop)}"
            data-acres="${c.acres_harvested != null ? c.acres_harvested : ''}"
            data-year="${esc(c.year)}"
            title="Michigan pesticide estimates for ${esc(c.crop)}">
          <td>${c.crop} <span class="crop-go" aria-hidden="true">→</span></td>
          <td class="year">${c.year}</td>
          <td class="val">${c.acres_harvested ? c.acres_harvested.toLocaleString() : '—'} ac</td>
        </tr>
      `).join('');
    }
  }

  // ---------- Crop drill-down (Michigan by-crop pesticide estimates) ----------
  // Verbatim required wording — do not paraphrase.
  const CROP_USE_CAVEAT =
    "Estimates are Michigan statewide for this crop, shown alongside this " +
    "county's acreage. USGS does not publish county-level by-crop estimates " +
    "because of uncertainty in placing crop-specific applications " +
    "geographically. Modeled estimates, not application records.";
  const CROP_USE_SOURCE =
    "Crop acreage: USDA NASS. Crop-level pesticide estimates: USGS, Estimated " +
    "Annual Agricultural Pesticide Use by Major Crop or Crop Group, 1992-2019.";
  const CROP_CAT_LABEL = {
    herbicide: 'Herbicides', insecticide: 'Insecticides',
    fungicide: 'Fungicides', other: 'Other',
  };

  // EPest low & high shown as a range in lbs — never averaged. Collapses to a
  // single figure only when the two estimates are identical.
  function cropLbsRange(lo, hi) {
    const a = Math.round(lo || 0).toLocaleString();
    const b = Math.round(hi || 0).toLocaleString();
    return a === b ? `${a} lbs` : `${a}–${b} lbs`;
  }

  function cropAcresLine(ctx) {
    const county = (state._countyData && state._countyData.name)
      ? `${esc(state._countyData.name)} County` : 'This county';
    const acres = ctx.acres;
    if (acres == null || acres === '' || Number.isNaN(Number(acres))) {
      return `<p class="crop-use-acres">${county}: harvested acreage not reported by NASS.</p>`;
    }
    return `<p class="crop-use-acres">${county}: <b>${Number(acres).toLocaleString()}</b>`
      + ` harvested acres<span class="muted"> (USDA NASS${ctx.nassYear ? ', ' + esc(ctx.nassYear) : ''})</span></p>`;
  }

  function cropUseHtml(d, ctx) {
    const crop = esc(d.crop || ctx.crop || 'Crop');
    const head = `<h2 class="crop-use-h">${crop} — Michigan pesticide use</h2>`
      + cropAcresLine(ctx);
    // Unmapped crop: open the panel and say plainly there is no by-crop estimate.
    if (!d.mapped) {
      return head
        + `<p class="crop-use-none">USGS does not publish a crop-group breakdown covering `
        + `<b>${crop}</b>, so no Michigan by-crop pesticide estimate is available for it. `
        + `The USGS release only breaks out corn, soybeans, wheat, and a few broad `
        + `crop groups — this crop is not one of them.</p>`
        + `<p class="crop-use-src">${esc(CROP_USE_SOURCE)}</p>`;
    }
    let body = `<p class="crop-use-year">Estimated pesticide use on <b>${esc(d.crop_group)}</b> `
      + `statewide — most recent year available: <b>${d.year}</b>. Each figure is a range `
      + `from the EPest-<b>low</b> to EPest-<b>high</b> estimate (not averaged).</p>`;
    body += `<p class="crop-use-total">Total across all categories: `
      + `<b>${cropLbsRange(d.total_low_lbs, d.total_high_lbs)}</b></p>`;
    for (const cat of (d.categories || [])) {
      body += `<div class="crop-use-cat">`
        + `<h3>${CROP_CAT_LABEL[cat.category] || esc(cat.category)}`
        + ` <span class="muted small">${cropLbsRange(cat.total_low_lbs, cat.total_high_lbs)}</span></h3>`
        + `<table class="crop-use-table">`
        + cat.compounds.map((c) =>
            `<tr><td>${chemLink(c.compound)}</td>`
            + `<td class="val">${cropLbsRange(c.low_lbs, c.high_lbs)}</td></tr>`).join('')
        + `</table></div>`;
    }
    body += `<p class="crop-use-caveat">${esc(CROP_USE_CAVEAT)}</p>`;
    body += `<p class="crop-use-src">${esc(CROP_USE_SOURCE)}</p>`;
    return head + body;
  }

  // Open the crop drill-down as its own modal overlay, so closing it always
  // leaves the county panel untouched. Compound names inside render as the same
  // .chem-link spans used app-wide, so they open the shared PubChem popup.
  async function openCropUse(crop, ctx) {
    ctx = ctx || {};
    ctx.crop = crop;
    const modal = $('crop-use-modal');
    const body = $('crop-use-body');
    if (!modal || !body) return;
    body.innerHTML = '<p class="muted">Loading…</p>';
    show(modal);
    let d;
    try { d = await api('/api/crop-use', { crop }); }
    catch (e) { body.innerHTML = '<p class="muted">Could not load crop pesticide estimates.</p>'; return; }
    body.innerHTML = cropUseHtml(d, ctx);
  }

  // ---------- Industrial contamination overlay ----------
  // Magenta density palette (distinct from green/blue-purple/orange-red/red).
  const CONTAM_PALETTE = ['#2a1830', '#43214a', '#5e2663', '#7c2b7a', '#9c2f8c',
                          '#bd3597', '#db3f9c', '#ef5fa8', '#f98bbd', '#fdb8d6'];
  const CONTAM_GLYPH = {
    chemical_manufacturing: '☣', pesticide_manufacturing: '☣', pfas_manufacturing: '\u{1F4A7}',
    steel_manufacturing: '\u{1F3ED}', auto_manufacturing: '\u{1F3ED}',
    industrial_manufacturing: '\u{1F3ED}', paper_manufacturing: '\u{1F3ED}',
    mining: '⛏', military: '★', waste_disposal: '☠', pfas: '\u{1F4A7}',
    landfill: '☠', other: '⚠',
  };

  function contamPane() {
    if (!state.map.getPane('contam')) {
      const p = state.map.createPane('contam');
      p.style.zIndex = 650;   // above overlay choropleths + default markers
    }
    return 'contam';
  }

  async function loadContamination() {
    if (state.contam.loaded) return;
    const d = await api('/api/contamination/sites');
    state.contam.sites = d.sites;
    state.contam.loaded = true;
  }

  function contamSiteVisible(s) {
    // PFAS now has its own dedicated first-class layer (see the PFAS overlay), so
    // this overlay no longer carries a PFAS sub-filter — that avoids duplicate
    // PFAS markers from two sources. Genuine Superfund/state PFAS sites still show
    // here under their NPL/state status and are cross-linked from the PFAS layer.
    const f = state.contam.filters;
    const st = s.status_class;
    return (f.npl && (st === 'npl' || st === 'proposed')) ||
           (f.state && st === 'state') ||
           (f.deleted && st === 'deleted');
  }

  function contamSize(s) { return Math.round(20 + Math.min(18, (s.hrs_score || 0) / 4)); }

  function renderContamMarkers() {
    if (state.contam.markers) { state.contam.markers.remove(); state.contam.markers = null; }
    if (!state.contam.showSites) { updateContamStats(); return; }
    const pane = contamPane();
    const grp = L.featureGroup();
    for (const s of state.contam.sites) {
      if (!contamSiteVisible(s)) continue;
      const size = contamSize(s);
      const m = L.marker([s.lat, s.lng], {
        pane,
        icon: L.divIcon({
          className: 'contam-divicon',
          html: `<div class="contam-marker" style="width:${size}px;height:${size}px;background:${s.status_color}"><span>${s.glyph}</span></div>`,
          iconSize: [size, size], iconAnchor: [size / 2, size / 2],
        }),
      });
      // Bind the popup once so Leaflet handles open/close/reopen. (Binding on
      // every click installed a second toggle handler that cancelled the next
      // open, so a closed marker wouldn't reopen until you clicked elsewhere.)
      m.bindPopup(contamPopupHtml(s), { maxWidth: 360, className: 'contam-popup-wrap' });
      m._pickName = s.site_name || s.company;
      grp.addLayer(m);
    }
    grp.addTo(state.map);
    state.contam.markers = grp;
    updateContamStats();
  }

  function contamPopupHtml(s) {
    const chips = (s.contaminants || []).map((c) => `<span class="chip">${c}</span>`).join('');
    const row = (k, v) => v ? `<div class="row"><span class="k">${k}</span> ${v}</div>` : '';
    const water = (s.affected_waterways || []).length
      ? row('Affected water:', s.affected_waterways.join(', ')) : '';
    const acounties = (s.affected_counties || []).length
      ? row('Affected counties:', s.affected_counties.join(', ')) : '';
    const hrs = s.hrs_score != null
      ? row('HRS score:', `${s.hrs_score.toFixed(2)} / 100 ${PMGloss.infoIcon('HRS score')}`) : '';
    const generated = s.desc_source === 'generated';
    const fetched = s.narrative_source === 'fetched' && s.narrative;

    // Body: a fetched narrative (if any) leads; the structured EPA-field summary
    // follows as a separate section for generated sites.
    let body = '';
    if (fetched) {
      body += `<p class="cp-desc">${s.narrative}</p>`;
      if (generated && s.description) {
        body += `<p class="cp-record"><span class="k">Site record:</span> ${s.description}</p>`;
      }
    } else if (s.description) {
      body += `<p class="cp-desc">${s.description}</p>`;
    }

    // Source line / provenance.
    let provenance = '';
    if (fetched) {
      const refs = (s.narrative_refs || []).map((r) =>
        r.url ? `<a href="${r.url}" target="_blank" rel="noopener">${r.label}</a>` : r.label);
      const epa = s.epa_profile_url
        ? `<a href="${s.epa_profile_url}" target="_blank" rel="noopener">EPA profile →</a>` : '';
      const parts = refs.concat(epa ? [epa] : []);
      provenance = `<p class="cp-generated">Sources: ${parts.join(' · ')}</p>`;
    } else if (generated) {
      const link = s.epa_profile_url
        ? ` <a href="${s.epa_profile_url}" target="_blank" rel="noopener">See full profile →</a>` : '';
      provenance = `<p class="cp-generated">No detailed public narrative found — summary generated from the EPA site record.${link}</p>`;
    } else if (s.epa_profile_url) {
      provenance = `<a href="${s.epa_profile_url}" target="_blank" rel="noopener">EPA Superfund profile →</a>`;
    }

    return `<div class="contam-popup">
      <div class="cp-status" style="background:${s.status_color}">${
        // Deleted pill carries the glossary definition (gated — plain text if
        // the entry were ever missing, never a silent dangling reference).
        s.status_class === 'deleted' ? glossSpan(s.status_label, 'Deleted from NPL') : s.status_label}</div>
      ${s.company ? `<div class="cp-company">${s.company}</div>` : ''}
      <h4>${s.site_name}</h4>
      <div class="cp-meta">${s.category_label}${s.city ? ' · ' + s.city : ''}${s.county ? ', ' + s.county + ' Co.' : ''}${s.epa_id ? ' · ' + s.epa_id : ''}</div>
      ${row('Operated:', s.years_active)}${hrs}
      ${chips ? `<div class="chips">${chips}</div>` : ''}
      ${body}
      ${water}${acounties}${provenance}
      ${echoSection(s.echo)}
    </div>`;
  }

  function renderContamZones() {
    if (state.contam.zones) { state.contam.zones.remove(); state.contam.zones = null; }
    if (!state.contam.showZones) return;
    const grp = L.layerGroup();
    for (const s of state.contam.sites) {
      if (!s.impact_area_miles || !contamSiteVisible(s)) continue;
      const c = L.circle([s.lat, s.lng], {
        radius: s.impact_area_miles * 1609.34,
        color: s.status_color, weight: 1, opacity: 0.55,
        fillColor: s.status_color, fillOpacity: 0.10,
      });
      c.bindTooltip(`${s.site_name}: ~${s.impact_area_miles} mi impact radius`, { sticky: true });
      grp.addLayer(c);
    }
    grp.addTo(state.map);
    state.contam.zones = grp;
  }

  // Load per-county contamination-site density into state; painted by the
  // shared base layer when 'contam_density' is the active choropleth.
  async function loadContamDensity() {
    if (!state.contam.densityByFips.size) {
      const d = await api('/api/contamination/density');
      for (const c of d.counties) state.contam.densityByFips.set(c.fips, c);
      state.contam._densityMax = d.stats.max || 1;
    }
  }

  function updateContamStats() {
    const el = $('contam-stats');
    if (!el) return;
    if (!state.contam.showSites) { el.textContent = '—'; return; }
    const vis = state.contam.sites.filter(contamSiteVisible);
    const npl = vis.filter((s) => s.status_class === 'npl').length;
    el.textContent = `${vis.length} sites shown · ${npl} active Superfund · click a marker for detail`;
  }

  // ---------- Landfills & waste facilities overlay ----------
  // Michigan EGLE Part 115 solid-waste landfills + disposal-capable Part 111
  // hazardous-waste facilities. Markers colored by facility type; popups carry
  // regulatory status, what monitoring is REQUIRED (results are FOIA-only), and
  // cross-links to the app's TRI + Superfund records when the same facility
  // appears there. Earthy brown→tan density scale (unused by any other layer).
  const LANDFILL_PALETTE = ['#2b2118', '#3d2e1c', '#523c20', '#6b4f24', '#876428',
                            '#a67d2c', '#c39a3a', '#d9b458', '#ead089', '#f3e4b8'];
  const LANDFILL_GLYPH = {
    msw: '\u{1F5D1}', industrial: '\u{1F3ED}', cnd: '\u{1F9F1}',
    coal_ash: '⚫', hazardous: '☣',
  };

  function landfillPane() {
    if (!state.map.getPane('landfill')) {
      // Above TRI (640), below contamination (650) + spraying (655).
      state.map.createPane('landfill').style.zIndex = 645;
    }
    return 'landfill';
  }

  function newLandfillClusterLayer() {
    if (typeof L.markerClusterGroup === 'function') {
      return L.markerClusterGroup({
        clusterPane: 'landfill', maxClusterRadius: 46, chunkedLoading: true,
        showCoverageOnHover: false, spiderfyOnMaxZoom: true,
        // Keep every marker rendered (no off-screen culling). Landfill popups are
        // tall, so opening one autoPans the map to fit it; with culling ON the
        // pan can move the popup's source marker out of bounds, markerCluster
        // removes it, and removing an open popup's marker slams the popup shut
        // (the reported mobile "opens then instantly closes" bug). Matches coalash.
        removeOutsideVisibleBounds: false,
      });
    }
    return L.layerGroup();   // graceful fallback if the cluster plugin didn't load
  }

  async function loadLandfills() {
    if (state.landfill.loaded) return;
    const d = await api('/api/landfill/sites');
    state.landfill.sites = d.sites || [];
    state.landfill.legend = d.legend || null;
    state.landfill.foiaAgency = (d.legend && d.legend.foia_agency) || null;
    state.landfill.loaded = true;
  }

  async function loadLandfillDensity() {
    if (!state.landfill.densityByFips.size) {
      const d = await api('/api/landfill/density');
      for (const c of d.counties) state.landfill.densityByFips.set(c.fips, c);
      state.landfill._densityMax = (d.stats && d.stats.max) || 1;
    }
  }

  // Per-county PFAS Site + Area-of-Interest count for the PFAS choropleth.
  async function loadPfasDensity() {
    if (!state.pfas.densityByFips.size) {
      const d = await api('/api/pfas/density');
      for (const c of d.counties) state.pfas.densityByFips.set(c.fips, c);
      state.pfas._densityMax = (d.stats && d.stats.max) || 1;
      const el = $('pfas-density-stats');
      if (el && d.stats) {
        el.textContent = `${d.stats.total_sites} PFAS sites & areas of interest across `
          + `${d.stats.counties_with_sites} of 83 counties.`;
      }
    }
  }

  // Per-county open leaking-release count for the UST choropleth (Wayne leads).
  async function loadUstDensity() {
    if (!state.ust.densityByFips.size) {
      const d = await api('/api/ust/density');
      for (const c of d.counties) state.ust.densityByFips.set(c.fips, c);
      state.ust._densityMax = (d.stats && d.stats.max) || 1;
      const el = $('ust-density-stats');
      if (el && d.stats) {
        el.textContent = `${d.stats.total_sites.toLocaleString()} open leaking releases across `
          + `${d.stats.counties_with_sites} counties (Wayne alone has the most).`;
      }
    }
  }

  function landfillVisible(s) { return state.landfill.filters[s.category] !== false; }
  function landfillSize(s) { return s.category === 'hazardous' ? 30 : 26; }

  function renderLandfillMarkers() {
    if (state.landfill.markers) { state.landfill.markers.remove(); state.landfill.markers = null; }
    if (!state.landfill.showSites) { updateLandfillStats(); renderMarkerKeys(); return; }
    const pane = landfillPane();
    const grp = newLandfillClusterLayer();
    for (const s of state.landfill.sites) {
      if (s.lat == null || s.lng == null || !landfillVisible(s)) continue;
      const size = landfillSize(s);
      // Closed / post-closure facilities (if EGLE ever publishes them) render
      // desaturated with a dashed ring so they read as distinct from active ones.
      const closed = (s.status_class && s.status_class !== 'active') ? ' closed' : '';
      const m = L.marker([s.lat, s.lng], {
        pane,
        icon: L.divIcon({
          className: 'landfill-divicon',
          html: `<div class="landfill-marker${closed}" style="width:${size}px;height:${size}px;background:${s.color}"><span>${s.glyph}</span></div>`,
          iconSize: [size, size], iconAnchor: [size / 2, size / 2],
        }),
      });
      m.bindPopup(landfillPopupHtml(s), { maxWidth: 340, className: 'landfill-popup-wrap' });
      m._pickName = s.name;
      grp.addLayer(m);
    }
    grp.addTo(state.map);
    state.landfill.markers = grp;
    updateLandfillStats();
    renderMarkerKeys();
  }

  function landfillPopupHtml(s) {
    const addr = [s.address, s.city].filter(Boolean).join(', ');
    const loc = addr ? `${addr}${s.county ? ', ' + s.county + ' Co.' : ''}`
                     : (s.county ? s.county + ' County' : '');
    const types = (s.facility_types || []).length > 1
      ? `<ul class="lf-types">${s.facility_types.map((t) => `<li>${t}</li>`).join('')}</ul>` : '';
    const fed = s.federal_regulated ? ' · federally regulated' : '';
    const comm = s.commercial ? ' · accepts offsite waste' : '';
    const lic = s.license_id ? ` <span class="muted small">License ${s.license_id}</span>` : '';

    // Cross-links to the app's own TRI / Superfund records (matched at load time).
    let xlinks = '';
    if (s.tri_total_lbs != null) {
      xlinks += `<button type="button" class="lf-xlink tri" data-lf-focus="tri" data-id="${s.tri_facility_id || ''}" data-lat="${s.lat}" data-lng="${s.lng}">🏭 Also reports to TRI — <b>${fmtLbs(s.tri_total_lbs)}</b> released${s.tri_year ? ` (${s.tri_year})` : ''} · show on map →</button>`;
    }
    if (s.contam_site_key) {
      xlinks += `<button type="button" class="lf-xlink contam" data-lf-focus="contam" data-lat="${s.lat}" data-lng="${s.lng}">☣ Also a contaminated / Superfund site${s.contam_status ? ` — ${s.contam_status}` : ''} · show on map →</button>`;
    }
    const egle = s.egle_url
      ? `<a href="${s.egle_url}" target="_blank" rel="noopener">EGLE facility record →</a>` : '';

    return `<div class="landfill-popup">
      <div class="lf-type" style="background:${s.color}">${s.glyph} ${s.category_label}</div>
      ${s.operator && s.operator !== s.name ? `<div class="lf-operator">${s.operator}</div>` : ''}
      <h4>${s.name}</h4>
      ${s.type_label ? `<div class="lf-meta">${s.type_label}</div>` : ''}
      ${loc ? `<div class="lf-meta">${loc}</div>` : ''}
      <div class="lf-status"><span class="lf-badge" style="background:${s.status_color}">${s.status_display}</span>${lic}${fed}${comm}</div>
      ${types}
      ${xlinks ? `<div class="lf-xlinks">${xlinks}</div>` : ''}
      <div class="lf-monitor"><span class="k">Monitoring required:</span> ${s.monitoring}</div>
      <div class="lf-foia">
        <p class="lf-foia-note">Monitoring <em>results</em> (groundwater, air, leachate) aren't published online — but you can request them.</p>
        <button type="button" class="lf-foia-btn" data-lf-foia="${s.site_key}">📄 Request monitoring records (FOIA)</button>
      </div>
      ${egle ? `<div class="lf-links">${egle}</div>` : ''}
      ${echoSection(s.echo)}
      <div class="lf-note">Facility data: Michigan EGLE Materials Management (Part 115 / Part 111). Capacity &amp; monitoring results are not in the public feed.</div>
    </div>`;
  }

  // ---------- EPA ECHO enforcement & compliance overlay ----------
  //
  // 81,934 MI facilities, so we never plot them all by default — the layer pulls
  // filtered slices (SNC/HPV-flagged, rollup 'Violation Identified'), and only the
  // opt-in "all" sub-toggle fetches the full set. Points render as circleMarkers
  // on a DEDICATED canvas renderer that MUST be detached on hide (removeCanvas-
  // Renderer) or the leftover <canvas> swallows county clicks.

  function echoPane() {
    if (!state.map.getPane('echo')) {
      // Above landfills (645), below contamination (650).
      state.map.createPane('echo').style.zIndex = 648;
    }
    return 'echo';
  }

  function echoCanvasRenderer() {
    if (!state.echo._canvas) {
      echoPane();
      state.echo._canvas = L.canvas({ pane: 'echo', padding: 0.5 });
    }
    return state.echo._canvas;
  }

  async function loadEcho(filter) {
    if (state.echo.data[filter]) return;
    if (!state.echo.loading[filter]) {
      state.echo.loading[filter] = api('/api/echo/sites', { filter })
        .then((d) => {
          state.echo.data[filter] = d.facilities || [];
          if (d.statuses && d.statuses.length) state.echo.statuses = d.statuses;
        })
        .finally(() => { delete state.echo.loading[filter]; });
    }
    await state.echo.loading[filter];
  }

  // total_penalties is the raw EPA string ("0", "100728768"); format as $ amount.
  function echoFmtPenalty(v) {
    if (v == null || v === '') return null;
    const n = Number(String(v).replace(/[^0-9.]/g, ''));
    if (!isFinite(n)) return esc(String(v));
    return '$' + n.toLocaleString('en-US');
  }

  // Warning shown when the SAME penalty total is recorded against more than one
  // facility — EPA stamps a single multi-site enforcement action's penalty onto
  // every facility named in it, so the figure overstates what this one site was
  // fined. The dollar value is still shown unchanged (backend flag only).
  function echoMultiFacilityNote(d) {
    if (!d || !d.penalty_multi_facility) return '';
    const n = d.penalty_facility_count;
    const scope = n ? `${n} facilities in our data` : 'multiple facilities';
    return `<div class="row echo-multi-note"><span class="muted">⚠ This amount reflects an enforcement action covering multiple facilities (${scope}), not a penalty against this site alone.</span></div>`;
  }

  function echoFlags(d) {
    const out = [];
    if (d.snc_flag === 'Y') out.push('<span class="echo-flag snc gloss-term" data-gloss="SNC" tabindex="0">SNC</span>');
    if (d.caa_hpv_flag === 'Y') out.push('<span class="echo-flag hpv gloss-term" data-gloss="HPV" tabindex="0">CAA HPV</span>');
    return out.join(' ');
  }

  // Plain-language descriptions of each EPA program (same explainer style as the
  // landfill / storage-tank layers).
  const ECHO_PROGRAM_DESC = {
    caa: 'air pollution &amp; emissions',
    cwa: 'water discharges &amp; permits',
    rcra: 'hazardous-waste handling',
    sdwa: 'public drinking-water systems',
  };

  // Attach data-gloss ONLY when the exact term has a live definition. Undefined
  // keys fail silently (the bug this work fixes), so every attribute is gated on
  // the glossary — no new dangling references can be introduced.
  function glossDefined(term) {
    return !!(window.PMGloss && PMGloss.GLOSSARY
      && Object.prototype.hasOwnProperty.call(PMGloss.GLOSSARY, term));
  }
  // Wrap text as a tappable/hoverable glossary term when defined, else plain text.
  function glossSpan(text, term) {
    term = term == null ? text : term;
    return glossDefined(term)
      ? `<span class="gloss-term" data-gloss="${esc(term)}" tabindex="0">${esc(text)}</span>`
      : esc(text);
  }
  // A trailing "?" info icon, only when the term is defined.
  function glossIcon(term) {
    return glossDefined(term) ? ' ' + PMGloss.infoIcon(term) : '';
  }

  // Clean Water Act violation TYPE is the ONLY ECHO field whose value encodes
  // whether a finding is a reporting/paperwork failure or an actual discharge.
  // NEVER inferred for the generic 'Violation Identified', the overall badge,
  // the SNC/HPV flags, or the CAA/RCRA/SDWA fields — their data carries no type.
  const _ECHO_CWA_REPORTING = new Set([
    'Failure to Report DMR - Not Received', 'Compliance/Permit Schedule - Reporting']);
  const _ECHO_CWA_DISCHARGE = new Set([
    'Effluent - Monthly Average Limit', 'Effluent - Non-monthly Average Limit']);
  function echoCwaKindTag(v) {
    if (_ECHO_CWA_REPORTING.has(v))
      return '<div class="echo-kind reporting">📄 <b>Reporting failure</b> — a required report wasn’t submitted. This does <b>not</b>, by itself, mean anything was discharged.</div>';
    if (_ECHO_CWA_DISCHARGE.has(v))
      return '<div class="echo-kind discharge">💧 <b>Discharge violation</b> — a permitted discharge limit was exceeded.</div>';
    return '';
  }
  // Backend program labels (from /api/.../echo _echo_build) → acronym gloss key.
  const _ECHO_LABEL_ACR = {
    'Clean Air Act': 'CAA', 'Clean Water Act': 'CWA',
    'RCRA (hazardous waste)': 'RCRA', 'Safe Drinking Water': 'SDWA',
  };
  function echoCwaKindInline(v) {
    if (_ECHO_CWA_REPORTING.has(v)) return ' <span class="echo-kind-i reporting">(reporting failure — nothing shown as discharged)</span>';
    if (_ECHO_CWA_DISCHARGE.has(v)) return ' <span class="echo-kind-i discharge">(discharge-limit exceedance)</span>';
    return '';
  }

  // Full ECHO facility popup (lazy-loaded detail `d`; `f` is the marker stub).
  function echoPopupHtml(d, f) {
    const color = d.status_color || (f && f.color) || '#9ca3af';
    const status = d.compliance_status || 'No status reported';
    // Program row with a short plain-language explainer of what it regulates. The
    // program name links to its acronym gloss; the status VALUE links to its own
    // gloss; the Clean Water Act row adds a reporting-vs-discharge tag when the
    // value supports it.
    const prog = (label, acr, desc, v, isCwa) => v
      ? `<div class="row"><span class="k">${glossSpan(label, acr)} <span class="muted">— ${desc}</span>:</span> ${glossSpan(v, v)}</div>`
        + (isCwa ? echoCwaKindTag(v) : '') : '';
    const pen = echoFmtPenalty(d.total_penalties);
    const fa = [];
    if (d.caa_formal_action_count) fa.push(`CAA ${d.caa_formal_action_count}`);
    if (d.cwa_formal_action_count) fa.push(`CWA ${d.cwa_formal_action_count}`);
    if (d.rcra_formal_action_count) fa.push(`RCRA ${d.rcra_formal_action_count}`);
    if (d.sdwa_formal_action_count) fa.push(`SDWA ${d.sdwa_formal_action_count}`);
    const progs = [prog('Clean Air Act', 'CAA', ECHO_PROGRAM_DESC.caa, d.caa_status),
                   prog('Clean Water Act', 'CWA', ECHO_PROGRAM_DESC.cwa, d.cwa_status, true),
                   prog('RCRA', 'RCRA', ECHO_PROGRAM_DESC.rcra, d.rcra_status),
                   prog('Safe Drinking Water Act', 'SDWA', ECHO_PROGRAM_DESC.sdwa, d.sdwa_status)].join('');
    // County → navigate to that county (like the rest of the app).
    const county = d.county
      ? (d.county_fips
          ? `<button type="button" class="echo-county-link" data-echo-county="${esc(d.county_fips)}">${esc(d.county)} Co.</button>`
          : `${esc(d.county)} Co.`) + ' · '
      : '';
    // Cross-links to our own records that this facility ID-joined (reuse the
    // data-lf-focus handler: enable that layer + fly to the record).
    const glyph = { tri: '🏭', contam: '☣', landfill: '🗑' };
    const xlinks = (d.crosslinks || []).map((x) =>
      `<button type="button" class="echo-xlink" data-lf-focus="${x.kind}"`
      + `${x.kind === 'tri' ? ` data-id="${esc(x.id)}"` : ''}`
      + ` data-lat="${x.lat}" data-lng="${x.lng}">`
      + `${glyph[x.kind] || '📍'} Also in this map’s ${esc(x.layer)}: <b>${esc(x.name)}</b> · show on map →</button>`).join('');
    // Inspections: two explicitly-labelled fields with different timeframes (a
    // count over the last 5 years vs the date of the most recent inspection ever),
    // so "0 · last 2013" no longer reads as a contradiction. Neither is hidden.
    const inspCount = `<div class="row"><span class="k" title="Number of inspections / compliance-monitoring activities in the last 5 years (the 20 most recent federal fiscal quarters), official counts only">Inspections (last 5 yrs):</span> ${d.inspection_count != null ? d.inspection_count : '—'}</div>`;
    const inspDate = d.date_last_inspection
      ? `<div class="row"><span class="k" title="Date of the most recent inspection on record — NOT limited to the last 5 years">Most recent inspection:</span> ${esc(d.date_last_inspection)}</div>`
      : '';
    const noLoc = (d && d.no_location) || (f && f.no_location);
    return `<div class="echo-popup">
      <div class="echo-status"><span class="echo-badge" style="background:${color}">${esc(status)}</span>${glossIcon(status)} ${echoFlags(d)}</div>
      <h4>${esc(d.name || (f && f.name) || 'Facility')}</h4>
      <div class="echo-meta">${county}FRS ${esc(d.registry_id)}</div>
      ${noLoc ? `<div class="echo-noloc">⚠ No verified location. EPA's FRS placed this record at a state/area centroid, not its actual site — it is a real enforcement record but its map position is not meaningful, so it is excluded from nearby-facility results.</div>` : ''}
      ${progs ? `<div class="echo-progs">${progs}</div>` : ''}
      <div class="echo-facts">
        <div class="row"><span class="k">${glossSpan('Quarters in noncompliance', 'quarters in noncompliance')}:</span> ${d.qtrs_with_nc != null ? d.qtrs_with_nc : '—'} <span class="muted">of last 12</span></div>
        ${inspCount}
        ${inspDate}
        <div class="row"><span class="k" title="Total assessed or final MONETARY penalties from formal enforcement actions in the last 5 years (federal + state/local combined). Excludes injunctive relief, compliance costs, and Supplemental Environmental Projects. Source: EPA ECHO.">Penalties (last 5 yrs):</span> ${d.penalty_count || 0}${pen ? ` · ${pen}` : ''}</div>
        ${echoMultiFacilityNote(d)}
        ${fa.length ? `<div class="row"><span class="k">${glossSpan('Formal actions', 'formal action')}:</span> ${fa.join(' · ')}</div>` : ''}
      </div>
      ${xlinks ? `<div class="echo-xlinks">${xlinks}</div>` : ''}
      ${d.dfr_url ? `<div class="echo-links"><a href="${d.dfr_url}" target="_blank" rel="noopener">EPA Detailed Facility Report (full report) →</a></div>` : ''}
      <div class="echo-note">${glossSpan('Alleged violations', 'alleged violations')} — EPA/state determinations, not final adjudications. Status covers the last 12 federal fiscal quarters (~3&nbsp;yrs). Source: EPA ECHO.</div>
    </div>`;
  }

  // Shared compliance section injected into the TRI / Superfund / Part-111 popups.
  // Renders NOTHING when there is no ID join (`e` is null) — never an empty or
  // zeroed section.
  function echoSection(e) {
    if (!e) return '';
    const color = e.status_color || '#9ca3af';
    const status = e.compliance_status || 'No status reported';
    const pen = echoFmtPenalty(e.total_penalties);
    const bits = [
      `<div class="row"><span class="k">EPA compliance:</span> <span class="echo-badge sm" style="background:${color}">${esc(status)}</span>${glossIcon(status)} ${echoFlags(e)}</div>`,
    ];
    if (e.date_last_inspection)
      bits.push(`<div class="row"><span class="k">Last inspection:</span> ${esc(e.date_last_inspection)}</div>`);
    bits.push(`<div class="row"><span class="k">${glossSpan('Quarters in noncompliance', 'quarters in noncompliance')}:</span> ${e.qtrs_with_nc != null ? e.qtrs_with_nc : '—'} <span class="muted">of last 12</span></div>`);
    if (pen) {
      bits.push(`<div class="row"><span class="k" title="Total assessed or final MONETARY penalties from formal enforcement actions in the last 5 years (federal + state/local combined). Excludes injunctive relief, compliance costs, and Supplemental Environmental Projects. Source: EPA ECHO.">Total penalties (last 5 yrs):</span> ${pen}</div>`);
      const mf = echoMultiFacilityNote(e);
      if (mf) bits.push(mf);
    }
    return `<div class="echo-xsection">
      <div class="echo-xhead">EPA enforcement &amp; compliance <span class="muted">(ECHO)</span></div>
      ${bits.join('')}
      <div class="echo-xnote">Alleged, not adjudicated · last 12 quarters (~3&nbsp;yrs) · EPA ECHO</div>
    </div>`;
  }

  function bindEchoDetail(m, f) {
    m.on('popupopen', async () => {
      if (m._echoLoaded) return;
      try {
        let d = state.echo._detail[f.registry_id];
        if (!d) {
          d = await api('/api/echo/facility/' + encodeURIComponent(f.registry_id));
          state.echo._detail[f.registry_id] = d;
        }
        m._echoLoaded = true;
        m.setPopupContent(echoPopupHtml(d, f));
      } catch (err) {
        m.setPopupContent(`<div class="echo-popup"><h4>${esc(f.name || 'Facility')}</h4>`
          + '<p class="muted small">Could not load the compliance record.</p></div>');
      }
    });
  }

  function renderEchoMarkers() {
    if (state.echo.layer) { state.echo.layer.remove(); state.echo.layer = null; }
    // Do NOT detach the canvas renderer on ordinary re-renders. Keeping the same
    // live L.canvas attached lets Leaflet repaint the re-added circleMarkers on the
    // next frame; detaching + re-attaching it every render left the re-added points
    // blank until the next viewreset (zoom/pan) — the reported bug. The renderer is
    // detached only when the layer is genuinely empty (below), so the ghost-canvas
    // click-leak guard stays intact.
    if (!state.echo.showSites) {
      // Layer hidden: detach the canvas so its blank full-map <canvas> (pane
      // 'echo', above the county overlay) can't swallow county clicks. Null the
      // ref too: a REMOVED L.canvas that is later re-attached does not repaint its
      // paths until the next viewreset, so the next show must build a FRESH
      // renderer (echoCanvasRenderer creates one when _canvas is null).
      removeCanvasRenderer(state.echo._canvas);
      state.echo._canvas = null;
      updateEchoStats();
      renderMarkerKeys();
      return;
    }
    const pane = echoPane();
    const renderer = echoCanvasRenderer();
    const grp = L.layerGroup();
    const seen = new Set();
    for (const filter of ['snc', 'violation', 'all']) {
      if (!state.echo.filters[filter] || !state.echo.data[filter]) continue;
      for (const f of state.echo.data[filter]) {
        if (f.lat == null || f.lng == null || seen.has(f.registry_id)) continue;
        seen.add(f.registry_id);
        const m = L.circleMarker([f.lat, f.lng], {
          pane, renderer, radius: 5, weight: 1, color: '#0d1117',
          opacity: 0.9, fillColor: f.color, fillOpacity: 0.85,
        });
        m.bindPopup('<div class="echo-popup"><div class="echo-loading">Loading compliance record…</div></div>',
          { maxWidth: 330, className: 'echo-popup-wrap' });
        bindEchoDetail(m, f);
        m._pickName = f.name;
        // EPA FRS parked this record at a state/area centroid (no usable location).
        // Keep it visible on the ECHO layer but out of the "what's here" picker,
        // and label it in the popup.
        m._noLocation = !!f.no_location;
        grp.addLayer(m);
      }
    }
    grp.addTo(state.map);
    state.echo.layer = grp;
    if (seen.size === 0) {
      // Nothing to show (e.g. every sub-filter off) — detach the now-empty canvas
      // so it can't sit above the county pane and swallow clicks (ghost-canvas
      // guard), and clear the ref so the next non-empty render builds a fresh
      // renderer that repaints without a viewreset. With markers present the
      // renderer stays attached and repaints on the next frame.
      removeCanvasRenderer(state.echo._canvas);
      state.echo._canvas = null;
    }
    updateEchoStats();
    renderMarkerKeys();
    // The canvas renderer stays attached across re-renders, so the newly added
    // circleMarkers repaint on the next frame — no explicit redraw() needed.
  }

  function updateEchoStats() {
    const leg = $('echo-legend');
    if (leg) {
      leg.innerHTML = (state.echo.showSites && state.echo.statuses.length)
        ? state.echo.statuses.map((s) =>
            `<span class="echo-key"><span class="cdot" style="background:${s.color}"></span>${esc(s.label)}</span>`).join('')
        : '';
    }
    const el = $('echo-stats');
    if (!el) return;
    if (!state.echo.showSites) { el.textContent = ''; return; }
    const seen = new Set();
    for (const k of ['snc', 'violation', 'all']) {
      if (state.echo.filters[k] && state.echo.data[k])
        state.echo.data[k].forEach((f) => seen.add(f.registry_id));
    }
    el.textContent = seen.size ? `${seen.size.toLocaleString()} facilities shown` : 'No facilities in the selected filters';
  }

  // ---------- Oil & gas wells (EGLE) ----------
  //
  // 92,577 wells, so category slices only (active/injection/orphan on; the ~74k
  // plugged/historical slice is opt-in). Points render as circleMarkers on a
  // DEDICATED canvas renderer. Canvas rule (this has bitten three times): keep the
  // renderer attached across ordinary re-renders; detach AND null the ref only when
  // the layer is hidden or ends up empty, so the next show builds a fresh renderer
  // that repaints without a viewreset and no ghost <canvas> eats county clicks.

  function oilGasPane() {
    if (!state.map.getPane('oilgas')) {
      state.map.createPane('oilgas').style.zIndex = 646;
    }
    return 'oilgas';
  }

  function oilGasCanvasRenderer() {
    if (!state.oilGas._canvas) {
      oilGasPane();
      state.oilGas._canvas = L.canvas({ pane: 'oilgas', padding: 0.5 });
    }
    return state.oilGas._canvas;
  }

  async function loadOilGas(cat) {
    if (state.oilGas.data[cat]) return;
    if (!state.oilGas.loading[cat]) {
      state.oilGas.loading[cat] = api('/api/oil-gas/wells', { cats: cat })
        .then((d) => {
          state.oilGas.data[cat] = d.wells || [];
          if (d.counts) state.oilGas.counts = d.counts;
          if (d.statuses && d.statuses.length) state.oilGas.statuses = d.statuses;
        })
        .finally(() => { delete state.oilGas.loading[cat]; });
    }
    await state.oilGas.loading[cat];
  }

  function ogwFmtDepth(dtd, tvd) {
    const bits = [];
    if (dtd) bits.push(`${Math.round(dtd).toLocaleString()} ft drilled`);
    if (tvd) bits.push(`${Math.round(tvd).toLocaleString()} ft TVD`);
    return bits.join(' · ') || null;
  }

  function ogwPopupHtml(d, w) {
    const color = d.status_color || (w && w.color) || '#adb5bd';
    const row = (k, v) => v ? `<div class="row"><span class="k">${k}</span> ${esc(v)}</div>` : '';
    const depth = ogwFmtDepth(d.dtd, d.tvd);
    const h2s = (d.h2s != null && d.h2s > 0)
      ? `${d.h2s}` : null;   // only surface a real (sour-gas) H2S concentration
    return `<div class="ogw-popup">
      <div class="ogw-status"><span class="ogw-badge" style="background:${color}">${esc(d.well_status || 'Status not reported')}</span></div>
      <h4>${esc(d.well_name_full || d.well_name || 'Well')}</h4>
      ${d.operator ? `<div class="ogw-meta">${esc(d.operator)}</div>` : ''}
      <div class="ogw-facts">
        ${row('Type:', d.well_type)}
        ${row('Formation:', d.producing_formation)}
        ${row('Depth:', depth)}
        ${row('Permitted:', d.permit_date)}
        ${row('Plugged:', d.plugging_date)}
        ${h2s ? row('H₂S concentration:', h2s) : ''}
        ${row('API number:', d.api_num)}
      </div>
      <div class="ogw-note">EGLE GRMD well record. This dataset has no hydraulic-fracturing flag or fluid-volume field — see the layer info.</div>
    </div>`;
  }

  function bindOgwDetail(m, w) {
    m.on('popupopen', async () => {
      if (m._ogwLoaded) return;
      try {
        let d = state.oilGas._detail[w.id];
        if (!d) {
          d = await api('/api/oil-gas/well/' + encodeURIComponent(w.id));
          state.oilGas._detail[w.id] = d;
        }
        m._ogwLoaded = true;
        m.setPopupContent(ogwPopupHtml(d, w));
      } catch (err) {
        m.setPopupContent('<div class="ogw-popup"><p class="muted small">Could not load the well record.</p></div>');
      }
    });
  }

  function renderOilGasMarkers() {
    if (state.oilGas.layer) { state.oilGas.layer.remove(); state.oilGas.layer = null; }
    if (!state.oilGas.showSites) {
      // Hidden: detach + null the canvas (ghost-canvas guard) so the next show
      // builds a fresh renderer that repaints without a zoom/pan.
      removeCanvasRenderer(state.oilGas._canvas);
      state.oilGas._canvas = null;
      updateOilGasStats();
      renderMarkerKeys();
      return;
    }
    const pane = oilGasPane();
    const renderer = oilGasCanvasRenderer();
    const grp = L.layerGroup();
    let n = 0;
    for (const cat of ['active', 'injection', 'orphan', 'plugged']) {
      if (!state.oilGas.filters[cat] || !state.oilGas.data[cat]) continue;
      for (const w of state.oilGas.data[cat]) {
        if (w.lat == null || w.lng == null) continue;
        const m = L.circleMarker([w.lat, w.lng], {
          pane, renderer, radius: 4, weight: 0.8, color: '#0d1117',
          opacity: 0.85, fillColor: w.color, fillOpacity: 0.85,
        });
        m.bindPopup('<div class="ogw-popup"><div class="ogw-loading">Loading well record…</div></div>',
          { maxWidth: 320, className: 'ogw-popup-wrap' });
        bindOgwDetail(m, w);
        // No name in the well feed - label by the verbatim WellStatus so the row
        // reads e.g. "Oil & gas well · Active". esc() at render turns the & into a
        // proper entity (renders as a plain ampersand, no literal codes); the file
        // is served UTF-8 so the middle dot renders as-is.
        m._pickName = w.status ? ('Oil & gas well · ' + w.status) : 'Oil & gas well';
        grp.addLayer(m);
        n += 1;
      }
    }
    grp.addTo(state.map);
    state.oilGas.layer = grp;
    if (n === 0) {   // empty render: drop the canvas so no blank <canvas> lingers
      removeCanvasRenderer(state.oilGas._canvas);
      state.oilGas._canvas = null;
    }
    updateOilGasStats();
    renderMarkerKeys();
  }

  function updateOilGasStats() {
    const leg = $('oilgas-legend');
    if (leg) {
      leg.innerHTML = (state.oilGas.showSites && state.oilGas.statuses.length)
        ? state.oilGas.statuses.map((s) =>
            `<span class="echo-key"><span class="cdot" style="background:${s.color}"></span>${esc(s.label)}</span>`).join('')
        : '';
    }
    const el = $('oilgas-stats');
    if (!el) return;
    if (!state.oilGas.showSites) { el.textContent = ''; return; }
    let n = 0;
    for (const k of ['active', 'injection', 'orphan', 'plugged']) {
      if (state.oilGas.filters[k] && state.oilGas.data[k]) n += state.oilGas.data[k].length;
    }
    el.textContent = n ? `${n.toLocaleString()} wells shown` : 'No wells in the selected categories';
  }

  // ---------- Air monitors (EPA AQS ambient monitoring) ----------
  //
  // MEASURED ambient concentrations from physical monitors — distinct from the
  // power-plant CAMD layer (measured STACK emissions) and the air-toxics layer
  // (MODELED risk); never ranked/compared across the three. 56 of Michigan's 69
  // AQS sites measure a criteria (NAAQS) pollutant and are shown here; sub-toggles
  // filter by pollutant, and a site measuring several shows under each. Points
  // render as circleMarkers on a DEDICATED canvas renderer (same canvas rule as
  // oil & gas / ECHO: keep it attached across ordinary re-renders; detach AND null
  // the ref only on hide/empty so the next show builds a fresh renderer).
  const AIR_MARKER_COLOR = '#2dd4bf';   // teal — "monitoring", not a severity scale

  function airPane() {
    if (!state.map.getPane('air')) {
      state.map.createPane('air').style.zIndex = 651;   // among the marker panes
    }
    return 'air';
  }

  function airCanvasRenderer() {
    if (!state.air._canvas) {
      airPane();
      state.air._canvas = L.canvas({ pane: 'air', padding: 0.5 });
    }
    return state.air._canvas;
  }

  async function loadAir() {
    if (state.air.loaded) return;
    const d = await api('/api/air/sites');
    state.air.sites = d.sites || [];
    state.air.labels = d.pollutant_labels || {};
    state.air.loaded = true;
  }

  // A site is visible if any pollutant it measures has its sub-toggle on.
  function airSiteVisible(s) {
    return (s.pollutants || []).some((p) => state.air.filters[p]);
  }

  const _AIR_CERT_NOTE = {
    'Certified': null,
    'Certified - QA issues identified': 'certified, QA issues identified',
    'Requested but not yet concurred': 'requested but NOT yet certified',
    'Certification not required': 'certification not required',
    'Was Certified but data changed': 'was certified, data since changed',
  };

  function airReadingHtml(r) {
    const val = (r.arithmetic_mean != null)
      ? `${Number(r.arithmetic_mean).toLocaleString(undefined, { maximumFractionDigits: 4 })} ${esc(r.units_of_measure || '')}`
      : '—';
    const exc = r.primary_exceedance_count;
    const over = (exc != null && exc > 0);
    // Only state an exceedance in AQS's own terms — never our own comparison.
    const excLine = (exc == null)
      ? ''
      : `<div class="air-rd-exc${over ? ' over' : ''}">Primary exceedances (AQS count): <b>${exc}</b>`
        + (over ? ` — exceeded <b>${esc(r.pollutant_standard)}</b>`
                  + (r.naaqs_level ? ` (${esc(r.naaqs_level)} ${esc(r.naaqs_units || '')})` : '')
                  + (r.naaqs_form ? `; AQS form: ${esc(r.naaqs_form)}` : '') : '')
        + '</div>';
    const certNote = _AIR_CERT_NOTE[r.certification_indicator];
    const cert = r.certification_indicator
      ? `<div class="air-rd-cert${certNote && /NOT/.test(certNote) ? ' warn' : ''}">Certification: ${esc(r.certification_indicator)}${certNote ? ` (${esc(certNote)})` : ''}</div>`
      : '';
    return `<div class="air-rd">
        <div class="air-rd-poll">${esc(r.parameter_name)} — <b>${esc(String(r.year))}</b></div>
        <div class="air-rd-val">${val} <span class="muted">· ${esc(r.metric_used || '')}</span></div>
        <div class="air-rd-std">Measured against: <b>${esc(r.pollutant_standard)}</b>${r.naaqs_level ? ` (current NAAQS ${esc(r.naaqs_level)} ${esc(r.naaqs_units || '')})` : ''}</div>
        ${excLine}
        ${cert}
      </div>`;
  }

  function airPopupHtml(d) {
    const row = (k, v) => v ? `<div class="row"><span class="k">${k}</span> ${esc(v)}</div>` : '';
    const loc = [d.city, d.county ? d.county + ' Co.' : ''].filter(Boolean).join(' · ');
    const reads = (d.readings || []).length
      ? `<div class="air-rd-head">Most recent annual reading per pollutant, vs the current NAAQS</div>`
        + d.readings.map(airReadingHtml).join('')
      : '<div class="muted small">No criteria-pollutant annual summary on record.</div>';
    return `<div class="air-popup">
      <h4>${esc(d.name || 'Air monitoring site')}</h4>
      ${(d.address || loc) ? `<div class="air-meta">${esc([d.address, loc].filter(Boolean).join(' · '))}</div>` : ''}
      <div class="air-facts">
        ${row('Reporting agency:', d.reporting_agency)}
        ${row('Monitoring objective:', d.monitoring_objective)}
        ${row('Measurement scale:', d.measurement_scale)}
        ${row('Measures:', (d.pollutants || []).join(', '))}
        ${d.first_year ? row('Data since:', String(d.first_year)) : ''}
        ${row('Last sample:', d.last_sample)}
      </div>
      ${reads}
      <div class="air-note">These are <b>measured</b> ambient concentrations at this monitor's
        scale &amp; siting objective — a reading does <b>not</b> represent unmonitored surrounding
        areas. Distinct from power-plant stack emissions (CAMD) and modeled air-toxics risk;
        never compared across them. Recent-year data may not be certified; agencies have up to
        6 months to report and AirData refreshes twice a year. Source: EPA AQS (AirData).</div>
    </div>`;
  }

  function bindAirDetail(m, s) {
    m.on('popupopen', async () => {
      if (m._airLoaded) return;
      try {
        let d = state.air._detail[s.key];
        if (!d) {
          d = await api('/api/air/site/' + encodeURIComponent(s.key));
          state.air._detail[s.key] = d;
        }
        m._airLoaded = true;
        m.setPopupContent(airPopupHtml(d));
      } catch (err) {
        m.setPopupContent('<div class="air-popup"><p class="muted small">Could not load the monitor record.</p></div>');
      }
    });
  }

  function renderAirMarkers() {
    if (state.air.layer) { state.air.layer.remove(); state.air.layer = null; }
    if (!state.air.showSites) {
      removeCanvasRenderer(state.air._canvas);
      state.air._canvas = null;
      updateAirStats();
      renderMarkerKeys();
      return;
    }
    const pane = airPane();
    const renderer = airCanvasRenderer();
    const grp = L.layerGroup();
    let n = 0;
    for (const s of state.air.sites) {
      if (s.lat == null || s.lng == null || !airSiteVisible(s)) continue;
      const m = L.circleMarker([s.lat, s.lng], {
        pane, renderer, radius: 6, weight: 1.4, color: '#0d1117',
        opacity: 0.95, fillColor: AIR_MARKER_COLOR, fillOpacity: 0.9,
      });
      m.bindPopup('<div class="air-popup"><div class="ogw-loading">Loading monitor record…</div></div>',
        { maxWidth: 340, className: 'air-popup-wrap' });
      bindAirDetail(m, s);
      m._pickName = s.name || ('Air monitor · ' + s.key);
      grp.addLayer(m);
      n += 1;
    }
    grp.addTo(state.map);
    state.air.layer = grp;
    if (n === 0) {
      removeCanvasRenderer(state.air._canvas);
      state.air._canvas = null;
    }
    updateAirStats();
    renderMarkerKeys();
  }

  function updateAirStats() {
    const leg = $('air-legend');
    if (leg) {
      leg.innerHTML = state.air.showSites
        ? `<span class="echo-key"><span class="cdot" style="background:${AIR_MARKER_COLOR}"></span>Ambient air monitor</span>`
        : '';
    }
    const el = $('air-stats');
    if (!el) return;
    if (!state.air.showSites) { el.textContent = ''; return; }
    const n = state.air.sites.filter(airSiteVisible).length;
    el.textContent = n
      ? `${n} of ${state.air.sites.length} monitoring sites shown (criteria pollutants)`
      : 'No monitoring sites in the selected pollutants';
  }

  async function refreshAirSites() {
    if (state.air.showSites) await loadAir();
    renderAirMarkers();
    renderMarkerKeys();
  }

  // ---- Air-monitor coverage choropleth (which counties have a monitor) ----
  const AIR_COV_HAS = '#2a9d8f';    // teal: county HAS an active monitor
  const AIR_COV_NONE = '#c98a2e';   // amber: NO monitor — the gap to make prominent

  async function loadAirCoverage() {
    if (state.air.coverageLoaded) return;
    const d = await api('/api/air/coverage');
    state.air.coverageByFips = new Map();
    for (const c of (d.counties || [])) state.air.coverageByFips.set(c.county_fips, c);
    state.air.coverageSummary = {
      with: d.counties_with, without: d.counties_without, without_names: d.without_names || [],
    };
    state.air.coverageLoaded = true;
  }

  // ---------- Hydraulic-fracturing chemical disclosures (FracFocus) ----------
  // Separate layer, ~26 wells — small enough for plain divIcon markers (no canvas).

  function fracfocusPane() {
    if (!state.map.getPane('fracfocus')) {
      state.map.createPane('fracfocus').style.zIndex = 652;   // above the well layer
    }
    return 'fracfocus';
  }

  async function loadFracfocus() {
    if (state.fracfocus.loaded) return;
    const d = await api('/api/oil-gas/fracfocus');
    state.fracfocus.wells = d.wells || [];
    state.fracfocus.maskedPct = (d.masked_pct != null ? d.masked_pct : 12.5);
    state.fracfocus.loaded = true;
  }

  // A CAS number that FracFocus discloses (not a trade-secret placeholder) links to
  // PubChem; masked entries are shown verbatim with no link and never guessed.
  function ffCasHtml(ing) {
    if (ing.masked) {
      return `<span class="ff-secret" title="Withheld by the operator as a trade secret — shown verbatim as published, not guessed">${esc(ing.cas || 'Trade secret')}</span>`;
    }
    if (ing.cas && /^\d{2,7}-\d{2}-\d$/.test(ing.cas)) {
      return `<a href="https://pubchem.ncbi.nlm.nih.gov/#query=${encodeURIComponent(ing.cas)}" target="_blank" rel="noopener">${esc(ing.cas)}</a>`;
    }
    return ing.cas ? esc(ing.cas) : '';
  }

  function ffFmtVol(v) {
    return (v == null || v === '') ? null : `${Math.round(v).toLocaleString()} gal`;
  }

  function ffPopupHtml(d, w) {
    const pct = state.fracfocus.maskedPct;
    const discs = (d.disclosures || []).map((disc) => {
      const ings = (disc.ingredients || [])
        .filter((i) => i.name || i.cas)          // skip empty registry rows
        .map((i) => {
          const cas = ffCasHtml(i);
          const p = (i.pct != null && i.pct !== '') ? ` <span class="muted">· ${(+i.pct).toPrecision(3)}% of job</span>` : '';
          return `<li>${i.name ? esc(i.name) : '<span class="muted">(unnamed)</span>'}${cas ? ` — CAS ${cas}` : ''}${p}</li>`;
        }).join('');
      const dates = [disc.job_start, disc.job_end].filter(Boolean).join(' – ');
      const vol = ffFmtVol(disc.water_volume);
      return `<div class="ff-disc">
        ${dates ? `<div class="row"><span class="k">Job:</span> ${esc(dates)}</div>` : ''}
        ${vol ? `<div class="row"><span class="k">Base water volume:</span> ${esc(vol)}</div>` : ''}
        <div class="ff-ing-head">Ingredients disclosed (${(disc.ingredients || []).filter((i) => i.name || i.cas).length})</div>
        <ul class="ff-ings">${ings}</ul>
      </div>`;
    }).join('');
    return `<div class="ff-popup">
      <h4>${esc((w && w.name) || 'Well')}</h4>
      ${w && w.operator ? `<div class="ff-meta">${esc(w.operator)}</div>` : ''}
      <div class="ff-sub">Hydraulic-fracturing chemical disclosure — FracFocus</div>
      ${discs}
      <div class="ff-note">Operators may withhold ingredient identities as trade secrets; about ${pct}% of Michigan ingredient records are masked and shown here verbatim as published (never guessed). CAS numbers link to PubChem. Source: FracFocus.</div>
    </div>`;
  }

  function bindFfDetail(m, w) {
    m.on('popupopen', async () => {
      if (m._ffLoaded) return;
      try {
        let d = state.fracfocus._detail[w.api_num];
        if (!d) {
          d = await api('/api/oil-gas/fracfocus/' + encodeURIComponent(w.api_num));
          state.fracfocus._detail[w.api_num] = d;
        }
        m._ffLoaded = true;
        m.setPopupContent(ffPopupHtml(d, w));
      } catch (err) {
        m.setPopupContent(`<div class="ff-popup"><h4>${esc(w.name || 'Well')}</h4>`
          + '<p class="muted small">Could not load the disclosure.</p></div>');
      }
    });
  }

  function renderFracfocus() {
    if (state.fracfocus.layer) { state.fracfocus.layer.remove(); state.fracfocus.layer = null; }
    if (!state.fracfocus.showSites) { renderMarkerKeys(); return; }
    const pane = fracfocusPane();
    const grp = L.layerGroup();
    for (const w of state.fracfocus.wells) {
      if (w.lat == null || w.lng == null) continue;
      const m = L.marker([w.lat, w.lng], {
        pane,
        icon: L.divIcon({
          className: 'ff-divicon',
          html: '<div class="ff-marker" title="Hydraulic-fracturing chemical disclosure (FracFocus)">◆</div>',
          iconSize: [18, 18], iconAnchor: [9, 9],
        }),
      });
      m.bindPopup('<div class="ff-popup"><div class="ogw-loading">Loading disclosure…</div></div>',
        { maxWidth: 340, className: 'ff-popup-wrap' });
      bindFfDetail(m, w);
      m._pickName = w.name || 'Frac disclosure';
      grp.addLayer(m);
    }
    grp.addTo(state.map);
    state.fracfocus.layer = grp;
    renderMarkerKeys();
  }

  // ---------- Power plants (EIA-860 inventory + CAMD measured emissions) ----------
  //
  // 289 plants, colored by fuel FAMILY (categorical, not a harm ranking). The
  // marker's ring distinguishes plants that report measured emissions to CAMD
  // (solid ring) from those that do not (dashed) — not size or a harm color.
  // Canvas rule: keep the renderer attached across ordinary re-renders; detach AND
  // null it on hide/empty so the next show builds a fresh renderer (no ghost).

  function powerPlantsPane() {
    if (!state.map.getPane('powerplants')) {
      state.map.createPane('powerplants').style.zIndex = 649;
    }
    return 'powerplants';
  }

  function powerPlantsCanvasRenderer() {
    if (!state.powerPlants._canvas) {
      powerPlantsPane();
      state.powerPlants._canvas = L.canvas({ pane: 'powerplants', padding: 0.5 });
    }
    return state.powerPlants._canvas;
  }

  async function loadPowerPlants() {
    if (state.powerPlants.loaded) return;
    const d = await api('/api/power-plants');
    state.powerPlants.plants = d.plants || [];
    state.powerPlants.families = d.families || [];
    state.powerPlants.counts = d.counts || {};
    state.powerPlants.loaded = true;
  }

  function ppFmtMass(v) {
    return v == null ? null : `${Math.round(v).toLocaleString()} tons`;
  }

  // Sparkline of measured CO2 mass across complete years (purple = nuclear/plant
  // accent; no harm implication — it's a trend line).
  function ppSpark(trend) {
    const pts = (trend || []).filter((t) => t.co2 != null);
    if (pts.length < 2) return '';
    const vals = pts.map((t) => t.co2);
    const max = Math.max(1, ...vals);
    const w = 150, h = 26, n = vals.length;
    const poly = vals.map((v, i) =>
      `${(i / (n - 1) * (w - 2) + 1).toFixed(1)},${(h - 2 - (v / max) * (h - 4)).toFixed(1)}`).join(' ');
    return `<div class="pp-spark-wrap"><svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">`
      + `<polyline points="${poly}" fill="none" stroke="#845ef7" stroke-width="1.5"/></svg>`
      + `<span class="muted small">CO₂ ${pts[0].year}–${pts[pts.length - 1].year}</span></div>`;
  }

  function ppEmissionsSection(d) {
    if (d.in_camd && d.emissions && d.emissions.latest) {
      const e = d.emissions.latest;
      const row = (k, v) => v != null
        ? `<div class="row"><span class="k">${k}</span> <b>${ppFmtMass(v)}</b></div>`
        : `<div class="row"><span class="k">${k}</span> <span class="muted">not reported this year</span></div>`;
      const partial = d.emissions.current_year_partial
        ? ' <span class="muted">(current year is partial — excluded)</span>' : '';
      return `<div class="pp-emis">
        <div class="pp-emis-head">Measured air emissions · ${e.year}${partial}</div>
        ${row('SO₂:', e.so2)}${row('NOₓ:', e.nox)}${row('CO₂:', e.co2)}
        ${ppSpark(d.emissions.trend)}
        <div class="pp-emis-note"><b>CEMS stack measurements under 40 CFR Part 75 — measured, not modeled.</b> This is the only measured air-emissions data in this app. Only SO₂, NOₓ and CO₂ (plus heat input and gross load) are reported — no particulate matter, VOCs or hazardous air pollutants, and <b>no mercury mass</b> (mercury is reported separately under MATS, from 2015). Part 75 substitutes conservative values when a monitor is offline, and some smaller units report calculated rather than CEMS values.</div>
      </div>`;
    }
    const why = d.combustion
      ? "a small fossil-combustion unit below the Clean Air Markets program's size / applicability thresholds"
      : 'a non-combustion plant — it does not burn fuel, so it emits no SO₂/NOₓ from combustion';
    return `<div class="pp-nocamd">
      <div class="pp-emis-head">No measured emissions</div>
      <p>This plant does <b>not</b> report to EPA's Clean Air Markets program (CAMD): it is ${why}. <b>Absence of emissions data is not evidence of no emissions.</b></p>
    </div>`;
  }

  function ppPopupHtml(d, p) {
    const color = (p && p.color) || '#adb5bd';
    const row = (k, v) => v ? `<div class="row"><span class="k">${k}</span> ${esc(v)}</div>` : '';
    const camdBadge = d.in_camd
      ? '<span class="pp-badge camd" title="Reports measured emissions to EPA Clean Air Markets (CAMD)">CAMD ✓</span>'
      : '<span class="pp-badge nocamd" title="Does not report to EPA Clean Air Markets">no CAMD</span>';
    return `<div class="pp-popup">
      <div class="pp-fam"><span class="cdot" style="background:${color}"></span> ${esc(d.family_label || '')} ${camdBadge}</div>
      <h4>${esc(d.name || 'Power plant')}</h4>
      ${d.operator ? `<div class="pp-meta">${esc(d.operator)}</div>` : ''}
      <div class="pp-facts">
        ${row('Fuel / energy source:', (d.energy_sources || []).join(', '))}
        ${d.total_mw != null ? `<div class="row"><span class="k">Nameplate capacity:</span> ${d.total_mw.toLocaleString()} MW</div>` : ''}
        ${row('Operating status:', (d.statuses || []).join(', '))}
        ${d.planned_retirement ? row('Planned retirement:', d.planned_retirement) : ''}
        ${row('County:', d.county)}
        <div class="row"><span class="k">ORIS code:</span> ${esc(d.code)}</div>
      </div>
      ${ppEmissionsSection(d)}
      <div class="pp-note">Inventory: EIA Form 860.${d.in_camd ? ' Emissions: EPA CAMD (CEMS, 40 CFR Part 75).' : ''}</div>
    </div>`;
  }

  function bindPpDetail(m, p) {
    m.on('popupopen', async () => {
      if (m._ppLoaded) return;
      try {
        let d = state.powerPlants._detail[p.code];
        if (!d) {
          d = await api('/api/power-plants/' + encodeURIComponent(p.code));
          state.powerPlants._detail[p.code] = d;
        }
        m._ppLoaded = true;
        m.setPopupContent(ppPopupHtml(d, p));
      } catch (err) {
        m.setPopupContent(`<div class="pp-popup"><h4>${esc(p.name || 'Power plant')}</h4>`
          + '<p class="muted small">Could not load the plant record.</p></div>');
      }
    });
  }

  function renderPowerPlants() {
    if (state.powerPlants.layer) { state.powerPlants.layer.remove(); state.powerPlants.layer = null; }
    if (!state.powerPlants.showSites) {
      removeCanvasRenderer(state.powerPlants._canvas);
      state.powerPlants._canvas = null;
      updatePowerPlantStats();
      renderMarkerKeys();
      return;
    }
    const pane = powerPlantsPane();
    const renderer = powerPlantsCanvasRenderer();
    const grp = L.layerGroup();
    let n = 0;
    for (const p of state.powerPlants.plants) {
      if (p.lat == null || p.lng == null) continue;
      if (state.powerPlants.filters[p.family] === false) continue;
      // Ring style — NOT size or a harm color — marks whether the plant reports
      // measured emissions to CAMD: solid bold ring = yes, dashed thin = no.
      const camd = p.in_camd;
      const m = L.circleMarker([p.lat, p.lng], {
        pane, renderer, radius: 6,
        color: '#111827', weight: camd ? 2 : 1,
        dashArray: camd ? null : '2,2',
        opacity: 0.95, fillColor: p.color, fillOpacity: camd ? 0.9 : 0.5,
      });
      m.bindPopup('<div class="pp-popup"><div class="ogw-loading">Loading plant record…</div></div>',
        { maxWidth: 330, className: 'pp-popup-wrap' });
      bindPpDetail(m, p);
      m._pickName = p.name;
      grp.addLayer(m);
      n += 1;
    }
    grp.addTo(state.map);
    state.powerPlants.layer = grp;
    if (n === 0) {
      removeCanvasRenderer(state.powerPlants._canvas);
      state.powerPlants._canvas = null;
    }
    updatePowerPlantStats();
    renderMarkerKeys();
  }

  function updatePowerPlantStats() {
    const leg = $('powerplants-legend');
    if (leg) {
      if (state.powerPlants.showSites && state.powerPlants.families.length) {
        const fams = state.powerPlants.families.map((f) =>
          `<span class="echo-key"><span class="cdot" style="background:${f.color}"></span>${esc(f.label)}</span>`).join('');
        leg.innerHTML = fams
          + '<span class="echo-key"><span class="pp-ring solid"></span>reports to CAMD</span>'
          + '<span class="echo-key"><span class="pp-ring dashed"></span>no CAMD data</span>';
      } else {
        leg.innerHTML = '';
      }
    }
    const el = $('powerplants-stats');
    if (!el) return;
    if (!state.powerPlants.showSites) { el.textContent = ''; return; }
    const shown = state.powerPlants.plants.filter(
      (p) => state.powerPlants.filters[p.family] !== false).length;
    el.textContent = shown ? `${shown} of ${state.powerPlants.plants.length} plants shown` : 'No plants in the selected fuels';
  }

  function updateLandfillStats() {
    const el = $('landfill-stats');
    if (!el) return;
    if (!state.landfill.loaded) { el.textContent = '—'; return; }
    const vis = state.landfill.sites.filter(landfillVisible);
    const haz = vis.filter((s) => s.category === 'hazardous').length;
    el.textContent = `${vis.length} active facilities · ${haz} hazardous-waste · click a marker for detail`;
  }

  function renderCountyLandfills(c) {
    const el = $('county-landfill-list');
    const count = $('county-landfill-count');
    if (!el) return;
    if (!c || !c.total) {
      if (count) count.textContent = '· none active';
      el.innerHTML = '<p class="muted small">No active licensed landfills or disposal facilities mapped in this county. Closed / pre-regulation sites may appear under <em>Industrial contamination</em> above.</p>';
      return;
    }
    if (count) count.textContent = `· ${c.total} facilit${c.total > 1 ? 'ies' : 'y'}${c.hazardous ? `, ${c.hazardous} hazardous` : ''}`;
    el.innerHTML = c.sites.map((s) => {
      const g = LANDFILL_GLYPH[s.category] || '\u{1F5D1}';
      const tri = s.tri_total_lbs != null ? ` · TRI ${fmtLbs(s.tri_total_lbs)}` : '';
      return `<div class="landfill-li ${s.category}"><span class="g">${g}</span>
        <span class="n">${s.name}${s.operator && s.operator !== s.name ? `<span class="muted small"> — ${s.operator}</span>` : ''}</span>
        <span class="s">${s.type_label || s.category}${tri}</span></div>`;
    }).join('');
  }

  // ---------- Golf courses overlay (OpenStreetMap) ----------
  // Golf courses are a pesticide-intensive turf land use that the USGS EPest
  // agricultural layer excludes entirely. This overlay maps WHERE that use
  // happens; it NEVER shows or estimates per-course pesticide amounts, because
  // Michigan publishes none (the popup's disclosure section explains why). The
  // footprint polygon shows the land area under turf management; the popup
  // carries the sourced turf-chemical list, the cited intensity comparison, and
  // the records-access gap. See app/golf_data.py + app/golf_content.py.
  function golfPane() {
    if (!state.map.getPane('golf')) {
      state.map.createPane('golf').style.zIndex = 646;   // ~ landfill markers
    }
    return 'golf';
  }
  function golfPolyPane() {
    if (!state.map.getPane('golfpoly')) {
      // Above the county choropleth/overlay panes, below the marker pins.
      state.map.createPane('golfpoly').style.zIndex = 415;
    }
    return 'golfpoly';
  }
  function newGolfClusterLayer() {
    if (typeof L.markerClusterGroup === 'function') {
      return L.markerClusterGroup({
        clusterPane: 'golf', maxClusterRadius: 48, chunkedLoading: true,
        showCoverageOnHover: false, spiderfyOnMaxZoom: true,
        // No off-screen culling — same reason as UST/TRI/landfill: culling can
        // drop an open popup's source marker during autoPan and shut the popup.
        // Golf popups are short today so it rarely bites, but keep it consistent.
        removeOutsideVisibleBounds: false,
      });
    }
    return L.layerGroup();   // graceful fallback if the cluster plugin didn't load
  }
  async function loadGolf() {
    if (state.golf.loaded) return;
    const d = await api('/api/golf/sites');
    state.golf.sites = d.sites || [];
    state.golf.legend = d.legend || null;
    state.golf._shared = null;   // rebuilt from the fresh legend on first popup
    state.golf.loaded = true;
  }
  function golfVisible(s) { return state.golf.filters[s.ownership_class] !== false; }
  function golfStyle(s) {
    const c = s.color || '#8b98a5';
    return { color: c, weight: 1.4, opacity: 0.9, fillColor: c,
             fillOpacity: 0.22, pane: golfPolyPane() };
  }

  function renderGolfCourses() {
    if (state.golf.markers) { state.golf.markers.remove(); state.golf.markers = null; }
    if (state.golf.polys) { state.golf.polys.remove(); state.golf.polys = null; }
    if (!state.golf.showSites) { updateGolfStats(); renderMarkerKeys(); return; }
    const pane = golfPane();
    const grp = newGolfClusterLayer();
    const polys = L.layerGroup();
    for (const s of state.golf.sites) {
      if (s.lat == null || s.lng == null || !golfVisible(s)) continue;
      const html = golfPopupHtml(s);
      // Footprint polygon (the whole point — it shows the land area under turf
      // management). Clicking it opens the same popup as the pin.
      if (s.geometry) {
        const gj = L.geoJSON(s.geometry, { style: () => golfStyle(s) });
        gj.bindPopup(html, { maxWidth: 340, className: 'golf-popup-wrap' });
        polys.addLayer(gj);
      }
      // Centroid pin — discoverable and clusterable at every zoom (fallback when
      // a course has no polygon, and a click target when the footprint is tiny).
      const m = L.marker([s.lat, s.lng], {
        pane,
        icon: L.divIcon({
          className: 'golf-divicon',
          html: `<div class="golf-marker" style="background:${s.color}"><span>${s.glyph}</span></div>`,
          iconSize: [24, 24], iconAnchor: [12, 12],
        }),
      });
      m.bindPopup(html, { maxWidth: 340, className: 'golf-popup-wrap' });
      m._pickName = s.name;
      grp.addLayer(m);
    }
    polys.addTo(state.map);
    grp.addTo(state.map);
    state.golf.polys = polys;
    state.golf.markers = grp;
    updateGolfStats();
    renderMarkerKeys();
  }

  function updateGolfStats() {
    const el = $('golf-stats');
    if (!el) return;
    if (!state.golf.loaded) { el.textContent = '—'; return; }
    const vis = state.golf.sites.filter(golfVisible);
    const muni = vis.filter((s) => s.ownership_class === 'municipal').length;
    el.textContent = `${vis.length} golf courses · ${muni} public/municipal · `
      + 'locations only — Michigan publishes no per-course pesticide amounts';
  }

  // The turf-chemical list + intensity comparison are identical for every course
  // (they're general turf-management facts, not course records), so build that
  // fragment once and reuse it in every popup.
  function golfChem(n) {
    // Show the full label; query PubChem on the clean name (drop parentheticals
    // like "Mecoprop (MCPP)" -> "Mecoprop", "PCNB (quintozene)" -> "PCNB").
    return chemLink(String(n).split(' (')[0].trim(), { label: n });
  }
  function golfSharedHtml() {
    if (state.golf._shared) return state.golf._shared;
    const lg = state.golf.legend || {};
    const chem = lg.turf_chemicals || [];
    const intensity = lg.intensity || {};
    const chemBlocks = chem.map((cat) =>
      `<div class="golf-chem-cat"><span class="cc">${cat.category}</span>`
      + `<div class="golf-chem-note muted small">${cat.note || ''}</div>`
      + `<div class="golf-chem-list">${(cat.chemicals || []).map(golfChem).join(', ')}</div>`
      + `</div>`).join('');
    const iSrc = intensity.source_url
      ? `<a href="${intensity.source_url}" target="_blank" rel="noopener">${intensity.source || 'source'}</a>`
      : (intensity.source || '');
    state.golf._shared =
      `<div class="golf-sec">
         <div class="golf-h">What's typically applied to golf-course turf</div>
         <p class="golf-note muted small">Chemicals commonly used in turfgrass management
           <strong>generally</strong> — <strong>not</strong> a record of what this course
           applies (no such record is public in Michigan). Tap any chemical for details.</p>
         ${chemBlocks}
       </div>
       <div class="golf-sec golf-intensity">
         <div class="golf-h">How intensive is golf-turf pesticide use?</div>
         <p>${intensity.headline || ''}</p>
         <p class="muted small">${intensity.basis_note || ''} ${intensity.regional_note || ''}</p>
         <p class="golf-cite small">Source: ${iSrc}</p>
       </div>`;
    return state.golf._shared;
  }

  function golfPopupHtml(s) {
    const lg = state.golf.legend || {};
    const disc = lg.disclosure || {};
    const loc = [s.city, s.county ? s.county + ' Co.' : ''].filter(Boolean).join(', ');
    const acres = s.acres ? `${Math.round(s.acres).toLocaleString()} acres` : '';
    const meta = [s.ownership_legend, loc, acres].filter(Boolean).join(' · ');
    const isMuni = s.ownership_class === 'municipal';

    // Disclosure gap — the substantive content. Municipal guidance is made
    // prominent for publicly-owned courses (records ARE obtainable there).
    let discHtml = `<div class="golf-sec golf-disclose${isMuni ? ' muni' : ''}">
      <div class="golf-h">Can you find out what this course applies?</div>
      <p>${disc.michigan || ''}</p>
      <p>${disc.private_vs_public || ''}</p>`;
    if (isMuni) {
      discHtml += `<p class="golf-guide"><strong>This is a publicly-owned course.</strong> ${disc.municipal_guidance || ''}</p>`;
    }
    discHtml += `<p class="muted small">${disc.industry || ''}</p>`
      + `<p class="muted small">${disc.could_exist || ''}</p></div>`;

    // Cross-references — context only, never causal.
    const agRank = s.county_ag_rank
      ? `${s.county} County ranks #${s.county_ag_rank} of 83 for reported <em>agricultural</em> pesticide use${s.high_ag_use ? ' (top quartile)' : ''}. `
      : '';
    let xref = `<div class="golf-xref"><span class="k">County context:</span> ${agRank}`
      + `The app's agricultural pesticide layer (USGS EPest) <strong>excludes</strong> golf `
      + `courses, so this land use is <strong>not</strong> counted in county pesticide totals.</div>`;
    if (s.water_site_id) {
      const comps = (s.water_compounds || []).map(golfChem).join(', ');
      xref += `<div class="golf-xref water"><span class="k">Nearby water monitoring (${s.water_site_km} km):</span> `
        + `${comps} detected at ${s.water_site_name}. This is <strong>nearby monitoring, not `
        + `attributable</strong> to this course — these turf-associated compounds also have `
        + `agricultural, lawn, and other sources.</div>`;
    }
    const site = s.website
      ? `<a href="${s.website}" target="_blank" rel="noopener">Course website →</a>` : '';

    return `<div class="golf-popup">
      <div class="golf-type" style="background:${s.color}">${s.glyph} ${s.ownership_legend}</div>
      ${s.operator ? `<div class="golf-operator">${s.operator}</div>` : ''}
      <h4>${s.name}</h4>
      ${meta ? `<div class="golf-meta">${meta}</div>` : ''}
      ${golfSharedHtml()}
      ${discHtml}
      <div class="golf-sec">${xref}</div>
      ${site ? `<div class="golf-links">${site}</div>` : ''}
      <div class="golf-src">Locations: OpenStreetMap (© OpenStreetMap contributors, ODbL)
        via Overpass — crowd-sourced, so coverage may be incomplete or out of date. No
        pesticide-use amounts are shown because Michigan publishes none for golf courses.</div>
    </div>`;
  }

  // Choropleth ramp for PFAS site density (dark → PFAS red).
  const PFAS_PALETTE = ['#22171b', '#361c24', '#4d2029', '#6a2530', '#8a2c37',
                        '#a83a41', '#c2535a', '#d67680', '#e79fa6', '#f4ccd0'];

  // ---------- PFAS overlay (Michigan MPART / EGLE) ----------
  // A dedicated first-class layer. Confirmed Sites read as red hazard markers;
  // Areas of Interest are amber diamonds (under investigation). Public-water
  // results render as hexbin polygons (never precise locations, by EGLE design).
  function pfasPane() {
    if (!state.map.getPane('pfas')) state.map.createPane('pfas').style.zIndex = 648;
    return 'pfas';
  }
  function pfasPolyPane() {
    if (!state.map.getPane('pfaspoly')) state.map.createPane('pfaspoly').style.zIndex = 416;
    return 'pfaspoly';
  }
  function newPfasClusterLayer() {
    if (typeof L.markerClusterGroup === 'function') {
      return L.markerClusterGroup({
        clusterPane: 'pfas', maxClusterRadius: 42, chunkedLoading: true,
        showCoverageOnHover: false, spiderfyOnMaxZoom: true,
        // No off-screen culling — same reason as UST/TRI/landfill: culling can
        // drop an open popup's source marker during autoPan and shut the popup.
        // PFAS site popups are short today so it rarely bites, but keep it consistent.
        removeOutsideVisibleBounds: false,
      });
    }
    return L.layerGroup();
  }
  async function loadPfas() {
    if (state.pfas.loaded) return;
    const d = await api('/api/pfas/features');
    state.pfas.features = d.features || [];
    state.pfas.legend = d.legend || null;
    state.pfas.loaded = true;
  }
  function pfasVisible(f) { return state.pfas.filters[f.kind] !== false; }

  // The 1,449 public-water-supply hexbins are the heavy part of this layer. Two
  // things keep them fast: (1) a dedicated Canvas renderer draws all of them in a
  // SINGLE <canvas> element instead of 1,449 individual SVG paths; (2) the layer
  // is built ONCE and cached — toggling just adds/removes the same instance rather
  // than re-parsing GeoJSON and reconstructing every polygon.
  function pfasCanvasRenderer() {
    if (!state.pfas._canvas) {
      pfasPolyPane();                                  // ensure the pane exists
      // padding 0.5 draws a little beyond the viewport so hexes don't pop in at
      // the edges while panning; Canvas culls off-screen drawing on its own.
      state.pfas._canvas = L.canvas({ pane: 'pfaspoly', padding: 0.5 });
    }
    return state.pfas._canvas;
  }

  function buildPfasPolyLayer() {
    // One L.geoJSON FeatureCollection (not 1,449 separate layers) on one canvas.
    const fc = { type: 'FeatureCollection', features: [] };
    for (const f of state.pfas.features) {
      if (f.kind !== 'pws' || !f.geometry) continue;
      fc.features.push({ type: 'Feature', geometry: f.geometry, properties: { f } });
    }
    return L.geoJSON(fc, {
      pane: 'pfaspoly',
      renderer: pfasCanvasRenderer(),
      style: (feat) => {
        const f = feat.properties.f;
        return { color: f.color, weight: 1, opacity: 0.8,
          fillColor: f.color, fillOpacity: 0.18 };
      },
      onEachFeature: (feat, layer) => {
        layer.bindPopup(pfasPopupHtml(feat.properties.f),
          { maxWidth: 340, className: 'pfas-popup-wrap' });
      },
    });
  }

  function ensurePfasPolyLayer() {
    if (!state.pfas._polyLayer) state.pfas._polyLayer = buildPfasPolyLayer();
    return state.pfas._polyLayer;
  }

  function renderPfas() {
    if (state.pfas.markers) { state.pfas.markers.remove(); state.pfas.markers = null; }
    // Hexbins: build-once + show/hide. Detach the cached layer when it shouldn't
    // show (full-layer off, or the PWS sub-filter off) — this fully removes it
    // from the map (no ghost) but keeps the instance so re-enabling is instant.
    const wantPolys = state.pfas.showSites && state.pfas.filters.pws !== false;
    if (!wantPolys && state.pfas._polyLayer && state.map.hasLayer(state.pfas._polyLayer)) {
      state.pfas._polyLayer.remove();
      // Also drop the dedicated canvas renderer — otherwise its blank full-map
      // <canvas> (pane 'pfaspoly', pointer-events:auto, z416, above the county
      // overlay pane) lingers and swallows county clicks. See hideAirToxicsLayer.
      removeCanvasRenderer(state.pfas._canvas);
    }
    if (!state.pfas.showSites) { updatePfasStats(); renderMarkerKeys(); return; }
    const pane = pfasPane();
    const grp = newPfasClusterLayer();
    for (const f of state.pfas.features) {
      if (!pfasVisible(f)) continue;
      if (f.lat == null || f.lng == null) continue;
      const isSite = f.kind === 'site';
      const isAoi = f.kind === 'aoi';
      // Site = solid red hazard square; AOI = amber diamond (under investigation).
      const cls = isSite ? 'pfas-marker site' : isAoi ? 'pfas-marker aoi' : 'pfas-marker';
      const size = (isSite || isAoi) ? 26 : 20;
      const m = L.marker([f.lat, f.lng], {
        pane,
        icon: L.divIcon({ className: 'pfas-divicon',
          html: `<div class="${cls}" style="width:${size}px;height:${size}px;background:${f.color}"><span>${f.glyph}</span></div>`,
          iconSize: [size, size], iconAnchor: [size / 2, size / 2] }),
      });
      m.bindPopup(pfasPopupHtml(f), { maxWidth: 340, className: 'pfas-popup-wrap' });
      m._pickName = f.name;
      grp.addLayer(m);
    }
    grp.addTo(state.map);
    state.pfas.markers = grp;
    if (wantPolys) ensurePfasPolyLayer().addTo(state.map);   // add is idempotent
    updatePfasStats(); renderMarkerKeys();
  }

  function updatePfasStats() {
    const el = $('pfas-stats');
    if (!el) return;
    if (!state.pfas.loaded) { el.textContent = '—'; return; }
    const vis = state.pfas.features.filter(pfasVisible);
    const sites = vis.filter((f) => f.kind === 'site').length;
    const aois = vis.filter((f) => f.kind === 'aoi').length;
    el.textContent = `${sites} confirmed sites · ${aois} areas of interest · investigation ongoing`;
  }

  function _pfasXlinks(f) {
    let out = '';
    if (f.contam_site_key) out += `<button type="button" class="pfas-xlink" data-lf-focus="contam" data-lat="${f.lat}" data-lng="${f.lng}">☣ Also a contamination / Superfund site · show on map →</button>`;
    if (f.tri_facility_id) out += `<button type="button" class="pfas-xlink" data-lf-focus="tri" data-id="${f.tri_facility_id}" data-lat="${f.lat}" data-lng="${f.lng}">🏭 Also reports to TRI · show on map →</button>`;
    if (f.landfill_site_key) out += `<button type="button" class="pfas-xlink" data-lf-focus="landfill" data-lat="${f.lat}" data-lng="${f.lng}">🗑 Also a landfill / waste facility · show on map →</button>`;
    return out ? `<div class="pfas-xlinks">${out}</div>` : '';
  }

  // Curated narrative block (app/pfas_narratives.py) for notable PFAS sites —
  // history + severity context on top of the live MPART fields. Every peak states
  // its medium AND the standard that applies to that medium (never a groundwater
  // reading against the drinking-water MCL), and every figure/advisory is sourced.
  function _pfasNum(v) {
    return (v == null || isNaN(v)) ? '' : Number(v).toLocaleString();
  }
  function _pfasPeakLi(pk) {
    const head = pk.value != null
      ? `<b>${_pfasNum(pk.value)} ${esc(pk.unit || 'ppt')}</b> ${esc(pk.analyte || '')}`
      : `<b>${esc(pk.text || pk.analyte || '')}</b>`;
    const loc = pk.location ? ` — ${esc(pk.location)}` : '';
    const sub = [];
    if (pk.medium) sub.push(`<span class="k">Medium:</span> ${esc(pk.medium)}`);
    if (pk.standard) sub.push(`<span class="k">Compared to:</span> ${esc(pk.standard)}`);
    if (pk.source) sub.push(`<span class="k">Source:</span> ${esc(pk.source)}`);
    return `<li>${head}${loc}${sub.map((s) => `<div class="pfas-narr-sub">${s}</div>`).join('')}</li>`;
  }
  // Parse a value that may already be an object/array or a JSON string; returns
  // null (never throws, never leaks the raw string) if it isn't parseable JSON.
  function _pfasMaybeParse(v) {
    if (v && typeof v === 'object') return v;
    if (typeof v === 'string') {
      const s = v.trim();
      if (s && (s[0] === '{' || s[0] === '[')) {
        try { return JSON.parse(s); } catch (e) { return null; }
      }
    }
    return null;
  }
  const _pfasIsFacts = (o) => o && typeof o === 'object' && !Array.isArray(o) &&
    (Array.isArray(o.peaks) || Array.isArray(o.advisories) || typeof o.status === 'string');
  const _pfasIsRefs = (a) => Array.isArray(a) && a.length > 0 &&
    a.every((x) => x && typeof x === 'object' && ('label' in x || 'url' in x));
  // A plain, human-readable string — NOT a JSON blob (so a raw '{"peaks":…}' is
  // never shown as text if the DB columns are mis-aligned).
  const _pfasPlain = (v) => (typeof v === 'string' && !/^\s*[[{]/.test(v)) ? v.trim() : '';

  // Resolve the narrative parts by SHAPE, not by field name. The curated data is
  // {title, prose, facts:{peaks,advisories,status}, refs:[{label,url}]}, but a
  // legacy database whose columns were copied out of order could put the facts
  // JSON in the title field, etc. Resolving by shape renders those correctly and,
  // crucially, never dumps a raw JSON string into the popup.
  function resolvePfasNarrative(f) {
    let facts = null; let refs = null;
    for (const c of [f.narrative_facts, f.narrative_title, f.narrative, f.narrative_refs]) {
      const parsed = _pfasMaybeParse(c);
      if (!facts && _pfasIsFacts(parsed)) facts = parsed;
      if (!refs && _pfasIsRefs(parsed)) refs = parsed;
    }
    let title = _pfasPlain(f.narrative_title);
    let prose = _pfasPlain(f.narrative);
    if (title && prose && title === prose) prose = '';          // avoid duplication
    if (!title && prose && prose.length < 90) { title = prose; prose = ''; }
    return { title, prose, facts: facts || {}, refs: refs || [] };
  }

  function pfasNarrativeHtml(f) {
    if (!f) return '';
    const { title, prose, facts, refs } = resolvePfasNarrative(f);
    const peaks = (facts.peaks || []).map(_pfasPeakLi).join('');
    const adv = (facts.advisories || []).map((a) =>
      `<li>⚠ ${esc(a.text)}${a.source ? ` <span class="pfas-narr-sub"><span class="k">Source:</span> ${esc(a.source)}</span>` : ''}</li>`).join('');
    const status = typeof facts.status === 'string' ? facts.status : '';
    const refsHtml = refs.map((r) =>
      r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.label || r.url)}</a>`
            : esc(r.label || '')).filter(Boolean).join(' · ');
    // Nothing usable (missing/empty/unparseable) → skip the block entirely.
    if (!title && !prose && !peaks && !adv && !status && !refsHtml) return '';
    return `<div class="pfas-narrative">
      ${title ? `<div class="pfas-narr-title">📋 ${esc(title)}</div>` : ''}
      ${prose ? `<p class="pfas-narr-text">${esc(prose)}</p>` : ''}
      ${peaks ? `<div class="pfas-narr-h">Documented peak levels</div><ul class="pfas-narr-list">${peaks}</ul>` : ''}
      ${adv ? `<div class="pfas-narr-h">Advisories</div><ul class="pfas-narr-list adv">${adv}</ul>` : ''}
      ${status ? `<div class="pfas-narr-status"><span class="k">Status:</span> ${esc(status)}</div>` : ''}
      ${refsHtml ? `<div class="pfas-narr-refs">Sources: ${refsHtml}</div>` : ''}
    </div>`;
  }

  function pfasPopupHtml(f) {
    const p = f.props || {};
    const loc = [f.city, f.county ? f.county + ' Co.' : ''].filter(Boolean).join(', ');
    if (f.kind === 'site' || f.kind === 'aoi') {
      const wells = f.residential_wells;
      const wellsHtml = wells
        ? `<div class="pfas-wells ${/^y/i.test(wells) ? 'yes' : 'no'}"><span class="k">Residential wells sampled:</span> <b>${esc(wells)}</b></div>`
        : '';
      const lead = f.site_lead
        ? `<div class="pfas-lead"><span class="k">EGLE site lead:</span> ${esc(f.site_lead)}`
          + `${f.site_lead_email ? ` · <a href="mailto:${esc(f.site_lead_email)}">${esc(f.site_lead_email)}</a>` : ''}`
          + `${f.site_lead_phone ? ` · ${esc(f.site_lead_phone)}` : ''}</div>`
        : '';
      const link = f.hyperlink
        ? `<a class="pfas-cta" href="${esc(f.hyperlink)}" target="_blank" rel="noopener">Official EGLE site investigation summary →</a>` : '';
      return `<div class="pfas-popup">
        <div class="pfas-type ${f.kind}" style="background:${f.color}">${f.glyph} ${esc(f.kind_label)}</div>
        <h4>${esc(f.name)}</h4>
        ${f.site_type ? `<div class="pfas-meta">${esc(f.site_type)}${loc ? ' · ' + esc(loc) : ''}</div>` : (loc ? `<div class="pfas-meta">${esc(loc)}</div>` : '')}
        ${f.kind === 'aoi' ? '<div class="pfas-aoi-note">An Area of Interest is under investigation — the PFAS source has not yet been determined, and residential wells in the area may be affected.</div>' : ''}
        ${pfasNarrativeHtml(f)}
        ${wellsHtml}
        ${lead}
        ${_pfasXlinks(f)}
        ${link}
        <div class="pfas-src">Source: Michigan PFAS Action Response Team (MPART) / EGLE, live. Investigation ongoing — absence of a site does not mean absence of PFAS.</div>
      </div>`;
    }
    if (f.kind === 'surface_water') {
      const det = p.detected || {};
      // Each compound chip is a clickable chem-link → the shared chemical-info
      // popup (PubChem-enriched; PFAS abbreviations resolved server-side via
      // app/pfas_chem.py). The delegated .chem-link handler stops propagation, so
      // opening it never disturbs this surface-water popup's own state.
      const chips = Object.keys(det).map((k) =>
        `<span class="pfas-chip chem-link" role="button" tabindex="0" `
        + `data-chem="${encodeURIComponent(k)}" title="What is ${esc(k)}? — tap for details">`
        + `${esc(k)} ${det[k]} ppt</span>`).join(' ');
      return `<div class="pfas-popup">
        <div class="pfas-type" style="background:${f.color}">${f.glyph} ${esc(f.kind_label)}</div>
        <h4>${esc(f.name)}</h4>
        ${p.waterbody ? `<div class="pfas-meta">${esc(p.waterbody)}${f.county ? ' · ' + esc(f.county) + ' Co.' : ''}</div>` : ''}
        <div class="pfas-conc">${chips || 'No key PFAS analytes above the reporting limit in the highest sample.'}</div>
        <div class="pfas-meta small">Highest sample${f.sample_date ? ` (${esc(f.sample_date)})` : ''}. Values in parts per trillion (ng/L). Surface water is not drinking water; for context, EPA's drinking-water limit for PFOA/PFOS is 4 ppt.</div>
        <div class="pfas-src">Source: EGLE Water Resources Division — surface-water PFAS sampling.</div>
      </div>`;
    }
    if (f.kind === 'pws') {
      return `<div class="pfas-popup">
        <div class="pfas-type" style="background:${f.color}">${f.glyph} ${esc(f.kind_label)}</div>
        <h4>Public water supply sampling area</h4>
        <div class="pfas-meta">${f.county ? esc(f.county) + ' County' : ''} · general hexbin area (exact system locations withheld by EGLE)</div>
        <div class="pfas-conc">
          <div><b>${p.systems || 0}</b> water system(s) · <b>${p.samples || 0}</b> samples · <b>${p.detections || 0}</b> with a PFAS detection</div>
          ${p.max_pfos != null ? `<div>Max PFOS: <b>${p.max_pfos} ppt</b></div>` : ''}
          ${p.max_pfoa != null ? `<div>Max PFOA: <b>${p.max_pfoa} ppt</b></div>` : ''}
        </div>
        <div class="pfas-meta small">${f.sample_date ? `Latest sample ${esc(f.sample_date)}. ` : ''}EPA's 2024 drinking-water limit for PFOA and PFOS is 4 ppt. Locations are shown as hexbin areas by EGLE's design to protect critical infrastructure.</div>
        <div class="pfas-src">Source: EGLE / AECOM — Public Water Supply PFAS sampling.</div>
      </div>`;
    }
    if (f.kind === 'fish') {
      const url = (state.pfas.legend && state.pfas.legend.mdhhs_fish_url) || f.hyperlink;
      return `<div class="pfas-popup">
        <div class="pfas-type" style="background:${f.color}">${f.glyph} ${esc(f.kind_label)}</div>
        <h4>${esc(f.name)}</h4>
        <div class="pfas-meta">${f.county ? esc(f.county) + ' County' : ''}${f.site_type ? ' · ' + esc(f.site_type) : ''}</div>
        <div class="pfas-conc">
          ${p.max_pfos_ppb != null ? `<div>Max PFOS in fish tissue: <b>${p.max_pfos_ppb} ppb</b></div>` : '<div>PFOS results on record for this water body.</div>'}
          ${(p.species || []).length ? `<div class="small">Species tested: ${p.species.map(esc).join(', ')}</div>` : ''}
        </div>
        <div class="pfas-meta small">${f.sample_date ? `Latest sample ${esc(f.sample_date)}. ` : ''}Fish-tissue PFOS is measured in parts per billion (<span class="gloss-term" data-gloss="ppb" tabindex="0">ppb</span>). Consumption guidance is set by MDHHS.</div>
        ${url ? `<a class="pfas-cta" href="${esc(url)}" target="_blank" rel="noopener">MDHHS Eat Safe Fish guidance →</a>` : ''}
        <div class="pfas-src">Source: Michigan Fish Contaminant Monitoring Program (EGLE).</div>
      </div>`;
    }
    // potw
    return `<div class="pfas-popup">
      <div class="pfas-type" style="background:${f.color}">${f.glyph} ${esc(f.kind_label)}</div>
      <h4>${esc(f.name)}</h4>
      <div class="pfas-meta">${f.county ? esc(f.county) + ' County' : ''}${p.permit ? ' · Permit ' + esc(p.permit) : ''}</div>
      <div class="pfas-conc">
        ${p.receiving_water ? `<div>Discharges to: ${esc(p.receiving_water)}${p.outfall ? ` (outfall ${esc(p.outfall)})` : ''}</div>` : ''}
        ${p.approved_ipp ? `<div>Approved industrial pretreatment program: <b>${esc(p.approved_ipp)}</b></div>` : ''}
        ${p.exceeds_gw_criteria ? `<div>Exceeds groundwater cleanup criteria: <b>${esc(p.exceeds_gw_criteria)}</b></div>` : ''}
      </div>
      ${f.site_lead ? `<div class="pfas-lead"><span class="k">EGLE contact:</span> ${esc(f.site_lead)}${f.site_lead_email ? ` · <a href="mailto:${esc(f.site_lead_email)}">${esc(f.site_lead_email)}</a>` : ''}</div>` : ''}
      ${f.hyperlink ? `<a class="pfas-cta" href="${esc(f.hyperlink)}" target="_blank" rel="noopener">MiEnviro permit record →</a>` : ''}
      <div class="pfas-src">Source: EGLE — Publicly Owned Treatment Works with PFAS data.</div>
    </div>`;
  }

  // ---------- EPA AirToxScreen 2019 air toxics risk census-tract choropleth ----------
  // A fine-grained choropleth (~2,769 tracts) shaded by modeled cancer risk. It
  // reuses the PFAS hexbin performance recipe: ONE Canvas renderer draws all the
  // tract polygons in a single <canvas>, the layer is built once and cached, and
  // the data is lazy-loaded only when the choropleth is selected.
  function airToxicsPane() {
    if (!state.map.getPane('airtox')) state.map.createPane('airtox').style.zIndex = 417;
    return 'airtox';
  }
  function airToxicsCanvasRenderer() {
    if (!state.airToxics._canvas) {
      airToxicsPane();
      state.airToxics._canvas = L.canvas({ pane: 'airtox', padding: 0.5 });
    }
    return state.airToxics._canvas;
  }
  // Cool sequential palette (from the legend), scaled linearly against the 95th
  // percentile so the common range shows variation and a few extreme ethylene-
  // oxide tracts don't flatten the whole map to one color.
  function airToxicsColor(risk) {
    const pal = (state.airToxics.legend && state.airToxics.legend.palette) || ['#1c5462', '#c3d64e'];
    const mx = state.airToxics._max || 1;
    const idx = Math.min(pal.length - 1, Math.max(0, Math.floor((risk / mx) * pal.length)));
    return pal[idx];
  }
  async function loadAirToxics() {
    if (state.airToxics.loaded) return;
    const d = await api('/api/airtoxics/features');
    state.airToxics.tracts = d.tracts || [];
    state.airToxics.legend = d.legend || null;
    state.airToxics.stats = d.stats || null;
    // 95th-percentile color ceiling for good visual spread on a skewed metric.
    const risks = state.airToxics.tracts.map((t) => t.r).sort((a, b) => a - b);
    state.airToxics._max = risks.length
      ? (risks[Math.floor(risks.length * 0.95)] || risks[risks.length - 1] || 1) : 1;
    state.airToxics.loaded = true;
  }
  function buildAirToxicsPolyLayer() {
    const fc = { type: 'FeatureCollection', features: [] };
    for (const t of state.airToxics.tracts) {
      if (!t.geometry) continue;
      fc.features.push({ type: 'Feature', geometry: t.geometry, properties: { t } });
    }
    return L.geoJSON(fc, {
      pane: 'airtox',
      renderer: airToxicsCanvasRenderer(),
      style: (feat) => ({ color: '#0d1117', weight: 0.3, opacity: 0.5,
        fillColor: airToxicsColor(feat.properties.t.r), fillOpacity: 0.72 }),
      onEachFeature: (feat, layer) => {
        layer.bindPopup(airToxicsPopupHtml(feat.properties.t),
          { maxWidth: 320, className: 'atx-popup-wrap' });
      },
    });
  }
  function ensureAirToxicsPolyLayer() {
    if (!state.airToxics._polyLayer) state.airToxics._polyLayer = buildAirToxicsPolyLayer();
    return state.airToxics._polyLayer;
  }
  function showAirToxicsLayer() {
    ensureAirToxicsPolyLayer().addTo(state.map);   // idempotent add
    updateAirToxicsStats();
  }
  function hideAirToxicsLayer() {
    if (state.airToxics._polyLayer && state.map.hasLayer(state.airToxics._polyLayer)) {
      state.airToxics._polyLayer.remove();
    }
    // CRITICAL: removing the polygon layer does NOT remove its dedicated canvas
    // RENDERER — Leaflet keeps a layer's custom renderer on the map after the
    // layer itself is gone. That leaves a blank, full-map <canvas> in the
    // 'airtox' pane (pointer-events:auto, z-index 417, ABOVE the county overlay
    // pane at z400) which silently swallows every county click until a page
    // refresh. Remove the renderer too. Re-showing re-adds it automatically when
    // the polygon layer is added back (Leaflet re-attaches the layer's renderer).
    removeCanvasRenderer(state.airToxics._canvas);
  }
  function updateAirToxicsStats() {
    const el = $('airtox-stats');
    if (!el) return;
    const s = state.airToxics.stats;
    el.textContent = s
      ? `${state.airToxics.tracts.length} tracts · Michigan avg ${s.mi_avg} · national avg ${s.national_avg} in-a-million`
      : '—';
  }
  // One-sentence clarifying clause for the "driven mostly by X" headline, so
  // secondary/background aren't dead ends a layperson can't interpret.
  function _atxDriverClause(key) {
    if (key === 'secondary') {
      return ' — which forms in the air from precursor emissions (traffic, industry, '
        + 'solvents), rather than being released directly from any one source';
    }
    if (key === 'background') {
      return ' — which reflects regional and long-range pollution already in the air, '
        + 'not local sources';
    }
    return '';
  }
  // What the percentages actually mean — not obvious, and it changes how they read.
  const ATX_SHARE_NOTE = 'Each bar is that category’s share of the total modeled '
    + 'cancer risk in this tract — <b>not</b> share of emissions or pollution by weight. '
    + 'Tap or hover a name to see what it means.';

  // Render the eight source-category bars, labels tappable for a plain definition.
  function _atxSourceBars(entries, ssum, meta) {
    return entries.map(([k, v]) => {
      const m = meta[k] || { label: k, color: '#8a94a3', gloss: '' };
      const pct = Math.round(v / ssum * 100);
      const pctTxt = (pct < 1 && v > 0) ? '<1%' : pct + '%';
      const lbl = m.gloss
        ? `<span class="gloss-term" data-gloss="${esc(m.gloss)}" tabindex="0">${esc(m.label)}</span>`
        : esc(m.label);
      return `<div class="atx-bar"><span class="atx-bar-l">${lbl}</span>`
        + `<span class="atx-bar-t"><span style="width:${pct}%;background:${m.color}"></span></span>`
        + `<span class="atx-bar-v">${pctTxt}</span></div>`;
    }).join('');
  }

  // Noncancer hazard-index block (new in AirToxScreen 2019). `hi` is a per-organ
  // {key: value} map; organs/note come from the legend. Framed with EPA's HI<=1
  // threshold — never "safe"/"clean"/"healthy", never implying absence of risk.
  function _atxHazardHtml(hi, organs, note) {
    if (!hi || !organs || !organs.length) return '';
    const fmt = (v) => (v == null) ? '—'
      : v === 0 ? '0' : (v < 0.01 ? '<0.01' : v.toFixed(2));
    const rows = organs.map((o) => {
      const v = hi[o.key];
      const le1 = (v != null && v <= 1) ? ' title="at or below 1"' : '';
      return `<div class="atx-hi-row"><span class="atx-hi-l">${esc(o.label)}</span>`
        + `<span class="atx-hi-v"${le1}>${fmt(v)}</span></div>`;
    }).join('');
    return `<div class="atx-hi">
      <div class="atx-hi-head">Noncancer <span class="gloss-term" data-gloss="hazard index" tabindex="0">hazard index</span> <span class="muted">— modeled, by organ system</span></div>
      <div class="atx-hi-rows">${rows}</div>
      ${note ? `<div class="atx-hi-note">${esc(note)}</div>` : ''}
    </div>`;
  }

  function airToxicsPopupHtml(t) {
    const L = state.airToxics.legend || {};
    const s = state.airToxics.stats || {};
    const mi = s.mi_avg, natl = s.national_avg;
    const vsMi = mi ? Math.round((t.r - mi) / mi * 100) : null;
    const srcMeta = {}; (L.sources || []).forEach((x) => { srcMeta[x.key] = x; });
    const src = t.src || {};
    const ssum = Object.values(src).reduce((a, b) => a + b, 0) || 1;
    const sorted = Object.entries(src).sort((a, b) => b[1] - a[1]);  // all 8 shown
    const dom = sorted[0];
    const bars = _atxSourceBars(sorted, ssum, srcMeta);
    const polls = (t.poll || []).slice(0, 5)
      .map((p) => `${chemLink(p[0])}`).join(', ');
    const vsCls = vsMi > 0 ? 'hi' : vsMi < 0 ? 'lo' : '';
    const vsTxt = vsMi != null ? `${Math.abs(vsMi)}% ${vsMi >= 0 ? 'above' : 'below'} MI avg` : '';
    return `<div class="atx-popup">
      <div class="atx-type">🌫 Air toxics cancer risk · modeled</div>
      <div class="atx-risk"><b>${t.r}</b> <span class="atx-unit">in a million</span>`
      + `${vsTxt ? ` <span class="atx-vs ${vsCls}">${vsTxt}</span>` : ''}</div>
      <div class="atx-meta">${esc(t.c || '')} County · Michigan avg ${mi} · national avg ${natl}</div>
      ${dom ? `<div class="atx-driver">Risk here is driven mostly by <b>${esc((srcMeta[dom[0]] || {}).label || dom[0])}</b>${_atxDriverClause(dom[0])}.</div>` : ''}
      <div class="atx-share-note">${ATX_SHARE_NOTE}</div>
      <div class="atx-bars">${bars}</div>
      ${polls ? `<div class="atx-poll"><span class="k">Top pollutants:</span> ${polls}</div>` : ''}
      ${_atxHazardHtml(t.hi, L.hazard_organs, L.hazard_note)}
      <details class="atx-caveat">
        <summary>⚠ A screening estimate — what this is (and isn't)</summary>
        <ul>${(L.caveats || []).map((c) => `<li>${esc(c)}</li>`).join('')}</ul>
        <div class="atx-assess">${esc(L.assessment || '')}. EPA cautions against comparing across assessment years, so this is not trended.</div>
      </details>
    </div>`;
  }

  // ---------- Underground Storage Tanks overlay (EGLE RRD) ----------
  // ~32k points, so we lazy-load per category (open leaking / closed / licensed)
  // and cluster. A licensed Part 211 tank must never look like a Part 213 release:
  // open leaking = prominent red, closed = amber, licensed = small muted grey.
  const UST_PALETTE = ['#241a15', '#3a2416', '#542c17', '#71341a', '#8f3d1d',
                       '#ae4a23', '#c85f2c', '#dc7c40', '#ec9f63', '#f7c795'];
  function ustPane() {
    if (!state.map.getPane('ust')) state.map.createPane('ust').style.zIndex = 643;
    return 'ust';
  }
  function newUstClusterLayer() {
    if (typeof L.markerClusterGroup === 'function') {
      return L.markerClusterGroup({
        clusterPane: 'ust', maxClusterRadius: 50, chunkedLoading: true,
        showCoverageOnHover: false, spiderfyOnMaxZoom: true,
        // No off-screen culling: UST popups are tall, so opening one autoPans the
        // map; culling could drop the open popup's source marker mid-pan and shut
        // the popup instantly (reported mobile bug). See coalash / landfill.
        removeOutsideVisibleBounds: false,
      });
    }
    return L.layerGroup();
  }
  function _ustCat(cat) {
    const list = (state.ust.legend && state.ust.legend.categories) || [];
    return list.find((c) => c.key === cat) || { glyph: '⛽', color: '#7f8b99', label: cat };
  }
  async function loadUstCategory(cat) {
    if (state.ust.loaded[cat]) return;
    const d = await api('/api/ust/sites', { category: cat });
    state.ust.legend = d.legend || state.ust.legend;
    state.ust.byCat[cat] = d.sites || [];
    state.ust.loaded[cat] = true;
  }
  async function ensureUstLoaded() {
    for (const cat of Object.keys(state.ust.filters)) {
      if (state.ust.filters[cat] && !state.ust.loaded[cat]) await loadUstCategory(cat);
    }
  }
  function ustSize(cat) {
    return cat === 'leaking_open' ? 26 : cat === 'leaking_closed' ? 22 : 17;
  }
  function renderUst() {
    if (state.ust.markers) { state.ust.markers.remove(); state.ust.markers = null; }
    if (!state.ust.showSites) { updateUstStats(); renderMarkerKeys(); return; }
    const pane = ustPane();
    const grp = newUstClusterLayer();
    for (const cat of Object.keys(state.ust.filters)) {
      if (!state.ust.filters[cat] || !state.ust.loaded[cat]) continue;
      const meta = _ustCat(cat);
      const size = ustSize(cat);
      const muted = cat === 'licensed' ? ' muted' : '';
      for (const f of state.ust.byCat[cat] || []) {
        if (f.lat == null || f.lng == null) continue;
        const m = L.marker([f.lat, f.lng], {
          pane,
          icon: L.divIcon({ className: 'ust-divicon',
            html: `<div class="ust-marker ${cat}${muted}" style="width:${size}px;height:${size}px;background:${meta.color}"><span>${meta.glyph}</span></div>`,
            iconSize: [size, size], iconAnchor: [size / 2, size / 2] }),
        });
        m.bindPopup(ustPopupHtml(f), { maxWidth: 340, className: 'ust-popup-wrap' });
        m._pickName = [f.a, f.ci].filter(Boolean).join(', ') || 'Storage-tank site';
        grp.addLayer(m);
      }
    }
    grp.addTo(state.map);
    state.ust.markers = grp;
    updateUstStats(); renderMarkerKeys();
  }
  function updateUstStats() {
    const el = $('ust-stats');
    if (!el) return;
    if (!state.ust.showSites) { el.textContent = '—'; return; }
    const open = (state.ust.byCat.leaking_open || []).length;
    el.textContent = state.ust.loaded.leaking_open
      ? `${open.toLocaleString()} open leaking releases mapped · toggle closed & licensed tanks above`
      : 'loading…';
  }
  function _ustProgramLabel(pg) {
    return pg === 213
      ? 'Part 213 — a confirmed leaking tank under state cleanup oversight'
      : pg === 211
      ? 'Part 211 — a licensed (registered) tank, not a reported leak'
      : '';
  }

  // ----- plain-language UST helpers (shared by the popup and the report) -----

  // A one/two-sentence explanation of what this actually is, by category. Visible
  // by default so a skimmer immediately gets "buried fuel tank leaked here".
  function _ustPlainLead(cat) {
    if (cat === 'leaking_open') {
      return 'A buried fuel tank at this site <b>leaked</b>, and the contamination is '
        + 'still being investigated or cleaned up. Underground storage tanks sit at gas '
        + 'stations, truck stops, auto shops, and industrial sites — when a tank or its '
        + 'underground piping corrodes or fails, fuel escapes into the soil and can reach '
        + 'groundwater.';
    }
    if (cat === 'leaking_closed') {
      return 'A buried fuel tank here <b>leaked in the past</b>, and the state has since '
        + 'determined the site met its cleanup criteria and closed the case. Note: '
        + '"closed" does <b>not</b> always mean all contamination was removed — some sites '
        + 'close with residual contamination left in place under land-use restrictions.';
    }
    return 'This is a <b>registered fuel tank with no reported leak</b> — most gas stations '
      + 'have these. It is <b>not</b> a documented contamination site.';
  }

  // EGLE Class 1–5 -> plain meaning. EGLE-sourced: the class maps 1:1 to the
  // dataset's own risk_condition text (Class 1 = immediate … Class 5 = closed),
  // confirmed against EGLE policy RRD-21. We show the code + a plain phrase.
  const UST_CLASS_PLAIN = {
    'Class 1': 'the state considers the risk present and immediate',
    'Class 2': 'risks are present and need action in the short term',
    'Class 3': 'risks are present and need action in the long term',
    'Class 4': 'risks are being controlled (interim / long-term state-funded action)',
    'Class 5': 'cleanup criteria were met — closure report approved',
    'No Longer A Facility': 'no longer an active facility',
    'Unknown': 'not yet determined',
  };
  function _ustClassPlain(cc) {
    if (!cc) return '';
    return UST_CLASS_PLAIN[cc] || '';
  }

  // "What typically leaks" — labeled explicitly as what petroleum releases usually
  // involve, NOT a site-specific measurement (EGLE carries no per-site chemical
  // list). Same honesty pattern as the golf-course turf chemicals. Chemical names
  // link through to the shared PubChem chemical popups.
  function _ustContaminantsHtml() {
    const c = (n) => chemLink(n);
    return `<p class="ust-sub">What typically leaks from a petroleum tank</p>`
      + `<p class="ust-fine">These tanks usually hold gasoline, diesel, used/waste oil, or `
      + `heating oil. When petroleum leaks, the substances of concern are usually the ones `
      + `below — this is <b>what such releases typically involve, not a measurement at this `
      + `specific site</b> (EGLE's dataset carries no per-site chemical list):</p>`
      + `<ul class="ust-chem-list">`
      + `<li>${c('Benzene')} — the biggest concern; a known human carcinogen linked to leukemia</li>`
      + `<li>${c('Toluene')}, ${c('Ethylbenzene')}, and ${c('Xylenes')} — with benzene these are `
      + `<span data-gloss="BTEX">BTEX</span>, the standard petroleum-contamination markers</li>`
      + `<li>${c('MTBE')} — a fuel additive used from the late 1970s into the early 2000s; `
      + `extremely mobile in groundwater and detectable by taste and odor at very low levels</li>`
      + `<li>${c('Naphthalene')} and other <span data-gloss="PAH">PAHs</span></li>`
      + `<li>${c('Lead')} — at sites with releases from the leaded-gasoline era (phased out `
      + `for on-road fuel by 1996)</li>`
      + `<li>Used-oil tanks may also involve heavy metals and sometimes chlorinated solvents</li>`
      + `</ul>`;
  }

  // The three exposure pathways in plain language — vapor intrusion is the one
  // people don't know about, so it's spelled out.
  function _ustPathwaysHtml() {
    return `<p class="ust-sub">How a leak could actually reach people</p>`
      + `<ul class="ust-path-list">`
      + `<li><b>Drinking water</b> — contamination migrating into groundwater used by private `
      + `wells, or (less commonly) affecting a public water supply.</li>`
      + `<li><b>Vapor intrusion</b> — petroleum <span data-gloss="vapor intrusion">vapors</span> `
      + `rising up through soil into the basements and crawlspaces of nearby buildings, `
      + `affecting indoor air. This can happen <b>even if you're on municipal water and never `
      + `touch the soil</b> — which is why being close to a release matters beyond just water.</li>`
      + `<li><b>Direct soil contact</b> — mainly on, or immediately next to, the site itself.</li>`
      + `</ul>`;
  }
  function _ustAccuracyNote(f) {
    if (f.am) return 'This point was located by address matching, not GPS — its position is approximate (may be off by a parcel or block).';
    if (f.ha && f.ha >= 50) return `Location accuracy about ${Math.round(f.ha)} m — treat the point as approximate.`;
    return '';
  }
  function ustPopupHtml(f) {
    const meta = _ustCat(f.c);
    const loc = [f.a, f.ci].filter(Boolean).join(', ');
    const isLeaking = f.c === 'leaking_open' || f.c === 'leaking_closed';
    const isOpen = f.c === 'leaking_open';
    const prog = _ustProgramLabel(f.pg);
    const acc = _ustAccuracyNote(f);

    // Regulatory detail, now with short inline explanations of the jargon.
    let body = '';
    if (isLeaking) {
      const bits = [];
      if (f.rs) {
        const relGloss = /open/i.test(f.rs)
          ? ' <span class="ust-gloss">— cleanup is not yet finished</span>'
          : /closed/i.test(f.rs)
          ? ' <span class="ust-gloss">— the state agreed cleanup criteria were met</span>' : '';
        bits.push(`<div><span class="k">Release status:</span> <b>${esc(f.rs)}</b>`
          + `${isOpen && f.orl ? ` · ${f.orl} open` : ''}${f.cr ? ` · ${f.cr} closed` : ''}${relGloss}</div>`);
      }
      if (f.cc) {
        const plain = _ustClassPlain(f.cc);
        const egle = f.rk ? ` <span class="ust-gloss">(EGLE: ${esc(f.rk)})</span>` : '';
        bits.push(`<div><span class="k">Site classification:</span> <b>${esc(f.cc)}</b>`
          + `${plain ? ` — ${esc(plain)}` : ''}${egle}</div>`);
      }
      // "corrective action" gloss where the process is named.
      if (isOpen) {
        bits.push('<div class="ust-gloss">The site is in <b>corrective action</b> — the '
          + 'required investigation and cleanup the responsible party must carry out until '
          + 'the release meets closure criteria.</div>');
      }
      body = bits.join('');
    } else {
      // Licensed: the plain lead above already explains it — don't repeat.
      body = '';
    }
    const tanks = (f.tt != null || f.at != null)
      ? `<div><span class="k">Tanks:</span> ${f.tt != null ? f.tt + ' total' : ''}${f.at != null ? ` · ${f.at} active` : ''}</div>` : '';
    const pm = f.pm ? `<div><span class="k">EGLE project manager:</span> ${esc(f.pm)}</div>` : '';
    const dist = f.wu ? `<div><span class="k">EGLE district:</span> ${esc(f.wu)}</div>` : '';
    const xlink = f.xc
      ? `<button type="button" class="ust-xlink" data-lf-focus="contam" data-lat="${f.lat}" data-lng="${f.lng}">☣ Also a contamination / Superfund site · show on map →</button>` : '';
    const ride = (state.ust.legend && state.ust.legend.ride_url)
      ? `<a class="ust-cta" href="${esc(state.ust.legend.ride_url)}" target="_blank" rel="noopener">EGLE RIDE Mapper${f.id ? ` (facility ${esc(f.id)})` : ''} →</a>` : '';
    // Deep detail (contaminants + pathways) tucked behind progressive disclosure —
    // only for leaking sites, where "what could reach me" actually matters.
    const more = isLeaking
      ? `<details class="ust-more"><summary>What leaks from a fuel tank, and how it could reach you</summary>`
        + `<div class="ust-more-body">${_ustContaminantsHtml()}${_ustPathwaysHtml()}</div></details>`
      : '';
    return `<div class="ust-popup">
      <div class="ust-type ${f.c}" style="background:${meta.color}">${meta.glyph} ${esc(meta.short || meta.label)}</div>
      <h4>${esc(f.n)}</h4>
      <div class="ust-plain">${_ustPlainLead(f.c)}</div>
      ${prog ? `<div class="ust-meta">${esc(prog)}</div>` : ''}
      ${loc ? `<div class="ust-meta">${esc(loc)}${f.co ? ' · ' + esc(f.co) + ' Co.' : ''}</div>` : (f.co ? `<div class="ust-meta">${esc(f.co)} County</div>` : '')}
      <div class="ust-body">${body}${tanks}${pm}${dist}</div>
      ${more}
      ${xlink ? `<div class="ust-xlinks">${xlink}</div>` : ''}
      ${acc ? `<div class="ust-accuracy">📍 ${esc(acc)}</div>` : ''}
      ${ride}
      <div class="ust-src">Source: Michigan EGLE Remediation &amp; Redevelopment (RRD)${f.lu ? ` · updated ${esc(f.lu)}` : ''}. Registered tanks only — unregistered / abandoned tanks (incl. most home heating-oil tanks) are not included.</div>
    </div>`;
  }

  // "Request monitoring records (FOIA)" button inside a landfill popup: build a
  // facility-specific, type-adapted request and open the reusable FOIA modal.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest && e.target.closest('[data-lf-foia]');
    if (!btn || typeof window.PMFoia === 'undefined') return;
    e.preventDefault();
    const s = state.landfill.sites.find((x) => x.site_key === btn.getAttribute('data-lf-foia'));
    if (!s) return;
    // The EGLE license_id means different things per program: Part 115 carries
    // the EGLE Site (WDS) ID; Part 111 carries the EPA/RCRA handler ID, with the
    // EGLE-internal WDS ID surfaced separately as alt_id.
    const licLabel = s.program === 'part111'
      ? 'Facility ID (EPA / RCRA handler ID)'
      : 'Facility ID (EGLE Site ID)';
    window.PMFoia.open({
      subject: s.name + (s.county ? ` · ${s.county} County` : ''),
      explainer: state.landfill.foiaAgency && state.landfill.foiaAgency.explainer,
      facility: {
        name: s.name, operator: s.operator, license_id: s.license_id,
        license_label: licLabel, alt_id: s.alt_id, alt_id_label: s.alt_id_label,
        address: s.address, city: s.city, zip: s.zip, county: s.county,
        type_label: s.type_label,
      },
      formNote: 'EGLE limits each request to one facility address. To request '
        + 'records for more than one facility, submit a separate request for each.',
      records: (s.foia && s.foia.records) || [],
      authority: s.foia && s.foia.authority,
      agency: state.landfill.foiaAgency,
    });
  });

  // Cross-link buttons inside landfill popups: enable the related overlay and
  // fly to the facility. Delegated so it works for dynamically-built popups.
  document.addEventListener('click', async (e) => {
    const el = e.target.closest && e.target.closest('[data-lf-focus]');
    if (!el) return;
    e.preventDefault();
    const kind = el.getAttribute('data-lf-focus');
    const lat = parseFloat(el.getAttribute('data-lat'));
    const lng = parseFloat(el.getAttribute('data-lng'));
    const zoom = Math.max(state.map.getZoom(), 10);
    if (kind === 'tri') {
      const id = el.getAttribute('data-id');
      const cb = $('tri-sites');
      if (cb && !cb.checked) { cb.checked = true; _refreshSectionBadges(); state.tri.showSites = true; await refreshTriSites(); }
      const m = state.tri.markerById && state.tri.markerById.get(id);
      if (m) { state.map.setView(m.getLatLng(), zoom); m.openPopup(); }
      else if (!Number.isNaN(lat)) state.map.setView([lat, lng], zoom);
    } else if (kind === 'contam') {
      const cb = $('contam-sites');
      if (cb && !cb.checked) {
        cb.checked = true; _refreshSectionBadges(); state.contam.showSites = true;
        await loadContamination(); renderContamMarkers(); renderMarkerKeys();
      }
      if (!Number.isNaN(lat)) state.map.setView([lat, lng], zoom);
    } else if (kind === 'landfill') {
      const cb = $('landfill-sites');
      if (cb && !cb.checked) {
        cb.checked = true; _refreshSectionBadges(); state.landfill.showSites = true;
        await loadLandfills(); renderLandfillMarkers();
      }
      if (!Number.isNaN(lat)) state.map.setView([lat, lng], zoom);
    }
  });

  // County link inside a popup (e.g. the ECHO facility popup) — navigate to that
  // county the same way the rest of the app does. Delegated for dynamic popups.
  document.addEventListener('click', (e) => {
    const el = e.target.closest && e.target.closest('[data-echo-county]');
    if (!el) return;
    e.preventDefault();
    const fips = el.getAttribute('data-echo-county');
    if (fips) openCounty(fips);
  });

  // ---------- Part 201 state cleanup sites (EGLE RRD) ----------
  //
  // 19,051 sites, so: single lazy fetch, canvas circleMarkers on a DEDICATED
  // renderer (the oil & gas pattern — proven at 92k points), client-side
  // filters over EGLE's verbatim RiskCondition values. RISK CONDITION IS NOT
  // A SEVERITY SCALE: every value renders in the SAME two colors — violet for
  // sites where EGLE recorded a determination, grey for the three values that
  // mean "no determination recorded" — so nothing reads as hot-to-cold.
  // Canvas rule: keep the renderer attached across ordinary re-renders; detach
  // AND null the ref only when the layer is hidden or ends up empty.
  const P201_COLOR = '#9d7bd8';        // all determinations — one color, no ramp
  const P201_NA_COLOR = '#8a93a6';     // "no determination recorded" — grey
  const P201_LUR_COLOR = '#d4a72c';    // land-use-restriction polygons (gold)
  const P201_NA_KEYS = ['inadequate_data', 'contact_lead', 'not_determined'];

  // EGLE's published key for LandUseRestrictionType abbreviations, verbatim
  // from the LRUR dataset description/metadata (ArcGIS items
  // db8af5ca0b6041238f5a800bc35ea2b3 / 6bfc773ae55241ce85736528fb21a0cd).
  const P201_LUR_KEY = {
    'RC': 'Restrictive Covenant', 'NCA': 'Notice of Corrective Action',
    'NAI': 'Notice of Aesthetic Impairment',
    'NAER': 'Notice of Approved Environmental Remediation',
    'NER': 'Notice of Environmental Remediation',
    'Ordinance': 'Local Ordinance',
    'MDOT': 'Michigan Department of Transportation, Environmental License Agreement',
    'Other IC': 'Other Institutional Control',
  };
  // Expansions published by EGLE in RRD program documents but NOT in the
  // dataset's own key — labeled as such when shown.
  const P201_LUR_PROGRAM_DOCS = {
    'CNTS': 'Covenant Not to Sue',
    'AOC': 'Administrative Order by Consent',
    'IRDC': 'Interim Response Designed to Meet Criteria',
  };
  // Any other code (e.g. DENAER): EGLE publishes no expansion — shown raw.

  // The two NUMERIC codes are also keyed in the same EGLE item descriptions
  // ("RestrictionType — Numeric Code for the type of restriction: 1 = ...";
  // "RestrictionStatus — Status of the restriction: 2 = Filed, Effective,
  // Issued, or Recorded"). Verbatim from EGLE; codes outside the key are
  // shown as "not in EGLE's published key", never guessed.
  const P201_RTYPE_KEY = {
    0: 'Other Institutional Control (incl. SLHC, PHIC, NOC)',
    1: 'Restrictive Covenant (RC)',
    2: 'Notice of Corrective Action (NCA)',
    3: 'Notice of Aesthetic Impairment (NAI)',
    4: 'Ordinance',
    5: 'Notice of Approved Environmental Remediation (NAER)',
    6: 'Notice of Environmental Remediation (NER)',
    7: 'Rescission of a Notice of Approved Environmental Remediation',
    9: 'Michigan Department of Transportation, Environmental License Agreement (MDOT)',
  };
  const P201_STATUS_KEY = { 2: 'Filed, Effective, Issued, or Recorded' };
  function p201NumCode(code, key) {
    if (code == null) return null;
    const meaning = key[code];
    return meaning
      ? `${esc(String(code))} — ${esc(meaning)}`
      : `${esc(String(code))} <span class="muted">(not in EGLE's published key)</span>`;
  }
  // The KermitId links to a scan of the actual recorded instrument — pattern
  // verified live (returns application/pdf for real deeds, e.g. the Lower
  // Ecorse Creek covenant).
  function p201DeedPdfUrl(kid) {
    if (!kid) return null;
    return 'https://www.egle.state.mi.us/environmentalmapper/'
      + encodeURIComponent(String(kid)) + '.pdf';
  }

  function p201LurLabel(code) {
    if (!code) return '';
    if (P201_LUR_KEY[code]) return `${esc(code)} — ${esc(P201_LUR_KEY[code])}`;
    if (P201_LUR_PROGRAM_DOCS[code]) {
      return `${esc(code)} — ${esc(P201_LUR_PROGRAM_DOCS[code])} <span class="muted">(per EGLE program documents; not in the dataset key)</span>`;
    }
    return `${esc(code)} <span class="muted">(EGLE publishes no expansion for this code)</span>`;
  }

  function part201Pane() {
    if (!state.map.getPane('part201')) {
      state.map.createPane('part201').style.zIndex = 642;
    }
    return 'part201';
  }
  // ONE canvas for BOTH sub-layers (sites + restriction polygons). Two stacked
  // sibling canvases broke polygon clicks: each L.canvas is a full-map element
  // that eats pointer events over its whole surface but hit-tests only its own
  // paths, so the upper (sites) canvas swallowed every click aimed at a polygon
  // on the lower one. On a shared canvas Leaflet hit-tests topmost-first across
  // everything drawn: dots (added last, drawn on top) win where they cover a
  // polygon, and the polygon takes the click anywhere else on its area.
  function part201Canvas() {
    if (!state.part201._canvas) {
      part201Pane();
      state.part201._canvas = L.canvas({ pane: 'part201', padding: 0.5 });
    }
    return state.part201._canvas;
  }

  async function loadPart201Sites() {
    if (state.part201.loaded) return;
    const d = await api('/api/part201/sites');
    state.part201.sites = d.sites || [];
    state.part201.legend = d.legend || null;
    state.part201.loaded = true;
  }
  async function loadPart201Restrictions() {
    if (state.part201.restrLoaded) return;
    const d = await api('/api/part201/restrictions');
    state.part201.restrictions = d.restrictions || [];
    state.part201.restrLoaded = true;
  }

  // Plain-language meaning of the three "no determination" values (what the
  // record SAYS — not an assessment of the site, which EGLE has not stated).
  const P201_NA_PLAIN = {
    inadequate_data: "EGLE doesn't have enough data on this site to assign a risk condition.",
    contact_lead: "EGLE's record directs inquiries to the division leading this site for its current status.",
    not_determined: 'No risk determination is recorded for this site.',
  };

  function part201PopupHtml(f) {
    const notAssessed = P201_NA_KEYS.includes(f.rc);
    const loc = [f.a, f.ci].filter(Boolean).join(', ');

    // Plain-meaning lead: what EGLE concluded, in their words, explained —
    // BEFORE any record metadata. Never an assessment of risk or safety.
    const lead = notAssessed
      ? `This property is on <span data-gloss="Part 201">Michigan's state list of
        contaminated sites</span>, but EGLE has <b>not stated a risk condition</b>
        for it. Its record says: <b>“${esc(f.rcv || 'Risks Not Determined')}”</b>
        — ${esc(P201_NA_PLAIN[f.rc] || 'no determination is recorded.')}
        That is a gap in the record, not a clean bill.`
      : `This property is on <span data-gloss="Part 201">Michigan's state list of
        contaminated sites</span>. EGLE's status for it, in their own words:
        <b>“${esc(f.rcv || 'not recorded')}”</b>. That wording is a
        <b>cleanup-status record, not a measurement</b> — it says where the site
        stands administratively, not what anyone is exposed to, and it is not a
        severity score.`;
    const meansLine = `<div class="ust-gloss">This record documents contamination
      at <b>this site</b>. It does not measure current exposure here, and it says
      nothing about neighboring properties either way.</div>`;

    const restr = (f.r || []).length ? f.r : null;
    const restrHtml = restr ? `<div class="p201-restr">🔒 <b>A land use restriction is
      recorded against this site</b> — ${restr.map((x) => {
        const bits = [];
        if (x.lur) bits.push(p201LurLabel(x.lur));
        if (x.deed) bits.push(`deed dated ${esc(x.deed)}`);
        if (x.acres != null) bits.push(`${x.acres.toFixed(2)} acres`);
        const pdf = p201DeedPdfUrl(x.kid);
        if (pdf) bits.push(`<a href="${pdf}" target="_blank" rel="noopener">read the recorded instrument (PDF) →</a>`);
        return bits.join(', ');
      }).join('; ')}. Contamination can lawfully remain in place under such an
      <span data-gloss="institutional controls">institutional control</span> —
      “closed” or “controlled” does not mean removed.</div>` : '';

    return `<div class="ust-popup p201-popup">
      <div class="ust-type" style="background:${notAssessed ? P201_NA_COLOR : P201_COLOR}">
        ${notAssessed ? 'No determination recorded' : 'Part 201 state cleanup site'}</div>
      <h4>${esc(f.n || 'Part 201 site')}</h4>
      ${loc ? `<div class="ust-meta">${esc(loc)}${f.co ? ' · ' + esc(f.co) + ' Co.' : ''}</div>` : (f.co ? `<div class="ust-meta">${esc(f.co)} County</div>` : '')}
      <div class="ust-plain">${lead}</div>
      ${meansLine}
      ${restrHtml}
      <div class="ust-body">
        ${f.cont ? `<div><span class="k">Contaminants (EGLE's list, verbatim):</span> ${esc(f.cont)}</div>` : ''}
        ${f.bt ? `<div><span class="k">Business type:</span> ${esc(f.bt)}</div>` : ''}
        ${f.bea === 'YES' ? `<div><span class="k">On file:</span> a <span data-gloss="BEA">Baseline Environmental Assessment</span> or notice — typically filed by a buyer to document contamination already known at purchase.</div>` : ''}
        ${f.id ? `<div><span class="k">EGLE SiteID:</span> ${esc(f.id)}</div>` : ''}
      </div>
      <a class="ust-cta" href="https://www.michigan.gov/egle/maps-data/ride" target="_blank" rel="noopener">EGLE RIDE — search SiteID ${esc(f.id || '')} for site documents →</a>
      <div class="ust-src">Source: Michigan EGLE Part 201 inventory${f.lu ? ` · record updated ${esc(f.lu)}` : ''}. EGLE: this layer “does not include all of the facilities that are subject to regulation under Part 201” — absence from it proves nothing about a property.</div>
    </div>`;
  }

  function p201RestrPopupHtml(r) {
    const loc = [r.a, r.ci].filter(Boolean).join(', ');
    const isRC = r.lur === 'RC';

    // Plain meaning FIRST: what this record says about this place, in words.
    // Describes the record only — never an assessment of risk or safety.
    const kind = isRC
      ? `a <span data-gloss="restrictive covenant">restrictive covenant</span>`
      : `a legal restriction (an <span data-gloss="institutional controls">institutional control</span>)`;
    const lead = `<div class="ust-plain">Contamination was documented at this
      property and left in place, and ${kind} is recorded on the deed limiting
      how this land can be used.</div>`;
    const meansLine = `<div class="ust-gloss">What this record tells you:
      contamination is <b>documented</b> here and the property's use is
      <b>legally restricted</b>. What it does not tell you: anything about
      current exposure at this spot, or anything about neighboring properties
      either way.</div>`;

    const siteLine = r.site
      ? `<div class="p201-restr">Recorded against <span data-gloss="Part 201">Part 201</span> site <b>${esc(r.site)}</b> (SiteID ${esc(r.loc)}) — its purple/grey dot carries the site's own record.</div>`
      : (r.pg && r.pg !== 'Part 201'
        ? `<div class="ust-gloss">A ${esc(r.pg)} restriction — recorded under that program, not the Part 201 site inventory.</div>` : '');
    const pdf = p201DeedPdfUrl(r.kid);

    // The numeric RestrictionType/RestrictionStatus codes live in a collapsed
    // raw-record section WITH their meanings — both keys are EGLE's own,
    // published in the LRUR dataset item descriptions on EGLE Open Data.
    const raw = `<details class="ust-more"><summary>Raw record fields (EGLE's codes, with EGLE's key)</summary>
      <div class="ust-more-body">
        ${r.rt != null ? `<div><span class="k">RestrictionType:</span> ${p201NumCode(r.rt, P201_RTYPE_KEY)}</div>` : ''}
        ${r.rs != null ? `<div><span class="k">RestrictionStatus:</span> ${p201NumCode(r.rs, P201_STATUS_KEY)}</div>` : ''}
        ${r.ref ? `<div><span class="k">EGLE reference:</span> ${esc(r.ref)}</div>` : ''}
        ${r.kid ? `<div><span class="k">Document id (KermitId):</span> ${esc(String(r.kid))}</div>` : ''}
        <p class="ust-fine">Code meanings are EGLE's own, from the "Land or Resource Use Restriction" dataset descriptions on EGLE Open Data — nothing here is interpreted by this app.</p>
      </div></details>`;

    return `<div class="ust-popup p201-popup">
      <div class="ust-type" style="background:${P201_LUR_COLOR};color:#0d1117">🔒 Land use restriction</div>
      <h4>${esc(r.n || 'Restricted parcel')}</h4>
      ${loc ? `<div class="ust-meta">${esc(loc)}</div>` : ''}
      ${lead}
      ${meansLine}
      <div class="ust-body">
        ${r.lur ? `<div><span class="k">Restriction:</span> ${p201LurLabel(r.lur)}</div>` : ''}
        ${r.deed ? `<div><span class="k">Recorded (deed date):</span> ${esc(r.deed)}</div>` : ''}
        ${r.ac != null ? `<div><span class="k">Area restricted:</span> ${r.ac.toFixed(2)} acres</div>` : ''}
        ${r.pg ? `<div><span class="k">Program:</span> ${esc(r.pg)}</div>` : ''}
      </div>
      ${siteLine}
      ${pdf ? `<a class="ust-cta" href="${pdf}" target="_blank" rel="noopener">Read the recorded instrument (PDF) →</a>` : ''}
      ${raw}
      <div class="ust-src">Source: Michigan EGLE Land/Resource Use Restriction open data (RRDOpenData layers 4–5). The deed date is when the instrument was recorded.</div>
    </div>`;
  }

  // Rebuilds BOTH sub-layers, restrictions first then dots, so the shared
  // canvas draws dots on top (draw order = add order) and hit-tests them first.
  // Any change to either sub-layer re-runs this whole function — re-adding only
  // the restrictions after the dots would paint parcels OVER the dots.
  function renderPart201() {
    if (state.part201.layer) { state.part201.layer.remove(); state.part201.layer = null; }
    if (state.part201.restrLayer) { state.part201.restrLayer.remove(); state.part201.restrLayer = null; }
    if (!state.part201.showSites) {
      // Hidden: detach + null the (single, shared) canvas — ghost-canvas guard.
      removeCanvasRenderer(state.part201._canvas);
      state.part201._canvas = null;
      updatePart201Stats(); renderMarkerKeys();
      return;
    }
    const pane = part201Pane();
    const renderer = part201Canvas();
    let n = 0;

    // --- restrictions first (drawn under the dots) ---
    if (state.part201.showRestrictions && state.part201.restrLoaded) {
      const rgrp = L.layerGroup();
      for (const r of state.part201.restrictions) {
        let lyr = null;
        if (r.geom) {
          lyr = L.geoJSON({ type: 'Feature', geometry: r.geom, properties: {} }, {
            pane, style: { renderer, color: P201_LUR_COLOR, weight: 1.5,
                           fillColor: P201_LUR_COLOR, fillOpacity: 0.25 },
          });
        } else if (r.lat != null && r.lng != null) {
          // The 161 point-only restrictions: small gold dot.
          lyr = L.circleMarker([r.lat, r.lng], {
            pane, renderer, radius: 4, weight: 1.2, color: P201_LUR_COLOR,
            opacity: 0.95, fillColor: P201_LUR_COLOR, fillOpacity: 0.4,
          });
          lyr._pickName = (r.n || 'Land use restriction');
        }
        if (!lyr) continue;
        lyr.bindPopup(p201RestrPopupHtml(r), { maxWidth: 360, className: 'ust-popup-wrap' });
        rgrp.addLayer(lyr);
        n += 1;
      }
      rgrp.addTo(state.map);
      state.part201.restrLayer = rgrp;
    }

    // --- site dots last (drawn on top, hit-tested first) ---
    const grp = L.layerGroup();
    for (const f of state.part201.sites) {
      if (!state.part201.filters[f.rc]) continue;
      if (f.lat == null || f.lng == null) continue;
      const na = P201_NA_KEYS.includes(f.rc);
      const m = L.circleMarker([f.lat, f.lng], {
        pane, renderer, radius: na ? 4 : 5, weight: 0.8, color: '#0d1117',
        opacity: 0.85, fillColor: na ? P201_NA_COLOR : P201_COLOR,
        fillOpacity: na ? 0.55 : 0.85,
      });
      m.bindPopup(part201PopupHtml(f), { maxWidth: 360, className: 'ust-popup-wrap' });
      m._pickName = f.n || 'Part 201 site';
      grp.addLayer(m);
      n += 1;
    }
    grp.addTo(state.map);
    state.part201.layer = grp;

    if (n === 0) {      // empty render: drop the canvas so no blank <canvas> lingers
      removeCanvasRenderer(state.part201._canvas);
      state.part201._canvas = null;
    }
    updatePart201Stats(); renderMarkerKeys();
  }

  function updatePart201Stats() {
    const el = $('part201-stats');
    if (!el) return;
    if (!state.part201.showSites || !state.part201.loaded) { el.textContent = ''; return; }
    let n = 0;
    for (const f of state.part201.sites) if (state.part201.filters[f.rc]) n += 1;
    const lur = state.part201.showRestrictions && state.part201.restrLoaded
      ? ` · ${state.part201.restrictions.length.toLocaleString()} land use restrictions` : '';
    el.textContent = `${n.toLocaleString()} sites shown${lur}`;
    // Fill the per-value counts into the sub-toggle labels once (from legend).
    if (state.part201.legend && !state.part201._countsFilled) {
      state.part201._countsFilled = true;
      for (const g of state.part201.legend.groups) {
        for (const v of g.values) {
          const span = $(`part201-n-${v.key}`);
          if (span) span.textContent = `(${v.count.toLocaleString()})`;
        }
      }
    }
  }

  // ---------- Spraying Programs directory overlay ----------
  // A curated directory of Michigan's organized spraying programs (spongy moth,
  // mosquito abatement, state arbovirus response). Each marker links out to the
  // official page for current schedules — this is NOT a live spray-date feed.
  function sprayingPane() {
    if (!state.map.getPane('spraying')) {
      state.map.createPane('spraying').style.zIndex = 655;  // above contam markers
    }
    return 'spraying';
  }

  function newSprayingClusterLayer() {
    if (typeof L.markerClusterGroup === 'function') {
      return L.markerClusterGroup({
        clusterPane: 'spraying', maxClusterRadius: 44, chunkedLoading: true,
        showCoverageOnHover: false, spiderfyOnMaxZoom: true,
        // No off-screen culling — same reason as UST/TRI/landfill: culling can
        // drop an open popup's source marker during autoPan and shut the popup.
        // Spraying popups are short today so it rarely bites, but keep it consistent.
        removeOutsideVisibleBounds: false,
      });
    }
    return L.layerGroup();   // graceful fallback if the cluster plugin didn't load
  }

  async function loadSprayingPrograms() {
    if (state.spraying.loaded) return;
    const d = await api('/api/spraying/programs');
    state.spraying.programs = d.programs || [];
    state.spraying.types = d.types || [];
    state.spraying.loaded = true;
  }

  function renderSprayingMarkers() {
    if (state.spraying.markers) { state.spraying.markers.remove(); state.spraying.markers = null; }
    if (!state.spraying.showMarkers) { renderMarkerKeys(); return; }
    const pane = sprayingPane();
    const grp = newSprayingClusterLayer();
    for (const p of state.spraying.programs) {
      if (p.lat == null || p.lon == null) continue;
      const size = 30;
      const m = L.marker([p.lat, p.lon], {
        pane,
        icon: L.divIcon({
          className: 'spraying-divicon',
          html: `<div class="spraying-marker" style="width:${size}px;height:${size}px;background:${p.color}"><span>${p.glyph}</span></div>`,
          iconSize: [size, size], iconAnchor: [size / 2, size / 2],
        }),
      });
      m.bindPopup(sprayingPopupHtml(p), { maxWidth: 340, className: 'spraying-popup-wrap' });
      m._pickName = p.name;
      grp.addLayer(m);
    }
    grp.addTo(state.map);
    state.spraying.markers = grp;
    renderMarkerKeys();
  }

  function sprayingPopupHtml(p) {
    const row = (k, v) => v ? `<div class="row"><span class="k">${k}</span> ${v}</div>` : '';
    // Chemical names are clickable → the shared PubChem chemical-info popup, so a
    // resident can learn what e.g. permethrin or Btk actually is.
    const chems = (p.pesticides || []).length
      ? (p.pesticides).map((c) => chemLink(c)).join(', ')
      : '<span class="muted">not specified — see official page</span>';
    return `<div class="spraying-popup">
      <div class="sp-type" style="background:${p.color}">${p.glyph} ${p.type_label}</div>
      <h4>${p.name}</h4>
      <div class="sp-meta">${p.area}</div>
      ${p.description ? `<p class="sp-desc">${p.description}</p>` : ''}
      ${row('Administered by:', p.administrator)}
      ${row('Pesticide(s) typically used:', chems)}
      ${row('Typical season:', p.season)}
      <a class="sp-official" href="${p.url}" target="_blank" rel="noopener">View official program page &amp; current schedule →</a>
      <div class="sp-source">Source: ${p.source}. Directory entry — confirm current dates on the official page.</div>
    </div>`;
  }

  // ---------- Coal ash (CCR) sites directory overlay ----------
  // A curated, essentially-complete directory of Michigan's coal combustion
  // residuals sites. The CCR rule is self-implementing (each utility posts its
  // own monitoring data), so each marker links to that operator's official CCR
  // page rather than showing live results. Color = closure status; the letter
  // = unit type (P/L/P+L); a ⚠ ring flags sites with a confirmed UNLINED unit.
  function coalAshPane() {
    if (!state.map.getPane('coalash')) {
      state.map.createPane('coalash').style.zIndex = 653;  // among the marker panes
    }
    return 'coalash';
  }

  function newCoalAshClusterLayer() {
    if (typeof L.markerClusterGroup === 'function') {
      // Only 17 sites statewide, so keep it simple and deterministic: no chunked
      // loading and no removeOutsideVisibleBounds. The latter matters because the
      // address report's "Show on map" flies to a site and opens its popup — with
      // markers culled off-screen mid-flight, that deep-link could miss its target
      // (seen on mobile). Keeping all markers rendered makes the deep-link reliable.
      return L.markerClusterGroup({
        clusterPane: 'coalash', maxClusterRadius: 44, chunkedLoading: false,
        showCoverageOnHover: false, spiderfyOnMaxZoom: true,
        removeOutsideVisibleBounds: false,
      });
    }
    return L.layerGroup();
  }

  async function loadCoalAsh() {
    if (state.coalAsh.loaded) return;
    const d = await api('/api/coal-ash/sites');
    state.coalAsh.sites = d.sites || [];
    state.coalAsh.statuses = d.statuses || [];
    state.coalAsh.unitTypes = d.unit_types || [];
    state.coalAsh.loaded = true;
  }

  function renderCoalAshMarkers() {
    if (state.coalAsh.markers) { state.coalAsh.markers.remove(); state.coalAsh.markers = null; }
    if (!state.coalAsh.showMarkers) { renderMarkerKeys(); return; }
    const pane = coalAshPane();
    const grp = newCoalAshClusterLayer();
    for (const s of state.coalAsh.sites) {
      if (s.lat == null || s.lon == null) continue;
      const size = 30;
      const cls = 'coalash-marker' + (s.unlined ? ' unlined' : '');
      const m = L.marker([s.lat, s.lon], {
        pane,
        icon: L.divIcon({
          className: 'coalash-divicon',
          html: `<div class="${cls}" style="background:${s.color}" title="${_rEsc(s.name)}">`
            + `<span class="ca-let">${s.unit_letter}</span>`
            + (s.unlined ? '<span class="ca-warn">⚠</span>' : '') + '</div>',
          iconSize: [size, size], iconAnchor: [size / 2, size / 2],
        }),
      });
      m.bindPopup(coalAshPopupHtml(s), { maxWidth: 360, className: 'coalash-popup-wrap' });
      m._pickName = s.name;                 // for the cross-layer "what's here" picker
      grp.addLayer(m);
    }
    grp.addTo(state.map);
    state.coalAsh.markers = grp;
    renderMarkerKeys();
  }

  function _coalAshCrosslinks(xl) {
    if (!xl) return '';
    const seg = (arr, label) => (arr && arr.length)
      ? `<div class="ca-xl-row"><span class="ca-xl-k">${label}:</span> `
        + arr.map((x) => `${_rEsc(x.name)}`).join(' · ') + '</div>' : '';
    const body = seg(xl.tri, 'TRI') + seg(xl.landfill, 'Landfill') + seg(xl.contamination, 'Contamination');
    if (!body) return '';
    return `<div class="ca-xl"><div class="ca-xl-h">Also mapped in this app (same site):</div>${body}</div>`;
  }

  function coalAshPopupHtml(s) {
    const row = (k, v) => v ? `<div class="row"><span class="k">${k}</span> ${v}</div>` : '';
    // Contaminant names are clickable → the shared PubChem chemical-info popup.
    const chems = (s.contaminants || []).length
      ? (s.contaminants).map((c) => chemLink(c)).join(', ')
      : '<span class="muted">no third-party groundwater findings compiled for this site</span>';
    const units = (s.units || []).length
      ? '<ul class="ca-units">' + s.units.map((u) => `<li>${_rEsc(u)}</li>`).join('') + '</ul>' : '';
    const unlinedFlag = s.unlined
      ? '<div class="ca-unlined">⚠ Includes a confirmed UNLINED unit — the higher-risk kind the CCR rule most concerns.</div>' : '';
    const contamBlock = (s.contaminants || []).length
      ? `<div class="ca-contam"><div class="ca-h">Groundwater contaminants identified <span class="ca-disputed">(third-party — disputed)</span></div>`
        + `<div class="ca-chips">${chems}</div>`
        + (s.contaminant_source ? `<div class="ca-src">${_rEsc(s.contaminant_source)}</div>` : '')
        + '</div>'
      : `<div class="ca-contam"><div class="ca-chips">${chems}</div></div>`;
    const gap = s.data_gap
      ? `<div class="ca-gap"><span class="ca-gap-i">ⓘ</span> ${_rEsc(s.data_gap)}</div>` : '';
    const approx = s.approx ? ' <span class="muted small">(location approximate)</span>' : '';
    return `<div class="coalash-popup">
      <div class="ca-status" style="background:${s.color}">${s.status_label} · ${_rEsc(s.unit_type_label)}</div>
      <h4>${_rEsc(s.name)}</h4>
      <div class="ca-meta">${_rEsc(s.operator)}</div>
      <div class="ca-meta">${_rEsc(s.city)}, ${_rEsc(s.county)} County${approx}</div>
      ${s.plant_status ? `<p class="ca-desc">${_rEsc(s.plant_status)}</p>` : ''}
      ${units ? `<div class="ca-h">Coal-ash units</div>${units}` : ''}
      ${unlinedFlag}
      ${row('Closure:', s.closure ? _rEsc(s.closure) : '')}
      ${contamBlock}
      ${gap}
      ${_coalAshCrosslinks(s.crosslinks)}
      <a class="ca-official" href="${_rEsc(s.ccr_url)}" target="_blank" rel="noopener">View ${_rEsc(s.ccr_host)} CCR compliance page →</a>
      <div class="ca-source">Source: ${_rEsc(s.source)}. Directory entry — the legally-required monitoring data lives on the operator's CCR page.</div>
    </div>`;
  }

  // ===================== Drinking water systems (EPA service areas + SDWIS) =====================
  // Treated tap water judged against drinking-water standards. Kept apart from
  // the ambient water-quality layer on purpose: different medium, different
  // standards, no cross-reference.
  //
  // The layer is EPA's service area POLYGON for each active community water
  // system. Most are EPA model estimates; those are drawn dashed and faint, and
  // the ones built from utility or local records solid and stronger, so the two
  // can be told apart on the map itself. A few systems with no polygon but a
  // trustworthy coordinate are drawn as hollow "location only" rings.
  //
  // Polygons are drawn on ONE dedicated canvas whose pane has pointer-events:none
  // and whose paths are non-interactive, so the canvas can never swallow a click
  // meant for anything else, on or off. Clicks are hit-tested here instead
  // (cwsHandleClick, called from the map's capture-phase click handler): that is
  // what lets a click list EVERY system covering a point, because these polygons
  // genuinely overlap (Highland Park and Hamtramck sit inside Detroit).
  // The renderer is still removed on hide (removeCanvasRenderer).
  const CWS_COLOR = { open: '#f85149', past: '#e3a008', none: '#4aa3ff' };
  const _cwsKind = (s) => (s.hb_open ? 'open' : (s.hb ? 'past' : 'none'));

  function cwsAreaPane() {
    if (!state.map.getPane('cwsarea')) {
      const p = state.map.createPane('cwsarea');
      p.style.zIndex = 412;                // an area overlay: above counties, below every marker pane
      p.style.pointerEvents = 'none';
    }
    return 'cwsarea';
  }
  function cwsPane() {
    if (!state.map.getPane('cws')) state.map.createPane('cws').style.zIndex = 647;
    return 'cws';
  }

  async function loadCws() {
    if (state.cws.loaded) return;
    const d = await api('/api/water-systems/sites');
    state.cws.available = d.available !== false;
    state.cws.areas = d.areas || [];
    state.cws.points = d.points || [];
    state.cws.coverage = d.coverage || null;
    state.cws.loaded = true;
    renderCwsCoverage();
  }

  // Fill the caveat box and the stats line with the live counts.
  function renderCwsCoverage() {
    const stats = $('cws-stats');
    const c = state.cws.coverage;
    if (!state.cws.available || !c) {
      if (stats) stats.textContent = 'Water system data is not loaded in this copy of the database.';
      return;
    }
    const vals = {
      community_active: c.community_active,
      areas_drawn: c.areas_drawn,
      areas_modeled: c.areas_modeled,
      areas_sourced: c.areas_sourced,
      modeled_pct: Math.round((c.areas_modeled / Math.max(1, c.areas_drawn)) * 100),
      areas_excluded: c.areas_excluded,
      no_boundary: c.no_boundary,
      location_only: c.location_only,
      not_drawn_at_all: c.not_drawn_at_all,
      non_community: c.active_systems_all_types - c.community_active,
    };
    document.querySelectorAll('#cws-caveat [data-cws], .cws-key [data-cws]').forEach((el) => {
      const v = vals[el.getAttribute('data-cws')];
      if (typeof v === 'number') el.textContent = v.toLocaleString();
    });
    if (stats) {
      stats.textContent = `${c.areas_drawn.toLocaleString()} service areas + ${c.location_only} location-only systems, `
        + `of ${c.community_active.toLocaleString()} community systems · ${c.unresolved_health_drawn} with an unresolved health-based violation`;
    }
  }

  // Estimates are dashed and faint; boundaries from utility/local records are
  // solid and stronger. Color is the violation status in both cases.
  function cwsAreaStyle(a) {
    const color = CWS_COLOR[_cwsKind(a)];
    return a.sym === 's'
      ? { color, weight: 2, opacity: 0.95, fillColor: color, fillOpacity: 0.30 }
      : { color, weight: 1.2, opacity: 0.85, dashArray: '5 4', fillColor: color, fillOpacity: 0.09 };
  }

  function renderCwsLayer() {
    cwsClearSelection();
    cwsClearHover();
    cwsBindHover();
    cwsHideNotice();
    if (state.cws.layer) { state.cws.layer.remove(); state.cws.layer = null; }
    if (state.cws.markers) { state.cws.markers.remove(); state.cws.markers = null; }
    if (!state.cws.on) {
      removeCanvasRenderer(state.cws._canvas);
      renderMarkerKeys();
      return;
    }
    if (!state.cws._canvas) state.cws._canvas = L.canvas({ pane: cwsAreaPane(), padding: 0.3 });
    // One multi-part path per system; the API sends them largest first, so small
    // systems are drawn on top of the big ones that surround them.
    const grp = L.featureGroup();
    for (const a of state.cws.areas) {
      if (!a._ll) a._ll = L.GeoJSON.coordsToLatLngs(a.geom.coordinates, a.geom.type === 'MultiPolygon' ? 2 : 1);
      L.polygon(a._ll, {
        renderer: state.cws._canvas, pane: 'cwsarea', interactive: false,
        smoothFactor: 1.5, ...cwsAreaStyle(a),
      }).addTo(grp);
    }
    grp.addTo(state.map);
    state.cws.layer = grp;

    // Location-only systems: a hollow ring, never a filled area.
    const pane = cwsPane();
    const pts = L.layerGroup();
    for (const s of state.cws.points) {
      const m = L.marker([s.lat, s.lng], {
        pane,
        icon: L.divIcon({
          className: 'cws-divicon',
          html: `<div class="cws-ring" style="border-color:${CWS_COLOR[_cwsKind(s)]}" title="${_rEsc(s.name)} (location only, service area unknown)"></div>`,
          iconSize: [28, 28], iconAnchor: [14, 14],
        }),
      });
      m.bindPopup(`<div class="cws-popup"><h4>${_rEsc(s.name)}</h4><p class="muted small">Loading the EPA record…</p></div>`,
        { maxWidth: 340, className: 'cws-popup-wrap' });
      m.on('popupopen', async () => {
        if (m._cwsLoaded) return;
        try {
          m.setPopupContent(cwsPopupHtml(await cwsDetail(s.pwsid)));
          m._cwsLoaded = true;
        } catch (err) {
          m.setPopupContent(`<div class="cws-popup"><h4>${_rEsc(s.name)}</h4>`
            + '<p class="muted small">Could not load the EPA record for this system.</p></div>');
        }
      });
      m._pickName = `${s.name} (location only)`;
      pts.addLayer(m);
    }
    pts.addTo(state.map);
    state.cws.markers = pts;
    renderMarkerKeys();
  }

  async function cwsDetail(pwsid) {
    let d = state.cws.detail[pwsid];
    if (!d) {
      d = await api('/api/water-systems/system/' + encodeURIComponent(pwsid));
      state.cws.detail[pwsid] = d;
    }
    return d;
  }

  // ---- hit-testing: every system whose polygon contains the point ----
  function _cwsInRing(x, y, ring) {
    let inside = false;
    for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      const xi = ring[i][0], yi = ring[i][1], xj = ring[j][0], yj = ring[j][1];
      if (((yi > y) !== (yj > y)) && (x < ((xj - xi) * (y - yi)) / (yj - yi) + xi)) inside = !inside;
    }
    return inside;
  }
  // 1 = inside the system's area. 2 = inside one of its outer rings but in a
  // hole of that ring, and not inside the system by any other part: a GAP in
  // EPA's drawing. 0 = neither. The geometry is read as ingested; a gap is only
  // ever reported, never filled.
  function _cwsInGeom(x, y, g) {
    const polys = g.type === 'MultiPolygon' ? g.coordinates : [g.coordinates];
    let gap = false;
    for (const rings of polys) {
      if (!_cwsInRing(x, y, rings[0])) continue;
      let inHole = false;
      for (let k = 1; k < rings.length; k++) if (_cwsInRing(x, y, rings[k])) { inHole = true; break; }
      if (!inHole) return 1;
      gap = true;
    }
    return gap ? 2 : 0;
  }
  function cwsAt(latlng) {
    const x = latlng.lng, y = latlng.lat, hits = [], gaps = [];
    for (const a of state.cws.areas) {
      const b = a.bbox;
      if (x < b[0] || x > b[2] || y < b[1] || y > b[3]) continue;
      const r = _cwsInGeom(x, y, a.geom);
      if (r === 1) hits.push(a); else if (r === 2) gaps.push(a);
    }
    const bySize = (p, q) => p.km2 - q.km2;       // smallest (most specific) first
    return { hits: hits.sort(bySize), gaps: gaps.sort(bySize) };
  }

  // Every OTHER overlay's clickable shape under the click: PFAS hexbins, Areas of
  // Concern, watersheds, air-toxics tracts, golf footprints. Counties are not
  // overlays and point markers are handled before this is reached. This asks
  // each shape the same question its own renderer would (_containsPoint), so it
  // works for canvas and SVG layers alike.
  const CWS_OTHER_LABEL = {
    pfaspoly: 'PFAS · public water test area', aoc: 'Area of Concern', watersheds: 'Watershed',
    airtox: 'Air toxics · census tract', golfpoly: 'Golf course',
  };
  function cwsOtherShapesAt(ev, latlng) {
    const p = state.map.mouseEventToLayerPoint(ev);
    const out = [];
    state.map.eachLayer((l) => {
      if (!(l instanceof L.Polygon) || !l.options.interactive) return;
      if (l.options.pane === 'cwsarea' || l.options.pane === 'inspect') return;
      if (state.geoLayer && state.geoLayer.hasLayer(l)) return;       // a county
      if (!l._containsPoint || !l._parts || !l._containsPoint(p)) return;
      const pr = (l.feature && l.feature.properties) || {};
      const name = pr.name || (pr.f && pr.f.name) || (pr.t && (pr.t.name || pr.t.geoid)) || l._pickName || '';
      const label = CWS_OTHER_LABEL[l.options.pane] || 'Map area';
      out.push({
        layer: label, name: name || label,
        marker: { openPopup: () => {
          if (l.getPopup && l.getPopup()) l.openPopup(latlng);
          else l.fire('click', { latlng, layerPoint: p, containerPoint: state.map.latLngToContainerPoint(latlng), originalEvent: ev });
        } },
      });
    });
    return out;
  }

  // Called from the capture-phase map click handler when no point marker is
  // under the click. Returns true when the click was taken.
  //   - nothing of ours here            -> not taken; other layers behave as before
  //   - exactly one thing, a system     -> its popup
  //   - exactly one thing, a gap        -> the gap panel
  //   - several (systems, gaps, and any other overlay's shape here) -> the shared
  //     chooser, so no layer silently wins
  function cwsHandleClick(ev, containerPt) {
    if (!state.cws.on || !state.cws.areas.length) return false;
    if (state.map.dragging && state.map.dragging.moved && state.map.dragging.moved()) return false;
    const t = ev.target;
    if (!t || !t.closest || t.closest('.leaflet-marker-icon')) return false;
    const latlng = state.map.containerPointToLatLng(containerPt);
    const { hits, gaps } = cwsAt(latlng);
    if (!hits.length && !gaps.length) {
      cwsMaybeNotice(ev, latlng);          // never takes the click
      return false;
    }
    cwsHideNotice();
    const others = cwsOtherShapesAt(ev, latlng);
    if (hits.length + gaps.length + others.length === 1) {
      if (hits.length) cwsOpenArea(hits[0], latlng); else cwsOpenGap(gaps[0], latlng);
      return true;
    }
    const items = hits.map((a) => ({
      layer: a.sym === 's' ? 'Water system · boundary from records' : 'Water system · EPA estimate',
      name: a.name,
      marker: { openPopup: () => cwsOpenArea(a, latlng) },
    })).concat(gaps.map((a) => ({
      layer: "Water system · gap in EPA's boundary",
      name: a.name,
      marker: { openPopup: () => cwsOpenGap(a, latlng) },
    })), others);
    const nSys = hits.length + gaps.length;
    showMarkerPicker(items, containerPt, others.length
      ? `${items.length} things on the map cover this spot. Pick one`
      : `${nSys} water systems cover this spot. Pick one`);
    return true;
  }

  // ---- "no boundary here" notice ----
  // A click on land that is in no water system shape and no gap, and on no other
  // feature, gets a short passing note so the blank map is not read as "no water
  // system". It names no system (which one serves the spot is unknown) and it
  // never takes the click: a county under the click is still selected as usual.
  //
  // "On land" is the same geometry the Cropland Data Layer is clipped to: the
  // union of the county polygons (see cdlClipRings). Open Great Lakes water is
  // outside every county in that file, so it gets no notice. No water mask is
  // invented here; the outline is generalized, so narrow waters such as the
  // Detroit River and the bays count as land.
  function cwsOnStateLand(latlng) {
    if (!state.geojson) return null;               // unknown: caller shows the notice
    if (!state.cws._land) {
      state.cws._land = state.geojson.features.filter((f) => f.geometry).map((f) => {
        let a = 180, b = 90, c = -180, d = -90;
        const polys = f.geometry.type === 'MultiPolygon' ? f.geometry.coordinates : [f.geometry.coordinates];
        for (const rings of polys) for (const pt of rings[0]) {
          if (pt[0] < a) a = pt[0]; if (pt[0] > c) c = pt[0];
          if (pt[1] < b) b = pt[1]; if (pt[1] > d) d = pt[1];
        }
        return { bbox: [a, b, c, d], geom: f.geometry };
      });
    }
    const x = latlng.lng, y = latlng.lat;
    for (const f of state.cws._land) {
      const b = f.bbox;
      if (x < b[0] || x > b[2] || y < b[1] || y > b[3]) continue;
      if (_cwsInGeom(x, y, f.geom) === 1) return true;
    }
    return false;
  }
  // Any clickable shape of another layer under the click (counties excepted)?
  function cwsOtherFeatureAt(ev) {
    const p = state.map.mouseEventToLayerPoint(ev);
    let hit = false;
    state.map.eachLayer((l) => {
      if (hit || !(l instanceof L.Path) || !l.options.interactive || !l._containsPoint) return;
      if (state.geoLayer && state.geoLayer.hasLayer(l)) return;
      if (l instanceof L.Polygon && !l._parts) return;
      try { if (l._containsPoint(p)) hit = true; } catch (e) { /* not drawn in this view */ }
    });
    return hit;
  }
  function cwsMaybeNotice(ev, latlng) {
    const t = ev.target;
    // Only a click on the bare map or a county; anything else under the pointer wins.
    const bare = t.tagName === 'CANVAS' || t.classList.contains('leaflet-container')
      || t.classList.contains('leaflet-tile') || !!t.closest('.leaflet-overlay-pane');
    if (!bare || cwsOtherFeatureAt(ev) || cwsOnStateLand(latlng) === false) { cwsHideNotice(); return; }
    let el = $('cws-notice');
    if (!el) {
      el = document.createElement('div');
      el.id = 'cws-notice';
      el.className = 'cws-notice';
      el.setAttribute('role', 'status');
      el.innerHTML = '<b>No EPA water system boundary covers this spot.</b> '
        + 'That does not mean no water system serves it. Many systems are not drawn on this map.';
      document.body.appendChild(el);               // above the phone county sheet, which covers the map
    }
    // Centre it on the map (desktop) or on the screen (phone, where the map may
    // be covered by the county sheet this same tap opens).
    const r = state.map.getContainer().getBoundingClientRect();
    const phone = window.matchMedia && window.matchMedia('(max-width: 768px)').matches;
    el.style.left = Math.round(phone ? window.innerWidth / 2 : r.left + r.width / 2) + 'px';
    el.style.maxWidth = Math.round(Math.min(420, (phone ? window.innerWidth : r.width) - 28)) + 'px';
    clearTimeout(state.cws._noticeT);
    el.classList.remove('on');
    void el.offsetWidth;                           // restart the fade for a repeat click
    el.classList.add('on');
    state.cws._noticeT = setTimeout(cwsHideNotice, 6000);
  }
  function cwsHideNotice() {
    clearTimeout(state.cws._noticeT);
    const el = $('cws-notice');
    if (el) el.classList.remove('on');
  }

  // The click fell in a gap of one system's shape. Say so; never imply that no
  // utility serves the spot.
  async function cwsOpenGap(a, latlng) {
    cwsClearSelection();
    state.cws._sel = L.polygon(a._ll, {
      renderer: state.cws._canvas, pane: 'cwsarea', interactive: false,
      color: '#ffffff', weight: 2.5, opacity: 0.95, fill: false,
    }).addTo(state.map);
    const head = `<div class="cws-popup cws-gap"><div class="cws-kicker">Gap in EPA's boundary</div><h4>${_rEsc(a.name)}</h4>`
      + `<p>EPA's boundary for <b>${_rEsc(a.name)}</b> surrounds this spot but does not cover it. The shape has a gap here.</p>`;
    const tail = '<p class="cws-gap-note"><b>A gap in EPA\'s drawing does not mean no utility serves this spot.</b> '
      + 'It is a feature of how the shape was made. This map shows the shape exactly as EPA published it and does not fill gaps in.</p>'
      + '<button type="button" class="cws-gap-open">Show this system\'s record</button></div>';
    const popup = L.popup({ maxWidth: 340, className: 'cws-popup-wrap' })
      .setLatLng(latlng).setContent(head + '<p class="muted small">Loading how this boundary was made…</p>' + tail)
      .openOn(state.map);
    state.cws._popup = popup;
    const wire = () => {
      const el = popup.getElement();
      const btn = el && el.querySelector('.cws-gap-open');
      if (btn) btn.addEventListener('click', (e) => { e.preventDefault(); e.stopPropagation(); cwsOpenArea(a, latlng); });
    };
    wire();
    try {
      const d = await cwsDetail(a.pwsid);
      if (state.cws._popup !== popup || !state.map.hasLayer(popup)) return;
      popup.setContent(head + '<div class="cws-h">How this boundary was made</div>' + cwsBoundaryHtml(d.boundary) + tail);
      wire();
    } catch (err) { /* the gap statement above still stands without the method */ }
  }

  // ---- hover: pointer cursor + a light outline on the system under the mouse ----
  // One mousemove listener, at most one hit-test per animation frame, and the
  // outline is redrawn only when the system under the pointer CHANGES. It never
  // touches the county layer or any other layer's styles.
  function cwsClearHover() {
    state.map.getContainer().classList.remove('cws-pointing');
    if (state.cws._hover) { state.cws._hover.remove(); state.cws._hover = null; }
    state.cws._hoverA = null;
  }
  function cwsBindHover() {
    if (state.cws._hoverBound) return;
    state.cws._hoverBound = true;
    if (!(window.matchMedia && window.matchMedia('(hover: hover)').matches)) return;   // touch: no hover
    const c = state.map.getContainer();
    let pending = null, busy = false;
    c.addEventListener('mousemove', (ev) => {
      if (!state.cws.on) return;
      pending = ev;
      if (busy) return;
      busy = true;
      requestAnimationFrame(() => { busy = false; cwsHoverAt(pending); });
    }, { passive: true });
    c.addEventListener('mouseleave', () => { if (state.cws.on) cwsClearHover(); });
    state.map.on('movestart zoomstart', () => { state.cws._moving = true; if (state.cws.on) cwsClearHover(); });
    state.map.on('moveend zoomend', () => { state.cws._moving = false; });
  }
  function cwsHoverAt(ev) {
    if (!state.cws.on || state.cws._moving || !state.cws._canvas) return;
    const t = ev.target;
    if (!t || !t.closest || t.closest('.leaflet-control, .leaflet-popup, .leaflet-marker-icon, .marker-picker')) {
      cwsClearHover();
      return;
    }
    const { hits, gaps } = cwsAt(state.map.mouseEventToLatLng(ev));
    state.map.getContainer().classList.toggle('cws-pointing', !!(hits.length || gaps.length));
    const top = hits[0] || null;                   // a gap gets the cursor, not an outline
    if (top === state.cws._hoverA) return;
    if (state.cws._hover) { state.cws._hover.remove(); state.cws._hover = null; }
    state.cws._hoverA = top;
    if (top) {
      state.cws._hover = L.polygon(top._ll, {
        renderer: state.cws._canvas, pane: 'cwsarea', interactive: false,
        color: '#ffffff', weight: 2, opacity: 0.75, fillColor: '#ffffff', fillOpacity: 0.07,
      }).addTo(state.map);
    }
  }

  function cwsClearSelection() {
    if (state.cws._sel) { state.cws._sel.remove(); state.cws._sel = null; }
  }

  async function cwsOpenArea(a, latlng) {
    cwsClearSelection();
    // Outline the chosen system so it is clear which of several overlapping
    // shapes the popup is about.
    state.cws._sel = L.polygon(a._ll, {
      renderer: state.cws._canvas, pane: 'cwsarea', interactive: false,
      color: '#ffffff', weight: 2.5, opacity: 0.95, fill: false,
    }).addTo(state.map);
    const popup = L.popup({ maxWidth: 340, className: 'cws-popup-wrap' })
      .setLatLng(latlng)
      .setContent(`<div class="cws-popup"><h4>${_rEsc(a.name)}</h4><p class="muted small">Loading the EPA record…</p></div>`)
      .openOn(state.map);
    state.cws._popup = popup;
    try {
      const d = await cwsDetail(a.pwsid);
      if (state.cws._popup === popup && state.map.hasLayer(popup)) popup.setContent(cwsPopupHtml(d));
    } catch (err) {
      popup.setContent(`<div class="cws-popup"><h4>${_rEsc(a.name)}</h4>`
        + '<p class="muted small">Could not load the EPA record for this system.</p></div>');
    }
  }

  // HOW THE BOUNDARY WAS MADE. EPA's own field values are shown verbatim beside
  // the plain-language reading; nothing here is inferred beyond those fields.
  const CWS_MODEL_PLAIN = {
    'Random Forest': ['a random forest model', 'random forest'],
    'Decision Tree': ['a decision tree model', 'decision tree'],
    'Parcel': ['property parcel data', null],
    'OSM': ['OpenStreetMap data', null],
  };
  function cwsBoundaryHtml(b) {
    if (!b) {
      return '<div class="cws-bound loc"><b>Location only: service area unknown.</b> '
        + 'EPA publishes no service area boundary for this system. The marker is the address EPA has on file, '
        + 'not the area the system serves.</div>';
    }
    const has = (v) => v != null && String(v).trim() !== '' && String(v).trim() !== 'None';
    let body;
    if (b.symbology_field === 'Modeled') {
      const m = CWS_MODEL_PLAIN[b.model_method];
      const how = m ? (m[1] ? glossSpan(m[0], m[1]) : esc(m[0]))
        : (has(b.model_method) ? `the method EPA labels “${esc(b.model_method)}”` : 'a method EPA does not name');
      body = `<b>This boundary is an estimate.</b> EPA drew it using ${how}. It is EPA's estimate of where this `
        + "utility's customers are, <b>not a boundary the utility drew</b>.";
    } else {
      const how = has(b.modification_method)
        ? `EPA's description of how: “${esc(b.modification_method.trim())}”.`
        : 'EPA does not say how it was derived.';
      const lsl = /lead service line/i.test(`${b.modification_method || ''} ${b.feature_type || ''}`)
        ? ` That traces where the utility's ${glossSpan('lead service line inventory')} says pipes run. It is not the same as a service area either.` : '';
      body = '<b>This boundary comes from utility or local government records</b>, not from an EPA model. '
        + how + lsl;
    }
    const tags = [`EPA's label: ${esc(b.symbology_field || 'none')}`];
    if (has(b.model_method)) tags.push(esc(b.model_method));
    if (has(b.feature_type)) tags.push(`built from: ${esc(b.feature_type.trim())}`);
    if (has(b.original_data_provider)) tags.push(`provider: ${esc(b.original_data_provider.trim())}`);
    const src = has(b.data_source) && /^https?:\/\//i.test(b.data_source.trim())
      ? ` · <a href="${esc(b.data_source.trim())}" target="_blank" rel="noopener">source EPA used</a>` : '';
    return `<div class="cws-bound ${b.symbology_field === 'Modeled' ? 'est' : 'rec'}">${body}`
      + `<span class="cws-sub">${tags.join(' · ')}${src}</span>`
      + `<span class="cws-sub">Shape simplified to about ${Math.round(b.simplify_tolerance_m || 11)} m for this map.</span></div>`;
  }

  // "2026-01-01" -> "Jan 2026"
  function _cwsMonth(d) {
    if (!d || d.length < 7) return '';
    const mo = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][+d.slice(5, 7) - 1];
    return `${mo || ''} ${d.slice(0, 4)}`.trim();
  }
  // EPA's own description for a code. Where EPA publishes none, the raw code and
  // a plain statement of that — never a description of our own.
  function _cwsCoded(c, noun) {
    if (!c) return `<span class="cws-nodesc">no ${noun} recorded</span>`;
    return c.described
      ? esc(c.described)
      : `${noun} code ${esc(c.code)} <span class="cws-nodesc">(EPA publishes no description for this code)</span>`;
  }
  // One-line name for a kind of violation: "Arsenic above the legal limit", or
  // the first sentence of the explanation for a failed treatment step.
  function _cwsShort(g) {
    const p = g.plain;
    return p.headline || p.short || '';
  }
  // Measured level and limit, only as far as EPA's record carries them.
  function _cwsLevel(lv) {
    if (!lv || !lv.highest) {
      return "EPA's record gives no measured level for " + (lv && lv.n === 1 ? 'this violation' : 'these violations') + '.';
    }
    const part = lv.n_with_level < lv.n ? ` EPA recorded a level for ${lv.n_with_level} of the ${lv.n}.` : '';
    return `${lv.n_with_level > 1 ? 'Highest level' : 'Level'} EPA recorded: <b>${esc(lv.highest)}</b>.`
      + (lv.limit ? ` The limit is <b>${esc(lv.limit)}</b>.` : " EPA's record does not give the limit it was compared with.") + part;
  }
  // Glossary links for terms inside an explanation (first use of each), through
  // the same gating as everywhere else: an undefined term stays plain text.
  const CWS_GLOSS_TERMS = [
    ['coliform bacteria', 'coliform bacteria'], ['Coliform bacteria', 'coliform bacteria'],
    ['E. coli', 'E. coli'], ['turbidity', 'turbidity'], ['Cryptosporidium', 'Cryptosporidium'],
    ['disinfection byproducts', 'disinfection byproducts'], ['byproducts', 'disinfection byproducts'],
    ['inventory of service line materials', 'lead service line inventory'],
    ['Consumer Confidence Report', 'Consumer Confidence Report'],
    ['treatment technique', 'treatment technique'], ['legal limit', 'MCL'],
  ];
  function _cwsGloss(text) {
    let out = esc(text);
    const used = new Set();
    for (const [label, term] of CWS_GLOSS_TERMS) {
      if (used.has(term) || !glossDefined(term)) continue;
      const at = out.indexOf(esc(label));
      if (at < 0 || out.lastIndexOf('<span', at) > out.lastIndexOf('</span>', at)) continue;
      out = out.slice(0, at) + glossSpan(label, term) + out.slice(at + esc(label).length);
      used.add(term);
    }
    return out;
  }
  function _cwsTitle(s) {
    return String(s || '').toLowerCase().replace(/(^|[\s\-/(])([a-z])/g, (m, a, b) => a + b.toUpperCase());
  }

  function cwsPopupHtml(d) {
    const v = d.violations;
    const n = (x) => (x == null ? '—' : Number(x).toLocaleString());
    const pl = (k, one, many) => `${k.toLocaleString()} ${k === 1 ? one : many}`;

    // 1. name and the place it serves
    const cities = (d.cities_served || []).map(_cwsTitle);
    const cityTxt = cities.length > 5 ? `${cities.slice(0, 5).join(', ')} and ${cities.length - 5} more` : cities.join(', ');
    const counties = (d.counties_served || []).map((c) => `${_cwsTitle(c)} County`).join(', ');
    let served = [cityTxt, counties].filter(Boolean).join(' · ');
    if (!served) served = d.is_tribal ? 'Tribal water system, regulated directly by EPA' : 'EPA lists no place served';

    // 3. source in plain words
    const src = d.source || {};
    const srcTxt = src.plain
      ? `${esc(src.plain)}${src.epa_label ? ` <span class="cws-sub">EPA's label: ${esc(src.epa_label)}</span>` : ''}`
      : '<span class="cws-nodesc">EPA lists no water source for this system.</span>';

    // 4. violations — health-based first, paperwork clearly apart
    const group = (g) => {
      const when = g.first && g.last && g.first !== g.last
        ? `${_cwsMonth(g.first)} to ${_cwsMonth(g.last)}` : _cwsMonth(g.last || g.first);
      const state_ = g.unresolved
        ? `<span class="cws-st-open">${g.unresolved} not yet resolved</span> (EPA status: ${esc(g.unresolved_status.join(', '))})`
        : 'resolved';
      const cat = g.category
        ? (g.category.code === 'MCL' ? glossSpan(g.category.described || 'MCL', 'MCL')
          : g.category.code === 'TT' ? glossSpan(g.category.described || 'TT', 'treatment technique')
          : esc(g.category.described || g.category.code)) : '';
      const counts = `<span class="cws-sub">${pl(g.n, 'violation', 'violations')}${when ? ` · ${when}` : ''} · ${state_}</span>`;
      const p = g.plain;
      if (!p) {
        // No sourced explanation for these codes: EPA's own labels, nothing added.
        return `<li><b>${_cwsCoded(g.contaminant, 'contaminant')}</b>: ${_cwsCoded(g.violation, 'violation')}`
          + '<span class="cws-sub cws-nodesc">No plain-language explanation from EPA is on file here for this code.</span>'
          + counts + `<span class="cws-sub">${cat}${g.rule ? ` · EPA rule: ${esc(g.rule)}` : ''}</span></li>`;
      }
      // Plain words first; EPA's label and code once, small, underneath.
      const label = [g.violation && (g.violation.described || `code ${g.violation.code}`),
        g.is_limit && g.contaminant ? g.contaminant.described : null].filter(Boolean).map(esc).join(' · ');
      const src = (p.sources || []).filter((x) => /^https:\/\//.test(x.url))
        .map((x) => `<a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.label)}</a>`).join('; ');
      return `<li><b>${esc(_cwsShort(g))}</b>`
        + `<span class="cws-plain">${_cwsGloss(p.text)}</span>`
        + (g.is_limit ? `<span class="cws-level">${_cwsLevel(g.level)}</span>` : '')
        + counts
        + `<span class="cws-sub">${cat}${p.rule ? ` under ${esc(p.rule)}` : ''} · EPA's label: ${label}`
        + `${g.violation ? ` (code ${esc(g.violation.code)})` : ''}</span>`
        + (src ? `<span class="cws-sub">Explanation from ${src}</span>` : '') + '</li>';
    };
    const groups = v.health_groups || [];
    const openGroups = groups.filter((g) => g.unresolved);
    const shown = groups.slice(0, 6);
    let vio = '';
    if (v.health_unresolved) {
      vio += `<div class="cws-open"><b>⚠ ${pl(v.health_unresolved, 'health-based violation is', 'health-based violations are')} not yet resolved</b>`
        + `<br>${openGroups.map((g) => `${g.plain ? esc(_cwsShort(g)) : _cwsCoded(g.contaminant, 'contaminant')}, since ${_cwsMonth(g.first)}`).join('<br>')}</div>`;
    }
    const hbTerm = glossSpan(v.health === 1 ? 'health-based violation' : 'health-based violations', 'health-based violation');
    vio += `<div class="cws-hb"><b>${v.health.toLocaleString()}</b> ${hbTerm} on record`
      + (v.health ? ` <span class="cws-sub">${v.health_unresolved} not yet resolved, ${v.health - v.health_unresolved} resolved</span>` : '') + '</div>';
    if (shown.length) {
      vio += `<ul>${shown.map(group).join('')}</ul>`;
      if (groups.length > shown.length) vio += `<div class="cws-sub">and ${groups.length - shown.length} more kinds</div>`;
    }
    if (v.other) {
      const top = (v.other_top || []).map((t) => (t.plain
        ? `${esc(t.plain.text.replace(/\.$/, ''))} (${t.n})` : `${_cwsCoded(t.violation, 'violation')} (${t.n})`)).join('; ');
      vio += `<div class="cws-paper"><b>${v.other.toLocaleString()}</b> other ${v.other === 1 ? 'violation is' : 'violations are'} `
        + `${glossSpan('paperwork', 'monitoring and reporting violation')}, not contamination: a missed test, a late report or a missing notice. `
        + 'A missed test does mean the water went unchecked for that period.'
        + (top ? `<span class="cws-sub">Most common: ${top}</span>` : '') + '</div>';
    } else if (v.health) {
      vio += '<div class="cws-paper">No monitoring or reporting (paperwork) violations on record.</div>';
    }
    if (!v.total) {
      vio += '<div class="cws-paper">No violations of any kind on record. That is not the same as no contamination: '
        + 'it means nothing crossed a legal threshold, or nobody tested.</div>';
    }

    const c = state.cws.coverage;
    const cov = c ? `${(c.no_boundary + c.areas_excluded).toLocaleString()} community water systems are not drawn on this map, `
      + 'so a place outside every shape may still have a water system. ' : '';
    return `<div class="cws-popup">
      <div class="cws-tag">${glossSpan('Community water system', 'community water system')}${d.owner ? ` · ${esc(d.owner)}` : ''}${d.wholesaler ? ' · sells water to other systems' : ''}</div>
      <h4>${esc(d.name)}</h4>
      <div class="cws-served">Serves: ${esc(served)}</div>
      <div class="cws-nums"><div><b>${n(d.population)}</b><span>people served</span></div>
        <div><b>${n(d.connections)}</b><span>service connections</span></div></div>
      <div class="cws-src"><span class="k">Where the water comes from:</span> ${srcTxt}</div>
      <div class="cws-h">How this boundary was made</div>
      ${cwsBoundaryHtml(d.boundary)}
      <div class="cws-h">Drinking-water violations${v.first ? ` <span class="cws-sub">EPA records for this system, ${v.first.slice(0, 4)} to ${v.last.slice(0, 4)}</span>` : ''}</div>
      ${vio}
      <div class="cws-id"><span class="k">EPA's ID for this system (${glossSpan('PWSID')}):</span> <code>${esc(d.pwsid)}</code></div>
      <div class="cws-foot">${cov}EPA's violation record runs 4 to 5 months behind. Sources: EPA ${glossSpan('SDWIS')} (system and violations), EPA service area boundaries (shape).</div>
    </div>`;
  }

  function renderCountyContamination(c) {
    const el = $('county-contam-list');
    const count = $('county-contam-count');
    if (!el) return;
    if (!c || !c.total) {
      count.textContent = '· none recorded';
      el.innerHTML = '<p class="muted small">No mapped contamination sites in this county.</p>';
      return;
    }
    count.textContent = `· ${c.total} site${c.total > 1 ? 's' : ''}${c.npl ? `, ${c.npl} Superfund` : ''}`;
    el.innerHTML = c.sites.map((s) => {
      const g = CONTAM_GLYPH[s.category] || '⚠';
      const hrs = s.hrs_score != null ? ` · HRS ${s.hrs_score.toFixed(1)}` : '';
      return `<div class="contam-li ${s.status_class}">
        <span class="g">${g}</span>
        <span class="n">${s.site_name}${s.company ? `<span class="muted small"> — ${s.company}</span>` : ''}</span>
        <span class="s">${s.status_class}${hrs}</span></div>`;
    }).join('');
  }

  // ---------- EPA Toxics Release Inventory (TRI) overlay ----------
  // Choropleth: a distinct teal→indigo scale (unused by any other layer).
  const TRI_PALETTE = ['#dff2f0', '#b9e2dd', '#8fcfc9', '#65bbb4', '#42a29d',
                       '#2f8783', '#236c6c', '#1a5358', '#143c47', '#0e2833'];
  // Trend pathway band colors.
  const TRI_PATH_COLORS = {
    air: '#e8873c', water: '#58a6ff', land: '#a3874f', underground: '#bc8cff',
  };
  // Facility-marker fill by release volume: amber (low) → deep red (high) so the
  // worst emitters stand out (per spec: bigger/redder = more pounds released).
  const TRI_MARKER_RAMP = ['#f0d06b', '#f0b429', '#e8873c', '#d96b35', '#bf3b2c', '#8b1f1f'];

  function triHasData() {
    return ((state.meta && state.meta.data_sources) || [])
      .some((s) => s.source_id === 'epa_tri' && (s.rows_loaded || 0) > 0);
  }

  function triPane() {
    if (!state.map.getPane('tri')) {
      state.map.createPane('tri').style.zIndex = 640;   // above choropleth
    }
    return 'tri';
  }

  function triMarkerColor(total, max) {
    const f = max > 0 ? Math.sqrt(Math.max(0, total) / max) : 0;
    return TRI_MARKER_RAMP[Math.min(TRI_MARKER_RAMP.length - 1,
      Math.floor(f * TRI_MARKER_RAMP.length))];
  }
  function triMarkerSize(total, max) {
    const f = max > 0 ? Math.sqrt(Math.max(0, total) / max) : 0;
    return Math.round(16 + f * 26);   // 16..42 px
  }

  function newTriClusterLayer() {
    if (typeof L.markerClusterGroup === 'function') {
      return L.markerClusterGroup({
        clusterPane: 'tri', maxClusterRadius: 48, chunkedLoading: true,
        showCoverageOnHover: false, spiderfyOnMaxZoom: true,
        // No off-screen culling: TRI popups are tall, so opening one autoPans the
        // map; culling could drop the open popup's source marker mid-pan and shut
        // the popup instantly (reported mobile bug). See coalash / landfill.
        removeOutsideVisibleBounds: false,
      });
    }
    return L.layerGroup();
  }

  async function loadTriSites() {
    if (state.tri.loaded) return;
    const d = await api('/api/tri/sites');
    state.tri.facilities = d.facilities || [];
    state.tri.latestYear = d.latest_year;
    state.tri.maxTotal = (d.stats && d.stats.max_total) || 1;
    state.tri.loaded = true;
  }

  // Tiny inline SVG sparkline of a facility's per-year total releases.
  function triSpark(spark) {
    if (!spark || spark.length < 2) return '';
    const vals = spark.map((p) => p.total);
    const max = Math.max(1, ...vals);
    const w = 130, h = 26, n = vals.length;
    const pts = vals.map((v, i) =>
      `${(i / (n - 1) * (w - 2) + 1).toFixed(1)},${(h - 2 - (v / max) * (h - 4)).toFixed(1)}`).join(' ');
    return `<div class="tri-spark-wrap"><svg class="tri-spark" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">
      <polyline points="${pts}" fill="none" stroke="#e8873c" stroke-width="1.5"/></svg>
      <span class="muted small">${spark[0].year}–${spark[spark.length - 1].year}</span></div>`;
  }

  function triTrendBadge(trend) {
    if (trend === 'up') return '<span class="tri-trend up">▲ rising</span>';
    if (trend === 'down') return '<span class="tri-trend down">▼ falling</span>';
    return '<span class="tri-trend flat">■ ~flat</span>';
  }

  function triFacilityPopupHtml(f) {
    const path = (label, v) => v > 0
      ? `<div class="row"><span class="k">${label}</span> <b>${fmtLbs(v)}</b></div>` : '';
    const chem = (f.top_chemicals || []).slice(0, 5).map((c) =>
      `<div class="tri-chem"><span class="cn">${chemLink(c.chemical, { fips: f.county_fips })}`
      + `${c.pfas ? ' <span class="tri-flag pfas" data-gloss="PFAS">PFAS</span>' : ''}`
      + `${c.carcinogen ? ' <span class="tri-flag carc">carc.</span>' : ''}</span>`
      + `<span class="cv">${fmtLbs(c.lbs)}</span></div>`).join('');
    const parent = (f.parent_company && f.parent_company !== 'NA') ? f.parent_company : '';
    const addr = [f.street_address, f.city].filter(Boolean).join(', ');
    const loc = addr ? `${addr}${f.county ? ', ' + f.county + ' Co.' : ''}` : (f.county ? `${f.county} Co.` : '');
    return `<div class="tri-popup">
      ${parent ? `<div class="tri-parent">${parent}</div>` : ''}
      <h4>${f.name}</h4>
      <div class="tri-meta">${f.industry_sector || 'Industry n/a'}${f.naics_code ? ` · NAICS ${f.naics_code}` : ''}</div>
      ${loc ? `<div class="tri-meta">${loc}</div>` : ''}
      ${f.company_summary ? `<div class="tri-summary">${f.company_summary}</div>` : ''}
      <div class="tri-total">${fmtLbs(f.total_lbs)} <span class="muted">released · ${f.year}</span> ${triTrendBadge(f.trend)}</div>
      <div class="tri-paths">${path('Air:', f.air_lbs)}${path('Water:', f.water_lbs)}${path('Land:', f.land_lbs)}${path('Underground:', f.underground_lbs)}</div>
      ${chem ? `<div class="tri-chem-head">Top chemicals released</div>${chem}` : ''}
      ${triSpark(f.spark)}
      ${echoSection(f.echo)}
      <div class="tri-note">Facility data: EPA Toxics Release Inventory (self-reported, EPCRA). Pounds per year.</div>
    </div>`;
  }

  function renderTriMarkers() {
    if (state.tri.markers) { state.tri.markers.remove(); state.tri.markers = null; }
    if (!state.tri.showSites) { updateTriStats(); return; }
    const pane = triPane();
    const grp = newTriClusterLayer();
    const byId = new Map();          // facility_id -> marker, for click-to-locate
    const max = state.tri.maxTotal || 1;
    let shown = 0;
    for (const f of state.tri.facilities) {
      if (f.lat == null || f.lng == null) continue;
      const size = triMarkerSize(f.total_lbs, max);
      const color = triMarkerColor(f.total_lbs, max);
      const m = L.marker([f.lat, f.lng], {
        pane,
        icon: L.divIcon({
          className: 'tri-divicon',
          html: `<div class="tri-marker" style="width:${size}px;height:${size}px;background:${color}"><span>🏭</span></div>`,
          iconSize: [size, size], iconAnchor: [size / 2, size / 2],
        }),
      });
      m.bindPopup(triFacilityPopupHtml(f), { maxWidth: 340, className: 'tri-popup-wrap' });
      m._pickName = f.name;
      grp.addLayer(m);
      byId.set(f.facility_id, m);
      shown++;
    }
    grp.addTo(state.map);
    state.tri.markers = grp;
    state.tri.markerById = byId;
    updateTriStats(shown);
  }

  async function refreshTriSites() {
    if (state.tri.showSites) await loadTriSites();
    renderTriMarkers();
    renderMarkerKeys();
  }

  function updateTriStats(shown) {
    const el = $('tri-stats');
    if (!el) return;
    if (!state.tri.showSites || !state.tri.loaded) {
      el.textContent = triHasData()
        ? 'Enable "TRI industrial facilities" (Overlays) or choose "TRI toxic releases".'
        : 'No TRI data loaded — run refresh_data.py --source tri.';
      return;
    }
    const n = shown != null ? shown : state.tri.facilities.length;
    el.textContent = `${n.toLocaleString()} facilities · ${state.tri.latestYear} · bigger/redder = more released`;
  }

  // Per-county TRI totals for the choropleth (cached per pathway metric).
  async function loadTriDensity(metric) {
    if (state.tri._densityMetric === metric && state.tri.densityByFips.size) return;
    const d = await api('/api/tri/density', { metric });
    state.tri.densityByFips.clear();
    for (const c of d.counties) state.tri.densityByFips.set(c.fips, c);
    state.tri._densityMetric = metric;
    state.tri._densityMax = (d.stats && d.stats.max) || 1;
    state.tri.latestYear = d.year;
  }

  function showCountyTriTrend(on) {
    const m = $('tri-trend-modes-cty'), b = $('county-tri-trend-box');
    if (m) m.classList.toggle('hidden', !on);
    if (b) b.classList.toggle('hidden', !on);
  }

  // County-panel TRI section: pathway breakdown + top facilities + top chemicals.
  async function renderCountyTri(fips) {
    const el = $('county-tri-detail');
    const count = $('county-tri-count');
    if (!el) return;
    if (!triHasData()) {
      if (count) count.textContent = '';
      el.innerHTML = '<p class="muted small">No TRI data loaded.</p>';
      showCountyTriTrend(false);
      return;
    }
    let d;
    try { d = await api('/api/tri/county', { fips }); }
    catch (e) { el.innerHTML = '<p class="muted small">TRI data unavailable.</p>'; return; }
    if (!d.total_lbs) {
      if (count) count.textContent = '· none reported';
      el.innerHTML = '<p class="muted small">No TRI facilities reported releases in this county.</p>';
      showCountyTriTrend(false);
      return;
    }
    if (count) count.textContent =
      `· ${fmtLbs(d.total_lbs)} · ${d.facilities} facilit${d.facilities === 1 ? 'y' : 'ies'} · ${d.year}`;
    const pathRow = (p) => p.lbs > 0
      ? `<div class="tri-pathrow"><span class="k">${p.label}</span><span class="v">${fmtLbs(p.lbs)}</span></div>` : '';
    const facRow = (f) =>
      `<div class="tri-firow tri-clickable tri-fac" data-fid="${f.facility_id}" role="button" tabindex="0" title="Show this facility on the map">`
      + `<span class="n">${f.name}${f.industry ? `<span class="muted small"> — ${f.industry}</span>` : ''}</span>`
      + `<span class="v">${fmtLbs(f.lbs)} <span class="tri-chev">›</span></span></div>`;
    const chemRow = (c) =>
      `<div class="tri-firow tri-clickable tri-chem-item" data-chem="${encodeURIComponent(c.key || c.chemical)}" role="button" tabindex="0" title="What is this chemical?">`
      + `<span class="n">${c.chemical}${c.pfas ? ' <span class="tri-flag pfas" data-gloss="PFAS">PFAS</span>' : ''}${c.carcinogen ? ' <span class="tri-flag carc">carc.</span>' : ''}</span>`
      + `<span class="v">${fmtLbs(c.lbs)} <span class="tri-chev">›</span></span></div>`;
    el.innerHTML =
      `<div class="tri-paths-block">${d.pathways.map(pathRow).join('')}</div>`
      + `<div class="tri-sub">Top facilities <span class="tri-hint">click to locate</span></div>${d.top_facilities.map(facRow).join('')}`
      + `<div class="tri-sub">Top chemicals <span class="tri-hint">click for detail</span></div>${d.top_chemicals.map(chemRow).join('')}`
      + `<div class="tri-note">Self-reported to EPA (TRI). Pounds released in ${d.year}.</div>`;
    el.dataset.fips = fips;
    if (!el._triWired) {
      el._triWired = true;
      const act = (target) => {
        const fac = target.closest('.tri-fac');
        if (fac) { focusTriFacility(fac.dataset.fid); return; }
        const ch = target.closest('.tri-chem-item');
        if (ch) { openChemInfo(decodeURIComponent(ch.dataset.chem), { fips: el.dataset.fips }); }
      };
      el.addEventListener('click', (e) => act(e.target));
      el.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); act(e.target); }
      });
    }
    showCountyTriTrend(true);
    if (!state.tri.trendCty) {
      state.tri.trendCty = createTrendPanel({
        canvasId: 'chart-tri-trend-cty', modesId: 'tri-trend-modes-cty',
        scopeId: null, chartKey: 'triTrendCty',
        endpoint: '/api/tri/trend', catColors: TRI_PATH_COLORS,
        totalLabel: 'Total on-site releases', totalColor: '#d9772f',
        paramsFor: (f) => ({ fips: f || '' }),
      });
    }
    state.tri.trendCty.load(fips);
  }

  // Locate a TRI facility on the map: turn the markers layer on if needed, zoom
  // until its marker un-clusters, and open its detail popup. The county panel
  // stays open the whole time.
  async function focusTriFacility(fid) {
    if (!fid) return;
    if (!state.tri.showSites) {
      state.tri.showSites = true;
      const cb = $('tri-sites'); if (cb) cb.checked = true;
      _refreshSectionBadges();
      await refreshTriSites();
    } else if (!state.tri.loaded) {
      await refreshTriSites();
    }
    if (state.map) state.map.invalidateSize();
    const m = state.tri.markerById && state.tri.markerById.get(fid);
    if (!m) {
      const f = (state.tri.facilities || []).find((x) => x.facility_id === fid);
      if (f && f.lat != null && f.lng != null) state.map.setView([f.lat, f.lng], 11);
      return;
    }
    const open = () => m.openPopup();
    if (state.tri.markers && typeof state.tri.markers.zoomToShowLayer === 'function') {
      state.tri.markers.zoomToShowLayer(m, open);   // markercluster: un-cluster then open
    } else {
      state.map.setView(m.getLatLng(), Math.max(state.map.getZoom() || 8, 10));
      open();
    }
  }

  // ---------- reusable chemical-info popup ----------
  // A clickable chemical/compound name anywhere in the app. Encodes the raw name
  // (chem names can contain commas, e.g. "2,4-D"); the delegated handler decodes.
  function chemLink(name, opts) {
    opts = opts || {};
    if (!name) return '';
    const fips = opts.fips ? ` data-chem-fips="${opts.fips}"` : '';
    const site = opts.site ? ` data-chem-site="${encodeURIComponent(opts.site)}"` : '';
    const label = opts.label != null ? opts.label : name;
    return `<span class="chem-link" role="button" tabindex="0" data-chem="${encodeURIComponent(name)}"${fips}${site}`
      + ` title="What is ${name}? — tap for details">${label}</span>`;
  }

  // Open the shared chemical-info modal for any chemical/compound. Merges the
  // curated hazard profile with reported pesticide use and TRI releases; passing
  // a fips adds that county's TRI breakdown. Reused everywhere a name is shown.
  async function openChemInfo(name, opts) {
    opts = opts || {};
    const modal = $('tri-info-modal');
    const body = $('tri-info-body');
    if (!modal || !body) return;
    body.innerHTML = '<p class="muted">Loading…</p>';
    show(modal);
    let d;
    try { d = await api('/api/chemical', { name, fips: opts.fips || '', site: opts.site || '' }); }
    catch (e) { body.innerHTML = '<p class="muted">Could not load chemical info.</p>'; return; }
    if (!d || !d.found) { body.innerHTML = `<p class="muted">No information available for ${name}.</p>`; return; }
    body.innerHTML = chemInfoHtml(d);
  }

  function chemInfoHtml(d) {
    const p = d.profile || {};
    const flags =
      (d.carcinogen ? '<span class="tri-flag carc">carcinogen</span> ' : '')
      + (d.pfas ? '<span class="tri-flag pfas" data-gloss="PFAS">PFAS</span>' : '');
    const line = (label, val) => val
      ? `<div class="tci-row"><span class="tci-k">${label}</span><span class="tci-v">${val}</span></div>` : '';

    // Reported agricultural pesticide use, when this compound is one.
    let pestBlock = '';
    if (d.is_pesticide && d.pesticide) {
      const pe = d.pesticide;
      const cat = pe.category ? pe.category.replace(/_/g, ' ') : null;
      // When opened from a county context, lead with that county's applied
      // amount and keep the statewide figure beside it for scale.
      const pStats = [];
      if (pe.county != null && pe.county_lbs != null) {
        pStats.push(`<div><strong>${fmtLbs(pe.county_lbs)}</strong><span>applied in ${pe.county} Co. (${pe.latest_year})</span></div>`);
      }
      if (pe.statewide_lbs != null) {
        pStats.push(`<div><strong>${fmtLbs(pe.statewide_lbs)}</strong><span>applied statewide (${pe.latest_year})</span></div>`);
      }
      pestBlock =
        '<div class="tci-sub2">Agricultural pesticide use</div>'
        + (cat ? `<div class="tci-row"><span class="tci-k">Pesticide type</span><span class="tci-v">${cat}</span></div>` : '')
        + (pe.toxicity_class ? `<div class="tci-row"><span class="tci-k">Toxicity class</span><span class="tci-v">${pe.toxicity_class}</span></div>` : '')
        + (pStats.length ? `<div class="tci-stats">${pStats.join('')}</div>` : '');
    }

    // Reported industrial TRI releases, when this chemical is one.
    let triBlock = '';
    if (d.is_tri && d.tri) {
      const t = d.tri;
      const paths = (t.pathways || []).filter((x) => x.lbs > 0)
        .map((x) => `${x.label} ${fmtLbs(x.lbs)}`).join(' · ');
      const facs = (t.facilities || []).map((f) =>
        `<div class="tci-firow"><span class="n">${f.name}</span><span class="v">${fmtLbs(f.lbs)}</span></div>`).join('');
      triBlock =
        '<div class="tci-sub2">Industrial releases (TRI)</div>'
        + '<div class="tci-stats">'
        + (t.county != null ? `<div><strong>${fmtLbs(t.county_lbs)}</strong><span>released in ${t.county} Co. (${t.year})</span></div>` : '')
        + `<div><strong>${fmtLbs(t.statewide_lbs)}</strong><span>released statewide (${t.year})</span></div>`
        + '</div>'
        + (paths ? line('Released via', paths) : '')
        + (facs ? `<div class="tci-sub2">Facilities releasing it${t.county ? ' in ' + t.county + ' County' : ''}</div><div class="tci-facs">${facs}</div>` : '');
    }

    // Water monitoring detections at the specific site the popup was opened from.
    let waterBlock = '';
    if (d.water && d.water.samples) {
      const w = d.water;
      const where = w.site_name ? `at ${w.site_name}` : 'at this site';
      const county = w.county ? ` (${w.county} Co.)` : '';
      // Show the applicable limits, each clearly named — the human MCL and the
      // ecological aquatic-life benchmark are different standards.
      const limBits = [];
      if (w.mcl != null) limBits.push(`<span data-gloss="MCL">MCL ${w.mcl}</span>`);
      if (w.benchmark != null) limBits.push(`<span data-gloss="aquatic-life benchmark">aquatic-life ${w.benchmark}</span>`);
      const maxLine = (w.detections && w.max_value != null)
        ? `<div class="tci-row"><span class="tci-k">Highest detection</span><span class="tci-v">${w.max_value} ${w.unit || ''}${limBits.length ? ` · limits ${limBits.join(' / ')} <span class="gloss-term" data-gloss="µg/L" tabindex="0">µg/L</span>` : ''}</span></div>`
        : '';
      const mclWarn = w.mcl_exceedances
        ? `<div class="tci-carc">⚠ Exceeded the human <b>drinking-water limit (MCL)</b> in ${w.mcl_exceedances} sample${w.mcl_exceedances === 1 ? '' : 's'}</div>` : '';
      const benchWarn = w.benchmark_exceedances
        ? `<div class="tci-bench-warn">⚠ Exceeded the <b data-gloss="aquatic-life benchmark">aquatic-life benchmark</b> in ${w.benchmark_exceedances} sample${w.benchmark_exceedances === 1 ? '' : 's'} — potential ecological harm, not a drinking-water violation</div>` : '';
      const benchNote = w.benchmark_exceedances
        ? `<p class="muted small tci-bench-note">Aquatic-life benchmarks measure risk to fish, insects, and aquatic organisms. They are different from — and often much lower than — human drinking-water limits (MCLs). Exceeding one does not mean drinking water is unsafe, but indicates potential ecological harm. Source: ${w.benchmark_source || 'USGS/EPA aquatic-life benchmark'}.</p>` : '';
      waterBlock =
        '<div class="tci-sub2">Water monitoring</div>'
        + `<div class="tci-row"><span class="tci-k">${w.detections} of ${w.samples} samples</span>`
        + `<span class="tci-v">detected ${where}${county}</span></div>`
        + mclWarn + benchWarn + maxLine + benchNote;
    }

    // Real PubChem enrichment (cached): description, formula/weight, synonyms, CID.
    const pc = d.pubchem || null;
    const subtitle = flags || (d.is_pesticide ? 'agricultural pesticide' : '');
    const syn = (pc && pc.synonyms && pc.synonyms.length)
      ? `<div class="tci-syn"><span class="tci-k">Also known as</span> ${pc.synonyms.slice(0, 4).join(', ')}</div>` : '';
    const chips = [];
    if (pc && pc.molecular_formula) chips.push(`<span class="tci-chip">${pc.molecular_formula}</span>`);
    if (pc && pc.molecular_weight) chips.push(`<span class="tci-chip">${(Math.round(pc.molecular_weight * 100) / 100)} g/mol</span>`);
    if (d.cas) chips.push(`<span class="tci-chip"><span class="gloss-term" data-gloss="CAS" tabindex="0">CAS</span> ${esc(d.cas)}</span>`);
    const chipRow = chips.length ? `<div class="tci-chips">${chips.join('')}</div>` : '';
    // Prefer PubChem's real plain-language description; fall back to the curated
    // hazard blurb if PubChem had none.
    const descText = (pc && pc.description) ? pc.description : (p.what || '');
    const pubLink = (pc && pc.cid && pc.url)
      ? `<a href="${pc.url}" target="_blank" rel="noopener">Full profile on PubChem — <span class="gloss-term" data-gloss="PubChem CID" tabindex="0">CID</span> ${pc.cid} ↗</a>` : '';

    // PFAS drinking-water limits (2024 EPA rule + Michigan). Labelled honestly as
    // a DRINKING-WATER standard — a surface-water detection is shown for context,
    // not as a violation of a drinking-water limit (different medium).
    let regBlock = '';
    const reg = d.regulatory;
    if (reg) {
      const bits = [];
      if (reg.epa_mcl_ppt != null) {
        bits.push(`U.S. EPA drinking-water limit (MCL): <b>${reg.epa_mcl_ppt} ppt</b> (2024)`
          + (reg.hazard_index ? ', and part of EPA’s <span class="gloss-term" data-gloss="PFAS Hazard Index" tabindex="0">Hazard Index</span> for mixtures' : ''));
      } else if (reg.hazard_index) {
        bits.push('No individual EPA drinking-water limit; included in EPA’s 2024 <b><span class="gloss-term" data-gloss="PFAS Hazard Index" tabindex="0">Hazard Index</span></b> for PFAS mixtures');
      } else {
        bits.push('No individual U.S. EPA drinking-water limit under the 2024 PFAS rule');
      }
      if (reg.mi_mcl_ppt != null) {
        bits.push(`Michigan limit: <b>${Number(reg.mi_mcl_ppt).toLocaleString()} ppt</b>`);
      }
      regBlock =
        '<div class="tci-sub2">Drinking-water limits</div>'
        + `<div class="tci-reg">${bits.join(' · ')}</div>`
        + '<div class="tci-reg-note">These are <b>drinking-water</b> standards (ppt = parts per trillion). '
        + 'A surface-water detection is shown for context — it is not a drinking-water violation.</div>';
    }
    const srcBits = ['Hazard classes: EPA / IARC', 'Pesticide use: USGS', 'Industrial releases: EPA TRI'];
    if (d.water) srcBits.push('Water monitoring: Water Quality Portal (USGS/EPA)');
    if (pc) srcBits.unshift('Description &amp; properties: PubChem (NCBI)'
      + (pc.description_source ? ` via ${pc.description_source}` : ''));
    const noInfo = !descText && !p.uses && !p.health && !p.carcinogen && !(pc && pc.molecular_formula);
    return `
      <div class="tci-head">
        <h3>${d.name}</h3>
        ${subtitle ? `<div class="tci-sub">${subtitle}</div>` : ''}
      </div>
      ${chipRow}
      ${syn}
      ${descText ? `<p class="tci-what">${descText}</p>` : ''}
      ${regBlock}
      ${line('Used for', p.uses)}
      ${line('Health', p.health)}
      ${p.carcinogen ? `<div class="tci-carc">⚠ ${p.carcinogen}</div>` : ''}
      ${line('Typical pathways', p.pathways)}
      ${pestBlock}
      ${triBlock}
      ${waterBlock}
      ${pubLink ? `<div class="tci-pubchem">${pubLink}</div>` : ''}
      ${noInfo ? '<p class="muted small tci-nolookup">We couldn\'t find a public description for this chemical — the figures above are from the data we actually have (EPA / IARC / USGS). See PubChem for more.</p>' : ''}
      <div class="tri-note">${srcBits.join(' · ')}.</div>
    `;
  }

  // ========================================================================
  // Cross-layer chemical search — "Trace a chemical" (see /api/chemical-*)
  // ========================================================================
  // One chemical, everywhere it appears across the four joinable layers. Layers
  // are matched by PubChem CID (never by name); AirToxScreen is excluded (no CAS,
  // non-single-substance entries). Each layer keeps its OWN unit — the four are
  // shown side by side and are NEVER summed, averaged, or ranked against each
  // other (they measure four different things).
  const _XCHEM_META = {
    tri:       { icon: '🏭', label: 'Industrial releases (TRI)',            arr: 'facilities', one: 'facility' },
    water:     { icon: '💧', label: 'Water-quality detections',             arr: 'sites',      one: 'site' },
    pesticide: { icon: '🌾', label: 'Agricultural pesticide use',           arr: 'counties',   one: 'county' },
    fracfocus: { icon: '🛢️', label: 'Hydraulic-fracturing fluid (FracFocus)', arr: 'wells',    one: 'well' },
  };
  const _XCHEM_ROWCAP = 8;        // rows shown per layer before "+N more"
  let _xchemT = null;

  function _xchemBadges(layers) {
    return (layers || []).map((l) => {
      const m = _XCHEM_META[l];
      return `<span class="xc-badge xc-badge-${l}" title="${esc(m.label)}">${m.icon} ${esc(m.one)}</span>`;
    }).join('');
  }

  function openXchem() {
    const modal = $('xchem-modal');
    if (!modal) return;
    show(modal);
    const inp = $('xchem-search');
    $('xchem-results').innerHTML = '';
    // Seed with the chemicals that actually span layers, so the cross-layer ones
    // (Naphthalene, Atrazine, 2,4-D, …) are front and centre before any typing.
    xchemSuggest('');
    if (inp) { inp.value = ''; setTimeout(() => inp.focus(), 30); }
  }

  function closeXchem() { hide($('xchem-modal')); }

  async function xchemSuggest(q) {
    const box = $('xchem-suggest');
    if (!box) return;
    let d;
    try { d = await api('/api/chemical-search', { q }); }
    catch (e) { return; /* transient — keep prior list */ }
    const rows = d.results || [];
    const heading = q
      ? `<div class="xc-suggest-head">${d.count} match${d.count === 1 ? '' : 'es'}${d.count > rows.length ? ` · showing ${rows.length}` : ''}</div>`
      : `<div class="xc-suggest-head">Chemicals that appear in more than one layer — pick one, or search above</div>`;
    const list = rows.length
      ? rows.map((r) =>
          `<button type="button" class="xc-suggest-item" data-cid="${r.cid}" data-name="${esc(r.name)}">`
          + `<span class="xc-s-name">${esc(r.name)}</span>`
          + (r.cas ? `<span class="xc-s-cas">CAS ${esc(r.cas)}</span>` : '')
          + `<span class="xc-s-badges">${_xchemBadges(r.layers)}</span>`
          + `</button>`).join('')
      : `<div class="xc-suggest-none">No chemical in the data matches “${esc(q)}”. The search covers TRI, water quality, pesticide use and FracFocus — not air toxics.</div>`;
    box.innerHTML = heading + list;
  }

  async function xchemLoad(cid, name) {
    const box = $('xchem-results');
    const sug = $('xchem-suggest');
    if (!box) return;
    if (sug) sug.innerHTML = '';
    box.innerHTML = `<p class="muted">Loading everywhere ${esc(name || 'this chemical')} appears…</p>`;
    let d;
    try { d = await api('/api/chemical-crosslayer', { cid }); }
    catch (e) { box.innerHTML = '<p class="muted">Could not load cross-layer results.</p>'; return; }
    if (!d || !d.found) { box.innerHTML = '<p class="muted">No cross-layer results for this chemical.</p>'; return; }
    box.innerHTML = renderXchem(d);
  }

  function _xchemRowMetric(layer, it) {
    if (layer === 'tri') {
      return `<b>${fmtLbs(it.lbs)}</b> released${it.year ? ` · ${it.year}` : ''}`;
    }
    if (layer === 'water') {
      const hi = (it.value != null)
        ? ` · highest <b>${it.value} ${esc(it.unit || '')}</b>` : '';
      return `<b>${it.detections}</b> of ${it.samples} samples detected${hi}`;
    }
    if (layer === 'pesticide') {
      return `<b>${fmtLbs(it.lbs)}</b> applied`;
    }
    if (layer === 'fracfocus') {
      return it.percent != null ? `<b>${it.percent}%</b> of frack-fluid mass` : 'disclosed (share not reported)';
    }
    return '';
  }

  function _xchemRowSub(layer, it) {
    if (layer === 'pesticide') return it.name ? `${esc(it.name)} County` : '';
    const bits = [];
    if (layer === 'fracfocus' && it.operator) bits.push(esc(it.operator));
    if (it.county) bits.push(`${esc(it.county)}${layer === 'pesticide' ? '' : ' Co.'}`);
    return bits.join(' · ');
  }

  function _xchemFocusBtn(layer, it) {
    if (layer === 'pesticide') {
      return it.county_fips
        ? `<button type="button" class="xc-focus xc-county" data-fips="${esc(it.county_fips)}">Show county →</button>` : '';
    }
    if (it.lat == null || it.lng == null) return '';
    const id = layer === 'tri' ? it.facility_id : layer === 'water' ? it.site_id
      : layer === 'fracfocus' ? it.api_num : '';
    return `<button type="button" class="xc-focus" data-layer="${layer}" data-id="${esc(id)}"`
      + ` data-lat="${it.lat}" data-lng="${it.lng}">Show on map →</button>`;
  }

  function _xchemLayerCard(layer, data) {
    const m = _XCHEM_META[layer];
    const items = data[m.arr] || [];
    const shown = items.slice(0, _XCHEM_ROWCAP);
    const nameOf = (it) => layer === 'pesticide' ? (it.name ? `${it.name} County` : '—')
      : (it.name || '—');
    const rows = shown.map((it) => {
      const metric = _xchemRowMetric(layer, it);
      const sub = layer === 'pesticide' ? '' : _xchemRowSub(layer, it);
      return `<div class="xc-row">`
        + `<div class="xc-row-main"><span class="xc-row-name">${esc(nameOf(it))}</span>`
        + (sub ? `<span class="xc-row-sub">${sub}</span>` : '')
        + `</div>`
        + `<div class="xc-row-metric">${metric}</div>`
        + `<div class="xc-row-act">${_xchemFocusBtn(layer, it)}</div>`
        + `</div>`;
    }).join('');
    const more = items.length > shown.length
      ? `<div class="xc-more">+ ${items.length - shown.length} more ${esc(m.one)}${items.length - shown.length === 1 ? '' : 's'} (not shown)</div>` : '';
    const count = items.length;
    const latest = data.latest_year ? ` · latest ${data.latest_year}` : '';
    return `<section class="xc-card xc-card-${layer}">`
      + `<header class="xc-card-head"><span class="xc-card-icon">${m.icon}</span>`
      + `<span class="xc-card-title">${esc(m.label)}</span>`
      + `<span class="xc-card-count">${count} ${esc(m.one)}${count === 1 ? '' : 's'}${latest}</span></header>`
      + `<div class="xc-card-unit">Measured in: <b>${esc(data.unit)}</b></div>`
      + `<div class="xc-rows">${rows}</div>${more}</section>`;
  }

  function renderXchem(d) {
    const chips = [];
    const pc = d.pubchem || {};
    if (pc.molecular_formula) chips.push(`<span class="tci-chip">${esc(pc.molecular_formula)}</span>`);
    if (d.cas) chips.push(`<span class="tci-chip"><span class="gloss-term" data-gloss="CAS" tabindex="0">CAS</span> ${esc(d.cas)}</span>`);
    chips.push(`<span class="tci-chip">PubChem CID ${d.cid}</span>`);
    const desc = pc.description
      ? `<p class="xc-desc">${esc(pc.description)}</p>` : '';
    const pub = pc.url
      ? `<a class="xc-pubchem" href="${esc(pc.url)}" target="_blank" rel="noopener">Full profile on PubChem ↗</a>` : '';
    const cards = (d.layers || []).map((l) => _xchemLayerCard(l, d[l])).join('');
    // The hard unit rule, stated where the user sees the numbers.
    const caveat =
      `<div class="xc-caveat">⚖️ These are <b>four different measurements</b> — pounds released, `
      + `concentration in a water sample, pounds applied to farmland, and percent of a frack fluid. `
      + `They are shown side by side for context and are <b>not comparable</b>: don't add, average, or rank them against each other.</div>`;
    const airNote =
      `<div class="xc-airnote"><b>Air toxics is not included in chemical search.</b> `
      + `The AirToxScreen layer reports 17 pollutants with no CAS numbers, and some entries `
      + `(e.g. “Coke oven emissions”, “Arsenic Compounds (Inorganic Including Arsine)”) are not single `
      + `substances — so they can't be matched to one chemical without guessing, and we don't guess.</div>`;
    return `<div class="xc-result-head">`
      + `<h3>${esc(d.name)}</h3>`
      + `<div class="xc-result-sub">Appears in <b>${d.layer_count}</b> of 4 searchable layers</div>`
      + `<div class="tci-chips">${chips.join('')}</div>${desc}${pub}</div>`
      + caveat
      + `<div class="xc-cards">${cards}</div>`
      + airNote
      + `<button type="button" class="xc-back">← Back to search</button>`;
  }

  function setupXchem() {
    const openBtn = $('open-xchem');
    if (openBtn) openBtn.addEventListener('click', openXchem);
    const close = $('xchem-close');
    if (close) close.addEventListener('click', closeXchem);
    const modal = $('xchem-modal');
    if (modal) modal.addEventListener('click', (e) => { if (e.target.id === 'xchem-modal') closeXchem(); });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && modal && !modal.classList.contains('hidden')) closeXchem();
    });
    const inp = $('xchem-search');
    if (inp) inp.addEventListener('input', () => {
      clearTimeout(_xchemT);
      $('xchem-results').innerHTML = '';
      const q = inp.value.trim();
      _xchemT = setTimeout(() => xchemSuggest(q), 180);
    });
    // Delegated clicks: pick a suggestion, follow a cross-link, or go back.
    const results = $('xchem-results');
    const sug = $('xchem-suggest');
    if (sug) sug.addEventListener('click', (e) => {
      const b = e.target.closest && e.target.closest('.xc-suggest-item');
      if (b) xchemLoad(Number(b.dataset.cid), b.dataset.name);
    });
    if (results) results.addEventListener('click', (e) => {
      const back = e.target.closest && e.target.closest('.xc-back');
      if (back) { results.innerHTML = ''; xchemSuggest($('xchem-search').value.trim()); return; }
      const county = e.target.closest && e.target.closest('.xc-county');
      if (county) { closeXchem(); openCounty(county.dataset.fips); return; }
      const focus = e.target.closest && e.target.closest('.xc-focus');
      if (focus) {
        closeXchem();
        focusFinding(focus.dataset.layer, focus.dataset.id,
          parseFloat(focus.dataset.lat), parseFloat(focus.dataset.lng));
      }
    });
  }

  // ---------- Wind roses & pesticide-drift overlay ----------
  const DIRS_16 = ['N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE',
                   'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW'];
  // Wind-speed category colors (mph): 0-5 / 5-10 / 10-15 / 15+.
  const WIND_SPEED_BANDS = [
    { max: 5,        c: '#3fb950' },
    { max: 10,       c: '#d5c832' },
    { max: 15,       c: '#e8873c' },
    { max: Infinity, c: '#f85149' },
  ];
  function windSpeedColor(mph) {
    for (const b of WIND_SPEED_BANDS) if (mph <= b.max) return b.c;
    return '#f85149';
  }
  // bearing (deg, 0=N clockwise) -> unit vector in SVG space (y down)
  function bearingXY(deg, r) {
    const rad = deg * Math.PI / 180;
    return [Math.sin(rad) * r, -Math.cos(rad) * r];
  }

  // Build an SVG wind rose: petal length ∝ direction frequency, petal color by
  // that direction's mean wind speed band. Semi-transparent for map legibility.
  function windRoseSvg(station, size) {
    const cx = size / 2, cy = size / 2;
    const rMax = size / 2 - 6;
    const counts = station.direction_counts || {};
    const speeds = station.speed_by_direction || {};
    const maxCount = Math.max(1, ...DIRS_16.map((d) => counts[d] || 0));
    let petals = '';
    for (let i = 0; i < 16; i++) {
      const d = DIRS_16[i];
      const cnt = counts[d] || 0;
      if (!cnt) continue;
      const r = 6 + (rMax - 6) * (cnt / maxCount);
      const [x, y] = bearingXY(i * 22.5, r);
      const col = windSpeedColor(speeds[d] || 0);
      petals += `<line x1="${cx}" y1="${cy}" x2="${(cx + x).toFixed(1)}" y2="${(cy + y).toFixed(1)}" ` +
                `stroke="${col}" stroke-width="5" stroke-linecap="round" opacity="0.82"/>`;
    }
    // faint reference rings + center
    return `<svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" class="wind-rose-svg">
      <circle cx="${cx}" cy="${cy}" r="${rMax}" fill="rgba(13,17,23,0.35)" stroke="rgba(154,164,178,0.35)" stroke-width="0.6"/>
      <circle cx="${cx}" cy="${cy}" r="${rMax * 0.5}" fill="none" stroke="rgba(154,164,178,0.25)" stroke-width="0.5"/>
      ${petals}
      <circle cx="${cx}" cy="${cy}" r="2.4" fill="#e6edf3"/>
    </svg>`;
  }

  async function loadWindStations() {
    if (state.wind.stations) return state.wind.stations;
    state.wind.stations = await api('/api/wind/stations');
    return state.wind.stations;
  }

  async function renderWindRoses() {
    if (state.wind.roseLayer) { state.wind.roseLayer.remove(); state.wind.roseLayer = null; }
    if (!state.wind.showRoses) { renderMarkerKeys(); return; }
    const data = await loadWindStations();
    const size = 58;
    const grp = L.layerGroup();
    for (const s of data.stations) {
      if (s.latitude == null || s.longitude == null) continue;
      const m = L.marker([s.latitude, s.longitude], {
        icon: L.divIcon({
          className: 'wind-rose-icon',
          html: windRoseSvg(s, size),
          iconSize: [size, size],
          iconAnchor: [size / 2, size / 2],
        }),
        interactive: true,
      });
      m.bindTooltip(
        `<strong>${s.station_name}</strong> (${s.station_id})<br>` +
        `Prevailing: <b>${s.prevailing_from}</b> at ${s.avg_speed_mph} mph · ${s.pct_calm}% calm<br>` +
        `Drift toward <b>${s.drift_toward}</b> · growing season, ${s.years}`,
        { className: 'wind-tip', direction: 'top', offset: [0, -size / 2] },
      );
      grp.addLayer(m);
    }
    grp.addTo(state.map);
    state.wind.roseLayer = grp;
    renderMarkerKeys();
  }

  // Drift arrow SVG pointing "up" (north); the marker is rotated by CSS to the
  // drift bearing. Colored by application intensity, length by wind speed.
  function driftArrowSvg(a, size) {
    const w = size, h = size;
    const cx = w / 2;
    const len = 12 + (h - 20) * (0.25 + 0.75 * (a.speed_scale || 0));  // speed → length
    const tail = h - 4, tip = tail - len;
    // intensity green→yellow→red
    const col = a.intensity >= 0.66 ? '#f85149' : (a.intensity >= 0.33 ? '#e8873c' : '#3fb950');
    return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">
      <line x1="${cx}" y1="${tail}" x2="${cx}" y2="${tip + 4}" stroke="${col}" stroke-width="3.2" stroke-linecap="round"/>
      <path d="M${cx} ${tip} L${cx - 5} ${tip + 9} L${cx + 5} ${tip + 9} Z" fill="${col}"/>
    </svg>`;
  }

  async function renderDriftArrows() {
    if (state.wind.driftLayer) { state.wind.driftLayer.remove(); state.wind.driftLayer = null; }
    if (!state.wind.showDrift) { renderMarkerKeys(); return; }
    const data = await api('/api/wind/drift');
    const size = 46;
    const grp = L.layerGroup();
    for (const a of data.arrows) {
      const m = L.marker([a.lat, a.lon], {
        icon: L.divIcon({
          className: 'drift-arrow-icon',
          html: `<div class="drift-arrow-rot" style="transform:rotate(${a.drift_deg}deg)">${driftArrowSvg(a, size)}</div>`,
          iconSize: [size, size],
          iconAnchor: [size / 2, size / 2],
        }),
      });
      m.bindTooltip(
        `<strong>${a.county} County</strong><br>` +
        `Prevailing wind: <b>${a.prevailing_from}</b> at ${a.avg_speed_mph} mph (Apr–Sep avg)<br>` +
        `Primary drift direction: <b>${a.drift_toward}</b><br>` +
        `<span class="muted">${fmtLbs(a.per_sq_mile_lbs)}/mi² · via ${a.station_id} (${a.station_distance_mi} mi)</span>`,
        { className: 'wind-tip', direction: 'top' },
      );
      grp.addLayer(m);
    }
    grp.addTo(state.map);
    state.wind.driftLayer = grp;
    renderMarkerKeys();
  }

  function clearDriftZone() {
    if (state.wind.zoneLayer) { state.wind.zoneLayer.remove(); state.wind.zoneLayer = null; }
  }

  // Draw the downwind drift fan for a clicked county (near/mid/far bands).
  async function showDriftZone(fips) {
    clearDriftZone();
    if (!state.wind.driftZoneOnClick) return;
    let z;
    try {
      z = await api(`/api/wind/drift-zone/${fips}`);
    } catch (e) {
      return;   // county has no nearby station / no data
    }
    const grp = L.layerGroup();
    const bandStyle = {
      near: { fillColor: '#f85149', fillOpacity: 0.34 },
      mid:  { fillColor: '#e8873c', fillOpacity: 0.24 },
      far:  { fillColor: '#f0b429', fillOpacity: 0.15 },
    };
    // draw far→near so nearer (stronger) bands sit on top
    for (const b of [...z.bands].reverse()) {
      const st = bandStyle[b.key] || bandStyle.far;
      const poly = L.polygon(b.ring, {
        ...st, color: st.fillColor, weight: 1, opacity: 0.6, interactive: true,
      });
      poly.bindTooltip(
        `<strong>${z.county} County — drift zone</strong><br>` +
        `${b.label} · ${b.r0}–${b.r1} mi<br>` +
        `Wind from <b>${z.prevailing_from}</b> at ${z.avg_speed_mph} mph → drift <b>${z.drift_toward}</b><br>` +
        `<span class="muted small">${z.disclaimer}</span>`,
        { className: 'wind-tip drift-zone-tip', sticky: true },
      );
      grp.addLayer(poly);
    }
    grp.addTo(state.map);
    state.wind.zoneLayer = grp;
  }

  function refreshAllWindLayers() {
    renderWindRoses();
    renderDriftArrows();
  }

  // ---------- filters ----------
  function bindSegment(rootId, key) {
    const root = $(rootId === 'seg-normalize' ? 'seg-normalize' : null);
    document.querySelectorAll(`#${rootId} button`).forEach((b) => {
      b.addEventListener('click', () => {
        document.querySelectorAll(`#${rootId} button`).forEach((x) => x.classList.remove('active'));
        b.classList.add('active');
        state[key] = b.dataset.val;
        refreshAll();
      });
    });
  }

  function bindFilters() {
    $('filter-category').addEventListener('change', (e) => {
      state.category = e.target.value;
      refreshAll();
    });
    $('filter-compound').addEventListener('change', (e) => {
      state.compound = e.target.value;
      markFeatured(state.compound);
      refreshAll();
    });

    // segments — bind both (estimate + normalize).
    document.querySelectorAll('.panel .seg').forEach((seg) => {
      seg.querySelectorAll('button').forEach((b) => {
        b.addEventListener('click', () => {
          seg.querySelectorAll('button').forEach((x) => x.classList.remove('active'));
          b.classList.add('active');
          // figure out which segment by buttons' data values
          const v = b.dataset.val;
          if (['low', 'avg', 'high'].includes(v)) state.estimate = v;
          else state.normalize = v;
          refreshAll();
        });
      });
    });

    $('year-slider').addEventListener('input', (e) => {
      state.year = state.years[Number(e.target.value)];
      $('year-label').textContent = state.year;
      refreshAll();
    });

    $('play-btn').addEventListener('click', () => {
      if (state.playInterval) {
        clearInterval(state.playInterval);
        state.playInterval = null;
        $('play-btn').textContent = '▶';
        return;
      }
      $('play-btn').textContent = '⏸';
      state.playInterval = setInterval(() => {
        const slider = $('year-slider');
        let i = Number(slider.value);
        i = (i + 1) % state.years.length;
        slider.value = i;
        slider.dispatchEvent(new Event('input'));
      }, 1300);
    });

    // County-coloring radio group — exactly one choropleth at a time. A single
    // `click` handler drives BOTH selecting and deselecting, so the behavior is
    // deterministic and independent of click-vs-change event ordering (which
    // differs across browsers) and works whether the user clicks the input or
    // the surrounding <label>. `state.activeChoropleth` (read at click time, the
    // one source of truth) decides: re-clicking the ACTIVE option deselects it
    // to "None"; clicking any other option selects it. We don't rely on the
    // radios' native `change` event at all.
    document.querySelectorAll('input[name="choropleth"]').forEach((r) => {
      r.addEventListener('click', () => {
        const val = r.value;
        if (val !== 'none' && state.activeChoropleth === val) {
          // Re-click of the already-active choropleth -> turn coloring off.
          // Defer to a microtask-after-tick so we set the FINAL radio state
          // AFTER the browser's own click activation (which re-checks this
          // radio); otherwise the browser leaves `val` selected while state
          // says "none". Setting None here wins deterministically in every
          // browser, without depending on preventDefault/event ordering.
          setTimeout(() => {
            const none = document.querySelector('input[name="choropleth"][value="none"]');
            if (none) none.checked = true;   // radio group: unchecks `val`
            setActiveChoropleth('none');
          }, 0);
        } else if (state.activeChoropleth !== val) {
          setActiveChoropleth(val);          // switch to the chosen choropleth
        }
      });
    });

    // Water-quality overlays
    $('wq-sites').addEventListener('change', (e) => {
      state.water.showSites = e.target.checked; refreshWaterSites(); renderMarkerKeys();
    });
    $('wq-watersheds').addEventListener('change', (e) => {
      state.water.showWatersheds = e.target.checked; refreshWaterWatersheds(); renderMarkerKeys();
    });

    // Areas of Concern layer toggle + panel list + detail modal.
    const aocCb = $('aoc-areas');
    if (aocCb) aocCb.addEventListener('change', async (e) => {
      state.aoc.showAreas = e.target.checked;
      const panel = $('aoc-panel');
      if (panel) panel.classList.toggle('hidden', !e.target.checked);
      if (e.target.checked) await loadAoc();   // populates the panel list (incl. no-map AOCs)
      renderAoc(); renderMarkerKeys();
    });
    const aocList = $('aoc-list');
    if (aocList) aocList.addEventListener('click', (e) => {
      const b = e.target.closest && e.target.closest('.aoc-li');
      if (b) openAocBySlug(b.dataset.aoc);
    });
    const aocClose = $('aoc-modal-close');
    if (aocClose) aocClose.addEventListener('click', () => hide($('aoc-modal')));
    const aocModal = $('aoc-modal');
    if (aocModal) aocModal.addEventListener('click', (e) => {
      if (e.target.id === 'aoc-modal') hide($('aoc-modal'));
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && aocModal && !aocModal.classList.contains('hidden')) hide(aocModal);
    });
    $('wq-compound').addEventListener('change', (e) => {
      state.water.compound = e.target.value;
      // Manually picking turns off match-main to avoid surprise
      if (state.water.compound) {
        $('wq-match-main').checked = false;
        state.water.matchMain = false;
      }
      refreshAllWaterLayers();
    });
    $('wq-match-main').addEventListener('change', (e) => {
      state.water.matchMain = e.target.checked;
      if (state.water.matchMain) {
        $('wq-compound').value = '';
        state.water.compound = '';
      }
      refreshAllWaterLayers();
    });

    // Historic topographic maps (USGS 1905-1906): toggle + opacity slider,
    // same pattern as the CDL layer below.
    const htToggle = $('historic-topo');
    if (htToggle) {
      htToggle.addEventListener('change', (e) => {
        state.historicTopo.on = e.target.checked;
        renderHistoricTopo();
      });
      const htOp = $('historic-topo-opacity');
      if (htOp) htOp.addEventListener('input', (e) => {
        state.historicTopo.opacity = Math.max(0, Math.min(1, Number(e.target.value) / 100));
        const v = $('historic-topo-opacity-val');
        if (v) v.textContent = `${e.target.value}%`;
        if (state.historicTopo.layer) state.historicTopo.layer.setOpacity(state.historicTopo.opacity);
      });
    }

    // Historic water (1905-06): independent toggle + opacity, same pattern.
    const hwToggle = $('historic-water');
    if (hwToggle) {
      hwToggle.addEventListener('change', (e) => {
        state.historicWater.on = e.target.checked;
        renderHistoricWater();
      });
      const hwOp = $('historic-water-opacity');
      if (hwOp) hwOp.addEventListener('input', (e) => {
        state.historicWater.opacity = Math.max(0, Math.min(1, Number(e.target.value) / 100));
        const v = $('historic-water-opacity-val');
        if (v) v.textContent = `${e.target.value}%`;
        if (state.historicWater.layer) state.historicWater.layer.setOpacity(state.historicWater.opacity);
      });
    }

    // USDA Cropland Data Layer (CDL) WMS overlay — populate the year selector
    // (newest first, default newest) and wire the toggle / year / opacity.
    const cdlYearSel = $('cdl-year');
    if (cdlYearSel) {
      cdlYearSel.innerHTML = CDL_YEARS.map((y) => `<option value="${y}">${y}</option>`).join('');
      state.cdl.year = CDL_NEWEST_YEAR;
      cdlYearSel.value = String(CDL_NEWEST_YEAR);
      $('cdl-crop').addEventListener('change', (e) => {
        state.cdl.on = e.target.checked; refreshCdl();
        if (state.cdl.on) updateCdlLegend();
      });
      cdlYearSel.addEventListener('change', (e) => {
        // Year change keeps the selected crop (state.cdl.crop is untouched).
        state.cdl.year = parseInt(e.target.value, 10); refreshCdl();
        updateCdlLegend();   // keep the legend in step with the drawn year
      });
      // Lazy-load the legend image the first time the panel is opened, even if
      // the CDL layer itself is still off.
      const legendWrap = $('cdl-legend-wrap');
      if (legendWrap) legendWrap.addEventListener('toggle', () => {
        if (legendWrap.open) updateCdlLegend();
      });
      $('cdl-opacity').addEventListener('input', (e) => {
        state.cdl.opacity = Math.max(0, Math.min(1, Number(e.target.value) / 100));
        $('cdl-opacity-val').textContent = `${e.target.value}%`;
        if (state.cdl.layer) state.cdl.layer.setOpacity(state.cdl.opacity);
      });

      // Crop filter (SLD_BODY). Load the USDA class table for the searchable
      // datalist; empty input = All crops (no SLD). Resolve a typed/picked name
      // to its CDL value on change.
      loadCdlClasses();
      const cropInput = $('cdl-crop-filter');
      if (cropInput) {
        cropInput.addEventListener('focus', loadCdlClasses);   // ensure list ready
        cropInput.addEventListener('change', () => {
          const txt = (cropInput.value || '').trim().toLowerCase();
          if (!txt) { setCdlCrop(null); return; }
          const cls = state.cdl.classByName && state.cdl.classByName.get(txt);
          if (cls) setCdlCrop(cls.value);
          else {
            // Unrecognized text -> revert to the current selection (or All crops).
            const cur = cdlSelectedClass();
            cropInput.value = cur ? cur.name : '';
          }
        });
      }
      const cropClear = $('cdl-crop-clear');
      if (cropClear) cropClear.addEventListener('click', () => setCdlCrop(null));
    }

    // Industrial contamination overlays (markers + impact zones stack freely)
    $('contam-sites').addEventListener('change', async (e) => {
      state.contam.showSites = e.target.checked;
      if (e.target.checked) await loadContamination();
      renderContamMarkers(); renderContamZones(); renderMarkerKeys();
    });
    ['npl', 'state', 'deleted'].forEach((k) => {
      $(`contam-f-${k}`).addEventListener('change', (e) => {
        state.contam.filters[k] = e.target.checked;
        renderContamMarkers(); renderContamZones();
      });
    });

    // PFAS overlay (dedicated first-class layer) + per-kind sub-toggles.
    const pfasToggle = $('pfas-sites');
    if (pfasToggle) {
      pfasToggle.addEventListener('change', async (e) => {
        state.pfas.showSites = e.target.checked;
        if (e.target.checked) await loadPfas();
        renderPfas();
      });
    }
    ['site', 'aoi', 'surface_water', 'pws', 'fish', 'potw'].forEach((k) => {
      const cb = $(`pfas-f-${k}`);
      if (cb) cb.addEventListener('change', (e) => {
        state.pfas.filters[k] = e.target.checked;
        renderPfas();
      });
    });

    // Underground storage tanks (lazy per-category load) + sub-toggles.
    const ustToggle = $('ust-sites');
    if (ustToggle) {
      ustToggle.addEventListener('change', async (e) => {
        state.ust.showSites = e.target.checked;
        if (e.target.checked) { loading(true); await ensureUstLoaded(); loading(false); }
        renderUst();
      });
    }
    // Part 201 state cleanup sites: one lazy fetch, then client-side filters
    // over EGLE's verbatim risk-condition values + the restrictions sub-layer.
    const p201Toggle = $('part201-sites');
    if (p201Toggle) {
      p201Toggle.addEventListener('change', async (e) => {
        state.part201.showSites = e.target.checked;
        if (e.target.checked) {
          loading(true);
          await loadPart201Sites();
          if (state.part201.showRestrictions) await loadPart201Restrictions();
          loading(false);
        }
        renderPart201();
      });
    }
    Object.keys(state.part201.filters).forEach((k) => {
      const cb = $(`part201-f-${k}`);
      if (cb) cb.addEventListener('change', (e) => {
        state.part201.filters[k] = e.target.checked;
        renderPart201();
      });
    });
    const p201Lur = $('part201-f-lur');
    if (p201Lur) {
      p201Lur.addEventListener('change', async (e) => {
        state.part201.showRestrictions = e.target.checked;
        if (e.target.checked && state.part201.showSites && !state.part201.restrLoaded) {
          loading(true); await loadPart201Restrictions(); loading(false);
        }
        // Full re-render, not restrictions-only: both sub-layers share one
        // canvas, and dots must always be (re-)added AFTER the polygons so
        // they stay drawn on top and win hit-testing.
        renderPart201();
      });
    }

    ['leaking_open', 'leaking_closed', 'licensed'].forEach((k) => {
      const cb = $(`ust-f-${k}`);
      if (cb) cb.addEventListener('change', async (e) => {
        state.ust.filters[k] = e.target.checked;
        if (e.target.checked && state.ust.showSites && !state.ust.loaded[k]) {
          loading(true); await loadUstCategory(k); loading(false);
        }
        renderUst();
      });
    });

    $('contam-zones').addEventListener('change', async (e) => {
      state.contam.showZones = e.target.checked;
      if (e.target.checked) await loadContamination();
      renderContamZones(); renderMarkerKeys();
    });

    // Spraying-programs directory (independent overlay).
    const sprayToggle = $('spraying-programs');
    if (sprayToggle) {
      sprayToggle.addEventListener('change', async (e) => {
        state.spraying.showMarkers = e.target.checked;
        if (e.target.checked) await loadSprayingPrograms();
        renderSprayingMarkers();
      });
    }

    // Drinking water systems: service area polygons (independent overlay).
    const cwsToggle = $('cws-systems');
    if (cwsToggle) {
      cwsToggle.addEventListener('change', async (e) => {
        state.cws.on = e.target.checked;
        if (e.target.checked) await loadCws();
        renderCwsLayer();
        // Turning the layer on always reveals its legend and caveat box.
        if (e.target.checked) expandSectionsForActiveLayers();
      });
    }

    // Coal ash (CCR) sites directory (independent overlay).
    const coalAshToggle = $('coal-ash-sites');
    if (coalAshToggle) {
      coalAshToggle.addEventListener('change', async (e) => {
        state.coalAsh.showMarkers = e.target.checked;
        if (e.target.checked) await loadCoalAsh();
        renderCoalAshMarkers();
      });
    }

    // TRI industrial-facility markers (independent overlay).
    $('tri-sites').addEventListener('change', async (e) => {
      state.tri.showSites = e.target.checked;
      await refreshTriSites();
    });

    // Landfills & waste facilities (independent overlay) + type filters.
    const lfToggle = $('landfill-sites');
    if (lfToggle) {
      lfToggle.addEventListener('change', async (e) => {
        state.landfill.showSites = e.target.checked;
        if (e.target.checked) await loadLandfills();
        renderLandfillMarkers();
      });
    }
    ['msw', 'industrial', 'coal_ash', 'hazardous'].forEach((k) => {
      const cb = $(`landfill-f-${k}`);
      if (cb) cb.addEventListener('change', (e) => {
        state.landfill.filters[k] = e.target.checked;
        renderLandfillMarkers();
      });
    });

    // EPA ECHO enforcement & compliance (independent overlay) + sub-filters.
    const echoToggle = $('echo-sites');
    if (echoToggle) {
      echoToggle.addEventListener('change', async (e) => {
        state.echo.showSites = e.target.checked;
        if (e.target.checked) {
          await Promise.all(['snc', 'violation', 'all']
            .filter((k) => state.echo.filters[k]).map((k) => loadEcho(k)));
        }
        renderEchoMarkers();
      });
    }
    ['snc', 'violation', 'all'].forEach((k) => {
      const cb = $(`echo-f-${k}`);
      if (!cb) return;
      cb.addEventListener('change', async (e) => {
        // Guard the ~82k "all" slice behind a confirm — but only for a real user
        // click (e.isTrusted); the deep-link decoder dispatches synthetic change
        // events (isTrusted=false) that must restore silently.
        if (k === 'all' && e.target.checked && e.isTrusted) {
          const ok = window.confirm(
            'Show ALL ~82,000 regulated facilities? Most have no recorded '
            + 'violations, and plotting this many points can slow the map.');
          if (!ok) { e.target.checked = false; return; }
        }
        state.echo.filters[k] = e.target.checked;
        if (e.target.checked && state.echo.showSites) await loadEcho(k);
        renderEchoMarkers();
      });
    });

    // Oil & gas wells (independent overlay) + category sub-toggles.
    const ogwToggle = $('oilgas-sites');
    if (ogwToggle) {
      ogwToggle.addEventListener('change', async (e) => {
        state.oilGas.showSites = e.target.checked;
        if (e.target.checked) {
          await Promise.all(['active', 'injection', 'orphan', 'plugged']
            .filter((k) => state.oilGas.filters[k]).map((k) => loadOilGas(k)));
        }
        renderOilGasMarkers();
      });
    }
    ['active', 'injection', 'orphan', 'plugged'].forEach((k) => {
      const cb = $(`oilgas-f-${k}`);
      if (!cb) return;
      cb.addEventListener('change', async (e) => {
        // Guard the ~74k plugged/historical slice behind a confirm — real user
        // clicks only (e.isTrusted); the deep-link decoder's synthetic events
        // (isTrusted=false) must restore silently.
        if (k === 'plugged' && e.target.checked && e.isTrusted) {
          const n = (state.oilGas.counts && state.oilGas.counts.plugged) || 74000;
          const ok = window.confirm(
            `Show all ${n.toLocaleString()} plugged / historical wells? Plotting `
            + 'this many points can slow the map.');
          if (!ok) { e.target.checked = false; return; }
        }
        state.oilGas.filters[k] = e.target.checked;
        if (e.target.checked && state.oilGas.showSites) await loadOilGas(k);
        renderOilGasMarkers();
      });
    });

    // Hydraulic-fracturing chemical disclosures (FracFocus) — separate overlay.
    const ffToggle = $('fracfocus-sites');
    if (ffToggle) {
      ffToggle.addEventListener('change', async (e) => {
        state.fracfocus.showSites = e.target.checked;
        if (e.target.checked) await loadFracfocus();
        renderFracfocus();
      });
    }

    // Air monitors (EPA AQS, independent overlay) + criteria-pollutant sub-toggles.
    const airToggle = $('air-sites');
    if (airToggle) {
      airToggle.addEventListener('change', async (e) => {
        state.air.showSites = e.target.checked;
        if (e.target.checked) await loadAir();
        renderAirMarkers();
      });
    }
    ['pm25', 'so2', 'ozone', 'pm10', 'no2', 'pb', 'co'].forEach((k) => {
      const cb = $(`air-f-${k}`);
      if (!cb) return;
      cb.addEventListener('change', (e) => {
        state.air.filters[k] = e.target.checked;
        renderAirMarkers();
      });
    });

    // Power plants (independent overlay) + fuel-family sub-toggles.
    const ppToggle = $('powerplants-sites');
    if (ppToggle) {
      ppToggle.addEventListener('change', async (e) => {
        state.powerPlants.showSites = e.target.checked;
        if (e.target.checked) await loadPowerPlants();
        renderPowerPlants();
      });
    }
    ['fossil', 'nuclear', 'renewable', 'storage', 'other'].forEach((k) => {
      const cb = $(`powerplants-f-${k}`);
      if (!cb) return;
      cb.addEventListener('change', (e) => {
        state.powerPlants.filters[k] = e.target.checked;
        renderPowerPlants();
      });
    });

    // Golf courses (independent overlay) + ownership filters.
    const golfToggle = $('golf-sites');
    if (golfToggle) {
      golfToggle.addEventListener('change', async (e) => {
        state.golf.showSites = e.target.checked;
        if (e.target.checked) await loadGolf();
        renderGolfCourses();
      });
    }
    ['municipal', 'private', 'unknown'].forEach((k) => {
      const cb = $(`golf-f-${k}`);
      if (cb) cb.addEventListener('change', (e) => {
        state.golf.filters[k] = e.target.checked;
        renderGolfCourses();
      });
    });

    // TRI choropleth pathway sub-option.
    $('tri-metric').addEventListener('change', async (e) => {
      state.tri.metric = e.target.value;
      if (state.activeChoropleth === 'tri') {
        await loadTriDensity(state.tri.metric);
        if (state.geoLayer) state.geoLayer.setStyle(styleFor);
        restyleSelection();
        renderLegend();
        updateActiveIndicator();
      }
    });

    // Wind / drift overlays (stack freely)
    $('wind-roses').addEventListener('change', (e) => {
      state.wind.showRoses = e.target.checked; renderWindRoses();
    });
    $('wind-drift').addEventListener('change', (e) => {
      state.wind.showDrift = e.target.checked; renderDriftArrows();
    });
    $('wind-driftzone').addEventListener('change', (e) => {
      state.wind.driftZoneOnClick = e.target.checked;
      if (!e.target.checked) clearDriftZone();
      else if (state.selectedFips) showDriftZone(state.selectedFips);
    });

    // View switch (map / explore / correlation / …), with shareable #hash deep links.
    document.querySelectorAll('#view-switch button').forEach((b) => {
      b.addEventListener('click', () => switchView(b.dataset.view, true));
    });
    window.addEventListener('hashchange', () => {
      const v = (location.hash || '').replace('#', '');
      if (v && document.getElementById('view-' + v)) switchView(v, false);
    });

    $('county-close').addEventListener('click', closeCountyPanel);
    $('county-back').addEventListener('click', closeCountyPanel);
    const exportBtn = $('county-export');
    if (exportBtn) exportBtn.addEventListener('click', downloadCountyExport);
    const shareBtn = $('share-view');
    if (shareBtn) shareBtn.addEventListener('click', shareCurrentView);
    $('open-sources').addEventListener('click', openSources);
    const ovSrc = $('overview-sources-link');
    if (ovSrc) ovSrc.addEventListener('click', (e) => { e.preventDefault(); openSources(); });
    $('sources-close').addEventListener('click', () => hide($('sources-modal')));
    $('sources-modal').addEventListener('click', (e) => {
      if (e.target.id === 'sources-modal') hide($('sources-modal'));
    });

    setupAddressReport();
    setupXchem();

    // TRI chemical info modal — close via ×, backdrop click, or Escape.
    $('tri-info-close').addEventListener('click', () => hide($('tri-info-modal')));
    $('tri-info-modal').addEventListener('click', (e) => {
      if (e.target.id === 'tri-info-modal') hide($('tri-info-modal'));
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') { hide($('tri-info-modal')); hide($('crop-use-modal')); }
    });

    // County crop rows -> Michigan by-crop pesticide drill-down. Delegated on the
    // table (which persists) so it survives each county re-render.
    const cropsTbl = $('county-crops');
    if (cropsTbl) {
      const openRow = (tr) => {
        if (!tr) return;
        openCropUse(tr.dataset.crop, {
          acres: tr.dataset.acres !== '' ? Number(tr.dataset.acres) : null,
          nassYear: tr.dataset.year || null,
        });
      };
      cropsTbl.addEventListener('click', (e) => {
        const tr = e.target.closest && e.target.closest('.crop-row');
        if (tr) openRow(tr);
      });
      cropsTbl.addEventListener('keydown', (e) => {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        const tr = e.target.closest && e.target.closest('.crop-row');
        if (tr) { e.preventDefault(); openRow(tr); }
      });
    }
    // Crop-use modal — close via ×, backdrop, or Escape (handled above). Being a
    // separate overlay, closing it leaves the county panel open and working.
    $('crop-use-close').addEventListener('click', () => hide($('crop-use-modal')));
    $('crop-use-modal').addEventListener('click', (e) => {
      if (e.target.id === 'crop-use-modal') hide($('crop-use-modal'));
    });

    bindSearch();
  }

  // Intro modal is wired in DOMContentLoaded (not bindEvents) so its buttons
  // work even while the map data is still loading on first visit.
  const INTRO_KEY = 'pm_intro_seen_v1';
  function wireIntro() {
    $('open-intro').addEventListener('click', () => show($('intro-modal')));
    $('intro-close').addEventListener('click', () => hide($('intro-modal')));
    $('intro-start').addEventListener('click', dismissIntro);
    $('intro-modal').addEventListener('click', (e) => {
      if (e.target.id === 'intro-modal') hide($('intro-modal'));
    });
    $('intro-sources-link').addEventListener('click', (e) => {
      e.preventDefault();
      hide($('intro-modal'));
      openSources();
    });

    // Jump-in starting points. Each builds an encoder-format deep-link URL from
    // the REAL SHARE_LAYERS codes and navigates to it, so the existing boot path
    // (applyViewState -> applyViewLayers -> section auto-expand) reproduces the
    // view exactly like a shared link — no separate mechanism. The address entry
    // opens the existing report flow instead.
    const JUMPS = {
      pfas:    { layers: ['pf'],   ll: '44.46426,-83.53906', z: 11 },
      coalash: { layers: ['ca'] },
      echo:    { layers: ['echo'] },
    };
    document.querySelectorAll('#intro-modal .intro-jump-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        hide($('intro-modal'));
        if (btn.dataset.jump === 'address') { openAddressModal(); return; }
        const spec = JUMPS[btn.dataset.jump];
        if (spec) location.assign(buildJumpUrl(spec));
      });
    });
  }

  // Build a shareable deep-link URL for a jump-in target using the same query
  // keys the decoder reads (ly / ll / z) and only layer codes that really exist
  // in SHARE_LAYERS, so these stay in sync with the encoder rather than being
  // hand-written strings.
  function buildJumpUrl(spec) {
    const q = new URLSearchParams();
    const codes = (spec.layers || []).filter((c) => SHARE_LAYER_BY_CODE[c]);
    if (codes.length) q.set('ly', codes.join(','));
    if (spec.ll) q.set('ll', spec.ll);
    if (spec.z != null) q.set('z', String(spec.z));
    const qs = q.toString();
    return location.origin + location.pathname + (qs ? '?' + qs : '');
  }
  function dismissIntro() {
    // Persist dismissal only if the viewer left "don't show again" checked.
    if ($('intro-dontshow').checked) {
      try { localStorage.setItem(INTRO_KEY, '1'); } catch (e) {}
    }
    hide($('intro-modal'));
  }
  function maybeShowIntroOnFirstVisit() {
    // Skip the first-visit intro when arriving via a shared deep link (query
    // params or a #view hash) — the visitor wanted a specific view, not onboarding.
    if (location.search.length > 1 || (location.hash && location.hash !== '#')) return;
    let seen = false;
    try { seen = localStorage.getItem(INTRO_KEY) === '1'; } catch (e) {}
    if (!seen) show($('intro-modal'));
  }

  function markFeatured(name) {
    document.querySelectorAll('#featured-compounds button').forEach((b) => {
      b.classList.toggle('active', b.dataset.compound === name);
    });
  }

  function buildFeatured() {
    const root = $('featured-compounds');
    root.innerHTML = '';
    const all = document.createElement('button');
    all.textContent = 'Clear';
    all.dataset.compound = '';
    all.addEventListener('click', () => {
      state.compound = '';
      $('filter-compound').value = '';
      markFeatured('');
      refreshAll();
    });
    root.appendChild(all);
    for (const name of state.meta.featured_compounds) {
      const b = document.createElement('button');
      b.textContent = name;
      b.dataset.compound = name;
      b.addEventListener('click', () => {
        state.compound = name;
        $('filter-compound').value = name;
        markFeatured(name);
        refreshAll();
      });
      root.appendChild(b);
    }
  }

  // ---------- search ----------
  // Grouped, keyboard-navigable search over Places (city/village/township/CDP/
  // ZIP), Counties, Facilities (named sites across the overlays) and Chemicals.
  // Michigan has many duplicate place names (Oscoda County inland vs Oscoda
  // Township on the Lake Huron shore), so every place row shows its type and
  // parent county. Selecting a place zooms to it, drops a pin, opens the parent
  // county's panel, and explains that county-level data covers the whole county.
  let _pendingPlaceContext = null;    // place awaiting its county panel (banner)
  let _placePinLayer = null;          // temporary pin for the selected place

  const _KIND_LABEL = {
    city: 'City', village: 'Village', township: 'Township', cdp: 'CDP', zcta: 'ZIP code',
  };

  function placeDisplayName(p) {
    if (p.kind === 'zcta') return `ZIP ${p.name}`;
    if (p.kind === 'township') return p.name_full || `${p.name} Township`;
    return p.name;
  }

  function placeCountyLabel(p) {
    if (p.counties && p.counties.length > 1) {
      return p.counties.join(' & ') + ' Counties';
    }
    return p.county_name ? `${p.county_name} County` : 'Michigan';
  }

  function placeContextSentence(p) {
    const label = placeDisplayName(p);
    if (p.counties && p.counties.length > 1) {
      return `${label} spans ${p.counties.join(' and ')} Counties. The county data ` +
             `below describes each entire county — showing ${p.county_name} County.`;
    }
    const c = p.county_name;
    if (p.kind === 'zcta') {
      return `ZIP ${p.name} is in ${c} County. ZIP codes don't align to county ` +
             `boundaries; the county data below describes all of ${c} County.`;
    }
    return `${label} is in ${c} County — the county data below describes all of ${c} County.`;
  }

  function clearPlacePin() {
    if (_placePinLayer) { state.map.removeLayer(_placePinLayer); _placePinLayer = null; }
  }

  function dropPlacePin(p) {
    clearPlacePin();
    if (p.lat == null || p.lng == null) return;
    _placePinLayer = L.layerGroup().addTo(state.map);
    L.marker([p.lat, p.lng], {
      icon: L.divIcon({
        className: 'place-pin-icon',
        html: '<div class="place-pin">📍</div>',
        iconSize: [30, 30], iconAnchor: [15, 30],
      }),
      zIndexOffset: 1500,
    }).addTo(_placePinLayer)
      .bindPopup(
        `<div class="place-popup"><strong>${esc(placeDisplayName(p))}</strong><br>` +
        `<span class="muted">${esc(_KIND_LABEL[p.kind] || p.kind)} · ` +
        `${esc(placeCountyLabel(p))}</span></div>`)
      .openPopup();
  }

  // Show/refresh the county panel's "this place is in X County" banner. Called
  // at the top of openCounty; consumes _pendingPlaceContext so a direct county
  // click (no pending place) never shows a stale banner.
  function renderPlaceContext(fips) {
    const box = $('place-context');
    const p = _pendingPlaceContext;
    _pendingPlaceContext = null;
    if (!box) return;
    if (!p || p.county_fips !== fips) { hide(box); return; }
    box.querySelector('.place-context-text').textContent = placeContextSentence(p);
    const btn = box.querySelector('.place-context-addr');
    const label = placeDisplayName(p);
    btn.textContent = `Check a specific address in ${label} →`;
    btn.onclick = () => openAddressModal(`${label}, MI`);
    show(box);
  }

  function selectPlace(p) {
    const b = p.bbox;
    if (b && b[0] != null) {
      state.map.fitBounds([[b[0], b[1]], [b[2], b[3]]], { padding: [40, 40], maxZoom: 13 });
    } else if (p.lat != null) {
      state.map.setView([p.lat, p.lng], 12);
    }
    dropPlacePin(p);
    if (p.county_fips) { _pendingPlaceContext = p; openCounty(p.county_fips); }
  }

  function selectFacility(f) {
    if (f.lat == null || f.lng == null) return;
    // focusFinding enables the site's layer, flies to it, and opens its popup.
    focusFinding(f.layer, f.id, Number(f.lat), Number(f.lng));
  }

  function selectCompound(name) {
    state.compound = name;
    $('filter-compound').value = name;
    markFeatured(name);
    refreshAll();
  }

  function bindSearch() {
    const input = $('search');
    const out = $('search-results');
    let items = [];        // [{el, onSelect}]
    let active = -1;
    let t = null;

    // Mark the body while the results dropdown is open so CSS can hide the
    // floating "Currently showing" map badge (which otherwise paints over the
    // first result) — same approach as body.popup-open hiding the FABs. Both
    // open/close go through these two functions, so every path is covered.
    function openList() {
      show(out); input.setAttribute('aria-expanded', 'true');
      document.body.classList.add('search-open');
    }
    function closeList() {
      hide(out); input.setAttribute('aria-expanded', 'false');
      document.body.classList.remove('search-open');
    }

    function setActive(i) {
      if (active >= 0 && items[active]) items[active].el.classList.remove('active');
      active = i;
      if (active >= 0 && items[active]) {
        items[active].el.classList.add('active');
        items[active].el.scrollIntoView({ block: 'nearest' });
      }
    }
    function choose(i) {
      const it = items[i];
      if (!it) return;
      closeList(); input.value = ''; setActive(-1);
      it.onSelect();
    }

    function render(r) {
      out.innerHTML = ''; items = []; active = -1;
      const addGroup = (title, arr, make, onSelect) => {
        if (!arr || !arr.length) return;
        const h = document.createElement('div');
        h.className = 'group-title'; h.textContent = title;
        out.appendChild(h);
        arr.forEach((d) => {
          const el = make(d);
          el.className = 'item';
          el.setAttribute('role', 'option');
          const idx = items.length;
          el.addEventListener('mousemove', () => setActive(idx));
          el.addEventListener('click', () => choose(idx));
          items.push({ el, onSelect: () => onSelect(d) });
          out.appendChild(el);
        });
      };

      addGroup('Places', r.places, (p) => {
        const el = document.createElement('div');
        const title = p.kind === 'zcta' ? `ZIP ${esc(p.name)}` : esc(p.name);
        el.innerHTML = `<span class="s-name">${title}</span>` +
          `<span class="s-tag">${esc(_KIND_LABEL[p.kind] || p.kind)}</span>` +
          `<span class="s-sub">${esc(placeCountyLabel(p))}</span>`;
        return el;
      }, selectPlace);

      addGroup('Counties', r.counties, (c) => {
        const el = document.createElement('div');
        el.innerHTML = `<span class="s-name">${esc(c.name)} County</span>` +
          `<span class="s-tag">County</span>`;
        return el;
      }, (c) => openCounty(c.fips));

      addGroup('Facilities', r.facilities, (f) => {
        const el = document.createElement('div');
        const sub = [f.type_label, f.county ? `${f.county} County` : null]
          .filter(Boolean).join(' · ');
        el.innerHTML = `<span class="s-name">${esc(f.name)}</span>` +
          `<span class="s-sub">${esc(sub)}</span>`;
        return el;
      }, selectFacility);

      addGroup('Chemicals', r.compounds, (name) => {
        const el = document.createElement('div');
        el.innerHTML = `<span class="s-name">${esc(name)}</span>` +
          `<span class="s-tag">Chemical</span>`;
        return el;
      }, selectCompound);

      addGroup('Areas of Concern', r.aocs, (a) => {
        const el = document.createElement('div');
        const sub = a.status === 'delisted'
          ? `Delisted${a.delisting_date ? ' ' + a.delisting_date : ''}${a.has_geometry ? '' : ' · no map boundary'}`
          : 'Active AOC';
        el.innerHTML = `<span class="s-name">${esc(a.name)}</span>` +
          `<span class="s-tag">AOC</span><span class="s-sub">${esc(sub)}</span>`;
        return el;
      }, (a) => openAocBySlug(a.slug));

      if (!items.length) {
        out.innerHTML = '<div class="item muted">No matches</div>';
      }
      openList();
    }

    input.addEventListener('input', () => {
      clearTimeout(t);
      const q = input.value.trim();
      if (!q) { closeList(); return; }
      t = setTimeout(async () => {
        try {
          const r = await api('/api/search', { q });
          render(r);
        } catch (e) { /* transient network error — leave prior results */ }
      }, 180);
    });

    input.addEventListener('keydown', (e) => {
      if (out.classList.contains('hidden')) return;
      if (e.key === 'ArrowDown') { e.preventDefault(); setActive(Math.min(active + 1, items.length - 1)); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(Math.max(active - 1, 0)); }
      else if (e.key === 'Enter') { if (active >= 0) { e.preventDefault(); choose(active); } }
      else if (e.key === 'Escape') { closeList(); }
    });

    document.addEventListener('click', (e) => {
      if (!out.contains(e.target) && e.target !== input) closeList();
    });
  }

  // ========================================================================
  // "Check an address" — homebuyer environmental report (see /api/address-report)
  // ========================================================================
  // Privacy: the address is POSTed in the request body (never a URL), used to
  // fetch the report, and never persisted client-side either — we keep only the
  // returned report (coordinates + findings), not the typed address beyond the
  // input box. Clearing the input on close removes it.
  let _report = null;          // last report payload (for the reopen button)
  let _reportLayer = null;     // L.layerGroup holding the pin + 1/3/5-mile rings

  // Filename-safe "Environmental Report for <address>" for the print/PDF title.
  // Strips characters invalid in filenames, collapses whitespace, caps length.
  function _reportPrintTitle() {
    const addr = _report && _report.location && _report.location.matched_address;
    if (!addr) return null;
    const clean = String(addr)
      .replace(/[\/\\:*?"<>|]/g, ' ')       // characters invalid in filenames
      .replace(/[\x00-\x1f\x7f]/g, ' ')       // control characters
      .replace(/\s+/g, ' ')                  // collapse whitespace
      .trim()
      .slice(0, 120)                         // reasonable length cap
      .trim();
    return clean ? `Environmental Report for ${clean}` : null;
  }

  const _rEsc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

  // `prefill` seeds the address box (used by the place-search context banner's
  // "Check a specific address in <place>" action). It's a string prefix the user
  // then completes; a click event (from a plain button listener) is ignored.
  function openAddressModal(prefill) {
    hide($('report-modal'));
    hide($('report-reopen'));
    show($('address-modal'));
    const inp = $('address-input');
    const seed = typeof prefill === 'string' ? prefill : '';
    if (inp) {
      inp.value = seed;
      setTimeout(() => {
        inp.focus();
        // put the caret at the front so the user types their street number first
        if (seed) { try { inp.setSelectionRange(0, 0); } catch (e) { /* noop */ } }
      }, 30);
    }
    hide($('address-error'));
  }

  function setupAddressReport() {
    $('open-address').addEventListener('click', () => openAddressModal());
    const countyBtn = $('county-check-address');
    if (countyBtn) countyBtn.addEventListener('click', () => openAddressModal());
    $('address-close').addEventListener('click', () => hide($('address-modal')));
    $('address-modal').addEventListener('click', (e) => {
      if (e.target.id === 'address-modal') hide($('address-modal'));
    });
    $('address-form').addEventListener('submit', submitAddress);
    $('report-close').addEventListener('click', closeReport);
    $('report-modal').addEventListener('click', (e) => {
      if (e.target.id === 'report-modal') closeReport();
    });
    $('report-print').addEventListener('click', () => window.print());
    // Collapsible caveats (e.g. the heating-oil-tank blind-spot note) default to
    // collapsed on screen but must appear in the printed / saved PDF. Force any
    // <details> in the report open for printing, then restore screen state.
    const _printOpened = [];
    let _savedTitle = null;
    // The browser derives the default PDF/print filename from document.title, so
    // give it a meaningful name for the duration of the print only. The matched
    // address lives client-side already (in the rendered report); this is a local
    // save on the user's own machine and the title is restored on afterprint, so
    // the address never lingers in the tab — and it is still never stored,
    // logged, or placed in any URL server-side.
    window.addEventListener('beforeprint', () => {
      _printOpened.length = 0;
      const t = _reportPrintTitle();
      if (t) { _savedTitle = document.title; document.title = t; }
      const body = $('report-body');
      if (!body) return;
      body.querySelectorAll('details:not([open])').forEach((d) => {
        d.open = true; _printOpened.push(d);
      });
    });
    window.addEventListener('afterprint', () => {
      _printOpened.forEach((d) => { d.open = false; });
      _printOpened.length = 0;
      if (_savedTitle != null) { document.title = _savedTitle; _savedTitle = null; }
    });
    $('report-reopen').addEventListener('click', () => {
      if (_report) { show($('report-modal')); hide($('report-reopen')); }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      if (!$('address-modal').classList.contains('hidden')) hide($('address-modal'));
      // Fully dismiss the report (and its map graphics) whether it's showing or
      // minimised to the floating "View report" button.
      else if (!$('report-modal').classList.contains('hidden')
               || !$('report-reopen').classList.contains('hidden')) closeReport();
    });
    // Delegated "Show on map →" buttons inside the report.
    document.addEventListener('click', (e) => {
      const b = e.target.closest && e.target.closest('.rpt-focus');
      if (!b) return;
      e.preventDefault();
      focusFinding(b.getAttribute('data-layer'), b.getAttribute('data-id'),
        parseFloat(b.getAttribute('data-lat')), parseFloat(b.getAttribute('data-lng')));
    });
  }

  async function submitAddress(e) {
    e.preventDefault();
    const inp = $('address-input');
    const address = (inp.value || '').trim();
    const errEl = $('address-error');
    hide(errEl);
    if (address.length < 3) {
      errEl.textContent = 'Please enter a street address, city, and ZIP.';
      show(errEl); return;
    }
    const go = $('address-go');
    go.disabled = true; go.textContent = 'Generating…';
    loading(true);
    try {
      const res = await apiPost('/api/address-report', { address });
      if (!res.ok) {
        const msg = (res.data && res.data.message)
          || (res.status === 429 ? 'Too many lookups — please wait a few minutes.'
              : "Couldn't generate a report. Please try again.");
        errEl.textContent = msg; show(errEl);
        return;
      }
      const d = res.data;
      if (d.in_michigan === false) {
        errEl.textContent = d.message || 'That address is outside Michigan.';
        show(errEl);
        return;
      }
      _report = d;
      hide($('address-modal'));
      renderReport(d);
    } catch (err) {
      errEl.textContent = 'Network error — please try again.'; show(errEl);
    } finally {
      loading(false);
      go.disabled = false; go.textContent = 'Generate report';
    }
  }

  // ---- map: pin + 1/3/5-mile rings -------------------------------------------
  // A single persistent layer group holds the pin + rings. We clear it (not
  // recreate it) before each draw and remove it entirely on close, so nothing
  // ever stacks or ghosts.
  function _reportGroup() {
    if (!_reportLayer) _reportLayer = L.layerGroup();
    if (!state.map.hasLayer(_reportLayer)) _reportLayer.addTo(state.map);
    return _reportLayer;
  }

  function clearReportGraphics() {
    if (_reportLayer) {
      _reportLayer.clearLayers();
      state.map.removeLayer(_reportLayer);
      _reportLayer = null;
    }
  }

  function drawReportMap(loc) {
    const g = _reportGroup();
    g.clearLayers();                                 // wipe any prior pin/rings
    const ringColors = ['#f85149', '#e8873c', '#d9b458'];
    [5, 3, 1].forEach((mi) => {
      L.circle([loc.lat, loc.lng], {
        radius: mi * 1609.34, color: ringColors[[5, 3, 1].indexOf(mi)],
        weight: 1.4, opacity: 0.8, fill: false, dashArray: '5 5',
      }).bindTooltip(`${mi} mi`, { permanent: false }).addTo(g);
    });
    L.marker([loc.lat, loc.lng], {
      icon: L.divIcon({ className: 'report-pin-icon',
        html: '<div class="report-pin">📍</div>', iconSize: [30, 30], iconAnchor: [15, 30] }),
      zIndexOffset: 1000,
    }).addTo(g);
    const bounds = L.latLng(loc.lat, loc.lng).toBounds(11000);   // ~5 mi + margin
    state.map.fitBounds(bounds, { padding: [40, 40], maxZoom: 12 });
  }

  // Fully dismiss the report: hide the modal + floating button, remove the pin
  // and rings from the map, and reset the report state. The "Show on map →"
  // buttons only open existing overlay popups (they add no separate graphics),
  // so there is nothing extra to clean up beyond closing any open popup.
  function closeReport() {
    hide($('report-modal'));
    hide($('report-reopen'));
    clearReportGraphics();
    if (state.map && state.map.closePopup) state.map.closePopup();
    _report = null;
  }

  // ---- focus a finding: enable its layer, fly, open its popup ----------------
  const _FOCUS = {
    contamination: { cb: 'contam-sites', grp: () => state.contam.markers },
    tri: { cb: 'tri-sites', grp: () => state.tri.markers,
           byId: (id) => state.tri.markerById && state.tri.markerById.get(id) },
    // ECHO: enable the layer + the SNC and Violation-Identified sub-slices (the
    // report only lists facilities in those slices), then open the nearest marker.
    echo: { cb: 'echo-sites', grp: () => state.echo.layer,
            subCbs: ['echo-f-snc', 'echo-f-violation'] },
    landfill: { cb: 'landfill-sites', grp: () => state.landfill.markers },
    water: { cb: 'wq-sites', grp: () => state.water.sitesLayer },
    // FracFocus: enabling the toggle lazy-loads + renders the ◆ markers, then
    // focusFinding opens the nearest one (no per-well id lookup — matched by latlng).
    fracfocus: { cb: 'fracfocus-sites', grp: () => state.fracfocus.layer },
    golf: { cb: 'golf-sites', grp: () => state.golf.markers },
    spraying: { cb: 'spraying-programs', grp: () => state.spraying.markers },
    coal_ash: { cb: 'coal-ash-sites', grp: () => state.coalAsh.markers },
    pfas: { cb: 'pfas-sites', grp: () => state.pfas.markers },
    pfas_water: { cb: 'pfas-sites', grp: () => state.pfas.markers },
    // UST: enabling the layer loads open-leaking; ust_other needs the closed &
    // licensed categories toggled on so their (lazy) markers exist to open.
    ust_open: { cb: 'ust-sites', grp: () => state.ust.markers },
    ust_other: { cb: 'ust-sites', grp: () => state.ust.markers,
                 subCbs: ['ust-f-leaking_closed', 'ust-f-licensed'] },
    part201: { cb: 'part201-sites', grp: () => state.part201.layer },
  };

  function _openInGroup(group, lat, lng) {
    if (!group || !group.eachLayer) return false;
    let best = null, bd = Infinity;
    group.eachLayer((m) => {
      const ll = m.getLatLng ? m.getLatLng()
        : (m.getBounds ? m.getBounds().getCenter() : null);
      if (!ll) return;
      const d = state.map.distance(ll, [lat, lng]);
      if (d < bd) { bd = d; best = m; }
    });
    if (best && bd < 150) {
      if (group.zoomToShowLayer) group.zoomToShowLayer(best, () => best.openPopup());
      else best.openPopup();
      return true;
    }
    return false;
  }

  async function focusFinding(layer, id, lat, lng) {
    const cfg = _FOCUS[layer];
    hide($('report-modal'));
    if (_report) show($('report-reopen'));
    if (!cfg || Number.isNaN(lat)) return;
    const cb = $(cfg.cb);
    if (cb && !cb.checked) { cb.checked = true; cb.dispatchEvent(new Event('change', { bubbles: true })); }
    for (const subId of (cfg.subCbs || [])) {
      const sub = $(subId);
      if (sub && !sub.checked) { sub.checked = true; sub.dispatchEvent(new Event('change', { bubbles: true })); }
    }
    // give the layer a moment to fetch + render its markers (lazy categories too)
    await new Promise((r) => setTimeout(r, cfg.subCbs ? 1100 : 650));
    state.map.setView([lat, lng], Math.max(state.map.getZoom(), 13));
    const direct = cfg.byId && id ? cfg.byId(id) : null;
    if (direct) {
      const grp = cfg.grp && cfg.grp();
      if (grp && grp.zoomToShowLayer) grp.zoomToShowLayer(direct, () => direct.openPopup());
      else direct.openPopup();
      return;
    }
    if (!_openInGroup(cfg.grp && cfg.grp(), lat, lng)) {
      // couldn't match a specific marker; leave the map centered on the pin
      setTimeout(() => _openInGroup(cfg.grp && cfg.grp(), lat, lng), 500);
    }
  }

  // ---- report rendering ------------------------------------------------------
  const _SEV_LABEL = {
    exceeds_mcl: 'exceeds drinking-water MCL (human health)',
    exceeds_benchmark: 'exceeds aquatic-life benchmark (ecological)',
    detected: 'pesticides detected, within limits',
    tested_no_detect: 'tested, none detected',
    no_data: 'no results on record',
  };
  const _TREND = { up: '▲ rising', down: '▼ falling', flat: '▬ stable' };

  function _mi(d) { return (d == null) ? '—' : `${d} mi`; }

  function _ringChips(rings) {
    return `<span class="rpt-rings">`
      + [1, 3, 5].map((r) => `<span class="rpt-ring"><b>${rings[String(r)] || 0}</b> within ${r} mi</span>`).join('')
      + `</span>`;
  }

  function _focusBtn(it) {
    if (it.lat == null || it.lng == null) return '';
    return `<button type="button" class="rpt-focus" data-layer="${it.layer}"`
      + ` data-id="${_rEsc(it.id)}" data-lat="${it.lat}" data-lng="${it.lng}">Show on map →</button>`;
  }

  function _itemFigures(layer, it) {
    if (layer === 'contamination') {
      // Deleted-NPL status gets the glossary definition (gated via glossSpan)
      // so "Deleted" is never read as "clean" in the report either.
      const st = /delet/i.test(it.status || '')
        ? glossSpan(it.status, 'Deleted from NPL') : _rEsc(it.status || '');
      return `${it.npl ? '<span class="rpt-tag npl">NPL Superfund</span> ' : ''}`
        + `${st}${it.hrs_score ? ` · HRS ${it.hrs_score}` : ''}`;
    }
    if (layer === 'tri') {
      return `${it.latest_release_lbs != null ? `<b>${fmtLbs(it.latest_release_lbs)}</b> released`
        + `${it.latest_year ? ` (${it.latest_year})` : ''} · ${_TREND[it.trend] || ''}` : ''}`
        + `${it.sector ? ` · ${_rEsc(it.sector)}` : ''}`;
    }
    if (layer === 'echo') {
      const flags = [
        it.snc ? '<span class="rpt-tag gloss-term" style="background:#b91c1c;color:#fff" data-gloss="SNC" tabindex="0">SNC</span>' : '',
        it.hpv ? '<span class="rpt-tag gloss-term" style="background:#d97706;color:#0d1117" data-gloss="HPV" tabindex="0">CAA HPV</span>' : '',
      ].filter(Boolean).join(' ');
      const progs = (it.programs || [])
        .map((p) => `${glossSpan(p.label, _ECHO_LABEL_ACR[p.label] || p.label)}: ${glossSpan(p.status, p.status)}`
          + (p.label === 'Clean Water Act' ? echoCwaKindInline(p.status) : '')).join(' · ');
      const pen = echoFmtPenalty(it.total_penalties);
      const meta = [
        `Inspections (last 5 yrs): ${it.inspection_count != null ? it.inspection_count : '—'}`,
        it.date_last_inspection ? `Most recent inspection: ${_rEsc(it.date_last_inspection)}` : '',
        it.qtrs_with_nc != null ? `${it.qtrs_with_nc}/12 ${glossSpan('quarters in noncompliance', 'quarters in noncompliance')}` : '',
        `Penalties (last 5 yrs): ${it.penalty_count || 0}${pen ? ` · ${pen}` : ''}`,
        (it.formal_actions && it.formal_actions.length) ? `${glossSpan('Formal actions', 'formal action')}: ${it.formal_actions.join(' · ')}` : '',
      ].filter(Boolean).join(' · ');
      return `${flags ? flags + ' ' : ''}<b>${glossSpan(it.compliance_status || 'Status not reported', it.compliance_status || '')}</b>`
        + `${progs ? `<div class="rpt-echo-progs">${progs}</div>` : ''}`
        + `<div class="rpt-echo-meta">${meta}</div>`
        + (it.dfr_url ? `<div class="rpt-echo-dfr"><a href="${_rEsc(it.dfr_url)}" target="_blank" rel="noopener">EPA Detailed Facility Report →</a></div>` : '');
    }
    if (layer === 'part201') {
      const tag = it.not_assessed
        ? `<span class="rpt-tag" style="background:${P201_NA_COLOR};color:#0d1117">No determination recorded</span>`
        : `<span class="rpt-tag" style="background:${P201_COLOR};color:#0d1117">State cleanup site</span>`;
      const restr = (it.restrictions && it.restrictions.length)
        ? ` · <b>🔒 land use restriction on file</b>${it.restrictions[0].deed ? ` (deed ${_rEsc(it.restrictions[0].deed)})` : ''}` : '';
      return `${tag} <b>${_rEsc(it.risk_condition || 'no risk condition recorded')}</b>`
        + ` <span class="muted">(EGLE's wording, verbatim — a status, not a measurement)</span>`
        + `${it.contaminants ? `<div class="rpt-comps">EGLE lists: ${_rEsc(it.contaminants)}</div>` : ''}${restr}`;
    }
    if (layer === 'landfill') {
      return `${_rEsc(it.type_label || it.category || '')}${it.status ? ` · ${_rEsc(it.status)}` : ''}`;
    }
    if (layer === 'coal_ash') {
      const unlined = it.unlined ? ' <span class="rpt-tag" style="background:#f85149;color:#0d1117">⚠ unlined unit</span>' : '';
      return `${_rEsc(it.status_label || '')} · ${_rEsc(it.unit_type_label || '')}`
        + `${it.operator ? ` · ${_rEsc(it.operator)}` : ''}${unlined}`;
    }
    if (layer === 'water') {
      const comps = (it.top_compounds || []).map((c) => chemLink(c)).join(', ');
      return `<span class="rpt-sev sev-${it.severity}">${_SEV_LABEL[it.severity] || it.severity}</span>`
        + `${it.mcl_exceedances ? ` · ${it.mcl_exceedances} MCL exceedance(s)` : ''}`
        + `${it.benchmark_exceedances ? ` · ${it.benchmark_exceedances} benchmark exceedance(s)` : ''}`
        + `${comps ? `<div class="rpt-comps">detected: ${comps}</div>` : ''}`;
    }
    if (layer === 'golf') {
      return `${_rEsc(it.ownership_class === 'municipal' ? 'public/municipal'
        : it.ownership_class || '')}${it.acres ? ` · ~${Math.round(it.acres)} acres` : ''}`
        + ` · <span class="muted">turf-pesticide land use</span>`;
    }
    if (layer === 'pfas') {
      const tag = it.kind === 'aoi'
        ? '<span class="rpt-tag" style="background:#e8873c;color:#0d1117">Area of Interest</span>'
        : '<span class="rpt-tag" style="background:#c62f34;color:#fff">Confirmed site</span>';
      const wells = it.residential_wells
        ? ` · residential wells sampled: <b>${_rEsc(it.residential_wells)}</b>` : '';
      return `${tag}${it.site_type ? ' ' + _rEsc(it.site_type) : ''}${wells}`;
    }
    if (layer === 'pfas_water') {
      const det = it.detected || {};
      const key = det.PFOS != null ? `PFOS ${det.PFOS} ppt` : (it.max_ppt != null ? `max ${it.max_ppt} ppt` : '');
      return `${_rEsc(it.waterbody || 'surface water')}${key ? ` · <b>${key}</b>` : ''}`
        + `${it.sample_date ? ` <span class="muted">(${_rEsc(it.sample_date)})</span>` : ''}`;
    }
    if (layer === 'ust_open') {
      const plain = _ustClassPlain(it.classification);
      const cls = it.classification
        ? ` · <b>${_rEsc(it.classification)}</b>${plain ? ` <span class="muted">(${_rEsc(plain)})</span>` : ''}` : '';
      const rel = it.open_release ? ` · ${it.open_release} open release${it.open_release > 1 ? 's' : ''}` : '';
      const approx = it.address_matched ? ' <span class="muted">(approx. location)</span>' : '';
      return `<span class="rpt-tag" style="background:#c62f34;color:#fff">Open leaking release</span>`
        + `${_rEsc(it.address || '')}${rel}${cls}${approx}`;
    }
    if (layer === 'ust_other') {
      const isClosed = it.category === 'leaking_closed';
      const tag = isClosed
        ? '<span class="rpt-tag" style="background:#c9973b;color:#0d1117">Closed / remediated release</span>'
        : '<span class="rpt-tag" style="background:#7f8b99;color:#0d1117">Licensed tank (no release)</span>';
      const approx = it.address_matched ? ' <span class="muted">(approx. location)</span>' : '';
      return `${tag}${_rEsc(it.address || '')}${approx}`;
    }
    return '';
  }

  function _nearBlock(key, label, icon, block, emptyNote) {
    if (!block) return '';
    const items = block.within || [];
    let body;
    if (items.length) {
      body = `<ul class="rpt-list">` + items.map((it) =>
        `<li><div class="rpt-item-h"><span class="rpt-item-name">${_rEsc(it.name)}</span>`
        + `<span class="rpt-dist">${it.distance_mi} mi ${it.direction || ''}</span></div>`
        + `<div class="rpt-item-fig">${_itemFigures(key, it)}</div>${_focusBtn(it)}</li>`).join('') + `</ul>`;
    } else if (block.nearest) {
      const n = block.nearest;
      body = `<p class="rpt-none">${emptyNote} Nearest is <b>${_rEsc(n.name)}</b>, `
        + `${n.distance_mi} mi ${n.direction || ''} away. `
        + `<span class="rpt-figinline">${_itemFigures(key, n)}</span> ${_focusBtn(n)}</p>`;
    } else {
      body = `<p class="rpt-none">None mapped in Michigan for this layer.</p>`;
    }
    return `<div class="rpt-layer"><div class="rpt-layer-h"><span>${icon} ${label}</span>`
      + `${_ringChips(block.rings)}</div>${body}</div>`;
  }

  // Required framing for the Part 201 section: these are the state's own
  // cleanup-status records (not measurements), EGLE's completeness caveat in
  // EGLE's words, and the capped-not-removed reality behind restrictions.
  function _p201ReportNote(block) {
    if (!block) return '';
    const hasAny = (block.within && block.within.length) || block.nearest;
    return `<details class="rpt-ustnote"${hasAny ? ' open' : ''}>
      <summary><span class="rpt-ustnote-tag">How to read this</span> About Michigan's Part 201 cleanup list</summary>
      <div class="rpt-ustnote-body">
        <p>These are sites in EGLE's <b>Part 201</b> inventory — Michigan's state contaminated-sites program. A listing is a <b>cleanup-status record, not a measurement</b>: the "risk condition" shown is EGLE's own wording about where the site stands administratively, and it must not be ranked against TRI release amounts, ECHO violations, or measured air and water data.</p>
        <ul>
          <li>Under the 1995 Part 201 amendments, cleanups can meet criteria by <b>capping or restricting contamination in place</b> rather than removing it. Where a 🔒 <b>land use restriction</b> is noted, a deed instrument limits how the parcel may be used — contamination may lawfully remain under it.</li>
          <li>Some sites show <b>no determination</b> ("Inadequate Data to Assign Risk", "Contact Lead Division", "Risks Not Determined") — that means EGLE has not stated a risk condition, not that the site is fine.</li>
          <li><b>EGLE's own caveat, in their words:</b> this layer "does not include all of the facilities that are subject to regulation under Part 201 because owners are not required to inform EGLE about the facilities and can pursue cleanup independently." <b>Absence from this list proves nothing about a property.</b></li>
        </ul>
        <p class="rpt-note muted small">Source: Michigan EGLE Part 201 Environmental Contamination Sites open data. Per-site documents: EGLE RIDE (search by SiteID).</p>
      </div>
    </details>`;
  }

  // Required framing for the ECHO section: what the list is, that violations are
  // ALLEGED (not adjudicated), the trailing-12-quarter window, the ~3-month lag,
  // and the big blind spot — most facilities are never inspected, so "no
  // violations" can just mean "never looked at". Qualitative only; no score.
  function _echoReportNote(block) {
    if (!block) return '';
    const hasAny = (block.within && block.within.length) || block.nearest;
    return `<details class="rpt-ustnote"${hasAny ? ' open' : ''}>
      <summary><span class="rpt-ustnote-tag">How to read this</span> About the EPA ECHO enforcement data</summary>
      <div class="rpt-ustnote-body">
        <p>This lists only facilities with a <b>current violation determination</b> in EPA's ECHO system — Significant Violation / Significant Noncompliance (SNC) / High Priority Violator (HPV), or "Violation Identified". The other ~79,000 routine regulated Michigan facilities with no current violation are not listed here.</p>
        <ul>
          <li>These are <b>alleged</b> violations reflecting EPA or state determinations — <b>not final legal adjudications</b>.</li>
          <li>Compliance status covers the <b>trailing 12 federal fiscal quarters</b> (~3 years), and ECHO can <b>lag the source databases by up to three months</b>.</li>
          <li><b>76,294 of 81,934</b> Michigan facilities have <b>no recorded inspections in the last five years</b>. A nearby facility showing no violations may simply <b>never have been inspected</b> — absence of a violation here is not evidence of compliance.</li>
          <li>"Inspections (last 5 yrs)" and "Most recent inspection" are <b>different time windows</b>; penalties shown are a <b>trailing 5-year</b> total (assessed/final monetary penalties only).</li>
        </ul>
        <p class="rpt-note muted small">Source: EPA ECHO (Enforcement &amp; Compliance History Online). Alleged violations — EPA/state determinations, not final adjudications.</p>
      </div>
    </details>`;
  }

  // Plain-language explainer for the UST section of the report: what a leaking
  // release nearby actually means, the vapor-intrusion pathway (the one people
  // don't know about), and concrete next steps — framed as "what this is and what
  // to ask about", not alarmist. Expanded by default when an OPEN release is
  // mapped nearby; collapsed context otherwise.
  function _ustReportNote(near) {
    const open = near && near.ust_open;
    const other = near && near.ust_other;
    const hasOpen = !!(open && open.within && open.within.length);
    const hasAny = hasOpen || (open && open.nearest)
      || (other && ((other.within && other.within.length) || other.nearest));
    if (!hasAny) return '';
    const head = hasOpen
      ? 'A leaking storage-tank release is mapped near this address — here’s what that means'
      : 'About the storage tanks near this address';
    return `<details class="rpt-ustnote"${hasOpen ? ' open' : ''}>
      <summary><span class="rpt-ustnote-tag">${hasOpen ? 'Worth understanding' : 'Context'}</span> ${head}</summary>
      <div class="rpt-ustnote-body">
        <p>${hasOpen
          ? 'An <b>open</b> release means a buried fuel tank leaked and cleanup is <b>not finished</b>. '
            + 'Underground tanks are common at gas stations, auto shops, and industrial sites — when one '
            + 'leaks, petroleum enters the soil and can spread through groundwater.'
          : 'These are buried fuel tanks. A <b>closed</b> release leaked in the past and the state agreed '
            + 'cleanup criteria were met (though some sites close with residual contamination left under '
            + 'restrictions); a <b>licensed</b> tank has no reported leak.'}</p>
        <p><b>Why proximity matters — vapor intrusion.</b> Beyond drinking water, petroleum `
      + `<span data-gloss="vapor intrusion">vapors</span> can rise through soil into the basements and `
      + `crawlspaces of nearby buildings and affect indoor air — <b>even if the home is on municipal `
      + `water and no one touches the soil</b>. That is why a leaking release close to a property is worth `
      + `understanding, not just a private-well concern.</p>
        ${_ustContaminantsHtml()}
        <p class="rpt-ustnote-do"><b>What you can do:</b></p>
        <ul class="rpt-ustnote-actions">
          <li>Ask whether a <b>vapor intrusion</b> assessment has been done for the property or the release site.</li>
          <li>If the home is on a <b>private well</b>, ask about — or arrange — water testing for petroleum compounds like ${chemLink('Benzene')} and ${chemLink('MTBE')}.</li>
          <li>Consult an <b>environmental professional</b> for a property-specific evaluation — this map shows the release location, not the conditions at any one house.</li>
        </ul>
        <p class="rpt-note muted small">Source: Michigan EGLE. Distances are straight-line from the geocoded point; the actual plume direction and extent depend on site-specific geology and groundwater flow.</p>
      </div>
    </details>`;
  }

  // Prominent blind-spot caveat for the UST section: EGLE's tank data covers
  // REGULATED commercial tanks only. Unregistered residential heating-oil tanks
  // (buried in the yard or aboveground in a basement) were never required to be
  // registered, so a clean UST result above does NOT mean there is no tank on
  // this parcel. Always shown, precisely because empty UST findings are when the
  // wrong conclusion is easiest to draw. Collapsible on screen; forced open for
  // print/PDF via the beforeprint handler.
  function _heatingOilTankNote() {
    return `<details class="rpt-oiltank">
      <summary><span class="rpt-oiltank-tag">Data blind spot</span> `
      + `Residential heating-oil tanks are <b>not</b> in this data — a clean result above doesn't rule one out</summary>
      <div class="rpt-oiltank-body">
        <p><b>What the data can't see.</b> The storage-tank findings above come from EGLE's dataset of `
      + `<em>regulated commercial</em> tanks. Residential home-heating-oil tanks — whether buried in the yard `
      + `or sitting aboveground in a basement — generally were never required to be registered or regulated, `
      + `so they don't appear in that dataset or anywhere else in this app. <b>Seeing no tanks nearby does not `
      + `mean there is no tank on this property</b> — the most likely buried tank on a given parcel is exactly `
      + `the kind this data can't show.</p>
        <p><b>Why it matters.</b> Heating oil was common in Michigan homes built before natural-gas service `
      + `expanded, especially pre-1970s construction. When homes converted to gas, buried tanks were often `
      + `<b>abandoned in place</b> rather than removed — and over the decades they can corrode and leak. `
      + `Cleaning up a leaking residential tank can be expensive, and it is typically <b>not covered by a `
      + `standard homeowner's insurance policy</b>.</p>
        <p><b>What you can actually do:</b></p>
        <ul class="rpt-oiltank-actions">
          <li><b>Ask the seller directly</b> whether the property ever had — or still has — a heating-oil tank, `
      + `and whether one was removed or abandoned in place (ask for documentation if so).</li>
          <li><b>Look for physical signs:</b> a fill pipe or vent pipe poking out of the ground or an exterior `
      + `wall; capped or unexplained copper/steel lines in the basement; an unexplained patched or sunken area `
      + `in the yard; or an old furnace that was converted from oil.</li>
          <li><b>Consider a tank sweep.</b> Surveying a property for buried tanks with metal detection or `
      + `ground-penetrating radar is a standard service — environmental contractors, and some home inspectors, `
      + `offer it, and it can find a tank before you buy.</li>
          <li><b>Check the age of the home.</b> Risk tracks with pre-natural-gas-era construction, so older `
      + `houses warrant a closer look.</li>
        </ul>
        <p class="rpt-oiltank-src">Michigan guidance: `
      + `<a href="https://www.michigan.gov/egle/faqs/land-and-property/storage-tanks" target="_blank" rel="noopener">EGLE — FAQ: Home Heating Oil Tanks</a> `
      + `(see also EGLE's <a href="https://www.michigan.gov/egle/-/media/Project/Websites/egle/Documents/Programs/RRD/LUST/home-heating-oil-tank-brochure.pdf" target="_blank" rel="noopener">Home Heating Oil Tanks regulatory guide</a>).</p>
      </div>
    </details>`;
  }

  function _sprayingBlock(list) {
    if (!list || !list.length) {
      return `<div class="rpt-layer"><div class="rpt-layer-h"><span>🚁 Spraying programs</span></div>`
        + `<p class="rpt-none">No organized spraying programs are documented covering this area. `
        + `(Private agricultural spraying is not in any public directory.)</p></div>`;
    }
    const body = `<ul class="rpt-list">` + list.map((p) =>
      `<li><div class="rpt-item-h"><span class="rpt-item-name">${_rEsc(p.name)}</span>`
      + `<span class="rpt-dist">${p.scope === 'statewide' ? 'statewide'
        : (p.distance_mi != null ? `${p.distance_mi} mi ${p.direction || ''}` : _rEsc(p.area || ''))}</span></div>`
      + `<div class="rpt-item-fig">${_rEsc(p.area || '')}${p.url
        ? ` · <a href="${_rEsc(p.url)}" target="_blank" rel="noopener">details →</a>` : ''}</div></li>`).join('') + `</ul>`;
    return `<div class="rpt-layer"><div class="rpt-layer-h"><span>🚁 Spraying programs</span></div>`
      + `<p class="rpt-note">A directory of organized programs whose coverage includes this area — `
      + `not a live spray-date feed, and not a complete record of all spraying.</p>${body}</div>`;
  }

  function _countyContextHtml(ctx, county) {
    const p = ctx.pesticide || {};
    const rows = [];
    rows.push(`<div class="rpt-cc"><span class="k">Agricultural pesticide use (${ctx.pesticide_year || 'latest'})</span>`
      + `<span class="v">${p.total_lbs != null ? `${p.total_lbs.toLocaleString()} lbs` : 'n/a'}`
      + `${p.per_acre_lbs != null ? ` · ${p.per_acre_lbs} lbs/cropland acre` : ''}`
      + `${p.statewide_rank ? ` · rank #${p.statewide_rank} of ${p.counties_ranked}` : ''}</span>`
      + `<div class="rpt-cc-note muted small">${_rEsc(p.note || '')}</div></div>`);
    const dn = ctx.density || {};
    rows.push(`<div class="rpt-cc"><span class="k">Documented sites in county</span>`
      + `<span class="v">${dn.contamination_sites || 0} contamination (${dn.npl_sites || 0} Superfund NPL) · `
      + `${dn.landfills || 0} landfills (${dn.hazardous_landfills || 0} hazardous) · `
      + `${dn.tri_facilities || 0} TRI facilities${dn.tri_total_lbs != null
        ? `, ${fmtLbs(dn.tri_total_lbs)} released ${dn.tri_year || ''}` : ''}</span></div>`);
    return `<div class="rpt-section rpt-county"><h3>County-wide context `
      + `<span class="rpt-h-note">describes all of ${_rEsc(county)} County — NOT this specific address</span></h3>`
      + rows.join('') + `</div>`;
  }

  function _monitoringHtml(m) {
    let html = `<div class="rpt-cov">`;
    if (m.warning) html += `<div class="rpt-warn">⚠ ${_rEsc(m.warning)}</div>`;
    html += `<div class="rpt-cov-title">Monitoring coverage <span class="muted small">— how well-documented this area is</span></div>`;
    html += `<ul class="rpt-cov-list">`
      + `<li>Nearest water-monitoring site: <b>${_mi(m.nearest_water_site_mi)}</b>`
      + `${m.nearest_water_site_name ? ` (${_rEsc(m.nearest_water_site_name)})` : ''} · ${m.county_water_sites} in county</li>`
      + `<li>Nearest mapped contamination site: <b>${_mi(m.nearest_contamination_mi)}</b> · `
      + `nearest landfill: <b>${_mi(m.nearest_landfill_mi)}</b></li>`
      + `<li>County has TRI-reporting industrial facilities: <b>${m.county_has_tri ? 'yes' : 'no'}</b></li>`
      + `</ul>`;
    if (m.notes && m.notes.length) {
      html += `<ul class="rpt-cov-notes">` + m.notes.map((n) => `<li>${_rEsc(n)}</li>`).join('') + `</ul>`;
    }
    return html + `</div>`;
  }

  function _downwindHtml(dw) {
    if (!dw) return '';
    let body;
    if (dw.upwind && dw.upwind.length) {
      body = `<p>Prevailing growing-season (Apr–Sep) winds are from the <b>${dw.prevailing_from}</b>, `
        + `placing this address <b>downwind</b> of:</p><ul class="rpt-list">`
        + dw.upwind.map((u) => `<li><div class="rpt-item-h"><span class="rpt-item-name">${_rEsc(u.name)}</span>`
          + `<span class="rpt-dist">${u.distance_mi} mi</span></div>${_focusBtn(u)}</li>`).join('') + `</ul>`;
    } else {
      body = `<p>Prevailing growing-season winds are from the <b>${dw.prevailing_from}</b>. `
        + `No mapped TRI facilities or landfills within 5 miles sit directly upwind.</p>`;
    }
    return `<div class="rpt-section rpt-downwind"><h3>Downwind check</h3>${body}`
      + `<p class="rpt-note muted small">${_rEsc(dw.note)} Nearest wind station: `
      + `${_rEsc(dw.station || '')}${dw.station_mi != null ? ` (${dw.station_mi} mi)` : ''}.</p></div>`;
  }

  // Air toxics section of the homebuyer report. Framed hard as AREA-LEVEL context
  // with EPA's screening caveats up top — never a property-specific finding.
  function _airToxicsReportHtml(a) {
    if (!a) return '';
    const vs = a.vs_mi_pct;
    const vsTxt = vs != null
      ? `${Math.abs(vs)}% ${vs >= 0 ? 'above' : 'below'} the Michigan average` : '';
    const bars = (a.sources || []).map((s) => {   // all eight categories
      const pctTxt = (s.pct < 1 && s.risk > 0) ? '<1%' : s.pct + '%';
      const lbl = s.gloss
        ? `<span class="gloss-term" data-gloss="${_rEsc(s.gloss)}" tabindex="0">${_rEsc(s.label)}</span>`
        : _rEsc(s.label);
      return `<div class="atx-bar"><span class="atx-bar-l">${lbl}</span>`
        + `<span class="atx-bar-t"><span style="width:${s.pct}%;background:${s.color || '#8a94a3'}"></span></span>`
        + `<span class="atx-bar-v">${pctTxt}</span></div>`;
    }).join('');
    const polls = (a.pollutants || []).slice(0, 5).map((p) => chemLink(p[0])).join(', ');
    const caveats = (a.caveats || []).map((c) => `<li>${_rEsc(c)}</li>`).join('');
    const fmtHi = (v) => (v == null) ? '—' : v === 0 ? '0' : (v < 0.01 ? '<0.01' : v.toFixed(2));
    const hiRows = (a.hazard || []).map((h) =>
      `<div class="atx-hi-row"><span class="atx-hi-l">${_rEsc(h.label)}</span>`
      + `<span class="atx-hi-v">${fmtHi(h.value)}</span></div>`).join('');
    const hiBlock = (a.hazard && a.hazard.length) ? `<div class="atx-hi">
      <div class="atx-hi-head">Noncancer <span class="gloss-term" data-gloss="hazard index" tabindex="0">hazard index</span> <span class="muted">— modeled, by organ system</span></div>
      <div class="atx-hi-rows">${hiRows}</div>
      ${a.hazard_note ? `<div class="atx-hi-note">${_rEsc(a.hazard_note)}</div>` : ''}</div>` : '';
    return `<div class="rpt-section rpt-airtox">
      <h3>Modeled air toxics risk <span class="rpt-h-note">area-level screening estimate — NOT a measurement at this address</span></h3>
      <div class="rpt-warn">⚠ This is a <b>modeled screening estimate</b> for the surrounding census tract, <b>not measured air</b> at this property. EPA designed it to identify areas for further study, <b>not</b> to determine risk at a specific home or school. It assumes 70 years of continuous <b>outdoor</b> exposure; indoor air, where people spend most of their time, is not included. It is distinct from measured AQS monitor concentrations and CAMD stack emissions and is never ranked against them.</div>
      <div class="rpt-airtox-fig"><b>${a.total_risk}</b> in a million${vsTxt ? ` <span class="rpt-vs ${vs >= 0 ? 'hi' : 'lo'}">${vsTxt}</span>` : ''}</div>
      <p class="muted small">Census tract ${_rEsc(a.tract_geoid)} · Michigan average ${a.mi_avg} · national average ${a.national_avg}. ${_rEsc(a.assessment)}.</p>
      ${a.dominant ? `<p>Risk here is modeled as driven mostly by <b>${_rEsc(a.dominant.label)}</b> (${a.dominant.pct}% of the total)${_atxDriverClause(a.dominant.key)}.</p>` : ''}
      <div class="atx-share-note">${ATX_SHARE_NOTE}</div>
      <div class="atx-bars">${bars}</div>
      ${polls ? `<p class="small"><span class="muted">Top modeled pollutants:</span> ${polls}</p>` : ''}
      ${hiBlock}
      <ul class="rpt-airtox-caveats">${caveats}</ul>
      <p class="rpt-note muted small">EPA cautions against comparing across assessment years (methods change), so this reflects one assessment, not a trend. Source: EPA AirToxScreen.</p>
    </div>`;
  }

  function renderReport(d) {
    const loc = d.location;
    const r = d.rating;
    const catOrder = [['contamination', 'Contamination'], ['industrial', 'Industrial (TRI)'],
      ['waste', 'Waste / landfills'], ['water', 'Water'], ['pesticides', 'Agric. pesticides']];
    const cats = catOrder.map(([k, lbl]) => {
      const c = r.categories[k];
      return `<div class="rpt-cat band-${c.band}"><span class="rpt-cat-lbl">${lbl}</span>`
        + `<span class="rpt-cat-band">${c.label}</span></div>`;
    }).join('');

    const near = d.near;
    const nearHtml =
      _nearBlock('contamination', 'Contamination / Superfund sites', '☣', near.contamination,
        'No contamination sites within 5 miles.')
      + _nearBlock('part201', 'State cleanup sites (EGLE Part 201)', '🏚', near.part201,
        'No EGLE Part 201 sites within 5 miles.')
      + _p201ReportNote(near.part201)
      + _nearBlock('tri', 'TRI industrial facilities', '🏭', near.tri,
        'No TRI facilities within 5 miles.')
      + _nearBlock('echo', 'EPA enforcement & compliance (ECHO)', '⚖', near.echo,
        'No facilities with a current EPA/state violation determination within 5 miles.')
      + _echoReportNote(near.echo)
      + _nearBlock('landfill', 'Landfills & waste facilities', '🗑', near.landfill,
        'No active landfills within 5 miles.')
      + _nearBlock('coal_ash', 'Coal ash (CCR) sites', '⚫', near.coal_ash,
        'No coal ash (coal combustion residuals) sites within 5 miles.')
      + _nearBlock('water', 'Water monitoring sites', '💧', near.water,
        'No water-monitoring sites within 5 miles.')
      + _nearBlock('ust_open', 'Leaking storage tanks — OPEN releases', '⚠', near.ust_open,
        'No open leaking underground storage-tank releases within 5 miles.')
      + _nearBlock('ust_other', 'Other storage tanks (closed releases & licensed)', '⛽', near.ust_other,
        'No closed-release or licensed storage tanks within 5 miles.')
      + _ustReportNote(near)
      + _heatingOilTankNote()
      + _nearBlock('pfas', 'PFAS sites & Areas of Interest', '⚠', near.pfas,
        'No PFAS sites or Areas of Interest within 5 miles — but investigation is ongoing, so this does not mean absence of PFAS.')
      + _nearBlock('pfas_water', 'PFAS surface-water sampling', '💧', near.pfas_water,
        'No PFAS surface-water sampling within 5 miles.')
      + _nearBlock('golf', 'Golf courses (turf pesticide use)', '⛳', near.golf,
        'No golf courses within 5 miles.')
      + _sprayingBlock(near.spraying);

    const html =
      `<div class="rpt">
        <div class="rpt-head">
          <h2 id="report-title">Environmental report</h2>
          <div class="rpt-addr">${_rEsc(loc.matched_address || '')}</div>
          <div class="rpt-sub">${_rEsc(loc.county || '')} County · geocoded via ${_rEsc(loc.geocoder || '')} · ${_rEsc(d.generated || '')}</div>
        </div>

        <div class="rpt-rating band-${r.overall}">
          <div class="rpt-rating-top">Overall: <b>${_rEsc(r.overall_label)}</b></div>
          <div class="rpt-rating-adj">${_rEsc(r.adjacent_note)}</div>
        </div>
        <div class="rpt-catgrid">${cats}</div>

        ${_monitoringHtml(d.monitoring)}

        <div class="rpt-section">
          <h3>Near this address <span class="rpt-h-note">measured straight-line distances from the geocoded point</span></h3>
          ${nearHtml}
        </div>

        ${_downwindHtml(d.downwind)}

        ${_airToxicsReportHtml(d.air_toxics)}

        ${_countyContextHtml(d.county_context, loc.county)}

        <div class="rpt-disc">
          <h3>Important limitations</h3>
          <ul>${(d.disclaimers || []).map((x) => `<li>${_rEsc(x)}</li>`).join('')}</ul>
        </div>
        <div class="rpt-src">
          <h4>Data sources</h4>
          <ul>${(d.sources || []).map((x) => `<li>${_rEsc(x)}</li>`).join('')}</ul>
        </div>
      </div>`;

    $('report-body').innerHTML = html;
    $('report-body').scrollTop = 0;
    hide($('report-reopen'));
    show($('report-modal'));
    drawReportMap(loc);
  }

  // ---------- sources modal ----------
  function openSources() {
    // "Data current as of" banner — the most recent successful refresh.
    const asOf = state.meta.data_current_as_of;
    const banner = $('sources-asof');
    if (banner) {
      banner.textContent = asOf
        ? `Data current as of ${asOf.slice(0, 10)}`
        : 'Data has not been refreshed yet — run refresh_data.py to populate freshness.';
    }

    const tbl = $('sources-table');
    tbl.innerHTML =
      '<tr><th>Source</th><th>Status</th><th>Coverage</th><th>Rows</th>' +
      '<th>Last updated</th><th>Notes</th></tr>';
    for (const s of state.meta.data_sources) {
      const tr = document.createElement('tr');
      // Coverage window (from the refreshed data), e.g. "2018–2022".
      const cov = s.coverage_start
        ? (s.coverage_end && s.coverage_end !== s.coverage_start
            ? `${s.coverage_start}–${s.coverage_end}`
            : s.coverage_start)
        : '';
      // Prefer last_success (a real refresh) over last_updated for the date.
      const updated = (s.last_success || s.last_updated || '').slice(0, 10);
      const staleTag = s.stale
        ? ' <span class="stale-flag" title="Older than its expected refresh '
          + 'interval — data may be out of date">stale</span>'
        : '';
      const failTag = s.refresh_status === 'failed'
        ? ' <span class="stale-flag" title="Last refresh attempt failed; '
          + 'showing the last good data">refresh failed</span>'
        : '';
      tr.innerHTML = `
        <td><a href="${s.url}" target="_blank" rel="noopener">${s.title}</a></td>
        <td><span class="status status-${s.status}">${s.status}</span></td>
        <td class="muted small">${cov}</td>
        <td>${(s.rows_loaded || 0).toLocaleString()}</td>
        <td class="muted small">${updated}${staleTag}${failTag}</td>
        <td class="small">${s.notes || ''}</td>`;
      tbl.appendChild(tr);
    }
    show($('sources-modal'));
  }

  // Activate one of the top-level views. Central so both button clicks, #hash
  // deep links, and boot-time restoration go through the same path.
  const VIEWS = ['map'];
  function switchView(v, updateHash) {
    if (!VIEWS.includes(v)) v = 'map';
    // Leaving the map view — dismiss any open mobile bottom sheets.
    document.body.classList.remove('m-layers-open', 'm-detail-open');
    document.querySelectorAll('#view-switch button').forEach((x) =>
      x.classList.toggle('active', x.dataset.view === v));
    VIEWS.forEach((name) =>
      $('view-' + name).classList.toggle('hidden', name !== v));
    if (state.map) state.map.invalidateSize();
    if (updateHash) {
      try { history.replaceState(null, '', v === 'map' ? '#' : '#' + v); } catch (e) {}
    }
  }

  // ---------- driver ----------
  async function refreshAll() {
    await Promise.all([refreshChoropleth(), refreshStatewide()]);
    // If the user has the water-quality "match main" checkbox on, the
    // water overlays follow whatever compound the main map is filtered to.
    if (state.water.matchMain) refreshAllWaterLayers();
  }

  // ===================== Shareable "view state" deep links =====================
  // "Share this view" captures the current map view — the active choropleth, which
  // overlays (and sub-layers, e.g. PFAS Sites vs hexbins) are on, the map center +
  // zoom, and the active layer's compound / metric / year — as a compact URL with
  // short keys, and copies it to the clipboard. Opening that URL reproduces the
  // view. It encodes VIEW STATE ONLY (layers / location / zoom); it never includes
  // any address typed into the homebuyer report — that is POSTed and never put in a
  // URL (see submitAddress), and this code reads no address input.
  //
  // Each layer: { c: short code, cb: checkbox id, def?: default-on sub letters,
  //               subs?: [[letter, checkbox id], ...] }. A layer with sub-filters
  // encodes them as "code-<onLetters>" only when they deviate from `def` (keeps the
  // URL short). Codes are 2-3 chars so a full multi-layer link stays compact.
  const SHARE_LAYERS = [
    { c: 'wqs', cb: 'wq-sites' },
    { c: 'wqw', cb: 'wq-watersheds' },
    { c: 'ao',  cb: 'aoc-areas' },
    { c: 'ct',  cb: 'contam-sites', def: 'ns',
      subs: [['n', 'contam-f-npl'], ['s', 'contam-f-state'], ['d', 'contam-f-deleted']] },
    { c: 'p201', cb: 'part201-sites', def: 'abcdefghiu',
      subs: [['a', 'part201-f-immediate'], ['b', 'part201-f-short_term'],
             ['c', 'part201-f-long_term'], ['d', 'part201-f-controlled_interim'],
             ['e', 'part201-f-risk_controlled'], ['f', 'part201-f-res_closure'],
             ['g', 'part201-f-inadequate_data'], ['h', 'part201-f-contact_lead'],
             ['i', 'part201-f-not_determined'], ['u', 'part201-f-lur']] },
    { c: 'ctz', cb: 'contam-zones' },
    { c: 'tri', cb: 'tri-sites' },
    { c: 'lf',  cb: 'landfill-sites', def: 'mich',
      subs: [['m', 'landfill-f-msw'], ['i', 'landfill-f-industrial'],
             ['c', 'landfill-f-coal_ash'], ['h', 'landfill-f-hazardous']] },
    { c: 'echo', cb: 'echo-sites', def: 'sv',
      subs: [['s', 'echo-f-snc'], ['v', 'echo-f-violation'], ['a', 'echo-f-all']] },
    { c: 'ogw', cb: 'oilgas-sites', def: 'aio',
      subs: [['a', 'oilgas-f-active'], ['i', 'oilgas-f-injection'],
             ['o', 'oilgas-f-orphan'], ['p', 'oilgas-f-plugged']] },
    { c: 'ffx', cb: 'fracfocus-sites' },
    { c: 'ppl', cb: 'powerplants-sites', def: 'fnrso',
      subs: [['f', 'powerplants-f-fossil'], ['n', 'powerplants-f-nuclear'],
             ['r', 'powerplants-f-renewable'], ['s', 'powerplants-f-storage'],
             ['o', 'powerplants-f-other']] },
    { c: 'gf',  cb: 'golf-sites', def: 'mpu',
      subs: [['m', 'golf-f-municipal'], ['p', 'golf-f-private'], ['u', 'golf-f-unknown']] },
    { c: 'pf',  cb: 'pfas-sites', def: 'saw',
      subs: [['s', 'pfas-f-site'], ['a', 'pfas-f-aoi'], ['w', 'pfas-f-surface_water'],
             ['p', 'pfas-f-pws'], ['f', 'pfas-f-fish'], ['t', 'pfas-f-potw']] },
    { c: 'ust', cb: 'ust-sites', def: 'o',
      subs: [['o', 'ust-f-leaking_open'], ['c', 'ust-f-leaking_closed'], ['l', 'ust-f-licensed']] },
    { c: 'air', cb: 'air-sites', def: 'psonmbc',
      subs: [['p', 'air-f-pm25'], ['s', 'air-f-so2'], ['o', 'air-f-ozone'],
             ['m', 'air-f-pm10'], ['n', 'air-f-no2'], ['b', 'air-f-pb'], ['c', 'air-f-co']] },
    { c: 'sp',  cb: 'spraying-programs' },
    { c: 'ca',  cb: 'coal-ash-sites' },
    { c: 'cws', cb: 'cws-systems' },
    { c: 'wr',  cb: 'wind-roses' },
    { c: 'wd',  cb: 'wind-drift' },
    { c: 'wz',  cb: 'wind-driftzone' },
    { c: 'cdl', cb: 'cdl-crop' },
    { c: 'ht',  cb: 'historic-topo' },
    { c: 'hw',  cb: 'historic-water' },
  ];
  const SHARE_LAYER_BY_CODE = Object.fromEntries(SHARE_LAYERS.map((l) => [l.c, l]));

  // Activate the button in whichever segmented control owns this value (data-vals
  // are unique across the estimate / normalize / cancer-measure segments).
  function activateSegByVal(v) {
    const btn = document.querySelector(`.seg button[data-val="${v}"]`);
    if (!btn) return;
    const seg = btn.closest('.seg');
    if (seg) seg.querySelectorAll('button').forEach((b) => b.classList.toggle('active', b === btn));
  }

  // Build the compact query string encoding the current view.
  function captureViewState() {
    const q = new URLSearchParams();
    const activeBtn = document.querySelector('#view-switch button.active');
    const view = activeBtn ? activeBtn.dataset.view : 'map';
    if (view && view !== 'map') q.set('v', view);
    if (state.activeChoropleth && state.activeChoropleth !== 'none') q.set('ch', state.activeChoropleth);

    const latest = state.years[state.years.length - 1];
    if (state.year && state.year !== latest) q.set('yr', String(state.year));
    if (state.estimate && state.estimate !== 'avg') q.set('est', state.estimate);
    if (state.normalize && state.normalize !== 'total') q.set('nm', state.normalize);
    if (state.category && state.category !== 'all') q.set('cat', state.category);
    if (state.compound) q.set('cmp', state.compound);

    if (state.tri.metric && state.tri.metric !== 'total') q.set('tm', state.tri.metric);
    if (state.water.compound) q.set('wc', state.water.compound);
    if (state.cdl.crop != null) q.set('cdlc', String(state.cdl.crop));   // CDL crop filter
    const atx = document.querySelector('input[name="airtox-metric"]:checked');
    if (atx && atx.value !== 'cancer') q.set('am', atx.value);
    if (state.aoc._shared) q.set('aoc', state.aoc._shared);   // last-opened AOC slug

    const ly = [];
    for (const L of SHARE_LAYERS) {
      const cb = $(L.cb);
      if (!cb || !cb.checked) continue;
      let code = L.c;
      if (L.subs) {
        const on = L.subs.filter(([, id]) => { const e = $(id); return e && e.checked; })
          .map(([ltr]) => ltr).join('');
        if (on !== (L.def || '')) code += '-' + on;   // only when it deviates from default
      }
      ly.push(code);
    }
    if (ly.length) q.set('ly', ly.join(','));

    if (state.map) {
      const c = state.map.getCenter();
      q.set('ll', `${c.lat.toFixed(5)},${c.lng.toFixed(5)}`);
      q.set('z', String(state.map.getZoom()));
    }
    return q.toString();
  }

  function buildShareUrl() {
    const qs = captureViewState();
    return location.origin + location.pathname + (qs ? '?' + qs : '');
  }

  async function shareCurrentView() {
    const url = buildShareUrl();
    let ok = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(url); ok = true;
      }
    } catch (e) { ok = false; }
    if (!ok) {                                     // older browsers / non-secure context
      try {
        const ta = document.createElement('textarea');
        ta.value = url; ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta); ta.focus(); ta.select();
        ok = document.execCommand('copy'); document.body.removeChild(ta);
      } catch (e) { ok = false; }
    }
    showShareToast(ok, url);
  }

  // Small confirmation toast anchored under the Share button. On copy failure it
  // shows the URL in a selectable field so the link is never lost.
  let _shareToastT = null;
  function showShareToast(ok, url) {
    const t = $('share-toast');
    if (!t) { return; }
    clearTimeout(_shareToastT);
    if (ok) {
      t.innerHTML = '<span class="ok">✓ Link copied</span>';
      t.classList.remove('hidden', 'fail');
      _shareToastT = setTimeout(() => t.classList.add('hidden'), 2200);
    } else {
      t.innerHTML = '<span class="fail-msg">Press Ctrl/⌘+C to copy:</span>';
      const inp = document.createElement('input');
      inp.type = 'text'; inp.readOnly = true; inp.value = url; inp.className = 'share-toast-url';
      t.appendChild(inp);
      t.classList.remove('hidden'); t.classList.add('fail');
      inp.focus(); inp.select();
    }
  }

  // Apply the main pesticide filters + per-layer metrics + view tab from the URL,
  // BEFORE the first choropleth render/refresh. Reads the short keys and (for
  // backward compatibility) the older long keys. Layer toggles + map center/zoom
  // are applied afterwards in applyViewLayers() (they need the layers loaded).
  function applyViewState() {
    const p = new URLSearchParams(location.search);
    const v = p.get('v');
    if (v && VIEWS.includes(v) && v !== 'map') state._pendingViewTab = v;

    const norm = p.get('nm') || p.get('normalize');
    if (norm && ['total', 'per_sq_mile', 'per_acre'].includes(norm)) {
      state.normalize = norm; activateSegByVal(norm);
    }
    const est = p.get('est');
    if (est && ['low', 'avg', 'high'].includes(est)) { state.estimate = est; activateSegByVal(est); }
    const yr = parseInt(p.get('yr') || p.get('year'), 10);
    if (yr && state.years.includes(yr)) {
      state.year = yr;
      $('year-slider').value = state.years.indexOf(yr);
      $('year-label').textContent = yr;
    }
    const cat = p.get('cat') || p.get('category');
    const catEl = $('filter-category');
    if (cat && [...catEl.options].some((o) => o.value === cat)) { state.category = cat; catEl.value = cat; }
    const cmp = p.get('cmp') || p.get('compound');
    const cmpEl = $('filter-compound');
    if (cmp && [...cmpEl.options].some((o) => o.value === cmp)) {
      state.compound = cmp; cmpEl.value = cmp; markFeatured(cmp);
    }

    // per-active-layer metrics — set now so setActiveChoropleth() uses them
    const tm = p.get('tm'); if (tm) { state.tri.metric = tm; const e = $('tri-metric'); if (e) e.value = tm; }
    const wc = p.get('wc'); if (wc) { state.water.compound = wc; const e = $('wq-compound'); if (e) e.value = wc; }
    // CDL crop filter: set the value now; loadCdlClasses() syncs the input,
    // legend and layer once the class table is available.
    const cdlc = p.get('cdlc');
    if (cdlc) { const v = parseInt(cdlc, 10); if (!Number.isNaN(v)) state.cdl.crop = v; }
    const am = p.get('am');
    if (am) { const r = document.querySelector(`input[name="airtox-metric"][value="${am}"]`); if (r) r.checked = true; }

    const ch = p.get('ch'); if (ch) state._pendingChoro = ch;
    const cty = p.get('county');
    if (cty && /^\d{5}$/.test(cty)) state._pendingCounty = cty;
  }

  // Apply the choropleth selection, overlay toggles (incl sub-filters), and map
  // center/zoom from the URL. Runs AFTER the first refresh so layer data can load;
  // the map view is set LAST so it wins over any fit-to-bounds during startup.
  async function applyViewLayers() {
    const p = new URLSearchParams(location.search);
    if (state._pendingChoro) {
      try { await setActiveChoropleth(state._pendingChoro); } catch (e) { /* ignore */ }
      state._pendingChoro = null;
    }
    const ly = (p.get('ly') || '').split(',').filter(Boolean);
    for (const item of ly) {
      const dash = item.indexOf('-');
      const code = dash === -1 ? item : item.slice(0, dash);
      const subletters = dash === -1 ? undefined : item.slice(dash + 1);
      const L = SHARE_LAYER_BY_CODE[code];
      if (!L) continue;
      if (L.subs && subletters !== undefined) {     // apply sub-filters before enabling the parent
        for (const [ltr, id] of L.subs) {
          const e = $(id); if (!e) continue;
          const want = subletters.includes(ltr);
          if (e.checked !== want) { e.checked = want; e.dispatchEvent(new Event('change', { bubbles: true })); }
        }
      }
      const cb = $(L.cb);
      if (cb && !cb.checked) { cb.checked = true; cb.dispatchEvent(new Event('change', { bubbles: true })); }
    }

    const ll = p.get('ll');
    const z = parseInt(p.get('z'), 10);
    if (ll && state.map) {
      const m = ll.split(',').map(Number);
      if (m.length === 2 && !m.some(Number.isNaN)) {
        const zoom = Number.isNaN(z) ? state.map.getZoom() : z;
        // slight delay so any startup fitBounds has settled first
        setTimeout(() => { try { state.map.setView([m[0], m[1]], zoom); } catch (e) { /* ignore */ } }, 60);
      }
    }

    // Deep link to a specific AOC (?aoc=<slug>). Validated against the loaded
    // registry; an unknown/absent slug is simply ignored (same skip discipline
    // as the unknown-layer-code skip above).
    const aocSlug = (p.get('aoc') || '').trim().toLowerCase();
    if (aocSlug && /^[a-z]+$/.test(aocSlug)) {
      try {
        await loadAoc();
        const known = state.aoc.fc && [
          ...(state.aoc.fc.features || []).map((f) => f.properties.slug),
          ...(state.aoc.noGeom || []).map((n) => n.slug),
        ].includes(aocSlug);
        if (known) setTimeout(() => { openAocBySlug(aocSlug); }, 120);
      } catch (e) { /* ignore — link still loads the rest of the view */ }
    }

    // A shared link may have just enabled a layer inside a collapsed section —
    // reveal it so the user can find the control that turned those markers on.
    expandSectionsForActiveLayers();
  }

  // ===================== Collapsible overlay sections =====================
  // Every group in the left sidebar has an .overlay-subhead.ov-sec-head header.
  // It collapses/expands the sibling elements that follow it (up to the next
  // header) by toggling a display:none class — the elements stay in the DOM, so
  // every toggle listener remains wired and no layer is ever switched by
  // collapsing. Open/closed state is deliberately not saved: every page load
  // starts fully collapsed, apart from the groups a deep link opens.
  const _sections = [];   // subhead sections: { key, head, members:[el], badge }
  const _lgroups = [];    // per-layer groups: { key, label, input, chev, dot, members }

  // Active layers inside a group: ticked overlay toggles (not sub-filters), or a
  // county coloring other than "none".
  function _activeCount(s) {
    let n = 0;
    for (const el of s.members) {
      if (el.classList.contains('overlay-toggle')) {
        const inp = el.querySelector('input[type=checkbox]');
        if (inp && inp.checked) n++;
      }
      if (el.querySelector('input[name="choropleth"]:checked:not([value="none"])')) n++;
    }
    return n;
  }
  function _refreshSectionBadges() {
    for (const s of _sections) _updateSectionBadge(s);
  }

  function _updateSectionBadge(s) {
    const collapsed = s.head.classList.contains('ov-collapsed');
    const n = _activeCount(s);
    if (collapsed && n > 0) {
      s.badge.textContent = String(n);
      s.badge.hidden = false;
      s.badge.title = `${n} active layer${n > 1 ? 's' : ''} in this collapsed section`;
    } else {
      s.badge.hidden = true;
      s.badge.removeAttribute('title');
    }
  }

  function _setSectionExpanded(s, expanded) {
    s.head.classList.toggle('ov-collapsed', !expanded);
    s.head.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    for (const el of s.members) el.classList.toggle('ov-hidden', !expanded);
    _updateSectionBadge(s);
  }

  function initSectionCollapse() {
    const heads = document.querySelectorAll('.overlay-subhead.ov-sec-head');
    if (!heads.length) return;
    heads.forEach((head) => {
      const members = [];
      let el = head.nextElementSibling;
      while (el && !el.classList.contains('overlay-subhead')) {
        // The "Currently showing" line is status, not a control: it stays visible.
        if (!el.classList.contains('active-layer')) {
          el.classList.add('ov-sec-member');
          members.push(el);
        }
        el = el.nextElementSibling;
      }
      const s = { key: head.dataset.section, head, members, badge: head.querySelector('.ov-badge') };
      _sections.push(s);

      const toggle = () => {
        const willExpand = head.classList.contains('ov-collapsed');   // collapsed -> expand
        _setSectionExpanded(s, willExpand);
      };
      head.addEventListener('click', (e) => {
        if (e.target.closest('.info-i')) return;   // don't collapse when the ℹ tooltip is clicked
        toggle();
      });
      head.addEventListener('keydown', (e) => {
        if (e.target.closest('.info-i')) return;
        if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
          e.preventDefault();
          toggle();
        }
      });

      _setSectionExpanded(s, false);
    });

    // Keep the collapsed-section badges accurate as layers toggle on/off.
    const sidebar = heads[0].closest('.sidebar');
    if (sidebar) sidebar.addEventListener('change', _refreshSectionBadges);
  }

  // Reveal any collapsed subhead section OR layer group that now contains an
  // active layer, e.g. after a deep link loads its layers.
  function expandSectionsForActiveLayers() {
    for (const s of _sections) {
      if (!s.head.classList.contains('ov-collapsed')) continue;
      if (_activeCount(s) > 0) _setSectionExpanded(s, true);
    }
    for (const g of _lgroups) {
      if (g.chev.getAttribute('aria-expanded') === 'false' && g.input && g.input.checked) {
        _lgSetExpanded(g, true);   // UI only — surface the active layer's hidden options
      }
    }
  }

  // ---------- Collapsible individual layer groups ----------
  // Any overlay-toggle that is followed by children (sub-filters, a legend/stats
  // line, and/or an "About X" <details>) becomes its own collapsible group. A
  // chevron button is added to the toggle's row; the layer's own checkbox stays
  // visible and clickable while collapsed — only the children hide. The chevron
  // and the checkbox are separate targets, so they never trigger each other.
  // These groups nest inside the .overlay-subhead sections and share the same
  // deep-link auto-expand.
  function _lgUpdateDot(g) {
    const collapsed = g.chev.getAttribute('aria-expanded') === 'false';
    g.dot.classList.toggle('on', collapsed && !!(g.input && g.input.checked));
  }
  function _lgSetExpanded(g, expanded) {
    g.chev.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    g.chev.classList.toggle('ov-collapsed', !expanded);
    g.label.classList.toggle('ov-lg-collapsed', !expanded);
    for (const el of g.members) el.classList.toggle('ov-lg-hidden', !expanded);
    _lgUpdateDot(g);
  }

  function initLayerGroups() {
    // The overlays live in the .layer-group that holds .overlay-toggle rows (the
    // first .layer-group on the page is the choropleth radios — not this one).
    const firstToggle = document.querySelector('.layer-group .overlay-toggle');
    const group = firstToggle ? firstToggle.closest('.layer-group') : null;
    if (!group) return;
    group.querySelectorAll('.overlay-toggle').forEach((label) => {
      const input = label.querySelector('input[type=checkbox]');
      if (!input || !input.id) return;
      // Children = following siblings up to the next layer toggle or subhead.
      const members = [];
      let el = label.nextElementSibling;
      while (el && !el.classList.contains('overlay-toggle') && !el.classList.contains('overlay-subhead')) {
        el.classList.add('ov-lg-member');
        members.push(el);
        el = el.nextElementSibling;
      }
      if (!members.length) return;   // no children -> leave this toggle alone

      const nameEl = label.querySelector('span');
      const name = (nameEl ? nameEl.textContent : 'layer').trim();
      label.classList.add('ov-lg-head');
      const dot = document.createElement('span');
      dot.className = 'ov-lg-dot';
      dot.setAttribute('aria-hidden', 'true');
      dot.title = 'This layer is on; its options are collapsed';
      const chev = document.createElement('button');
      chev.type = 'button';
      chev.className = 'ov-lg-chev';
      chev.setAttribute('aria-expanded', 'true');
      chev.setAttribute('aria-label', `Toggle ${name} options`);
      label.appendChild(dot);
      label.appendChild(chev);

      const g = { key: input.id, label, input, chev, dot, members };
      _lgroups.push(g);

      chev.addEventListener('click', (e) => {
        // preventDefault stops the surrounding <label> from also toggling the
        // checkbox; stopPropagation keeps it off any parent header handler.
        e.preventDefault();
        e.stopPropagation();
        const willExpand = chev.getAttribute('aria-expanded') === 'false';
        _lgSetExpanded(g, willExpand);
      });

      _lgSetExpanded(g, false);
    });

    // Keep the "layer on but collapsed" dots accurate as toggles change.
    group.addEventListener('change', () => { for (const g of _lgroups) _lgUpdateDot(g); });
  }

  async function boot() {
    initMap();
    loading(true);
    try {
      const [meta, geo] = await Promise.all([
        api('/api/meta'),
        fetch('/api/geojson').then((r) => r.json()),
      ]);
      state.meta = meta;
      state.geojson = geo;
      state.years = meta.years;
      state.year = state.years[state.years.length - 1];

      // populate UI
      const sel = $('filter-compound');
      for (const c of meta.compounds) {
        const o = document.createElement('option');
        o.value = c; o.textContent = c;
        sel.appendChild(o);
      }
      buildFeatured();
      $('year-min').textContent = state.years[0];
      $('year-max').textContent = state.years[state.years.length - 1];
      $('year-slider').max = state.years.length - 1;
      $('year-slider').value = state.years.length - 1;
      $('year-label').textContent = state.year;

      applyViewState();

      // Honor a shareable view tab (?v=explore) or legacy /#explore as soon as the
      // UI is ready, without waiting for the (slower) map layers to load.
      const initial = state._pendingViewTab || (location.hash || '').replace('#', '');
      if (initial && VIEWS.includes(initial) && initial !== 'map') {
        switchView(initial, false);
      }
      state._pendingViewTab = null;

      renderChoropleth();
      applyLayerFilterVisibility();   // hide non-active layers' filters at startup
      await loadWaterCompounds();
      bindFilters();
      await refreshAll();

      // Shareable deep link to a specific county (?county=26077) opens its panel.
      if (state._pendingCounty) { openCounty(state._pendingCounty); state._pendingCounty = null; }

      // Reproduce a shared view: active choropleth, overlay toggles + sub-filters,
      // and the map center/zoom (applied last so it wins over any startup fit).
      await applyViewLayers();
    } catch (e) {
      console.error(e);
      alert('Failed to load app: ' + e.message +
            '\nRun `python -m app.data_loader` to populate the database.');
    } finally {
      loading(false);
    }
  }

  // ---------- hover tooltips (data-tip / data-gloss) ----------
  // Elements can carry either data-tip="literal text" or
  // data-gloss="glossary term" (resolved to a plain-language definition via
  // PMGloss). Info "?" icons use data-gloss so definitions stay consistent.
  const TIP_SELECTOR = '[data-tip],[data-gloss]';

  function tipText(el) {
    const lit = el.getAttribute('data-tip');
    if (lit) return lit;
    const term = el.getAttribute('data-gloss');
    if (term && window.PMGloss) return window.PMGloss.gloss(term);
    return term || '';
  }

  function setupTooltips() {
    const tip = document.createElement('div');
    tip.className = 'js-tooltip';
    document.body.appendChild(tip);

    let showTimer = null;
    let current = null;

    const positionXY = (cx, cy) => {
      const pad = 12;
      let x = cx + pad;
      let y = cy + pad;
      const r = tip.getBoundingClientRect();
      if (x + r.width + 4 > window.innerWidth) x = cx - r.width - pad;
      if (y + r.height + 4 > window.innerHeight) y = cy - r.height - pad;
      tip.style.left = Math.max(4, x) + 'px';
      tip.style.top = Math.max(4, y) + 'px';
    };
    const position = (e) => positionXY(e.clientX, e.clientY);

    const hide = () => {
      clearTimeout(showTimer);
      current = null;
      tip.classList.remove('show');
    };

    const showFor = (el, cx, cy, delay) => {
      current = el;
      clearTimeout(showTimer);
      showTimer = setTimeout(() => {
        const txt = tipText(el);
        if (!txt) return;
        tip.textContent = txt;
        positionXY(cx, cy);
        tip.classList.add('show');
      }, delay);
    };

    document.addEventListener('mouseover', (e) => {
      const el = e.target.closest(TIP_SELECTOR);
      if (!el || el === current) return;
      showFor(el, e.clientX, e.clientY, 350);
    });

    document.addEventListener('mousemove', (e) => {
      if (current && tip.classList.contains('show')) position(e);
    });

    document.addEventListener('mouseout', (e) => {
      const el = e.target.closest(TIP_SELECTOR);
      if (el && el === current && !el.contains(e.relatedTarget)) hide();
    });

    // Keyboard/touch accessibility for focusable info icons.
    document.addEventListener('focusin', (e) => {
      const el = e.target.closest(TIP_SELECTOR);
      if (!el) return;
      const r = el.getBoundingClientRect();
      showFor(el, r.right, r.bottom, 0);
    });
    document.addEventListener('focusout', (e) => {
      if (e.target.closest(TIP_SELECTOR) === current) hide();
    });
    // Tap an info icon — or any tappable gloss term (e.g. air-toxics source
    // categories) — on touch devices to toggle its definition.
    document.addEventListener('click', (e) => {
      const el = e.target.closest('.info-i, .gloss-term');
      if (!el) return;
      e.stopPropagation();
      e.preventDefault();   // an info "?" inside a toggle label must not flip the checkbox
      if (current === el && tip.classList.contains('show')) { hide(); return; }
      const r = el.getBoundingClientRect();
      showFor(el, r.right, r.bottom, 0);
    });

    // hide if the underlying element is scrolled away or removed
    window.addEventListener('scroll', hide, true);
  }

  // ---------- mobile bottom-sheet controls ----------
  function setupMobileUI() {
    const body = document.body;
    let sheetPushed = false;
    const anySheetOpen = () =>
      body.classList.contains('m-layers-open') || body.classList.contains('m-detail-open');
    const closeSheets = () => body.classList.remove('m-layers-open', 'm-detail-open');
    // Push a history entry when a bottom sheet opens so the Android / browser back
    // gesture closes it instead of leaving the page.
    const pushSheetHistory = () => {
      if (!sheetPushed) { try { history.pushState({ mSheet: 1 }, ''); } catch (e) {} sheetPushed = true; }
    };
    // Explicit close (×, backdrop, Done): hide the sheet and consume our history
    // entry so a later back press doesn't do nothing.
    const dismissSheets = () => {
      closeSheets();
      if (sheetPushed) { sheetPushed = false; try { history.back(); } catch (e) {} }
    };
    // Hardware / browser back with a sheet open simply closes it.
    window.addEventListener('popstate', () => {
      if (anySheetOpen()) { sheetPushed = false; closeSheets(); }
    });
    // showCountyPanel() (opened from a map tap) reuses these so back closes it too.
    window._mPushSheet = pushSheetHistory;

    const fab = $('m-layers-fab');
    if (fab) fab.addEventListener('click', () => {
      body.classList.remove('m-detail-open');
      body.classList.add('m-layers-open');
      pushSheetHistory();
    });
    const layersClose = $('m-layers-close');
    if (layersClose) layersClose.addEventListener('click', dismissSheets);
    const backdrop = $('m-backdrop');
    if (backdrop) backdrop.addEventListener('click', dismissSheets);

    // Open the statewide summary as the right-side bottom sheet. Wired to both the
    // prominent "Statewide overview" FAB and the inline button in the layers sheet.
    const openSummary = () => {
      closeCountyPanel();                 // ensure the statewide panel is the one shown
      body.classList.remove('m-layers-open');
      body.classList.add('m-detail-open');
      const p = $('statewide-panel');
      if (p) p.scrollTop = 0;
      pushSheetHistory();
    };
    const summaryBtn = $('m-summary-btn');
    if (summaryBtn) summaryBtn.addEventListener('click', openSummary);
    const summaryFab = $('m-summary-fab');
    if (summaryFab) summaryFab.addEventListener('click', openSummary);
    const summaryClose = $('summary-close');
    if (summaryClose) summaryClose.addEventListener('click', dismissSheets);

    // First-time "how to use the map" hint (mobile only, dismissible + remembered).
    const HINT_KEY = 'pm_maphint_dismissed_v1';
    updateMapHint();
    let hintDismissed = false;
    try { hintDismissed = localStorage.getItem(HINT_KEY) === '1'; } catch (e) {}
    if (!hintDismissed) body.classList.add('show-map-hint');
    const hintX = $('map-hint-x');
    if (hintX) hintX.addEventListener('click', () => {
      body.classList.remove('show-map-hint');
      try { localStorage.setItem(HINT_KEY, '1'); } catch (e) {}
    });

    // Growing back to desktop width: drop mobile sheet state and re-measure the map.
    let rt = null;
    window.addEventListener('resize', () => {
      clearTimeout(rt);
      rt = setTimeout(() => {
        if (!isMobile()) closeSheets();
        if (state.map) state.map.invalidateSize();
      }, 200);
    });
  }

  // Any element with class "chem-link" (chemical/compound name) opens the shared
  // chemical-info modal. Delegated in the CAPTURE phase + stopPropagation so a
  // click inside a Leaflet popup or a filter row doesn't also trigger that
  // element's own handler (e.g. the statewide list's compound filter).
  function setupChemLinks() {
    const activate = (e) => {
      const link = e.target.closest && e.target.closest('.chem-link');
      if (!link) return;
      if (e.type === 'keydown' && e.key !== 'Enter' && e.key !== ' ') return;
      e.preventDefault();
      e.stopPropagation();
      openChemInfo(decodeURIComponent(link.dataset.chem || ''), {
        fips: link.dataset.chemFips || '',
        site: link.dataset.chemSite ? decodeURIComponent(link.dataset.chemSite) : '',
      });
    };
    document.addEventListener('click', activate, true);
    document.addEventListener('keydown', activate, true);
  }

  document.addEventListener('DOMContentLoaded', () => {
    setupTooltips();
    setupMobileUI();
    setupChemLinks();
    initSectionCollapse();
    initLayerGroups();
    wireIntro();
    maybeShowIntroOnFirstVisit();
    boot();
  });
})();
