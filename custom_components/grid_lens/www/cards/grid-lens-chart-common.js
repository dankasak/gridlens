/*
 * Shared plumbing + pure helpers for the Grid Lens advisory chart cards
 * (grid-lens-{soc,dispatch,power,price,cash}-chart-card.js) and the slimmed
 * grid-lens-advisory-card.js status card. Not a lovelace resource itself —
 * just an ES module the registered card files import from.
 *
 * Each chart used to live inside one monolithic card sharing a single
 * crosshair; they're now independent cards (so users can place/resize them
 * with the standard Lovelace section editor), each with its own crosshair,
 * its own Today/Horizon toggle, and its own throttled history fetch (scoped
 * to only the series it actually plots — see wantsSocHistory/wantsEnergyHistory
 * on GridLensChartCardBase).
 */

export const GW = 720, GML = 44, GMR = 12;  // shared plot geometry across every chart
// Right margin widened to make room for a secondary (right-hand) axis' tick labels — see
// multiLineChart's own `rax ? RIGHT_AXIS_MR : GMR`. Shared here too because the crosshair's
// mouse->time math (_xOf()/_wireCrosshair() below) has to use the SAME effective margin as
// whatever actually got drawn, or the hovered pixel and the reported time/value drift apart
// the further right you hover — see GridLensChartCardBase.hasRightAxis.
export const RIGHT_AXIS_MR = 34;
export const VIEW_BACK_MS = 2 * 3600000;    // show 2h of history to the left of "now"

// Zoom slider stops (half-span, ms) — GridLensChartCardBase._timeScale() clamps the
// Today/Horizon window to [now-half, now+half] when zoomed. `null` (last stop) means
// "All": no clamp, the full Today/Horizon window as selected by those buttons. Symmetric
// around "now" (user choice, 2026-10-12) rather than trimming history only or cutting the
// forecast outright — a slider that narrows both edges together reads like any other
// chart-zoom control instead of inventing a third, asymmetric convention.
export const ZOOM_STOPS = [
  15 * 60000, 30 * 60000, 3600000, 2 * 3600000, 4 * 3600000,
  6 * 3600000, 12 * 3600000, 24 * 3600000, null,
];

// Label for a ZOOM_STOPS half-span — "±2h" etc, "All" for the null sentinel.
export function fmtZoomSpan(ms) {
  if (ms == null) return 'All';
  if (ms < 3600000) return `±${Math.round(ms / 60000)}m`;
  const h = ms / 3600000;
  return `±${h % 1 === 0 ? h : h.toFixed(1)}h`;
}

// ---------------------------------------------------------------- pure helpers

// Downsample a {t,v} series to at most `max` points (keeps rendering light). Buckets by
// TIME, not by raw array index: index-based striding assumes points are evenly spaced, but
// real HA history isn't — a power sensor updates near-continuously while a device is active
// and barely at all while idle. An index stride sized for the dense (active) stretch can
// step clean over an entire idle stretch, including the transition point where the value
// actually drops back to zero — leaving a step-drawn series holding its last "on" reading
// all the way out to wherever the stride next happens to land, however much later that is.
// Found via a real EV charger: 20 minutes of genuine ~1.8kW charging, stride-sampled down to
// where the off-transition fell between two kept indices, then held "on" for the following
// ~3 idle hours until the next kept (and coincidentally also off) sample. Time buckets can't
// do that — each bucket is a fixed wall-clock slice, so the transition survives in whichever
// bucket it actually falls into, capping the worst-case error at one bucket width.
// `opts.peak` (used by the power chart's measured kW series): also keep each bucket's
// largest-magnitude sample, inserted in time order just before that bucket's closing
// sample, when it's a real excursion the closing sample doesn't already represent
// (>1.2x and >0.3 bigger in absolute value). Without it a short transient — a 4-minute
// 12 kW solar burst dropped into one ~4-minute bucket — is represented only by whatever
// the bucket happened to end on and then splined away entirely. Left off for monotone-ish
// series (SOC, cumulative cash) where "highest value in the bucket" would bias the curve
// upward rather than preserve a feature.
export function ds(pts, max = 160, opts = {}) {
  if (!pts || pts.length <= max) return pts || [];
  const t0 = pts[0].t.getTime(), t1 = pts[pts.length - 1].t.getTime();
  if (t1 <= t0) return [pts[0], pts[pts.length - 1]];
  const bucketMs = (t1 - t0) / max;
  const peak = !!opts.peak;
  const out = [];
  let bucket = -1, bExtreme = null;
  const flushExtreme = () => {
    if (!bExtreme) return;
    const last = out[out.length - 1];
    if (bExtreme === last) return;
    const a = Math.abs(bExtreme.v), b = Math.abs(last ? last.v : 0);
    if (a > b + 0.3 && a > b * 1.2) out.splice(out.length - 1, 0, bExtreme);
    bExtreme = null;
  };
  for (const p of pts) {
    const b = Math.min(max - 1, Math.floor((p.t.getTime() - t0) / bucketMs));
    if (b !== bucket) {
      if (peak) flushExtreme();
      out.push(p); bucket = b; bExtreme = p;
    } else {
      out[out.length - 1] = p;
      if (peak && Math.abs(p.v) > Math.abs(bExtreme.v)) bExtreme = p;
    }
  }
  if (peak) flushExtreme();
  if (out[out.length - 1] !== pts[pts.length - 1]) out.push(pts[pts.length - 1]);
  return out;
}
// Step-carry-forward value of a {t,v} series (time-ascending, as returned by _series()) in
// effect at `ms` — the last point at-or-before `ms`, or 0 before the series starts. Matches
// how HA history actually behaves (a state persists until its next recorded change).
function stepValueAt(pts, ms) {
  if (!pts || !pts.length || ms < pts[0].t.getTime()) return 0;
  let v = pts[0].v;
  for (const p of pts) {
    if (p.t.getTime() > ms) break;
    v = p.v;
  }
  return v;
}
// Subtract one or more step-held series from a base series, sampled at the base series' own
// timestamps. Used to turn a measured whole-home load reading into a "general load" reading
// (whole-home minus deferrable devices) matching what the forecast side already plots —
// mirrors the server-side coordinator._subtract_deferrable_from_load, including the floor at 0
// (a noisy whole-home meter can momentarily read below a deferrable device's own reading).
export function subtractStepSeries(basePts, subtractorArrays) {
  if (!basePts || !basePts.length) return [];
  const subs = (subtractorArrays || []).filter(s => s && s.length);
  if (!subs.length) return basePts;
  return basePts.map(p => {
    const ms = p.t.getTime();
    const sub = subs.reduce((acc, s) => acc + stepValueAt(s, ms), 0);
    return { t: p.t, v: Math.max(0, p.v - sub) };
  });
}
// Split a series' raw {ms,v} points into contiguous runs of matching sign — crossing
// zero starts a new run — with the exact interpolated zero-crossing inserted at each
// boundary (shared by the two adjacent runs), so each run's own fill polygon closes
// precisely at the baseline instead of tapering from its last off-baseline sample.
// Used to give each excursion its OWN gradient scaled to its OWN local peak (see the
// fill pass in multiLineChart): a single gradient sized to the whole series' peak-to-
// trough range makes a modest excursion (e.g. a small solar-only charge hump next to a
// big grid-charge one) sample only the narrow, still-near-full-opacity sliver of that
// gradient closest to zero, so it never visibly tapers — it just reads as a flat wash.
// A series that never crosses zero (the common case: solar, load, per-device loads…)
// still returns exactly one run spanning every point, so this is a no-op for every
// non-negative series.
function signRuns(rp) {
  const runs = [];
  let cur = { pts: [rp[0]] }, pos = rp[0].v >= 0;
  for (let i = 1; i < rp.length; i++) {
    const prev = rp[i - 1], row = rp[i], rowPos = row.v >= 0;
    if (rowPos !== pos) {
      const t = prev.v / (prev.v - row.v);
      const crossPt = { ms: prev.ms + (row.ms - prev.ms) * t, v: 0 };
      cur.pts.push(crossPt);
      runs.push(cur);
      cur = { pts: [crossPt, row] };
      pos = rowPos;
    } else {
      cur.pts.push(row);
    }
  }
  runs.push(cur);
  return runs;
}
// Catmull-Rom → cubic-bezier smoothing. pts = [[x,y],…] → SVG path 'd'.
export function smoothPath(pts) {
  if (!pts || !pts.length) return '';
  if (pts.length < 3) return 'M' + pts.map(p => p[0].toFixed(1) + ',' + p[1].toFixed(1)).join(' L');
  const k = 0.16;
  let d = `M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[i ? i - 1 : 0], p1 = pts[i], p2 = pts[i + 1], p3 = pts[i + 2] || p2;
    let c1x = p1[0] + (p2[0] - p0[0]) * k, c1y = p1[1] + (p2[1] - p0[1]) * k;
    let c2x = p2[0] - (p3[0] - p1[0]) * k, c2y = p2[1] - (p3[1] - p1[1]) * k;
    // Clamp each control point's x to this segment's own [p1,p2] range. The raw
    // Catmull-Rom tangent is sized from the x-distance to the OUTER neighbour (p0 for
    // c1, p3 for c2) — fine when points are evenly spaced, but real HA history isn't:
    // a point sitting right next to a big time gap (e.g. dense overnight EV-charging
    // samples butting up against hours of no updates while driving) gets a tangent
    // scaled by that gap, which can push the control point's x behind p1 (or past p2)
    // entirely. The curve then has to double back on itself to reach p2, drawing a
    // visible backward loop in time even though every {t,v} point is itself correctly
    // ordered — seen on the Wattpilot/Xpeng SOC line, 2026-10-02. x is always monotonic
    // here (points are time-sorted), so clamping to the segment's own bounds removes the
    // loop; it only costs a slightly flatter bulge right at that one point.
    const xLo = Math.min(p1[0], p2[0]), xHi = Math.max(p1[0], p2[0]);
    c1x = Math.min(Math.max(c1x, xLo), xHi);
    c2x = Math.min(Math.max(c2x, xLo), xHi);
    d += ` C${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
  }
  return d;
}
// Step-after interpolation: pts = [[x,y],…] sampled at each slot's start → SVG path 'd'
// that holds each y at its sampled value until the next x, then jumps. Correct shape for
// piecewise-constant series (e.g. per-slot import/export rate) — never overshoots past a
// sampled value, unlike a cubic spline through a step function.
export function stepPath(pts) {
  if (!pts || !pts.length) return '';
  let d = `M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
  for (let i = 1; i < pts.length; i++) {
    const [x0, y0] = pts[i - 1];
    const [x1, y1] = pts[i];
    d += ` L${x1.toFixed(1)},${y0.toFixed(1)} L${x1.toFixed(1)},${y1.toFixed(1)}`;
  }
  return d;
}
// Timestamps for x-axis ticks: every local hour in [t0, t1] whose hour-of-day is a
// multiple of everyH. Walks hour-by-hour reading localized hours, so ticks stay on
// clean local clock times across a DST change.
export function tickTimes(t0, t1, everyH = 3) {
  const out = [];
  const d = new Date(t0);
  d.setMinutes(0, 0, 0);
  while (d.getTime() < t0) d.setTime(d.getTime() + 3600000);
  for (; d.getTime() <= t1; d.setTime(d.getTime() + 3600000)) {
    if (d.getHours() % everyH === 0) out.push(d.getTime());
  }
  return out;
}
// Tick marks + HH:MM labels along the bottom axis, shared by every chart.
export function xAxisTicks(X, t0, t1, axisY, fontSize = 10) {
  let s = '';
  for (const ms of tickTimes(t0, t1)) {
    const x = X(ms);
    s += `<line x1="${x}" y1="${axisY}" x2="${x}" y2="${axisY + 3}" stroke="var(--axis)"/>`;
    s += `<text x="${x}" y="${axisY + 14}" text-anchor="middle" font-size="${fontSize}" fill="var(--muted)">${fmtHour(ms)}</text>`;
  }
  return s;
}
// Vertical fade gradient (color → transparent both ways) for area fills, peaking at
// `zeroFrac` — the value=0 baseline's own position within THIS series' filled shape,
// as a fraction of that shape's bounding box (0=shape's top edge, 1=its bottom edge) —
// rather than always at one fixed edge. That distinction only matters for a SIGNED
// series (e.g. net grid import/export, battery charge/discharge on a symmetric axis):
// its zero line sits somewhere in the MIDDLE of its own filled shape, not at an edge,
// so a fixed-edge fade would put peak color at the series' most extreme excursion
// instead of at zero. Defaults to 1 (peak at the bottom edge) because for every
// non-negative series (solar, load, per-device…) the baseline coincides with the
// shape's own bottom edge by construction — the common case needs no override.
// Three-plus stops rather than a flat two-stop fade: a linear opacity ramp still reads
// as a thin bright sliver with a washed-out tail, since the eye is far more sensitive
// near the peak than the math implies — the mid stops hold a mid-tone longer before
// the final taper on each side of the peak.
export function gradDef(id, color, baseOpacity, zeroFrac = 1) {
  const zf = Math.max(0, Math.min(1, zeroFrac));
  const mid = (baseOpacity * 0.62).toFixed(2);
  const lo = (zf * 0.55).toFixed(3);
  const hi = (zf + 0.45 * (1 - zf)).toFixed(3);
  let stops = `<stop offset="0" style="stop-color:${color};stop-opacity:0.03"/>`;
  if (+lo > 0.01) stops += `<stop offset="${lo}" style="stop-color:${color};stop-opacity:${mid}"/>`;
  stops += `<stop offset="${zf.toFixed(3)}" style="stop-color:${color};stop-opacity:${baseOpacity}"/>`;
  if (+hi < 0.99) stops += `<stop offset="${hi}" style="stop-color:${color};stop-opacity:${mid}"/>`;
  stops += `<stop offset="1" style="stop-color:${color};stop-opacity:0.03"/>`;
  return `<linearGradient id="${id}" x1="0" y1="0" x2="0" y2="1">${stops}</linearGradient>`;
}
export function esc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }

// Same hot-water detection as the Power Flow card's DEFER_ICON_RULES water_heater rule
// (grid-lens-powerflow-card.js) — kept in sync manually since the two cards don't share a
// module family; if you touch one pattern, touch the other.
export const HOT_WATER_RE = /(hot[\s_-]*water|water[\s_-]*heat|\bhws\b|boiler|immersion)/i;

// Colour for the i-th deferrable device in `names` (a sensor's deferrable_names attribute),
// matching the Power Flow card's own per-device colour assignment (_bottomActors): a
// hot-water device gets the dedicated --hotwater colour pulled OUT of the --deferN rotation
// (not counted against it) instead of cycling through it like every other load, so a given
// slot index means the same device — and reads the same colour — on both cards regardless of
// where a hot-water device happens to sit in the configured list. Only checks the device's
// display name (that's all a chart/timeline has); the Power Flow card also matches against
// the power/switch entity ids, so a device named ambiguously but wired to an entity id that
// mentions "hot water" can still show mismatched colours between the two — narrower gap than
// not checking at all.
export function deferColorFor(names, i) {
  if (HOT_WATER_RE.test((names && names[i]) || '')) return 'var(--hotwater)';
  let idx = 0;
  for (let j = 0; j < i; j += 1) {
    if (!HOT_WATER_RE.test((names && names[j]) || '')) idx += 1;
  }
  return `var(--defer${(idx % 4) + 1})`;
}
export function clampPct(v) { v = parseFloat(v); return isNaN(v) ? 0 : Math.max(0, Math.min(100, v)); }
export function fmtPct(v) { v = parseFloat(v); return isNaN(v) ? '–' : v.toFixed(0) + '%'; }
export function fmtC(v) { v = parseFloat(v); return isNaN(v) ? '–' : (v * 100).toFixed(0) + 'c'; }
export function actionLabel(a) { return ({ charge: 'Charge', discharge: 'Discharge', self_use: 'Self-use', idle: 'Idle' }[a]) || (a ? esc(a) : '–'); }
// Sigenergy EMS mode a slot's plan `action` will be executed as, for the control-state timeline.
export const MODE_LABELS = {
  self_use: 'Maximum Self-consumption',
  charge: 'Command Charging (PV first)',
  discharge: 'Command Discharging (battery first)',
  idle: 'Standby',
};
export const MODE_COLORS = { self_use: 'var(--good)', charge: 'var(--charge)', discharge: 'var(--discharge)', idle: 'var(--idle)' };
export function modeLabel(a) { return MODE_LABELS[a] || (a ? esc(a) : '–'); }
export function fmtHour(ms) { const d = new Date(ms); return String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0'); }
// HH:MM plus a day qualifier ("Today"/"Tomorrow"/weekday) whenever ms falls on a
// different calendar day than `today` — the mode-timeline list has no x-axis position
// to carry date info the way the charts do, so a bare "19:00" from a 36h horizon can
// read as earlier than an earlier-listed "21:00" from the day before. Two dates never
// go further apart than the horizon (36h), so "Today"/"Tomorrow" always suffices.
export function fmtDayHour(ms, today) {
  const d = new Date(ms);
  const dayDiff = Math.round((startOfDay(d) - startOfDay(today)) / 86400000);
  const hm = fmtHour(ms);
  if (dayDiff === 0) return hm;
  if (dayDiff === 1) return `Tomorrow ${hm}`;
  return `${d.toLocaleDateString([], { weekday: 'short' })} ${hm}`;
}
export function startOfDay(d) { return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime(); }
export function fmtTime(iso) { try { const d = new Date(iso); return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }); } catch (e) { return ''; } }

// The EMS mode the executor will actually command for a slot. Mirrors
// ScheduleExecutor._resolve_charge: a CHARGE slot runs as Command Charging (PV first)
// when the plan wants a *material* grid top-up (a real share of the slot AND above an
// absolute floor), OR when any above-floor grid contribution falls in a genuinely FREE
// import slot (import_rate ~0) — there's no cost risk in claiming the full ceiling when
// import is free, so that case is force-charged even as a minority share. Otherwise
// (solar charge, or a trivial LP grid nibble) it runs as Maximum Self-consumption,
// which resets the charge-rate cap to hardware max and fills the battery from all
// surplus PV without importing.
//
// Symmetrically mirrors ScheduleExecutor._resolve_discharge: a DISCHARGE slot only
// runs as Command Discharging (battery first) when the plan wants a *material* export
// — a real share of the slot AND above an absolute floor. Otherwise (load-covering
// discharge, or a trivial LP nibble) it runs as self-consumption, which already
// discharges to match load with no rate forced.
//
// `stepMs` is the trajectory's slot duration — callers pass it explicitly (from their
// own _timeScale()/_stepMs()) since this is a pure function, not a class method.
export function execMode(row, stepMs) {
  if (row.action === 'charge') {
    let gw = row.grid_charge_w;
    if (gw == null) {
      const dtH = stepMs / 3600000;
      gw = Math.max(0, ((+row.buy_kwh || 0) - (+row.load_kwh || 0) - (+row.deferrable_kwh || 0))) / dtH * 1000;
    }
    if (gw <= 250) return 'self_use';
    const imp = row.import_rate != null ? +row.import_rate : null;
    if (imp != null && imp <= 1e-6) return 'charge';  // free window — claim the full ceiling
    const pw = +row.power_w || 0;
    return (gw >= 0.5 * pw) ? 'charge' : 'self_use';
  }
  if (row.action === 'discharge') {
    let ew = row.export_w;
    if (ew == null) {
      const dtH = stepMs / 3600000;
      const pw = +row.power_w || 0;
      ew = Math.min(Math.max(0, +row.sell_kwh || 0), pw * dtH / 1000) / dtH * 1000;
    }
    const pw = +row.power_w || 0;
    return (ew > 250 && ew >= 0.5 * pw) ? 'discharge' : 'self_use';
  }
  return row.action;
}

// Human-readable "why" for a row's executed mode — built entirely from numbers
// already in the trajectory. Kept in sync with the branches execMode() actually
// took so the explanation never contradicts the mode shown next to it.
export function reasonFor(row, mode) {
  const imp = row.import_rate != null ? +row.import_rate : null;
  const exp = row.export_rate != null ? +row.export_rate : null;
  const free = imp != null && imp <= 1e-6;
  const soc = clampPct(row.soc_percent);
  if (row.action === 'charge') {
    if (mode === 'charge') {
      return free
        ? `Free import window (${fmtC(imp)}/kWh) — topping up beyond solar to bank cheap energy for later.`
        : `Grid-charging at ${fmtC(imp)}/kWh — the plan judges it worth buying now rather than later.`;
    }
    const gw = row.grid_charge_w || 0;
    return gw > 1
      ? `Charging mostly from solar — the grid share is too small to force a command, so it runs on self-consumption.`
      : `Charging from solar surplus only — no grid import needed.`;
  }
  if (row.action === 'discharge') {
    if (mode === 'discharge') {
      return `Discharging to sell at ${fmtC(exp)}/kWh — a real export opportunity worth forcing.`;
    }
    return `Discharging to cover house load only — no export value here, so no rate is forced.`;
  }
  if (soc >= 99) {
    return `Battery full — holding charge, no free capacity or arbitrage value right now.`;
  }
  return `Self-consumption — solar/battery cover load directly, no material charge or discharge planned.`;
}

// Clip a time-ordered [{ms,v},…] array to [lo,hi], holding the nearest value just
// outside each edge flat exactly AT that edge instead of dropping it. Plain
// `.filter(p => p.ms >= lo && p.ms <= hi)` is correct when the series is dense relative
// to the window, but the dispatch trajectory only has one point per 30-min slot — the
// zoom slider's tightest stops (±15m/±30m) give a window as narrow as one slot, which
// can contain zero (sometimes one) slot boundaries, so the plain filter leaves <2 points
// and the series silently draws nothing at all (found 2026-10-12, zoomed-in forecast
// line vanishing). Holding rather than interpolating is deliberate: the trajectory is
// itself a step function over 30-min slots (a planned per-slot average, no genuine
// sub-slot value exists to interpolate toward), so this is the same semantics stepPath()
// already uses for an actual step series, just applied at the view's own edges too.
// Assumes `pts` is ascending by `ms` (every caller already builds its series that way).
export function clipToWindow(pts, lo, hi) {
  const interior = pts.filter((p) => p.ms >= lo && p.ms <= hi);
  const before = pts.filter((p) => p.ms < lo).pop();
  const after = pts.find((p) => p.ms > hi);
  const out = [];
  if (before && (!interior.length || interior[0].ms > lo)) out.push({ ms: lo, v: before.v });
  out.push(...interior);
  if (after && (!interior.length || interior[interior.length - 1].ms < hi)) out.push({ ms: hi, v: after.v });
  return out;
}

// Multi-series line/area chart (forecast + optional "measured" overlays), used by the
// power/price/cash chart cards. Pure function: gradient ids are derived from series
// index (not a mutable counter), since each card only ever calls this once per render.
// Each forecast series reads `row[s.key]` unless it supplies `s.calc(row)` instead (e.g.
// combining two trajectory fields into one signed net value). opts.symmetric forces the
// y-domain to [-m, m] (m = max abs of the natural range) so 0 sits at the vertical centre
// instead of wherever the data's own min/max happen to land — for a chart mixing
// positive-only series with a signed one (e.g. net grid import/export).
export function multiLineChart(traj, timeScale, series, opts = {}) {
  if (!traj || !traj.length) return '';
  // A right-hand axis needs room for its tick labels; GMR alone is only enough for a
  // line to reach the edge. Widened here rather than at the constant so every other
  // chart keeps its existing plot width exactly.
  const rax = opts.rightAxis || null;
  // opts.mr forces an exact right margin regardless of whether this chart actually draws
  // a right axis — used to align a chart that has no right-axis series of its own (e.g.
  // the price chart) with one that does (the power chart's SOC axis), so the two plot the
  // SAME time range into the SAME pixel columns instead of the right-axis chart's extra
  // reserved margin silently shrinking its plot width relative to the other's. See
  // GridLensChartCardBase.hasRightAxis's own comment for the matching crosshair-side fix.
  const mr = opts.mr != null ? opts.mr : (rax ? RIGHT_AXIS_MR : GMR);
  const g = { w: GW, h: opts.height || 160, ml: GML, mr, mt: 10, mb: 22 };
  const { t0, t1 } = timeScale;
  const X = (ms) => g.ml + (ms - t0) / (t1 - t0) * (g.w - g.ml - g.mr);
  const nowMs = Date.now();
  // Only plot slots inside the current view window — with Today selected, t0/t1 span
  // just 24h while the trajectory itself can run 72h+, so unfiltered points map past
  // the right edge and (since the SVG doesn't clip) visibly overflow the card.
  const mapPoints = (s) => {
    if (s.points) {
      // `pointsForecast` series carry planned (future) values, so they run to the view's
      // right edge like a `key` series — the default clip at `now` is for measured
      // overlays whose last point is the real data boundary.
      const upper = s.pointsForecast ? t1 : nowMs + 60000;
      const pts = (s.points || []).map(p => ({ ms: p.t.getTime(), v: p.v }));
      return clipToWindow(pts, t0, upper);
    }
    const rows = traj.map(row => ({ ms: new Date(row.start).getTime(), v: (s.calc ? s.calc(row) : (+row[s.key] || 0)) * (s.scale || 1) }));
    return clipToWindow(rows, t0, t1);
  };
  const raw = series.map(mapPoints);
  let yMax = opts.yMax != null ? opts.yMax : 0, yMin = opts.yMin != null ? opts.yMin : 0;
  // opts.scaleSeries lets a caller compute the y-extent from a DIFFERENT (usually larger)
  // series set than the one actually being drawn — e.g. grid-lens-power-chart-card isolating
  // one legend group to a single series still wants the axis to reflect the whole day's
  // range, not just that group's, so the scale doesn't jump around when isolating/restoring.
  const extentSeries = opts.scaleSeries || series;
  const extentRaw = opts.scaleSeries ? extentSeries.map(mapPoints) : raw;
  // Right-axis series are excluded from the left axis' extent. Including them would let
  // a 0-100 percentage stretch a kW axis to +100 and flatten every real flow to a line.
  extentRaw.forEach((pts, i) => {
    if (extentSeries[i] && extentSeries[i].axis === 'right') return;
    for (const p of pts) { if (p.v > yMax) yMax = p.v; if (p.v < yMin) yMin = p.v; }
  });
  // opts.yPad adds headroom as a fraction of the data range, so a series peaking at the
  // day's maximum isn't drawn along the very top edge of the plot — where it merges with
  // the frame and its peak can't be told from a clipped one. Matters more on the price
  // chart than elsewhere, because the cost/credit bars hang from that same top edge.
  // Applied before `symmetric` so a symmetric axis stays symmetric, and only to a side
  // the caller didn't pin: an explicit yMin/yMax is a deliberate scale, not a hint.
  if (opts.yPad) {
    const pad = (yMax - yMin) * opts.yPad;
    if (opts.yMax == null) yMax += pad;
    // The floor is padded only when the data actually goes negative (a negative feed-in
    // rate, say). Otherwise zero IS the natural bottom of the axis, and lifting the
    // baseline off it would draw "free" as visibly above the axis' own zero line.
    if (opts.yMin == null && yMin < 0) yMin -= pad;
  }
  if (opts.symmetric) { const m = Math.max(Math.abs(yMin), Math.abs(yMax)); yMin = -m; yMax = m; }
  if (yMax === yMin) yMax = yMin + 1;
  const Y = (v) => g.mt + (1 - (v - yMin) / (yMax - yMin)) * (g.h - g.mt - g.mb);
  const fmt = opts.fmt || ((v) => v.toFixed(1));
  // Series tagged axis:'right' are scaled by RY instead of Y. The two axes are wholly
  // independent — that is the point of a secondary axis, and also its hazard: a value
  // read off the right axis has no relationship to the left one at the same height. The
  // caller is responsible for making the right-hand series look like it belongs to the
  // right axis (see the SOC series in grid-lens-power-chart-card).
  const RY = rax
    ? (v) => g.mt + (1 - (v - rax.min) / (rax.max - rax.min)) * (g.h - g.mt - g.mb)
    : null;
  let grid = '';
  for (let k = 0; k <= 4; k++) {
    const v = yMin + (yMax - yMin) * k / 4, y = Y(v);
    grid += `<line x1="${g.ml}" y1="${y}" x2="${g.w - g.mr}" y2="${y}" stroke="var(--grid)"/>`;
    grid += `<text x="${g.ml - 5}" y="${y + 3}" text-anchor="end" font-size="9" fill="var(--muted)">${fmt(v)}</text>`;
  }
  // Geometry for every series, hoisted above the bands block below: a pattern:'diagonal'
  // band needs to clip itself to a specific series' own actual-area shape (see there for
  // why), so that shape has to exist before bands are drawn. Was previously computed
  // much later (right before the area-fill/line-stroke passes) — moved up, not
  // duplicated; nothing below here needs it before this new use.
  const base = Y(Math.max(yMin, 0));
  const geo = [];
  series.forEach((s, si) => {
    const rp = raw[si];
    if (!rp.length) return;
    const proj = (s.axis === 'right' && RY) ? RY : Y;
    const pts = rp.map(p => [X(p.ms), proj(p.v)]);
    let d, rightX = pts[pts.length - 1][0];
    if (s.step) {
      d = stepPath(pts);
      // Hold the last value flat out to the chart's right edge — sensible for a forecast
      // (nothing better to show past the last planned slot) but wrong for an `actual`
      // (measured) series: its last point is simply "now", the real data boundary, and
      // extending it would draw a real sensor reading as if it continued forever into the
      // future instead of stopping where the measurement actually stops.
      if (!s.actual) {
        const endX = X(t1);
        if (endX > rightX) {
          d += ` L${endX.toFixed(1)},${pts[pts.length - 1][1].toFixed(1)}`;
          rightX = endX;
        }
      }
    } else {
      d = smoothPath(pts);
    }
    geo.push({ s, si, d, pts, rightX, mag: rp.reduce((a, p) => a + Math.abs(p.v), 0) });
  });

  // Optional shaded time bands drawn UNDER everything (grid lines included), from
  // opts.bands = [{ t0, t1, color, opacity?, pattern?, group? }] in epoch-ms. Used to
  // mark stretches the plan itself flags as special — "free energy the plan expects to
  // waste" (see grid-lens-power-chart-card) — or, with pattern:'diagonal', a stretch
  // measured data attributes to something other than the plan (currently: a deferrable
  // device's Greedy-Consumption-driven consumption, same file). Clipped to the visible
  // window and skipped when they'd collapse to nothing, so a caller can hand over the
  // whole trajectory's worth of bands regardless of which view range is selected.
  // Pattern defs are keyed by colour+opacity, not by band index — a continuously
  // greedy device can report a state change every ~60s, and without this a multi-hour
  // stretch would emit one redundant (but visually identical) <pattern> per rect
  // instead of every rect for that device sharing a single def.
  let bands = '', bandDefs = '', bandPatternIds = {};
  (opts.bands || []).forEach((b, bi) => {
    const bs = Math.max(b.t0, t0), be = Math.min(b.t1, t1);
    if (!(be > bs)) return;
    const x0 = X(bs), x1 = X(be);
    if (x1 - x0 < 0.5) return;
    const op = b.opacity != null ? b.opacity : 0.16;
    const rectAttrs = `x="${x0.toFixed(1)}" y="${g.mt}" width="${(x1 - x0).toFixed(1)}"`
      + ` height="${(g.h - g.mb - g.mt).toFixed(1)}"`;
    if (b.pattern === 'diagonal') {
      // Hatch rather than a flat wash — reserved for a signal that isn't the plan's own
      // (a device's Greedy-Consumption-driven stretch), so it must never read like one
      // of the flat-wash bands above even when it happens to share a device's colour.
      // Clipped to that device's own ACTUAL (measured) area shape — a plain full-height
      // rect would visually hatch every OTHER series drawn behind it too (Solar, Load…),
      // which is wrong: only that device's own consumption was greedy-driven.
      const g2 = geo.find((x) => x.s.group === b.group && x.s.actual);
      if (!g2) return;  // nothing measured for this device at this time — nothing to hatch
      const patKey = `${b.color}|${op}`;
      let pid = bandPatternIds[patKey];
      if (!pid) {
        pid = `bandhatch${Object.keys(bandPatternIds).length}`;
        bandPatternIds[patKey] = pid;
        bandDefs += `<pattern id="${pid}" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">`
          + `<rect width="8" height="8" fill="${b.color}" opacity="${(op * 0.4).toFixed(2)}"/>`
          + `<line x1="0" y1="0" x2="0" y2="8" stroke="${b.color}" stroke-width="4" opacity="${op}"/>`
          + `</pattern>`;
      }
      const clipId = `bandclip${bi}`;
      bandDefs += `<clipPath id="${clipId}"><path d="${g2.d} L${g2.rightX.toFixed(1)},${base.toFixed(1)} L${g2.pts[0][0].toFixed(1)},${base.toFixed(1)} Z"/></clipPath>`;
      bands += `<rect ${rectAttrs} fill="url(#${pid})" clip-path="url(#${clipId})"/>`;
      return;
    }
    bands += `<rect ${rectAttrs} fill="${b.color}" opacity="${op}"/>`;
  });

  // Optional per-slot bar overlay drawn UNDER the grid and every line, from
  // opts.bars = { rows, up: {key, color}, down: {key, color}, frac?, ticks?, step? }.
  //
  // `up` bars grow from the plot's bottom edge, `down` bars hang from its top edge —
  // one slot-wide rect each, so a slot that both bought and sold (quite normal across
  // 30 minutes) shows both without either hiding the other. This is a magnitude
  // overlay, not a third line: it deliberately does NOT use the left axis (that one is
  // $/kWh — a rate) and it has no business stretching it, nor using `rightAxis`, whose
  // whole job is scaling one *line* against a second labelled scale.
  //
  // Both directions share ONE magnitude scale, because the question a reader actually
  // asks of this overlay is "did the sell side cover the buy side" — which a pair of
  // independently-normalised scales silently answers wrong, making a 4c credit bar and
  // a $4 cost bar the same height. `frac` caps how much of the plot height either
  // direction may claim (default 0.42), leaving the middle band clear for the rate
  // lines that are still the chart's primary subject. Raised from 0.34: a day's typical
  // half-hour is a small fraction of its peak half-hour, so capping tightly against that
  // peak left the ordinary slots as stubs — the cap only has to keep the *peak* bar off
  // the rate lines, and `opts.yPad` now keeps those lines clear of both edges anyway.
  //
  // A row's own `actual` flag (not its position relative to "now") picks the opacity:
  // measured money is drawn solid, planned money faintly. The current slot is part
  // elapsed and part forecast, and only the publisher knows which side a row came from.
  let barSvg = '', barTicks = '', barPeak = 0;
  const barCfg = opts.bars;
  if (barCfg && (barCfg.up || barCfg.down)) {
    const rows = barCfg.rows || traj;
    const frac = barCfg.frac != null ? barCfg.frac : 0.42;
    const plotH = g.h - g.mt - g.mb;
    const bottom = g.h - g.mb;
    const step = barCfg.step || timeScale.step || 1800000;
    const val = (row, cfg) => (cfg ? Math.abs(+row[cfg.key] || 0) : 0);
    // Scale off the VISIBLE rows only, so zooming into a quiet evening doesn't leave
    // every bar a 1px stub measured against the day's solar-export peak.
    const vis = (rows || []).map((row) => {
      const ms = new Date(row.start).getTime();
      return { row, ms, visible: ms + step > t0 && ms < t1 };
    }).filter((r) => r.visible && !isNaN(r.ms));
    for (const { row } of vis) {
      barPeak = Math.max(barPeak, val(row, barCfg.up), val(row, barCfg.down));
    }
    if (barPeak > 0) {
      const barH = (v) => (v / barPeak) * plotH * frac;
      for (const { row, ms } of vis) {
        const x0 = Math.max(X(ms), g.ml), x1 = Math.min(X(ms + step), g.w - g.mr);
        const w = x1 - x0;
        if (!(w > 0.3)) continue;
        // Hairline gap between neighbours so a run of similar slots still reads as
        // discrete half-hours rather than one solid block, but never so wide that a
        // zoomed-out bar disappears into its own gap.
        const gap = Math.min(0.8, w * 0.12);
        const op = row.actual ? 0.55 : 0.2;
        const rect = (cfg, fromTop) => {
          const h = barH(val(row, cfg));
          if (!(h > 0.3)) return '';
          return `<rect x="${(x0 + gap / 2).toFixed(1)}" y="${(fromTop ? g.mt : bottom - h).toFixed(1)}"`
            + ` width="${(w - gap).toFixed(1)}" height="${h.toFixed(1)}" fill="${cfg.color}" opacity="${op}"/>`;
        };
        barSvg += rect(barCfg.up, false) + rect(barCfg.down, true);
      }
      // Tick MARKS only — no values. The overlay's job is comparison between slots and
      // between the two directions, and a reader gets that from bar heights against
      // evenly-spaced marks; printing dollar figures up the edge would both clutter the
      // chart and invite reading the rate lines off the same numbers. Each direction's
      // marks take that direction's colour so which scale runs from which edge is never
      // ambiguous, and the exact figures live in the crosshair tooltip.
      const nTicks = barCfg.ticks != null ? barCfg.ticks : 3;
      const axX = g.w - g.mr;
      for (let k = 1; k <= nTicks; k++) {
        const h = plotH * frac * (k / nTicks);
        const len = k === nTicks ? 5 : 3;
        if (barCfg.up) {
          barTicks += `<line x1="${axX}" y1="${(bottom - h).toFixed(1)}" x2="${axX + len}" y2="${(bottom - h).toFixed(1)}"`
            + ` stroke="${barCfg.up.color}" stroke-width="1" opacity="0.8"/>`;
        }
        if (barCfg.down) {
          barTicks += `<line x1="${axX}" y1="${(g.mt + h).toFixed(1)}" x2="${axX + len}" y2="${(g.mt + h).toFixed(1)}"`
            + ` stroke="${barCfg.down.color}" stroke-width="1" opacity="0.8"/>`;
        }
      }
      barTicks += `<line x1="${axX}" y1="${g.mt}" x2="${axX}" y2="${bottom}" stroke="var(--axis)" stroke-width="1" opacity="0.5"/>`;
    }
  }

  // Right-axis ticks are drawn in the axis' own colour, and its series is drawn in that
  // same colour, because the one real hazard of a secondary axis is a reader taking a
  // value off the wrong scale. Colour is what ties a curve to the axis it belongs to;
  // no gridlines are emitted for it, so the horizontal rules keep meaning the LEFT axis
  // only. A caption sits above the top tick to name the unit outright.
  let rgrid = '';
  if (rax) {
    const rc = rax.color || 'var(--ink2)';
    const rfmt = rax.fmt || ((v) => String(v));
    for (const v of (rax.ticks || [rax.min, (rax.min + rax.max) / 2, rax.max])) {
      const y = RY(v);
      rgrid += `<text x="${g.w - g.mr + 6}" y="${y + 3}" text-anchor="start" font-size="9" fill="${rc}">${rfmt(v)}</text>`;
      rgrid += `<line x1="${g.w - g.mr}" y1="${y}" x2="${g.w - g.mr + 3}" y2="${y}" stroke="${rc}" stroke-width="1"/>`;
    }
    rgrid += `<line x1="${g.w - g.mr}" y1="${g.mt}" x2="${g.w - g.mr}" y2="${g.h - g.mb}" stroke="${rc}" stroke-width="1" opacity="0.5"/>`;
    if (rax.label) {
      rgrid += `<text x="${g.w - g.mr + 4}" y="${g.mt - 2}" text-anchor="start" font-size="9" fill="${rc}">${rax.label}</text>`;
    }
  }
  const xt = xAxisTicks(X, t0, t1, g.h - g.mb, 9);
  const nowX = X(Math.min(Date.now(), t1));
  const now = `<line x1="${nowX}" y1="${g.mt}" x2="${nowX}" y2="${g.h - g.mb}" stroke="var(--now-line)" stroke-width="1.5" stroke-dasharray="3 3" opacity="0.65"/>`;
  const zero = (yMin < 0) ? `<line x1="${g.ml}" y1="${Y(0)}" x2="${g.w - g.mr}" y2="${Y(0)}" stroke="var(--axis)"/>` : '';
  let defs = '', paths = '';
  // A forecast/planned area fill only washes the future (right of "now") — but only on
  // a chart that also draws a measured `actual` series: there, the past portion of the
  // forecast fill was stacking a second same-colour wash on top of the actual series'
  // own fill (which already only spans its own t0→now data), reading as one solid
  // continuous block even where nothing measured ran. A chart with no actual series at
  // all (e.g. the cash chart's cumulative-cost line) has nothing to show in its place,
  // so it keeps shading the full range as before. The forecast *line* itself still
  // draws full-width (unclipped) so a planned-vs-actual comparison is still possible —
  // only the fill is ever cut off.
  const hasActual = series.some((s) => s.actual);
  const futureClipId = 'futureclip';
  if (hasActual) {
    defs += `<clipPath id="${futureClipId}"><rect x="${nowX.toFixed(1)}" y="0" width="${Math.max(0, g.w - nowX).toFixed(1)}" height="${g.h}"/></clipPath>`;
  }
  // Fill/stroke render (geo itself was computed above, before the bands block).
  // Pass 1 (gradient fills) goes back-to-front ordered LARGEST-Σ|v| first, so a big
  // series' wash sits behind the smaller ones and every blend stays visible instead of
  // the last-drawn fill burying the rest. Pass 2 emits all line strokes in caller order,
  // above every fill (a line must never be hidden under another series' wash).
  // `base` is the LEFT axis' zero, so a right-axis series' fill would run to a baseline
  // that means nothing on its own scale. Right-axis series are line-only by construction.
  for (const g2 of geo.filter((x) => x.s.area && x.s.axis !== 'right').sort((a, b) => b.mag - a.mag)) {
    const s = g2.s;
    const rp = raw[g2.si];
    const clip = (hasActual && !s.actual) ? ` clip-path="url(#${futureClipId})"` : '';
    // ONE gradient per series (not per run), scaled to THAT SERIES' OWN overall peak
    // magnitude — not each run's own local extent, and not the shared chart axis. A
    // per-run scale (the previous approach) made every excursion fade fully to near-0
    // at its own top regardless of size, which fixed small-vs-big-excursion flatness
    // WITHIN a series but gave no cross-series consistency: comparing two DIFFERENT
    // series, a small ripple and a big spike both bottomed out identically, so how
    // "washed out" a series looked said nothing about its actual magnitude. Anchoring
    // to the series' own peak instead means: a small excursion within an otherwise
    // large-swinging series legitimately looks less washed-out than that series' true
    // peak (it's not there yet), while a DIFFERENT series with a much smaller overall
    // peak (e.g. a 1.8kW device next to a 14kW battery) still fully washes out AT ITS
    // OWN ceiling instead of needing to reach some unrelated shared-axis maximum it
    // may never come close to. userSpaceOnUse (not objectBoundingBox) because the
    // reference points (this series' own ±peak) generally sit OUTSIDE any single
    // run's own rendered bounding box.
    const peakV = rp.reduce((m, p) => Math.max(m, Math.abs(p.v)), 0);
    const peakOp = s.opacity != null ? s.opacity : (s.actual ? 0.95 : 1);
    const mid = (peakOp * 0.62).toFixed(2);
    const gid = `g${g2.si}`;
    // Y is linear in value, and the two ends are ±peakV (symmetric about 0), so v=0
    // always lands at exactly the midpoint (0.5) — no fractional bookkeeping needed.
    defs += `<linearGradient id="${gid}" gradientUnits="userSpaceOnUse" x1="0" y1="${Y(peakV).toFixed(1)}" x2="0" y2="${Y(-peakV).toFixed(1)}">`
      + `<stop offset="0" style="stop-color:${s.color};stop-opacity:0.03"/>`
      + `<stop offset="0.3" style="stop-color:${s.color};stop-opacity:${mid}"/>`
      + `<stop offset="0.5" style="stop-color:${s.color};stop-opacity:${peakOp}"/>`
      + `<stop offset="0.7" style="stop-color:${s.color};stop-opacity:${mid}"/>`
      + `<stop offset="1" style="stop-color:${s.color};stop-opacity:0.03"/></linearGradient>`;
    // Still split into same-sign runs for the fill GEOMETRY (each run closes its own
    // polygon precisely at the zero-crossing — see signRuns) — only the gradient
    // itself is now shared across every run of this series, not rebuilt per run.
    signRuns(rp).forEach((run, ri, runs) => {
      const pxPts = run.pts.map((p) => [X(p.ms), Y(p.v)]);
      let rd, rightX = pxPts[pxPts.length - 1][0];
      const leftX = pxPts[0][0];
      if (s.step) {
        rd = stepPath(pxPts);
        // Same right-edge hold as the main line geometry above, but only the LAST
        // run's tail actually reaches the chart's right edge.
        if (ri === runs.length - 1 && !s.actual) {
          const endX = X(t1);
          if (endX > rightX) { rd += ` L${endX.toFixed(1)},${pxPts[pxPts.length - 1][1].toFixed(1)}`; rightX = endX; }
        }
      } else {
        rd = smoothPath(pxPts);
      }
      paths += `<path d="${rd} L${rightX.toFixed(1)},${base.toFixed(1)} L${leftX.toFixed(1)},${base.toFixed(1)} Z" fill="url(#${gid})"${clip}/>`;
    });
  }
  // Left-axis lines first, then right-axis ones on top: a secondary-axis series is
  // usually context for everything else, so it must never end up buried under a wash.
  const byAxis = [...geo.filter((x) => x.s.axis !== 'right'), ...geo.filter((x) => x.s.axis === 'right')];
  // opts.clipForecastPastLine: also cut the forecast LINE (not just its fill) at "now" for
  // EVERY planned (non-`actual`) series, both axes — left-axis flows and the right-axis
  // planned-SOC / per-device-SOC curves alike — so nothing predicted is drawn left of the
  // divider. The stretch before "now" already happened; its measured overlays cover what
  // they cover and a planned series with no measured counterpart just starts at "now".
  // Off by default (every other card keeps the full-width forecast line for plan-vs-actual
  // comparison); the power chart opts in unless show_forecast_history is set. Require real
  // measured points, not just the presence of an `actual` series — if the history fetch
  // failed, keep drawing the forecast across the past rather than leaving it blank.
  const clipPastLine = opts.clipForecastPastLine && hasActual
    && series.some((s) => s.actual && s.points && s.points.length);
  // Soft glow behind every stroke: a blurred copy of the same path, same color, merged
  // under the crisp original — reads as a subtle neon halo rather than a flat CAD-style
  // outline, and needs no per-series color param since it just blurs whatever the line
  // already is. One filter def shared by every line in this chart (not one per series).
  if (byAxis.length) {
    // stdDeviation kept small and the blurred copy dimmed below full strength: at 1.4/
    // full-opacity the halo was wide and bright enough to wash out the crisp stroke on
    // top of it, reading as "fuzzy" rather than a subtle glow.
    defs += `<filter id="lineglow" x="-40%" y="-40%" width="180%" height="180%">`
      + `<feGaussianBlur in="SourceGraphic" stdDeviation="0.6" result="blur"/>`
      + `<feComponentTransfer in="blur" result="dimblur"><feFuncA type="linear" slope="0.55"/></feComponentTransfer>`
      + `<feMerge><feMergeNode in="dimblur"/><feMergeNode in="SourceGraphic"/></feMerge></filter>`;
  }
  for (const { s, d } of byAxis) {
    const w = s.width || (s.actual ? 2 : 3);
    const op = s.opacity != null ? s.opacity : (s.actual ? 0.95 : 1);
    const clip = (clipPastLine && !s.actual) ? ` clip-path="url(#${futureClipId})"` : '';
    paths += `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="${w}" opacity="${op}" stroke-linejoin="round" stroke-linecap="round" filter="url(#lineglow)"${clip} ${s.dash ? 'stroke-dasharray="5 4"' : ''}/>`;
  }
  // preserveAspectRatio="none": a line/area chart has no inherent aspect ratio to
  // protect (x is time, y is an independent unit) — stretching to exactly fill
  // whatever box CSS gives it is correct here. Without this, a caller that pins an
  // explicit CSS height (e.g. grid-lens-power-chart-card's max_height) whose aspect
  // ratio doesn't match the viewBox gets letterboxed: the default "xMidYMid meet"
  // scales uniformly and pads the mismatch as empty space above/below the plot.
  // Bars sit above the time bands but below the gridlines, so the horizontal rules stay
  // readable across them and the rate lines they exist to contextualise are never
  // occluded. Their tick marks go after the grid, outside the plot, with the axes.
  return `<svg viewBox="0 0 ${g.w} ${g.h}" preserveAspectRatio="none" class="chart-svg" role="img"><defs>${bandDefs}${defs}</defs>${bands}${barSvg}${grid}${zero}${barTicks}${rgrid}${xt}${now}${paths}`
    + `<line class="xhair" x1="0" x2="0" y1="${g.mt}" y2="${g.h - g.mb}" stroke="var(--ink2)" stroke-width="1" opacity="0"/></svg>`;
}

// ----------------------------------------------------- Daily Target helpers
//
// Shared by grid-lens-advisory-card.js (the compact header on the Power Flow
// page — "the 1st page" — carries the master slider + solar forecast +
// per-device expander since 2026-09-22) and grid-lens-daily-target-card.js
// (the original standalone card — still installed and registered, just no
// longer seeded onto the default Settings view now that its primary UI lives
// in the advisory header). Centralised here, not duplicated per-card, after
// this exact "two cards' entity resolvers/logic quietly drift apart" mistake
// already happened once in this codebase (see HOT_WATER_RE/deferColorFor
// above, and FEATURES.md's Daily Target §9b for the full history).
//
// See FEATURES.md §9b for what Daily Target is / why it's named that; see the
// weatherFor() comment below for why the icons are a placeholder, not real
// weather data.

// Canonical device list — every configured deferrable load (published by
// sensor.py's _build_deferrable_loads as one sensor's `deferrable_loads`
// attribute array).
export function resolveDeferrableLoads(hass) {
  if (!hass) return [];
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('sensor.')) continue;
    const a = hass.states[eid].attributes;
    if (a && Array.isArray(a.deferrable_loads)) return a.deferrable_loads;
  }
  return [];
}

export function resolveDailyTargetMasterEid(hass) {
  if (!hass) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('number.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.daily_target_scope === 'master') return eid;
  }
  return null;
}

export function resolveDailyTargetEidFor(hass, energyEntity) {
  if (!hass || !energyEntity) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('number.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.daily_target_scope === 'device' && a.deferrable_sensor_id === energyEntity) return eid;
  }
  return null;
}

// Today Boost, if active for this device — plain `deferrable_sensor_id` alone is
// ambiguous (Today Boost and the ad-hoc charge-target percent below already share
// it with no other marker — pre-existing, not fixed here), so this also requires
// NEITHER of the other two roles' own marker attributes to be present.
export function resolveBoostEidFor(hass, energyEntity) {
  if (!hass || !energyEntity) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('number.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.deferrable_sensor_id === energyEntity
        && !('daily_target_scope' in a) && !('charge_target_role' in a)) return eid;
  }
  return null;
}

// Long-term minimum SOC (soc_min.py) for an SOC-tracked device: role 'percent' is the
// minimum itself, 'value' its $/kWh price cap. Joined on its own soc_min_sensor_id so
// resolveBoostEidFor (deferrable_sensor_id) can never mistake it for a boost.
export function resolveMinSocEidFor(hass, energyEntity, role = 'percent') {
  if (!hass || !energyEntity) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('number.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.soc_min_sensor_id === energyEntity && a.soc_min_role === role) return eid;
  }
  return null;
}

// The active minimum SOC % for a row, or 0 when unset/off.
export function minSocPercent(hass, r) {
  const st = r && r.minSocEid && hass.states[r.minSocEid];
  const v = st ? parseFloat(st.state) : NaN;
  return Number.isFinite(v) && v > 0 ? v : 0;
}

export function resolveChargeTargetPercentEidFor(hass, energyEntity) {
  if (!hass || !energyEntity) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('number.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.charge_target_role === 'percent' && a.deferrable_sensor_id === energyEntity) return eid;
  }
  return null;
}

// `configOverride` = a card's own `solar_forecast_entity` config, if set — always wins.
// Otherwise scans for a Solcast-shaped sensor (detailedHourly/detailedForecast array of
// {period_start, pv_estimate}), preferring one whose id contains "tomorrow" — the array
// SHAPE alone can't distinguish Solcast's today/tomorrow sensors (both carry the same
// schema), so this is a best-effort heuristic, not full auto-discovery. A non-Solcast
// install should set `solar_forecast_entity` explicitly.
export function resolveSolarForecastEid(hass, configOverride) {
  if (configOverride) return configOverride;
  if (!hass) return null;
  let fallback = null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('sensor.')) continue;
    const a = hass.states[eid].attributes || {};
    const arr = a.detailedHourly || a.detailedForecast;
    if (!Array.isArray(arr) || !arr.length || !('pv_estimate' in arr[0])) continue;
    if (eid.includes('tomorrow')) return eid;
    if (!fallback) fallback = eid;
  }
  return fallback;
}

export function solarArrayFor(hass, eid) {
  const st = eid && hass && hass.states[eid];
  if (!st) return null;
  const arr = st.attributes.detailedHourly || st.attributes.detailedForecast;
  return Array.isArray(arr) && arr.length ? arr : null;
}

// Solcast (and providers shaped like it) split its forecast across one sensor PER DAY
// (forecast_today, _tomorrow, _day_3..7 — each entity's detailedHourly/detailedForecast
// covers ONLY that one calendar day, confirmed live: forecast_today's slots are all
// today's date, forecast_tomorrow's are all tomorrow's). solarSummary's day-offset
// slicing (below) needs a single array spanning multiple days — reading off just one
// resolved entity silently produces 0 for every day that entity doesn't cover (e.g.
// resolveSolarForecastEid's "prefer tomorrow" tie-break meant `todayKwh` was ALWAYS 0,
// found live 2026-09-23 the day after Daily Target shipped this). `configOverride` (a
// card's explicit solar_forecast_entity option) is honoured as the sole source
// unchanged — assumed to already be a genuinely multi-day array, not one of Solcast's
// per-day splits. With no override, scan every currently-loaded Solcast-shaped sensor
// and merge their slots into one time-ordered array.
export function combinedSolarArray(hass, configOverride) {
  if (configOverride) return solarArrayFor(hass, configOverride) || [];
  if (!hass) return [];
  const byStart = new Map();
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('sensor.')) continue;
    const a = hass.states[eid].attributes || {};
    const arr = a.detailedHourly || a.detailedForecast;
    if (!Array.isArray(arr) || !arr.length || !('pv_estimate' in arr[0])) continue;
    for (const row of arr) {
      if (row && row.period_start) byStart.set(row.period_start, row);
    }
  }
  return [...byStart.values()].sort((a, b) => new Date(a.period_start) - new Date(b.period_start));
}

// Shade correction (see shade_correction.py's module docstring): a per-hour-of-day
// derate for a fixed obstruction (trees, a roofline) the forecast provider has no way to
// model, learned server-side from comparing the forecast against actual production.
// Shape-based auto-discovery, same pattern as resolveSolarForecastEid above — any sensor
// carrying a 24-length `hourly_factors` attribute qualifies, not just this install's one
// current source. Returns null (never guesses) when nothing matches, which
// applyShadeCorrection treats as "nothing to apply" rather than an error.
export function resolveShadeCorrectionEid(hass, configOverride) {
  if (configOverride) return configOverride;
  if (!hass) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('sensor.')) continue;
    const factors = (hass.states[eid].attributes || {}).hourly_factors;
    if (Array.isArray(factors) && factors.length === 24) return eid;
  }
  return null;
}

// The forecast provider's own "power right now" entity — the same class of sensor the
// shade correction feature already compares against actual production hour-by-hour (see
// shade_correction.py's module docstring) — but here for a different purpose: "how
// closely did the forecast track reality, historically?" needs the forecast HA actually
// saw at each PAST moment, which only this entity's own recorder history captures. A
// chart's `trajectory` (the dispatch plan) only ever carries slots from "now" forward
// (see grid-lens-power-chart-card.js's _timeScale()/_energySeries()), so it has nothing
// to draw for the past no matter how its line is clipped.
//
// `configOverride` (a card's own solar_forecast_power_entity option) always wins.
// Otherwise prefers the shade-corrected sensor (resolveShadeCorrectionEid) when shade
// correction is enabled — that IS the "adjusted forecast" a user means by "how close did
// the forecast get" on an install with known shading, and its history already has the
// correction baked in. Falls back to shape-based discovery of the raw provider's own
// power-now entity (device_class power, state_class measurement, a Solcast-shaped
// estimate10/estimate90 pair — mirrors Python's entity_lookup.resolve_forecast_power_sensor),
// then the documented Solcast default (const.py's DEFAULT_SOLCAST_POWER_NOW_ENTITY).
export function resolveForecastPowerSensor(hass, configOverride) {
  if (configOverride) return configOverride;
  if (!hass) return null;
  const shadeEid = resolveShadeCorrectionEid(hass);
  if (shadeEid) return shadeEid;
  const matches = [];
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('sensor.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.device_class !== 'power' || a.state_class !== 'measurement') continue;
    if ('estimate10' in a && 'estimate90' in a) matches.push(eid);
  }
  if (matches.length === 1) return matches[0];
  return hass.states['sensor.solcast_pv_forecast_power_now'] ? 'sensor.solcast_pv_forecast_power_now' : null;
}

// Multiplies each slot's pv_estimate (and its P10/P90 bounds, so they stay consistent
// with the corrected central estimate) by the shade-correction factor for that slot's
// LOCAL hour. `arr` is returned unchanged — not mutated — when no shade-correction
// sensor is found, since the feature is opt-in server-side and its absence here just
// means there's nothing to correct.
export function applyShadeCorrection(arr, hass, configOverride) {
  const eid = resolveShadeCorrectionEid(hass, configOverride);
  const factors = eid && (hass.states[eid].attributes || {}).hourly_factors;
  if (!Array.isArray(factors) || factors.length !== 24) return arr;
  return arr.map((row) => {
    const hour = new Date(row.period_start).getHours();
    const f = factors[hour];
    if (!Number.isFinite(f)) return row;
    const scaled = { ...row };
    for (const k of ['pv_estimate', 'pv_estimate10', 'pv_estimate90']) {
      const v = parseFloat(row[k]);
      if (Number.isFinite(v)) scaled[k] = v * f;
    }
    return scaled;
  });
}

// Forecast kWh for local calendar day `dayOffset` (0 = today, 1 = tomorrow, …), counting
// only slots at or after `fromHour:fromMinute` within that day — used both for "today's
// REMAINING forecast" (fromHour/fromMinute = now) and, at the same cutoff on other days,
// to build a like-for-like reference for the weather bucketing (see solarSummary) so a
// late-afternoon check isn't compared against a full day's worth of sun and made to look
// artificially rainier than it is.
export function daySlotKwh(arr, dayOffset, fromHour, fromMinute) {
  const now = new Date();
  const dayStart = new Date(
    now.getFullYear(), now.getMonth(), now.getDate() + dayOffset, fromHour, fromMinute,
  ).getTime();
  const dayEnd = new Date(now.getFullYear(), now.getMonth(), now.getDate() + dayOffset + 1).getTime();
  let total = 0;
  for (let i = 0; i < arr.length; i++) {
    const t = new Date(arr[i].period_start).getTime();
    if (!Number.isFinite(t) || t < dayStart || t >= dayEnd) continue;
    const next = i + 1 < arr.length ? new Date(arr[i + 1].period_start).getTime() : t + 3600000;
    const hours = Math.max(0, Math.min(1, (next - t) / 3600000));
    const kw = parseFloat(arr[i].pv_estimate);
    if (Number.isFinite(kw)) total += kw * hours;
  }
  return total;
}

// PLACEHOLDER (2026-09-22): no real weather-condition data behind these icons, just a
// self-relative bucketing of forecast kWh against the best comparable day visible in the
// SAME forecast array (never a hardcoded absolute kWh number, so it reads sensibly on a
// 3kW system and a 15kW system alike, per the project's generic-design rule). Ordered
// brightest-first; the first tier whose `min` the ratio clears wins. Swap point for nicer
// rendered/animated icons later — any AI-generated art for that belongs in gridlens-api,
// never in this public repo; plain mdi icons (as shipped) are fine here.
const WEATHER_TIERS = [
  { min: 0.75, icon: 'mdi:weather-sunny', label: 'Sunny' },
  { min: 0.45, icon: 'mdi:weather-partly-cloudy', label: 'Partly cloudy' },
  { min: 0.20, icon: 'mdi:weather-cloudy', label: 'Cloudy' },
  { min: 0, icon: 'mdi:weather-pouring', label: 'Rainy' },
];

export function weatherFor(ratio) {
  if (ratio == null || !Number.isFinite(ratio)) {
    return { icon: 'mdi:weather-sunny', label: 'Forecast unavailable', dim: true };
  }
  for (const tier of WEATHER_TIERS) {
    if (ratio >= tier.min) return { icon: tier.icon, label: tier.label, dim: false };
  }
  return { ...WEATHER_TIERS[WEATHER_TIERS.length - 1], dim: false };
}

// { todayKwh, tomorrowKwh, todayWeather, tomorrowWeather } for the resolved solar entity.
// References for the ratio bucketing are the best comparable day found within the SAME
// forecast array (offsets -1..6, covering however many days Solcast happens to have
// returned) — never a hardcoded kWh number.
//
// `configOverride` is a config OVERRIDE entity id (a card's own solar_forecast_entity
// option), not a pre-resolved one — combinedSolarArray needs to know whether a single
// entity was explicitly chosen (honoured as-is) or nothing was configured (merge every
// day-sensor). Passing an already-resolved id (e.g. resolveSolarForecastEid's result)
// here would be treated as an explicit override and skip the merge — don't do that.
//
// `shadeConfigOverride` is the same idea for shade correction (usually left unset —
// auto-discovered). Applied to every day in the merged array uniformly (not just
// "today"), so the weather-bucketing comparison below stays apples-to-apples: corrected
// against corrected, not corrected against raw.
export function solarSummary(hass, configOverride, shadeConfigOverride) {
  const merged = combinedSolarArray(hass, configOverride);
  const arr = applyShadeCorrection(merged, hass, shadeConfigOverride);
  if (!arr.length) {
    return { todayKwh: null, tomorrowKwh: null, todayWeather: weatherFor(null), tomorrowWeather: weatherFor(null) };
  }
  const now = new Date();
  const nowHour = now.getHours();
  const nowMinute = now.getMinutes();

  const todayKwh = daySlotKwh(arr, 0, nowHour, nowMinute);
  const tomorrowKwh = daySlotKwh(arr, 1, 0, 0);

  let refRemaining = 0;
  let refFull = 0;
  for (let offset = -1; offset <= 6; offset++) {
    refRemaining = Math.max(refRemaining, daySlotKwh(arr, offset, nowHour, nowMinute));
    refFull = Math.max(refFull, daySlotKwh(arr, offset, 0, 0));
  }

  return {
    todayKwh,
    tomorrowKwh,
    todayWeather: weatherFor(refRemaining > 0 ? todayKwh / refRemaining : null),
    tomorrowWeather: weatherFor(refFull > 0 ? tomorrowKwh / refFull : null),
  };
}

export function fmtKwh(v) {
  return v == null || !Number.isFinite(v) ? '–' : `${v.toFixed(1)} kWh`;
}

// NOT the same as the existing clampPct() above (0-100, battery SOC) — Daily Target
// percents go up to 300, a deliberately distinct name so importers can never confuse
// the two ranges.
export function clampTargetPct(v) {
  v = parseFloat(v);
  if (!Number.isFinite(v)) return 100;
  return Math.max(0, Math.min(300, v));
}

export function localMidnightDaysAgo(n) {
  const d = new Date();
  d.setHours(0, 0, 0, 0);
  d.setDate(d.getDate() - n);
  return d;
}

// Daily Target's kWh readout only needs "what's typical" as one number. The day-by-day
// series it's built from (fetchDailyHistory, in the Load control helpers section below)
// is the same recorder query the Today Boost sparkline needs anyway — this just averages
// that series rather than running a second, near-identical recorder query.
export async function fetchDailyAverageKwh(hass, eid, historyDays = HISTORY_DAYS) {
  const days = await fetchDailyHistory(hass, eid, historyDays);
  if (days == null) return null;
  if (!days.length) return 0;
  return days.reduce((s, d) => s + d.kwh, 0) / days.length;
}

// ----------------------------------------------------- Load control helpers
//
// Shared by grid-lens-load-control-card.js (the standalone "Deferrable Loads" card —
// no longer seeded by default since 2026-09-24, still installed/registered for anyone
// using it on its own dashboard) and grid-lens-advisory-card.js (whose per-device
// Daily Target expander, on the Power Flow page, now ALSO carries this same row content
// — Today Boost, Greedy toggles, Off now/On now/Auto, live status, the estimator debug
// panel — merged in 2026-09-24 so a device's controls don't have to live on two
// different pages). Centralised here rather than duplicated per-card, for the same
// reason as the Daily Target helpers above (this exact drift already happened once).
//
// Every HTML-producing function below takes an `opts.prefix` string (default '') and
// builds its own class names through a local `p()` closure — grid-lens-advisory-card.js
// already has bare classes named `.row` for something unrelated (`_modeTimelineHtml`'s
// mode-transition list), so every class ported here is `dt`-prefixed at that call site
// to avoid leaking through the shared `.modeline .row` selector. Load-control-card's own
// call sites pass no prefix, so its class names are unchanged from before this refactor.
//
// See FEATURES.md §6/§6a/§9/§9b for what this UI is; §6's "every row the same shape"
// invariant (a device with no control switch/estimator gets the same disabled/placeholder
// markup, never omitted) applies to every function below, not just load-control-card.

export const HISTORY_DAYS = 14;

export function controlSwitchFor(hass, phys) {
  if (!hass || !phys) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('switch.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.switch === phys && 'on_threshold_w' in a) return eid;
  }
  return null;
}

// The manual-override selector paired with a control switch — see select.py's
// GridLensLoadOverrideSelect. The shared `switch` value is the deliberate join key.
export function overrideSelectFor(hass, phys) {
  if (!hass || !phys) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('select.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.switch === phys && 'override' in a) return eid;
  }
  return null;
}

// Greedy Consumption's three per-device toggles (switch.py) — same `switch` join key as
// the override select, disambiguated by `role`.
export function greedySwitchFor(hass, phys, role) {
  if (!hass || !phys) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('switch.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.switch === phys && a.role === role) return eid;
  }
  return null;
}

// Max-current ceiling number (modulating devices only) — MODULATING_CONTRACT.md §6.
export function maxCurrentFor(hass, d) {
  if (!hass || !d || d.control_type !== 'modulating' || !d.energy_entity) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('number.')) continue;
    const a = hass.states[eid].attributes || {};
    if (a.deferrable_sensor_id === d.energy_entity && a.role === 'max_current') return eid;
  }
  return null;
}

// The LoadEstimator-backed entity for a device, if any (load_estimation.py). Checks
// energy_entity first (a fully synthetic "estimated load"), falling back to power_entity
// (a device with a real energy sensor but only an inferred power reading).
export function estimatorFor(hass, d) {
  const tryEid = (eid) => {
    if (!eid) return null;
    const st = hass.states[eid];
    const a = st && st.attributes;
    return a && 'sample_count' in a ? { eid, state: st, attrs: a } : null;
  };
  return tryEid(d.energy_entity) || tryEid(d.power_entity);
}

// Day-0 SOC-ceiling status for a device, from whichever sensor publishes `ev_soc_status`
// (the planned_dispatch sensor). Only returned when the ceiling is actually holding the
// charge back (`soc_limited`).
export function socCapFor(hass, energyEntity) {
  if (!hass || !energyEntity) return null;
  for (const eid of Object.keys(hass.states)) {
    if (!eid.startsWith('sensor.')) continue;
    const a = hass.states[eid].attributes;
    if (!a || !Array.isArray(a.ev_soc_status)) continue;
    const st = a.ev_soc_status.find((e) => e && e.sensor_id === energyEntity);
    if (st && st.soc_limited) return st;
  }
  return null;
}

// Allowed HOURS in the 24 hours starting now, from a device's 7x48 half-hour weekly grid
// (Monday first) — mirrors schedule_grid.rolling_window_hours on the Python side.
export function windowHours(week) {
  if (!Array.isArray(week) || week.length !== 7) return 24;
  const now = new Date();
  const wd = (now.getDay() + 6) % 7;   // JS Sunday=0 → Python Monday=0
  const start = wd * 48 + now.getHours() * 2 + (now.getMinutes() >= 30 ? 1 : 0);
  let n = 0;
  for (let k = 0; k < 48; k++) {
    const idx = (start + k) % (7 * 48);
    const row = week[Math.floor(idx / 48)];
    const slot = row ? row[idx % 48] : undefined;
    if (slot === undefined || slot) n++;
  }
  return n / 2;
}

// Most kWh a device can physically take in the next 24h — a boost above this is silently
// clamped by the LP, so the UI can show the ceiling rather than a number that quietly does
// nothing.
export function boostCeiling(d) {
  const kw = parseFloat(d.max_kw);
  if (!Number.isFinite(kw) || kw <= 0) return null;
  return windowHours(d.schedule || d.default_schedule) * kw;
}

// Per-device row resolution — every configured deferrable load joined to its control
// switch/override select/greedy switches/boost number/max-current number, all on the
// device's `switch_entity`/`setpoint_entity` (never a naming convention). `resolveBoostEidFor`
// (Daily Target helpers, above) is used rather than a load-control-specific boost
// resolver — an earlier private `_boostFor` in grid-lens-load-control-card.js joined on
// `deferrable_sensor_id` alone, without the `daily_target_scope`/`charge_target_role`
// exclusions `resolveBoostEidFor` already has, so it could resolve to the wrong number
// entity in iteration-order-dependent cases. Fixed by using the one correct resolver here.
export function resolveLoadControlRows(hass, devices) {
  return (devices || []).map((d) => {
    // Falls back to the setpoint entity when there's no separate on/off switch — the
    // common case for a modulating device with no switch at all (an OCPP/Zaptec/Wallbox
    // charger, say).
    const phys = d.switch_entity || d.setpoint_entity || null;
    return {
      device: d,
      controlEid: controlSwitchFor(hass, phys),
      selEid: overrideSelectFor(hass, phys),
      gEid: greedySwitchFor(hass, phys, 'greedy'),
      gsEid: greedySwitchFor(hass, phys, 'greedy_schedule'),
      gfEid: greedySwitchFor(hass, phys, 'greedy_surplus'),
      boostEid: resolveBoostEidFor(hass, d.energy_entity),
      minSocEid: resolveMinSocEidFor(hass, d.energy_entity),
      maxCurEid: maxCurrentFor(hass, d),
      // Unlike every other *Eid above, not resolved by scanning hass.states for a join-key
      // match — sensor.py's _build_deferrable_loads() already publishes it directly on the
      // device attribute (switch.py's GridLensDeferrableVisibleSwitch, one per configured
      // load regardless of controllability), so this is just carried through.
      visEid: d.visible_entity || null,
    };
  });
}

export function friendlyNote(note) {
  if (!note) return '';
  if (note.startsWith('command_error')) return 'Command error';
  if (note === 'not_entitled') return 'Subscription inactive — resubscribe to resume control';
  return note.replace(/_/g, ' ').replace(/^./, (c) => c.toUpperCase());
}

// Friendly labels for LoadEstimator's sample_history rejection reasons (load_estimation.py).
export const EST_REASON_LABELS = {
  implausible: 'Outside plausible range',
  contaminated: 'Another device changed state mid-sample',
  too_short: 'On-period too short to trust',
  counter_reset: 'Energy counter went backwards',
};
export function estReasonLabel(reason) {
  return EST_REASON_LABELS[reason] || (reason ? reason.replace(/_/g, ' ') : '');
}

// Coarse "how long ago" for a sample_history timestamp — a debug-panel entry, not a live
// countdown, so a coarse bucket reads better than exact HH:MM.
export function relTime(iso) {
  if (!iso) return '–';
  const ms = Date.now() - new Date(iso).getTime();
  if (!Number.isFinite(ms) || ms < 0) return '–';
  if (ms < 90000) return 'just now';
  const m = Math.round(ms / 60000);
  if (m < 60) return `${m}m ago`;
  const h = Math.round(m / 60);
  if (h < 48) return `${h}h ago`;
  return `${Math.round(h / 24)}d ago`;
}

// Daily kWh for the last `historyDays` days (today's bucket included, partial), from the
// recorder's own long-term "change" statistic for a total_increasing energy sensor.
// Returns null (not []) on failure so the caller can tell "no data yet" apart from
// "queried, nothing came back".
export async function fetchDailyHistory(hass, eid, historyDays = HISTORY_DAYS) {
  try {
    const res = await hass.callWS({
      type: 'recorder/statistics_during_period',
      start_time: localMidnightDaysAgo(historyDays - 1).toISOString(),
      end_time: new Date().toISOString(),
      statistic_ids: [eid],
      period: 'day',
      types: ['change'],
    });
    const rows = (res && res[eid]) || [];
    // `change` comes back in the sensor's own recorded unit — a Wh energy sensor reports
    // change in Wh, not kWh, and the recorder API doesn't convert it.
    const st = hass.states && hass.states[eid];
    const divisor = (st && st.attributes && st.attributes.unit_of_measurement) === 'Wh' ? 1000.0 : 1.0;
    return rows
      .map((r) => ({ start: new Date(r.start), kwh: r.change == null ? null : Math.max(0, +r.change) / divisor }))
      .filter((d) => d.kwh != null && !isNaN(d.start.getTime()));
  } catch (e) {
    return null;
  }
}

// Shared explanation for the forecast-surplus trigger bar, wherever it's shown.
function forecastSurplusTip(have, need) {
  return `Forecast surplus: energy the plan expects to waste over the look-ahead `
    + `(export at or below your Minimum Export Price, or an unused free-import window), `
    + `up to the point the plan itself starts drawing the battery down. Greedy runs this `
    + `device at that average rate now, off the battery, and the spill refills it. The `
    + `bar is that surplus versus what the device would use running flat out for the `
    + `same window — at 100% a plain on/off load runs fully; a modulating load ramps in `
    + `proportionally below that. Currently ${have.toFixed(1)} of ${need.toFixed(1)} kWh.`;
}

// One-line live greedy status from the control switch's attributes (DeferrableLoadController
// .status()). Priority order: hard SOC cutoff; greedy holding the device on (and why); greedy
// armed but blocked; forecast-surplus armed and tracking. Empty when greedy is off entirely.
export function greedyLine(a, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  if (!a) return '';
  if (a.soc_cutoff) {
    return `<div class="${p('greedy-line')}" data-tip="${esc('This device reached its configured '
      + 'SOC cutoff and is being stopped, regardless of the plan or Greedy Consumption. '
      + 'Adjust Max SOC % in Grid Lens > Reconfigure if this is lower than intended.')}" tabindex="0">`
      + `Stopped: SOC cutoff reached</div>`;
  }
  if (!a.greedy) return '';
  const reason = a.greedy_reason;
  if (reason) {
    let fcRate = '';
    if (reason === 'forecast_surplus' && a.forecast_target_w) {
      fcRate = ` at ~${Math.round(+a.forecast_target_w)} W`;
    }
    const label = {
      import_free: 'On — import is free right now',
      export_surplus: 'On — running on surplus export',
      forecast_surplus: `On — soaking forecast surplus${fcRate}`,
    }[reason] || `On — ${esc(reason)}`;
    let nums = '';
    let bar = '';
    if (reason === 'forecast_surplus' && a.forecast_free_kwh != null && a.forecast_needed_kwh) {
      const have = +a.forecast_free_kwh, need = +a.forecast_needed_kwh;
      const pct = Math.max(0, Math.min(100, need > 0 ? (have / need) * 100 : 100));
      const tip = forecastSurplusTip(have, need);
      nums = ` (${have.toFixed(1)} of ${need.toFixed(1)} kWh)`;
      bar = `<span class="${p('gbar')}" tabindex="0" data-tip="${esc(tip)}">`
        + `<span style="width:${pct.toFixed(0)}%"></span></span>`;
    }
    return `<div class="${p('greedy-line')} active">Greedy: ${label}${nums}${bar}</div>`;
  }
  if (a.greedy_blocked === 'no_grid_power') {
    return `<div class="${p('greedy-line')}" data-tip="${esc('Greedy\'s export-surplus condition needs a live '
      + 'grid power sensor (positive = importing, negative = exporting). Set the optional Grid Power '
      + 'sensor in Grid Lens > Reconfigure > Energy sensors.')}" tabindex="0">`
      + `Greedy: export is being wasted, but no grid power sensor is set</div>`;
  }
  if (a.greedy_blocked) {
    const why = a.greedy_blocked === 'override'
      ? 'suppressed by a manual override'
      : a.greedy_blocked === 'battery_priority'
      ? 'home battery is empty and not charging — it gets any solar first'
      : a.greedy_blocked === 'always_run'
      ? 'not used — this load always runs on its painted schedule'
      : 'outside this load\'s availability window';
    return `<div class="${p('greedy-line')}">Greedy: armed, ${why}</div>`;
  }
  if (a.greedy_forecast_surplus && a.forecast_free_kwh != null && a.forecast_needed_kwh) {
    const have = +a.forecast_free_kwh, need = +a.forecast_needed_kwh;
    const pct = Math.max(0, Math.min(100, (have / need) * 100));
    const tip = forecastSurplusTip(have, need);
    return `<div class="${p('greedy-line')}">Greedy: armed · forecast surplus `
      + `${have.toFixed(1)} / ${need.toFixed(1)} kWh`
      + `<span class="${p('gbar')}" tabindex="0" data-tip="${esc(tip)}">`
      + `<span style="width:${pct.toFixed(0)}%"></span></span></div>`;
  }
  return `<div class="${p('greedy-line')}">Greedy: armed, waiting for free energy</div>`;
}

// Modulating-only "why" line — reuses greedyLine's `.greedy-line`/`.greedy-line.active`
// styling since it's the same class of message.
export function modulationLine(a, d, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  if (!a || d.control_type !== 'modulating') return '';
  if (a.plugged_in === false) {
    return `<div class="${p('greedy-line')}">Unplugged — charging stopped</div>`;
  }
  const label = {
    plan: 'Following the plan',
    surplus: 'Charging on surplus solar/export',
    battery_priority: 'Reduced — home battery has priority',
    override: 'Manual override',
    off: 'Not charging',
  }[a.modulation_source];
  if (!label) return '';
  return `<div class="${p('greedy-line')}${a.modulation_source === 'surplus' ? ' active' : ''}">${esc(label)}</div>`;
}

// Live current/power readout chip for a modulating device. Always renders a same-sized
// box, populated or not, so a modulating device's extra column doesn't shift every other
// field sideways relative to a plain on/off row.
export function currentReadoutHtml(hass, d, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  if (d.control_type !== 'modulating') return `<div class="${p('modcur')} ph"></div>`;
  const spSt = d.setpoint_entity ? hass.states[d.setpoint_entity] : null;
  const spVal = spSt ? parseFloat(spSt.state) : NaN;
  const spOk = spSt && Number.isFinite(spVal) && !['unavailable', 'unknown'].includes(spSt.state);
  const spUnit = (spSt && spSt.attributes && spSt.attributes.unit_of_measurement) || 'A';
  const pwSt = d.power_entity ? hass.states[d.power_entity] : null;
  const pwVal = pwSt ? parseFloat(pwSt.state) : NaN;
  const pwOk = pwSt && Number.isFinite(pwVal) && !['unavailable', 'unknown'].includes(pwSt.state);
  const pwUnit = (pwSt && pwSt.attributes && pwSt.attributes.unit_of_measurement) || 'W';
  const pwKw = pwOk ? (pwUnit.toLowerCase() === 'kw' ? pwVal : pwVal / 1000) : null;
  const parts = [];
  if (spOk) parts.push(`${spVal.toFixed(1)} ${esc(spUnit)}`);
  if (pwKw != null) parts.push(`${pwKw.toFixed(2)} kW`);
  const text = parts.length ? parts.join(' · ') : '–';
  const tip = 'Live charging current'
    + (d.power_entity ? ' and measured power draw' : '')
    + '. Shows "–" when the setpoint entity is unavailable.';
  return `<div class="${p('modcur')}" tabindex="0" data-tip="${esc(tip)}">${text}</div>`;
}

// Max-current ceiling input (modulating devices only). Omitted (placeholder) when the
// entity hasn't resolved yet — reads as "not configured", same as any other missing
// auxiliary entity on this row.
export function maxCurrentHtml(hass, r, d, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  const ph = `<div class="${p('maxcur')} ph"></div>`;
  if (d.control_type !== 'modulating' || !r.maxCurEid) return ph;
  const st = hass.states[r.maxCurEid];
  if (!st) return ph;
  const ba = st.attributes || {};
  const val = parseFloat(st.state);
  const shown = Number.isFinite(val) ? val : (ba.max ?? 0);
  const unit = ba.unit_of_measurement || 'A';
  const tip = `Ceiling on the current Grid Lens may command this charger to — turn down `
    + `to reserve capacity for something else sharing the circuit. `
    + `Native max: ${ba.max ?? '–'} ${esc(unit)}.`;
  return `
    <div class="${p('maxcur')}" tabindex="0" data-tip="${esc(tip)}">
      <span class="${p('maxcur-label')}">Max</span>
      <input type="number" class="${p('maxcur-input')}" data-eid="${esc(r.maxCurEid)}"
        min="${ba.min ?? 0}" max="${ba.max ?? 32}" step="${ba.step ?? 1}" value="${shown}">
      <span class="${p('maxcur-unit')}">${esc(unit)}</span>
    </div>`;
}

// "SOC-limited" chip — shown next to the sparkline when the plan's SOC ceiling is why
// today's scheduled charge is short. Absent for a device charging freely below its cap,
// and for a device with no SOC model at all.
export function socCapHtml(hass, d, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  const st = socCapFor(hass, d.energy_entity);
  if (!st) return '';
  const got = Number(st.day0_charge_kwh);
  const want = Number(st.target_kwh);
  const unmet = Number(st.unmet_kwh);
  const cap = Number(st.max_percent);
  const soc = Number(st.initial_percent);
  const nums = [got, want, cap].every(Number.isFinite);
  const body = nums ? `${got.toFixed(1)} of ~${want.toFixed(1)} kWh` : 'charge capped';
  const tip = nums
    ? `This load's battery is at ${soc.toFixed(0)}% and Grid Lens charges it only to ${cap.toFixed(0)}%. `
      + `That leaves ~${got.toFixed(1)} kWh of room today — below the ~${want.toFixed(1)} kWh a typical `
      + `day adds, so about ${unmet.toFixed(1)} kWh isn't being scheduled. Raise this load's `
      + `Max SOC % in the Grid Lens integration's Reconfigure flow to schedule more.`
    : `Grid Lens's SOC ceiling for this load is limiting today's scheduled charge.`;
  return `<div class="${p('soc-cap')}" tabindex="0" data-tip="${esc(tip)}">
    <ha-icon icon="mdi:battery-lock"></ha-icon><span>SOC-limited · ${body}</span>
  </div>`;
}

// Inverter/plant AC output ceiling notice — same "why is this being limited" class of
// message as socCapHtml above, and same icon+line treatment, but a different cause: the
// configured AC-output ceiling (CONF_MAX_AC_OUTPUT_KW — see
// LoadControlManager._ac_output_headroom_w) is already fully claimed by PV and other loads
// right now, so this device can't get more current regardless of battery SOC or available
// solar. Fires on either signal that can produce it: the live 30-second loop actually
// capping the setpoint (`modulation_source === 'ac_output_cap'`, on/off loads never set
// this) or the 5-minute Greedy Consumption tick finding no headroom to turn on with
// (`greedy_blocked === 'no_ac_output_headroom'`, checked in greedyLine, which returns ''
// for this value rather than duplicating the notice this function already renders).
export function acCeilingHtml(a, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  if (!a) return '';
  if (a.modulation_source !== 'ac_output_cap' && a.greedy_blocked !== 'no_ac_output_headroom') {
    return '';
  }
  const headroom = a.forecast_ac_output_headroom_w != null ? +a.forecast_ac_output_headroom_w : null;
  const body = headroom != null ? `~${Math.round(headroom)} W spare` : 'no spare capacity';
  const tip = `Your inverter/plant's configured AC output ceiling is already almost fully used by `
    + `solar production and other loads right now, regardless of battery SOC or available solar — `
    + `the battery/PV could deliver more, but the inverter's AC side can't push it out. This clears `
    + `on its own as other loads finish or production drops. Raise "Inverter max AC output" in the `
    + `Grid Lens integration's Reconfigure flow (Battery step) only if your hardware can actually `
    + `sustain more.`;
  return `<div class="${p('ac-cap')}" tabindex="0" data-tip="${esc(tip)}">
    <ha-icon icon="mdi:gauge-full"></ha-icon><span>AC output capped · ${body}</span>
  </div>`;
}

// Average of every FULL day in `days` (excludes today's own partial bucket) — shared by
// sparklineHtml's own readout below and by both cards' "order by average daily
// consumption" row sort, so the two never disagree about what "average" means for a
// device. Returns null when there's nothing to average (no data, or only today so far).
export function averageFromDays(days) {
  if (!days || !days.length) return null;
  const todayKey = new Date().toDateString();
  const full = days.filter((d) => d.start.toDateString() !== todayKey);
  if (!full.length) return null;
  return full.reduce((s, d) => s + d.kwh, 0) / full.length;
}

// A smooth gradient area/line chart of a device's daily kWh over its last `historyDays`
// days. Replaced the original discrete-bar sparkline (2026-09-24) once this row had a
// full line of its own to sit on in both cards' layouts, with plenty of room for something
// more legible than a strip of narrow bars — a per-day hover dot (same tooltip mechanism),
// weekday initials along the bottom, and a dashed average reference line. Deliberately
// still monochrome (var(--ink)/var(--ink2)), not colour-coded per device, matching the
// original bar version's own reasoning: a single-series magnitude read, not an identity
// to keep consistent with other cards' per-device colours.
//
// `historyEntry` is the card's own cache entry (`{ ts, days }`) — undefined means "still
// loading", `days` empty/too short means the query failed or the sensor is too new for
// long-term stats; both render a fixed-size placeholder rather than nothing. Unlike the
// old bar version, this chart's rendered SIZE comes entirely from the wrapping elements'
// CSS (the `<svg>`'s viewBox + preserveAspectRatio="none" always stretches to fill
// whatever box it's given) — a device with fewer real days of history no longer changes
// this element's own footprint at all, which is what actually caused the 2026-09-24
// row-misalignment bug the padding-bar workaround (see FEATURES.md §6b) was built to fix.
// This rewrite removes the need for that workaround rather than refining it further.
export function sparklineHtml(historyEntry, eid, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  const historyDays = opts.historyDays || HISTORY_DAYS;
  const height = opts.height || 72;
  if (!historyEntry) {
    return `<div class="${p('spark')} ${p('spark-loading')}" style="height:${height}px"></div>`;
  }
  const days = historyEntry.days || [];
  if (days.length < 2) {
    return `<div class="${p('spark')} ${p('spark-empty')}" style="height:${height}px">Not enough history yet</div>`;
  }
  const todayKey = new Date().toDateString();
  const avg = averageFromDays(days);
  const maxV = Math.max(0.1, ...days.map((d) => d.kwh));
  const W = 300, ml = 3, mr = 3, mt = 10, mb = 15;
  const t0 = days[0].start.getTime(), t1 = days[days.length - 1].start.getTime();
  const span = Math.max(1, t1 - t0);
  const X = (ms) => ml + (ms - t0) / span * (W - ml - mr);
  const Y = (v) => mt + (1 - v / maxV) * (height - mt - mb);
  const pts = days.map((d) => [X(d.start.getTime()), Y(d.kwh)]);
  const linePath = smoothPath(pts);
  const base = Y(0);
  const areaPath = `${linePath} L${pts[pts.length - 1][0].toFixed(1)},${base.toFixed(1)} L${pts[0][0].toFixed(1)},${base.toFixed(1)} Z`;
  // Gradient id keyed by eid so multiple devices' charts in the same shadow root never
  // collide on a duplicate `id` (all identical-looking, but a duplicate id is still
  // invalid markup and risks the wrong gradient winning the reference).
  const gid = p(`sparkgrad-${String(eid || 'x').replace(/[^a-zA-Z0-9]/g, '_')}`);

  const dots = days.map((d, i) => {
    const isToday = d.start.toDateString() === todayKey;
    const [x, y] = pts[i];
    const when = d.start.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
    const label = `${when}: ${d.kwh.toFixed(1)} kWh${isToday ? ' (so far today)' : ''}`;
    const r = isToday ? 3.5 : 2;
    const fill = isToday ? 'var(--ink)' : 'var(--ink2)';
    // A larger transparent circle is the real hover/focus target — the visible dot alone
    // is too small to reliably hit with a mouse or a fingertip.
    return `<g tabindex="0" data-tip="${esc(label)}">`
      + `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="9" fill="transparent"/>`
      + `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r}" fill="${fill}"/>`
      + `</g>`;
  }).join('');

  const weekdayLabels = days.map((d, i) => {
    const isToday = d.start.toDateString() === todayKey;
    const [x] = pts[i];
    const wd = d.start.toLocaleDateString(undefined, { weekday: 'narrow' });
    return `<text x="${x.toFixed(1)}" y="${height - 3}" text-anchor="middle" font-size="8.5"
      fill="${isToday ? 'var(--ink)' : 'var(--ink2)'}" font-weight="${isToday ? '700' : '400'}"
      opacity="${isToday ? '1' : '0.75'}">${esc(wd)}</text>`;
  }).join('');

  const avgLine = avg != null
    ? `<line x1="${ml}" y1="${Y(avg).toFixed(1)}" x2="${W - mr}" y2="${Y(avg).toFixed(1)}"
         stroke="var(--ink2)" stroke-width="1" stroke-dasharray="3 3" opacity="0.5"/>`
    : '';

  const svg = `
    <svg viewBox="0 0 ${W} ${height}" preserveAspectRatio="none" class="${p('spark-svg')} chart-svg" role="img">
      <defs>${gradDef(gid, 'var(--ink2)', 0.38)}</defs>
      ${avgLine}
      <path d="${areaPath}" fill="url(#${gid})"/>
      <path d="${linePath}" fill="none" stroke="var(--ink2)" stroke-width="1.75" stroke-linejoin="round" stroke-linecap="round"/>
      ${weekdayLabels}
      ${dots}
    </svg>`;

  return `
    <div class="${p('spark')}">
      <div class="${p('spark-hd')}">
        <span class="${p('spark-title')}">Daily use — last ${days.length} of ${historyDays} days</span>
        ${avg != null ? `<span class="${p('spark-avg')}">avg ${avg.toFixed(1)} kWh/d</span>` : ''}
      </div>
      ${svg}
    </div>`;
}

// Icon toggle that opens/closes the LoadEstimator debug panel for a row. `isOpen` is
// passed explicitly (the caller's own expanded-Set membership) rather than read off any
// particular card instance. Placeholder (same size, invisible) when the row has no
// estimator at all, so the segmented control after it doesn't shift row to row depending
// on whether the previous row happened to have one — same bug family as the sparkline fix
// above, same fix pattern.
export function estimatorToggleHtml(est, isOpen, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  if (!est) return `<div class="${p('gbtn')} ph"></div>`;
  return `<div class="${p('gbtn')} ${p('est-toggle')}${isOpen ? ' on' : ''}" data-est-eid="${esc(est.eid)}" tabindex="0"
    data-tip="${isOpen ? 'Hide' : 'Show'} how this device's usage is being estimated">
    <ha-icon icon="mdi:chart-bell-curve-cumulative"></ha-icon>
  </div>`;
}

// The expanded LoadEstimator debug panel: current numbers, a convergence chart of
// accepted samples over time, and the most recent accept/reject decisions with why.
export function estimatorPanelHtml(d, est, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  const a = est.attrs;
  const history = Array.isArray(a.sample_history) ? a.sample_history : [];
  const kind = a.energy_sensor ? 'own meter' : (a.load_power_sensor ? 'house load' : 'not sampled yet');

  // Prefer the last *accepted* sample_history entry over last_sample_delta_w/_at — those
  // two attributes are only ever updated in-memory and go stale to null right after HA
  // restarts even when sample_count shows samples already happened; history is persisted.
  const lastAccepted = [...history].reverse().find((h) => h.accepted);
  const lastSampleStr = lastAccepted
    ? `${lastAccepted.delta_w != null ? lastAccepted.delta_w.toFixed(0) + ' W' : '–'} · ${relTime(lastAccepted.at)}`
    : (a.last_sample_delta_w != null ? `${a.last_sample_delta_w.toFixed(0)} W · ${relTime(a.last_sample_at)}` : '–');

  const stats = [
    ['Estimate', `${(a.estimated_kw * 1000).toFixed(0)} W`],
    ['Seed', `${a.manual_kw.toFixed(2)} kW`],
    ['Samples', `${a.sample_count}`],
    ['Last sample', lastSampleStr],
    ['Calibrates from', kind],
    ['Auto-refine', a.auto_refine ? 'On' : 'Off'],
  ];
  if (a.track_energy) stats.push(['Running today', `${(parseFloat(est.state.state) || 0).toFixed(2)} kWh`]);
  const statsHtml = stats.map(([l, v]) => `
    <div class="${p('est-stat')}"><span class="v">${esc(v)}</span><span class="l">${esc(l)}</span></div>`).join('');

  const withTime = history.map((h) => ({ ...h, t: new Date(h.at) })).filter((h) => !isNaN(h.t.getTime()));
  let chartHtml;
  if (withTime.length >= 2) {
    const t0 = withTime[0].t.getTime(), t1 = Date.now();
    chartHtml = multiLineChart(withTime, { t0, t1 }, [{
      points: withTime.map((h) => ({ t: h.t, v: h.resulting_w })),
      color: 'var(--ink)',
    }], { height: 90, fmt: (v) => `${v.toFixed(0)}W` });
  } else {
    chartHtml = `<div class="${p('est-empty')}">Not enough samples yet to chart a trend — needs at least 2 observations (accepted or rejected).</div>`;
  }

  const rows = history.slice(-8).reverse().map((h) => {
    const magnitude = h.delta_w != null ? `${h.delta_w.toFixed(0)} W` : '–';
    const why = h.accepted ? 'Accepted' : `Rejected · ${esc(estReasonLabel(h.reason))}`;
    return `<div class="${p('est-sample')} ${h.accepted ? 'ok' : 'rej'}">
      <span class="t">${relTime(h.at)}</span><span class="d">${magnitude}</span><span class="r">${why}</span>
    </div>`;
  }).join('');
  const samplesHtml = history.length
    ? `<div class="${p('est-samples')}"><div class="${p('est-sample-hd')}">Recent observations</div>${rows}</div>`
    : '';

  return `
    <div class="${p('est-panel')}">
      <div class="${p('est-stats')}">${statsHtml}</div>
      <div class="${p('est-chart')}">${chartHtml}</div>
      ${samplesHtml}
    </div>`;
}

// Segmented Off now/On now/Auto control — or its disabled/loading placeholder, or the
// plain-toggle fallback for an older integration build with no override select yet. Every
// device gets one of these four, same shape, per FEATURES.md §6's "every row the same
// shape" invariant.
export function controlHtml(hass, r, d, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  const controlSt = r.controlEid ? hass.states[r.controlEid] : null;
  const on = controlSt ? controlSt.state === 'on' : false;
  if (!d.controllable) {
    return `
      <div class="${p('ovr')} disabled" tabindex="0" data-tip="Full control has not yet been configured — assign a switch via the Grid Lens integration's Reconfigure flow to enable Off now / On now / Auto.">
        <button disabled>Off now</button>
        <button disabled>On now</button>
        <button disabled>Auto</button>
      </div>`;
  }
  if (r.selEid) {
    const cur = hass.states[r.selEid] ? hass.states[r.selEid].state : null;
    return `
      <div class="${p('ovr')}" data-sel="${esc(r.selEid)}" data-ctl="${esc(r.controlEid)}" data-tip="Manual override">
        <button data-opt="Force Off" class="${cur === 'Force Off' ? 'active off' : ''}">Off now</button>
        <button data-opt="Force On" class="${cur === 'Force On' ? 'active' : ''}">On now</button>
        <button data-opt="Auto" class="${cur === 'Auto' && on ? 'active' : ''}"
          data-tip="Grid Lens schedules this load">Auto</button>
      </div>`;
  }
  if (r.controlEid) {
    return `<div class="${p('sw')} ${on ? 'on' : ''}" data-eid="${esc(r.controlEid)}" tabindex="0" data-tip="${on ? 'Turn off' : 'Turn on'}"></div>`;
  }
  // controllable per config, but the control entities haven't appeared yet (a startup
  // race) — same disabled placeholder, self-heals on the next repaint.
  return `
    <div class="${p('ovr')} disabled" tabindex="0" data-tip="Control entities are still loading…">
      <button disabled>Off now</button><button disabled>On now</button><button disabled>Auto</button>
    </div>`;
}

// Greedy Consumption's three per-device toggle icons — always all three, disabled/dimmed
// with an explanatory tooltip when the device isn't controllable, so every row keeps the
// same shape regardless of what's actually configured.
export function greedyButtonsHtml(hass, r, d, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  const greedyWhy = !d.controllable
    ? "Only available once this load has a control switch — assign one via the Grid Lens integration's Reconfigure flow."
    : 'Loading…';
  const gBtn = (icon, eid, on2, label) => eid
    ? `<div class="${p('gbtn')}${on2 ? ' on' : ''}" data-eid="${esc(eid)}" tabindex="0" data-tip="${esc(label)}">
         <ha-icon icon="${icon}"></ha-icon>
       </div>`
    : `<div class="${p('gbtn')} disabled" tabindex="0" data-tip="${esc(greedyWhy)}">
         <ha-icon icon="${icon}"></ha-icon>
       </div>`;
  const gOn = r.gEid && hass.states[r.gEid] && hass.states[r.gEid].state === 'on';
  const gsOn = r.gsEid && hass.states[r.gsEid] && hass.states[r.gsEid].state === 'on';
  const gfOn = r.gfEid && hass.states[r.gfEid] && hass.states[r.gfEid].state === 'on';
  return `
    <div class="${p('greedy')}">
      ${gBtn('mdi:leaf', r.gEid, gOn,
        'Greedy Consumption: turn on whenever import is free or export is being wasted')}
      ${gBtn('mdi:calendar-clock', r.gsEid, gsOn,
        "Greedy Respects Schedule: only greedy-fire inside this load's own availability window")}
      ${gBtn('mdi:weather-sunny-alert', r.gfEid, gfOn,
        'Greedy Forecast Surplus: also start early when the plan forecasts more free energy going to waste than this load could use (needs Greedy Consumption on; may import briefly)')}
    </div>`;
}

// Today Boost override input — shown for every device that has one, controllable or not.
export function boostInputHtml(hass, r, d, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  if (!r.boostEid || !hass.states[r.boostEid]) return '';
  const bst = hass.states[r.boostEid];
  const ba = bst.attributes || {};
  const val = parseFloat(bst.state);
  const shown = Number.isFinite(val) ? val : 0;
  const active = shown > 0;
  const ceiling = boostCeiling(d);
  const over = ceiling != null && shown > ceiling + 1e-6;
  const tip = ceiling == null
    ? "Today's kWh target override — 0 uses the 14-day historical average"
    : `Today's kWh target override — 0 uses the 14-day historical average. `
      + `At ${d.max_kw} kW, this load's schedule allows at most `
      + `${ceiling.toFixed(1)} kWh over the next 24 h; anything above that `
      + `cannot be scheduled.`;
  return `
    <div class="${p('boost')}${active ? ' active' : ''}${over ? ' over' : ''}" tabindex="0" data-tip="${esc(tip)}">
      <input type="number" class="${p('boost-input')}" data-eid="${esc(r.boostEid)}"
        min="${ba.min ?? 0}" max="${ba.max ?? 999}" step="${ba.step ?? 0.5}"
        value="${shown}">
      <span class="${p('boost-unit')}">kWh</span>
      ${over ? `<span class="${p('boost-cap')}">max ${ceiling.toFixed(1)}</span>` : ''}
    </div>`;
}

// Long-term minimum SOC input (soc_min.py) — SOC-tracked devices only. Reuses the Today
// Boost input's classes, so both cards' existing boost-input change handlers commit it
// (a plain number.set_value on data-eid) with no extra wiring.
export function minSocInputHtml(hass, r, d, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  if (!r.minSocEid || !hass.states[r.minSocEid]) return '';
  const st = hass.states[r.minSocEid];
  const val = parseFloat(st.state);
  const shown = Number.isFinite(val) ? val : 0;
  const tip = 'Long-term minimum SOC — 0 = off (charge the usual daily amount). Set, the '
    + 'optimiser forecasts the charge level allowing for usual driving and only charges '
    + 'when it would dip below this (ahead of time, cheapest hours first), plus any solar '
    + 'surplus — the daily target is not used.';
  return `
    <div class="${p('boost')}${shown > 0 ? ' active' : ''}" tabindex="0" data-tip="${esc(tip)}">
      <span class="${p('boost-unit')}">min</span>
      <input type="number" class="${p('boost-input')}" data-eid="${esc(r.minSocEid)}"
        min="0" max="100" step="5" value="${shown}">
      <span class="${p('boost-unit')}">%</span>
    </div>`;
}

// Show/Hide on Power Flow toggle (switch.py's GridLensDeferrableVisibleSwitch). Unlike the
// Greedy/Off-now-On-now-Auto controls, this applies to EVERY device — including a
// forecast-only load with no control switch at all, since it still draws its own node on
// the Power Flow diagram. Reuses the Greedy icons' own flex wrapper (`.greedy`/`.gbtn` —
// see greedyButtonsHtml above) as a single-item group so this reads as a sibling icon
// rather than a new control language, and needs no dedicated container CSS of its own.
//
// Deliberately inverted from Greedy's ".on = highlighted" convention: ON (visible) is the
// default, unremarkable state for every device, so highlighting it would just make every
// row's icon coloured all the time. OFF (hidden) is the rare, worth-noticing exception —
// see the entity's own doubling as the Power Flow node's disable button — so `.hidden` gets
// the same warning accent (--buy) `.ovr button.active.off` already uses for Force Off.
export function visibilityToggleHtml(hass, r, d, opts = {}) {
  const p = (n) => `${opts.prefix || ''}${n}`;
  const eid = r.visEid || d.visible_entity || null;
  // Missing entity (mid-setup — the switch platform hasn't finished registering yet) fails
  // open, same as _isLoadVisible()/plan_calculator.py's own "missing = visible" semantics:
  // a disabled placeholder rather than a button with nothing to toggle.
  if (!eid) {
    return `
      <div class="${p('greedy')}">
        <div class="${p('gbtn')} disabled" tabindex="0" data-tip="Loading…">
          <ha-icon icon="mdi:eye-outline"></ha-icon>
        </div>
      </div>`;
  }
  const st = hass.states[eid];
  const hidden = !!st && st.state === 'off';
  const label = d.name || 'this device';
  const tip = hidden
    ? `Hidden from the Power Flow diagram — click to show ${label} again`
    : `Shown on the Power Flow diagram — click to hide ${label}`;
  return `
    <div class="${p('greedy')}">
      <div class="${p('gbtn')}${hidden ? ' hidden' : ''}" data-eid="${esc(eid)}" tabindex="0" data-tip="${esc(tip)}">
        <ha-icon icon="${hidden ? 'mdi:eye-off-outline' : 'mdi:eye-outline'}"></ha-icon>
      </div>
    </div>`;
}

// Delegated tooltip system, standing in for the native title="" attribute everywhere on a
// card (native tooltips have a long browser-controlled delay and are unreliable on touch).
// Bound once per shadow root via a WeakSet guard, rather than an instance flag the caller
// has to manage, so either card can call this unconditionally from its own _renderShell().
const _tooltipBoundRoots = new WeakSet();
export function attachTooltip(shadowRoot, opts = {}) {
  if (!shadowRoot || _tooltipBoundRoots.has(shadowRoot)) return;
  _tooltipBoundRoots.add(shadowRoot);
  const popupClass = opts.popupClass || 'tt-pop';
  const triggerAttr = opts.triggerAttr || 'data-tip';
  const cardSelector = opts.cardSelector || '.card';
  const delayMs = opts.delayMs ?? 150;
  const root = shadowRoot;
  let timer = null;
  let shownFor = null;

  const place = (el) => {
    const card = root.querySelector(cardSelector);
    const pop = root.querySelector(`.${popupClass}`);
    if (!card || !pop) return;
    const er = el.getBoundingClientRect();
    const cr = card.getBoundingClientRect();
    const anchorX = er.left - cr.left + er.width / 2;
    pop.style.left = `${anchorX}px`;
    pop.style.top = `${er.top - cr.top}px`;
    pop.classList.add('show');
    requestAnimationFrame(() => {
      const pw = pop.offsetWidth;
      const half = pw / 2;
      let left = anchorX;
      if (left - half < 4) left = 4 + half;
      if (left + half > cr.width - 4) left = cr.width - 4 - half;
      pop.style.left = `${left}px`;
    });
  };
  const show = (el) => {
    const text = el.getAttribute(triggerAttr);
    const pop = root.querySelector(`.${popupClass}`);
    if (!text || !pop) return;
    pop.textContent = text;
    shownFor = el;
    place(el);
  };
  const hide = (el) => {
    if (el && shownFor !== el) return;
    shownFor = null;
    const pop = root.querySelector(`.${popupClass}`);
    if (pop) pop.classList.remove('show');
  };
  root.addEventListener('mouseover', (e) => {
    const el = e.target.closest(`[${triggerAttr}]`);
    if (!el || el === shownFor) return;
    clearTimeout(timer);
    timer = setTimeout(() => show(el), delayMs);
  });
  root.addEventListener('mouseout', (e) => {
    const el = e.target.closest(`[${triggerAttr}]`);
    if (!el) return;
    clearTimeout(timer);
    hide(el);
  });
  // Keyboard tab-focus and touch (many mobile browsers focus a tapped control before
  // firing its click) — shown immediately, no delay.
  root.addEventListener('focusin', (e) => {
    const el = e.target.closest(`[${triggerAttr}]`);
    if (!el) return;
    clearTimeout(timer);
    show(el);
  });
  root.addEventListener('focusout', (e) => {
    const el = e.target.closest(`[${triggerAttr}]`);
    if (el) hide(el);
  });
}

// Shared inner CSS (no <style> wrapper) — imported by both the chart-card base class
// and the standalone advisory-status card so both look consistent without depending on
// class inheritance to share styling.
export const STYLE = `
  :host {
    --surface: var(--card-background-color);
    --plane: var(--secondary-background-color);
    --ink: var(--primary-text-color);
    --ink2: var(--secondary-text-color);
    --muted: var(--disabled-text-color, var(--secondary-text-color));
    --grid: var(--divider-color);
    --axis: var(--divider-color);
    --border: var(--divider-color);
    /* primary-text-color tracks light/dark theme (near-black on light, near-white on
       dark) so the "now" divider always contrasts against the card surface, unlike
       --axis/--divider-color which is a subtle gray that barely reads in either theme. */
    --now-line: var(--primary-text-color);
    --predicted:#2563eb; --actual:#ea580c; --charge:#2563eb; --discharge:#ea580c;
    --idle:#94918a; --fit:rgba(245,158,11,.20); --good:#059669;
    /* solar/gridflow/battery are shared with the Power Flow card's --c-solar/--c-grid/
       --c-battery (grid-lens-powerflow-card.js) so the same flow reads as the same
       colour across both cards. Re-validated as a set (solar/load/gridflow/battery,
       OKLab CVD deltaE, dataviz skill's validate_palette.js, --pairs all): all checks
       pass in light mode; dark mode passes CVD separation and the normal-vision floor
       (only the lightness-band guideline sits outside range, same as the pre-existing
       defer/battery/grid dark hues below — not a distinguishability issue). --buy/--sell
       are for the Price chart's import/export *rate* lines only (two genuinely separate
       rates, not a flow) — the power chart plots one signed net --gridflow line instead. */
    /* --load is a neutral ink (black / near-white by theme), NOT a hue — user request
       2026-07-30: the aggregate-load line's old pink-red (#db2777) clashed with the EV
       charger's --defer1 red on the power chart. A neutral is maximally distinct from
       every categorical hue, so it sits outside the validated hue rotation by design
       (same reasoning as --hotwater/--idle). No cross-card drift: the powerflow card
       has no load hue token (its Home node isn't hue-coded). */
    --solar:#9c8208; --load:#000000; --gridflow:#8b7cf6; --battery:#22c55e;
    --buy:#e11d48; --sell:#0d9488; --cum:#2563eb;
    /* defer1-4 and hotwater are the SAME hex values as the Power Flow card's own
       --c-def1-4/--c-hotwater (grid-lens-powerflow-card.js), so a device reads as the same
       colour whether you're looking at its icon on the flow diagram or its dashed line here
       — validated together via the dataviz skill (validate_palette.js, against
       solar/load/gridflow/battery, adjacent pairs): all checks pass except --hotwater's
       chroma floor (it's a deliberately desaturated "pulled out of rotation" neutral, same
       exception already relied on by --idle above — legend + tooltip name labels carry the
       identity, not colour alone). */
    /* defer3/defer4 re-picked 2026-08-30 (dataviz skill's validate_palette.js, OKLab CVD
       deltaE, --pairs all against solar/gridflow/battery/soc/free-spill/free-import/
       defer1/defer2): the old #7c3aed (defer3) sat 13.8 ΔE from --gridflow's #8b7cf6 —
       both purples, normal-vision floor requires >=15 — and #ca8a04 (defer4) sat 8.2 ΔE
       from --solar's #9c8208 (both olive/gold), a near-duplicate on a chart that draws
       both simultaneously. New values clear the 15 floor against every other series on
       this chart with margin (defer3 vs soc 19.8, defer4 vs gridflow 28.0 — see
       GRIDLENS_CHECKLIST.md). Known accepted gap: --defer1 vs --solar only clears 23.0
       normal-vision but fails the deuteranopia floor (ΔE4.1 protan/deutan) — pre-existing,
       shared with the Power Flow card's --c-def1, so not repointed here; mitigated by the
       legend's text labels + hover tooltips (color is never the only cue for identity).
       Same reasoning for --defer2 vs --soc (ΔE12.1, below the 15 floor but not a
       duplicate) — --soc has its own right-axis, dashed forecast line and axis-coloured
       ticks, a second independent disambiguator beyond just the legend text. */
    --defer1:#e11d48; --defer2:#0d9488; --defer3:#1132d4; --defer4:#8b046e;
    --hotwater:#94a3b8;
  }
  :host(.dark) {
    --predicted:#60a5fa; --actual:#fb923c; --charge:#60a5fa; --discharge:#fb923c;
    --fit:rgba(251,191,36,.22); --good:#10b981;
    --solar:#b8960a; --load:#f1f5f9; --gridflow:#a78bfa; --battery:#4ade80;
    --buy:#fb7185; --sell:#2dd4bf; --cum:#60a5fa;
    /* defer3/defer4 re-picked 2026-08-30, same exercise as light mode above (old
       #8b5cf6/#facc15 sat too close to --gridflow/--solar respectively). New values
       validated the same way; --defer1-vs-solar and --defer2-vs-soc carry the same
       accepted, documented gap as light mode (pre-existing/cross-card, mitigated by
       legend text + soc's own right-axis treatment). */
    --defer1:#fb7185; --defer2:#2dd4bf; --defer3:#6d57db; --defer4:#c32285;
    /* Re-picked 2026-09-30: the old #cbd5e1 sat ΔE 10.0 (normal vision, validate_palette.js)
       from --load's dark-mode #f1f5f9 — both deliberately-desaturated neutrals pulled out
       of the hue rotation, so nothing here was ever comparing them against EACH OTHER, only
       against the categorical hues. That pairing only started to matter once a separate bug
       (--load's dark-mode value never actually applying — see detectDark()) got fixed and
       --load started rendering its real near-white instead of always-black. Reused the
       LIGHT-mode value here instead of picking a new dark-specific one: a medium slate reads
       fine on both a light and a dark surface (unlike solar/battery/etc, which genuinely
       need brighter dark-mode variants for contrast), so there's no need to maintain a
       separate value at all. Re-validated against the full dark-mode set (--pairs all):
       clears every existing pair with room, and the palette's worst-case pairs are
       unchanged from before this edit (defer2-vs-battery ΔE9.6, pre-existing/accepted). */
    --hotwater:#94a3b8;
  }
  .card { background:var(--surface); border:1px solid var(--border); border-radius:14px;
          padding:16px 18px; font-family:system-ui,-apple-system,"Segoe UI",sans-serif;
          color:var(--ink); }
  .hd { display:flex; align-items:baseline; justify-content:space-between; gap:10px; flex-wrap:wrap; }
  .title { font-size:15px; font-weight:650; letter-spacing:.2px; }
  .sub { font-size:12px; color:var(--ink2); }
  .badge { font-size:11px; font-weight:650; padding:2px 8px; border-radius:20px;
           border:1px solid var(--border); color:var(--ink2); }
  .badge.ok { color:var(--good); border-color:color-mix(in srgb,var(--good) 40%,transparent); }
  .badge.stale { color:var(--solar); border-color:color-mix(in srgb,var(--solar) 45%,transparent); }
  /* Optimizer-running cue (see AdvisoryCoordinator.is_optimizing) — a plain pulsing dot,
     not a spinner, so it reads at a glance without implying indeterminate progress. */
  @keyframes gl-optimizing-pulse { 0%,100% { opacity:1; } 50% { opacity:.25; } }
  .opt-dot { width:7px; height:7px; border-radius:50%; background:var(--good); flex:none;
             animation: gl-optimizing-pulse 1.1s ease-in-out infinite; }
  .sec { margin-top:14px; }
  .sec h4 { margin:0 0 4px; font-size:12px; font-weight:600; color:var(--ink2); }
  .legend { display:flex; gap:14px; font-size:11px; color:var(--ink2); margin:2px 0 6px; flex-wrap:wrap; }
  .legend i { display:inline-block; width:16px; height:0; vertical-align:middle; margin-right:5px; }
  .swatch { display:inline-block; width:10px; height:10px; border-radius:2px; vertical-align:middle; margin-right:5px; }
  svg { width:100%; height:auto; display:block; overflow:visible; }
  .charts { position:relative; }
  .chart-svg { cursor:crosshair; }
  .xtip { position:absolute; pointer-events:none; background:var(--surface); color:var(--ink);
          border:1px solid var(--border); border-radius:9px; padding:7px 10px; font-size:11px;
          line-height:1.55; box-shadow:0 6px 18px rgba(0,0,0,.24); white-space:nowrap;
          opacity:0; transition:opacity .08s; z-index:6; }
  .xtip .k { color:var(--muted); }
  .modeline { list-style:none; margin:6px 0 0; padding:0; display:flex; flex-direction:column; gap:8px; }
  .modeline li { display:flex; flex-direction:column; gap:2px; font-size:12.5px; color:var(--ink); }
  .modeline .row { display:flex; align-items:baseline; gap:7px; }
  .modeline .dot { width:8px; height:8px; border-radius:50%; flex:0 0 auto; align-self:center; }
  .modeline .t { font-variant-numeric:tabular-nums; font-weight:650; color:var(--ink2); min-width:38px; white-space:nowrap; }
  .modeline .arrow { color:var(--muted); }
  .modeline .m { font-weight:550; }
  .modeline .reason { font-size:11px; color:var(--muted); padding-left:15px; line-height:1.35; }
  .note { font-size:11px; color:var(--muted); margin-top:8px; line-height:1.4; }
  .waiting { padding:26px 8px; text-align:center; color:var(--ink2); font-size:13px; }
  .view-btn { transition:all 0.15s ease; font-weight:600; cursor:pointer; }
  .view-btn:hover { background:color-mix(in srgb, var(--ink) 8%, transparent); }
  .view-btn.active { background:var(--surface); color:var(--good); }
  /* Zoom slider lives in the static shell (_renderShell(), not _toggleHtml()) so the
     frequent hass-driven repaints that redraw .toggle-wrap never recreate this element —
     recreating a <input type=range> mid-drag drops the native drag/mouse-capture state
     and makes dragging feel broken. See GridLensChartCardBase._wireZoomSlider(). */
  .zoom-row { display:flex; align-items:center; gap:8px; margin:6px 0 2px; }
  .zoom-row .zoom-caption { font-size:11px; color:var(--muted); flex:none; }
  .zoom-slider { flex:1 1 auto; min-width:60px; accent-color:var(--good); cursor:pointer; }
  .zoom-label { font-size:11px; color:var(--ink2); font-weight:600; flex:none; min-width:28px; text-align:right; }
`;

// hass.themes.darkMode reflects the user's own light/dark TOGGLE, not necessarily
// what the active theme actually renders — a theme with no `modes: {light, dark}`
// declaration (several community theme packages, including some variants shipped
// as separate flat theme files rather than one theme with a dark sub-mode) has
// nothing for that toggle to switch, so the flag can read `false` while the theme's
// own single palette is a dark charcoal/graphite surface regardless. That mismatch
// showed up concretely 2026-09-29: --load (deliberately a light/dark-flipping
// neutral ink, #000000 vs #f1f5f9 — see its definition in STYLE above) rendered
// solid black on a dark dashboard, because the `.dark` host class this file (and
// every other card below) toggles off hass.themes.darkMode never got set even
// though the card's own background was clearly dark. Cross-checking the ACTUAL
// computed text color catches that case: HA always exposes --rgb-primary-text-color
// (light text on a dark surface, dark text on a light one) regardless of whether
// the active theme declared itself dark-mode-aware, so it reflects reality even
// when the flag doesn't. Falls back to the flag only if the computed style can't
// be read at all (e.g. called before the element is attached to the document).
export function detectDark(el, hass) {
  const flag = !!(hass && hass.themes && hass.themes.darkMode);
  try {
    const cs = getComputedStyle(el);
    const raw = (cs.getPropertyValue('--rgb-primary-text-color') || '').trim();
    let rgb = null;
    if (raw) {
      const parts = raw.split(',').map((n) => parseFloat(n));
      if (parts.length === 3 && parts.every((n) => !isNaN(n))) rgb = parts;
    }
    if (!rgb) {
      const txt = (cs.getPropertyValue('--primary-text-color') || '').trim();
      const hex = /^#([0-9a-f]{6})$/i.exec(txt);
      if (hex) rgb = [0, 2, 4].map((i) => parseInt(hex[1].substr(i, 2), 16));
      else {
        const fn = /rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)/i.exec(txt);
        if (fn) rgb = [+fn[1], +fn[2], +fn[3]];
      }
    }
    if (rgb) {
      const lum = (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) / 255;
      return lum > 0.5; // light TEXT implies a dark surface
    }
  } catch (e) { /* getComputedStyle unavailable — fall back to the flag below */ }
  return flag;
}

// ---------------------------------------------------------------- base class

// Shared plumbing for the 5 standalone chart cards. Subclasses implement:
//   get title()            -> string
//   _legendHtml()           -> string
//   _chartSvg()              -> string (must include a `.chart-svg` root and,
//                                        if it wants a crosshair, an `.xhair` line)
//   _tooltipHtml(bestMs, best, isHistory)  -> string | falsy (optional; falsy = no
//                                              floating tooltip, just the crosshair line)
//   get wantsSocHistory()    -> boolean (default false)
//   get wantsEnergyHistory() -> boolean (default false)
export class GridLensChartCardBase extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = {};
    this._hass = null;
    this._traj = null;
    this._summary = {};
    this._actual = [];
    this._actualDeviceSoc = [];
    this._lastFetch = 0;
    this._sig = '';
    this._actualEnergy = { solar: [], load: [], grid: [], battery: [], defer: [] };
    this._deferNames = [];
    this._deferMaxKw = [];
    this._deferSensorIds = [];
    this._viewMode = 'today';
    // Defaults to the last ZOOM_STOPS entry (null half-span = "All" = no clamp), so a
    // card that never touches the slider behaves exactly as before this feature existed.
    this._zoomIdx = ZOOM_STOPS.length - 1;
    this._dark = false;
  }

  get wantsSocHistory() { return false; }
  get wantsEnergyHistory() { return false; }

  // When true, the crosshair reads the measured overlay at the exact hovered time for
  // anything at or before "now" — including the elapsed part of the current 30-min slot —
  // instead of snapping back to the last trajectory slot boundary. Only sensible for a
  // card that actually draws a continuous measured series (the power chart); the price /
  // cash / dispatch charts are genuinely per-slot and keep snapping.
  get continuousMeasuredPast() { return false; }

  // True for a chart that passes opts.rightAxis to multiLineChart (currently only the
  // power chart's SOC axis), which widens the right margin to RIGHT_AXIS_MR instead of
  // the default GMR. _xOf() and _wireCrosshair()'s move() must use that SAME widened
  // margin for their mouse-x <-> time conversion, or the hovered pixel and the
  // crosshair/tooltip's reported time drift apart the further right you hover — found
  // 2026-10-02: hovering mid-chart on the power chart showed a tooltip time ~20min
  // earlier than the crosshair's actual x position, which read as a bogus SOC value
  // when checked against the curve's own (correctly-drawn) height.
  get hasRightAxis() { return false; }

  // Hook for a wantsEnergyHistory subclass to name its deferrable devices' real power
  // sensors: { [sensor_id]: power_entity }, keyed by the device's configured energy
  // entity_id (matches _deferSensorIds, not _deferNames — see that field's comment).
  // Default = none (no deferrable devices configured, or this chart doesn't care about
  // them) — _fetchActual() below fetches nothing extra and _actualEnergy.defer stays empty.
  _deferPowerEntities() { return {}; }

  // Hook for a wantsSocHistory subclass to name each deferrable device's own battery/EV
  // SOC sensor: { [sensor_id]: soc_entity }, keyed by the device's configured energy
  // entity_id (matches _deferSensorIds, same join key as _deferPowerEntities()). Default
  // = none — _fetchActual() fetches no per-device SOC history and _actualDeviceSoc stays [].
  _deferSocEntities() { return {}; }

  setConfig(config) {
    if (!config || !config.entity) throw new Error('Define "entity" (the planned_dispatch sensor)');
    this._config = Object.assign({
      soc_entity: 'sensor.sigen_0_plant_battery_soc',
      solar_power_entity: 'sensor.sigen_0_total_pv_power',
      load_power_entity: 'sensor.sigen_0_general_load_power',
      grid_power_entity: 'sensor.sigen_plant_grid_sensor_active_power',
      battery_power_entity: 'sensor.sigen_0_plant_battery_power',
    }, config);
    this._sig = '';
    this._renderShell();
  }

  getCardSize() { return 4; }

  set hass(hass) {
    this._hass = hass;
    const dark = detectDark(this, hass);
    if (dark !== this._dark) { this._dark = dark; this.classList.toggle('dark', dark); }

    const st = hass.states[this._config.entity];
    if (!st) { this._summary = { status: 'unknown' }; this._traj = null; this._paint(); return; }

    const a = st.attributes || {};
    this._traj = Array.isArray(a.trajectory) ? a.trajectory : null;
    this._deferNames = Array.isArray(a.deferrable_names) ? a.deferrable_names : [];
    this._deferMaxKw = Array.isArray(a.deferrable_max_kw) ? a.deferrable_max_kw : [];
    // Per-device SOC-ceiling status (day 0) — one entry per deferrable load with an SOC
    // model; carries soc_limited / unmet_kwh / target_percent for the power chart's
    // ceiling line and the Load Control card's SOC-limited chip. Empty on installs with
    // no SOC-tracked load.
    this._evSocStatus = Array.isArray(a.ev_soc_status) ? a.ev_soc_status : [];
    // Join key for matching a trajectory device slot to its real power sensor — see
    // _deferPowerEntities() in grid-lens-power-chart-card.js. Not the same string as
    // deferrable_names (that's a display label; this is the configured energy entity_id).
    this._deferSensorIds = Array.isArray(a.deferrable_sensor_ids) ? a.deferrable_sensor_ids : [];

    this._summary = {
      status: a.status || st.state,
      plan_name: a.plan_name,
      reason: a.reason,
      restored: a.restored === true,
    };

    const wantsHistory = this.wantsSocHistory || this.wantsEnergyHistory;
    const socSt = hass.states[this._config.soc_entity];
    const curSoc = socSt ? parseFloat(socSt.state) : NaN;

    const now = Date.now();
    if (this._traj && wantsHistory && (now - this._lastFetch > 60000)) {
      this._lastFetch = now;
      this._fetchActual(hass, curSoc).catch(() => {});
    } else if (this.wantsSocHistory && !isNaN(curSoc)) {
      this._mergeNow(curSoc);
    }

    const sig = `${st.last_updated}|${curSoc}|${this._actual.length}`;
    if (sig !== this._sig) { this._sig = sig; this._paint(); }
  }

  async _fetchActual(hass, curSoc) {
    try {
      if (!this._traj || !this._traj.length) return;
      let start;
      if (this._viewMode === 'today') {
        const now = new Date();
        start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      } else {
        start = new Date(new Date(this._traj[0].start).getTime() - VIEW_BACK_MS);
      }
      const end = new Date();
      const c = this._config;
      const eids = [];
      const socDeferMap = this.wantsSocHistory ? (this._deferSocEntities() || {}) : {};
      if (this.wantsSocHistory) eids.push(c.soc_entity, ...Object.values(socDeferMap));
      const deferMap = this.wantsEnergyHistory ? (this._deferPowerEntities() || {}) : {};
      if (this.wantsEnergyHistory) eids.push(c.solar_power_entity, c.load_power_entity, c.grid_power_entity, c.battery_power_entity, ...Object.values(deferMap));
      const uniq = [...new Set(eids)].filter(Boolean);
      if (!uniq.length) return;
      const url = `history/period/${start.toISOString()}?filter_entity_id=${uniq.join(',')}` +
                  `&end_time=${encodeURIComponent(end.toISOString())}&minimal_response&significant_changes_only`;
      const res = await hass.callApi('GET', url);
      const byId = {};
      for (const arr of (res || [])) {
        if (arr && arr.length && arr[0].entity_id) byId[arr[0].entity_id] = arr;
      }
      if (this.wantsSocHistory) {
        const soc = this._series(byId[c.soc_entity]);
        if (!isNaN(curSoc)) soc.push({ t: end, v: curSoc });
        this._actual = ds(soc);
        // Per-device measured SOC, parallel to _deferSensorIds (same join key the forecast
        // per-device SOC curves use). A device with no configured SOC sensor contributes an
        // empty array and is simply not drawn. The sensor's current live state is appended
        // as the final point so the line reaches "now", exactly as the battery branch above.
        this._actualDeviceSoc = (this._deferSensorIds || []).map((sid) => {
          const eid = socDeferMap[sid];
          if (!eid || !byId[eid]) return [];
          const pts = this._series(byId[eid]);
          const liveSt = hass.states[eid];
          const liveV = liveSt ? parseFloat(liveSt.state) : NaN;
          if (!isNaN(liveV)) pts.push({ t: end, v: liveV });
          return ds(pts);
        });
      }
      if (this.wantsEnergyHistory) {
        const toKw = (eid) => {
          const s = hass.states[eid];
          return (s && s.attributes && s.attributes.unit_of_measurement === 'W') ? 0.001 : 1;
        };
        const fS = toKw(c.solar_power_entity), fL = toKw(c.load_power_entity), fG = toKw(c.grid_power_entity);
        const fB = toKw(c.battery_power_entity);
        // The history rows stop at whatever the sensor last recorded (and this fetch is
        // throttled to 60s), so on their own the measured lines fall short of the "now"
        // divider and the forecast line is all that's drawn there. Append the current live
        // state of each sensor as a point at `end`, exactly as the SOC branch above already
        // does with curSoc — the measured lines now reach "now". `unavailable`/`unknown` →
        // NaN → skipped, leaving that series history-only.
        const liveT = new Date();
        // Append the sensor's current live state (scaled to kW) as a point at `liveT`, so
        // the measured line reaches the "now" divider instead of stopping at the last
        // recorded history row. `unavailable`/`unknown` → NaN → skipped (series stays
        // history-only). `clamp` matches the per-series map below (solar/load floored at 0,
        // grid/battery signed).
        const withLive = (pts, eid, factor, clamp) => {
          const s = hass.states[eid];
          const v = s ? parseFloat(s.state) * factor : NaN;
          if (!isNaN(v)) pts.push({ t: liveT, v: clamp ? Math.max(0, v) : v });
          return pts;
        };
        const solarRaw = withLive(
          this._series(byId[c.solar_power_entity]).map(p => ({ t: p.t, v: Math.max(0, p.v * fS) })),
          c.solar_power_entity, fS, true);
        const loadRaw = withLive(
          this._series(byId[c.load_power_entity]).map(p => ({ t: p.t, v: Math.max(0, p.v * fL) })),
          c.load_power_entity, fL, true);
        const gridRaw = withLive(
          this._series(byId[c.grid_power_entity]).map(p => ({ t: p.t, v: p.v * fG })),
          c.grid_power_entity, fG, false);
        const battRaw = withLive(
          this._series(byId[c.battery_power_entity]).map(p => ({ t: p.t, v: p.v * fB })),
          c.battery_power_entity, fB, false);
        // Per-device deferrable actuals, same order as _deferNames/_deferSensorIds (so they
        // share the forecast dashed lines' colours) — joined on the device's sensor_id, not
        // its display name. deferrable_names now goes through the same resolve_device_name
        // priority as the `deferrable_loads` attribute's name, so they'll usually agree, but
        // a user renaming just one of the two entities is still possible — see
        // AdvisoryResult.deferrable_sensor_ids. Devices with no resolvable power sensor
        // contribute an empty series and are simply not drawn/subtracted.
        const deferRaw = (this._deferSensorIds || []).map(sid => {
          const eid = deferMap[sid];
          if (!eid || !byId[eid]) return [];
          const fD = toKw(eid);
          return withLive(
            this._series(byId[eid]).map(p => ({ t: p.t, v: Math.max(0, p.v * fD) })),
            eid, fD, true);
        });
        // peak: true — keep each downsample bucket's largest-magnitude sample too, so a
        // short real transient (e.g. a 4-minute 12 kW solar burst) survives rather than
        // collapsing to whatever its bucket ended on. Not applied to the deferrable series
        // (piecewise on/off already, and each is step-drawn).
        this._actualEnergy = {
          solar: ds(solarRaw, 160, { peak: true }),
          // "Load" here means the same thing the forecast side means by it — whole-home
          // load minus deferrable devices — so the two sides of "now" read consistently.
          load: ds(subtractStepSeries(loadRaw, deferRaw), 160, { peak: true }),
          // Signed, unsplit: >0 import, <0 export — one line instead of two, matching the
          // forecast side's net grid_kwh and the powerflow card's own sign convention.
          grid: ds(gridRaw, 160, { peak: true }),
          // Signed: >0 charging (into battery), <0 discharging (out), same convention as
          // the powerflow card's battery_power_entity reading.
          battery: ds(battRaw, 160, { peak: true }),
          defer: deferRaw.map(pts => ds(pts)),
        };
      }
      this._sig = '';
      this._paint();
    } catch (e) { /* history unavailable — forecast-only is fine */ }
  }

  _series(rows) {
    const pts = [];
    for (const r of (rows || [])) {
      const v = parseFloat(r.state);
      if (!isNaN(v)) pts.push({ t: new Date(r.last_changed || r.lu), v });
    }
    // history/period isn't guaranteed strictly ascending (late/backfilled recorder writes,
    // an entity swap mid-day) — an out-of-order row here draws as a visible backtrack/loop
    // in the plotted path, since downstream (ds(), smoothPath/stepPath) just walks array
    // order. _fetchGreedyBands() already sorts its own fetch for the same reason.
    pts.sort((a, b) => a.t - b.t);
    return pts;
  }

  _mergeNow(curSoc) {
    const end = new Date();
    if (this._actual.length && (end - this._actual[this._actual.length - 1].t) < 60000) return;
    this._actual = this._actual.concat([{ t: end, v: curSoc }]);
  }

  _timeScale() {
    const t = this._traj;
    const planStart = new Date(t[0].start).getTime();
    const step = t.length > 1 ? (new Date(t[1].start).getTime() - planStart) : 1800000;
    let t1 = new Date(t[t.length - 1].start).getTime() + step;

    let t0;
    if (this._viewMode === 'today') {
      const now = new Date();
      const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
      t0 = midnight;
      const endOfDay = midnight + 24 * 3600000;
      t1 = Math.min(t1, endOfDay);
    } else {
      t0 = planStart - VIEW_BACK_MS;
    }
    // Zoom slider: narrows [t0,t1] toward [now-half, now+half] — never widens past
    // whatever the Today/Horizon toggle already produced, so "All" (half == null) and a
    // slider dragged all the way out are exactly the same window. See ZOOM_STOPS' comment.
    const half = ZOOM_STOPS[this._zoomIdx];
    if (half != null) {
      const now = Date.now();
      t0 = Math.max(t0, now - half);
      t1 = Math.min(t1, now + half);
    }
    return { t0, t1, step, planStart };
  }

  _xOf(ms) {
    const { t0, t1 } = this._timeScale();
    const mr = this.hasRightAxis ? RIGHT_AXIS_MR : GMR;
    return GML + (ms - t0) / (t1 - t0) * (GW - GML - mr);
  }

  // Hook for a subclass to add card-specific CSS on top of the shared STYLE block
  // (e.g. a max-height cap) without every other chart card inheriting it too.
  get extraStyle() { return ''; }

  _renderShell() {
    this.shadowRoot.innerHTML = `
      <style>${STYLE}${this.extraStyle}</style>
      <div class="card">
        <div class="hd">
          <div class="title">${esc(this.title)}</div>
          <div class="toggle-wrap"></div>
        </div>
        <div class="zoom-row">
          <span class="zoom-caption">Zoom</span>
          <input type="range" class="zoom-slider" min="0" max="${ZOOM_STOPS.length - 1}" step="1" value="${this._zoomIdx}">
          <span class="zoom-label">${fmtZoomSpan(ZOOM_STOPS[this._zoomIdx])}</span>
        </div>
        <div class="body"></div>
      </div>
    `;
    this._wireZoomSlider();
  }

  // Wired exactly once per _renderShell() (itself only called from setConfig(), i.e. once
  // per card instance unless its config changes) — not re-wired every paint like
  // _wireViewToggle()/_wireCrosshair(), because the slider element itself must never be
  // recreated mid-drag. See STYLE's .zoom-row comment.
  _wireZoomSlider() {
    const slider = this.shadowRoot.querySelector('.zoom-slider');
    const label = this.shadowRoot.querySelector('.zoom-label');
    if (!slider || !label) return;
    slider.addEventListener('input', () => {
      this._zoomIdx = parseInt(slider.value, 10);
      label.textContent = fmtZoomSpan(ZOOM_STOPS[this._zoomIdx]);
      // Body only — repainting .toggle-wrap is unnecessary here and _paint() would be
      // harmless anyway (it never touches .zoom-row), but skipping it avoids rewiring the
      // Today/Horizon buttons on every slider tick for no reason.
      this._paintBody();
    });
  }

  _paint() {
    const toggleWrap = this.shadowRoot && this.shadowRoot.querySelector('.toggle-wrap');
    if (toggleWrap) {
      toggleWrap.innerHTML = this._toggleHtml();
      this._wireViewToggle();
    }
    this._paintBody();
  }

  _paintBody() {
    const body = this.shadowRoot && this.shadowRoot.querySelector('.body');
    if (!body) return;
    const s = this._summary || {};

    if (!this._traj || s.status !== 'ok') {
      body.innerHTML = `<div class="waiting">Advisory plan not available yet${s.reason ? '<br><span class="sub">' + esc(s.reason) + '</span>' : ''}</div>`;
      return;
    }

    body.innerHTML = `
      <div class="legend">${this._legendHtml()}</div>
      <div class="charts"><div class="xtip"></div>${this._chartSvg()}</div>
    `;
    this._wireCrosshair();
    // Optional per-subclass hook — only grid-lens-power-chart-card defines this today
    // (click-a-legend-name-to-isolate-its-series). innerHTML above wipes any previously
    // wired listeners, so this has to re-run every paint, same as _wireCrosshair.
    if (this._wireLegendToggle) this._wireLegendToggle();
  }

  _toggleHtml() {
    return `
      <div style="display:flex;gap:4px;padding:2px;background:var(--plane);border:1px solid var(--border);border-radius:6px">
        <button id="toggle-today" class="view-btn ${this._viewMode === 'today' ? 'active' : ''}" style="padding:4px 10px;border:none;background:transparent;color:var(--ink);cursor:pointer;font-size:11px;border-radius:4px">Today</button>
        <button id="toggle-horizon" class="view-btn ${this._viewMode === 'horizon' ? 'active' : ''}" style="padding:4px 10px;border:none;background:transparent;color:var(--ink);cursor:pointer;font-size:11px;border-radius:4px">Full horizon</button>
      </div>`;
  }

  _wireViewToggle() {
    const todayBtn = this.shadowRoot.querySelector('#toggle-today');
    const horizonBtn = this.shadowRoot.querySelector('#toggle-horizon');
    if (!todayBtn || !horizonBtn) return;
    const switchTo = (mode) => {
      if (this._viewMode === mode) return;
      this._viewMode = mode;
      this._lastFetch = 0;
      this._sig = '';
      if (this._hass && (this.wantsSocHistory || this.wantsEnergyHistory)) {
        this._fetchActual(this._hass, parseFloat(this._hass.states[this._config.soc_entity]?.state ?? 'NaN')).catch(() => {});
      }
      this._paint();
    };
    todayBtn.addEventListener('click', () => switchTo('today'));
    horizonBtn.addEventListener('click', () => switchTo('horizon'));
  }

  _wireCrosshair() {
    const charts = this.shadowRoot.querySelector('.charts');
    if (!charts || !this._traj || !this._traj.length) return;
    const svg = this.shadowRoot.querySelector('.chart-svg');
    const xhair = this.shadowRoot.querySelector('.xhair');
    const tip = this.shadowRoot.querySelector('.xtip');
    if (!svg || !tip) return;

    const move = (ev) => {
      const { t0, t1 } = this._timeScale();
      const r = ev.currentTarget.getBoundingClientRect();
      const mr = this.hasRightAxis ? RIGHT_AXIS_MR : GMR;
      const frac = Math.max(0, Math.min(1,
        ((ev.clientX - r.left) / r.width * GW - GML) / (GW - GML - mr)));
      const ms = t0 + frac * (t1 - t0);
      const trajStart = new Date(this._traj[0].start).getTime();
      // Snap the crosshair to a 30-min trajectory slot only in the genuine future. Left of
      // "now" the plan has already been overtaken by measured data, so a card that draws
      // that data (continuousMeasuredPast) reads it at the exact hovered time rather than
      // quantising to trajStart — otherwise every hover inside the current slot reports the
      // slot-boundary value and "now" looks frozen until the next boundary.
      const histBoundary = this.continuousMeasuredPast ? Math.max(trajStart, Date.now()) : trajStart;
      const isHistory = ms < histBoundary;

      let bestMs, best = null;
      if (!isHistory) {
        best = this._traj[0];
        let bd = Infinity;
        for (const s of this._traj) { const d = Math.abs(new Date(s.start).getTime() - ms); if (d < bd) { bd = d; best = s; } }
        bestMs = new Date(best.start).getTime();
      } else {
        bestMs = ms;
      }

      const bx = this._xOf(bestMs);
      if (xhair) { xhair.setAttribute('x1', bx); xhair.setAttribute('x2', bx); xhair.setAttribute('opacity', '1'); }

      const html = this._tooltipHtml ? this._tooltipHtml(bestMs, best, isHistory) : null;
      if (html) {
        tip.innerHTML = html;
        const cr = charts.getBoundingClientRect();
        const flip = (ev.clientX - cr.left) > cr.width * 0.62;
        tip.style.left = (ev.clientX - cr.left) + 'px';
        tip.style.top = (ev.clientY - cr.top) + 'px';
        tip.style.transform = flip ? 'translate(calc(-100% - 14px), -50%)' : 'translate(14px, -50%)';
        tip.style.opacity = '1';
      } else {
        tip.style.opacity = '0';
      }
    };
    const leave = () => {
      if (xhair) xhair.setAttribute('opacity', '0');
      tip.style.opacity = '0';
    };

    svg.addEventListener('mousemove', move);
    charts.addEventListener('mouseleave', leave);
  }
}
