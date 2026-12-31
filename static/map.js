/* RESDOGS — map.js
 *
 * The rendering engine is the OLD app's: MapLibre GL + OSM raster, a fill
 * layer keyed by polygon id, a `match` expression for the metric colours,
 * hover tooltip, and click / box / lasso selection. Only the data source
 * changed: it now comes from Firebase through the Python API.
 *
 * The chrome is the NEW app's: the same filter panel, summary bar, tool
 * column and report cards as `new kwizi`.
 */
(function () {
  'use strict';

  const B = window.RESDOGS;
  // Guests (and accounts whose email is not verified) see Zip Codes only.
  // account.js remembers a verified member in localStorage, so a member's
  // first view does not have to wait for Firebase to pick the boundary.
  const GUEST_BOUNDARY = 'zipcodes';
  const memberHint = (() => { try { return localStorage.getItem('resdogs-member') === '1'; } catch (err) { return false; } })();
  const state = {
    boundary: memberHint ? B.defaultBoundary : GUEST_BOUNDARY,
    metric: B.defaultMetric,
    period: B.defaultPeriod,
    metricValues: {},       // {poly_id: {value, count}} — polygons with data
    featureColors: new Map(),
    features: [],           // features[poly_id]
    centroids: [],          // centroids[poly_id]
    selected: new Set(),    // poly_ids (Real_Stat's selected_poly_ids)
    multiSelect: false,
    draft: JSON.parse(JSON.stringify(B.defaultFilters)),
    applied: JSON.parse(JSON.stringify(B.defaultFilters)),
    healthDays: 90,
    stpDays: 90,            // Sales · Tax · Rent's own window (or 'period')
    yieldDays: 365,         // Rental Yield & Cash Flow's own window
    dealDays: 365,          // Deal Finder's benchmark window
    tsGrain: '',                 // Time Series grain ('' = the period's default)              // Market Health window (Real_Stat default)
    scaleOn: true,               // colour by value by default (solid blue said little)
    autoScale: true,
    customMetric: null,          // the metric a dragged (custom) range belongs to
    reverse: false,
    customMin: null,
    customMax: null,
    vmin: 0,
    vmax: 1,
    tool: 'select',
    reportOpen: false,
    zipFallback: {},   // polygon name -> rows placed by proximity
    map: null,
    loadedBoundary: null,
  };
  state.draft.period = state.period;
  state.applied.period = state.period;
  // Resolves once the first boundary + values are on the map.
  let resolveMapReady;
  const mapReady = new Promise((r) => { resolveMapReady = r; });
  // Resolves with the first account account.js publishes (guest after 6 s).
  const accountReady = new Promise((resolve) => {
    if (window.RESDOGS_ACCOUNT) { resolve(window.RESDOGS_ACCOUNT); return; }
    window.addEventListener('resdogs:account', (e) => resolve(e.detail), { once: true });
    setTimeout(() => resolve(null), 6000);
  });

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  // ── formatting (mirrors new kwizi/src/lib/legendFormat.ts) ─────────────────
  const METRIC_FMT = Object.fromEntries(B.metrics.map((m) => [m.key, m.fmt]));
  function formatValue(metric, v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return '—';
    const n = Number(v);
    const f = METRIC_FMT[metric] || 'number';
    if (f === 'money') {
      // OWNER (2026-11-03): exact amounts, never K/M — "$360,000", not "$360K".
      return '$' + Math.round(n).toLocaleString('en-US');
    }
    if (f === 'money2') return '$' + n.toLocaleString(undefined, { maximumFractionDigits: 2 });
    if (f === 'pct') return n.toFixed(0) + '%';
    if (f === 'pct4') return n.toFixed(4) + '%';
    if (f === 'days') return Math.round(n) + 'd';
    if (f === 'ratio') return n.toFixed(2);
    if (f === 'ratio3') return n.toFixed(3);   // Rent-to-Sale Ratio (0.065): was shown as 0
    if (f === 'score') return n.toFixed(0);
    return n.toLocaleString(undefined, { maximumFractionDigits: 0 });
  }
  function formatInput(metric, v) {
    if (v === null || v === undefined) return '—';
    const n = Number(v);
    const f = METRIC_FMT[metric] || 'number';
    if (f === 'money' || f === 'money2') return '$' + n.toLocaleString(undefined, { maximumFractionDigits: 0 });
    if (f === 'pct') return n.toFixed(0) + '%';
    if (f === 'pct4') return n.toFixed(4) + '%';
    if (f === 'days') return Math.round(n) + 'd';
    if (f === 'ratio') return n.toFixed(2);
    if (f === 'ratio3') return n.toFixed(3);   // Rent-to-Sale Ratio (0.065): was shown as 0
    if (f === 'score') return n.toFixed(0);
    return n.toLocaleString(undefined, { maximumFractionDigits: 0 });
  }
  const money = (n) => (n === null || n === undefined ? '—' : '$' + Math.round(n).toLocaleString());
  const compact = (n) => (n === null || n === undefined ? '—' : Number(n).toLocaleString('en-US'));

  // ── colour ramp (the owner's rule: solid blue until Scale Range is on) ────
  function hexToRgb(h) {
    return [parseInt(h.substr(1, 2), 16), parseInt(h.substr(3, 2), 16), parseInt(h.substr(5, 2), 16)];
  }
  function colorFor(value, stops, solid) {
    if (value === null || value === undefined) return 'rgba(0,0,0,0)';
    if (!stops || !stops.length) return solid || '#2c7be5';
    const t = (value - stops[0][0]) / Math.max(1e-9, stops[stops.length - 1][0] - stops[0][0]);
    const clamped = Math.max(0, Math.min(1, t));
    for (let i = 0; i < stops.length - 1; i++) {
      const [t0, c0] = stops[i];
      const [t1, c1] = stops[i + 1];
      const f0 = (t0 - stops[0][0]) / Math.max(1e-9, stops[stops.length - 1][0] - stops[0][0]);
      const f1 = (t1 - stops[0][0]) / Math.max(1e-9, stops[stops.length - 1][0] - stops[0][0]);
      if (clamped <= f1) {
        const k = (clamped - f0) / Math.max(1e-9, f1 - f0);
        const a = hexToRgb(c0), b2 = hexToRgb(c1);
        return '#' + [0, 1, 2].map((j) => Math.round(a[j] + (b2[j] - a[j]) * k).toString(16).padStart(2, '0')).join('');
      }
    }
    return stops[stops.length - 1][1];
  }
  function currentStops() {
    if (!state.scaleOn) return [];
    const palette = state.reverse ? B.palette.slice().reverse() : B.palette;
    const lo = state.autoScale ? state.vmin : (state.customMin ?? state.vmin);
    const hi = state.autoScale ? state.vmax : (state.customMax ?? state.vmax);
    const span = Math.max(1e-9, hi - lo);
    return palette.map((c, i) => [lo + (span * i) / (palette.length - 1), c]);
  }

  // ── API ───────────────────────────────────────────────────────────────────
  function filterQuery() {
    const params = new URLSearchParams();
    Object.keys(state.applied).forEach((k) => {
      const v = state.applied[k];
      if (Array.isArray(v)) { if (v.length) params.set(k, v.join('|')); }
      else if (v !== null && v !== undefined && v !== '') params.set(k, String(v));
    });
    params.set('period', state.period);
    return params;
  }
  async function authHeaders() {
    const auth = window.RESDOGS_AUTH;
    const token = auth ? await auth.token() : null;
    return token ? { Authorization: 'Bearer ' + token } : {};
  }
  // Report endpoints get a time limit: past it the request is stopped and
  // the user is asked to narrow the selection down.
  const REPORT_TIMEOUT_MS = B.reportTimeoutMs || 60000;
  const MAX_REPORT_AREAS = B.maxReportAreas || 2500;
  async function api(path, params, opts) {
    const url = path + (params ? '?' + params.toString() : '');
    const o = opts || {};
    const ctrl = o.timeout ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), o.timeout) : null;
    let res;
    try {
      res = await fetch(url, {
        method: o.method || 'GET',
        body: o.body,
        signal: ctrl ? ctrl.signal : undefined,
        headers: { ...(o.body ? { 'Content-Type': 'application/json' } : {}), ...(await authHeaders()) },
      });
    } catch (err) {
      if (err && err.name === 'AbortError') { const e = new Error('timeout'); e.status = 408; e.timeout = true; throw e; }
      throw err;
    } finally {
      if (timer) clearTimeout(timer);
    }
    if (!res.ok) {
      let detail = '';
      try { detail = (await res.json()).detail || ''; } catch (err) { /* not JSON */ }
      const err = new Error(detail || (path + ' HTTP ' + res.status));
      err.status = res.status;
      throw err;
    }
    return res.json();
  }

  // ── map ───────────────────────────────────────────────────────────────────
  function initMap() {
    const map = new maplibregl.Map({
      container: 'map',
      style: {
        version: 8,
        sources: {
          osm: {
            type: 'raster',
            tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
            tileSize: 256,
            attribution: '© OpenStreetMap contributors',
          },
        },
        layers: [{ id: 'osm', type: 'raster', source: 'osm' }],
      },
      center: [-95.3698, 29.7604],   // downtown Houston (see fitToAreas)
      zoom: 9.4,
      maxZoom: 18,
      maxBounds: [[-107.0, 25.7], [-93.3, 36.8]],
      // One attribution box only: MapLibre adds its own by default, and the
      // compact one below made the OpenStreetMap credit appear twice. The
      // credit itself must stay (OpenStreetMap's licence and tile policy).
      attributionControl: false,
    });
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'top-left');
    map.addControl(new maplibregl.AttributionControl({ compact: true }), 'bottom-right');
    state.map = map;

    map.on('load', () => {
      map.addSource('areas', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features: [] },
        promoteId: 'poly_id',
      });
      map.addLayer({
        id: 'areas-fill', type: 'fill', source: 'areas',
        paint: { 'fill-color': '#2c7be5', 'fill-opacity': 0.5 },
      });
      map.addLayer({
        id: 'areas-line', type: 'line', source: 'areas',
        paint: { 'line-color': '#ffffff', 'line-opacity': 0.75, 'line-width': 0.75 },
      });
      map.on('mousemove', 'areas-fill', onHover);
      map.on('mouseleave', 'areas-fill', () => { state.popup && state.popup.remove(); });
      map.on('click', 'areas-fill', onClickPolygon);
      map.on('mousemove', () => { if (state.tool !== 'select') map.getCanvas().style.cursor = 'crosshair'; });
    });
  }

  // The zoom that shows the areas that exist (the old app did the same), but
  // centered on downtown Houston: the ZIP areas reach much further east
  // (Liberty, Beaumont) than west, which pushed Houston off the middle.
  const HOUSTON = [-95.3698, 29.7604];
  function fitToAreas() {
    if (!state.map || !state.features.length) return;
    const bounds = new maplibregl.LngLatBounds();
    const extend = (coords) => {
      if (!Array.isArray(coords)) return;
      if (typeof coords[0] === 'number') { bounds.extend([coords[0], coords[1]]); return; }
      coords.forEach(extend);
    };
    state.features.forEach((f) => extend(f.geometry && f.geometry.coordinates));
    if (bounds.isEmpty()) return;
    const cam = state.map.cameraForBounds(bounds, { padding: 24, maxZoom: 10.5 });
    // Stay inside the Texas lock: fitting can go below the configured zoom.
    const zoom = Math.max(8, cam && cam.zoom != null ? cam.zoom : 9.4);
    state.map.jumpTo({ center: HOUSTON, zoom });
  }

  const popup = () => (state.popup = state.popup || new maplibregl.Popup({
    closeButton: false, closeOnClick: false, maxWidth: '280px',
  }));

  function onHover(e) {
    if (state.tool !== 'select' || !e.features.length) return;
    if (isHiddenArea(polyIdOf(e.features[0]))) { state.popup && state.popup.remove(); state.map.getCanvas().style.cursor = ''; return; }
    if (pointUnder(e)) { state.popup && state.popup.remove(); return; }
    const pid = polyIdOf(e.features[0]);
    const feat = state.features[pid];
    if (!feat) return;
    const props = feat.properties || {};
    const rec = state.metricValues[pid] || { value: null, count: 0 };
    const metricLabel = (B.metrics.find((m) => m.key === state.metric) || {}).label || state.metric;
    const approx = state.zipFallback[props.name] || state.zipFallback[String(props.name || '').toUpperCase().replace(/\s+/g, ' ').trim()];
    const html =
      '<b class="pop-name">' + escapeHtml(props.label || props.name || '') + '</b>' +
      (rec.value == null ? '' : '<span class="pop-val">' + metricLabel + ': ' + formatValue(state.metric, rec.value) + '</span><br>') +
      '<span class="pop-meta">' + Number(rec.count || 0).toLocaleString() + ' properties · ' + confLevel(Number(rec.count || 0)).label + ' confidence</span>' +
      (approx ? '<br><span class="pop-meta" style="color:var(--t-amber)">incl. ' + Number(approx).toLocaleString() + ' placed by proximity (approximate)</span>' : '');
    popup().setLngLat(e.lngLat).setHTML(html).addTo(state.map);
    state.map.getCanvas().style.cursor = 'pointer';
  }

  function onClickPolygon(e) {
    if (document.body.classList.contains('plan-locked')) return;
    if (state.tool !== 'select' || !e.features.length) return;
    // Releasing the mouse after a box or lasso also fires a click, after the
    // tool has already switched back to Select: without this it replaced the
    // whole drawn selection with the one area under the cursor.
    if (performance.now() - (state.drawEndedAt || 0) < 400) return;
    if (pointUnder(e)) return;
    const i = polyIdOf(e.features[0]);
    if (isHiddenArea(i)) return;
    if (state.multiSelect) {
      if (state.selected.has(i)) state.selected.delete(i);
      else state.selected.add(i);
    } else {
      if (state.selected.size === 1 && state.selected.has(i)) state.selected.clear();
      else { state.selected.clear(); state.selected.add(i); }
    }
    syncSelection();
  }

  // A rendered feature's poly_id (promoteId puts it on f.id).
  function polyIdOf(f) {
    return f.id != null ? Number(f.id) : Number(f.properties.poly_id);
  }

  function escapeHtml(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  // What the server receives: poly_ids only, never names.
  function selectedIds() {
    // Areas hidden by "Hide areas outside the range" never reach a report.
    return Array.from(state.selected).filter((pid) => state.features[pid] && !isHiddenArea(pid));
  }

  // Human labels — only for the chat prompt.
  function selectedLabels() {
    return selectedIds().map((pid) => state.features[pid].properties.label || '');
  }

  function syncSelection() {
    if (!state.map || !state.map.getLayer('areas-line')) return;
    state.features.forEach((_, idx) => {
      const base = (state.featureColors && state.featureColors.get(idx)) || { hasValue: false, color: 'rgba(0,0,0,0)' };
      state.map.setFeatureState(
        { source: 'areas', id: idx },
        { ...base, selected: state.selected.has(idx) },
      );
    });
    state.map.setPaintProperty('areas-line', 'line-color', ['case', ['boolean', ['feature-state', 'selected'], false], '#ec4899', '#ffffff']);
    state.map.setPaintProperty('areas-line', 'line-width', ['case', ['boolean', ['feature-state', 'selected'], false], 2.5, 0.75]);
    $('#sum-selected').textContent = String(state.selected.size);
    const reportBtn = $('#tool-report');
    const locked = document.body.classList.contains('plan-locked');
    reportBtn.hidden = locked || state.selected.size === 0 || state.reportOpen;
    scheduleSponsors();
    if (state.reportOpen) renderReport();
  }

  // ── load + draw ───────────────────────────────────────────────────────────
  function fetchBoundary(boundary) {
    return api('/api/geojson', new URLSearchParams({ boundary }));
  }
  // `prefetched`: a request already in flight (started alongside the values).
  async function loadBoundary(boundary, prefetched) {
    showOverlay('Loading Boundary Data...', 'Drawing areas from the published boundary file.');
    const fc = await (prefetched || fetchBoundary(boundary));
    // Indexed by the server's poly_id (the .gpkg row index, as in Real_Stat).
    // Can have holes: a row without geometry has no feature.
    state.features = [];
    (fc.features || []).forEach((f, i) => {
      const pid = f.properties && f.properties.poly_id != null ? Number(f.properties.poly_id) : i;
      state.features[pid] = { type: 'Feature', id: pid, geometry: f.geometry, properties: { ...f.properties, poly_id: pid } };
    });
    state.centroids = state.features.map((f) => centroid(f.geometry));
    state.loadedBoundary = boundary;
    if (state.map && state.map.getSource('areas')) {
      // A null entry makes MapLibre drop the whole collection: real features only.
      state.map.getSource('areas').setData({ type: 'FeatureCollection', features: state.features.filter(Boolean) });
      fitToAreas();
    }
    hideOverlay();
    return state.features.length;
  }

  function centroid(geometry) {
    let ring = null;
    if (!geometry) return null;
    if (geometry.type === 'Polygon') ring = geometry.coordinates[0];
    else if (geometry.type === 'MultiPolygon' && geometry.coordinates[0]) ring = geometry.coordinates[0][0];
    if (!ring || !ring.length) return null;
    let x = 0, y = 0;
    ring.forEach((c) => { x += c[0]; y += c[1]; });
    return [x / ring.length, y / ring.length];
  }

  function fetchValues() {
    const params = filterQuery();
    params.set('boundary', state.boundary);
    params.set('metric', state.metric);
    return api('/api/map', params);
  }
  async function loadValues(prefetched) {
    showOverlay('Loading Data...', 'Fetching the market dataset for the map.');
    const data = await (prefetched || fetchValues());
    state.metricValues = data.values || {};
    state.vminAll = data.vmin;
    state.vmaxAll = data.vmax;
    state.vmin = data.vmin;
    state.vmax = data.vmax;
    applyAutoRange();
    if (!state.autoScale && state.customMetric !== state.metric) resetToAutoScale();
    paint();
    updateSummary();
    if (state.clipOutside || minCount() > 1) pruneHiddenSelection();
    hideOverlay();
  }

  function paint() {
    if (!state.map || !state.map.getLayer('areas-fill')) return;
    const map = state.map;
    const stops = currentStops();
    let painted = 0;
    // Per-feature state, not a 4 000-branch `match` expression: MapLibre's
    // expression compiler chokes on expressions that large and the layer
    // stops drawing entirely.
    state.featureColors = new Map();
    // "Hide areas outside the range": a value below Min or above Max is
    // filtered out — no fill, no outline, not selectable.
    const { lo, hi } = scaleValues();
    const clip = clipActive();
    // A handle left at its end means "no limit on that side": the automatic
    // range leaves out the extreme values, which would otherwise be hidden.
    const cutLo = clip && lo > state.vmin, cutHi = clip && hi < state.vmax;
    const minN = minCount(), confOn = minN > 1;
    let hidden = 0, thinHidden = 0;
    // Every feature gets a state, so polygons that lost their data on this
    // recolour are cleared too.
    state.features.forEach((_, id) => {
      const v = state.metricValues[id] || {};
      let has = v.value !== null && v.value !== undefined;
      // While filtering, an area without a value cannot meet the range either.
      const rangeOut = (cutLo || cutHi) && (!has || (cutLo && v.value < lo) || (cutHi && v.value > hi));
      // Confidence level: too few properties behind the number.
      const thin = confOn && (!has || (v.count || 0) < minN);
      const out = rangeOut || thin;
      if (out) { has = false; hidden++; if (thin && !rangeOut) thinHidden++; }
      const color = has ? colorFor(v.value, stops, '#2c7be5') : 'rgba(0,0,0,0)';
      if (has) painted++;
      state.featureColors.set(id, { hasValue: has, color, hidden: out });
      map.setFeatureState(
        { source: 'areas', id },
        { hasValue: has, color, hidden: out, selected: state.selected.has(id) },
      );
    });
    state.hiddenCount = hidden;
    map.setPaintProperty('areas-fill', 'fill-color', [
      'case',
      ['boolean', ['feature-state', 'hasValue'], false],
      ['feature-state', 'color'],
      'rgba(0,0,0,0)',
    ]);
    map.setPaintProperty('areas-fill', 'fill-opacity', 0.5);
    map.setPaintProperty('areas-line', 'line-opacity', ['case', ['boolean', ['feature-state', 'hidden'], false], 0, 0.75]);
    $('#map-count').textContent = `${painted.toLocaleString()} areas with data` +
      (hidden ? ` · ${hidden.toLocaleString()} hidden by the Scale Range filters` : '');
    const note = $('#scale-clip-note');
    if (note) {
      const why = [];
      if (cutLo || cutHi) why.push(cutLo && cutHi ? `outside ${formatValue(state.metric, lo)} – ${formatValue(state.metric, hi)}` : cutLo ? `below ${formatValue(state.metric, lo)}` : `above ${formatValue(state.metric, hi)}`);
      if (confOn) why.push(`fewer than ${minN.toLocaleString()} properties (${confLevel(minN).label} confidence and up shown)`);
      note.hidden = !(state.clipOutside || confOn);
      note.textContent = (state.clipOutside && !clip && !confOn) ? 'Drag the Min or Max handle to set a range; areas outside it will be hidden.'
        : hidden ? `${hidden.toLocaleString()} area${hidden === 1 ? '' : 's'} hidden: ${why.join('; ')}.`
        : 'Every area passes the filters.';
      const all = $('#scale-select-visible');
      if (all) {
        all.hidden = !(((state.clipOutside && clip) || confOn) && painted);
        all.textContent = `Select all ${painted.toLocaleString()} visible area${painted === 1 ? '' : 's'}`;
      }
    }
    state.thinHidden = thinHidden;
    $('#sum-areas').textContent = painted.toLocaleString();
  }

  /** Period text with the EXACT range for rolling windows. The original
   *  analytics app shows "Sep 30, 2025 – Sep 30, 2026"; without the dates
   *  "Last 12 months" was being mistaken for "Calendar 2025". */
  function periodLabel(key) {
    const p = B.periods.find((x) => x.key === key) || B.periods[0];
    if (!p) return '';
    if (!B.referenceDate) return p.label;
    const ref = new Date(`${B.referenceDate}T00:00:00`);
    if (isNaN(ref.getTime())) return p.label;
    const start = new Date(ref);
    if (/^r?[1-5]y$/.test(key)) {
      const n = Number(key.replace(/\D/g, ''));
      start.setFullYear(start.getFullYear() - n);
    } else if (key === '6m') {
      start.setMonth(start.getMonth() - 6);
    } else if (key === '30d') {
      start.setDate(start.getDate() - 30);
    } else if (key === '90d') {
      start.setDate(start.getDate() - 90);
    } else if (key === 'ytd') {
      start.setMonth(0, 1);                       // Jan 1 of the reference year
    } else if (key === 'all') {
      const first = B.firstDate ? new Date(`${B.firstDate}T00:00:00`) : null;
      if (!first || isNaN(first.getTime())) return p.label;
      start.setTime(first.getTime());             // the dataset's first sale
    } else {
      return p.label;
    }
    const fmt = (d) => d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
    return `${p.label.replace(' (rolling)', '')} (${fmt(start)} – ${fmt(ref)})`;
  }

  function updateSummary() {
    const b = B.boundaries.find((x) => x.key === state.boundary) || B.boundaries[0];
    const m = B.metrics.find((x) => x.key === state.metric) || B.metrics[0];
    const p = B.periods.find((x) => x.key === state.period) || B.periods[0];
    $('#sum-boundary').textContent = b.name;
    $('#sum-metric').textContent = m.label;
    $('#sum-period').textContent = periodLabel(state.period);
    const schools = []
      .concat(state.applied.schoolDistricts || [])
      .concat(state.applied.elementary || [])
      .concat(state.applied.middle || [])
      .concat(state.applied.highschools || []);
    $('#sum-schools').textContent = schools.length ? `${schools.length} active` : 'None';
    const count = Object.values(state.metricValues).reduce((acc, v) => acc + (v.count || 0), 0);
    $('#sum-props').textContent = count.toLocaleString();
    $('#sum-selected').textContent = String(state.selected.size);
    // Scale bar
    if (state.scaleOn) {
      const { lo, hi } = scaleValues();
      const stops = currentStops();
      $('#scale-bar').style.background = `linear-gradient(to right, ${stops.map((s) => s[1]).join(', ')})`;
      $('#scale-min-label').textContent = formatValue(state.metric, lo);
      $('#scale-max-label').textContent = formatValue(state.metric, hi);
      setScaleHandlePositions();
    }
  }

  /** Confidence level of an area's numbers, by how many properties they rest on.
   *  Thresholds from resampling Houston subdivisions (90% of medians within):
   *  1–5 worse than ±18% · 6–14 ±11–16% · 15–49 ±6–11% · 50+ within ±5%. Below 6
   *  no distribution-free 95% interval for a median exists at all. */
  const CONF_LEVELS = [
    { key: 'lowest', label: 'Lowest', min: 1, max: 5 },
    { key: 'low', label: 'Low', min: 6, max: 14 },
    { key: 'higher', label: 'Higher', min: 15, max: 49 },
    { key: 'highest', label: 'Highest', min: 50, max: Infinity },
  ];
  function confLevel(n) { return CONF_LEVELS.find((l) => n >= l.min && n <= l.max) || CONF_LEVELS[0]; }
  function minCount() { return Math.max(1, Math.round(Number(state.minCount) || 1)); }

  /** Auto scale from the areas that pass the confidence level (2nd–98th
   *  percentile, like the server): thin areas hold the extreme values. */
  function applyAutoRange() {
    const minN = minCount();
    let lo = state.vminAll, hi = state.vmaxAll;
    if (minN > 1) {
      const nums = Object.values(state.metricValues || {})
        .filter((v) => v && v.value != null && (v.count || 0) >= minN).map((v) => v.value).sort((a, b) => a - b);
      if (nums.length) {
        const pct = (p) => nums[Math.max(0, Math.min(nums.length - 1, Math.round(p * (nums.length - 1))))];
        lo = pct(0.02); hi = pct(0.98);
        if (hi <= lo) hi = lo + (Math.abs(lo) * 0.01 || 1);
      }
    }
    if (lo == null || hi == null) return;
    state.vmin = lo; state.vmax = hi;
  }

  /** Every area the map shows now (with a value, not hidden by the filters). */
  function selectAllVisible() {
    state.selected = new Set(state.features.map((f, i) => (f && !isHiddenArea(i) && (state.featureColors.get(i) || {}).hasValue ? i : null)).filter((i) => i !== null));
    syncSelection();
  }

  /** Set the minimum properties per area (buttons, the number box or Ressy). */
  function setMinCount(n) {
    state.minCount = Math.max(1, Math.min(5000, Math.round(Number(n) || 1)));
    const box = $('#conf-min');
    if (box && Number(box.value) !== state.minCount) box.value = String(state.minCount);
    const key = state.minCount > 1 ? confLevel(state.minCount).key : 'lowest';
    $$('#conf-seg [data-conf]').forEach((b) => b.classList.toggle('active', confLevel(Number(b.dataset.conf)).key === key));
    applyAutoRange();
    paint(); updateSummary();
    pruneHiddenSelection();
  }

  /** Hiding applies only when the option is on and the range is narrower than the data. */
  function clipActive() {
    if (!state.clipOutside || !state.scaleOn) return false;
    const { lo, hi } = scaleValues();
    return (lo != null && lo > state.vmin) || (hi != null && hi < state.vmax);
  }
  function isHiddenArea(id) {
    const c = state.featureColors && state.featureColors.get(id);
    return !!(c && c.hidden);
  }
  /** Drop selected areas that the range now hides (after a handle is released). */
  function pruneHiddenSelection() {
    const drop = [...state.selected].filter(isHiddenArea);
    if (!drop.length) return;
    drop.forEach((id) => state.selected.delete(id));
    syncSelection();
    // An open report is recalculated on the visible areas that are left.
    if (state.reportOpen && state.selected.size) renderReport();
    toast(`${drop.length} selected area${drop.length === 1 ? ' is' : 's are'} hidden by the Scale Range filters and ${drop.length === 1 ? 'was' : 'were'} unselected.`);
  }

  /** Current Min/Max of the colour scale (custom when Auto scale is off). */
  function scaleValues() {
    return {
      lo: state.autoScale ? state.vmin : (state.customMin ?? state.vmin),
      hi: state.autoScale ? state.vmax : (state.customMax ?? state.vmax),
    };
  }

  /** Put the two handles and the dimmed margins where the current range is. */
  function setScaleHandlePositions() {
    const minH = $('#scale-handle-min');
    const maxH = $('#scale-handle-max');
    if (!minH || !maxH) return;
    const span = (state.vmax - state.vmin) || 1;
    const { lo, hi } = scaleValues();
    const pct = (v) => Math.max(0, Math.min(100, ((v - state.vmin) / span) * 100));
    const pLo = pct(lo);
    const pHi = pct(hi);
    minH.style.left = `${pLo}%`;
    maxH.style.left = `${pHi}%`;
    const dimL = $('#scale-dim-l');
    const dimR = $('#scale-dim-r');
    if (dimL) {
      dimL.hidden = pLo <= 0.01;
      dimL.style.width = `${pLo}%`;
    }
    if (dimR) {
      dimR.hidden = pHi >= 99.99;
      dimR.style.width = `${100 - pHi}%`;
    }
  }

  async function refreshAll() {
    setHeaderLoading(true);
    try {
      // Both requests go out together; the geometry is applied first because
      // painting needs the features.
      const valuesP = fetchValues();
      valuesP.catch(() => {});
      if (state.loadedBoundary !== state.boundary) await loadBoundary(state.boundary);
      await loadValues(valuesP);
      if (state.reportOpen) await renderReport();
    } catch (err) {
      console.error(err);
      toast('Could not load the dataset. ' + (err.message || ''));
    } finally {
      setHeaderLoading(false);
      scheduleSponsors();
    }
  }

  // ── tools: box / lasso ────────────────────────────────────────────────────
  function setTool(tool) {
    state.tool = tool;
    ['select', 'box', 'lasso'].forEach((t) => $('#tool-' + t).classList.toggle('active', t === tool));
    const map = state.map;
    if (!map) return;
    const hint = $('#tool-hint');
    if (state.cancelDrawing) state.cancelDrawing();        // switching tools drops a half-drawn shape
    // The drawing overlay is display-only (pointer-events: none): the tool
    // buttons, the zoom buttons and the mouse wheel keep working with any
    // tool. Only the gestures that would fight a drawing are paused.
    if (tool === 'select') {
      map.dragPan.enable();
      map.doubleClickZoom.enable();
      map.boxZoom.enable();
      hint.hidden = true;
      map.getCanvas().style.cursor = '';
    } else {
      map.dragPan.disable();
      map.doubleClickZoom.disable();
      map.boxZoom.disable();
      map.getCanvas().style.cursor = 'crosshair';
      hint.hidden = false;
      hint.textContent = tool === 'box'
        ? 'Click and drag on the map to draw a selection box · scroll to zoom · Esc to stop'
        : 'Draw a freehand shape to select areas inside · scroll to zoom · Esc to stop';
    }
  }

  function canvas() {
    return $('#draw-canvas');
  }

  function initDrawCanvas() {
    const c = document.createElement('canvas');
    c.id = 'draw-canvas';
    // Display-only: it never receives the mouse, so it cannot hide the tool
    // buttons, the zoom buttons or the wheel from the map (it used to).
    Object.assign(c.style, {
      position: 'absolute', inset: '0', pointerEvents: 'none', zIndex: 400,
    });
    $('.map-host').appendChild(c);
    const resize = () => {
      const host = $('.map-host');
      c.width = host.offsetWidth;
      c.height = host.offsetHeight;
    };
    resize();
    window.addEventListener('resize', resize);
    state.resizeCanvas = resize;

    const map = state.map;
    const ctx = c.getContext('2d');
    const clear = () => ctx.clearRect(0, 0, c.width, c.height);
    // The shape is stored as map coordinates, so zooming or panning while
    // drawing keeps it on the same streets.
    let drawing = false, pointerId = null, startLL = null, curLL = null, lassoLL = [];
    const toLL = (e) => {
      const r = map.getCanvas().getBoundingClientRect();
      return map.unproject([e.clientX - r.left, e.clientY - r.top]);
    };
    const px = (ll) => map.project(ll);

    const redraw = () => {
      clear();
      if (!drawing || !startLL || !curLL) return;
      ctx.save(); ctx.strokeStyle = '#2c7be5'; ctx.lineWidth = 2; ctx.setLineDash([5, 3]);
      ctx.fillStyle = 'rgba(44,123,229,.12)';
      if (state.tool === 'box') {
        const a0 = px(startLL), a1 = px(curLL);
        const x = Math.min(a0.x, a1.x), y = Math.min(a0.y, a1.y);
        const w = Math.abs(a1.x - a0.x), h = Math.abs(a1.y - a0.y);
        ctx.strokeRect(x, y, w, h); ctx.fillRect(x, y, w, h);
      } else if (lassoLL.length) {
        const pts = lassoLL.map(px);
        ctx.beginPath(); ctx.moveTo(pts[0].x, pts[0].y);
        for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i].x, pts[i].y);
        ctx.closePath(); ctx.stroke(); ctx.fill();
      }
      ctx.restore();
    };
    const stop = () => {
      drawing = false; pointerId = null; startLL = curLL = null; lassoLL = [];
      clear();
    };
    state.cancelDrawing = stop;
    map.on('move', () => { if (drawing) redraw(); });   // wheel zoom mid-drawing

    const target = map.getCanvasContainer();
    target.addEventListener('pointerdown', (e) => {
      if (state.tool === 'select' || e.button !== 0) return;
      if (drawing) { stop(); return; }                   // a second finger: give the gesture to the map
      e.preventDefault();
      drawing = true; pointerId = e.pointerId;
      startLL = curLL = toLL(e); lassoLL = [startLL];
    });
    window.addEventListener('pointermove', (e) => {
      if (!drawing || e.pointerId !== pointerId || state.tool === 'select') return;
      curLL = toLL(e);
      if (state.tool === 'lasso') lassoLL.push(curLL);
      redraw();
    });
    const finish = (e) => {
      if (!drawing || (e && e.pointerId !== pointerId)) return;
      const tool = state.tool;
      const a0 = px(startLL), a1 = px(curLL || startLL);
      const lasso = lassoLL.map(px);
      stop();
      state.drawEndedAt = performance.now();
      if (tool === 'box') {
        const x0 = Math.min(a0.x, a1.x), y0 = Math.min(a0.y, a1.y);
        const x1 = Math.max(a0.x, a1.x), y1 = Math.max(a0.y, a1.y);
        if (x1 - x0 >= 4 && y1 - y0 >= 4) {
          state.centroids.forEach((ll, i) => {
            if (!ll || isHiddenArea(i)) return;
            const p = state.map.project(ll);
            if (p.x >= x0 && p.x <= x1 && p.y >= y0 && p.y <= y1) state.selected.add(i);
          });
        }
      } else if (tool === 'lasso' && lasso.length >= 3) {
        state.centroids.forEach((ll, i) => {
          if (!ll || isHiddenArea(i)) return;
          const p = state.map.project(ll);
          if (pointInPolygon(p.x, p.y, lasso)) state.selected.add(i);
        });
      }
      syncSelection();
      if (state.selected.size) setTool('select');
    };
    window.addEventListener('pointerup', finish);
    window.addEventListener('pointercancel', () => stop());
    window.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape' || state.tool === 'select') return;
      stop();
      setTool('select');
    });
  }

  function pointInPolygon(px, py, poly) {
    let inside = false;
    for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
      const xi = poly[i].x, yi = poly[i].y, xj = poly[j].x, yj = poly[j].y;
      if (((yi > py) !== (yj > py)) && (px < ((xj - xi) * (py - yi)) / (yj - yi) + xi)) inside = !inside;
    }
    return inside;
  }

  // ── report ────────────────────────────────────────────────────────────────
  /** Too many areas (or too slow) for one report: stop and ask to narrow it down. */
  function askToNarrow(reason) {
    const n = selectedIds().length;
    $('#narrow-text').textContent = reason === 'timeout'
      ? `This report took longer than ${Math.round(REPORT_TIMEOUT_MS / 1000)} seconds and was stopped (${n.toLocaleString()} areas selected). A smaller selection reports in a few seconds.`
      : `${n.toLocaleString()} areas are selected; one report covers at most ${MAX_REPORT_AREAS.toLocaleString()}. Larger selections are slow and can fail.`;
    modal('narrow-modal', true);
    state.reportOpen = false;
    $('#report').hidden = true;
    syncSelection();
  }
  function reportTooBig() { return selectedIds().length > MAX_REPORT_AREAS; }

  /** Open the report for the selection (the button, Ressy), unless it is too big. */
  async function openReport() {
    if (!selectedIds().length) { toast('Select one or more areas first.'); return false; }
    if (reportTooBig()) { askToNarrow('size'); return false; }
    state.reportOpen = true;
    $('#report').hidden = false;
    $('#tool-report').hidden = true;
    const ok = await renderReport();
    if (ok !== false) $('#report').scrollIntoView({ behavior: 'smooth', block: 'start' });
    return ok !== false;
  }

  async function renderReport() {
    if (reportTooBig()) { askToNarrow('size'); return false; }
    const params = filterQuery();
    params.set('boundary', state.boundary);
    params.set('metric', state.metric);
    params.set('selected', selectedIds().join('|'));
    params.set('healthDays', String(state.healthDays));
    params.set('stpDays', String(state.stpDays));
    params.set('yieldDays', String(state.yieldDays));
    params.set('dealDays', String(state.dealDays));
    let data;
    try {
      data = await api('/api/report', params, { timeout: REPORT_TIMEOUT_MS });
    } catch (err) {
      if (err.timeout || err.status === 413 || err.status === 414 || err.status === 504) { askToNarrow(err.timeout || err.status === 504 ? 'timeout' : 'size'); return false; }
      toast('The report could not be loaded. ' + (err.message || ''));
      return false;
    }
    state.lastReportData = data;                     // the PDF cover's key numbers
    renderMarketHealth(data.marketHealth);
    state.lastCurrent = data.current;
    state.lastSalesWindow = data.salesWindow || data.stats;
    renderSalesTaxRent(state.lastSalesWindow, data.current);
    loadMarketOverview();
    state.lastYield = data.rentalYield; renderRentalYield();
    state.lastDeals = data.deals; renderDeals();
    loadTimeSeries();
    loadForecastComparison();
    renderYearBuilt(data.yearBuilt);
    renderForecast(data.forecast, data.monthly);
    loadProphetForecast();
    $('#report-rows').textContent = `${Number(data.stats.count || 0).toLocaleString()} rows`;
    $('#report-sel').textContent = state.selected.size
      ? `${state.selected.size} area${state.selected.size === 1 ? '' : 's'} selected`
      : 'All visible areas';
    // Every card gets its "pin to the map" button, and any window already on
    // the map picks up the fresh numbers from this report.
    syncPinButtons();
    syncCardTools();
    refreshMapWindows();
  }

  /** Cards are interactive: clicking a stat colours the map by that metric. */
  function setMetric(key) {
    if (!key || !B.metrics.some((m) => m.key === key)) return;
    state.metric = key;
    const lab = $('#metric-label');
    if (lab) lab.textContent = (B.metrics.find((m) => m.key === key) || {}).label || key;
    refreshAll();
  }

  /** Market Health — Real_Stat's model: last N days (30/60/90/180) before
   *  the last close date, or the report's whole Time Period; sale or rental
   *  model by the metric on the map. Sales · Tax · Rent has the same choice. */
  const CARD_WINDOWS = [30, 60, 90, 180, 'period'];
  // Rental Yield and Deal Finder need more sales for their medians.
  const LONG_WINDOWS = [90, 180, 365, 'period'];
  const HEALTH_DAYS = CARD_WINDOWS;
  const normWindow = (v) => (v === 'period' ? 'period' : Number(v));
  const windowLabel = (w) => (w === 'period' ? 'Whole close period' : w === 365 ? 'Last 12 months' : `Last ${w} days`);
  const WINDOW_KINDS = {
    health: { key: 'healthDays', attr: 'data-health-days', name: 'Market Health', opts: CARD_WINDOWS },
    stp: { key: 'stpDays', attr: 'data-stp-days', name: 'Sales · Tax · Rent', opts: CARD_WINDOWS },
    yield: { key: 'yieldDays', attr: 'data-card-days="yield"', name: 'Rental Yield', opts: LONG_WINDOWS },
    deals: { key: 'dealDays', attr: 'data-card-days="deals"', name: 'Deal Finder', opts: LONG_WINDOWS },
  };
  const fmtIsoDay = (iso) => new Date(`${iso}T00:00:00`).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });

  /** The Period dropdown of a card with its own window ('health' or 'stp'). */
  function windowSelect(kind) {
    const k = WINDOW_KINDS[kind];
    const cur = state[k.key];
    return `<label class="health-days">Period
      <select ${k.attr} aria-label="${k.name} period">
        ${k.opts.map((d) => `<option value="${d}"${d === cur ? ' selected' : ''}>${windowLabel(d)}</option>`).join('')}
      </select></label>`;
  }

  /** The dropdown and the dates line of a card with its own window. */
  function windowHead(kind, d, what) {
    const w = d && d.window != null ? d.window : state[WINDOW_KINDS[kind].key];
    const span = d && d.start && d.end ? `${fmtIsoDay(d.start)} – ${fmtIsoDay(d.end)}` : periodLabel(state.period);
    return `${windowSelect(kind)}<div class="health-sub" title="${escapeHtml(windowTitle(w))}">${what} · ${escapeHtml(span)}</div>`;
  }

  /** Rental Yield / Deal Finder: changing the Period refreshes only that card. */
  async function setCardDays(card, days) {
    const k = WINDOW_KINDS[card];
    const d = normWindow(days);
    if (!k || !k.opts.includes(d) || d === state[k.key]) return;
    state[k.key] = d;
    const params = filterQuery();
    params.set('boundary', state.boundary);
    params.set('selected', selectedIds().join('|'));
    params.set('card', card);
    params.set('days', String(d));
    try {
      const res = await api('/api/report-card', params, { timeout: REPORT_TIMEOUT_MS });
      if (card === 'yield') { state.lastYield = res.data; renderRentalYield(); }
      else { state.lastDeals = res.data; renderDeals(); }
      refreshMapWindows();
    } catch (err) {
      toast(`Could not update ${k.name}.`);
    }
  }
  function healthDaysSelect() { return windowSelect('health'); }

  /** "Sep 2, 2026 – Dec 1, 2026" plus a hint on what the window is. */
  function windowTitle(w) {
    return w === 'period'
      ? `The report's Time Period (${periodLabel(state.period)}).`
      : `The last ${w} days before the latest close date, whatever the report's Time Period.`;
  }

  function renderMarketHealth(h) {
    if (!h) {
      $('#market-health').innerHTML = `${healthDaysSelect()}
        <div class="empty-state">Not enough data to calculate market health for this selection.</div>`;
      return;
    }
    const rental = h.marketType === 'rental';
    const pct = Math.max(0, Math.min(100, h.score));
    const r = 70, circ = Math.PI * r;
    const offset = circ - (pct / 100) * circ;
    const fmtDay = (iso) => new Date(`${iso}T00:00:00`).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
    const sc = (k) => (h.metrics && h.metrics[k] != null ? `<div class="sc">score ${Math.round(h.metrics[k])}</div>` : '');
    const rows = [
      ['Months Inv.', h.moi != null ? `${h.moi.toFixed(1)} mo` : null, 'Months of Inventory'],
      ['Days on Mkt.', h.dom != null ? `${Math.round(h.dom)}d` : null, 'Days on Market'],
      [rental ? 'List/Lease %' : 'List/Sale %', h.l2s != null ? `${h.l2s.toFixed(1)}%` : null, h.ratioKey],
      ['Volume Trend', h.volumeTrend != null ? `${h.volumeTrend >= 0 ? '+' : ''}${h.volumeTrend.toFixed(1)}% YoY` : null, 'Volume Trend'],
    ].filter((r2) => r2[1] !== null);
    $('#market-health').innerHTML = `
      ${healthDaysSelect()}
      <div class="health-sub" title="${escapeHtml(windowTitle(h.window === 'period' ? 'period' : h.days))}">
        ${rental ? 'Rental' : 'Sale'} market · ${fmtDay(h.start)} – ${fmtDay(h.end)}
      </div>
      <div class="gauge-wrap">
        <svg viewBox="0 0 180 100" style="width:11rem;height:6rem">
          <path d="M 20 90 A 70 70 0 0 1 160 90" fill="none" stroke="#ffffff12" stroke-width="12" stroke-linecap="round"/>
          <path d="M 20 90 A 70 70 0 0 1 160 90" fill="none" stroke="${h.color}" stroke-width="12"
                stroke-linecap="round" stroke-dasharray="${circ}" stroke-dashoffset="${offset}"/>
        </svg>
        <div class="gauge-val" style="color:${h.color}">${pct.toFixed(0)}</div>
        <div class="gauge-label" style="color:${h.color}">${escapeHtml(h.label)}</div>
        <div class="gauge-scale"><span>${rental ? "Renter's" : "Buyer's"}</span><span>Neutral</span><span>${rental ? "Landlord's" : "Seller's"}</span></div>
      </div>
      <div class="stat-grid">
        ${rows.map(([k, v, key]) => `<div class="stat-tile"><div class="k">${k}</div><div class="v" ${k === 'Volume Trend' ? `style="color:${(h.volumeTrend || 0) >= 0 ? 'var(--t-green)' : 'var(--t-rose)'}"` : ''}>${v}</div>${sc(key)}</div>`).join('')}
      </div>`;
  }

  /** Changing the Market Health period refreshes only that card. */
  async function setHealthDays(days) {
    const d = normWindow(days);
    if (!HEALTH_DAYS.includes(d) || d === state.healthDays) return;
    state.healthDays = d;
    const params = filterQuery();
    params.set('boundary', state.boundary);
    params.set('metric', state.metric);
    params.set('selected', selectedIds().join('|'));
    params.set('healthDays', String(d));
    try {
      const data = await api('/api/market-health', params, { timeout: REPORT_TIMEOUT_MS });
      renderMarketHealth(data.marketHealth);
      refreshMapWindows();
    } catch (err) {
      toast('Could not update Market Health.');
    }
  }

  /** Changing the Sales · Tax · Rent period refreshes only that card (its
   *  listings on the market now do not depend on it). */
  async function setStpDays(days) {
    const d = normWindow(days);
    if (!CARD_WINDOWS.includes(d) || d === state.stpDays) return;
    state.stpDays = d;
    const params = filterQuery();
    params.set('boundary', state.boundary);
    params.set('selected', selectedIds().join('|'));
    params.set('stpDays', String(d));
    try {
      const data = await api('/api/sales-tax-rent', params, { timeout: REPORT_TIMEOUT_MS });
      state.lastSalesWindow = data.salesWindow;
      renderSalesTaxRent(data.salesWindow, state.lastCurrent);
      refreshMapWindows();
    } catch (err) {
      toast('Could not update Sales · Tax · Rent.');
    }
  }

  function renderSalesTaxRent(s, cur) {
    const sales = `
      <div class="subpanel clickable" data-stp="sales" title="Click to enlarge">
        <div class="h" style="color:var(--t-blue-400)">Sold</div>
        <div class="stp-rows">
          <div class="subrow"><span class="k">Properties</span><span class="v">${compact(s.count)}</span></div>
          <div class="subrow"><span class="k">Avg Sale Price</span><span class="v">${money(s.avgSale)}</span></div>
          <div class="subrow"><span class="k">$/SqFt</span><span class="v">${money(s.avgSqft)}</span></div>
          <div class="subrow"><span class="k">Avg DOM</span><span class="v">${Math.round(s.avgDom || 0)}d</span></div>
          <div class="subrow"><span class="k">Total Volume</span><span class="v">${money(s.totalVolume)}</span></div>
        </div>
      </div>`;
    const tax = s.taxCoverage > 0 ? `
      <div class="subpanel clickable" data-stp="tax" title="Click to enlarge">
        <div class="h" style="color:var(--t-amber)">Tax</div>
        <div class="stp-rows">
          <div class="subrow"><span class="k">Avg Annual Tax</span><span class="v">${money(s.avgTaxAmount)}/yr</span></div>
          <div class="subrow"><span class="k">Avg Tax Rate</span><span class="v">${(s.avgTaxRate || 0).toFixed(2)}%</span></div>
          <div class="subrow"><span class="k">Data Coverage</span><span class="v">${Math.round(s.taxCoverage * 100)}%</span></div>
          <div class="subrow"><span class="k">Properties with Tax</span><span class="v">${compact(Math.round(s.taxCoverage * s.count))}</span></div>
        </div>
      </div>` : `
      <div class="subpanel clickable" data-stp="tax" title="Click to enlarge">
        <div class="h" style="color:var(--t-amber)">Tax</div>
        <div class="empty">No tax records in this selection yet.</div>
      </div>`;
    const rent = (s.rentCount > 0 && (s.medianRent || 0) > 0) ? `
      <div class="subpanel clickable" data-stp="rent" title="Click to enlarge">
        <div class="h" style="color:#fb923c">Rented</div>
        <div class="stp-rows">
          <div class="subrow"><span class="k">Median Monthly Rent</span><span class="v">${money(s.medianRent)}/mo</span></div>
          ${s.medianRentPsf ? `<div class="subrow"><span class="k">Median Rent $/SqFt</span><span class="v">$${s.medianRentPsf.toFixed(2)}/sqft</span></div>` : ''}
          <div class="subrow"><span class="k">Annualized Rent</span><span class="v">${money((s.medianRent || 0) * 12)}/yr</span></div>
          <div class="subrow"><span class="k">Leases</span><span class="v">${compact(s.rentCount)}</span></div>
        </div>
      </div>` : `
      <div class="subpanel clickable" data-stp="rent" title="Click to enlarge">
        <div class="h" style="color:#fb923c">Rented</div>
        <div class="empty">No rental records in this selection yet.</div>
      </div>`;
    // Listings on the market now (current_sales / current_rentals): same
    // fields as Sold and Rented, from list prices.
    const row = (k, v) => `<div class="subrow"><span class="k">${k}</span><span class="v">${v}</span></div>`;
    const panel = (key, color, title, body) => `
      <div class="subpanel clickable" data-stp="${key}" title="Click to enlarge">
        <div class="h" style="color:${color}">${title}</div>${body}
      </div>`;
    const cs = cur && cur.sale, cr = cur && cur.rent;
    const forSale = panel('forsale', '#a78bfa', 'For Sale', !cs
      ? '<div class="empty">Current listings could not be loaded.</div>'
      : !cs.count ? '<div class="empty">No homes for sale in this selection right now.</div>'
      : `<div class="stp-rows">
          ${row('Listings', compact(cs.count))}
          ${row('Avg List Price', money(cs.avgPrice))}
          ${row('$/SqFt', money(cs.avgSqft))}
          ${row('Avg DOM', `${Math.round(cs.avgDom || 0)}d`)}
          ${row('Total Volume', money(cs.totalVolume))}
        </div>`);
    const forRent = panel('forrent', '#f472b6', 'For Rent', !cr
      ? '<div class="empty">Current listings could not be loaded.</div>'
      : !cr.count ? '<div class="empty">No homes for rent in this selection right now.</div>'
      : `<div class="stp-rows">
          ${row('Median Monthly Rent', `${money(cr.medianRent)}/mo`)}
          ${cr.medianRentPsf ? row('Median Rent $/SqFt', `$${cr.medianRentPsf.toFixed(2)}/sqft`) : ''}
          ${row('Annualized Rent', `${money((cr.medianRent || 0) * 12)}/yr`)}
          ${row('Listings', compact(cr.count))}
        </div>`);
    const w = s && s.window != null ? s.window : 'period';
    const span = s && s.start && s.end ? `${fmtIsoDay(s.start)} – ${fmtIsoDay(s.end)}` : periodLabel(state.period);
    $('#sales-tax-rent').innerHTML = `
      ${windowSelect('stp')}
      <div class="health-sub" title="${escapeHtml(windowTitle(w))}">Sold, Rented and Tax · ${escapeHtml(span)}</div>
      <div class="report-grid stp-grid">
        ${sales}${forSale}${rent}${forRent}${tax}
      </div>
      <div class="footnote">Sold, Rented and Tax: closings in the Period chosen above (${escapeHtml(windowLabel(w).toLowerCase())}). For Sale and For Rent: listings on the market now (list prices, same filters, any period). Rented values are real lease medians, never estimates. Tax figures are merged by MLS number. Click a panel to enlarge it; click it again to shrink it.</div>`;
    // Clicking a panel only enlarges it, for reading; it changes nothing else
    // (it used to recolour the map, which re-ran every other card).
    const host = $('#sales-tax-rent');
    if (state.stpFocus) {
      const el = host.querySelector(`[data-stp="${state.stpFocus}"]`);
      if (el) focusStp(el, true);
    }
    host.querySelectorAll('[data-stp]').forEach((el) => el.addEventListener('click', () => {
      state.stpFocus = focusStp(el) ? el.dataset.stp : '';
    }));
  }

  /** Enlarge one Sales / Tax / Rent panel (or shrink it back); returns whether it is enlarged. */
  function focusStp(panel, on) {
    const grid = panel.closest('.stp-grid');
    if (!grid) return false;
    const want = on === undefined ? !panel.classList.contains('focused') : on;
    grid.querySelectorAll('[data-stp]').forEach((x) => x.classList.toggle('focused', false));
    panel.classList.toggle('focused', want);
    grid.classList.toggle('has-focus', want);
    return want;
  }

  // ── Time Series: the metric per week / month / quarter / year inside the
  // Time Period, closings per bucket, and all of Houston for comparison. ──────
  const TS_GRAIN_LABEL = { week: 'Week', month: 'Month', quarter: 'Quarter', year: 'Year' };
  const TS_MIN_N = 5;                   // fewer closings than this: too thin for the tiles
  let tsSeq = 0;

  /** The card says what it plots: "Time Series · Sales Price". */
  function setTimeSeriesTitle() {
    const t = $('#ts-title');
    if (!t) return;
    const m = B.metrics.find((x) => x.key === state.metric);
    t.textContent = `Time Series · ${(m && m.label) || state.metric}`;
  }

  async function loadTimeSeries() {
    const host = $('#time-series');
    if (!host) return;
    setTimeSeriesTitle();
    const seq = ++tsSeq;
    if (!host.querySelector('.ts-chart')) host.innerHTML = '<div class="empty-state">Loading the time series…</div>';
    else host.classList.add('ts-busy');
    const params = filterQuery();
    params.set('boundary', state.boundary);
    params.set('metric', state.metric);
    params.set('selected', selectedIds().join('|'));
    if (state.tsGrain) params.set('grain', state.tsGrain);
    let data;
    try { data = await api('/api/time-series', params, { timeout: REPORT_TIMEOUT_MS }); }
    catch (err) { data = { status: 'error', message: 'The time series could not be loaded.' }; }
    if (seq !== tsSeq) return;
    host.classList.remove('ts-busy');
    state.lastTimeSeries = data;
    renderTimeSeries(data);
    refreshMapWindows();
  }

  function tsLabel(period, grain, short) {
    const d = new Date(`${period}T00:00:00`);
    if (grain === 'year') return String(d.getFullYear());
    if (grain === 'quarter') return `Q${Math.floor(d.getMonth() / 3) + 1} ${short ? "'" + String(d.getFullYear()).slice(2) : d.getFullYear()}`;
    if (grain === 'week') return (short ? '' : 'Week of ') + d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: short ? undefined : 'numeric' });
    return d.toLocaleDateString('en-US', { month: 'short', year: 'numeric' });
  }

  /** Change between two values: % for amounts, points for metrics that are already %. */
  function tsChange(a, b) {
    if (a == null || b == null) return null;
    const f = METRIC_FMT[state.metric] || 'number';
    if (f === 'pct' || f === 'pct4') return { v: b - a, text: `${b - a >= 0 ? '+' : ''}${(b - a).toFixed(1)} pts` };
    if (!a) return null;
    const v = ((b - a) / Math.abs(a)) * 100;
    return { v, text: `${v >= 0 ? '+' : ''}${v.toFixed(1)}%` };
  }
  /** Up is good for prices and rents; for days on market, up is bad. */
  function tsTone(v) {
    if (v == null || Math.abs(v) < 0.05) return '#9ca3af';
    const upGood = (METRIC_FMT[state.metric] || '') !== 'days';
    return (v > 0) === upGood ? '#34d399' : '#fb7185';
  }

  function renderTimeSeries(d) {
    const host = $('#time-series');
    if (!host) return;
    setTimeSeriesTitle();
    if (!d || d.status !== 'ok') {
      host.innerHTML = `${tsGrainBar(d)}<div class="empty-state">${escapeHtml((d && d.message) || 'No data for this selection.')}</div>`;
      wireTimeSeries(host, d);
      return;
    }
    const S = d.series, g = d.grain, n = S.length;
    const fmt = (v) => formatValue(state.metric, v);
    const lab = (p, short) => tsLabel(p, g, short);
    const pts = S.filter((p) => p.value != null);
    if (pts.length < 2) {
      host.innerHTML = `${tsGrainBar(d)}<div class="empty-state">Only one ${TS_GRAIN_LABEL[g].toLowerCase()} has data — pick a smaller step or a longer Time Period.</div>`;
      wireTimeSeries(host, d);
      return;
    }

    // ── summary tiles (full buckets with enough closings only) ─────────────
    const good = (p) => p && p.value != null && !p.partial && p.count >= TS_MIN_N;
    let solid = S.map((p, i) => [p, i]).filter(([p]) => good(p));
    if (solid.length < 2) solid = S.map((p, i) => [p, i]).filter(([p]) => p.value != null);
    const [first, iFirst] = solid[0], [last, iLast] = solid[solid.length - 1];
    const prev = S[iLast - d.yoySteps];
    const yoy = prev && prev.value != null && !prev.partial ? tsChange(prev.value, last.value) : null;
    const since = tsChange(first.value, last.value);
    const yrs = (new Date(`${last.period}T00:00:00`) - new Date(`${first.period}T00:00:00`)) / (365.25 * 86400000);
    const isPts = /pct/.test(METRIC_FMT[state.metric] || '');
    const cagr = !isPts && yrs >= 1 && first.value > 0 && last.value > 0 ? (Math.pow(last.value / first.value, 1 / yrs) - 1) * 100 : null;
    const peak = solid.reduce((m, x) => (x[0].value > m[0].value ? x : m), solid[0])[0];
    const fromPeak = tsChange(peak.value, last.value);
    const tile = (k, v, sc, color) => `<div class="stat-tile"><div class="k">${k}</div><div class="v"${color ? ` style="color:${color}"` : ''}>${v}</div><div class="sc">${sc}</div></div>`;
    const tiles = `<div class="stat-grid ts-tiles">
      ${tile('Latest', fmt(last.value), lab(last.period))}
      ${tile('1-yr change', yoy ? yoy.text : '—', yoy ? `vs ${lab(prev.period)}` : 'needs a year of data', yoy && tsTone(yoy.v))}
      ${tile(`Since ${lab(first.period, true)}`, since ? since.text : '—', cagr != null ? `${cagr >= 0 ? '+' : ''}${cagr.toFixed(1)}%/yr` : `over ${iLast - iFirst} ${TS_GRAIN_LABEL[g].toLowerCase()}s`, since && tsTone(since.v))}
      ${tile('Peak', fmt(peak.value), `${lab(peak.period, true)}${fromPeak && peak !== last ? ` · now ${fromPeak.text}` : ' · latest'}`)}
    </div>`;

    // ── vs all of Houston ──────────────────────────────────────────────────
    const nSel = state.selected.size;
    const mainName = !d.compare ? 'All Houston' : nSel === 1 ? 'Selected area' : `Selected areas (${nSel})`;
    let vs = '';
    if (d.compare && last.city != null) {
      const prem = tsChange(last.city, last.value);
      const cSince = tsChange(first.city, last.city);
      const gap = since && cSince ? since.v - cSince.v : null;
      vs = `<div class="ts-vs">
        <div><span class="ts-vs-k">vs All Houston, ${lab(last.period)}</span>
          <b>${fmt(last.value)}</b> vs ${fmt(last.city)}${prem ? ` · <b style="color:${prem.v >= 0 ? 'var(--t-cyan)' : 'var(--t-amber)'}">${isPts ? prem.text : `${Math.abs(prem.v).toFixed(1)}% ${prem.v >= 0 ? 'above' : 'below'}`}</b>` : ''}</div>
        ${since && cSince ? `<div><span class="ts-vs-k">Since ${lab(first.period)}</span>
          this area <b style="color:${tsTone(since.v)}">${since.text}</b> · Houston <b style="color:${tsTone(cSince.v)}">${cSince.text}</b>
          ${Math.abs(gap) >= 0.1 ? ` → <b style="color:${tsTone(gap)}">${gap > 0 ? 'outpaced' : 'trailed'} Houston by ${Math.abs(gap).toFixed(1)} pts</b>` : ' → in line with Houston'}</div>` : ''}
      </div>`;
    }

    // ── chart: medians on top, closings as bars underneath ─────────────────
    const W = 760, H = 300, pl = 74, pr = 12, pt = 10, xb = 20, vh = 52, vgap = 12;
    const pBot = H - xb - vh - vgap, vTop = pBot + vgap, vBot = H - xb;
    // The scale follows the buckets with enough closings, so one odd sale in
    // a thin month cannot squash the chart; such points are pinned to the edge.
    const scaleVals = (key, nKey) => S.filter((p) => p[key] != null && p[nKey] >= TS_MIN_N).map((p) => p[key]);
    let vals = scaleVals('value', 'count').concat(d.compare ? scaleVals('city', 'cityCount') : []);
    if (vals.length < 2) vals = pts.map((p) => p.value);
    const ticks = tsTicks(Math.min(...vals), Math.max(...vals));
    const lo = ticks[0], hi = ticks[ticks.length - 1];
    const step = (W - pl - pr) / n;
    const x = (i) => pl + (i + 0.5) * step;
    const y = (v) => pt + (1 - (Math.min(hi, Math.max(lo, v)) - lo) / (hi - lo)) * (pBot - pt);
    const maxN = Math.max(1, ...S.map((p) => p.count));
    const bh = (c) => (c / maxN) * (vh - 2);
    // Lines break where a bucket has no closings.
    // Houston's line skips buckets with only a stray sale or two (e.g. a
    // closing dated after the period's last full day).
    const pathOf = (key) => {
      let out = '', on = false;
      S.forEach((p, i) => {
        if (p[key] == null || (key === 'city' && p.cityCount < TS_MIN_N)) { on = false; return; }
        out += `${on ? 'L' : 'M'}${x(i).toFixed(1)},${y(p[key]).toFixed(1)}`; on = true;
      });
      return out;
    };
    const runs = [];                       // area fill, one per unbroken run
    let run = [];
    S.forEach((p, i) => { if (p.value == null) { if (run.length) runs.push(run); run = []; } else run.push(i); });
    if (run.length) runs.push(run);
    const fills = runs.filter((r) => r.length > 1).map((r) => `<path d="M${x(r[0]).toFixed(1)},${pBot} ${r.map((i) => `L${x(i).toFixed(1)},${y(S[i].value).toFixed(1)}`).join(' ')} L${x(r[r.length - 1]).toFixed(1)},${pBot} Z" fill="url(#tsGrad)"/>`).join('');
    const grid = ticks.map((v) => {
      return `<line x1="${pl}" x2="${W - pr}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}" stroke="#ffffff12"/>`
        + `<text x="${pl - 6}" y="${(y(v) + 3.5).toFixed(1)}" fill="#6b7280" font-size="11" text-anchor="end">${fmt(v)}</text>`;
    }).join('');
    // x labels: years for long monthly/quarterly spans, otherwise every k-th bucket
    const dt = (p) => new Date(`${p}T00:00:00`);
    let marks = [];
    if ((g === 'month' && n > 18) || (g === 'quarter' && n > 12)) {
      S.forEach((p, i) => { if (dt(p.period).getMonth() === 0) marks.push([i, String(dt(p.period).getFullYear()), true]); });
    } else if (g === 'week') {
      S.forEach((p, i) => { const m = dt(p.period).getMonth(); if (!i || m !== dt(S[i - 1].period).getMonth()) marks.push([i, dt(p.period).toLocaleDateString('en-US', { month: 'short' }), i > 0]); });
    } else {
      const k = Math.max(1, Math.ceil(n / 10));
      S.forEach((p, i) => { if (i % k === 0) marks.push([i, lab(p.period, true), false]); });
    }
    const xl = marks.map(([i, t, line]) => `${line ? `<line x1="${(x(i) - step / 2).toFixed(1)}" x2="${(x(i) - step / 2).toFixed(1)}" y1="${pt}" y2="${vBot}" stroke="#ffffff0e"/>` : ''}`
      + `<text x="${(line ? x(i) - step / 2 + 3 : x(i)).toFixed(1)}" y="${H - 5}" fill="#9ca3af" font-size="11" text-anchor="${line ? 'start' : 'middle'}">${t}</text>`).join('');
    const bw = Math.max(1, step * 0.72);
    const bars = S.map((p, i) => p.count ? `<rect class="ts-bar" data-i="${i}" x="${(x(i) - bw / 2).toFixed(1)}" y="${(vBot - bh(p.count)).toFixed(1)}" width="${bw.toFixed(1)}" height="${bh(p.count).toFixed(1)}" rx="1" fill="#22d3ee" opacity="${p.partial ? 0.14 : 0.32}"/>` : '').join('');
    const thin = S.map((p, i) => p.value != null && (p.partial || p.count < TS_MIN_N) ? `<circle cx="${x(i).toFixed(1)}" cy="${y(p.value).toFixed(1)}" r="3" fill="#0b1220" stroke="#22d3ee" stroke-width="1.5"/>` : '').join('');
    const word = d.countLabel || 'closings';

    host.innerHTML = `
      ${tsGrainBar(d)}
      ${tiles}
      ${vs}
      <div class="pf-legend ts-legend">
        <span><i class="pf-ln" style="background:#22d3ee"></i>${mainName}</span>
        ${d.compare ? '<span><i class="pf-ln pf-ln-dash" style="color:var(--fg-muted)"></i>All Houston</span>' : ''}
        <span><i class="pf-sw" style="background:#22d3ee55;border-color:#22d3ee66"></i>${word[0].toUpperCase() + word.slice(1)} per ${TS_GRAIN_LABEL[g].toLowerCase()}</span>
      </div>
      <div class="ts-chart" data-geo="${[W, H, pl, pr, pt, pBot, vTop, vBot, lo, hi, step].join(',')}">
      <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block">
        <defs><linearGradient id="tsGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#22d3ee" stop-opacity=".28"/>
          <stop offset="100%" stop-color="#22d3ee" stop-opacity="0"/>
        </linearGradient></defs>
        ${grid}${xl}
        <text x="${pl - 6}" y="${vTop + 9}" fill="#6b7280" font-size="10" text-anchor="end">${maxN.toLocaleString()}</text>
        <text x="${pl - 6}" y="${vBot - 1}" fill="#6b7280" font-size="10" text-anchor="end">${word}</text>
        <line x1="${pl}" x2="${W - pr}" y1="${vBot}" y2="${vBot}" stroke="#ffffff1c"/>
        ${bars}
        ${fills}
        ${d.compare ? `<path d="${pathOf('city')}" fill="none" stroke="#9ca3af" stroke-width="1.8" stroke-dasharray="6 5" opacity=".85"/>` : ''}
        <path d="${pathOf('value')}" fill="none" stroke="#22d3ee" stroke-width="2.4" stroke-linejoin="round"/>
        ${thin}
        <g class="ts-hover" visibility="hidden">
          <line class="ts-vline" y1="${pt}" y2="${vBot}" stroke="#e5e7eb" stroke-opacity=".4" stroke-dasharray="4 4"/>
          <rect class="ts-hbar" fill="#22d3ee" opacity=".75" rx="1"/>
          <circle class="ts-cpt" r="4" fill="#9ca3af" stroke="#0b1220" stroke-width="2"/>
          <circle class="ts-pt" r="5.5" fill="#22d3ee" stroke="#0b1220" stroke-width="2"/>
        </g>
        <rect class="ts-hit" x="${pl}" y="${pt}" width="${W - pl - pr}" height="${vBot - pt}" fill="transparent"/>
      </svg>
      <div class="pf-tip" hidden></div>
      </div>
      <div class="footnote">Median ${escapeHtml(B.metrics.find((m) => m.key === state.metric)?.label || state.metric)} per ${TS_GRAIN_LABEL[g].toLowerCase()} in the selected Time Period, with the same filters${d.compare ? '; the dashed line is all of Houston' : ' — select areas to compare them with all of Houston'}. Hollow dots: a ${TS_GRAIN_LABEL[g].toLowerCase()} cut by the period edge or with fewer than ${TS_MIN_N} ${word} (left out of the tiles). Point at the chart to read a ${TS_GRAIN_LABEL[g].toLowerCase()}.</div>`;
    wireTimeSeries(host, d);
  }

  /** 4–6 round axis values covering [a, b] (1, 2, 2.5 or 5 × a power of ten). */
  function tsTicks(a, b) {
    if (!(b > a)) { const d0 = Math.abs(a) * 0.05 || 1; a -= d0; b += d0; }
    const raw = (b - a) / 4, mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const unit = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((u) => u >= raw);
    const out = [];
    for (let v = Math.floor(a / unit) * unit; v <= Math.ceil(b / unit) * unit + unit / 1e6; v += unit) out.push(+v.toFixed(10));
    return out;
  }

  function tsGrainBar(d) {
    const grains = (d && d.grains) || [];
    if (!grains.length) return '';
    return `<div class="ts-toolbar"><span>Step</span><div class="ts-grain">${grains.map((g) =>
      `<button type="button" class="seg-btn${g === d.grain ? ' active' : ''}" data-ts-grain="${g}">${TS_GRAIN_LABEL[g]}</button>`).join('')}</div></div>`;
  }

  /** Step buttons and the hover readout (also on a pinned copy of the card). */
  function wireTimeSeries(root, d) {
    root.querySelectorAll('[data-ts-grain]').forEach((btn) => btn.addEventListener('click', () => {
      if (d && btn.dataset.tsGrain === d.grain) return;
      state.tsGrain = btn.dataset.tsGrain;
      loadTimeSeries();
    }));
    const box = root.querySelector('.ts-chart');
    if (!box || !d || d.status !== 'ok') return;
    const svg = box.querySelector('svg');
    const hit = box.querySelector('.ts-hit'), hover = box.querySelector('.ts-hover'), tip = box.querySelector('.pf-tip');
    const [W, H, pl, pr, pt, pBot, vTop, vBot, lo, hi, step] = box.dataset.geo.split(',').map(Number);
    const S = d.series, g = d.grain;
    const x = (i) => pl + (i + 0.5) * step;
    const y = (v) => pt + (1 - (Math.min(hi, Math.max(lo, v)) - lo) / (hi - lo)) * (pBot - pt);
    const maxN = Math.max(1, ...S.map((p) => p.count));
    const fmt = (v) => formatValue(state.metric, v);
    const word = d.countLabel || 'closings';
    const show = (ev) => {
      const rect = svg.getBoundingClientRect();
      const sx = ((ev.clientX - rect.left) / rect.width) * W;
      const i = Math.max(0, Math.min(S.length - 1, Math.floor((sx - pl) / step)));
      const p = S[i];
      const px = x(i);
      hover.setAttribute('visibility', 'visible');
      const vl = hover.querySelector('.ts-vline'); vl.setAttribute('x1', px); vl.setAttribute('x2', px);
      const dot = hover.querySelector('.ts-pt'), cdot = hover.querySelector('.ts-cpt'), hb = hover.querySelector('.ts-hbar');
      dot.setAttribute('visibility', p.value != null ? 'visible' : 'hidden');
      if (p.value != null) { dot.setAttribute('cx', px); dot.setAttribute('cy', y(p.value)); }
      cdot.setAttribute('visibility', d.compare && p.city != null && p.cityCount >= TS_MIN_N ? 'visible' : 'hidden');
      if (d.compare && p.city != null) { cdot.setAttribute('cx', px); cdot.setAttribute('cy', y(p.city)); }
      const bw = Math.max(1, step * 0.72), h = (p.count / maxN) * (vh());
      hb.setAttribute('x', px - bw / 2); hb.setAttribute('width', bw);
      hb.setAttribute('y', vBot - h); hb.setAttribute('height', h);
      const prev = S[i - d.yoySteps];
      const yoy = prev ? tsChange(prev.value, p.value) : null;
      const prem = d.compare ? tsChange(p.city, p.value) : null;
      const unitWord = TS_GRAIN_LABEL[g].toLowerCase();
      tip.innerHTML = `<div class="pf-tip-h">${tsLabel(p.period, g)}${p.partial ? ` <span class="pf-tip-m">(partial ${unitWord})</span>` : ''}</div>
        <div><i style="background:#22d3ee"></i>${d.compare ? 'Selection' : 'All Houston'}: <b>${fmt(p.value)}</b>${yoy ? ` <span style="color:${tsTone(yoy.v)}">${yoy.text} YoY</span>` : ''}</div>
        ${d.compare ? `<div><i style="background:#9ca3af"></i>All Houston: <b>${fmt(p.city)}</b>${prem ? ` <span class="pf-tip-m">· selection ${prem.text}</span>` : ''}</div>` : ''}
        <div class="pf-tip-m">${p.count.toLocaleString()} ${word}${d.compare ? ` · Houston ${Number(p.cityCount || 0).toLocaleString()}` : ''}${p.count && p.count < TS_MIN_N ? ' · thin sample' : ''}</div>`;
      tip.hidden = false;
      const bx = box.getBoundingClientRect();
      const left = (px / W) * rect.width + (rect.left - bx.left);
      const flip = left > bx.width - 230;
      tip.style.left = `${flip ? left - tip.offsetWidth - 14 : left + 14}px`;
      const yv = p.value != null ? y(p.value) : pBot;
      tip.style.top = `${Math.max(0, (yv / H) * rect.height - tip.offsetHeight / 2)}px`;
    };
    const vh = () => vBot - vTop - 2;
    const hide = () => { hover.setAttribute('visibility', 'hidden'); tip.hidden = true; };
    hit.addEventListener('mousemove', show);
    hit.addEventListener('mouseleave', hide);
    hit.addEventListener('touchstart', (e) => { if (e.touches[0]) show(e.touches[0]); }, { passive: true });
    hit.addEventListener('touchmove', (e) => { if (e.touches[0]) show(e.touches[0]); }, { passive: true });
  }

  // ── Houston Market Overview: mortgage rates, today's market from our MLS
  // data, Houston metro indicators and consumer sentiment. Not tied to the
  // filters or the selection; fetched at most once an hour. ──────────────
  let moLoading = null;
  async function loadMarketOverview(force) {
    const host = $('#market-overview');
    if (!host) return;
    const fresh = state.lastOverview && Date.now() - state.lastOverviewAt < 3600e3;
    if (fresh && !force) { if (!host.querySelector('.mo-wrap')) renderMarketOverview(); return; }
    if (moLoading) return moLoading;
    if (!host.querySelector('.mo-wrap')) host.innerHTML = '<div class="empty-state">Loading Houston market data…</div>';
    moLoading = (async () => {
      try { state.lastOverview = await api('/api/market-overview', new URLSearchParams()); state.lastOverviewAt = Date.now(); }
      catch (err) { if (!state.lastOverview) { host.innerHTML = '<div class="empty-state">Market data could not be loaded.</div>'; return; } }
      renderMarketOverview();
      refreshMapWindows();
    })();
    try { await moLoading; } finally { moLoading = null; }
  }

  /** Small line of the last values, for a series' trend at a glance. */
  // `range` = [lo, hi] puts several sparklines on one scale (the two rates).
  function moSpark(hist, color, w = 120, h = 30, range = null) {
    const v = (hist || []).map((x) => x[1]).filter((x) => x != null);
    if (v.length < 2) return '';
    const lo = range ? range[0] : Math.min(...v), hi = range ? range[1] : Math.max(...v), span = hi - lo || 1;
    const pts = v.map((y, i) => `${((i / (v.length - 1)) * (w - 4) + 2).toFixed(1)},${(h - 3 - ((y - lo) / span) * (h - 6)).toFixed(1)}`);
    const last = pts[pts.length - 1].split(',');
    return `<svg class="mo-spark" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" aria-hidden="true"><polyline points="${pts.join(' ')}" fill="none" stroke="${color}" stroke-width="1.6" stroke-linejoin="round"/><circle cx="${last[0]}" cy="${last[1]}" r="2.4" fill="${color}"/></svg>`;
  }

  function renderMarketOverview() {
    const host = $('#market-overview');
    if (!host || !state.lastOverview) return;
    const { snapshot: sn, macro } = state.lastOverview;
    const S = (macro && macro.series) || {};
    const fmtDate = (d, monthOnly) => (d ? new Date(`${d}T00:00:00`).toLocaleDateString('en-US', monthOnly ? { month: 'short', year: 'numeric' } : { month: 'short', day: 'numeric', year: 'numeric' }) : '');
    const quarter = (d) => { const x = new Date(`${d}T00:00:00`); return `Q${Math.floor(x.getMonth() / 3) + 1} ${x.getFullYear()}`; };
    const chg = (a, b, opts = {}) => {       // a = now, b = then
      if (a == null || b == null || (!opts.pts && !b)) return '';
      const d = opts.pts ? a - b : ((a - b) / Math.abs(b)) * 100;
      // Flat only when it rounds to zero at the shown precision (2 decimals for pts, 1 for %).
      if (Math.abs(d) < (opts.pts ? 0.005 : 0.05)) return `<span class="mo-chg flat">±0${opts.pts ? '' : '%'}</span>`;
      const good = opts.upGood == null ? null : (d > 0) === opts.upGood;
      return `<span class="mo-chg ${good == null ? 'flat' : good ? 'up' : 'down'}">${d > 0 ? '▲' : '▼'} ${Math.abs(d).toFixed(opts.pts ? 2 : 1)}${opts.pts ? (opts.unit || '') : '%'}</span>`;
    };
    const num = (v) => (v == null ? '—' : Math.round(v).toLocaleString('en-US'));

    // 1. Mortgage rates: one column per rate, each with its own 12-month
    // chart; both charts share one scale so the gap between them reads true.
    const r30 = S.rate30 || {}, r15 = S.rate15 || {};
    const histVals = (r) => (r.status === 'ok' ? (r.history || []).map((x) => x[1]).filter((x) => x != null) : []);
    const allRates = [...histVals(r30), ...histVals(r15)];
    const rateRange = allRates.length ? [Math.min(...allRates), Math.max(...allRates)] : null;
    const pts = { pts: true, unit: ' pts', upGood: false };
    // Cash Flow amortizes over 30 years (n = 360), so only the 30-year rate offers the button.
    const rateCol = (r, label, color, useButton) => {
      if (r.status !== 'ok') return `<div class="mo-rate"><div class="mo-k">${label}</div><div class="mo-big">—</div><div class="mo-sub">unavailable right now</div></div>`;
      const v = histVals(r);
      return `
        <div class="mo-rate">
          <div class="mo-k"><span class="mo-dot" style="background:${color}"></span>${label}</div>
          <div class="mo-big">${r.value.toFixed(2)}%</div>
          <div class="mo-sub">${chg(r.value, r.prev, pts)} vs 4 weeks · ${chg(r.value, r.yearAgo, pts)} vs a year ago</div>
          <div class="mo-spark-box">${moSpark(r.history, color, 200, 46, rateRange)}
            <div class="mo-sub">last 12 months${v.length ? ` · low ${Math.min(...v).toFixed(2)}% · high ${Math.max(...v).toFixed(2)}%` : ''}</div></div>
          <div class="mo-sub">Freddie Mac, week of ${fmtDate(r.date)}</div>
          ${useButton ? `<button type="button" class="mo-use" data-mo-use-rate="${r.value}">Use ${r.value.toFixed(2)}% in Cash Flow</button>` : ''}
        </div>`;
    };
    const rates = r30.status === 'ok' || r15.status === 'ok' ? `
      <div class="mo-rates">
        ${rateCol(r30, '30-year fixed', '#60a5fa', true)}
        ${rateCol(r15, '15-year fixed', '#a78bfa', false)}
      </div>` : '<div class="empty">Mortgage rates are unavailable right now.</div>';

    // 2. Today's market from our MLS data (all of Houston)
    const fs = sn.forSale, fr = sn.forRent, s90 = sn.sold90, l90 = sn.leased90;
    const tile = (k, v, sc) => `<div class="stat-tile"><div class="k">${k}</div><div class="v">${v}</div><div class="sc">${sc || ''}</div></div>`;
    const moi = s90.monthsOfInventory;
    const moiWord = moi == null ? '' : moi < 4 ? "seller's market" : moi <= 6 ? 'balanced' : "buyer's market";
    const mls = `
      <div class="mo-h">On the market now <span>our MLS data, all of Houston · ${fmtDate(sn.asOf)}</span></div>
      <div class="stat-grid mo-tiles">
        ${tile('For sale', num(fs.count), `median ${money(fs.medianPrice)}`)}
        ${tile('For rent', num(fr.count), `median ${money(fr.medianRent)}/mo`)}
        ${tile('Months of inventory', moi != null ? moi.toFixed(1) : '—', moiWord)}
        ${tile('Listed 90+ days', fs.staleShare != null ? `${Math.round(fs.staleShare * 100)}%` : '—', `${num(fs.fresh30)} new in 30 days`)}
      </div>
      <div class="mo-h">Last 90 days <span>vs the same 90 days a year earlier</span></div>
      <div class="stat-grid mo-tiles">
        ${tile('Homes sold', num(s90.count), chg(s90.count, s90.countPrev, {}))}
        ${tile('Median sold price', money(s90.medianPrice), chg(s90.medianPrice, s90.medianPricePrev, {}))}
        ${tile('Sold vs asking', s90.listToSale != null ? `${s90.listToSale.toFixed(1)}%` : '—', `median ${num(s90.medianDom)} days on market`)}
        ${tile('Median rent leased', `${money(l90.medianRent)}/mo`, `${chg(l90.medianRent, l90.medianRentPrev, {})} · ${num(l90.count)} leases`)}
      </div>`;

    // 3. Houston metro indicators (public data)
    const row = (key, fmt, opts, note) => {
      const x = S[key];
      if (!x || x.status !== 'ok') return `<tr><td>${escapeHtml((x && x.label) || key)}</td><td colspan="3" class="mo-na">unavailable</td></tr>`;
      const when = key === 'hpi' ? quarter(x.date) : fmtDate(x.date, true);
      return `<tr>
        <td>${escapeHtml(x.label.replace(', Houston metro', ''))}${note ? `<div class="mo-sub">${note(x)}</div>` : ''}</td>
        <td class="num"><b>${fmt(x.value)}</b><div class="mo-sub">${when}</div></td>
        <td class="num">${chg(x.value, x.yearAgo, opts)}<div class="mo-sub">vs a year ago</div></td>
        <td class="num"><a href="${x.url}" target="_blank" rel="noopener" class="mo-src">${escapeHtml(x.source)}</a></td>
      </tr>`;
    };
    const cuts = S.priceCuts, act = S.active;
    const cutShare = cuts && act && cuts.status === 'ok' && act.status === 'ok' && act.value ? (cuts.value / act.value) * 100 : null;
    const metro = `
      <div class="mo-h">Houston metro <span>public data, latest release</span></div>
      <table class="mo-table"><tbody>
        ${row('listPrice', (v) => money(v), {})}
        ${row('active', num, {})}
        ${row('newListings', num, {})}
        ${row('priceCuts', num, {}, () => (cutShare != null ? `${cutShare.toFixed(0)}% of active listings` : ''))}
        ${row('dom', (v) => `${Math.round(v)} days`, { upGood: false })}
        ${row('hpi', (v) => v.toFixed(1), { upGood: true }, () => 'FHFA all-transactions index')}
        ${row('unemployment', (v) => `${v.toFixed(1)}%`, { pts: true, unit: ' pts', upGood: false })}
        ${row('permits', num, { upGood: true }, () => 'new single-family homes authorized')}
      </tbody></table>`;

    // 4. Consumer sentiment
    const se = S.sentiment || {};
    let mood = '';
    if (se.status === 'ok') {
      const avg = se.longRunAvg || 85;
      const word = se.value < avg * 0.8 ? 'Pessimistic' : se.value > avg * 1.05 ? 'Optimistic' : 'Near average';
      const color = word === 'Pessimistic' ? '#fb7185' : word === 'Optimistic' ? '#34d399' : '#fbbf24';
      mood = `
        <div class="mo-h">Public sentiment <span>national consumer mood</span></div>
        <div class="mo-mood">
          <div><div class="mo-big sm" style="color:${color}">${se.value.toFixed(1)}</div><div class="mo-sub">${word} · long-run average ${avg.toFixed(0)}</div></div>
          <div class="mo-spark-box">${moSpark(se.history, color, 160, 40)}<div class="mo-sub">last 2 years</div></div>
          <div class="mo-sub mo-mood-txt">University of Michigan consumer sentiment, ${fmtDate(se.date, true)} (${chg(se.value, se.prev, { upGood: true })} vs the month before). Low readings usually mean buyers hold back, which tends to lengthen days on market.</div>
        </div>`;
    }
    host.innerHTML = `<div class="mo-wrap">${rates}${mls}${metro}${mood}
      <div class="footnote">Mortgage rates: Freddie Mac weekly survey. Houston metro: Realtor.com, FHFA, BLS and Census via FRED (Federal Reserve Bank of St. Louis). Our MLS figures cover every area, without the report's filters. This card does not change with the selection.</div></div>`;
    wireMarketOverview(host);
  }

  function wireMarketOverview(root) {
    root.querySelectorAll('[data-mo-use-rate]').forEach((btn) => btn.addEventListener('click', () => {
      const v = Math.round(parseFloat(btn.dataset.moUseRate) * 1000) / 1000;
      if (!isFinite(v)) return;
      invInputs().rate = v;
      invSave();
      renderRentalYield();
      refreshMapWindows();
      toast(`Cash Flow now uses a ${v.toFixed(2)}% mortgage rate.`);
    }));
  }

  // ── Rental Yield & Cash Flow: what a typical home here costs and rents for,
  // and what it would earn with the user's financing assumptions. ──────────
  const INV_KEY = 'resdogs.investor.v1';
  const INV_DEFAULTS = { rate: 6.75, down: 20, exp: 15, ins: 0.6, closing: 3 };
  const INV_INPUTS = [
    ['rate', 'Mortgage rate', '%', 0.125],
    ['down', 'Down payment', '%', 5],
    ['exp', 'Vacancy & upkeep', '% of rent', 1],
    ['ins', 'Insurance', '% of price/yr', 0.1],
  ];
  function invInputs() {
    if (!state.inv) {
      let saved = {};
      try { saved = JSON.parse(localStorage.getItem(INV_KEY) || '{}') || {}; } catch (err) { saved = {}; }
      state.inv = { ...INV_DEFAULTS, ...saved };
    }
    return state.inv;
  }
  function invSave() {
    try { localStorage.setItem(INV_KEY, JSON.stringify(state.inv)); } catch (err) { /* private mode */ }
  }

  /** The numbers for one bedroom group under the current assumptions. */
  function invCalc(g) {
    const a = invInputs();
    const price = g.price, rent = g.rent;
    if (!(price > 0) || !(rent > 0)) return null;
    const taxYear = g.taxYear != null ? g.taxYear : (g.taxRate ? price * g.taxRate / 100 : 0);
    const tax = taxYear / 12, hoa = g.hoaMonth || 0, ins = price * a.ins / 100 / 12;
    const upkeep = rent * a.exp / 100;
    const loan = price * (1 - a.down / 100), r = a.rate / 1200, n = 360;
    const pi = loan <= 0 ? 0 : r > 0 ? loan * r / (1 - Math.pow(1 + r, -n)) : loan / n;
    const noi = (rent - upkeep - hoa - ins) * 12 - taxYear;      // before the mortgage
    const cf = rent - upkeep - hoa - ins - tax - pi;
    const cash = price * (a.down + a.closing) / 100;
    return {
      price, rent, tax, hoa, ins, upkeep, pi, cf, cash, taxEstimated: g.taxYear == null,
      gross: (12 * rent / price) * 100, net: (noi / price) * 100,
      ptr: price / (12 * rent), coc: cash > 0 ? (12 * cf / cash) * 100 : null,
    };
  }

  function renderRentalYield() {
    const host = $('#rental-yield');
    if (!host) return;
    const d = state.lastYield;
    const head = windowHead('yield', d, 'Sales and rentals');
    if (!d || d.status !== 'ok') {
      host.innerHTML = `${head}<div class="empty-state">Not enough sales and rentals in this period to estimate a yield. Try a longer Period.</div>`;
      return;
    }
    const groups = d.groups;
    const g = groups.find((x) => x.key === state.invGroup) || groups[0];
    const c = invCalc(g);
    const a = invInputs();
    const m = (v) => money(v);
    const pct = (v) => (v == null || !isFinite(v) ? '—' : `${v.toFixed(1)}%`);
    const tone = (v) => (v == null ? '' : v >= 0 ? 'color:var(--t-green)' : 'color:var(--t-rose)');
    const thin = (x) => x.salesN < 5 || x.rentN < 5;
    const seg = `<div class="ts-toolbar inv-seg"><span>Home type</span><div class="ts-grain">${groups.map((x) =>
      `<button type="button" class="seg-btn${x.key === g.key ? ' active' : ''}" data-inv-group="${x.key}">${x.key === 'all' ? 'All' : x.label.replace(' beds', '')}</button>`).join('')}</div></div>`;
    const inputs = `<div class="inv-inputs">${INV_INPUTS.map(([k, label, unit, step]) =>
      `<label><span>${label}</span><span class="inv-in"><input type="number" min="0" step="${step}" value="${a[k]}" data-inv="${k}"><em>${unit}</em></span></label>`).join('')}</div>`;
    let body;
    if (!c) {
      body = `<div class="empty-state">No ${g.price ? 'rentals' : 'sales'} for ${g.label.toLowerCase()} in this selection.</div>`;
    } else {
      const line = (k, v, sign) => `<div class="subrow"><span class="k">${k}</span><span class="v">${sign || ''}${m(v)}</span></div>`;
      body = `
        <div class="stat-grid inv-tiles">
          <div class="stat-tile"><div class="k">Gross yield</div><div class="v">${pct(c.gross)}</div><div class="sc">rent ÷ price</div></div>
          <div class="stat-tile"><div class="k">Net yield</div><div class="v">${pct(c.net)}</div><div class="sc">after costs, no loan</div></div>
          <div class="stat-tile"><div class="k">Price-to-rent</div><div class="v">${c.ptr.toFixed(1)}</div><div class="sc">years of rent</div></div>
          <div class="stat-tile"><div class="k">Cash flow</div><div class="v" style="${tone(c.cf)}">${c.cf < 0 ? '−' : ''}${m(Math.abs(c.cf))}/mo</div><div class="sc">cash-on-cash ${pct(c.coc)}</div></div>
        </div>
        <div class="inv-wrap">
          <div class="subpanel inv-break">
            <div class="h" style="color:var(--t-green)">Monthly, ${escapeHtml(g.label.toLowerCase())}</div>
            <div class="stp-rows">
              ${line('Median rent', c.rent, '+')}
              ${line('Mortgage (P&amp;I)', c.pi, '−')}
              ${line(c.taxEstimated ? 'Property tax (from rate)' : 'Property tax', c.tax, '−')}
              ${line('HOA', c.hoa, '−')}
              ${line('Insurance', c.ins, '−')}
              ${line('Vacancy &amp; upkeep', c.upkeep, '−')}
              <div class="subrow inv-total"><span class="k">Cash flow</span><span class="v" style="${tone(c.cf)}">${c.cf < 0 ? '−' : '+'}${m(Math.abs(c.cf))}</span></div>
            </div>
          </div>
          <div class="subpanel inv-break">
            <div class="h" style="color:var(--t-green)">Purchase</div>
            <div class="stp-rows">
              ${line('Median price', c.price)}
              ${line('Cash needed', c.cash)}
              <div class="subrow"><span class="k">Sales · rentals</span><span class="v">${compact(g.salesN)} · ${compact(g.rentN)}</span></div>
            </div>
            ${inputs}
          </div>
        </div>`;
    }
    const table = `<table class="inv-table">
      <thead><tr><th>Home type</th><th>Price</th><th>Rent</th><th>Gross</th><th>Net</th><th>Cash flow</th></tr></thead>
      <tbody>${groups.map((x) => {
        const k = invCalc(x);
        return `<tr data-inv-group="${x.key}" class="${x.key === g.key ? 'active' : ''}${thin(x) ? ' thin' : ''}" title="${thin(x) ? 'Few sales or rentals: treat with care' : ''}">
          <td>${escapeHtml(x.label)}</td><td>${m(x.price)}</td><td>${x.rent ? m(x.rent) + '/mo' : '—'}</td>
          <td>${k ? pct(k.gross) : '—'}</td><td>${k ? pct(k.net) : '—'}</td>
          <td style="${k ? tone(k.cf) : ''}">${k ? `${k.cf < 0 ? '−' : '+'}${m(Math.abs(k.cf))}` : '—'}</td></tr>`;
      }).join('')}</tbody></table>`;
    host.innerHTML = `${head}${seg}${body}${table}
      <div class="footnote">Median sale price and median rent of homes sold and leased in the Period chosen above (${escapeHtml(windowLabel(d.window != null ? d.window : state.yieldDays).toLowerCase())}), with the same filters. Tax is the median tax bill (or the median tax rate × price when bills are missing); HOA is the median fee per month. Mortgage: 30-year fixed. Cash needed: down payment + ${INV_DEFAULTS.closing}% closing costs. Net yield is before the mortgage (a cap rate). Estimates only — not financial advice.</div>`;
    wireRentalYield(host);
  }

  function wireRentalYield(root) {
    root.querySelectorAll('[data-inv-group]').forEach((el) => el.addEventListener('click', () => {
      state.invGroup = el.dataset.invGroup;
      renderRentalYield();
      refreshMapWindows();
    }));
    root.querySelectorAll('input[data-inv]').forEach((el) => el.addEventListener('change', () => {
      const v = parseFloat(el.value);
      if (!isFinite(v) || v < 0) { el.value = invInputs()[el.dataset.inv]; return; }
      invInputs()[el.dataset.inv] = Math.min(el.dataset.inv === 'down' ? 100 : 1000, v);
      invSave();
      renderRentalYield();
      refreshMapWindows();
    }));
  }

  // ── Deal Finder: listings priced furthest below their area's sold $/sqft ──
  function renderDeals() {
    const host = $('#deal-finder');
    if (!host) return;
    const d = state.lastDeals;
    const head = windowHead('deals', d, 'Area medians from sales');
    if (!d || d.status !== 'ok') {
      host.innerHTML = `${head}<div class="empty-state">${escapeHtml((d && d.message) || 'No deals found.')}</div>`;
      return;
    }
    const noBench = d.listed - d.checked;
    const rows = d.deals.map((x, i) => `
      <tr data-deal="${i}" title="Show on the map">
        <td class="deal-n">${i + 1}</td>
        <td><div class="deal-addr">${escapeHtml(x.address)}</div><div class="deal-sub">${escapeHtml([x.city, x.zip].filter(Boolean).join(' '))}${String(x.area) !== String(x.zip) ? ` · ${escapeHtml(x.area)}` : ''}</div></td>
        <td class="num">${money(x.price)}<div class="deal-sub">${[x.beds != null ? `${x.beds} bd` : '', x.baths ? `${x.baths} ba` : '', x.sqft ? `${Math.round(x.sqft).toLocaleString()} sqft` : ''].filter(Boolean).join(' · ')}</div></td>
        <td class="num">${money(x.psf)}<div class="deal-sub">area ${money(x.benchPsf)}</div></td>
        <td class="num"><span class="deal-badge">−${(x.discount * 100).toFixed(0)}%</span></td>
        <td class="num">${x.dom != null ? `${Math.round(x.dom)}d` : '—'}${x.yearBuilt ? `<div class="deal-sub">built ${Math.round(x.yearBuilt)}</div>` : ''}</td>
      </tr>`).join('');
    host.innerHTML = `${head}
      <div class="deal-sum"><b>${d.below.toLocaleString()}</b> of <b>${d.checked.toLocaleString()}</b> homes for sale are priced below their area's median sold $/sqft. The ${d.deals.length} furthest below:</div>
      <table class="deal-table">
        <thead><tr><th></th><th>Listing</th><th class="num">Asking</th><th class="num">$/sqft</th><th class="num">Below</th><th class="num">Listed</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      <div class="footnote">Asking price per sqft vs the median sold price per sqft in the same area (current boundary, same filters, sold in the Period chosen above, at least ${d.minBench} sales). Listings more than ${Math.round(d.maxDiscount * 100)}% below are left out as likely data errors${noBench > 0 ? `; ${noBench.toLocaleString()} listings are in areas with too few sales to compare` : ''}. A low price per sqft can also mean needed repairs, a small lot or a manufactured home — check before acting. Click a listing to see it on the map.</div>`;
    wireDeals(host);
  }

  function wireDeals(root) {
    root.querySelectorAll('[data-deal]').forEach((el) => el.addEventListener('click', () => {
      const x = (state.lastDeals && state.lastDeals.deals || [])[Number(el.dataset.deal)];
      if (x) showDeal(x);
    }));
  }

  function showDeal(x) {
    if (x.lat == null || x.lng == null) { toast('This listing has no map location.'); return; }
    const host = $('.map-host');
    if (host) host.scrollIntoView({ behavior: 'smooth', block: 'center' });
    const map = state.map;
    map.flyTo({ center: [x.lng, x.lat], zoom: Math.max(map.getZoom(), 15.5), speed: 1.4 });
    if (!state.dealPopup) state.dealPopup = new maplibregl.Popup({ closeButton: true, closeOnClick: false, offset: 10, maxWidth: '280px' });
    state.dealPopup.setLngLat([x.lng, x.lat]).setHTML(`
      <div style="font-weight:700">${escapeHtml(x.address)}</div>
      <div>${escapeHtml([x.city, x.zip].filter(Boolean).join(' '))}</div>
      <div style="margin-top:.25rem">Asking <b>${money(x.price)}</b> · ${money(x.psf)}/sqft</div>
      <div>Area median sold ${money(x.benchPsf)}/sqft · <b style="color:var(--t-amber)">−${(x.discount * 100).toFixed(0)}%</b></div>
      <div style="color:var(--fg-muted)">${x.dom != null ? `Listed ${Math.round(x.dom)} days` : ''}${x.mls ? ` · MLS ${escapeHtml(x.mls)}` : ''}</div>`).addTo(map);
  }

  // ── Top Areas — Forecast Comparison (Real_Stat's "Forecast Comparison —
  // Selected Polygons"): one Prophet summary per area, ranked. ─────────────
  const FC_SORTS = ['Annual %', 'Annual Δ', 'R²', 'Baseline', '3-yr Forecast', 'Region'];
  const FC_COL = { 'Annual %': 1, 'Annual Δ': 2, 'R²': 3, 'Baseline': 4, '3-yr Forecast': 5 };
  let fcCmpSeq = 0;

  async function loadForecastComparison() {
    const host = $('#top-areas');
    if (!host) return;
    const seq = ++fcCmpSeq;
    host.innerHTML = '<div class="empty-state">Comparing forecasts…</div>';
    const params = filterQuery();
    params.set('boundary', state.boundary);
    params.set('metric', state.metric);
    params.set('selected', selectedIds().join('|'));
    let data;
    try { data = await api('/api/forecast-comparison', params, { timeout: REPORT_TIMEOUT_MS }); }
    catch (err) { data = { status: 'error', message: 'The forecast comparison could not be loaded.' }; }
    if (seq !== fcCmpSeq) return;
    state.lastComparison = data;
    renderForecastComparison();
    refreshMapWindows();
  }

  /** Real_Stat's value formats: compact money, ratio to 3 decimals, days. */
  function cmpFmt(v) {
    const m = state.metric;
    if (v == null || !isFinite(v)) return '—';
    if (m === 'Rent-to-Sale Ratio') return v.toFixed(3);
    if (/Days On Market|Days on Market/.test(m)) return `${Math.round(v).toLocaleString()} days`;
    const sgn = v < 0 ? '-' : '', a = Math.abs(v);
    if (a >= 1e6) { const x = a / 1e6; return `${sgn}$${Math.abs(x - Math.round(x)) > 1e-9 ? x.toFixed(1) : Math.round(x)}M`; }
    if (a >= 1e3) return `${sgn}$${Math.round(a / 1e3)}K`;
    return `${sgn}$${/Sqft/.test(m) && a < 100 ? a.toFixed(2) : Math.round(a)}`;   // $/sqft rents need cents
  }
  const cmpDelta = (v) => `${v >= 0 ? '+' : ''}${cmpFmt(v)}/yr`;

  function renderForecastComparison() {
    const host = $('#top-areas');
    const d = state.lastComparison;
    if (!host) return;
    if (!d || d.status !== 'ok') {
      host.innerHTML = `<div class="empty-state">${escapeHtml((d && d.message) || 'Not enough data.')}</div>`;
      return;
    }
    const label = (pid) => {
      const f = state.features[pid];
      return (f && f.properties && (f.properties.label || f.properties.name)) || `Area ${pid}`;
    };
    let rows = d.rows.map((r) => ({ pid: r[0], v: r, region: label(r[0]) }));
    const sort = state.fcSort || { col: 'Annual %', asc: false };
    const key = (r) => (sort.col === 'Region' ? r.region.toLowerCase() : r.v[FC_COL[sort.col]]);
    const cmp = (a, b) => { const x = key(a), y = key(b); return (x < y ? -1 : x > y ? 1 : 0) * (sort.asc ? 1 : -1); };
    const total = rows.length;
    if (rows.length > 10) {
      // Real_Stat: always keep the extremes of the key columns, fill the rest by sort order.
      const ext = new Set();
      ['Annual %', '3-yr Forecast', 'Annual Δ', 'Baseline'].forEach((c) => {
        const i = FC_COL[c];
        ext.add(rows.reduce((m, r) => (r.v[i] > m.v[i] ? r : m)).pid);
        ext.add(rows.reduce((m, r) => (r.v[i] < m.v[i] ? r : m)).pid);
      });
      const rest = rows.filter((r) => !ext.has(r.pid)).sort(cmp).slice(0, Math.max(0, 10 - ext.size));
      rows = rows.filter((r) => ext.has(r.pid)).concat(rest);
    }
    rows.sort(cmp);
    const cardCol = sort.col === 'Region' ? 'Annual %' : sort.col;
    const labels = {
      'Annual %': ['▲ Fastest / growing', '▼ Slowest / declining', (v) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%/yr`],
      'Annual Δ': ['▲ Highest annual gain', '▼ Lowest annual gain', cmpDelta],
      'R²': ['▲ Most reliable model', '▼ Least reliable model', (v) => v.toFixed(2)],
      'Baseline': ['▲ Highest baseline', '▼ Lowest baseline', cmpFmt],
      '3-yr Forecast': ['▲ Highest 3-yr forecast', '▼ Lowest 3-yr forecast', cmpFmt],
    }[cardCol];
    const top = rows[0], bot = rows[rows.length - 1];
    const box = (r, cls, lbl) => `<div class="cmp-box ${cls}" data-pid="${r.pid}" title="Select ${escapeHtml(r.region)} on the map">
        <div class="cmp-box-l">${lbl}</div><div class="cmp-box-r">${escapeHtml(r.region)}</div>
        <div class="cmp-box-v">${labels[2](r.v[FC_COL[cardCol]])}</div>
        <div class="cmp-box-s">Annual % ${r.v[1] >= 0 ? '+' : ''}${r.v[1].toFixed(2)}%/yr · 3-yr ${cmpFmt(r.v[5])}</div></div>`;
    // bar chart of the sort column (Real_Stat: green gains / red losses; blue for levels)
    const bi = FC_COL[cardCol];
    const vals = rows.map((r) => r.v[bi]);
    const signed = ['Annual %', 'Annual Δ', 'R²'].includes(cardCol);
    const vmax = Math.max(...vals, 0), vmin = Math.min(...vals, 0);
    const W = 600, H = 210, pl = 8, pr = 8, pt = 18, pb = 70;
    const span = (vmax - vmin) || 1;
    const yv = (v) => pt + (1 - (v - vmin) / span) * (H - pt - pb);
    const bw = (W - pl - pr) / rows.length;
    const barColor = (v) => (cardCol === 'R²' ? (v >= 0.4 ? '#00c48c' : '#ff5c33') : signed ? (v >= 0 ? '#00c48c' : '#ff5c33') : '#4a9eff');
    const bars = rows.map((r, i) => {
      const v = r.v[bi], x = pl + i * bw + bw * 0.15, w = bw * 0.7;
      const y1 = yv(Math.max(v, 0)), y2 = yv(Math.min(v, 0));
      const txt = labels[2](v);
      const lx = x + w / 2, ly = H - pb + 10;
      return `<g class="cmp-bar" data-pid="${r.pid}"><title>${escapeHtml(r.region)}: ${txt}</title>
        <rect x="${x.toFixed(1)}" y="${y1.toFixed(1)}" width="${w.toFixed(1)}" height="${Math.max(1, y2 - y1).toFixed(1)}" rx="2" fill="${barColor(v)}"/>
        <text x="${lx.toFixed(1)}" y="${(v >= 0 ? y1 - 4 : y2 + 11).toFixed(1)}" text-anchor="middle" font-size="10" fill="#d1d5db">${txt}</text>
        <text transform="translate(${lx.toFixed(1)},${ly.toFixed(1)}) rotate(-35)" text-anchor="end" font-size="10" fill="#9ca3af">${escapeHtml(r.region.length > 22 ? r.region.slice(0, 21) + '…' : r.region)}</text></g>`;
    }).join('');
    const zero = signed ? `<line x1="${pl}" x2="${W - pr}" y1="${yv(0).toFixed(1)}" y2="${yv(0).toFixed(1)}" stroke="#666" stroke-dasharray="4 3"/>` : '';
    const r2 = (v) => `${v.toFixed(2)} ${v < 0.4 ? '<span class="cmp-warn" title="R² below 0.40: low reliability">⚠</span>' : '<span class="cmp-ok">✓</span>'}`;
    host.innerHTML = `
      <div class="cmp-controls">
        <label>Sort by <select data-fc-sort="col">${FC_SORTS.map((c) => `<option${c === sort.col ? ' selected' : ''}>${c}</option>`).join('')}</select></label>
        <label class="check"><input type="checkbox" data-fc-sort="asc"${sort.asc ? ' checked' : ''}/> Ascending</label>
      </div>
      <div class="cmp-boxes">${box(top, 'up', labels[0])}${rows.length > 1 ? box(bot, 'down', labels[1]) : ''}</div>
      <div class="cmp-table-wrap"><table class="cmp-table">
        <thead><tr><th>#</th><th>Region</th><th>Baseline</th><th>Annual Δ</th><th>Annual %</th><th>R²</th><th>3-yr Forecast</th></tr></thead>
        <tbody>${rows.map((r, i) => `<tr data-pid="${r.pid}" title="Select ${escapeHtml(r.region)} on the map">
          <td>${i + 1}</td><td class="cmp-region">${escapeHtml(r.region)}</td><td>${cmpFmt(r.v[4])}</td>
          <td class="${r.v[2] >= 0 ? 'pos' : 'neg'}">${cmpDelta(r.v[2])}</td>
          <td class="${r.v[1] >= 0 ? 'pos' : 'neg'}">${r.v[1] >= 0 ? '+' : ''}${r.v[1].toFixed(2)}%</td>
          <td>${r2(r.v[3])}</td><td>${cmpFmt(r.v[5])}</td></tr>`).join('')}</tbody></table></div>
      <svg class="cmp-chart" viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block">${zero}${bars}</svg>
      <div class="footnote">Prophet trend + seasonal model per area (as in Real_Stat), fitted on full history${d.computedAt ? ` (computed ${d.computedAt})` : ''}; areas missing from that cache are fitted on the selected Time Period. R² below 0.40 = low reliability.
        ${total > 10 ? ` Showing 10 of ${total.toLocaleString()} ${d.allAreas ? 'areas (no selection: all areas)' : 'selected areas'}: the extremes are always included.` : ''}${d.skipped ? ` ${d.skipped} area(s) not fitted (no cached forecast${state.period && ['30d', '90d', '6m', 'ytd'].includes(state.period) ? '; Time Period under 1 year' : ''}).` : ''} Click a row or bar to select that area.</div>`;
  }

  function onComparisonSort(el) {
    const cur = state.fcSort || { col: 'Annual %', asc: false };
    state.fcSort = el.dataset.fcSort === 'col' ? { ...cur, col: el.value } : { ...cur, asc: el.checked };
    renderForecastComparison();
    refreshMapWindows();
  }

  /** Select one area by poly_id, exactly like clicking its polygon. */
  function selectPoly(pid) {
    if (!state.features[pid]) return;
    if (isHiddenArea(pid)) { toast('That area is hidden by the Scale Range filter.'); return; }
    if (state.multiSelect) {
      if (state.selected.has(pid)) state.selected.delete(pid);
      else state.selected.add(pid);
    } else {
      state.selected = new Set([pid]);
    }
    syncSelection();
    if (state.reportOpen) renderReport();
  }

  /** Year Built — a pie of homes per decade of construction ("1970–1979").
   *  Each decade keeps its color in every area (violet = oldest, cyan =
   *  newest). The slice under the pointer, or its legend row, slides out and
   *  its numbers show above the legend. */
  const YB_DECADE_COLORS = ['#6d28d9', '#7c3aed', '#9333ea', '#c026d3', '#db2777', '#e11d48',
    '#ea580c', '#d97706', '#ca8a04', '#65a30d', '#059669', '#0891b2'];
  const ybColor = (b) => {
    const i = b.from == null ? 0 : Math.round((b.from - 1920) / 10) + 1;     // "Before 1920" = 0
    return YB_DECADE_COLORS[Math.max(0, Math.min(YB_DECADE_COLORS.length - 1, i))];
  };

  function renderYearBuilt(buckets) {
    const host = $('#year-built');
    const rows = (buckets || []).filter((b) => b && b.bucket);
    const total = rows.reduce((a, b) => a + b.count, 0);
    if (!total) { host.innerHTML = '<div class="empty-state">No year-built data for this selection.</div>'; return; }
    const top = rows.reduce((a, b) => (b.count > a.count ? b : a), rows[0]);
    const cx = 110, cy = 110, r = 92, pop = 9;
    let start = -Math.PI / 2;                       // first slice starts at 12 o'clock
    const slices = [];
    rows.forEach((b, i) => {
      const pct = (100 * b.count) / total;
      const s = { i, b, pct, color: ybColor(b), d: '' };
      if (b.count) {
        const angle = (b.count / total) * Math.PI * 2;
        const end = start + angle, mid = start + angle / 2;
        const pt = (a) => `${(cx + r * Math.cos(a)).toFixed(2)},${(cy + r * Math.sin(a)).toFixed(2)}`;
        s.d = angle >= Math.PI * 2 - 1e-6
          ? `M${cx - r},${cy}a${r},${r} 0 1,0 ${2 * r},0a${r},${r} 0 1,0 ${-2 * r},0Z`   // one decade = full circle
          : `M${cx},${cy}L${pt(start)}A${r},${r} 0 ${angle > Math.PI ? 1 : 0},1 ${pt(end)}Z`;
        s.dx = (pop * Math.cos(mid)).toFixed(2); s.dy = (pop * Math.sin(mid)).toFixed(2);
        s.lx = cx + r * 0.66 * Math.cos(mid); s.ly = cy + r * 0.66 * Math.sin(mid);
        start = end;
      }
      slices.push(s);
    });
    const tip = (s) => `${s.b.bucket}: ${s.b.count.toLocaleString()} properties (${s.pct.toFixed(1)}%)`;
    const dflt = `${total.toLocaleString()} properties with a year built · most built ${top.bucket}`;
    host.innerHTML = `
      <div class="yb-wrap" data-total="${total}">
        <svg class="yb-pie" viewBox="0 0 220 220" role="img" aria-label="Homes by decade built">
          ${slices.filter((s) => s.d).map((s) => `<g class="yb-slice" data-i="${s.i}" style="--dx:${s.dx}px;--dy:${s.dy}px">
            <path d="${s.d}" fill="${s.color}" stroke="#0b1220" stroke-width="1.5"/>
            ${s.pct >= 6 ? `<text x="${s.lx.toFixed(1)}" y="${(s.ly + 4).toFixed(1)}" text-anchor="middle" font-size="11.5" font-weight="700" fill="#fff">${Math.round(s.pct)}%</text>` : ''}
            <title>${tip(s)}</title></g>`).join('')}
        </svg>
        <div class="yb-side">
          <div class="yb-readout" data-default="${escapeHtml(dflt)}">${escapeHtml(dflt)}</div>
          ${slices.map((s) => `<div class="yb-row" data-i="${s.i}" data-tip="${tip(s)}">
            <span class="yb-sw" style="background:${s.color}"></span>
            <span class="yb-name">${escapeHtml(s.b.bucket)}</span>
            <span class="yb-n">${s.b.count.toLocaleString()}</span>
            <span class="yb-p">${s.pct.toFixed(1)}%</span></div>`).join('')}
        </div>
      </div>`;
    wireYearBuilt(host);
  }

  /** Hover a slice or a legend row: pop the slice, highlight the row, show its numbers. */
  function wireYearBuilt(root) {
    const wrap = root.querySelector('.yb-wrap');
    if (!wrap) return;
    const readout = wrap.querySelector('.yb-readout');
    const set = (i) => {
      wrap.querySelectorAll('.yb-slice, .yb-row').forEach((el) => el.classList.toggle('active', el.dataset.i === i));
      const row = i == null ? null : wrap.querySelector(`.yb-row[data-i="${i}"]`);
      readout.textContent = row ? row.dataset.tip : readout.dataset.default;
      readout.classList.toggle('on', !!row);
    };
    wrap.querySelectorAll('.yb-slice, .yb-row').forEach((el) => {
      el.addEventListener('mouseenter', () => set(el.dataset.i));
      el.addEventListener('mouseleave', () => set(null));
    });
  }

  /** Month-to-Month Comparison (was "5-Year Forecast": it never forecast —
   *  it compares the months of each year). The real forecast is below. */
  const FC_MONTHS = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const FC_COLORS = ['#2c7be5','#f59e0b','#10b981','#fb923c','#a855f7','#eab308','#0ea5e9','#f472b6','#84cc16','#ec4899','#8b5cf6','#facc15'];
  let fcHiddenMonths = new Set();

  function monthlyChartSvg(monthly) {
    const years = Array.from(new Set(monthly.map((d) => d.year))).sort();
    if (!years.length) return '<div class="empty-state">No monthly data for this selection.</div>';
    const W = 1200, H = 230, pl = 46, pr = 12, pt = 12, pb = 26;
    const plotW = W - pl - pr, plotH = H - pt - pb;
    const visible = monthly.filter((d) => !fcHiddenMonths.has(d.month));
    const max = Math.max(...visible.map((d) => d.count), 1);
    const gw = plotW / years.length;
    const bw = Math.max(2, (gw * 0.88) / 12);
    const yFor = (v) => pt + plotH - (v / max) * plotH;
    const grid = [0, 0.25, 0.5, 0.75, 1].map((f) =>
      `<line x1="${pl}" x2="${W - pr}" y1="${yFor(max * f).toFixed(1)}" y2="${yFor(max * f).toFixed(1)}" stroke="#ffffff14"/>` +
      `<text x="${pl - 6}" y="${(yFor(max * f) + 3).toFixed(1)}" fill="#6b7280" font-size="10" text-anchor="end">${Math.round(max * f)}</text>`
    ).join('');
    const bars = visible.map((d) => {
      const gi = years.indexOf(d.year), mi = d.month - 1;
      const x = pl + gi * gw + gw * 0.06 + mi * bw;
      const h = Math.max(1, (d.count / max) * plotH);
      return `<rect class="fc-bar" data-y="${d.year}" data-m="${d.month}" data-n="${d.count}" data-v="${d.value == null ? '' : d.value}" x="${x.toFixed(1)}" y="${(pt + plotH - h).toFixed(1)}" width="${(bw * 0.92).toFixed(1)}" height="${h.toFixed(1)}" fill="${FC_COLORS[mi]}" rx="1"/>`;
    }).join('');
    const labels = years.map((yr, i) => `<text class="fc-year" data-year="${yr}" x="${(pl + i * gw + gw / 2).toFixed(1)}" y="${H - 4}" fill="#9ca3af" font-size="11" text-anchor="middle" style="cursor:pointer">${yr}</text>`).join('');
    return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block">${grid}${bars}${labels}</svg>`;
  }

  function renderForecast(f, monthly) {
    const host = $('#forecast');
    if (!monthly || !monthly.length) {
      host.innerHTML = '<div class="empty-state">No monthly data for this selection.</div>';
      return;
    }
    const legend = FC_MONTHS.map((m, i) =>
      `<button type="button" class="fc-chip${fcHiddenMonths.has(i + 1) ? ' off' : ''}" data-month="${i + 1}"><span class="fc-dot" style="background:${FC_COLORS[i]}"></span>${m}</button>`
    ).join('');
    host.innerHTML = `
      <div class="fc-legend">${legend}</div>
      <div class="fc-chart" style="position:relative;margin-top:.6rem">
        ${monthlyChartSvg(monthly)}
        <div class="fc-tip" hidden></div>
      </div>
      <table class="fc-table">
        <thead><tr><th>Year</th><th>Properties</th><th>Median</th></tr></thead>
        <tbody>
          ${(f && f.periods ? f.periods : []).map((p, i) => `<tr class="fc-row" data-year="${p}">
            <td>${p}</td><td>${Number((f.counts || [])[i] || 0).toLocaleString()}</td>
            <td>${f.actual[i] == null ? '—' : formatValue(state.metric, f.actual[i])}</td></tr>`).join('')}
        </tbody>
      </table>
      <div class="footnote">Properties closed per month and year (real uploaded data). Hover a bar for its numbers; click a month to show/hide it; click a year (bar chart or list) to filter the report.</div>`;
    host.querySelectorAll('.fc-row').forEach((row) => row.addEventListener('click', () => applyYearPeriod(Number(row.dataset.year))));
    host.querySelectorAll('[data-month]').forEach((b) => b.addEventListener('click', () => {
      const m = Number(b.dataset.month);
      if (fcHiddenMonths.has(m)) fcHiddenMonths.delete(m); else fcHiddenMonths.add(m);
      renderForecast(f, monthly);
    }));
    const tip = host.querySelector('.fc-tip');
    const box = host.querySelector('.fc-chart');
    host.querySelectorAll('.fc-bar').forEach((bar) => {
      bar.addEventListener('mousemove', (ev) => {
        const r = box.getBoundingClientRect();
        const m = Number(bar.dataset.m), n = Number(bar.dataset.n);
        const v = bar.dataset.v ? Number(bar.dataset.v) : null;
        tip.innerHTML = `<b>${FC_MONTHS[m - 1]} ${bar.dataset.y}</b><br>${n.toLocaleString()} properties` +
          (v != null ? `<br>median ${formatValue(state.metric, v)}` : '');
        tip.hidden = false;
        tip.style.left = `${Math.min(r.width - 150, ev.clientX - r.left + 12)}px`;
        tip.style.top = `${ev.clientY - r.top + 12}px`;
      });
      bar.addEventListener('mouseleave', () => { tip.hidden = true; });
    });
    host.querySelectorAll('.fc-year').forEach((el) => el.addEventListener('click', () => {
      applyYearPeriod(Number(el.dataset.year));
    }));
  }

  /** Forecast (next 5 years) — Real_Stat's Prophet model, fitted on the
   *  selection's median per period over the report's Time Period. Loaded
   *  after the rest of the report (a fit takes a second or two). */
  let forecastSeq = 0;

  async function loadProphetForecast() {
    const host = $('#prophet-forecast');
    if (!host) return;
    const seq = ++forecastSeq;
    host.innerHTML = '<div class="empty-state">Computing the forecast…</div>';
    const params = filterQuery();
    params.set('boundary', state.boundary);
    params.set('metric', state.metric);
    params.set('selected', selectedIds().join('|'));
    let data;
    try {
      data = await api('/api/forecast', params, { timeout: REPORT_TIMEOUT_MS });
    } catch (err) {
      data = { status: 'error', message: 'The forecast could not be loaded.' };
    }
    if (seq !== forecastSeq) return;          // a newer report replaced this one
    state.lastForecast = data;
    renderProphetForecast(data);
    refreshMapWindows();
  }

  function renderProphetForecast(d) {
    const host = $('#prophet-forecast');
    if (d && d.status === 'short_period') {
      host.innerHTML = `<div class="pf-warning" role="status"><span aria-hidden="true">⚠</span>${escapeHtml(d.message)}</div>`;
      return;
    }
    if (!d || d.status !== 'ok') {
      host.innerHTML = `<div class="empty-state">${escapeHtml((d && d.message) || 'Not enough data.')}</div>`;
      return;
    }
    const fitted = d.fitted || [], future = d.forecast || [];
    const all = fitted.concat(future);
    const W = 1200, H = 260, pl = 64, pr = 14, pt = 14, pb = 30;
    const t = (p) => new Date(`${p}T00:00:00`).getTime();
    const t0 = t(all[0].period), t1 = t(all[all.length - 1].period);
    const vals = all.flatMap((r) => [r.lo, r.hi, r.yhat].concat(r.trend != null ? [r.trend] : [])).concat((d.actual || []).map((a) => a.value));
    let lo = Math.min(...vals), hi = Math.max(...vals);
    if (hi <= lo) hi = lo + 1;
    const pad = (hi - lo) * 0.06; lo = Math.max(0, lo - pad); hi += pad;
    const x = (p) => pl + ((t(p) - t0) / Math.max(1, t1 - t0)) * (W - pl - pr);
    const y = (v) => pt + (1 - (v - lo) / (hi - lo)) * (H - pt - pb);
    const line = (rows) => rows.map((r, i) => `${i ? 'L' : 'M'}${x(r.period).toFixed(1)},${y(r.yhat).toFixed(1)}`).join('');
    const band = all.map((r, i) => `${i ? 'L' : 'M'}${x(r.period).toFixed(1)},${y(r.hi).toFixed(1)}`).join('')
      + all.slice().reverse().map((r) => `L${x(r.period).toFixed(1)},${y(r.lo).toFixed(1)}`).join('') + 'Z';
    // Join the forecast to the last fitted point so the line is continuous.
    const futureLine = fitted.length ? [fitted[fitted.length - 1]].concat(future) : future;
    // Trend: Prophet's trend component (the curve without its seasonal
    // wiggle), drawn across history and forecast. Green = rising, red = falling,
    // judged over the 5 forecast years.
    const hasTrend = all.length && all[0].trend != null;
    const trStart = fitted.length ? fitted[fitted.length - 1].trend : (all[0] || {}).trend;
    const trEnd = future.length ? future[future.length - 1].trend : trStart;
    const trYears = future.length ? (t(future[future.length - 1].period) - t((fitted[fitted.length - 1] || future[0]).period)) / (365.25 * 86400000) : 0;
    const trPct = hasTrend && trStart > 0 && trYears > 0 ? (Math.pow(trEnd / trStart, 1 / trYears) - 1) * 100 : 0;
    const trUp = trPct >= 0;
    const trColor = Math.abs(trPct) < 0.25 ? '#9ca3af' : trUp ? '#34d399' : '#fb7185';
    const trWord = Math.abs(trPct) < 0.25 ? 'Flat trend' : trUp ? 'Upward trend' : 'Downward trend';
    const trendPath = hasTrend ? all.map((r, i) => `${i ? 'L' : 'M'}${x(r.period).toFixed(1)},${y(r.trend).toFixed(1)}`).join('') : '';
    const grid = [0, 0.25, 0.5, 0.75, 1].map((f) => {
      const v = lo + (hi - lo) * f;
      return `<line x1="${pl}" x2="${W - pr}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}" stroke="#ffffff14"/>`
        + `<text x="${pl - 6}" y="${(y(v) + 3).toFixed(1)}" fill="#6b7280" font-size="11" text-anchor="end">${formatValue(state.metric, v)}</text>`;
    }).join('');
    const y0 = new Date(t0).getFullYear(), y1 = new Date(t1).getFullYear();
    const years = [];
    for (let yr = y0 + 1; yr <= y1; yr++) years.push(yr);
    const xlabels = years.map((yr) => `<line x1="${x(`${yr}-01-01`).toFixed(1)}" x2="${x(`${yr}-01-01`).toFixed(1)}" y1="${pt}" y2="${H - pb}" stroke="#ffffff0d"/>`
      + `<text x="${x(`${yr}-01-01`).toFixed(1)}" y="${H - 10}" fill="#9ca3af" font-size="11" text-anchor="middle">${yr}</text>`).join('');
    const split = fitted.length ? x(fitted[fitted.length - 1].period) : pl;
    const dots = (d.actual || []).map((a) => `<circle cx="${x(a.period).toFixed(1)}" cy="${y(a.value).toFixed(1)}" r="2.2" fill="#9ca3af" opacity=".55"/>`).join('');
    const s = d.summary || {};
    const pct = (v) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;
    host.innerHTML = `
      <div class="pf-legend">
        <span><i class="pf-sw" style="background:#a78bfa33"></i>80% interval</span>
        <span><i class="pf-ln" style="background:#60a5fa"></i>Fitted</span>
        <span><i class="pf-ln" style="background:#c084fc"></i>Forecast</span>
        <span><i class="pf-dot"></i>Actual median</span>
        ${hasTrend ? `<span><i class="pf-ln pf-ln-dash" style="color:${trColor}"></i>Trend</span>
        <span class="pf-trend-badge" style="color:${trColor};border-color:${trColor}66">${trUp ? '▲' : '▼'} ${trWord} · ${trPct >= 0 ? '+' : ''}${trPct.toFixed(1)}%/yr</span>` : ''}
      </div>
      <div class="pf-chart" data-geo="${[W, H, pl, pr, pt, pb, t0, t1, lo, hi].join(',')}">
      <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block">
        ${grid}${xlabels}
        <rect x="${split.toFixed(1)}" y="${pt}" width="${(W - pr - split).toFixed(1)}" height="${H - pt - pb}" fill="#c084fc" opacity=".04"/>
        <path d="${band}" fill="#a78bfa" opacity=".2"/>
        ${dots}
        <path d="${line(fitted)}" fill="none" stroke="#60a5fa" stroke-width="2.2"/>
        <path d="${line(futureLine)}" fill="none" stroke="#c084fc" stroke-width="2.6"/>
        ${hasTrend ? `<path d="${trendPath}" fill="none" stroke="${trColor}" stroke-width="2.4" stroke-dasharray="9 6" opacity=".95"/>` : ''}
        <g class="pf-hover" visibility="hidden">
          <line class="pf-vline" y1="${pt}" y2="${H - pb}" stroke="#e5e7eb" stroke-opacity=".45" stroke-dasharray="4 4"/>
          <circle class="pf-band-hi" r="3" fill="#a78bfa"/><circle class="pf-band-lo" r="3" fill="#a78bfa"/>
          <circle class="pf-pt" r="5.5" stroke="#0b1220" stroke-width="2"/>
        </g>
        <rect class="pf-hit" x="${pl}" y="${pt}" width="${W - pl - pr}" height="${H - pt - pb}" fill="transparent"/>
      </svg>
      <div class="pf-tip" hidden></div>
      </div>
      ${s && s.baseline != null ? `<div class="stat-grid pf-stats">
        <div class="stat-tile"><div class="k">Annual trend</div><div class="v" style="color:${s.annual_pct >= 0 ? 'var(--t-green)' : 'var(--t-rose)'}">${pct(s.annual_pct)}/yr</div></div>
        <div class="stat-tile"><div class="k">Now (fitted)</div><div class="v">${formatValue(state.metric, s.baseline)}</div></div>
        <div class="stat-tile"><div class="k">In 3 years</div><div class="v">${formatValue(state.metric, Math.max(0, s.forecast_3yr))}</div></div>
        <div class="stat-tile"><div class="k">Fit (R²)</div><div class="v">${s.r2.toFixed(2)}</div></div>
      </div>` : ''}
      <div class="footnote">Prophet model (as in Real_Stat), fitted on ${Number(s.periods || (d.actual || []).length).toLocaleString()} ${fitted.length && future.length && (t(future[1] ? future[1].period : future[0].period) - t(future[0].period)) < 15 * 86400000 ? 'weekly' : 'monthly'} medians (${Number(s.samples || 0).toLocaleString()} closings) over the selected Time Period, projected 5 years ahead. Point at the chart to read a month.</div>`;
    wireForecastHover(host, d);
  }

  /** Point anywhere on the forecast chart: a guide line, a dot on the fitted
   *  or forecast curve, and that month's value, 80% range and actual median. */
  function wireForecastHover(root, d) {
    const box = root.querySelector('.pf-chart');
    if (!box || !d || d.status !== 'ok') return;
    const svg = box.querySelector('svg');
    const hit = box.querySelector('.pf-hit');
    const hover = box.querySelector('.pf-hover');
    const tip = box.querySelector('.pf-tip');
    const [W, H, pl, pr, pt, pb, t0, t1, lo, hi] = box.dataset.geo.split(',').map(Number);
    const t = (p) => new Date(`${p}T00:00:00`).getTime();
    const x = (ms) => pl + ((ms - t0) / Math.max(1, t1 - t0)) * (W - pl - pr);
    const y = (v) => pt + (1 - (v - lo) / (hi - lo)) * (H - pt - pb);
    const actual = new Map((d.actual || []).map((a) => [a.period, a]));
    const rows = (d.fitted || []).map((r) => ({ ...r, kind: 'Fitted', color: '#60a5fa' }))
      .concat((d.forecast || []).map((r) => ({ ...r, kind: 'Forecast', color: '#c084fc' })))
      .map((r) => ({ ...r, ms: t(r.period) }));
    if (!rows.length) return;
    const weekly = rows.length > 1 && rows[1].ms - rows[0].ms < 15 * 86400000;
    const label = (p) => new Date(`${p}T00:00:00`).toLocaleDateString('en-US',
      weekly ? { month: 'short', day: 'numeric', year: 'numeric' } : { month: 'short', year: 'numeric' });
    const fmt = (v) => formatValue(state.metric, v);
    const show = (ev) => {
      const rect = svg.getBoundingClientRect();
      const sx = ((ev.clientX - rect.left) / rect.width) * W;          // screen -> chart units
      const ms = t0 + ((sx - pl) / (W - pl - pr)) * (t1 - t0);
      let best = rows[0];
      for (const r of rows) if (Math.abs(r.ms - ms) < Math.abs(best.ms - ms)) best = r;
      const px = x(best.ms);
      hover.setAttribute('visibility', 'visible');
      hover.querySelector('.pf-vline').setAttribute('x1', px);
      hover.querySelector('.pf-vline').setAttribute('x2', px);
      const dot = hover.querySelector('.pf-pt');
      dot.setAttribute('cx', px); dot.setAttribute('cy', y(best.yhat)); dot.setAttribute('fill', best.color);
      hover.querySelector('.pf-band-hi').setAttribute('cx', px); hover.querySelector('.pf-band-hi').setAttribute('cy', y(best.hi));
      hover.querySelector('.pf-band-lo').setAttribute('cx', px); hover.querySelector('.pf-band-lo').setAttribute('cy', y(best.lo));
      const a = actual.get(best.period);
      tip.innerHTML = `<div class="pf-tip-h">${label(best.period)}</div>
        <div><i style="background:${best.color}"></i>${best.kind}: <b>${fmt(best.yhat)}</b></div>
        <div class="pf-tip-m">80% range ${fmt(best.lo)} – ${fmt(best.hi)}</div>
        ${best.trend != null ? `<div class="pf-tip-m">Trend ${fmt(best.trend)}</div>` : ''}
        ${a ? `<div class="pf-tip-m">Actual median ${fmt(a.value)} · ${Number(a.n).toLocaleString()} closings</div>` : ''}`;
      tip.hidden = false;
      const bx = box.getBoundingClientRect();
      const left = (px / W) * rect.width + (rect.left - bx.left);
      const flip = left > bx.width - 200;
      tip.style.left = `${flip ? left - tip.offsetWidth - 14 : left + 14}px`;
      tip.style.top = `${Math.max(0, ((y(best.yhat) / H) * rect.height) - tip.offsetHeight / 2)}px`;
    };
    const hide = () => { hover.setAttribute('visibility', 'hidden'); tip.hidden = true; };
    hit.addEventListener('mousemove', show);
    hit.addEventListener('mouseleave', hide);
    hit.addEventListener('touchstart', (e) => { if (e.touches[0]) show(e.touches[0]); }, { passive: true });
    hit.addEventListener('touchmove', (e) => { if (e.touches[0]) show(e.touches[0]); }, { passive: true });
  }

  /** Clicking a year in the Month-to-Month bars filters the report to that year. */
  function applyYearPeriod(year) {
    const back = new Date().getFullYear() - year;
    const key = back >= 1 && back <= 5 ? `${back}y` : 'all';
    state.period = key; state.draft.period = key; state.applied.period = key;
    const lab = $('#period-label');
    if (lab) lab.textContent = periodLabel(key);
    refreshAll();
  }

  // ── UI wiring ─────────────────────────────────────────────────────────────
  function setHeaderLoading(on) {
    $('#header-status').hidden = !on;
    if (on) showOverlay('Loading Data...', 'Fetching the market dataset for the map.');
  }
  function showOverlay(title, desc) {
    $('#overlay-title').textContent = title;
    $('#overlay-desc').textContent = desc;
    $('#map-overlay').hidden = false;
  }
  function hideOverlay() { $('#map-overlay').hidden = true; }
  // One message at a time: a new one replaces the current one (and restarts
  // its timer) instead of stacking on top of it.
  let toastEl = null, toastTimer = 0;
  function toast(msg) {
    if (!toastEl) {
      toastEl = document.createElement('div');
      toastEl.className = 'toast';
      toastEl.setAttribute('role', 'status');
      toastEl.setAttribute('aria-live', 'polite');
    }
    toastEl.textContent = msg;
    if (!toastEl.isConnected) document.body.appendChild(toastEl);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.remove(), 4000);
  }

  function initSections() {
    $$('.section-head').forEach((head) => {
      head.addEventListener('click', () => {
        const body = head.nextElementSibling;
        const chev = head.querySelector('.chev');
        body.hidden = !body.hidden;
        chev.classList.toggle('open', !body.hidden);
      });
    });
    // sections with content visible by default
    $$('.section').forEach((s) => {
      const body = s.querySelector('.section-body');
      const chev = s.querySelector('.chev');
      if (body && !body.hidden) chev.classList.add('open');
    });
  }

  // The dropdown panels live in <body> and are positioned with `fixed`: inside
  // the sidebar's scroll container they were clipped halfway down.
  function placePanel(trigger, panel) {
    panel.style.position = 'fixed';
    panel.style.left = `${trigger.getBoundingClientRect().left}px`;
    panel.style.width = `${trigger.getBoundingClientRect().width}px`;
    panel.style.maxHeight = '18rem';
    panel.style.zIndex = '9500';
    const rect = trigger.getBoundingClientRect();
    const below = window.innerHeight - rect.bottom;
    const height = Math.min(panel.scrollHeight, 288);
    if (below < height + 12 && rect.top > height + 12) {
      panel.style.top = 'auto';
      panel.style.bottom = `${window.innerHeight - rect.top + 4}px`;
    } else {
      panel.style.top = `${rect.bottom + 4}px`;
      panel.style.bottom = 'auto';
    }
  }

  function initSelects() {
    const pairs = [
      { trigger: $('#metric-trigger'), panel: $('#metric-panel'), kind: 'metric' },
      { trigger: $('#period-trigger'), panel: $('#period-panel'), kind: 'period' },
    ];
    pairs.forEach(({ trigger, panel }) => {
      document.body.appendChild(panel);
      panel.hidden = true;

      trigger.addEventListener('click', (e) => {
        e.stopPropagation();
        const willOpen = panel.hidden;
        pairs.forEach((p) => { p.panel.hidden = true; });
        if (!willOpen) return;
        panel.hidden = false;
        placePanel(trigger, panel);
      });

      panel.querySelectorAll('.select-opt').forEach((b) => b.addEventListener('click', () => {
        if (pairs[0].panel === panel) {
          state.metric = b.dataset.metric;
          $('#metric-label').textContent = b.textContent;
        } else {
          state.period = b.dataset.period;
          state.draft.period = state.period;
          state.applied.period = state.period;
          $('#period-label').textContent = periodLabel(b.dataset.period);
        }
        panel.querySelectorAll('.select-opt').forEach((x) => x.classList.toggle('active', x === b));
        panel.hidden = true;
        refreshAll();
      }));
    });

    document.addEventListener('click', () => {
      pairs.forEach((p) => { p.panel.hidden = true; });
    });
    // Reposition on resize, close on scroll: a fixed panel would drift.
    // Scrolling INSIDE the panel must NOT close it (the Close Period list is
    // taller than its max-height and has to be scrollable).
    window.addEventListener('resize', () => pairs.forEach((p) => { p.panel.hidden = true; }));
    document.addEventListener('scroll', (e) => {
      const target = e.target;
      pairs.forEach((p) => {
        if (target instanceof Node && p.panel.contains(target)) return;
        p.panel.hidden = true;
      });
    }, true);
  }

  function initBoundary() {
    $$('#boundary-seg .seg-btn').forEach((b) => b.addEventListener('click', () => {
      const key = b.dataset.boundary;
      if (key !== GUEST_BOUNDARY && !isMember()) {
        const name = (B.boundaries.find((x) => x.key === key) || {}).name || 'This boundary';
        openRegister(key === 'areas'
          ? 'Custom Areas are the selections you save to your account.'
          : `${name} are available with a free account.`);
        return;
      }
      if (key === 'areas') { openSavedAreas(); return; }
      if (state.boundary === key) return;
      state.boundary = key;
      state.selected.clear();
      $$('#boundary-seg .seg-btn').forEach((x) => x.classList.toggle('active', x === b));
      refreshAll();
    }));
  }

  function initRanges() {
    $$('.range-pair').forEach((pair) => {
      const [lo, hi] = pair.querySelectorAll('input[type=range]');
      const wrap = pair.closest('[data-range]');
      const readout = wrap.querySelector('.range-value');
      const rc = B.rangeControls.find((r) => r.low === lo.dataset.key);
      const sync = () => {
        if (Number(lo.value) > Number(hi.value)) hi.value = lo.value;
        state.draft[lo.dataset.key] = Number(lo.value);
        state.draft[hi.dataset.key] = Number(hi.value);
        const anyLo = Number(lo.value) <= rc.min, anyHi = Number(hi.value) >= rc.max;
        readout.textContent = (anyLo && anyHi) ? 'Any'
          : `${anyLo ? 'Any' : fmtRange(rc, Number(lo.value))} – ${anyHi ? 'Any' : fmtRange(rc, Number(hi.value))}`;
        markDirty();
      };
      lo.addEventListener('input', sync);
      hi.addEventListener('input', sync);
    });
    $$('[data-filter]').forEach((el) => el.addEventListener('change', () => {
      const key = el.dataset.filter;
      state.draft[key] = (el.value === 'any' || el.value === '') ? (key === 'pool' ? 'any' : el.value) : el.value;
      if (el.value === 'any') state.draft[key] = 'any';
      markDirty();
    }));
  }

  function fmtRange(rc, n) {
    if (rc.fmt === 'money') return '$' + Math.round(n).toLocaleString('en-US');
    if (rc.fmt === 'sqft') return n >= 1000 ? (n / 1000).toFixed(0) + 'k' : String(n);
    if (rc.fmt === 'days') return n + 'd';
    if (rc.fmt === 'pct') return n + '%';
    return Number(n).toLocaleString();
  }

  function markDirty() {
    const dirty = JSON.stringify(state.draft) !== JSON.stringify(state.applied);
    $('#apply-filters').hidden = !dirty;
  }

  function applyFilters() {
    state.applied = JSON.parse(JSON.stringify(state.draft));
    $('#apply-filters').hidden = true;
    refreshAll();
  }

  /** Drop a custom (dragged) range and go back to Auto scale. */
  function resetToAutoScale() {
    state.autoScale = true;
    state.customMin = null;
    state.customMax = null;
    state.customMetric = null;
    const auto = $('#auto-scale');
    if (auto) auto.checked = true;
  }

  function initForecastComparison() {
    const host = $('#top-areas');
    if (!host) return;
    host.addEventListener('change', (e) => { if (e.target.matches('[data-fc-sort]')) onComparisonSort(e.target); });
    host.addEventListener('click', (e) => {
      const el = e.target.closest('[data-pid]');
      if (el && !e.target.closest('select, input, label')) selectPoly(Number(el.dataset.pid));
    });
  }

  function initMarketHealth() {
    const host = $('#market-health');
    if (host) host.addEventListener('change', (e) => {
      if (e.target.matches('[data-health-days]')) setHealthDays(e.target.value);
    });
    const stp = $('#sales-tax-rent');
    if (stp) stp.addEventListener('change', (e) => {
      if (e.target.matches('[data-stp-days]')) setStpDays(e.target.value);
    });
    ['#rental-yield', '#deal-finder'].forEach((sel) => {
      const el = $(sel);
      if (el) el.addEventListener('change', (e) => {
        if (e.target.matches('[data-card-days]')) setCardDays(e.target.dataset.cardDays, e.target.value);
      });
    });
  }

  function initScale() {
    const on = $('#scale-on');
    on.addEventListener('change', () => {
      state.scaleOn = on.checked;
      $('#scale-controls').hidden = !on.checked;
      $('#scale-off-hint').hidden = on.checked;
      paint(); updateSummary();
    });
    $('#auto-scale').addEventListener('change', (e) => {
      state.autoScale = e.target.checked;
      // Coming back to Auto drops any custom range.
      if (state.autoScale) resetToAutoScale();
      updateSummary(); paint();
    });
    $$('#conf-seg [data-conf]').forEach((b) => b.addEventListener('click', () => setMinCount(Number(b.dataset.conf))));
    const confBox = $('#conf-min');
    if (confBox) confBox.addEventListener('change', () => setMinCount(confBox.value));
    const selVisible = $('#scale-select-visible');
    if (selVisible) selVisible.addEventListener('click', () => {
      selectAllVisible();
      const n = state.selected.size;
      toast(n > MAX_REPORT_AREAS
        ? `${n.toLocaleString()} visible areas selected: too many for one report (limit ${MAX_REPORT_AREAS.toLocaleString()}). Narrow the filters first.`
        : `${n.toLocaleString()} visible areas selected. Press Generate Report.`);
    });
    const clipBox = $('#scale-clip');
    if (clipBox) clipBox.addEventListener('change', () => {
      state.clipOutside = clipBox.checked;
      paint(); updateSummary();
      if (state.clipOutside) pruneHiddenSelection();
    });
    $('#reverse-colors').addEventListener('click', () => {
      state.reverse = !state.reverse;
      paint(); updateSummary();
    });
    initScaleDrag();
  }

  /** Drag the Min/Max handles on the colour bar (owner 2026-10-27: "I cannot
   *  manipulate the color bar scale"). Dragging while Auto scale is on turns
   *  Auto off and starts from the current data range. */
  function initScaleDrag() {
    const bar = $('#scale-bar');
    if (!bar) return;
    const handles = [
      { el: $('#scale-handle-min'), which: 'min' },
      { el: $('#scale-handle-max'), which: 'max' },
    ];
    handles.forEach(({ el, which }) => {
      if (!el) return;
      el.addEventListener('pointerdown', (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (state.autoScale) {
          state.customMin = state.vmin;
          state.customMax = state.vmax;
          state.autoScale = false;
          const auto = $('#auto-scale');
          if (auto) auto.checked = false;
        }
        state.customMin = state.customMin ?? state.vmin;
        state.customMax = state.customMax ?? state.vmax;
        state.customMetric = state.metric;
        el.classList.add('active');
        try { el.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }

        const onMove = (ev) => {
          const rect = bar.getBoundingClientRect();
          const ratio = Math.max(0, Math.min(1, (ev.clientX - rect.left) / Math.max(1, rect.width)));
          const span = (state.vmax - state.vmin) || 1;
          const value = state.vmin + ratio * span;
          if (which === 'min') {
            state.customMin = Math.min(value, state.customMax);
            if (state.customMax <= state.customMin) state.customMax = Math.min(state.vmax, state.customMin + span * 0.01);
          } else {
            state.customMax = Math.max(value, state.customMin);
            if (state.customMin >= state.customMax) state.customMin = Math.max(state.vmin, state.customMax - span * 0.01);
          }
          updateSummary();
          paint();
        };
        const onUp = () => {
          el.classList.remove('active');
          if (state.clipOutside) pruneHiddenSelection();
          el.removeEventListener('pointermove', onMove);
          el.removeEventListener('pointerup', onUp);
          el.removeEventListener('pointercancel', onUp);
        };
        el.addEventListener('pointermove', onMove);
        el.addEventListener('pointerup', onUp);
        el.addEventListener('pointercancel', onUp);
      });
    });
    setScaleHandlePositions();
  }

  function initMapTools() {
    $('#tool-select').addEventListener('click', () => setTool('select'));
    $('#tool-box').addEventListener('click', () => setTool('box'));
    $('#tool-lasso').addEventListener('click', () => setTool('lasso'));
    $('#tool-clear').addEventListener('click', () => { state.selected.clear(); syncSelection(); });
    $('#multi-select').addEventListener('change', (e) => { state.multiSelect = e.target.checked; });
    $('#apply-filters').addEventListener('click', applyFilters);
    $('#tool-report').addEventListener('click', () => openReport());
    $('#report-back').addEventListener('click', () => {
      state.reportOpen = false;
      $('#report').hidden = true;
      syncSelection();
    });
    $('#report-print').addEventListener('click', exportReportPdf);
    // Ctrl/Cmd+P on an open report gets the same printed layout.
    window.addEventListener('beforeprint', () => { if (state.reportOpen && !state.printing) preparePrint(); });
    window.addEventListener('afterprint', finishPrint);
  }

  // ── PDF report ─────────────────────────────────────────────────────────────
  // "Export PDF" prints the report in a layout made for paper: the day theme,
  // a cover page (title, map snapshot, the full report setup, key numbers, how
  // to read it, sources), then every card in the user's order, complete, with
  // the on-screen controls left out. The browser's print dialog saves the PDF.
  const PROPERTY_TYPE_LABEL = { 'single-family': 'Single-family homes', all: 'All property types', other: 'Townhouses, condos and multi-family' };
  const LIST_FILTER_LABEL = {
    cities: 'Cities', schoolDistricts: 'School districts', elementary: 'Elementary schools', middle: 'Middle schools',
    highschools: 'High schools', elementaryRating: 'Elementary rating', middleRating: 'Middle school rating', highRating: 'High school rating',
  };

  /** The filters that differ from the defaults, in words. */
  function describeFilters(f) {
    const d = B.defaultFilters || {};
    const out = [];
    (B.rangeControls || []).forEach((rc) => {
      const lo = f[rc.low], hi = f[rc.high];
      const loSet = lo != null && Number(lo) > Number(d[rc.low]);
      const hiSet = hi != null && Number(hi) < Number(d[rc.high]);
      if (loSet && hiSet) out.push([rc.label, `${fmtRange(rc, lo)} – ${fmtRange(rc, hi)}`]);
      else if (loSet) out.push([rc.label, `at least ${fmtRange(rc, lo)}`]);
      else if (hiSet) out.push([rc.label, `up to ${fmtRange(rc, hi)}`]);
    });
    const covered = new Set((B.rangeControls || []).flatMap((rc) => [rc.low, rc.high]));
    [['beds', 'Bedrooms'], ['baths', 'Bathrooms']].forEach(([k, label]) => {
      if (covered.has(`${k}Min`)) return;
      const lo = Number(f[`${k}Min`]), hi = Number(f[`${k}Max`]);
      const loSet = lo > Number(d[`${k}Min`]), hiSet = hi < Number(d[`${k}Max`]);
      if (loSet && hiSet) out.push([label, lo === hi ? `${lo}` : `${lo} – ${hi}`]);
      else if (loSet) out.push([label, `${lo}+`]);
      else if (hiSet) out.push([label, `up to ${hi}`]);
    });
    if (f.pool && f.pool !== 'any') out.push(['Pool', f.pool === 'yes' ? 'With a pool' : f.pool === 'no' ? 'No pool' : String(f.pool)]);
    Object.entries(LIST_FILTER_LABEL).forEach(([k, label]) => {
      const v = f[k];
      if (Array.isArray(v) && v.length) out.push([label, v.join(', ')]);
    });
    return out;
  }

  function pdfDate(d) {
    return d.toLocaleDateString('en-US', { month: 'long', day: 'numeric', year: 'numeric' });
  }

  /** The [west, south, east, north] box around the selected areas. */
  function selectionBounds() {
    let w = Infinity, s = Infinity, e = -Infinity, n = -Infinity;
    const walk = (c) => {
      if (typeof c[0] === 'number') { w = Math.min(w, c[0]); e = Math.max(e, c[0]); s = Math.min(s, c[1]); n = Math.max(n, c[1]); return; }
      c.forEach(walk);
    };
    selectedIds().forEach((pid) => { const g = state.features[pid] && state.features[pid].geometry; if (g && g.coordinates) walk(g.coordinates); });
    return Number.isFinite(w) ? [[w, s], [e, n]] : null;
  }

  /** A picture of the map framed on the selection; '' when the browser will not give one. */
  async function mapSnapshot() {
    const map = state.map;
    if (!map) return '';
    const cam = { center: map.getCenter(), zoom: map.getZoom(), bearing: map.getBearing(), pitch: map.getPitch() };
    const bounds = selectionBounds();
    const settle = () => new Promise((res) => {
      let done = false;
      const finish = () => { if (!done) { done = true; res(); } };
      map.once('idle', finish);
      setTimeout(finish, 4000);                      // tiles that never finish: take what is there
    });
    // Thicker pink outlines, so the selection reads on paper.
    const thick = !!map.getLayer('areas-line');
    if (thick) map.setPaintProperty('areas-line', 'line-width', ['case', ['boolean', ['feature-state', 'selected'], false], 4.5, 0.6]);
    try {
      if (bounds) map.fitBounds(bounds, { padding: 40, maxZoom: 13, animate: false });
      await settle();
      return await new Promise((res) => {
        map.once('render', () => { try { res(map.getCanvas().toDataURL('image/jpeg', 0.9)); } catch (err) { res(''); } });
        map.triggerRepaint();
      });
    } catch (err) {
      return '';
    } finally {
      if (thick) map.setPaintProperty('areas-line', 'line-width', ['case', ['boolean', ['feature-state', 'selected'], false], 2.5, 0.75]);
      if (bounds) map.jumpTo(cam);
    }
  }

  /** The key numbers on the cover, from what the report already loaded. */
  function pdfKeyNumbers() {
    const d = state.lastReportData || {};
    // The same figures as the cards they come from, each labelled with that card's period.
    const s = state.lastSalesWindow || d.stats || {};
    const per = (w) => (w === 'period' || w == null ? (B.periods.find((x) => x.key === state.period) || {}).label || 'time period' : windowLabel(w).toLowerCase());
    const sw = per(s.window != null ? s.window : state.stpDays);
    const tiles = [];
    const add = (label, value, sub) => { if (value != null && value !== '' && value !== '—') tiles.push({ label, value, sub }); };
    if (s.count) add('Homes sold', compact(s.count), sw);
    if (s.avgSale) add('Average sale price', money(s.avgSale), `${s.avgSqft ? `${money(s.avgSqft)}/sq ft · ` : ''}${sw}`);
    if (s.avgDom) add('Days on market', `${Math.round(s.avgDom)} days`, `average, ${sw}`);
    if (s.rentCount > 0 && s.medianRent > 0) add('Median rent', `${money(s.medianRent)}/mo`, `${compact(s.rentCount)} leases, ${sw}`);
    const h = d.marketHealth;
    if (h && h.score != null) add('Market health', `${Math.round(h.score)} / 100`, `${h.label || ''}, ${per(h.window === 'period' ? 'period' : h.days)}`);
    const all = state.lastYield && state.lastYield.groups && state.lastYield.groups[0];
    if (all && all.price > 0 && all.rent > 0) add('Gross rental yield', `${((all.rent * 12 / all.price) * 100).toFixed(1)}%`, `rent ÷ price, ${per(state.lastYield.window != null ? state.lastYield.window : state.yieldDays)}`);
    const ts = state.lastTimeSeries;
    if (ts && ts.series && ts.series.length > (ts.yoySteps || 12)) {
      const full = ts.series.filter((p) => !p.partial && p.value);
      const step = ts.yoySteps || 12;
      if (full.length > step) {
        const now = full[full.length - 1].value, then = full[full.length - 1 - step].value;
        const pct = ((now - then) / then) * 100;
        add('1-year price change', `${pct >= 0 ? '+' : ''}${pct.toFixed(1)}%`, `${ts.metric || 'median'} vs a year earlier`);
      }
    }
    const fc = state.lastForecast && state.lastForecast.summary;
    if (fc && fc.forecast_3yr) add('3-year forecast', money(fc.forecast_3yr), `${fc.annual_pct >= 0 ? '+' : ''}${Number(fc.annual_pct).toFixed(1)}% a year (trend)`);
    return tiles;
  }

  function buildPrintCover(snapshot) {
    let cover = $('#print-cover');
    if (!cover) {
      cover = document.createElement('section');
      cover.id = 'print-cover';
      cover.className = 'print-only';
      $('#report').prepend(cover);
    }
    const esc = escapeHtml;
    const b = B.boundaries.find((x) => x.key === state.boundary) || B.boundaries[0];
    const m = B.metrics.find((x) => x.key === state.metric) || B.metrics[0];
    const names = selectedLabels().filter(Boolean);
    const shown = names.slice(0, 6).join(', ') + (names.length > 6 ? ` and ${names.length - 6} more` : '');
    const title = names.length ? shown : 'All visible areas';
    const now = new Date();
    const who = state.account && state.account.signedIn ? (state.account.name || state.account.username || '') : '';
    const { lo, hi } = scaleValues();
    const palette = state.reverse ? B.palette.slice().reverse() : B.palette;
    const filters = describeFilters(state.applied || {});
    const scaleText = state.autoScale
      ? `Automatic: ${formatValue(state.metric, lo)} to ${formatValue(state.metric, hi)}`
      : `Custom: ${formatValue(state.metric, lo)} to ${formatValue(state.metric, hi)}${state.clipOutside ? ', areas outside the range hidden' : ''}`;
    const setup = [
      ['Areas', `${names.length || 'All visible'} · ${esc(b.name)}`],
      ['Map colored by', esc(m.label)],
      ['Time period', esc(periodLabel(state.period))],
      ['Property type', esc(PROPERTY_TYPE_LABEL[(state.applied.propertyTypes || [])[0]] || (state.applied.propertyTypes || []).join(', ') || 'All')],
      ['Other filters', filters.length ? filters.map(([k, v]) => `<b>${esc(k)}:</b> ${esc(v)}`).join('<br/>') : 'None (all homes that match the above)'],
      ['Color range', esc(scaleText) + (state.reverse ? ' (colors reversed)' : '')],
      ['Minimum properties', `${minCount()} per area to be colored`],
      ['Card periods', [
        ['Market health', state.healthDays], ['Sales · tax · rent', state.stpDays],
        ['Rental yield', state.yieldDays], ['Deal finder (area medians)', state.dealDays],
      ].map(([k, w]) => `<b>${esc(k)}:</b> ${esc(w === 'period' ? 'whole time period' : windowLabel(w).toLowerCase())}`).join(' · ') + '<br/><span class="pc-note">Each counted back from the latest sale; the other cards use the time period above.</span>'],
      ['Records in report', esc($('#report-rows').textContent || '')],
    ];
    const tiles = pdfKeyNumbers();
    cover.innerHTML = `
      <header class="pc-brand">
        <img src="/static/red-dogs-logo-64.png" alt="" width="40" height="40"/>
        <div><b>ResDogs</b><span>Houston real estate market data</span></div>
        <div class="pc-date">${esc(pdfDate(now))}${who ? `<br/><span>Prepared for ${esc(who)}</span>` : ''}</div>
      </header>
      <h1 class="pc-title"><small>Market report</small>${esc(title)}</h1>
      <p class="pc-sub">${esc(b.name)} · ${esc(periodLabel(state.period))} · ${esc(PROPERTY_TYPE_LABEL[(state.applied.propertyTypes || [])[0]] || 'All property types')}</p>
      ${snapshot ? `<figure class="pc-map">
        <img src="${snapshot}" alt="Map of the areas in this report"/>
        <figcaption>
          <span>Areas in this report are outlined in pink. Colors show <b>${esc(m.label)}</b>:</span>
          <span class="pc-legend"><span>${esc(formatValue(state.metric, lo))}</span><i style="background:linear-gradient(to right, ${palette.join(', ')})"></i><span>${esc(formatValue(state.metric, hi))}</span></span>
        </figcaption>
      </figure>` : ''}
      ${tiles.length ? `<h2 class="pc-h">Key numbers</h2>
      <div class="pc-tiles">${tiles.map((t) => `<div class="pc-tile"><div class="k">${esc(t.label)}</div><div class="v">${esc(t.value)}</div>${t.sub ? `<div class="s">${esc(t.sub)}</div>` : ''}</div>`).join('')}</div>` : ''}
      <h2 class="pc-h">Report setup</h2>
      <table class="pc-setup"><tbody>${setup.map(([k, v]) => `<tr><th>${k}</th><td>${v}</td></tr>`).join('')}</tbody></table>
      ${names.length > 6 ? `<h2 class="pc-h">All ${names.length} areas</h2><p class="pc-areas">${names.map(esc).join(' · ')}</p>` : ''}
      <div class="pc-guide">
        <h2 class="pc-h">How to read this report</h2>
        <ul>
          <li><b>Houston market overview</b> — mortgage rates and Houston-wide indicators, the same for every report.</li>
          <li><b>Market health</b> — 0 to 100 from months of inventory, days on market, sale-to-list ratio and volume trend over its own period: low favors buyers, high favors sellers.</li>
          <li><b>Sales · tax · rent</b> — what sold and rented in these areas in the card's own period (see Report setup), and what is listed now.</li>
          <li><b>Rental yield &amp; cash flow</b> — a typical home bought at the median price and rented at the median rent.</li>
          <li><b>Deal finder</b> — homes for sale priced furthest below their area's median sold price per sq ft.</li>
          <li><b>Time series, month comparison, forecast</b> — how prices moved, and where the trend points. Forecasts are estimates.</li>
          <li><b>Confidence</b> — figures from only a few sales are marked Low or Lowest; read them with care.</li>
        </ul>
      </div>
    `;
    let end = $('#print-end');
    if (!end) {
      end = document.createElement('section');
      end.id = 'print-end';
      end.className = 'print-only';
      $('#report').appendChild(end);
    }
    end.innerHTML = `
      <footer class="pc-legal">
        <p><b>Sources:</b> MLS sales and lease records in the ResDogs database (as of ${esc(B.referenceDate ? pdfDate(new Date(`${B.referenceDate}T00:00:00`)) : 'the latest update')}); Freddie Mac, Realtor.com, FHFA, BLS, Census and the University of Michigan through FRED.</p>
        <p>Estimates and forecasts are informational and not financial, legal or appraisal advice. Verify figures before relying on them.</p>
        <p>ResDogs is operated by Kwizi Rent LLC dba Kwizi Realty, LLC, a licensed Texas real estate brokerage · www.resdogs.app · info@resdogs.app<br/>
        Texas Real Estate Commission Information About Brokerage Services: www.resdogs.app/iabs · Consumer Protection Notice: www.resdogs.app/consumer-protection-notice</p>
      </footer>`;
    return cover;
  }

  /** Switch the page to its paper layout (sync: also runs from Ctrl/Cmd+P). */
  function preparePrint(snapshot) {
    const root = document.documentElement;
    state.printing = {
      theme: root.getAttribute('data-theme'),
      collapsed: $$('#report-cards > .card.collapsed'),
    };
    buildPrintCover(snapshot !== undefined ? snapshot : state.lastSnapshot || '');
    state.printing.collapsed.forEach((c) => c.classList.remove('collapsed'));
    root.setAttribute('data-theme', 'day');
    root.classList.add('printing');
  }

  function finishPrint() {
    const p = state.printing;
    if (!p) return;
    const root = document.documentElement;
    if (p.theme) root.setAttribute('data-theme', p.theme);
    root.classList.remove('printing');
    p.collapsed.forEach((c) => c.classList.add('collapsed'));
    state.printing = null;
  }

  async function exportReportPdf() {
    const btn = $('#report-print');
    btn.disabled = true;
    try {
      toast('Preparing the PDF…');
      // CMS → Accounts counts the exports (members only; never blocks the PDF).
      authHeaders().then((h) => fetch('/api/track', { method: 'POST', headers: { 'Content-Type': 'application/json', ...h }, body: JSON.stringify({ event: 'pdf' }) })).catch(() => {});
      state.lastSnapshot = await mapSnapshot();
      preparePrint(state.lastSnapshot);
      // Let the day theme and the cover's images lay out before printing.
      await Promise.all($$('#print-cover img').map((img) => (img.complete ? null : new Promise((r) => { img.onload = img.onerror = r; }))));
      await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
      window.print();
    } finally {
      btn.disabled = false;
      // afterprint restores the screen layout. A browser that never sends it:
      // restore on the next touch or click once the dialog is gone.
      setTimeout(() => {
        if (!state.printing) return;
        const back = () => { finishPrint(); window.removeEventListener('pointerdown', back, true); };
        window.addEventListener('pointerdown', back, true);
      }, 1500);
    }
  }

  function initSidebar() {
    const sidebar = $('#sidebar'), backdrop = $('#backdrop');
    const open = (v) => {
      sidebar.classList.toggle('open', v);
      backdrop.hidden = !v;
      $('#toggle-label').textContent = v ? 'Hide filters' : 'Show filters';
    };
    $('#sidebar-toggle').addEventListener('click', () => open(!sidebar.classList.contains('open')));
    $('#sidebar-close').addEventListener('click', () => open(false));
    backdrop.addEventListener('click', () => open(false));
  }

  function initSearch() {
    let timer = null, seq = 0;
    // Typing searches area names; Go / Enter also looks up a street address
    // (geocode=1), so a half-typed address is not sent on every keystroke.
    const looksLikeAddress = (t) => /\d/.test(t) && /[A-Za-z]{2,}/.test(t) && t.length >= 6;
    const run = async (lookup) => {
      const term = $('#search-input').value.trim();
      const host = $('#search-results');
      const my = ++seq;
      if (!term) { host.innerHTML = ''; return; }
      const params = new URLSearchParams({ q: term, boundary: state.boundary });
      if (lookup && looksLikeAddress(term)) {
        params.set('geocode', '1');
        host.innerHTML = '<div class="empty-state">Looking up the address…</div>';
      }
      let data;
      try { data = await api('/api/search', params); } catch (err) { data = { results: [], message: 'Search failed. Please try again.' }; }
      if (my !== seq) return;            // a newer search is on its way
      const groups = data.groups || [];
      // Go / Enter on a full ZIP code: select every area inside it right away.
      const exactZip = groups.find((g) => g.zip === term.replace(/\D/g, ''));
      if (lookup && exactZip) { selectGroup(exactZip); host.innerHTML = ''; return; }
      const groupRows = groups.map((g, i) =>
        `<button class="reset-btn search-hit search-group" style="justify-content:flex-start" data-group="${i}">` +
        `<span>${escapeHtml(g.label)}</span><small>Select all</small></button>`
      ).join('');
      const rows = groupRows + (data.results || []).slice(0, 12).map((r) =>
        `<button class="reset-btn search-hit" style="justify-content:flex-start" data-pid="${Number(r.poly_id)}">` +
        `<span>${escapeHtml(r.label)}</span>${r.address ? `<small>📍 ${escapeHtml(r.address)}</small>` : ''}</button>`
      ).join('');
      const empty = data.message ? escapeHtml(data.message)
        : (!lookup && looksLikeAddress(term)) ? 'No area names match. Press <b>Go</b> to look up this address.'
        : lookup && looksLikeAddress(term) ? 'Address not found. Check the street and number.'
        : 'No areas match.';
      host.innerHTML = rows || `<div class="empty-state">${empty}</div>`;
      host.querySelectorAll('[data-pid]').forEach((b) => b.addEventListener('click', () => {
        const idx = Number(b.dataset.pid);
        if (isHiddenArea(idx)) { toast('That area is hidden by the Scale Range filter (outside the range).'); return; }
        if (state.features[idx]) {
          state.selected.clear(); state.selected.add(idx);
          const c = state.centroids[idx];
          if (c) state.map.flyTo({ center: c, zoom: 13 });
          syncSelection();
        }
        host.innerHTML = '';
      }));
      host.querySelectorAll('[data-group]').forEach((b) => b.addEventListener('click', () => {
        selectGroup(groups[Number(b.dataset.group)]);
        host.innerHTML = '';
      }));
    };
    /** Select every area of a ZIP group (those hidden by the Scale Range are skipped) and frame them. */
    const selectGroup = (g) => {
      const ids = (g.poly_ids || []).map(Number).filter((pid) => state.features[pid] && !isHiddenArea(pid));
      if (!ids.length) { toast('Those areas are hidden by the Scale Range filter (outside the range).'); return; }
      state.selected = new Set(ids);
      syncSelection();
      const bounds = selectionBounds();
      if (bounds) state.map.fitBounds(bounds, { padding: 60, maxZoom: 13 });
      const skipped = (g.poly_ids || []).length - ids.length;
      toast(`Selected ${ids.length} areas in ZIP ${g.zip}${skipped > 0 ? ` (${skipped} hidden by the Scale Range)` : ''}.`);
    };
    $('#search-input').addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(() => run(false), 250); });
    $('#search-input').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); clearTimeout(timer); run(true); } });
    $('#search-go').addEventListener('click', () => { clearTimeout(timer); run(true); });
  }

  /** Show the applied city / school lists and rating chips (after the assistant or a reset). */
  function syncListFilters() {
    [['#sel-cities', 'cities'], ['#sel-districts', 'schoolDistricts'], ['#sel-elementary', 'elementary'],
     ['#sel-middle', 'middle'], ['#sel-high', 'highschools']].forEach(([sel, key]) => {
      const el = $(sel);
      if (!el) return;
      const want = new Set(state.applied[key] || []);
      // A value Ressy matched may be outside the dropdown's top 200: add it.
      want.forEach((v) => {
        if (![...el.options].some((o) => o.value === v)) el.add(new Option(v, v));
      });
      [...el.options].forEach((o) => { o.selected = want.has(o.value); });
    });
    $$('[data-rating]').forEach((wrap) => {
      const want = new Set(state.applied[wrap.dataset.rating] || []);
      wrap.querySelectorAll('.chip').forEach((chip) => chip.classList.toggle('active', want.has(chip.dataset.grade)));
    });
  }

  /** The assistant's color-bar changes: range, automatic, reverse, hide outside. */
  function applyScaleAction(a) {
    if (a.minCount != null) { state.minCount = Math.max(1, Math.round(a.minCount)); applyAutoRange(); }
    if (a.auto) resetToAutoScale();
    if (a.min != null || a.max != null) {
      // Exact values from the request (0.10 stays 0.10, even beyond the
      // automatic range); an end not given stays open.
      const { lo, hi } = scaleValues();
      state.autoScale = false;
      const auto = $('#auto-scale');
      if (auto) auto.checked = false;
      state.customMin = a.min != null ? a.min : lo;
      state.customMax = a.max != null ? a.max : hi;
      if (state.customMin > state.customMax) [state.customMin, state.customMax] = [state.customMax, state.customMin];
      state.customMetric = state.metric;
    }
    if (typeof a.reverse === 'boolean') state.reverse = a.reverse;
    if (typeof a.hide === 'boolean') {
      state.clipOutside = a.hide;
      const box = $('#scale-clip');
      if (box) box.checked = a.hide;
    }
    if (!state.scaleOn) {
      state.scaleOn = true;
      const on = $('#scale-on');
      if (on) on.checked = true;
      $('#scale-controls').hidden = false;
      $('#scale-off-hint').hidden = true;
    }
    if (a.minCount != null) setMinCount(state.minCount);      // syncs the buttons, repaints, prunes
    paint(); updateSummary();
    if (state.clipOutside) pruneHiddenSelection();
  }

  /** Show the applied Property Type choice (after a reset, a saved session or the assistant). */
  function syncPropertyTypeSelect() {
    const pt = $('#sel-property-type');
    if (!pt) return;
    const v = (state.applied.propertyTypes || [])[0];
    const key = !v ? 'single-family' : ['single-family', 'all', 'other'].includes(v) ? v
      : (/Free Standing|Single Family Detached/.test(v) ? 'single-family' : 'other');
    pt.value = key;
  }

  function initReset() {
    $('#reset-all').addEventListener('click', () => {
      state.draft = JSON.parse(JSON.stringify(B.defaultFilters));
      state.applied = JSON.parse(JSON.stringify(B.defaultFilters));
      syncPropertyTypeSelect();
      state.period = B.defaultPeriod;
      state.metric = B.defaultMetric;
      state.boundary = isMember() ? B.defaultBoundary : GUEST_BOUNDARY;
      state.selected.clear();
      state.reportOpen = false;
      $('#report').hidden = true;
      $$('.range-pair').forEach((pair) => {
        const [lo, hi] = pair.querySelectorAll('input[type=range]');
        const rc = B.rangeControls.find((r) => r.low === lo.dataset.key);
        lo.value = rc.min; hi.value = rc.max;
        pair.closest('[data-range]').querySelector('.range-value').textContent = 'Any';
      });
      $$('[data-filter]').forEach((el) => { el.value = el.dataset.filter === 'pool' ? 'any' : '0'; });
      $$('.chip.active').forEach((c) => c.classList.remove('active'));
      $$('#boundary-seg .seg-btn').forEach((b) => b.classList.toggle('active', b.dataset.boundary === state.boundary));
      $('#metric-label').textContent = (B.metrics.find((m) => m.key === state.metric) || {}).label;
      $('#period-label').textContent = (B.periods.find((p) => p.key === state.period) || {}).label;
      $('#apply-filters').hidden = true;
      state.scaleOn = true;
      resetToAutoScale();
      state.minCount = 1;
      $$('#conf-seg [data-conf]').forEach((b) => b.classList.toggle('active', b.dataset.conf === '1'));
      if ($('#conf-min')) $('#conf-min').value = '1';
      if (state.vminAll != null) { state.vmin = state.vminAll; state.vmax = state.vmaxAll; }
      $('#scale-on').checked = true;
      $('#scale-controls').hidden = false;
      $('#scale-off-hint').hidden = true;
      refreshAll();
    });
  }

  async function initSelectsData() {
    const fill = (sel, values, countId) => {
      const count = document.getElementById(countId);
      if (count) count.textContent = `(${values.length})`;
      if (!values.length) return;
      sel.innerHTML = values
        .map((v) => {
          const text = String(v);
          const safe = text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
          return `<option value="${safe}" title="${safe}">${safe}</option>`;
        })
        .join('');
    };
    try {
      const [cities, districts, elem, mid, high] = await Promise.all([
        api('/api/distinct', new URLSearchParams({ column: 'city' })),
        api('/api/distinct', new URLSearchParams({ column: 'school_district' })),
        api('/api/distinct', new URLSearchParams({ column: 'elementary' })),
        api('/api/distinct', new URLSearchParams({ column: 'middle' })),
        api('/api/distinct', new URLSearchParams({ column: 'highschools' })),
      ]);
      const pt = $('#sel-property-type');
      // Fixed choices (see the template): sales are typed by Property Type,
      // rentals by Property Sub Type; the server folds both into these.
      syncPropertyTypeSelect();
      pt.addEventListener('change', () => {
        state.draft.propertyTypes = [pt.value];       // "all" is explicit: the default is single-family
        markDirty();
      });
      fill($('#sel-cities'), cities.values, 'count-cities');
      fill($('#sel-districts'), districts.values, 'count-districts');
      fill($('#sel-elementary'), elem.values, 'count-elementary');
      fill($('#sel-middle'), mid.values, 'count-middle');
      fill($('#sel-high'), high.values, 'count-high');
      [['#sel-cities', 'cities'], ['#sel-districts', 'schoolDistricts'], ['#sel-elementary', 'elementary'], ['#sel-middle', 'middle'], ['#sel-high', 'highschools']].forEach(([sel, key]) => {
        $(sel).addEventListener('change', (e) => {
          state.draft[key] = Array.from(e.target.selectedOptions).map((o) => o.value);
          markDirty();
        });
      });
    } catch (err) { console.warn('distinct values:', err); }
  }

  function initRatings() {
    $$('[data-rating]').forEach((wrap) => {
      wrap.querySelectorAll('.chip').forEach((chip) => chip.addEventListener('click', () => {
        chip.classList.toggle('active');
        state.draft[wrap.dataset.rating] = $$('.chip.active', wrap).map((c) => c.dataset.grade);
        markDirty();
      }));
    });
  }

  // ── Map Layers (Real_Stat's: Current Sales, Current Rentals, Flood Zones) ──
  // The buttons used to only toggle their highlight; nothing was drawn.
  const FLOOD_LEGEND = [            // Real_Stat FLOOD_ZONE_LEGEND
    ['VE', 'Coastal high hazard', '#0a3d8f'],
    ['AE', '1% annual chance (base flood)', '#2979c8'],
    ['A', '1% annual chance', '#5ba3e0'],
    ['AH', 'Shallow ponding', '#89c3f0'],
    ['AO', 'Sheet flow', '#b8dcfa'],
    ['X', '0.2% floodplain incl. levee protected area', '#facc15'],
    ['X', 'Minimal flood hazard', '#f97316'],
  ];
  const FLOOD_OPACITY = 0.4;        // Real_Stat's default opacity
  const LISTING_LAYERS = {
    sale: { btn: '#layer-sales', layer: 'listings-sale', color: '#22c55e', stroke: '#166534', label: 'Current Sales' },
    rent: { btn: '#layer-rentals', layer: 'listings-rent', color: '#f97316', stroke: '#9a3412', label: 'Current Rentals' },
  };
  const layerCounts = {};

  function floodColor(kind) {
    const zone = ['upcase', ['to-string', ['get', 'FLD_ZONE']]];
    const subty = ['upcase', ['to-string', ['get', 'ZONE_SUBTY']]];
    const is02 = ['in', subty, ['literal', ['0.2 PCT ANNUAL CHANCE FLOOD HAZARD']]];
    const fill = kind === 'fill';
    return ['case',
      ['==', zone, 'VE'], fill ? '#0a3d8f' : '#06245a',
      ['==', zone, 'AE'], fill ? '#2979c8' : '#1a5fa8',
      ['==', zone, 'A'], fill ? '#5ba3e0' : '#2979c8',
      ['==', zone, 'AH'], fill ? '#89c3f0' : '#5ba3e0',
      ['==', zone, 'AO'], fill ? '#b8dcfa' : '#89c3f0',
      ['all', ['==', zone, 'X'], is02], fill ? '#facc15' : '#b45309',
      ['==', zone, 'X'], fill ? '#f97316' : '#c2410c',
      'rgba(0,0,0,0)'];
  }

  function whenMapReady(fn) {
    const map = state.map;
    if (!map) return;
    if (map.getLayer('areas-line')) fn(map);
    else map.once('load', () => fn(map));
  }

  function ensureFloodLayer(map) {
    if (map.getSource('flood')) return true;
    if (!window.pmtiles) { toast('Flood zones could not load (map library missing).'); return false; }
    if (!state.pmtilesReady) {
      const protocol = new pmtiles.Protocol();
      maplibregl.addProtocol('pmtiles', protocol.tile);
      state.pmtilesReady = true;
    }
    // Real_Stat's flood.pmtiles on R2, read through our relay (no CORS on R2).
    map.addSource('flood', {
      type: 'vector',
      url: `pmtiles://${location.origin}/api/tiles/flood.pmtiles`,
    });
    // Between the area fill and the area outlines, so outlines stay visible.
    map.addLayer({ id: 'flood-fill', type: 'fill', source: 'flood', 'source-layer': 'flood',
      paint: { 'fill-color': floodColor('fill'), 'fill-opacity': FLOOD_OPACITY } }, 'areas-line');
    map.addLayer({ id: 'flood-line', type: 'line', source: 'flood', 'source-layer': 'flood',
      paint: { 'line-color': floodColor('line'), 'line-width': 0.5, 'line-opacity': FLOOD_OPACITY } }, 'areas-line');
    return true;
  }

  async function ensureListingLayer(map, kind) {
    const cfg = LISTING_LAYERS[kind];
    if (map.getSource(cfg.layer)) return true;
    const data = await api('/api/listings', new URLSearchParams({ kind }));
    if (map.getSource(cfg.layer)) return true;          // a second click raced us
    layerCounts[kind] = data.count || 0;
    map.addSource(cfg.layer, {
      type: 'geojson',
      data: {
        type: 'FeatureCollection',
        features: (data.points || []).map((p) => ({
          type: 'Feature',
          geometry: { type: 'Point', coordinates: [p[0], p[1]] },
          properties: { price: p[2], addr: p[3] },
        })),
      },
    });
    map.addLayer({ id: cfg.layer, type: 'circle', source: cfg.layer,
      paint: { 'circle-color': cfg.color, 'circle-radius': 4, 'circle-opacity': 0.75,
        'circle-stroke-width': 0.8, 'circle-stroke-color': cfg.stroke } });
    map.on('mousemove', cfg.layer, (e) => {
      const f = e.features && e.features[0];
      if (!f) return;
      map.getCanvas().style.cursor = 'pointer';
      const price = Number(f.properties.price || 0);
      const html = `<div style="font-weight:600">${escapeHtml(f.properties.addr || 'Listing')}</div>
        <div>${cfg.label.replace('Current ', '')} · List price ${price > 1 ? '$' + price.toLocaleString() + (kind === 'rent' ? '/mo' : '') : '—'}</div>`;
      if (!state.pointPopup) state.pointPopup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 8 });
      state.pointPopup.setLngLat(f.geometry.coordinates).setHTML(html).addTo(map);
    });
    map.on('mouseleave', cfg.layer, () => {
      map.getCanvas().style.cursor = '';
      if (state.pointPopup) state.pointPopup.remove();
    });
    return true;
  }

  /** Is a listing point under the cursor? Area hover/click stand back then. */
  function pointUnder(e) {
    const ids = Object.values(LISTING_LAYERS).map((c) => c.layer).filter((id) => state.map.getLayer(id));
    return ids.length > 0 && state.map.queryRenderedFeatures(e.point, { layers: ids }).length > 0;
  }

  function renderLayerLegend() {
    const el = $('#layer-legend');
    if (!el) return;
    const parts = [];
    Object.entries(LISTING_LAYERS).forEach(([kind, cfg]) => {
      if ($(cfg.btn).classList.contains('on') && layerCounts[kind] != null) {
        parts.push(`<div class="ll-row"><span class="ll-dot" style="background:${cfg.color};border-color:${cfg.stroke}"></span>${cfg.label}<b>${layerCounts[kind].toLocaleString()}</b></div>`);
      }
    });
    if ($('#layer-flood').classList.contains('on')) {
      parts.push('<div class="ll-title">Flood zones</div>' + FLOOD_LEGEND.map(([code, label, color]) =>
        `<div class="ll-row"><span class="ll-sw" style="background:${color}"></span><b class="ll-code">${code}</b>${label}</div>`).join(''));
    }
    el.innerHTML = parts.join('');
    el.hidden = parts.length === 0;
  }

  async function toggleLayer(btn, show) {
    const on = !btn.classList.contains('on');
    if (on && btn.classList.contains('premium-locked')) { toast('Premium plan required'); return; }
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-pressed', String(on));
    try {
      await show(on);
    } catch (err) {
      btn.classList.remove('on');
      btn.setAttribute('aria-pressed', 'false');
      toast('Could not load this layer.');
    }
    renderLayerLegend();
  }

  function initLayers() {
    Object.entries(LISTING_LAYERS).forEach(([kind, cfg]) => {
      const btn = $(cfg.btn);
      btn.addEventListener('click', () => toggleLayer(btn, (on) => new Promise((resolve, reject) => {
        whenMapReady(async (map) => {
          try {
            if (on) {
              btn.classList.add('loading');
              await ensureListingLayer(map, kind);
            }
            if (map.getLayer(cfg.layer)) map.setLayoutProperty(cfg.layer, 'visibility', on ? 'visible' : 'none');
            if (!on && state.pointPopup) state.pointPopup.remove();
            resolve();
          } catch (err) { reject(err); } finally { btn.classList.remove('loading'); }
        });
      })));
    });
    const flood = $('#layer-flood');
    flood.addEventListener('click', () => toggleLayer(flood, (on) => new Promise((resolve, reject) => {
      $('#flood-hint').hidden = !on;
      whenMapReady((map) => {
        if (on && !ensureFloodLayer(map)) { reject(new Error('pmtiles')); return; }
        ['flood-fill', 'flood-line'].forEach((id) => {
          if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', on ? 'visible' : 'none');
        });
        resolve();
      });
    })));
  }

  // ── plan gating ───────────────────────────────────────────────────────────
  const PREMIUM_BOUNDARIES = new Set(['highschools', 'elementary', 'middle', 'neighborhoods']);

  function isMember() {
    return !!(state.account && state.account.access === 'member');
  }

  function applyAccount(account) {
    state.account = account || { signedIn: false, plan: 'free', access: 'guest' };
    const a = state.account;
    const plan = a.plan || 'free';
    const member = isMember();
    // THE OWNER'S SWITCH WINS: with user management OFF (gateEnabled false)
    // every member gets the full map. Guests are limited to Zip Codes either way.
    const gateOn = a.gateEnabled !== false;
    const locked = gateOn && member && plan === 'free';
    document.body.classList.toggle('plan-locked', locked);
    document.body.classList.toggle('guest', !member);

    const signin = $('#signin-btn');
    if (signin) signin.hidden = !!a.signedIn;
    const banner = $('#plan-banner');
    if (banner) {
      banner.hidden = member;
      const unverified = a.access === 'unverified';
      $('#plan-banner-title').textContent = unverified ? 'Verify your email' : 'Free preview: Zip Codes';
      $('#plan-banner-text').textContent = unverified
        ? `We sent a link to ${a.email}. Once it's verified, every boundary and saved areas unlock.`
        : 'Filters, reports and map layers work on Zip Codes. Create a free account to unlock subdivisions, school zones and neighborhoods, and to save your areas.';
      $('#plan-banner-cta').hidden = unverified;
      $('#plan-banner-alt').hidden = unverified;
    }
    if (locked) {
      $('#apply-filters').hidden = true;
      $('#tool-report').hidden = true;
    } else {
      syncSelection();
    }

    // Guests: every boundary but Zip Codes shows a lock and opens the sign-up
    // prompt. Basic (only with the switch on) keeps the map + filters; the
    // school / neighborhood boundaries and the extra layers are Premium.
    const basic = member && plan === 'basic';
    $$('#boundary-seg .seg-btn').forEach((b) => {
      const key = b.dataset.boundary;
      const guestLock = !member && key !== GUEST_BOUNDARY;
      const premium = PREMIUM_BOUNDARIES.has(key);
      b.classList.toggle('guest-locked', guestLock);
      b.classList.toggle('premium-locked', basic && premium);
      b.title = guestLock ? 'Free account required' : (basic && premium ? 'Premium plan required' : '');
    });
    $$('#layer-sales, #layer-rentals, #layer-flood').forEach((b) => {
      b.classList.toggle('premium-locked', basic);
      b.title = basic ? 'Premium plan required' : '';
    });
    $('#btn-save').classList.toggle('guest-locked', !member);
    $('#chat-fab').classList.toggle('guest-locked', !member);
    $('#chat-fab').title = member ? 'Ask Ressy, the AI assistant' : 'Ask Ressy, the AI assistant (free account)';
    if (!member && state.resetChat) state.resetChat();

    // Signed out (or not verified) while on a members-only boundary: back to Zip Codes.
    if (!member && state.boundary !== GUEST_BOUNDARY) {
      state.boundary = GUEST_BOUNDARY;
      state.selected.clear();
      $$('#boundary-seg .seg-btn').forEach((x) => x.classList.toggle('active', x.dataset.boundary === GUEST_BOUNDARY));
      if (state.loadedBoundary) refreshAll();
    }

    // Header: the username once signed in; the menu holds the profile,
    // saved areas, the Day / Night switch and sign-out.
    const acctBtn = $('#btn-account');
    const acctMenu = $('#acct-menu');
    if (acctBtn && acctMenu) {
      const display = a.signedIn ? (a.username || a.name || (a.email || '').split('@')[0] || 'Account') : 'Account';
      $('#acct-label').textContent = display;
      acctBtn.title = a.signedIn ? `Signed in as ${a.email}` : 'My Account';
      const planName = { free: 'Free', basic: 'Basic', premium: 'Premium', enterprise: 'Enterprise' }[plan] || 'Free';
      const shownPlan = a.gateEnabled === false && !a.isAdmin ? 'Free' : planName;
      $('#acct-who').innerHTML = a.signedIn
        ? `<b>${escapeHtml(a.name || display)}</b><span>${escapeHtml(a.email || '')}</span><span>${a.isAdmin ? 'Administrator' : shownPlan + ' account'}${a.access === 'unverified' ? ' · <em>email not verified</em>' : ''}</span>`
        : 'Not signed in';
      $('#acct-guest').hidden = !!a.signedIn;
      $('#acct-member').hidden = !a.signedIn;
      $('#acct-cms').hidden = !(a.isAdmin || plan === 'enterprise');
      $('#acct-signout').hidden = !a.signedIn;
      const close = () => { acctMenu.hidden = true; acctBtn.setAttribute('aria-expanded', 'false'); };
      acctBtn.onclick = (e) => {
        e.stopPropagation();
        acctMenu.hidden = !acctMenu.hidden;
        acctBtn.setAttribute('aria-expanded', String(!acctMenu.hidden));
      };
      if (!acctMenu.__bound) {
        acctMenu.__bound = true;
        acctMenu.addEventListener('click', (e) => e.stopPropagation());
        document.addEventListener('click', close);
        document.addEventListener('keydown', (e) => { if (e.key === 'Escape') close(); });
        $('#acct-signout').addEventListener('click', async () => {
          close();
          if (window.RESDOGS_AUTH) await window.RESDOGS_AUTH.signOut();
        });
      }
    }
    if (member) openAreaFromUrl();
  }

  // ── sign-up prompt ─────────────────────────────────────────────────────────
  function modal(id, open) {
    const el = $('#' + id);
    el.classList.toggle('hidden', !open);
    if (open && !el.__bound) {
      el.__bound = true;
      el.addEventListener('click', (e) => { if (e.target === el || e.target.closest('[data-close]')) modal(id, false); });
      document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !el.classList.contains('hidden')) modal(id, false); });
    }
  }

  function openRegister(reason) {
    const a = state.account || {};
    const unverified = a.access === 'unverified';
    $('#reg-title').textContent = unverified ? 'Verify your email first' : 'Create a free account';
    $('#reg-text').textContent = unverified
      ? `${reason} Open the link we sent to ${a.email} to activate your account.`
      : `${reason} Sign up in a minute and keep exploring.`;
    $('#reg-perks').hidden = unverified;
    $('#reg-actions-guest').hidden = unverified;
    $('#reg-actions-verify').hidden = !unverified;
    $('#reg-note').textContent = '';
    if (!$('#reg-verified').__bound) {
      $('#reg-verified').__bound = true;
      $('#reg-verified').addEventListener('click', async () => {
        const ok = window.RESDOGS_AUTH && await window.RESDOGS_AUTH.recheck();
        if (ok) { modal('reg-modal', false); toast('Email verified. Every boundary is unlocked.'); }
        else $('#reg-note').textContent = "Not verified yet. Open the link in the email first.";
      });
      $('#reg-resend').addEventListener('click', async () => {
        try { await window.RESDOGS_AUTH.resendVerification(); $('#reg-note').textContent = 'Sent. It can take a minute to arrive.'; }
        catch (err) { $('#reg-note').textContent = 'Could not send it right now. Try again in a few minutes.'; }
      });
    }
    modal('reg-modal', true);
  }

  // ── saved areas (Save button + Custom Areas) ───────────────────────────────
  function boundaryName(key) {
    return (B.boundaries.find((b) => b.key === key) || {}).name || key;
  }

  function initSaveAreas() {
    $('#btn-save').addEventListener('click', () => {
      if (!isMember()) { openRegister('Saving areas to your profile needs a free account.'); return; }
      const ids = selectedIds();
      if (!ids.length) { toast('Select one or more areas on the map first, then press Save.'); return; }
      const labels = ids.map((pid) => state.features[pid].properties.label || '');
      const shown = labels.slice(0, 3).join(', ') + (labels.length > 3 ? ` and ${labels.length - 3} more` : '');
      $('#save-summary').textContent = `${ids.length} ${boundaryName(state.boundary)} area${ids.length === 1 ? '' : 's'}: ${shown}. The metric, period and filters are saved with it.`;
      $('#save-name').value = labels.length === 1 ? labels[0] : '';
      $('#save-note').textContent = '';
      modal('save-modal', true);
      setTimeout(() => $('#save-name').focus(), 30);
    });
    $('#save-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const name = $('#save-name').value.trim();
      if (!name) { $('#save-note').textContent = 'Give it a name.'; return; }
      const ids = selectedIds();
      const btn = $('#save-go');
      btn.disabled = true;
      try {
        await api('/api/account/areas', null, { method: 'POST', body: JSON.stringify({
          name, boundary: state.boundary, ids,
          labels: ids.map((pid) => state.features[pid].properties.label || ''),
          metric: state.metric, period: state.period, filters: state.applied,
        }) });
        modal('save-modal', false);
        toast(`Saved "${name}". Find it under Custom Areas.`);
      } catch (err) {
        $('#save-note').textContent = err.message || 'Could not save it.';
      }
      btn.disabled = false;
    });
  }

  async function openSavedAreas() {
    const list = $('#saved-list');
    list.innerHTML = '<li class="saved-empty">Loading…</li>';
    modal('areas-modal', true);
    let areas = [];
    try { areas = (await api('/api/account/areas')).areas || []; }
    catch (err) { list.innerHTML = `<li class="saved-empty">Could not load your saved areas (${escapeHtml(err.message)}).</li>`; return; }
    if (!areas.length) {
      list.innerHTML = '<li class="saved-empty">Nothing saved yet. Select areas on the map and press <b>Save</b> in the top bar.</li>';
      return;
    }
    list.innerHTML = areas.map((a, i) => `<li data-i="${i}">
        <div class="saved-meta"><b>${escapeHtml(a.name)}</b>
        <span>${escapeHtml(boundaryName(a.boundary))} · ${a.ids.length} area${a.ids.length === 1 ? '' : 's'}${a.createdAt ? ' · ' + escapeHtml(new Date(a.createdAt).toLocaleDateString()) : ''}</span></div>
        <button class="btn" type="button" data-open>Open</button>
        <button class="btn ghost" type="button" data-del aria-label="Delete">Delete</button></li>`).join('');
    $$('#saved-list [data-open]').forEach((b) => b.addEventListener('click', () => {
      modal('areas-modal', false);
      applySavedArea(areas[Number(b.closest('li').dataset.i)]);
    }));
    $$('#saved-list [data-del]').forEach((b) => b.addEventListener('click', async () => {
      const a = areas[Number(b.closest('li').dataset.i)];
      if (!confirm(`Delete the saved area "${a.name}"?`)) return;
      b.disabled = true;
      try { await api('/api/account/areas/delete', null, { method: 'POST', body: JSON.stringify({ id: a.id }) }); openSavedAreas(); }
      catch (err) { toast(err.message || 'Could not delete it.'); b.disabled = false; }
    }));
  }

  function fitToSelection() {
    if (!state.map || !state.selected.size) return;
    const bounds = new maplibregl.LngLatBounds();
    const extend = (coords) => {
      if (!Array.isArray(coords)) return;
      if (typeof coords[0] === 'number') { bounds.extend([coords[0], coords[1]]); return; }
      coords.forEach(extend);
    };
    state.selected.forEach((pid) => { const f = state.features[pid]; if (f) extend(f.geometry && f.geometry.coordinates); });
    if (!bounds.isEmpty()) state.map.fitBounds(bounds, { padding: 60, maxZoom: 13, duration: 600 });
  }

  /** Re-open a saved selection: its boundary, metric, period, filters and areas. */
  async function applySavedArea(area) {
    if (!area || !B.boundaries.some((b) => b.key === area.boundary)) { toast('That saved area uses a boundary that no longer exists.'); return; }
    if (B.metrics.some((m) => m.key === area.metric)) {
      state.metric = area.metric;
      $('#metric-label').textContent = B.metrics.find((m) => m.key === area.metric).label;
      $$('#metric-panel .select-opt').forEach((x) => x.classList.toggle('active', x.dataset.metric === area.metric));
    }
    if (B.periods.some((p) => p.key === area.period)) {
      state.period = area.period;
      $('#period-label').textContent = B.periods.find((p) => p.key === area.period).label;
    }
    const filters = { ...JSON.parse(JSON.stringify(B.defaultFilters)), ...(area.filters || {}), period: state.period };
    state.applied = JSON.parse(JSON.stringify(filters));
    state.draft = JSON.parse(JSON.stringify(filters));
    Object.entries(filters).forEach(([k, v]) => {
      const input = document.querySelector(`input[data-key="${k}"]`);
      if (input) { input.value = v; input.dispatchEvent(new Event('input', { bubbles: true })); }
      const sel = document.querySelector(`select[data-filter="${k}"]`);
      if (sel) sel.value = String(v);
    });
    syncPropertyTypeSelect();
    $('#apply-filters').hidden = true;
    state.boundary = area.boundary;
    state.selected.clear();
    $$('#boundary-seg .seg-btn').forEach((x) => x.classList.toggle('active', x.dataset.boundary === area.boundary));
    await refreshAll();
    // poly_ids are row numbers in the boundary file: if the file was
    // republished and an id now names another area, fall back to the label.
    const byLabel = new Map();
    state.features.forEach((f, pid) => { if (f) byLabel.set(f.properties.label || '', pid); });
    let missing = 0;
    area.ids.forEach((pid, i) => {
      const label = area.labels[i];
      const f = state.features[pid];
      if (f && (!label || (f.properties.label || '') === label)) state.selected.add(pid);
      else if (label && byLabel.has(label)) state.selected.add(byLabel.get(label));
      else missing += 1;
    });
    const hiddenNow = [...state.selected].filter(isHiddenArea);
    hiddenNow.forEach((pid) => state.selected.delete(pid));
    syncSelection();
    fitToSelection();
    updateSummary();
    const notes = [];
    if (missing) notes.push(`${missing} area${missing === 1 ? '' : 's'} no longer exist`);
    if (hiddenNow.length) notes.push(`${hiddenNow.length} hidden by the Scale Range filter`);
    toast(notes.length ? `Opened "${area.name}" (${notes.join('; ')}).` : `Opened "${area.name}".`);
  }

  let areaFromUrlDone = false;
  async function openAreaFromUrl() {
    const id = new URLSearchParams(location.search).get('area');
    if (!id || areaFromUrlDone) return;
    areaFromUrlDone = true;
    const url = new URL(location.href);
    url.searchParams.delete('area');
    history.replaceState(null, '', url.pathname + url.search + url.hash);
    try {
      const { areas } = await api('/api/account/areas');
      const area = (areas || []).find((a) => a.id === id);
      if (!area) { toast('That saved area was not found.'); return; }
      await mapReady;
      applySavedArea(area);
    } catch (err) { toast('Could not open the saved area.'); }
  }

  window.addEventListener('resdogs:account', (e) => applyAccount(e.detail));
  if (window.RESDOGS_ACCOUNT) applyAccount(window.RESDOGS_ACCOUNT);

  // ── sponsored local professionals ──────────────────────────────────────────
  // A slim strip above the map: the professionals serving the selected areas'
  // ZIP codes (plus Houston-wide ones), or, with nothing selected, those set
  // to show anyway. Several for the same area take turns slowly.
  let sponsorSeq = 0;
  let sponsorTimer = null;
  let sponsorKey = '';
  function fitMapToSponsors() {
    const host = document.getElementById('pros-strip');
    const h = host && !host.hidden ? host.getBoundingClientRect().height + 12 : 0;
    const prev = document.documentElement.style.getPropertyValue('--pros-h');
    document.documentElement.style.setProperty('--pros-h', `${Math.round(h)}px`);
    if (state.map && prev !== `${Math.round(h)}px`) setTimeout(() => state.map.resize(), 30);
  }
  async function loadSponsors() {
    const host = document.getElementById('pros-strip');
    if (!host || !window.ResdogsSponsor) return;
    const ids = selectedIds();
    const key = `${state.boundary}|${ids.join('|')}`;
    if (key === sponsorKey) return;                  // same selection: keep the rotation going
    sponsorKey = key;
    const seq = ++sponsorSeq;
    const params = new URLSearchParams({ boundary: state.boundary, selected: ids.join('|') });
    try {
      const data = await api('/api/ads', params);
      if (seq !== sponsorSeq) return;               // a newer selection already asked
      window.ResdogsSponsor.strip(host, data, { layout: 'row' });
      // The same professionals inside Ressy (shown on phones, where Ressy
      // covers the strip); one banner at a time, sliding like the strip.
      const chatHost = document.getElementById('chat-pros');
      if (chatHost) window.ResdogsSponsor.strip(chatHost, data, { layout: 'row' });
    } catch (err) {
      if (seq === sponsorSeq) {
        window.ResdogsSponsor.strip(host, { ads: [] });
        const chatHost = document.getElementById('chat-pros');
        if (chatHost) window.ResdogsSponsor.strip(chatHost, { ads: [] });
        sponsorKey = '';
      }
    }
    fitMapToSponsors();
  }
  function scheduleSponsors() {
    clearTimeout(sponsorTimer);
    sponsorTimer = setTimeout(loadSponsors, 450);
  }
  window.addEventListener('resize', () => { clearTimeout(window.__prosFit); window.__prosFit = setTimeout(fitMapToSponsors, 150); });

  // ── Ressy AI chat ──────────────────────────────────────────────────────────
  // On phones the map is hard to work with, so Ressy is the main screen: it
  // opens full screen, and the map and the reports are where its answers land.
  const chatState = { messages: [], busy: false, started: false, userClosed: false };
  const phoneMQ = window.matchMedia('(max-width: 639px)');
  const isPhone = () => phoneMQ.matches;

  function chatBubble(role, text) {
    const el = document.createElement('div');
    el.className = `chat-msg ${role}`;
    el.textContent = text;
    $('#chat-messages').appendChild(el);
    $('#chat-messages').scrollTop = $('#chat-messages').scrollHeight;
    return el;
  }

  function chatOptions(options, multi) {
    const host = $('#chat-options');
    if (!options || !options.length) { host.hidden = true; host.innerHTML = ''; return; }
    host.hidden = false;
    host.innerHTML = options.map((o) => `<button data-opt="${String(o).replace(/"/g, '&quot;')}">${o}</button>`).join('');
    host.querySelectorAll('[data-opt]').forEach((b) => b.addEventListener('click', () => {
      if (!isMember()) { openRegister('Ressy, the AI assistant, is included with a free account.'); return; }
      const value = b.dataset.opt;
      host.hidden = true;
      host.innerHTML = '';
      chatSend(value);
    }));
  }

  function chatContext() {
    const metricLabel = (B.metrics.find((m) => m.key === state.metric) || {}).label;
    const periodLabel = (B.periods.find((p) => p.key === state.period) || {}).label;
    const count = Number(($('#sum-props').textContent || '0').replace(/,/g, '')) || 0;
    return {
      boundary: state.boundary,
      metric: state.metric,
      metricLabel,
      period: state.period,
      periodLabel,
      selectedNames: selectedLabels(),
      filters: state.applied,
      stats: { count },
      device: isPhone() ? 'phone' : 'desktop',
      scale: (() => {
        const { lo, hi } = scaleValues();
        return { auto: !!state.autoScale, min: lo, max: hi, dataMin: state.vmin, dataMax: state.vmax,
                 minCut: !state.autoScale && lo > state.vmin, maxCut: !state.autoScale && hi < state.vmax,
                 reverse: !!state.reverse, hideOutside: !!state.clipOutside, minProperties: minCount() };
      })(),
    };
  }

  /** Apply Ressy's actions. Returns what changed: 'report', 'map' or ''. */
  async function applyChatActions(actions) {
    let shown = '';
    const mapChanged = () => { if (!shown) shown = 'map'; };
    for (const a of actions || []) {
      if (a.type !== 'ask' && a.type !== 'select_areas' && a.type !== 'report_visible') mapChanged();
      if (a.type === 'set_boundary' && a.boundary !== GUEST_BOUNDARY && !isMember()) {
        openRegister('Other boundaries are available with a free account.');
      } else if (a.type === 'set_boundary' && a.boundary !== 'areas' && B.boundaries.some((b) => b.key === a.boundary)) {
        state.boundary = a.boundary;
        state.selected.clear();
        $$('#boundary-seg .seg-btn').forEach((x) => x.classList.toggle('active', x.dataset.boundary === a.boundary));
        await refreshAll();
      } else if (a.type === 'set_metric') {
        state.metric = a.metric;
        const m = B.metrics.find((x) => x.key === a.metric);
        if (m) $('#metric-label').textContent = m.label;
        $$('#metric-panel .select-opt').forEach((x) => x.classList.toggle('active', x.dataset.metric === a.metric));
        await refreshAll();
      } else if (a.type === 'set_period') {
        state.period = a.period;
        state.draft.period = a.period;
        state.applied.period = a.period;
        const p = B.periods.find((x) => x.key === a.period);
        if (p) $('#period-label').textContent = p.label;
        await refreshAll();
      } else if (a.type === 'set_filters') {
        const patch = a.reset ? { ...JSON.parse(JSON.stringify(B.defaultFilters)), ...(a.filters || {}) } : (a.filters || {});
        Object.entries(patch).forEach(([k, v]) => {
          if (k === 'period') return;
          state.draft[k] = v;
          state.applied[k] = v;
          const input = document.querySelector(`input[data-key="${k}"]`);
          if (input) { input.value = v; input.dispatchEvent(new Event('input', { bubbles: true })); }
          const sel = document.querySelector(`select[data-filter="${k}"]`);
          if (sel) sel.value = String(v);
        });
        syncListFilters();
        syncPropertyTypeSelect();
        $('#apply-filters').hidden = true;
        await refreshAll();
      } else if (a.type === 'set_scale') {
        applyScaleAction(a);
      } else if (a.type === 'select_areas') {
        const idx = (a.poly_ids || []).map(Number).filter((pid) => state.features[pid]);
        if (idx.length) {
          window.__rd.select(idx);
          // Frame every selected area (e.g. all the subdivisions of a ZIP), not just the first.
          const bounds = idx.length > 1 ? selectionBounds() : null;
          const c = state.centroids[idx[0]];
          if (bounds) state.map.fitBounds(bounds, { padding: 60, maxZoom: 13 });
          else if (c) state.map.flyTo({ center: c, zoom: 12 });
          mapChanged();
        }
        if (a.report && await openReport()) shown = 'report';
      } else if (a.type === 'report_visible') {
        // Ressy: a report on every area the map shows now (its range,
        // confidence level and filters were set by the actions before).
        selectAllVisible();
        if (await openReport()) shown = 'report';
      } else if (a.type === 'ask') {
        chatOptions(a.options || [], a.multi);
      }
    }
    return shown;
  }

  /** Phone: a button under Ressy's reply that shows the changed map. */
  function chatShowMapButton(bubble) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'chat-inline';
    b.textContent = 'Show on the map →';
    b.addEventListener('click', () => {
      chatState.userClosed = true;
      state.openChat(false);
      $('.map-card').scrollIntoView({ block: 'start' });
    });
    bubble.appendChild(b);
  }

  async function chatSend(text) {
    const value = String(text || '').trim();
    if (!value || chatState.busy) return;
    // Guests can open Ressy (on phones it is the first screen), but chatting
    // needs a free account. Keep what they typed for after they sign in.
    if (!isMember()) { openRegister('Ressy, the AI assistant, is included with a free account.'); return; }
    chatState.messages.push({ role: 'user', content: value });
    chatBubble('user', value);
    chatOptions([], false);
    chatState.busy = true;
    $('#chat-send').disabled = true;
    $('#chat-input').value = '';
    const typing = chatBubble('bot typing', 'Ressy is thinking…');
    try {
      const res = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...(await authHeaders()) },
        body: JSON.stringify({ messages: chatState.messages, context: chatContext() }),
      });
      const data = await res.json();
      typing.remove();
      if (res.status === 401) {
        chatBubble('bot', 'Please sign in to keep chatting with me.');
        openRegister('Ressy, the AI assistant, is included with a free account.');
        return;
      }
      const reply = data.reply || '…';
      chatState.messages.push({ role: 'assistant', content: reply });
      const bubble = chatBubble('bot', reply);
      const shown = await applyChatActions(data.actions || []);
      if (isPhone() && shown === 'report') {
        // The report is the answer: step aside so it shows (the pill brings Ressy back).
        state.openChat(false);
        $('#report').scrollIntoView({ block: 'start' });
      } else if (isPhone() && shown === 'map') {
        chatShowMapButton(bubble);
        $('#chat-messages').scrollTop = $('#chat-messages').scrollHeight;
      }
    } catch (err) {
      typing.remove();
      chatBubble('bot', 'I could not reach the server. Please try again.');
      console.warn('[chat]', err);
    } finally {
      chatState.busy = false;
      $('#chat-send').disabled = false;
      // On a phone, refocusing would pop the keyboard over the answer.
      if (!isPhone()) $('#chat-input').focus();
    }
  }

  function initChat() {
    const open = (v) => {
      $('#chat-panel').hidden = !v;
      $('#chat-fab').hidden = v;
      document.documentElement.classList.toggle('chat-full', v && isPhone());
      if (v && !chatState.started) {
        chatState.started = true;
        const hello = isPhone()
          ? 'Hi! I’m Ressy, the ResDogs real-estate assistant. Ask me about any Houston area, ZIP code or address, and I’ll bring up the numbers or a full report. Try:'
          : 'Hi! I’m Ressy, the ResDogs real-estate assistant. Ask me about any area, or try a suggestion:';
        chatState.messages.push({ role: 'assistant', content: hello });
        chatBubble('bot', hello);
        chatOptions(['Report for Katy', '4+ beds under $500k', 'Show rental prices', 'Compare Sugar Land and Cypress'], false);
      }
      // A phone keyboard would cover the suggestions: let them tap the box first.
      if (v && !isPhone()) setTimeout(() => $('#chat-input').focus(), 50);
    };
    state.openChat = open;
    // Chatting is for registered members (signed in, email verified). On a
    // phone guests still see Ressy first; sending asks them to sign up.
    $('#chat-fab').addEventListener('click', () => {
      if (!isMember() && !isPhone()) { openRegister('Ressy, the AI assistant, is included with a free account.'); return; }
      chatState.userClosed = false;
      open(true);
    });
    const close = () => { chatState.userClosed = true; open(false); };
    $('#chat-close').addEventListener('click', close);
    $('#chat-map').addEventListener('click', close);
    // Signing out forgets the conversation. On a phone Ressy stays the main
    // screen (unless they had put it away); elsewhere it closes.
    state.resetChat = () => {
      chatState.messages = []; chatState.started = false;
      $('#chat-messages').textContent = ''; chatOptions([], false);
      open(isPhone() && !chatState.userClosed);
    };
    // iOS keeps fixed elements full height under the keyboard: size the
    // full-screen chat to the part of the screen that is visible.
    const vv = window.visualViewport;
    if (vv) {
      const fit = () => {
        const panel = $('#chat-panel');
        panel.style.setProperty('--vvh', `${vv.height}px`);
        panel.style.setProperty('--vvt', `${vv.offsetTop}px`);
        $('#chat-messages').scrollTop = $('#chat-messages').scrollHeight;
      };
      vv.addEventListener('resize', fit);
      vv.addEventListener('scroll', fit);
      fit();
    }
    phoneMQ.addEventListener('change', () => {
      document.documentElement.classList.toggle('chat-full', !$('#chat-panel').hidden && isPhone());
    });
    if (isPhone()) open(true);
    $('#chat-form').addEventListener('submit', (e) => {
      e.preventDefault();
      chatSend($('#chat-input').value);
    });
    $('#chat-input').addEventListener('focus', () => $('#chat-panel').classList.add('typing'));
    $('#chat-input').addEventListener('blur', () => $('#chat-panel').classList.remove('typing'));
  }

  // ── report boxes ON the map ───────────────────────────────────────────────
  // Owner 2026-10-25: "permíteme agregar cajas al mapa". Every report card can
  // be pinned as a draggable window floating over the map (max 3 at once).
  // The boxes refresh with the fresh numbers every time a report is generated.
  const WINDOW_WIDTH = {
    'Market Health': 340,
    'Sales · Tax · Rent': 400,
    'Time Series': 400,
    'Top Areas — Forecast Comparison': 460,
    'Year Built': 340,
    'Month-to-Month Comparison': 400,
    'Forecast (next 5 years)': 420,
  };
  const MAP_WINDOW_LIMIT = 3;
  const mapWindows = new Map(); // title -> element
  let mapWindowTop = 1;         // z-index of the front-most box

  // A card's key for its map box: data-key when the visible title changes
  // (the Time Series title names the metric), else the title itself.
  function cardTitle(card) {
    const t = card.querySelector('.card-title');
    return t ? (t.dataset.key || t.textContent.trim()) : 'Report';
  }
  function cardLabel(card) {
    const t = card.querySelector('.card-title');
    return t ? t.textContent.trim() : 'Report';
  }

  function syncPinButtons() {
    $$('#report .card').forEach((card) => {
      const head = card.querySelector('.card-head');
      if (!head || head.querySelector('[data-pin-card]')) return;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'pin-btn';
      btn.dataset.pinCard = '1';
      btn.title = 'Pin this card on the map';
      btn.setAttribute('aria-label', 'Pin this card on the map');
      btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/></svg>';
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleMapWindow(card);
      });
      head.appendChild(btn);
      if (!head.dataset.collapseWired) {
        head.dataset.collapseWired = '1';
        head.addEventListener('click', (e) => {
          if (e.target.closest('button')) return;
          card.classList.toggle('collapsed');
        });
      }
    });
  }

  // Restored: these went missing in be3069f, leaving the pin button dead and
  // every report ending in "refreshMapWindows is not defined".
  function fillWindowBody(win, card) {
    const body = win.querySelector('.map-window-body');
    const src = card.querySelector('.card-body');
    if (!body || !src) return;
    body.innerHTML = src.innerHTML;
    // The copy must not carry the card's ids: the map sits before the report
    // in the page, so $('#market-health') would find the box instead of the
    // card and the next report would be written into the copy.
    body.querySelectorAll('[id]').forEach((el) => el.removeAttribute('id'));
    // The copied charts have no listeners: wire their hover again.
    if (body.querySelector('.pf-chart') && state.lastForecast) wireForecastHover(body, state.lastForecast);
    if (body.querySelector('.yb-wrap')) wireYearBuilt(body);
    if (body.querySelector('.inv-wrap')) wireRentalYield(body);
    if (body.querySelector('.mo-wrap')) wireMarketOverview(body);
    if (body.querySelector('.deal-table')) wireDeals(body);
    if (body.querySelector('.ts-chart') && state.lastTimeSeries) wireTimeSeries(body, state.lastTimeSeries);
  }

  function toggleMapWindow(card) {
    const title = cardTitle(card);
    if (mapWindows.has(title)) { closeMapWindow(title); return; }
    if (mapWindows.size >= MAP_WINDOW_LIMIT) {
      toast(`Only ${MAP_WINDOW_LIMIT} boxes on the map — close one first.`);
      return;
    }
    const host = $('.map-host');
    if (!host) return;
    let layer = document.getElementById('map-windows');
    if (!layer) {
      layer = document.createElement('div');
      layer.id = 'map-windows';
      layer.className = 'map-windows';
      host.appendChild(layer);
    }
    const win = document.createElement('div');
    win.className = 'map-window';
    // The box you grab or click comes to the front, so a box dragged over
    // or under another never stays hidden behind it.
    win.style.zIndex = String(++mapWindowTop);
    win.addEventListener('pointerdown', () => { win.style.zIndex = String(++mapWindowTop); });
    win.style.width = `${WINDOW_WIDTH[title] || 340}px`;
    const i = mapWindows.size;
    win.style.left = `${14 + i * 22}px`;
    win.style.top = `${14 + i * 22}px`;

    const head = document.createElement('div');
    head.className = 'map-window-head';
    const label = document.createElement('span');
    label.className = 'map-window-title';
    label.textContent = cardLabel(card);
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'map-window-close';
    close.setAttribute('aria-label', 'Close');
    close.textContent = '✕';
    close.addEventListener('click', (e) => { e.stopPropagation(); closeMapWindow(title); });
    head.append(label, close);

    const body = document.createElement('div');
    body.className = 'map-window-body';
    // The copied HTML has no listeners: handle the card's clicks here, so a
    // pinned stat still recolours the map and a Top Areas row still selects.
    body.addEventListener('click', (e) => {
      const stp = e.target.closest('[data-stp]');
      if (stp) { focusStp(stp); return; }       // enlarge a Sales / Tax / Rent panel in the box
      const metricEl = e.target.closest('[data-metric]');
      if (metricEl) { setMetric(metricEl.dataset.metric); return; }
      const pidEl = e.target.closest('[data-pid]');
      if (pidEl) selectPoly(Number(pidEl.dataset.pid));
    });
    body.addEventListener('change', (e) => {
      if (e.target.matches('[data-health-days]')) setHealthDays(e.target.value);
      if (e.target.matches('[data-stp-days]')) setStpDays(e.target.value);
      if (e.target.matches('[data-card-days]')) setCardDays(e.target.dataset.cardDays, e.target.value);
      if (e.target.matches('[data-fc-sort]')) onComparisonSort(e.target);
    });
    win.append(head, body);
    fillWindowBody(win, card);
    makeWindowDraggable(win, head);
    layer.appendChild(win);
    mapWindows.set(title, win);
    card.classList.add('pinned');
  }

  function closeMapWindow(title) {
    const win = mapWindows.get(title);
    if (win) win.remove();
    mapWindows.delete(title);
    $$('#report .card').forEach((c) => {
      if (cardTitle(c) === title) c.classList.remove('pinned');
    });
  }

  function refreshMapWindows() {
    if (!mapWindows.size) return;
    $$('#report .card').forEach((card) => {
      const win = mapWindows.get(cardTitle(card));
      if (win) {
        fillWindowBody(win, card);
        const label = win.querySelector('.map-window-title');
        if (label) label.textContent = cardLabel(card);
      }
    });
  }

  function makeWindowDraggable(win, handle) {
    let dragging = false, startX = 0, startY = 0, originX = 0, originY = 0;
    handle.addEventListener('pointerdown', (e) => {
      if (e.target.closest('button')) return;
      const host = win.parentElement.getBoundingClientRect();
      const rect = win.getBoundingClientRect();
      originX = rect.left - host.left;
      originY = rect.top - host.top;
      win.style.left = `${originX}px`;
      win.style.top = `${originY}px`;
      startX = e.clientX;
      startY = e.clientY;
      dragging = true;
      handle.setPointerCapture(e.pointerId);
      e.preventDefault();
    });
    handle.addEventListener('pointermove', (e) => {
      if (!dragging) return;
      const host = win.parentElement.getBoundingClientRect();
      const maxX = Math.max(0, host.width - win.offsetWidth);
      const maxY = Math.max(0, host.height - win.offsetHeight);
      const x = Math.min(maxX, Math.max(0, originX + (e.clientX - startX)));
      const y = Math.min(maxY, Math.max(0, originY + (e.clientY - startY)));
      win.style.left = `${x}px`;
      win.style.top = `${y}px`;
    });
    const stop = (e) => {
      if (!dragging) return;
      dragging = false;
      try { handle.releasePointerCapture(e.pointerId); } catch (err) { /* already released */ }
    };
    handle.addEventListener('pointerup', stop);
    handle.addEventListener('pointercancel', stop);
  }

  // ── report card layout (owner 2026-12-23) ─────────────────────────────────
  // Same-size cards, two per row; content that does not fit scrolls inside
  // the card. Each card can be expanded to the full width (and its full
  // height) and dragged by its handle to a new place. The order and the
  // expanded cards are remembered in this browser.
  const LAYOUT_KEY = 'resdogs.reportLayout.v1';
  const ICON_EXPAND = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6"/><path d="M9 21H3v-6"/><path d="M21 3l-7 7"/><path d="M3 21l7-7"/></svg>';
  const ICON_SHRINK = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 14h6v6"/><path d="M20 10h-6V4"/><path d="M14 10l7-7"/><path d="M3 21l7-7"/></svg>';
  const ICON_GRIP = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="9" cy="5" r="1.6"/><circle cx="15" cy="5" r="1.6"/><circle cx="9" cy="12" r="1.6"/><circle cx="15" cy="12" r="1.6"/><circle cx="9" cy="19" r="1.6"/><circle cx="15" cy="19" r="1.6"/></svg>';

  function cardGrid() { return $('#report-cards'); }
  function reportCards() { return $$('#report-cards > .card'); }

  function readLayout() {
    try { return JSON.parse(localStorage.getItem(LAYOUT_KEY) || 'null') || {}; } catch (err) { return {}; }
  }
  function saveLayout() {
    try {
      localStorage.setItem(LAYOUT_KEY, JSON.stringify({
        order: reportCards().map((c) => c.dataset.card),
        expanded: reportCards().filter((c) => c.classList.contains('expanded')).map((c) => c.dataset.card),
      }));
    } catch (err) { /* storage blocked: the layout just is not remembered */ }
  }

  function setExpanded(card, on) {
    card.classList.toggle('expanded', on);
    const btn = card.querySelector('[data-card-expand]');
    if (btn) {
      btn.innerHTML = on ? ICON_SHRINK : ICON_EXPAND;
      btn.title = on ? 'Back to normal size' : 'Expand to full width';
      btn.setAttribute('aria-label', btn.title);
      btn.setAttribute('aria-pressed', String(on));
    }
  }

  /** Expand + drag buttons in every card header (next to the pin). */
  function syncCardTools() {
    reportCards().forEach((card) => {
      const head = card.querySelector('.card-head');
      if (!head) return;
      const existing = head.querySelector('.card-tools');
      if (existing) {
        // the pin button is added later by syncPinButtons: keep it in the group
        const pinLate = head.querySelector(':scope > [data-pin-card]');
        if (pinLate) existing.append(pinLate);
        return;
      }
      const tools = document.createElement('div');
      tools.className = 'card-tools';
      const exp = document.createElement('button');
      exp.type = 'button';
      exp.className = 'pin-btn';
      exp.dataset.cardExpand = '1';
      exp.addEventListener('click', (e) => {
        e.stopPropagation();
        const on = !card.classList.contains('expanded');
        setExpanded(card, on);
        if (on) card.classList.remove('collapsed');
        saveLayout();
        if (on) card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      });
      const grip = document.createElement('button');
      grip.type = 'button';
      grip.className = 'pin-btn card-grip';
      grip.dataset.cardGrip = '1';
      grip.title = 'Drag to move this card';
      grip.setAttribute('aria-label', 'Drag to move this card');
      grip.innerHTML = ICON_GRIP;
      grip.addEventListener('click', (e) => e.stopPropagation());
      wireCardDrag(card, grip);
      const pin = head.querySelector('[data-pin-card]');
      tools.append(grip, exp);
      if (pin) tools.append(pin);
      head.appendChild(tools);
      setExpanded(card, card.classList.contains('expanded'));
    });
  }

  /** Drag a card by its grip: it follows the pointer, the others make room. */
  function wireCardDrag(card, grip) {
    grip.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const grid = cardGrid();
      // Listen on the document, not with pointer capture on the grip: moving
      // the card in the DOM drops the capture, which ended the drag early.
      card.classList.add('dragging');
      document.body.classList.add('card-dragging');
      let scrollTimer = null;
      const move = (ev) => {
        // auto-scroll near the window edges
        clearInterval(scrollTimer);
        const edge = 70;
        if (ev.clientY < edge || ev.clientY > window.innerHeight - edge) {
          const dy = ev.clientY < edge ? -14 : 14;
          scrollTimer = setInterval(() => window.scrollBy(0, dy), 16);
        }
        const target = document.elementFromPoint(ev.clientX, ev.clientY);
        const over = target && target.closest('#report-cards > .card');
        if (!over || over === card) return;
        const cards = reportCards();
        const from = cards.indexOf(card), to = cards.indexOf(over);
        grid.insertBefore(card, from < to ? over.nextSibling : over);
      };
      const up = () => {
        clearInterval(scrollTimer);
        card.classList.remove('dragging');
        document.body.classList.remove('card-dragging');
        document.removeEventListener('pointermove', move);
        document.removeEventListener('pointerup', up);
        document.removeEventListener('pointercancel', up);
        saveLayout();
      };
      document.addEventListener('pointermove', move);
      document.addEventListener('pointerup', up);
      document.addEventListener('pointercancel', up);
    });
  }

  function applySavedLayout() {
    const grid = cardGrid();
    if (!grid) return;
    const saved = readLayout();
    if (Array.isArray(saved.order)) {
      const fresh = reportCards().filter((c) => !saved.order.includes(c.dataset.card));
      saved.order.forEach((k) => {
        const c = grid.querySelector(`:scope > .card[data-card="${k}"]`);
        if (c) grid.appendChild(c);
      });
      fresh.forEach((c) => grid.appendChild(c));   // cards added since the layout was saved
    }
    const exp = new Set(saved.expanded || []);
    reportCards().forEach((c) => setExpanded(c, exp.has(c.dataset.card)));
  }

  function initCardLayout() {
    const grid = cardGrid();
    if (!grid) return;
    grid.dataset.defaultOrder = reportCards().map((c) => c.dataset.card).join(',');
    applySavedLayout();
    syncCardTools();
    const reset = $('#report-layout-reset');
    if (reset) reset.addEventListener('click', () => {
      try { localStorage.removeItem(LAYOUT_KEY); } catch (err) { /* ignore */ }
      grid.dataset.defaultOrder.split(',').forEach((k) => {
        const c = grid.querySelector(`:scope > .card[data-card="${k}"]`);
        if (c) grid.appendChild(c);
      });
      reportCards().forEach((c) => { setExpanded(c, false); c.classList.remove('collapsed'); });
      toast('Card layout reset.');
    });
  }

  // ── guided tour (mirrors new kwizi's TourModal) ───────────────────────────
  const TOUR_STEPS = [
    { title: 'Welcome to RESDOGS', icon: '🧭', placement: 'center', text: 'Explore the Houston real-estate market with interactive maps, local insights and detailed area reports.' },
    { sel: '.header', title: 'Top bar', icon: '🗺️', placement: 'bottom', text: 'Start this guided tour, save your session or manage your account from here.' },
    { sel: '.summary', title: 'Live summary', icon: '📋', placement: 'bottom', text: 'See the active boundary, metric, time period, school filters and counts at a glance.' },
    { sel: '[data-section="boundary"]', title: 'Pick a boundary', icon: '📐', placement: 'right', text: 'Switch between Subdivisions, ZIP codes, school districts and more. The map repaints immediately.' },
    { sel: '[data-section="metric"]', title: 'Choose a metric', icon: '📊', placement: 'right', text: 'Colour the map by sales price, rental price, price per sq.ft., days on market, tax rate and more.' },
    { sel: '[data-section="period"]', title: 'Close period', icon: '📅', placement: 'right', text: 'Rolling windows (Last 12 months, 3 years, 5 years) are anchored to the last close date in the data; the calendar options select one exact year.' },
    { sel: '[data-section="search"]', title: 'Search areas', icon: '🔍', placement: 'right', text: 'Type an area name, address or ZIP to find and select matching polygons.' },
    { sel: '[data-section="advanced"]', title: 'Advanced filters', icon: '⚙️', placement: 'right', text: 'Square footage, lot size, year built, DOM, list-to-sale, property type, cities and schools.' },
    { sel: '.map-tools', title: 'Map tools', icon: '🖱️', placement: 'left', text: 'Select individual areas, draw a box or a lasso. Every area inside is selected automatically.' },
    { sel: '#map', title: 'Select on the map', icon: '🎯', placement: 'center', text: 'Click any polygon to select it. With Multi-select on you can add or remove areas one by one.' },
    { sel: '#tool-report, .map-tools', title: 'Generate the report', icon: '📈', placement: 'left', text: 'After selecting areas, press Generate Report. The report opens below the map with Houston Market Overview, Market Health, Sales · Tax · Rent, Time Series, Top Areas (forecast comparison), Month-to-Month Comparison, Forecast and Year Built.' },
    { sel: '#chat-fab', title: 'Ask Ressy', icon: '🐶', placement: 'left', text: 'Ressy, the AI assistant, sets up the map for you from a plain-English question: boundary, metric, period, every filter, the color scale (range, reverse, hide areas outside it) and the areas. Included with a free account.' },
    // Report cards. With a report open the tour points at each button;
    // otherwise one step sums them up (see tourSteps()).
    { when: 'no-report', title: 'Arrange the report cards', icon: '🧩', placement: 'center', text: 'Every report card can be moved and resized: drag its ⠿ handle to a new place, press ⤢ to expand it to the full width and height, press the pin to float it as a box on the map (up to 3), or click its title to fold it. Your layout is remembered in this browser, and Reset layout puts it back. Open a report and press Tour again to see each button.' },
    { when: 'report', sel: '#report-cards > .card [data-card-grip]', title: 'Move a card', icon: '✋', placement: 'bottom', text: 'Drag a card by its ⠿ handle to any place in the report; the other cards make room. Near the top or bottom of the window the page scrolls, so a card can travel the whole report.' },
    { when: 'report', sel: '#report-cards > .card [data-card-expand]', title: 'Expand a card', icon: '⤢', placement: 'bottom', text: 'Cards sit two per row and scroll inside when their content is long. Press ⤢ to expand a card to the full width and its full height; press it again to return to the normal size.' },
    { when: 'report', sel: '#report-cards > .card [data-pin-card]', title: 'Pin it to the map', icon: '📌', placement: 'bottom', text: 'The pin floats the card as a box over the map, so you can read it next to the areas. Drag a box by its title bar, click it to bring it to the front, and close it with ✕ or the pin. Up to 3 boxes at once; they refresh with every new report.' },
    { when: 'report', sel: '#report-cards > .card .card-head', title: 'Fold a card', icon: '↕️', placement: 'bottom', text: 'Click a card title to fold the card down to its header and make room; click again to open it.' },
    { when: 'report', sel: '#report-layout-reset', title: 'Your layout is remembered', icon: '💾', placement: 'bottom', text: 'The order of the cards and which ones are expanded are saved in this browser for your next report. Reset layout puts every card back in its original place and size. Export PDF prints the report as it is arranged.' },
    { title: 'You are ready', icon: '✅', placement: 'center', text: 'Hover the charts for exact values and click a stat to recolour the map. Press Tour any time to see this again.' },
  ];
  let tourIdx = 0;
  let tourList = TOUR_STEPS;

  /** The steps for this tour: the report-card steps that fit the page, and
   *  only steps whose target is on the page (so STEP X OF N and Back work). */
  function tourSteps() {
    const report = document.getElementById('report');
    const open = !!(report && !report.hidden && document.querySelector('#report-cards > .card'));
    return TOUR_STEPS.filter((st) => {
      if (st.when === 'report' && !open) return false;
      if (st.when === 'no-report' && open) return false;
      return !st.sel || !!tourTarget(st);
    });
  }

  function tourTarget(step) {
    if (!step || !step.sel) return null;
    const list = String(step.sel).split(',').map((x) => x.trim());
    for (const sel of list) {
      const el = document.querySelector(sel);
      // getClientRects, not offsetParent: offsetParent is null for fixed
      // elements (the Ressy button), which made the tour skip them.
      if (el && !el.hidden && el.getClientRects().length) return el;
    }
    return null;
  }

  function placeTourCardFor(step, el) {
    const card = document.getElementById('tour-card');
    if (!card) return;
    const vw = window.innerWidth, vh = window.innerHeight;
    const cw = card.offsetWidth, ch = card.offsetHeight;
    let x = (vw - cw) / 2, y = (vh - ch) / 2;
    if (el) {
      const r = el.getBoundingClientRect();
      const gap = 14;
      const right = r.right + gap, left = r.left - cw - gap;
      const below = r.bottom + gap, above = r.top - ch - gap;
      const fitsRight = right + cw <= vw - 12, fitsLeft = left >= 12;
      const fitsBelow = below + ch <= vh - 12, fitsAbove = above >= 12;
      if (step.placement === 'right' && fitsRight) { x = right; y = r.top; }
      else if (step.placement === 'left' && fitsLeft) { x = left; y = r.top; }
      else if (step.placement === 'bottom' && fitsBelow) { x = r.left; y = below; }
      else if (step.placement === 'top' && fitsAbove) { x = r.left; y = above; }
      else if (fitsRight) { x = right; y = r.top; }
      else if (fitsLeft) { x = left; y = r.top; }
      else if (fitsBelow) { x = r.left; y = below; }
      else { x = r.left; y = Math.max(12, above); }
    }
    x = Math.max(12, Math.min(x, vw - cw - 12));
    y = Math.max(12, Math.min(y, vh - ch - 12));
    card.style.left = x + 'px';
    card.style.top = y + 'px';
  }

  function showTourStep() {
    document.querySelectorAll('.tour-focus').forEach((el) => el.classList.remove('tour-focus'));
    const modal = document.getElementById('tour-modal');
    if (!modal) return;
    if (tourIdx >= tourList.length) { closeTour(); return; }
    const step = tourList[tourIdx];
    const el = tourTarget(step);
    const dim = document.getElementById('tour-dim');
    if (dim) dim.hidden = !!el;
    if (el) {
      el.classList.add('tour-focus');
      el.scrollIntoView({ behavior: 'auto', block: 'center', inline: 'center' });
    }
    document.getElementById('tour-title').textContent = step.title;
    document.getElementById('tour-text').textContent = step.text;
    document.getElementById('tour-icon').textContent = step.icon || '✦';
    document.getElementById('tour-step').textContent = 'STEP ' + (tourIdx + 1) + ' OF ' + tourList.length;
    const dots = document.getElementById('tour-dots');
    if (dots) dots.innerHTML = tourList.map((_, i) => '<span class="tour-dot' + (i === tourIdx ? ' on' : '') + '"></span>').join('');
    const next = document.getElementById('tour-next');
    if (next) next.textContent = tourIdx === tourList.length - 1 ? 'Finish' : 'Next';
    const prev = document.getElementById('tour-prev');
    if (prev) prev.hidden = tourIdx === 0;
    modal.classList.remove('hidden');
    requestAnimationFrame(() => placeTourCardFor(step, el));
  }

  function closeTour() {
    document.querySelectorAll('.tour-focus').forEach((el) => el.classList.remove('tour-focus'));
    const modal = document.getElementById('tour-modal');
    if (modal) modal.classList.add('hidden');
  }

  function initTour() {
    const btn = document.getElementById('btn-tour');
    if (!btn) return;
    btn.addEventListener('click', () => { tourList = tourSteps(); tourIdx = 0; showTourStep(); });
    document.getElementById('tour-next')?.addEventListener('click', () => {
      if (tourIdx >= tourList.length - 1) { closeTour(); return; }
      tourIdx++;
      showTourStep();
    });
    document.getElementById('tour-prev')?.addEventListener('click', () => { tourIdx = Math.max(0, tourIdx - 1); showTourStep(); });
    document.getElementById('tour-skip')?.addEventListener('click', closeTour);
    document.getElementById('tour-close')?.addEventListener('click', closeTour);
    document.getElementById('tour-modal')?.addEventListener('click', (e) => {
      if (e.target === document.getElementById('tour-modal') || e.target === document.getElementById('tour-dim')) closeTour();
    });
    window.addEventListener('resize', () => {
      const modal = document.getElementById('tour-modal');
      if (modal && !modal.classList.contains('hidden')) {
        const step = tourList[tourIdx] || {};
        placeTourCardFor(step, tourTarget(step));
      }
    });
  }

  // ── boot ───────────────────────────────────────────────────────────────────
  function boot() {
    initSections();
    initSelects();
    initBoundary();
    initRanges();
    initScale();
    initMarketHealth();
    initForecastComparison();
    initCardLayout();
    initMapTools();
    initSidebar();
    initSearch();
    initReset();
    initRatings();
    initLayers();
    initMap();
    scheduleSponsors();          // the "show anyway" banner does not wait for the map data
    initDrawCanvas();
    initChat();
    syncPinButtons();
    initTour();
    initSaveAreas();
    // Proximity manifest (kept for compatibility; rows = 0 after the exact-only
    // placement change, so the tooltip no longer shows an approximation note).
    fetch('/api/zip-fallback')
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => { if (d && d.byPolygon) state.zipFallback = d.byPolygon; })
      .catch(() => {});
    if (window.RESDOGS_ACCOUNT) applyAccount(window.RESDOGS_ACCOUNT);
    $$('#boundary-seg .seg-btn').forEach((b) => b.classList.toggle('active', b.dataset.boundary === state.boundary));
    // Start both data requests now, in parallel, rather than after the base
    // map has loaded and one after the other. Guests go straight to Zip
    // Codes; a remembered member first waits for the sign-in (its token is
    // needed for the other boundaries).
    const ready = memberHint ? accountReady : Promise.resolve();
    const startP = ready.then(() => {
      if (!isMember() && state.boundary !== GUEST_BOUNDARY) {
        state.boundary = GUEST_BOUNDARY;
        $$('#boundary-seg .seg-btn').forEach((b) => b.classList.toggle('active', b.dataset.boundary === state.boundary));
      }
      const boundary = state.boundary;
      const boundaryP = fetchBoundary(boundary);
      const valuesP = fetchValues();
      boundaryP.catch(() => {});
      valuesP.catch(() => {});
      return { boundary, boundaryP, valuesP };
    });
    const whenLoaded = new Promise((r) => state.map.on('load', r));
    Promise.all([startP, whenLoaded]).then(([{ boundary, boundaryP, valuesP }]) =>
      loadBoundary(boundary, boundaryP).then(() => loadValues(valuesP)))
      .catch((e) => { console.error(e); toast('Could not load the map data.'); })
      .finally(() => {
        resolveMapReady();
        // The account changed the boundary while the first load was in flight.
        if (state.loadedBoundary && state.loadedBoundary !== state.boundary) refreshAll();
      });
    initSelectsData();
    updateSummary();
  }

  // Small debug/QA surface (used by the smoke test; harmless in production).
  window.__rd = {
    state,
    select(indexes) {
      state.selected = new Set((indexes || []).filter((i) => !isHiddenArea(i)));
      syncSelection();
    },
    openReport() {
      state.reportOpen = true;
      document.getElementById('report').hidden = false;
      document.getElementById('tool-report').hidden = true;
      return renderReport();
    },
    refresh: refreshAll,
    // QA: lay the report out for paper without opening the print dialog.
    async preparePrint() { state.lastSnapshot = await mapSnapshot(); preparePrint(state.lastSnapshot); },
    finishPrint,
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
