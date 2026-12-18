/*
 * Grid Lens Advisory Status Card
 * Header/status + the control-mode timeline (planned vs applied EMS mode) and
 * deferrable-load recommendations for sensor.<...>_planned_dispatch. Read-only
 * (advisory mode).
 *
 * The 5 forecast charts (SOC, dispatch, power, price, cash) that used to live
 * inside this card are now standalone cards — grid-lens-{soc,dispatch,power,
 * price,cash}-chart-card.js — so they can be placed/resized independently in a
 * `sections` dashboard view. This card no longer needs a Today/Horizon toggle
 * (the mode timeline always shows the full trajectory, unwindowed) or a
 * measured-history fetch (nothing here plots a "measured" overlay).
 *
 * Config:
 *   type: custom:grid-lens-advisory-card
 *   entity: sensor.roof_grid_lens_nsw_planned_dispatch     (required)
 *   control_switch_entity: switch.roof_grid_lens_nsw_battery_control (optional)
 *   grid_status_entity: sensor.<...>_on_off_grid_status    (optional; auto-discovered,
 *                                                          `none` hides the off-grid pill)
 *   compact: true                                          (optional)
 *   title: "Optimiser & Plan"                               (optional, compact mode only)
 *   layout_toggles:                                         (optional)
 *     - entity: switch.<...>_show_scene_power_flow
 *       label: Scene
 *     - entity: switch.<...>_show_classic_power_flow
 *       label: Classic
 *
 * `compact: true` renders only the header row (title, plan name/solver/last-run
 * time, status badge) and skips the mode timeline / deferrable-load sections below
 * it — a slim status bar for surfacing "when did the optimiser last run" on a page
 * that isn't the full Battery Plan view (e.g. at the top of the Power Flow page).
 *
 * The second header row (always on when a plan is loaded) carries a one-line buy/sell
 * readout ("Buy 22c/kWh · Sell 3c/kWh") — the rate in effect for the slot covering now,
 * read from the same `trajectory` attribute — alongside the battery status pill and the
 * two changelog tickers. Just the numbers; the rate *graph* is the standalone
 * `grid-lens-price-chart-card` (placed under the power chart on the Power Flow view).
 * Independent of `compact` — works in the full card too.
 *
 * `layout_toggles` adds a clickable on/off chip per entry to the header, toggling that
 * entity (any `switch.*` — nothing here is specific to the Power Flow layouts it was
 * built for). The chips are deliberately co-located with the plan status rather than
 * living on the cards they control, so "what am I looking at, and when was it computed"
 * reads as one bar. Independent of `compact` — works in the full card too.
 */
import {
  STYLE, esc, fmtTime, fmtDayHour, modeLabel, MODE_COLORS, execMode, reasonFor, deferColorFor,
  fmtC, resolveDeferrableLoads, resolveDailyTargetMasterEid, resolveDailyTargetEidFor,
  resolveBoostEidFor, resolveChargeTargetPercentEidFor, resolveSolarForecastEid, solarSummary,
  fmtKwh, clampTargetPct, fetchDailyAverageKwh, resolveLoadControlRows, fetchDailyHistory,
  averageFromDays, estimatorFor, boostCeiling, socCapFor, friendlyNote, greedyLine,
  modulationLine, socCapHtml, acCeilingHtml, sparklineHtml, estimatorToggleHtml, estimatorPanelHtml,
  controlHtml, greedyButtonsHtml, boostInputHtml, visibilityToggleHtml, currentReadoutHtml,
  minSocInputHtml, minSocPercent,
  maxCurrentHtml, attachTooltip, detectDark,
} from './grid-lens-chart-common.js?v=20261218e';

const DAILY_TARGET_HISTORY_REFRESH_MS = 15 * 60000;
// Minimum time the optimizing dot stays visible once triggered, regardless of how
// quickly the underlying run actually finishes — see the constructor's _optDotUntil.
const OPT_DOT_MIN_MS = 900;
// How long a Daily Target slider's locally-set value stays authoritative over
// whatever hass.states currently holds — see _dtResolvePct(). Just long enough to
// cover a normal number.set_value round-trip; if the entity still hasn't confirmed
// after this, something's actually wrong (offline, service failed) and showing the
// real state again is more honest than a stuck local value.
const DT_PIN_MAX_AGE_MS = 15000;
// Off-grid detection (see _resolveGridStatusEntity). Separators vary by integration:
// "Off Grid (auto)", "off_grid_auto", "off-grid", "offgrid".
const OFF_GRID_RE = /off[\s_-]?grid/i;
const ON_GRID_RE = /on[\s_-]?grid/i;
const GRID_BINARY_RE = /grid_(status|connect)/i;
// "What's new" ticker (second header row): how long each changelog entry stays up, and
// how often the list is re-requested from the integration's proxy.
const CL_ROTATE_MS = 7000;
const CL_REFRESH_MS = 60 * 60000;
const CL_FEEDS = {
  app: { label: "What's new", icon: 'mdi:creation', popTitle: "What's new in Grid Lens",
         tip: 'Recent Grid Lens changes — click for the full list' },
  plans: { label: 'Plan updates', icon: 'mdi:file-document-refresh-outline',
           popTitle: 'Plan data updates for your state',
           tip: 'Recent changes to the plans Grid Lens compares — click for the full list' },
};
const CL_PLAN_TYPE_LABELS = {
  added: 'New', corrected: 'Rates', verified: 'Verified', flagged: 'Flagged', removed: 'Removed',
};

class GridLensAdvisoryCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = {};
    this._hass = null;
    this._traj = null;
    this._summary = {};
    this._deferNames = [];
    this._deferMaxKw = [];
    this._applied = null;
    this._sig = '';
    this._dark = false;
    // Minimum-dwell for the optimizing dot (see _paint's showOptDot) — on a fast
    // install the LP solve can finish in well under 200ms, faster than a human can
    // register a flash. Forces the dot to stay visible for OPT_DOT_MIN_MS from
    // whenever it last turned true, even after is_optimizing itself has already
    // flipped back to false, via a one-shot setTimeout repaint (see set hass() below).
    this._optDotUntil = 0;
    this._optHideTimer = null;
    // Daily Target (FEATURES.md §9b) — relocated here 2026-09-22 from its own standalone
    // card so the solar forecast + master slider are visible on the Power Flow page
    // without a trip to Settings; the per-device sliders live behind the expander below
    // so the collapsed header stays a genuinely "slim status bar" (this card's original
    // job). Local-only UI state — never part of the hass-diffing signature, and never
    // reset on repaint (only on setConfig, matching _expandedEstimator's convention in
    // grid-lens-load-control-card.js).
    this._dtExpanded = false;
    this._dtDevices = [];
    this._dtMasterEid = null;
    this._dtSolarEid = null;
    this._dtHistoryCache = {};
    this._dtHistoryPending = new Set();
    // Load control (FEATURES.md §6/§6a) — merged into this same per-device expander
    // 2026-09-24 from the formerly Settings-only grid-lens-load-control-card.js, so a
    // device's Today Boost/Greedy/On-Off controls don't have to live on two different
    // pages. Separate cache from _dtHistoryCache above (that one stores a single average
    // number for the %-slider readout; this one stores the day-by-day series the
    // sparkline needs — different shape, kept in its own object rather than one cache
    // guessing which shape a given entry is). _dtExpandedEstimator mirrors
    // grid-lens-load-control-card.js's own `_expandedEstimator` — local-only UI state,
    // never part of `dtSig`, never reset on repaint.
    this._dtSparkCache = {};
    this._dtSparkPending = new Set();
    this._dtExpandedEstimator = new Set();
    // Local-override state for the Daily Target sliders (drag-then-release "snaps
    // back" bug, found 2026-09-25): _paint() rebuilds .body's innerHTML on almost
    // any unrelated hass change (a per-minute solar tick, another device's estimator
    // sample, etc.), which both destroys the <input type=range> mid-drag AND, after
    // release, can redraw the slider from a not-yet-confirmed stale hass.states value
    // before the number.set_value round-trip lands. _dtPinned holds the locally-set
    // value per target entity id until hass confirms it (see _dtResolvePct);
    // _dtDragEid names whichever slider is currently under a held pointer, so _paint()
    // can defer a mid-drag repaint instead of yanking the element out from under it.
    this._dtPinned = {};
    // Last value sent per slider entity — see _dtCommit (release can be committed from
    // both pointerup and the input's own `change`; this dedupes the pair).
    this._dtSent = {};
    this._dtDragEid = null;
    this._dtRepaintPending = false;
    this._dtPointerUpHandler = () => this._onDtSliderPointerUp();
    // Second header row (see _hd2Html). _statusSig lets the hass setter refresh just the
    // rates readout + status pills in place when nothing else in the header changed (the
    // rate and the battery pill both move every few seconds; rebuilding the whole header
    // that often would fight the sliders).
    this._statusSig = '';
    this._cl = { app: { entries: [], idx: 0 }, plans: { entries: [], idx: 0 } };
    this._clOpen = null;     // which feed's full list is open, if any
    this._clPopFeed = null;  // which feed the popup's current innerHTML was built for
    this._clPhase = 0;
    this._clFetchedAt = 0;
    this._clPending = false;
    this._clTimer = null;
    // Battery Control Override popover (2026-10-29) — anchored off the battery
    // status pill in the second header row, same floating-popup shape as .cl-pop
    // above. _battSel/_battMins are re-resolved every hass tick (see
    // _resolveBatteryOverrideEntities) rather than cached, matching
    // _resolveDeferLoads()'s own un-cached hass.states scan elsewhere in this
    // codebase — cheap relative to a repaint, and never goes stale across an
    // entity_id change.
    this._battPopOpen = false;
    this._battSel = null;
    this._battMins = null;
    this._battPowerW = null;
    this._battOutsideClickHandler = (ev) => this._onBattOutsideClick(ev);
    // Rate card popup (2026-11-11) — opened by the buy/sell readout in the second
    // header row. _planRates is the dispatch sensor's `plan_rates` attribute, re-read
    // on every hass tick like everything else about that sensor.
    this._ratesPopOpen = false;
    this._planRates = null;
    this._ratesOutsideClickHandler = (ev) => this._onRatesOutsideClick(ev);
  }

  connectedCallback() {
    window.addEventListener('pointerup', this._dtPointerUpHandler);
    window.addEventListener('pointercancel', this._dtPointerUpHandler);
    window.addEventListener('click', this._battOutsideClickHandler, true);
    window.addEventListener('click', this._ratesOutsideClickHandler, true);
    if (!this._clTimer) this._clTimer = setInterval(() => this._clTick(), CL_ROTATE_MS / 2);
  }

  disconnectedCallback() {
    window.removeEventListener('pointerup', this._dtPointerUpHandler);
    window.removeEventListener('pointercancel', this._dtPointerUpHandler);
    window.removeEventListener('click', this._battOutsideClickHandler, true);
    window.removeEventListener('click', this._ratesOutsideClickHandler, true);
    if (this._clTimer) { clearInterval(this._clTimer); this._clTimer = null; }
  }

  setConfig(config) {
    if (!config || !config.entity) throw new Error('Define "entity" (the planned_dispatch sensor)');
    this._config = Object.assign({
      control_switch_entity: 'switch.roof_grid_lens_nsw_battery_control',
    }, config);
    this._sig = '';
    this._applied = null;
    this._renderShell();
  }

  getCardSize() {
    if (!this._config.compact) return 3;
    if (!this._dtExpanded) return 2;
    // The expanded panel now carries the merged load-control row content too (sparkline,
    // boost, greedy, control segment, and an estimator debug panel per open row) —
    // Home Assistant's masonry/sections layout only takes this as an approximate hint,
    // and the exact constants here may need visual tuning once seen in a browser.
    const rows = (this._dtRows || []).length;
    const openEstimators = this._dtExpandedEstimator ? this._dtExpandedEstimator.size : 0;
    return Math.max(3, rows + 2 + openEstimators);
  }

  set hass(hass) {
    this._hass = hass;
    const dark = detectDark(this, hass);
    if (dark !== this._dark) { this._dark = dark; this.classList.toggle('dark', dark); }
    this._clFetch();

    // Daily Target resolution — independent of the dispatch sensor below, so it still
    // works even in the (unlikely) case that sensor is unavailable.
    this._dtDevices = resolveDeferrableLoads(hass);
    this._dtPollHistory(this._dtDevices);
    this._dtPollSparkline(this._dtDevices);
    this._dtMasterEid = resolveDailyTargetMasterEid(hass);
    this._dtSolarEid = resolveSolarForecastEid(hass, this._config.solar_forecast_entity);
    const loadControlRows = resolveLoadControlRows(hass, this._dtDevices);
    const dtRows = this._dtDevices.map((d, i) => ({
      device: d,
      targetEid: resolveDailyTargetEidFor(hass, d.energy_entity),
      boostEid: resolveBoostEidFor(hass, d.energy_entity),
      ctEid: resolveChargeTargetPercentEidFor(hass, d.energy_entity),
      ...loadControlRows[i],
    }));
    // Sorted by average daily consumption, descending (2026-09-24, user request) — see
    // the identical note in grid-lens-load-control-card.js's own hass setter for why this
    // diverges from every OTHER card reading `deferrable_loads` (Power Flow diagram, Power
    // Chart, this card's own `_deferNames`-ordered recommendations further down, etc.),
    // which all keep raw config order.
    this._sortByAvgDesc(dtRows, (e) => this._dtSparkCache[e]);
    this._dtRows = dtRows;
    const dtSolarSt = this._dtSolarEid && hass.states[this._dtSolarEid];
    const dtSig = [
      this._dtMasterEid && hass.states[this._dtMasterEid] ? hass.states[this._dtMasterEid].state : '',
      dtRows.map((r) => {
        const d = r.device;
        const t = r.targetEid && hass.states[r.targetEid];
        const b = r.boostEid && hass.states[r.boostEid];
        const c = r.ctEid && hass.states[r.ctEid];
        const ms = r.minSocEid && hass.states[r.minSocEid];
        // Load control fields — same set grid-lens-load-control-card.js's own `hass`
        // setter signature includes, ported verbatim so its merged row here repaints on
        // exactly the same state changes as the standalone card does.
        const ctl = r.controlEid && hass.states[r.controlEid];
        const sel = r.selEid && hass.states[r.selEid];
        const g = r.gEid && hass.states[r.gEid];
        const gs = r.gsEid && hass.states[r.gsEid];
        const gf = r.gfEid && hass.states[r.gfEid];
        const ceiling = boostCeiling(d);
        const isMod = d.control_type === 'modulating';
        const mc = isMod && r.maxCurEid ? hass.states[r.maxCurEid] : null;
        const sp = isMod && d.setpoint_entity ? hass.states[d.setpoint_entity] : null;
        const pw = isMod && d.power_entity ? hass.states[d.power_entity] : null;
        const est = estimatorFor(hass, d);
        const estA = est && est.attrs;
        const sc = socCapFor(hass, d.energy_entity);
        return [
          r.device.energy_entity,
          t ? `${t.state}|${(t.attributes || {}).is_override}` : '',
          b ? b.state : '',
          c ? c.state : '',
          ms ? ms.state : '',
          sc ? `${sc.day0_charge_kwh}|${sc.target_kwh}|${sc.max_percent}|${sc.initial_percent}` : '',
          ctl ? [ctl.state, (ctl.attributes || {}).note, (ctl.attributes || {}).greedy_reason,
                 (ctl.attributes || {}).greedy_blocked,
                 (ctl.attributes || {}).forecast_free_kwh,
                 (ctl.attributes || {}).forecast_ac_output_headroom_w,
                 (ctl.attributes || {}).modulation_source,
                 (ctl.attributes || {}).plugged_in].join('|') : '',
          sel ? sel.state : '',
          g ? g.state : '',
          gs ? gs.state : '',
          gf ? gf.state : '',
          ceiling == null ? '' : ceiling.toFixed(1),
          mc ? mc.state : '',
          sp ? sp.state : '',
          pw ? pw.state : '',
          estA ? `${estA.sample_count}|${estA.last_sample_at}|${estA.estimated_kw}|${est.state.state}` : '',
        ].join('~');
      }).join(','),
      // Minute-granularity tick so "today remaining" keeps drifting through the day even
      // between solar-sensor updates.
      dtSolarSt ? `${dtSolarSt.state}@${dtSolarSt.last_updated || ''}@${Math.floor(Date.now() / 60000)}` : '',
      this._dtExpanded ? 'x1' : 'x0',
    ].join('#');

    const st = hass.states[this._config.entity];
    if (!st) {
      this._summary = { status: 'unknown' };
      this._traj = null;
      const sig = `unknown|${dtSig}`;
      if (sig !== this._sig) { this._sig = sig; this._paint(); } else this._refreshStatus();
      return;
    }

    const a = st.attributes || {};
    this._traj = Array.isArray(a.trajectory) ? a.trajectory : null;
    this._planRates = (a.plan_rates && typeof a.plan_rates === 'object') ? a.plan_rates : null;
    this._deferNames = Array.isArray(a.deferrable_names) ? a.deferrable_names : [];
    this._deferMaxKw = Array.isArray(a.deferrable_max_kw) ? a.deferrable_max_kw : [];

    const switchSt = hass.states[this._config.control_switch_entity];
    if (switchSt) {
      const sa = switchSt.attributes || {};
      this._applied = {
        action: sa.applied_action || null,
        power_w: sa.applied_power_w || 0,
        at: sa.applied_at || null,
      };
    }

    this._summary = {
      status: a.status || st.state,
      plan_name: a.plan_name,
      solver: a.solver,
      // Set only when the solve was degraded — greedy fallback, or a constraint the
      // user asked for that had to be dropped/clamped. See _statusBadge().
      solver_note: a.solver_note || null,
      generated_at: a.generated_at,
      reason: a.reason,
      restored: a.restored === true,
      is_optimizing: a.is_optimizing === true,
    };

    // Extend the dot's forced-visible window every time we see is_optimizing true —
    // covers both the moment it starts AND (since the coordinator's own listener push
    // means we may see "true" more than once before "false" lands) a run that's still
    // going. A trailing setTimeout repaints once the window closes, so the dot goes
    // away on its own even though nothing else about hass has changed by then.
    if (this._summary.is_optimizing) {
      this._optDotUntil = Date.now() + OPT_DOT_MIN_MS;
      if (!this._optHideTimer) {
        this._optHideTimer = setTimeout(() => {
          this._optHideTimer = null;
          this._paint();
        }, OPT_DOT_MIN_MS + 20);
      }
    }

    // Toggle chips live in this card but reflect OTHER entities' state, so their states
    // have to be part of the repaint signature — otherwise flipping one wouldn't redraw
    // the chip until the dispatch sensor happened to update (up to a full plan interval).
    const toggleSig = this._layoutToggles()
      .map((t) => `${t.entity}=${hass.states[t.entity] ? hass.states[t.entity].state : '?'}`)
      .join(',');

    const sig = `${st.last_updated}|${switchSt ? switchSt.last_updated : ''}|${toggleSig}|${dtSig}`;
    if (sig !== this._sig) { this._sig = sig; this._paint(); return; }
    this._refreshStatus();
  }

  // In-place refresh of the rates readout + status pills only (see _statusSig in the
  // constructor). Falls back to a full repaint when the row has to appear or disappear.
  _refreshStatus() {
    const html = this._currentRatesHtml() + this._statusHtml();
    if (html === this._statusSig) return;
    const st = this.shadowRoot && this.shadowRoot.querySelector('.hd2 .st');
    if (st) { st.innerHTML = html; this._statusSig = html; } else this._paint();
    // The buy/sell button is inside .st, so an in-place refresh rebuilds it — re-anchor
    // the rate-card popup (and refresh its contents) against the new element rather
    // than leaving it pointing at a node that no longer exists.
    this._syncRatesPop();
  }

  // The header badge — the one at-a-glance "is Grid Lens actually working" signal on
  // the dashboard. It must NOT read OK when the plan did not come from a real
  // optimisation: `status === 'ok'` only means the coordinator produced a plan, and says
  // nothing about which solver produced it. A greedy-fallback plan models no deferrable
  // loads, no rate arbitrage and no SOC floor (battery_optimizer._greedy_optimize), and
  // on 2026-10-23 one ran for a whole morning behind a green OK badge while skipping a
  // 28c/kWh export window and buying grid power overnight to hold the battery at 87%.
  // The solver name was visible in the subtitle the entire time, which nobody reads when
  // the badge says OK — so the badge now carries it.
  _statusBadge() {
    const s = this._summary || {};
    if (s.restored) {
      return { cls: 'stale', text: 'LAST PLAN',
               tip: 'Showing the last good plan — a live one has not landed yet.' };
    }
    if (s.status !== 'ok') {
      return { cls: '', text: String(s.status || 'unknown').toUpperCase(),
               tip: s.reason || '' };
    }
    // Allowlist, not a blocklist of known fallbacks: battery_optimizer labels real
    // solves 'lp/scipy', 'lp/scipy-milp' or 'milp/cbc', and anything else ('greedy',
    // 'none', 'unknown', a label added later) is by definition not an optimisation.
    const solver = String(s.solver || '').toLowerCase();
    if (!(solver.startsWith('lp/') || solver.startsWith('milp/'))) {
      return { cls: 'bad', text: 'NOT OPTIMISED',
               tip: s.solver_note
                 || 'This plan came from the greedy fallback, not the optimiser. '
                    + 'Check the Home Assistant log for why the LP solve failed.' };
    }
    // An LP did run, but something the user asked for could not be honoured in full.
    if (s.solver_note) return { cls: 'stale', text: 'DEGRADED', tip: s.solver_note };
    return { cls: 'ok', text: 'OK', tip: `Optimised by ${s.solver}.` };
  }

  // Same lazy-fetch-and-cache pattern as grid-lens-load-control-card.js's own
  // _pollHistory/_fetchHistory (now shared via fetchDailyAverageKwh) — a stats query, not
  // part of live hass state, so it needs its own refresh timer rather than piggy-backing
  // on the hass tick.
  _dtPollHistory(devices) {
    for (const d of devices) {
      const eid = d.energy_entity;
      if (!eid || this._dtHistoryPending.has(eid)) continue;
      const cached = this._dtHistoryCache[eid];
      if (cached && Date.now() - cached.ts < DAILY_TARGET_HISTORY_REFRESH_MS) continue;
      this._dtHistoryPending.add(eid);
      fetchDailyAverageKwh(this._hass, eid).then((avgKwh) => {
        this._dtHistoryPending.delete(eid);
        this._dtHistoryCache[eid] = { ts: Date.now(), avgKwh };
        this._paint();
      });
    }
  }

  // Shared comparator for both the hass setter's own sort and _dtPollSparkline's re-sort
  // below — mirrors grid-lens-load-control-card.js's own `_sortByAvgDesc`.
  // `cacheFor(energyEntity)` returns that device's `{ days }` cache entry (or undefined).
  _sortByAvgDesc(rows, cacheFor) {
    rows.sort((a, b) => {
      const va = averageFromDays((cacheFor(a.device.energy_entity) || {}).days);
      const vb = averageFromDays((cacheFor(b.device.energy_entity) || {}).days);
      if (va == null && vb == null) return 0;
      if (va == null) return 1;
      if (vb == null) return -1;
      return vb - va;
    });
  }

  // Same pattern as _dtPollHistory above, but for the merged Today Boost sparkline's
  // day-by-day series (fetchDailyHistory) rather than a single average — a separate cache
  // because the two entries have different shapes ({avgKwh} vs {days}).
  _dtPollSparkline(devices) {
    for (const d of devices) {
      const eid = d.energy_entity;
      if (!eid || this._dtSparkPending.has(eid)) continue;
      const cached = this._dtSparkCache[eid];
      if (cached && Date.now() - cached.ts < DAILY_TARGET_HISTORY_REFRESH_MS) continue;
      this._dtSparkPending.add(eid);
      fetchDailyHistory(this._hass, eid).then((days) => {
        this._dtSparkPending.delete(eid);
        this._dtSparkCache[eid] = { ts: Date.now(), days };
        // Re-sort in place so a device's row jumps to its correct position the moment its
        // own average becomes known, rather than waiting for the next unrelated hass tick.
        if (this._dtRows) this._sortByAvgDesc(this._dtRows, (e) => this._dtSparkCache[e]);
        this._paint();
      });
    }
  }

  // Configured toggles, normalised and filtered to those naming an entity. Label falls
  // back to the entity's friendly name so a minimal `- entity: switch.x` still reads.
  _layoutToggles() {
    const raw = this._config.layout_toggles;
    if (!Array.isArray(raw)) return [];
    return raw
      .map((t) => (typeof t === 'string' ? { entity: t } : t))
      .filter((t) => t && t.entity);
  }

  _toggleChipsHtml() {
    const toggles = this._layoutToggles();
    if (!toggles.length || !this._hass) return '';
    const chips = toggles.map((t) => {
      const st = this._hass.states[t.entity];
      if (!st) return '';
      const on = String(st.state) === 'on';
      const label = t.label
        || (st.attributes && st.attributes.friendly_name)
        || t.entity;
      return `<button class="chip${on ? ' on' : ''}" type="button"
        data-toggle-entity="${esc(t.entity)}"
        role="switch" aria-checked="${on}"
        title="${on ? 'Showing' : 'Hidden'} — click to toggle">
        <span class="chip-dot"></span>${esc(label)}</button>`;
    }).join('');
    return chips ? `<div class="chips">${chips}</div>` : '';
  }

  _onChipClick(ev) {
    const btn = ev.target && ev.target.closest && ev.target.closest('[data-toggle-entity]');
    if (!btn || !this._hass) return;
    ev.stopPropagation();
    const entity_id = btn.getAttribute('data-toggle-entity');
    // Optimistic paint so the chip responds instantly; the real state arrives via the
    // hass update that follows and re-paints from the entity's actual state.
    btn.classList.toggle('on');
    this._hass.callService('switch', 'toggle', { entity_id });
  }

  // Trajectory slot duration (ms) — the only piece of _timeScale() this card still
  // needs (for execMode()'s implied-grid-charge-power fallback calc).
  _stepMs() {
    const t = this._traj;
    if (!t || t.length < 2) return 1800000;
    return new Date(t[1].start).getTime() - new Date(t[0].start).getTime();
  }

  // The trajectory slot covering now — the rate the plan is pricing against this
  // instant (the LP's own planned rate schedule, not a raw retailer feed; see
  // CLAUDE.md "Canonical live/planned price data"). Trajectory rows are chronological,
  // so this is the last row that has already started.
  _currentSlot() {
    const t = this._traj;
    if (!t || !t.length) return null;
    const nowMs = Date.now();
    let cur = null;
    for (const row of t) {
      if (new Date(row.start).getTime() <= nowMs) cur = row; else break;
    }
    return cur || t[0];
  }

  // When the buy (or sell) rate next changes, as an ISO start, or null if it holds
  // for the whole remaining trajectory. Drives the "until HH:MM" hint in the popup's
  // now-strip — the one thing the rate card itself cannot say, since a tier's mask
  // describes today's structure and the trajectory is what the optimiser is pricing.
  _nextRateChange(key) {
    const t = this._traj;
    const cur = this._currentSlot();
    if (!t || !cur) return null;
    const nowMs = Date.now();
    for (const row of t) {
      if (new Date(row.start).getTime() <= nowMs) continue;
      if (row[key] !== cur[key]) return row.start;
    }
    return null;
  }

  // One-line buy/sell readout for the slot covering now. Lives in the second header
  // row (_hd2Html), alongside the battery pill and the changelog tickers (moved there
  // 2026-10-28, user request — it used to sit under the plan-status line, gated behind
  // a now-removed `show_current_rates` option). Empty string unless a plan is actually
  // available, so it drops cleanly out of both the compact and full layouts.
  //
  // A button since 2026-11-11 (user request): it opens the rate-card popup below —
  // the plan's full published rate structure with the tier in force highlighted. The
  // two numbers answer "what am I paying right now"; the popup answers "and what are
  // the other rates, and when do they apply", which otherwise took a trip to the
  // retailer's own fact sheet.
  _currentRatesHtml() {
    const cur = this._currentSlot();
    if (!cur || (this._summary && this._summary.status !== 'ok')) return '';
    // Islanded: nothing can be bought or sold, so the off-grid pill (_statusPills) takes
    // this readout's place rather than sitting beside it — side by side they pushed the
    // battery pill onto a line of its own (2026-12-16). The rate card is unreachable
    // until the grid returns, which is fine: no rate applies meanwhile.
    if (this._offGrid(this._resolveGridStatusEntity()) === true) return '';
    const buy = cur.import_rate != null ? `${fmtC(cur.import_rate)}/kWh` : '–';
    const sell = cur.export_rate != null ? `${fmtC(cur.export_rate)}/kWh` : '–';
    return `<button type="button" class="rates-now" data-rates-toggle
        aria-expanded="${this._ratesPopOpen}"
        data-tip="Current buy/sell rate — click for this plan's full rate card">` +
      `<span><span class="rk" style="color:var(--buy)">Buy</span> <b>${buy}</b></span>` +
      `<span><span class="rk" style="color:var(--sell)">Sell</span> <b>${sell}</b></span>` +
      `<ha-icon icon="mdi:chevron-down"></ha-icon>` +
      `</button>`;
  }

  // --------------------------------------------------------- Rate card popup
  //
  // What the header's buy/sell button opens (2026-11-11, user request): the published
  // rate structure of the plan the household is actually on, with the tier in force
  // right now highlighted. Everything here comes from the dispatch sensor's
  // `plan_rates` attribute (retailer_plans.build_rate_card) — the same plan data the
  // bill breakdown prices against, so the two can't disagree about what a plan charges.
  //
  // Section order is rates-first (usage, then feed-in, then the fixed charges), unlike
  // the bill-breakdown card's deliberately bill-shaped fixed-charges-first order: this
  // popup is opened BY clicking a rate, so burying the rates under a supply charge
  // would answer a question nobody asked first. The per-tier lines still follow the
  // bill's own rule of one line per rate tier (never a blended average), including each
  // capped tier's free and after-cap tranches.
  //
  // The highlight comes from each tier's `mask` — one character per half-hour of the
  // published day — indexed at the current slot, NOT from a server-side "active" flag:
  // the sensor refreshes every couple of minutes, so a flag would name the wrong window
  // for up to that long after every boundary. `mask_date` guards the one case a mask
  // can be stale (just past midnight, before the next refresh) by dropping the
  // highlight rather than showing yesterday's.

  // c/kWh at the precision a bill prints (2dp) — deliberately finer than the header
  // button's whole-cent fmtC(), which has a narrow row to live in.
  _rcRate(v) {
    const n = parseFloat(v);
    return isNaN(n) ? '–' : `${(n * 100).toFixed(2)}c`;
  }

  _rcMoney(v) {
    const n = parseFloat(v);
    return isNaN(n) ? '–' : `$${n.toFixed(2)}`;
  }

  // Index into a tier's mask for "now", or -1 when the masks can't be trusted for the
  // current moment (no card, or they describe a different local day).
  _rcSlotIdx(card) {
    if (!card || !card.mask_date) return -1;
    const now = new Date();
    const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`
      + `-${String(now.getDate()).padStart(2, '0')}`;
    if (card.mask_date !== today) return -1;
    const step = +card.slot_minutes || 30;
    return Math.floor((now.getHours() * 60 + now.getMinutes()) / step);
  }

  _rcIsActive(tier, idx) {
    return idx >= 0 && typeof tier.mask === 'string' && tier.mask.charAt(idx) === '1';
  }

  _rcRowHtml(label, meta, value, active, cls = '', tip = '') {
    return `<div class="rc-row${active ? ' active' : ''} ${cls}"${tip ? ` title="${esc(tip)}"` : ''}>
      <span class="rc-lbl">${esc(label)}${active ? '<span class="rc-nowtag">now</span>' : ''}</span>
      <span class="rc-meta">${meta ? esc(meta) : ''}</span>
      <span class="rc-val">${esc(value)}</span>
    </div>`;
  }

  // Cap wording mirrors build_rate_caps'/_split_capped_kwh's own labels ("first 10
  // kWh/day", "after 10 kWh/day avg" for a pooled allowance) so a line here reads the
  // same as the matching line on the bill breakdown.
  _rcCapSuffix(tier) {
    const unit = { day: 'kWh/day', week: 'kWh/week', month: 'kWh/month', quarter: 'kWh/quarter',
      year: 'kWh/year', billing_period: 'kWh/bill' }[tier.cap_period] || 'kWh/day';
    const avg = tier.cap_application === 'pooled' ? ' avg' : '';
    return `${+tier.daily_cap_kwh} ${unit}${avg}`;
  }

  _rcTierRowsHtml(tiers, idx, fallbackLabel) {
    if (!Array.isArray(tiers) || !tiers.length) {
      return `<div class="rc-none">Not published for this plan</div>`;
    }
    return tiers.map((t) => {
      const active = this._rcIsActive(t, idx);
      const base = t.label || fallbackLabel;
      const when = t.range || 'All day';
      const capped = t.daily_cap_kwh && t.rate_after_cap != null;
      if (!capped) return this._rcRowHtml(base, when, `${this._rcRate(t.rate)}/kWh`, active);
      const cap = this._rcCapSuffix(t);
      return this._rcRowHtml(`${base} — first ${cap}`, when, `${this._rcRate(t.rate)}/kWh`, active)
        + this._rcRowHtml(`${base} — after ${cap}`, when,
          `${this._rcRate(t.rate_after_cap)}/kWh`, active);
    }).join('');
  }

  _ratesPopHtml() {
    const cur = this._currentSlot();
    const card = this._planRates;
    const idx = this._rcSlotIdx(card);
    const name = (this._summary && this._summary.plan_name)
      || (card ? `${card.retailer} - ${card.plan_name}` : 'Current plan');

    // Now-strip: the two live numbers the button itself shows, each with the tier
    // currently charging them and when it next changes.
    const cell = (kind, key, label, colorVar) => {
      const tiers = card ? (card[kind] || []) : [];
      const activeLabels = tiers.filter((t) => this._rcIsActive(t, idx))
        .map((t) => t.label).filter(Boolean);
      const change = this._nextRateChange(key);
      const rate = cur && cur[key] != null ? `${this._rcRate(cur[key])}/kWh` : '–';
      const sub = [activeLabels.join(' · '), change ? `until ${fmtTime(change)}` : '']
        .filter(Boolean).join(' · ');
      return `<div class="rc-now-cell">
        <span class="rc-now-k" style="color:var(${colorVar})">${label}</span>
        <span class="rc-now-v">${esc(rate)}</span>
        ${sub ? `<span class="rc-now-sub">${esc(sub)}</span>` : ''}
      </div>`;
    };

    const head = `<div class="rc-hd">
        <span class="rc-plan">${esc(name)}</span>
        ${card && card.network ? `<span class="rc-net">${esc(card.network)} network</span>` : ''}
      </div>
      <div class="rc-now">
        ${cell('import', 'import_rate', 'Buying', '--buy')}
        ${cell('export', 'export_rate', 'Selling', '--sell')}
      </div>`;

    if (!card) {
      return `${head}<div class="rc-none">This plan's full rate card isn't available
        yet — it appears once the optimiser has run with plan data loaded.</div>`;
    }

    // Market-linked plans: the bands below are the plan's published structure, but the
    // price actually charged follows the wholesale market. Say so rather than letting
    // the tier list read as "this is your rate" (see CLAUDE.md's price-sensor note).
    const spot = card.spot || {};
    const spotNote = card.market_linked || card.spot_export
      ? `<div class="rc-note rc-warn">
          ${card.market_linked ? 'Import price follows the wholesale market'
            + (spot.import_adder_c != null ? ` (spot + ${(+spot.import_adder_c).toFixed(2)}c/kWh)` : '')
            + (spot.import_cap_c != null ? `, capped at ${(+spot.import_cap_c).toFixed(0)}c/kWh` : '')
            + '. ' : ''}
          ${card.spot_export ? 'Export credit follows the wholesale market'
            + (spot.export_floor_c != null ? ` (floor ${(+spot.export_floor_c).toFixed(2)}c/kWh)` : '')
            + '. ' : ''}
          The bands below are the plan's published structure; the live rate above is what
          Grid Lens is pricing against.
        </div>`
      : '';

    const sections = [
      `<div class="rc-sec">Usage charges</div>`,
      spotNote,
      this._rcTierRowsHtml(card.import, idx, 'Usage'),
      `<div class="rc-sec">Feed-in credits</div>`,
      this._rcTierRowsHtml(card.export, idx, 'Solar export'),
    ];

    // Controlled load is never "active" here: it is a separately metered circuit
    // (switched by the distributor, invisible to this install's CT) — see
    // feedback_cl_circuits_unmonitored. Listed because it is on the bill, not because
    // anything can say whether it is drawing right now.
    if (Array.isArray(card.controlled_load) && card.controlled_load.length) {
      sections.push(`<div class="rc-sec">Controlled load</div>`);
      sections.push(card.controlled_load.map((c) => {
        const rows = [this._rcRowHtml(c.label, 'Separately metered circuit',
          `${this._rcRate(c.rate)}/kWh`, false, '', c.note || '')];
        if (c.daily_supply_charge) {
          rows.push(this._rcRowHtml(`${c.label} supply charge`, 'Every day',
            `${this._rcMoney(c.daily_supply_charge)}/day`, false));
        }
        return rows.join('');
      }).join(''));
    }

    // Fixed charges last — see this section's header comment on ordering.
    const fixed = [];
    if (card.daily_supply_charge) {
      fixed.push(this._rcRowHtml('Supply charge', 'Every day',
        `${this._rcMoney(card.daily_supply_charge)}/day`, false));
    }
    for (const d of (card.demand || [])) {
      fixed.push(this._rcRowHtml(d.label, d.range || 'All day',
        `${this._rcMoney(d.rate_per_kw_per_day)}/kW/day`, d.active === true));
    }
    if (card.monthly_subscription) {
      fixed.push(this._rcRowHtml('Membership / subscription', 'Monthly',
        `${this._rcMoney(card.monthly_subscription)}/mth`, false));
    }
    if (card.fixed_daily_credit) {
      fixed.push(this._rcRowHtml('Fixed credit', 'Every day',
        `+${this._rcMoney(card.fixed_daily_credit)}/day`, false, 'credit'));
    }
    if (fixed.length) {
      sections.push(`<div class="rc-sec">Daily &amp; fixed charges</div>`);
      sections.push(fixed.join(''));
    }

    if (Array.isArray(card.credits) && card.credits.length) {
      sections.push(`<div class="rc-sec">Bonus credits</div>`);
      sections.push(card.credits.map((c) => this._rcRowHtml(
        c.label,
        [c.range, c.threshold_kwh != null ? `under ${+c.threshold_kwh} kWh` : '']
          .filter(Boolean).join(' · '),
        `+${this._rcMoney(c.amount_per_day)}/day`, c.active === true, 'credit')).join(''));
    }

    if (idx < 0) {
      sections.push(`<div class="rc-note">Rates for ${esc(card.mask_date)} — the
        "now" highlight resumes once the optimiser next runs.</div>`);
    }
    if (card.strategy) sections.push(`<div class="rc-note">${esc(card.strategy)}</div>`);

    return head + sections.join('');
  }

  // Anchored under the buy/sell button, same math as _syncClPop()/_syncBattPop(). Called
  // after every repaint (full _paint() and the in-place _refreshStatus()) so it tracks the
  // button if the header reflows and its content stays live while open.
  _syncRatesPop() {
    const root = this.shadowRoot;
    const pop = root && root.querySelector('.rates-pop');
    if (!pop) return;
    const btn = root.querySelector('[data-rates-toggle]');
    if (!this._ratesPopOpen || !btn) {
      pop.classList.remove('show');
      return;
    }
    pop.innerHTML = this._ratesPopHtml();
    const cardEl = root.querySelector('.card');
    const cardW = cardEl ? cardEl.clientWidth : 600;
    const w = Math.min(400, cardW - 32);
    pop.style.width = `${w}px`;
    pop.style.left = `${Math.max(16, Math.min(btn.offsetLeft, cardW - 16 - w))}px`;
    pop.style.top = `${btn.offsetTop + btn.offsetHeight + 4}px`;
    pop.classList.add('show');
  }

  _onRatesToggleClick(ev) {
    const btn = ev.target && ev.target.closest && ev.target.closest('[data-rates-toggle]');
    if (!btn) return;
    ev.stopPropagation();
    this._ratesPopOpen = !this._ratesPopOpen;
    this._syncRatesPop();
    btn.setAttribute('aria-expanded', String(this._ratesPopOpen));
  }

  // Dismiss on a click anywhere else. The contents are inert (unlike .batt-pop's
  // buttons), but this one is tall enough to sit over the rest of the card, so leaving
  // it open after the user has moved on is in the way.
  _onRatesOutsideClick(ev) {
    if (!this._ratesPopOpen) return;
    const root = this.shadowRoot;
    if (!root) return;
    const path = ev.composedPath ? ev.composedPath() : [];
    const pop = root.querySelector('.rates-pop');
    const btn = root.querySelector('[data-rates-toggle]');
    if ((pop && path.includes(pop)) || (btn && path.includes(btn))) return;
    this._ratesPopOpen = false;
    this._syncRatesPop();
    if (btn) btn.setAttribute('aria-expanded', 'false');
  }

  // ------------------------------------------------- Second header row (status + news)
  //
  // A slim row under the header (user request 2026-10-04): a live battery-status pill on
  // the left, a rotating "What's new" ticker on the right. The battery pill is a summary
  // of state that already exists elsewhere — the battery control switch's applied action
  // — so nothing here is install-specific: an install with no battery control just shows
  // no pill. Per-device (deferrable-load) pills — running/greedy, SOC-limit, unplugged,
  // overrides — lived here too until 2026-10-28, when they were removed (user request:
  // too cluttered for this row) in favour of the per-device panel's own live status line,
  // which already shows the same thing per row.

  // Auto-discovers the Battery Control Override select/number pair by the
  // "battery_control_override_role" marker both carry (select.py, number.py) —
  // same scan-based pattern as _resolveDeferLoads() elsewhere, so an install with
  // an older integration build (no override entities yet) just resolves nulls and
  // the battery pill stays non-interactive, same as it always has been.
  _resolveBatteryOverrideEntities() {
    const hass = this._hass;
    if (!hass) return { sel: null, mins: null, power: null };
    let sel = null;
    let mins = null;
    let power = null;
    for (const eid of Object.keys(hass.states)) {
      if (sel && mins && power) break;
      const a = hass.states[eid].attributes || {};
      if (!sel && eid.startsWith('select.') && a.battery_control_override_role === 'select') sel = eid;
      else if (!mins && eid.startsWith('number.') && a.battery_control_override_role === 'minutes') mins = eid;
      else if (!power && eid.startsWith('number.') && a.battery_control_override_role === 'power') power = eid;
    }
    return { sel, mins, power };
  }

  // Grid connection (2026-12-16) — which entity says whether the site is islanded.
  // Explicit `grid_status_entity` wins (`none` disables the pill); otherwise scan, same
  // un-cached-but-memoised pattern as above. Two shapes are recognised, so nothing here
  // is tied to one inverter brand:
  //   1. an enum sensor whose `options` contain both an on-grid and an off-grid value
  //      (Sigenergy: "On Grid" / "Off Grid (auto)" via sigenergy2mqtt, on_grid /
  //      off_grid_auto via the sigen component) — off-grid when the state matches;
  //   2. a binary_sensor named *grid_status* / *grid_connect* (Tesla Powerwall's
  //      "Grid status": on = grid connected) — off-grid when 'off'.
  // Enum shape wins over the binary shape when both exist.
  _resolveGridStatusEntity() {
    const hass = this._hass;
    if (!hass) return null;
    const cfg = this._config.grid_status_entity;
    if (cfg === false || cfg === 'none') return null;
    if (cfg) return hass.states[cfg] ? cfg : null;
    if (this._gridEid && hass.states[this._gridEid]) return this._gridEid;
    let binary = null;
    for (const eid of Object.keys(hass.states)) {
      const a = hass.states[eid].attributes || {};
      if (eid.startsWith('sensor.') && Array.isArray(a.options)
          && a.options.some((o) => OFF_GRID_RE.test(String(o)))
          && a.options.some((o) => ON_GRID_RE.test(String(o)))) {
        this._gridEid = eid;
        return eid;
      }
      if (!binary && eid.startsWith('binary_sensor.') && GRID_BINARY_RE.test(eid)) binary = eid;
    }
    this._gridEid = binary;
    return binary;
  }

  // true = islanded, false = on grid, null = unknown (no entity, or unavailable).
  _offGrid(eid) {
    const st = eid && this._hass ? this._hass.states[eid] : null;
    if (!st || st.state === 'unavailable' || st.state === 'unknown') return null;
    if (eid.startsWith('binary_sensor.')) return st.state === 'off';
    return OFF_GRID_RE.test(st.state);
  }

  _statusPills() {
    const hass = this._hass;
    if (!hass) return [];
    const pills = [];

    // Off-grid first — when it applies it explains every other number on the page (no
    // imports or exports can happen, whatever the plan says). Shown only when islanded:
    // an "On grid" pill would be permanent clutter.
    const gridEid = this._resolveGridStatusEntity();
    if (this._offGrid(gridEid) === true) {
      const gs = hass.states[gridEid];
      pills.push({ cls: 'offgrid', icon: 'mdi:transmission-tower-off',
        // No "since HH:MM" in the text: last_changed resets on every HA restart, so after
        // one it would name the restart time, not the outage (seen 2026-12-16).
        text: 'Off-grid',
        tip: `The inverter reports no grid connection (${gs.attributes.friendly_name || gridEid}: `
          + `${gs.state}, seen since ${fmtTime(gs.last_changed)} — or earlier, if Home Assistant `
          + 'restarted during the outage). The house is running on solar and battery alone. '
          + 'Planned grid imports and exports cannot happen until the grid returns, and the plan '
          + 'does not yet account for this. Buy/sell rates return when the grid does.',
        battToggle: false });
    }

    const ovr = this._resolveBatteryOverrideEntities();
    this._battSel = ovr.sel;
    this._battMins = ovr.mins;
    this._battPowerW = ovr.power;
    const ovrSt = ovr.sel ? hass.states[ovr.sel] : null;
    const overridden = !!(ovrSt && ovrSt.state && ovrSt.state !== 'Auto');

    // Battery — what the executor is commanding right now, a timed manual override, or
    // a warning when control is off/failing (it can sit off for a day with no other
    // visible trace). Clickable (battToggle) whenever the override select resolved,
    // regardless of which branch renders, so "override for a bit" and "resume Auto now"
    // are both reachable from the same pill.
    const bsw = hass.states[this._config.control_switch_entity];
    if (bsw) {
      const a = bsw.attributes || {};
      if (overridden) {
        const oa = ovrSt.attributes || {};
        const until = oa.override_until;
        // oa.override_action is None for a hands-off Pause (restore_normal — the native
        // EMS is driving, not GridLens) vs set for a forced action (GridLens itself is
        // still actively commanding it) — see control/manager.py's override_pause() vs
        // override_force(). The pill text/icon distinguishes them so "Pause" doesn't
        // read as "GridLens is doing something" when it's actually handed off.
        const forceIcon = { self_use: 'mdi:battery-sync', idle: 'mdi:battery-outline',
          charge: 'mdi:battery-arrow-up', discharge: 'mdi:battery-arrow-down' }[oa.override_action];
        const w = (+oa.override_power_w || 0) / 1000;
        const text = oa.override_action
          ? `${ovrSt.state}${(oa.override_action === 'charge' || oa.override_action === 'discharge') && w >= 0.05 ? ` ${w.toFixed(1)}kW` : ''}${until ? ` until ${fmtTime(until)}` : ''}`
          : `Paused${until ? ` until ${fmtTime(until)}` : ''}`;
        pills.push({ cls: oa.override_action ? `mode-${oa.override_action}` : 'paused',
          icon: forceIcon || 'mdi:timer-pause-outline',
          text,
          tip: oa.override_action
            ? `Manual override — Grid Lens is forcing ${ovrSt.state} regardless of the plan. Resumes Auto automatically, or click to change it.`
            : 'Manual override — Grid Lens is not actuating the battery. Resumes automatically, or click to resume now.',
          battToggle: true });
      } else if (a.entitled === false) {
        pills.push({ cls: 'warn', icon: 'mdi:lock-alert-outline', text: 'Subscription inactive',
          tip: 'Your GridLens battery control add-on isn\'t active, so Grid Lens stopped '
            + 'controlling the battery — the inverter is running on its own settings. '
            + 'Resubscribe in your account to resume; this is not something toggling the '
            + 'switch can fix.',
          battToggle: false });
      } else if (bsw.state !== 'on') {
        pills.push({ cls: 'warn', icon: 'mdi:battery-off-outline', text: 'Battery control off',
          tip: 'Grid Lens is not controlling the battery — the inverter is running on its own settings.',
          battToggle: !!ovr.sel });
      } else if (+a.consecutive_apply_failures > 0 || a.degraded === true) {
        pills.push({ cls: 'warn', icon: 'mdi:battery-alert-variant-outline', text: 'Battery commands failing',
          tip: `The inverter has not accepted the last ${a.consecutive_apply_failures || ''} battery command(s).`,
          battToggle: !!ovr.sel });
      } else {
        const act = a.current_action || a.applied_action;
        const kw = (+a.current_power_w || +a.applied_power_w || 0) / 1000;
        const icon = { charge: 'mdi:battery-arrow-up', discharge: 'mdi:battery-arrow-down' }[act] || 'mdi:battery-sync';
        if (act) {
          pills.push({ cls: act === 'charge' || act === 'discharge' ? `mode-${act}` : '', icon,
            text: `${modeLabel(act)}${kw >= 0.05 ? ` ${kw.toFixed(1)} kW` : ''}`,
            tip: `Battery: the command currently applied by Grid Lens${a.applied_at ? ` (since ${fmtTime(a.applied_at)})` : ''}.${ovr.sel ? ' Click to override.' : ''}`,
            battToggle: !!ovr.sel });
        }
      }
    }

    return pills;
  }

  _statusHtml() {
    return this._statusPills().map((p) => {
      const tag = p.battToggle ? 'button' : 'span';
      const attrs = p.battToggle
        ? ` type="button" data-batt-toggle aria-expanded="${this._battPopOpen}"`
        : ' tabindex="0"';
      return `
      <${tag} class="sp ${p.cls || ''}"${p.tip ? ` data-tip="${esc(p.tip)}"` : ''}${attrs}>
        <ha-icon icon="${p.icon}"></ha-icon>${esc(p.text)}</${tag}>`;
    }).join('');
  }

  // --------------------------------------------- Battery Control Override popover
  //
  // Clicking the battery pill above opens this (2026-10-29) — the override select
  // and custom-minutes number already existed as plain HA entities (a dashboard
  // tile), but nothing surfaced them where a user's eyes actually are: the status
  // pill they're already reading to see what the battery is doing. Same floating-
  // popup shape as .cl-pop (a sibling of .body, positioned with offsetLeft/Top so
  // the per-minute header repaint doesn't fight it), but unlike .cl-pop this one
  // has clickable contents, so its listeners are bound directly to the .batt-pop
  // element itself once in _renderShell (see the body.addEventListener block there
  // for why delegation has to live on the element whose innerHTML persists).

  // Duration is picked ONCE (a shared value backing number.py's
  // GridLensBatteryOverrideMinutesNumber), then any action button below fires
  // immediately using whatever duration is currently set — same two-step shape as
  // the original "set the custom-minutes field, then click Pause" interaction this
  // replaces, just generalized to 5 actions instead of 1. The preset buttons
  // (30m/1h/2h/4h) are NOT themselves actions here (unlike the single-action design
  // this replaced) — they just set the shared number, same as typing into the custom
  // field does; Auto fires immediately regardless of duration, since there's nothing
  // to time.
  _battPopHtml() {
    const hass = this._hass;
    const sel = this._battSel;
    if (!hass || !sel) return '';
    const selSt = hass.states[sel];
    const cur = selSt ? selSt.state : 'Auto';
    const oa = (selSt && selSt.attributes) || {};
    const until = oa.override_until;
    const statusLine = cur !== 'Auto'
      ? `${esc(cur)}${until ? ` until ${fmtTime(until)}` : ''} — resumes Auto automatically.`
      : 'Grid Lens is controlling the battery normally.';
    const actBtn = (o, label) => `<button type="button" class="batt-opt${cur === o ? ' active' : ''}" data-batt-opt="${esc(o)}">${esc(label)}</button>`;

    const minsSt = this._battMins ? hass.states[this._battMins] : null;
    const minsVal = minsSt ? Math.round(+minsSt.state) : 60;
    const durBtn = (m, label) => `<button type="button" class="batt-dur${minsVal === m ? ' active' : ''}" data-batt-mins="${m}">${esc(label)}</button>`;
    const durRow = this._battMins ? `
      <div class="batt-dur-row">
        <span class="batt-row-lbl">Duration</span>
        ${durBtn(30, '30m')}${durBtn(60, '1h')}${durBtn(120, '2h')}${durBtn(240, '4h')}
        <input type="number" class="batt-dur-custom" min="5" max="1440" step="5" value="${esc(minsVal)}" title="Custom duration (minutes)">
      </div>` : '';

    const wSt = this._battPowerW ? hass.states[this._battPowerW] : null;
    const wVal = wSt ? Math.round(+wSt.state) : 0;
    const forceRow = this._battPowerW ? `
      <div class="batt-force-row">
        <span class="batt-row-lbl">Rate</span>
        <input type="number" class="batt-force-w" min="0" max="20000" step="100" value="${esc(wVal)}">
        <span class="batt-row-unit">W</span>
      </div>
      <div class="batt-opts">
        ${actBtn('Force Charge', 'Force Charge')}
        ${actBtn('Force Discharge', 'Force Discharge')}
      </div>` : '';

    return `
      <div class="batt-pop-hd">Battery control override</div>
      <div class="batt-pop-status">${esc(statusLine)}</div>
      ${durRow}
      <div class="batt-opts">
        ${actBtn('Auto', 'Auto')}
        ${actBtn('Pause', 'Pause')}
      </div>
      <div class="batt-opts">
        ${actBtn('Maximum Self-consumption', 'Max Self-Consumption')}
        ${actBtn('Standby', 'Standby')}
      </div>
      ${forceRow}`;
  }

  // Anchored under the battery pill, same math as _syncClPop(). Called after every
  // repaint (both the full _paint() and the in-place _refreshStatus()) so it tracks
  // the pill if the header reflows, and so its "active"/countdown content stays
  // live while open without needing its own poll loop.
  _syncBattPop() {
    const root = this.shadowRoot;
    const pop = root && root.querySelector('.batt-pop');
    if (!pop) return;
    const btn = root.querySelector('[data-batt-toggle]');
    if (!this._battPopOpen || !btn || !this._battSel) {
      pop.classList.remove('show');
      return;
    }
    pop.innerHTML = this._battPopHtml();
    const card = root.querySelector('.card');
    const cardW = card ? card.clientWidth : 600;
    const w = Math.min(320, cardW - 32);
    pop.style.width = `${w}px`;
    pop.style.left = `${Math.max(16, Math.min(btn.offsetLeft, cardW - 16 - w))}px`;
    pop.style.top = `${btn.offsetTop + btn.offsetHeight + 4}px`;
    pop.classList.add('show');
  }

  _onBattToggleClick(ev) {
    const btn = ev.target && ev.target.closest && ev.target.closest('[data-batt-toggle]');
    if (!btn) return;
    ev.stopPropagation();
    this._battPopOpen = !this._battPopOpen;
    this._syncBattPop();
    btn.setAttribute('aria-expanded', String(this._battPopOpen));
  }

  _onBattOptionClick(ev) {
    if (!this._hass || !this._battSel) return;

    // Duration preset — sets the shared minutes number (optimistic highlight via the
    // next _syncBattPop(), which re-reads minsVal from hass once the service call
    // round-trips); does NOT fire an action itself. See _battPopHtml's header comment.
    const durBtn = ev.target && ev.target.closest && ev.target.closest('.batt-dur[data-batt-mins]');
    if (durBtn) {
      ev.stopPropagation();
      const v = parseFloat(durBtn.getAttribute('data-batt-mins'));
      if (this._battMins) {
        this._hass.callService('number', 'set_value', { entity_id: this._battMins, value: v });
      }
      // Optimistic paint (same reasoning as _onChipClick) — the real hass round-trip
      // that would otherwise drive this is async, and nothing else repaints the
      // popover on its own just because a number entity ticked.
      const pop = this.shadowRoot.querySelector('.batt-pop');
      if (pop) {
        pop.querySelectorAll('.batt-dur').forEach((b) => b.classList.toggle('active', b === durBtn));
        const custom = pop.querySelector('.batt-dur-custom');
        if (custom) custom.value = v;
      }
      return;
    }

    const optBtn = ev.target && ev.target.closest && ev.target.closest('.batt-opt[data-batt-opt]');
    if (!optBtn) return;
    ev.stopPropagation();
    const opt = optBtn.getAttribute('data-batt-opt');
    if ((opt === 'Force Charge' || opt === 'Force Discharge') && this._battPowerW) {
      const input = this.shadowRoot.querySelector('.batt-force-w');
      const w = input ? parseFloat(input.value) : NaN;
      if (Number.isFinite(w) && w >= 0) {
        this._hass.callService('number', 'set_value', { entity_id: this._battPowerW, value: w });
      }
    }
    this._hass.callService('select', 'select_option', { entity_id: this._battSel, option: opt });
    this._battPopOpen = false;
    this._syncBattPop();
    const toggleBtn = this.shadowRoot.querySelector('[data-batt-toggle]');
    if (toggleBtn) toggleBtn.setAttribute('aria-expanded', 'false');
  }

  // The custom-minutes/rate text inputs fire `change`, not `click` — a separate
  // listener (bound once on .batt-pop alongside the click one, see _renderShell).
  _onBattCustomChange(ev) {
    const el = ev.target;
    if (!el || !this._hass) return;
    if (el.matches && el.matches('.batt-dur-custom') && this._battMins) {
      let v = parseFloat(el.value);
      if (!Number.isFinite(v) || v < 5) v = 5;
      this._hass.callService('number', 'set_value', { entity_id: this._battMins, value: v });
    } else if (el.matches && el.matches('.batt-force-w') && this._battPowerW) {
      let v = parseFloat(el.value);
      if (!Number.isFinite(v) || v < 0) v = 0;
      this._hass.callService('number', 'set_value', { entity_id: this._battPowerW, value: v });
    }
  }

  // Dismiss on a click outside the pill/popover — unlike .cl-pop (inert content,
  // no harm left open), this popover's buttons issue real commands, so leaving it
  // open after the user has moved on is worse than the extra listener. Bound once
  // in connectedCallback (same lifecycle as the pointerup/pointercancel pair above).
  _onBattOutsideClick(ev) {
    if (!this._battPopOpen) return;
    const root = this.shadowRoot;
    if (!root) return;
    const path = ev.composedPath ? ev.composedPath() : [];
    const pop = root.querySelector('.batt-pop');
    const btn = root.querySelector('[data-batt-toggle]');
    if ((pop && path.includes(pop)) || (btn && path.includes(btn))) return;
    this._battPopOpen = false;
    this._syncBattPop();
    if (btn) btn.setAttribute('aria-expanded', 'false');
  }

  // Both tickers are fed by one call to the integration's own proxy (ChangelogView in
  // __init__.py), which caches each upstream source for an hour — re-asking it hourly
  // from here is therefore cheap, and picks up new entries without a page reload.
  //   app   — "What's new": commits to both Grid Lens repos (API GET /changelog)
  //   plans — "Plan updates": plan-data changes for this install's state, grouped by
  //           retailer (API GET /plans/updates/digest); `mine` marks the current plan.
  async _clFetch() {
    if (!this._hass || this._clPending || Date.now() - this._clFetchedAt < CL_REFRESH_MS) return;
    this._clPending = true;
    try {
      const res = await this._hass.callApi('GET', 'grid_lens/changelog');
      const next = {
        app: Array.isArray(res && res.entries) ? res.entries : [],
        plans: Array.isArray(res && res.plan_updates) ? res.plan_updates : [],
      };
      let changed = false;
      for (const k of Object.keys(next)) {
        const f = this._cl[k];
        if (JSON.stringify(next[k]) !== JSON.stringify(f.entries)) changed = true;
        f.entries = next[k];
        if (f.idx >= f.entries.length) f.idx = 0;
      }
      if (changed) this._paint();
    } catch (e) {
      // Older integration without the view, or offline — the tickers just stay hidden.
    } finally {
      this._clFetchedAt = Date.now();
      this._clPending = false;
    }
  }

  _clDate(e) {
    const d = e.date ? new Date(`${e.date}T00:00:00`) : null;
    return d && !isNaN(d) ? d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' }) : '';
  }

  _clItemHtml(feed, e, extraCls = '') {
    let tags;
    if (feed === 'plans') {
      const t = String(e.type || '');
      tags = (e.mine ? '<span class="cl-src mine">Your plan</span>' : '')
        + `<span class="cl-src pu-${esc(t)}">${esc(CL_PLAN_TYPE_LABELS[t] || t)}</span>`;
    } else {
      tags = `<span class="cl-src ${e.source === 'cloud' ? 'cloud' : 'integ'}">${e.source === 'cloud' ? 'Cloud' : 'Integration'}</span>`;
    }
    return `<span class="cl-item ${extraCls}">${tags}
      <span class="cl-date">${esc(this._clDate(e))}</span>
      <span class="cl-title">${esc(e.title)}</span></span>`;
  }

  _tickerHtml(feed) {
    const meta = CL_FEEDS[feed];
    const f = this._cl[feed];
    const list = f.entries;
    if (!list.length) return '';
    const e = list[f.idx % list.length];
    return `<button class="cl cl-${feed}" type="button" data-cl-toggle="${feed}"
        aria-expanded="${this._clOpen === feed}" title="${esc(meta.tip)}">
      <span class="cl-hd"><ha-icon icon="${meta.icon}"></ha-icon><span class="cl-lbl">${esc(meta.label)}</span></span>
      <span class="cl-viewport">${this._clItemHtml(feed, e)}</span>
      <span class="cl-count">${(f.idx % list.length) + 1}/${list.length}</span>
    </button>`;
  }

  _hd2Html() {
    const left = this._currentRatesHtml() + this._statusHtml();
    this._statusSig = left;
    const tickers = Object.keys(CL_FEEDS).map((k) => this._tickerHtml(k)).join('');
    if (!left && !tickers) return '';
    return `<div class="hd2"><div class="st">${left}</div>`
      + (tickers ? `<div class="cls">${tickers}</div>` : '') + `</div>`;
  }

  // Ticker advance: swaps each bar's visible item with a slide-up transition in place,
  // rather than through _paint(), so it doesn't rebuild the header (and any open slider)
  // every few seconds. A bar pauses while hovered/focused or while its list is open. The
  // second bar advances half a period after the first, so the two never move together.
  _clTick() {
    this._clPhase = (this._clPhase + 1) % 2;
    const feed = Object.keys(CL_FEEDS)[this._clPhase];
    const f = this._cl[feed];
    const list = f.entries;
    if (list.length < 2 || this._clOpen === feed) return;
    const root = this.shadowRoot;
    const btn = root && root.querySelector(`.cl-${feed}`);
    if (!btn || btn.matches(':hover, :focus-visible')) return;
    f.idx = (f.idx + 1) % list.length;
    const vp = btn.querySelector('.cl-viewport');
    if (!vp) return;
    const old = vp.querySelector('.cl-item');
    vp.insertAdjacentHTML('beforeend', this._clItemHtml(feed, list[f.idx], 'enter'));
    if (old) {
      old.classList.add('leave');
      setTimeout(() => old.remove(), 500);
    }
    const cnt = btn.querySelector('.cl-count');
    if (cnt) cnt.textContent = `${f.idx + 1}/${list.length}`;
  }

  _clPopHtml(feed) {
    const meta = CL_FEEDS[feed];
    return `<div class="cl-pop-hd">${esc(meta.popTitle)}</div>` + this._cl[feed].entries.map((e) => {
      const inner = this._clItemHtml(feed, e);
      const n = Array.isArray(e.plan_ids) ? e.plan_ids.length : 0;
      const tip = n > 1 ? ` title="${esc(e.plan_ids.join(', '))}"` : '';
      return e.url
        ? `<a class="cl-row" href="${esc(e.url)}" target="_blank" rel="noopener">${inner}</a>`
        : `<div class="cl-row"${tip}>${inner}</div>`;
    }).join('');
  }

  _onClToggleClick(ev) {
    const btn = ev.target && ev.target.closest && ev.target.closest('[data-cl-toggle]');
    if (!btn) return;
    ev.stopPropagation();
    const feed = btn.getAttribute('data-cl-toggle');
    this._clOpen = this._clOpen === feed ? null : feed;
    this._clPopFeed = null;  // force a rebuild for the newly opened list
    this._syncClPop();
    this.shadowRoot.querySelectorAll('[data-cl-toggle]').forEach((b) =>
      b.setAttribute('aria-expanded', String(b.getAttribute('data-cl-toggle') === this._clOpen)));
  }

  // The full list lives OUTSIDE .body (a sibling, like the tooltip popup) so the
  // per-minute header repaint doesn't reset its scroll position while it's being read.
  // Anchored under whichever bar opened it, shifted left if it would overflow the card.
  _syncClPop() {
    const root = this.shadowRoot;
    const pop = root && root.querySelector('.cl-pop');
    if (!pop) return;
    const feed = this._clOpen;
    const btn = feed && root.querySelector(`.cl-${feed}`);
    if (!feed || !btn || !this._cl[feed].entries.length) {
      pop.classList.remove('show');
      this._clPopFeed = null;
      return;
    }
    if (this._clPopFeed !== feed) { pop.innerHTML = this._clPopHtml(feed); this._clPopFeed = feed; }
    const card = root.querySelector('.card');
    const cardW = card ? card.clientWidth : 600;
    const w = Math.min(Math.max(btn.offsetWidth, 380), cardW - 32);
    pop.style.width = `${w}px`;
    pop.style.left = `${Math.max(16, Math.min(btn.offsetLeft, cardW - 16 - w))}px`;
    pop.style.top = `${btn.offsetTop + btn.offsetHeight + 4}px`;
    pop.classList.add('show');
  }

  // ------------------------------------------------------------ Daily Target (§9b)

  // Resolves the percent a Daily Target slider should render at: the locally-pinned
  // value (see _dtPinned's constructor comment) while it's still unconfirmed, or the
  // live hass.states value once the entity catches up. Clears the pin as a side effect
  // once confirmed (or once it's too stale to trust) so external changes — another
  // client, "Follow master", clear_daily_target — aren't fought by a leftover pin.
  _dtResolvePct(hass, eid, fallback) {
    if (!eid) return fallback;
    const st = hass.states[eid];
    const live = st ? clampTargetPct(st.state) : fallback;
    const pinned = this._dtPinned[eid];
    if (!pinned) return live;
    if (Date.now() - pinned.ts > DT_PIN_MAX_AGE_MS || (st && Math.round(live) === Math.round(pinned.value))) {
      delete this._dtPinned[eid];
      return live;
    }
    return pinned.value;
  }

  _dtSliderRowHtml(eid, pct, kwhReadout, extraClass = '') {
    return `
      <div class="dt-slider-wrap ${extraClass}">
        <input type="range" min="0" max="300" step="5" value="${pct}" data-dt-eid="${eid}">
        <span class="dt-pct" data-dt-pct-for="${eid}">${pct.toFixed(0)}%</span>
      </div>
      <div class="dt-meta" data-dt-kwh-for="${eid}">${kwhReadout}</div>
    `;
  }

  // Solar-today/tomorrow chips + master slider + expand/collapse toggle — the part of
  // Daily Target visible in BOTH compact (Power Flow page) and full (Battery Plan page)
  // layouts, since it's genuinely useful either place and this keeps one render path
  // instead of two that could drift.
  // Solar chips + master slider + expand button — spliced as DIRECT CHILDREN of the
  // card's own `.hd` flex row (not a separate block below it), so the whole header —
  // title, status badge, solar, master slider, expander — reads as ONE row (user
  // request 2026-09-22, second pass: the first pass still put Daily Target on its own
  // row below `.hd`, just no longer split across two rows of its OWN). Single-line
  // chip markup (icon + value only, condition/label carried in the `title` tooltip
  // instead of a second/third visible line) — the 3-line box from the first pass was
  // part of what made two rows unavoidable at normal card widths.
  _dtInlineHtml() {
    const hass = this._hass;
    if (!hass) return '';
    const solar = solarSummary(hass, this._config.solar_forecast_entity);
    const solarChip = (label, kwh, weather) => `
      <div class="dt-solar-chip${weather.dim ? ' dim' : ''}"
           title="${esc(label)}: ${kwh == null ? 'unavailable' : fmtKwh(kwh)} — ${esc(weather.label)}">
        <ha-icon icon="${weather.icon}"></ha-icon>
        <span class="dt-solar-value">${kwh == null ? '–' : fmtKwh(kwh)}</span>
      </div>`;

    const masterPct = this._dtResolvePct(hass, this._dtMasterEid, 100);
    const hasDevices = (this._dtDevices || []).length > 0;

    const masterInline = this._dtMasterEid ? `
      <div class="dt-master-inline">
        <span class="dt-master-name">Daily Target</span>
        <input type="range" min="0" max="300" step="5" value="${masterPct}" data-dt-eid="${this._dtMasterEid}">
        <span class="dt-pct" data-dt-pct-for="${this._dtMasterEid}">${masterPct.toFixed(0)}%</span>
      </div>` : '';

    const expandBtn = (this._dtMasterEid && hasDevices) ? `
      <button class="dt-expand-btn" type="button" data-dt-expand-toggle
        aria-expanded="${this._dtExpanded}" title="${this._dtExpanded ? 'Hide' : 'Show'} per-device targets">
        <ha-icon icon="${this._dtExpanded ? 'mdi:chevron-up' : 'mdi:chevron-down'}"></ha-icon>
      </button>` : '';

    return `
      ${solarChip('Today (remaining)', solar.todayKwh, solar.todayWeather)}
      ${solarChip('Tomorrow', solar.tomorrowKwh, solar.tomorrowWeather)}
      ${masterInline}
      ${expandBtn}`;
  }

  // Expanded per-device panel — full-width, rendered below the header row, only
  // when the user has clicked the expander open. Separate from _dtInlineHtml
  // precisely so opening it does NOT push anything out of the single header row.
  _dtExpandedHtml() {
    if (!this._dtMasterEid || !this._dtExpanded) return '';
    return `<div class="dt-block">${this._dtPanelHtml()}</div>`;
  }

  // Per-device rows — only rendered while expanded. Same row shape (slider + kWh readout +
  // Today-Boost/charge-target annotation + "Follow master" reset) as the original standalone
  // grid-lens-daily-target-card.js, since this replaces that card's default visibility.
  _dtPanelHtml() {
    const hass = this._hass;
    const rows = this._dtRows || [];
    if (!rows.length) return '<div class="dt-empty">No deferrable loads configured yet.</div>';
    const masterPct = this._dtResolvePct(hass, this._dtMasterEid, 100);

    return `<div class="dt-panel">` + rows.map((r) => {
      const d = r.device;
      if (!r.targetEid) {
        return `<div class="dt-row"><div class="dt-info"><div class="dt-name">${esc(d.name)}</div>
          <div class="dt-meta">Daily Target entity not found for this device</div></div></div>`;
      }
      const targetSt = hass.states[r.targetEid];
      const isOverride = !!(targetSt && (targetSt.attributes || {}).is_override);
      const pct = this._dtResolvePct(hass, r.targetEid, masterPct);
      const cached = this._dtHistoryCache[d.energy_entity];
      const avgKwh = cached ? cached.avgKwh : null;
      const effectiveKwh = avgKwh == null ? null : avgKwh * pct / 100.0;
      const kwhReadout = avgKwh == null
        ? 'history loading…'
        : `≈ ${fmtKwh(effectiveKwh)} at this rate (avg ${fmtKwh(avgKwh)})`;

      const boostSt = r.boostEid && hass.states[r.boostEid];
      const boostActive = boostSt && parseFloat(boostSt.state) > 0;
      const ctSt = r.ctEid && hass.states[r.ctEid];
      const ctActive = ctSt && parseFloat(ctSt.state) > 0;
      let note = '';
      if (ctActive) note = 'Charge target active — overrides this until reached/expired';
      else if (boostActive) note = `Today Boost active (${fmtKwh(parseFloat(boostSt.state))}) — overrides this today`;
      else if (minSocPercent(hass, r) > 0) note = `Minimum SOC ${minSocPercent(hass, r).toFixed(0)}% — charges only to stay above it, allowing for driving (plus surplus); this slider is not used`;

      // Unpinned rows show a passive "Following master" marker in the same spot, so the
      // reset control's absence reads as a state rather than a missing feature.
      const resetBtn = isOverride
        ? `<button class="dt-reset-btn" data-dt-reset-for="${d.energy_entity}">Follow master</button>`
        : `<span class="dt-following" title="Uses the Daily Target slider above — move this slider to set its own target">Following master</span>`;

      // Load control (FEATURES.md §6/§6a) — merged into this same per-device row
      // 2026-09-24, same content as grid-lens-load-control-card.js's own row, built from
      // the same shared chart-common.js functions with { prefix: 'dt-' } so their class
      // names don't collide with this card's own bare `.row` (used elsewhere for the
      // mode-transition timeline — see chart-common.js's "Load control helpers" header
      // comment for why the prefix matters here specifically).
      const controlSt = r.controlEid ? hass.states[r.controlEid] : null;
      const a = controlSt ? (controlSt.attributes || {}) : {};
      const controlMeta = friendlyNote(a.note);
      const isErr = (a.note || '').startsWith('command_error');
      const est = estimatorFor(hass, d);
      const estOpen = !!(est && this._dtExpandedEstimator.has(est.eid));
      const lcOpts = { prefix: 'dt-' };

      return `
        <div class="dt-row">
          <div class="dt-info">
            <div class="dt-name">${esc(d.name)}</div>
            ${note ? `<div class="dt-meta dt-note">${esc(note)}</div>` : ''}
            ${controlMeta ? `<div class="dt-meta${isErr ? ' dt-note' : ''}">${esc(controlMeta)}</div>` : ''}
            ${greedyLine(a, lcOpts)}
            ${modulationLine(a, d, lcOpts)}
            ${socCapHtml(hass, d, lcOpts)}
            ${acCeilingHtml(a, lcOpts)}
          </div>
          ${this._dtSliderRowHtml(r.targetEid, pct, kwhReadout, isOverride ? 'is-override' : '')}
          ${resetBtn}
          ${sparklineHtml(this._dtSparkCache[d.energy_entity], d.energy_entity, lcOpts)}
          ${boostInputHtml(hass, r, d, lcOpts)}
          ${minSocInputHtml(hass, r, d, lcOpts)}
          ${currentReadoutHtml(hass, d, lcOpts)}
          ${maxCurrentHtml(hass, r, d, lcOpts)}
          ${greedyButtonsHtml(hass, r, d, lcOpts)}
          ${visibilityToggleHtml(hass, r, d, lcOpts)}
          ${estimatorToggleHtml(est, estOpen, lcOpts)}
          ${controlHtml(hass, r, d, lcOpts)}
          ${est && estOpen ? estimatorPanelHtml(d, est, lcOpts) : ''}
        </div>`;
    }).join('') + `</div>`;
  }

  _onDtExpandClick(ev) {
    const btn = ev.target && ev.target.closest && ev.target.closest('[data-dt-expand-toggle]');
    if (!btn) return;
    ev.stopPropagation();
    this._dtExpanded = !this._dtExpanded;
    this._paint();
  }

  _onDtResetClick(ev) {
    const btn = ev.target && ev.target.closest && ev.target.closest('[data-dt-reset-for]');
    if (!btn || !this._hass) return;
    ev.stopPropagation();
    const sensorId = btn.getAttribute('data-dt-reset-for');
    const row = (this._dtRows || []).find((r) => r.device.energy_entity === sensorId);
    if (row && row.targetEid) delete this._dtPinned[row.targetEid];
    this._hass.callService('grid_lens', 'clear_daily_target', { sensor_id: sensorId });
  }

  _onDtSliderInput(ev) {
    const el = ev.target;
    if (!el || !el.matches || !el.matches('input[type=range][data-dt-eid]')) return;
    const eid = el.getAttribute('data-dt-eid');
    const value = clampTargetPct(el.value);
    // Pin while dragging too, not just on release — otherwise a repaint that lands
    // mid-drag (see the constructor's _dtPinned comment) would redraw this slider
    // from the pre-drag entity value even before the user lets go.
    this._dtPinned[eid] = { value, ts: Date.now() };
    const readout = this.shadowRoot.querySelector(`[data-dt-pct-for="${eid}"]`);
    if (readout) readout.textContent = `${value.toFixed(0)}%`;
  }

  _onDtSliderChange(ev) {
    const el = ev.target;
    if (!el || !el.matches || !el.matches('input[type=range][data-dt-eid]') || !this._hass) return;
    this._dtCommit(el.getAttribute('data-dt-eid'), clampTargetPct(el.value));
  }

  // Sends a slider's value to its number entity. Called from both `change` and pointerup
  // (see _onDtSliderPointerUp) — whichever lands first wins, the other is a no-op.
  _dtCommit(eid, value) {
    if (!eid || !this._hass) return;
    const now = Date.now();
    this._dtPinned[eid] = { value, ts: now };
    const last = this._dtSent[eid];
    if (last && last.value === value && now - last.ts < 2000) return;
    this._dtSent[eid] = { value, ts: now };
    this._hass.callService('number', 'set_value', { entity_id: eid, value });
  }

  // Marks which slider (if any) is currently under a held pointer, so _paint() can
  // defer a mid-drag repaint instead of destroying the <input> the user is dragging
  // (see the constructor's _dtPinned comment for the bug this and _dtResolvePct fix).
  _onDtSliderPointerDown(ev) {
    const el = ev.target;
    if (!el || !el.matches || !el.matches('input[type=range][data-dt-eid]')) return;
    this._dtDragEid = el.getAttribute('data-dt-eid');
  }

  // Commits the dragged value HERE rather than relying on the input's `change` event:
  // browsers fire `change` after pointerup, so the deferred repaint below used to replace
  // the <input> first, its `change` then fired on a detached element that never reached
  // .body's delegated listener, set_value was never called, and the slider snapped back
  // once the pin expired (reported 2026-10-16 — nearly every drag, since this card's
  // signature changes every few seconds on live power readings). The repaint is also
  // pushed to the next task so a surviving input's own `change` still runs first.
  _onDtSliderPointerUp() {
    const eid = this._dtDragEid;
    if (!eid) return;
    this._dtDragEid = null;
    const pinned = this._dtPinned[eid];
    if (pinned) this._dtCommit(eid, pinned.value);
    if (this._dtRepaintPending) {
      this._dtRepaintPending = false;
      setTimeout(() => this._paint(), 0);
    }
  }

  // ---------------------------------------------- Load control (merged 2026-09-24)
  //
  // All delegated on `.body` (bound once in _renderShell, below), unlike
  // grid-lens-load-control-card.js's own per-element querySelectorAll(...).forEach(...)
  // wiring — that pattern only works there because it re-attaches after every _paint()
  // call; this card's _paint() only ever replaces `.body`'s innerHTML, and every other
  // handler on this card is already delegated for exactly that reason.

  _onDtEstToggleClick(ev) {
    const btn = ev.target && ev.target.closest && ev.target.closest('.dt-est-toggle[data-est-eid]');
    if (!btn) return;
    ev.stopPropagation();
    const eid = btn.getAttribute('data-est-eid');
    if (this._dtExpandedEstimator.has(eid)) this._dtExpandedEstimator.delete(eid);
    else this._dtExpandedEstimator.add(eid);
    this._paint();
  }

  _onDtGreedyClick(ev) {
    const btn = ev.target && ev.target.closest && ev.target.closest('.dt-gbtn[data-eid]');
    if (!btn || !this._hass) return;
    ev.stopPropagation();
    this._hass.callService('switch', 'toggle', { entity_id: btn.getAttribute('data-eid') });
  }

  _onDtOverrideClick(ev) {
    const btn = ev.target && ev.target.closest && ev.target.closest('.dt-ovr button:not([disabled])');
    if (!btn || !this._hass) return;
    ev.stopPropagation();
    const grp = btn.closest('.dt-ovr');
    const sel = grp.getAttribute('data-sel');
    const opt = btn.getAttribute('data-opt');
    this._hass.callService('select', 'select_option', { entity_id: sel, option: opt });
    if (opt === 'Auto') {
      // Auto means "GridLens controls it" — also engage the per-device enable switch,
      // same as grid-lens-load-control-card.js's own override-button handler.
      this._hass.callService('switch', 'turn_on', { entity_id: grp.getAttribute('data-ctl') });
    }
  }

  // Plain-toggle fallback (an older integration build with no override select yet).
  _onDtSwitchClick(ev) {
    const el = ev.target && ev.target.closest && ev.target.closest('.dt-sw[data-eid]');
    if (!el || !this._hass) return;
    ev.stopPropagation();
    this._hass.callService('switch', 'toggle', { entity_id: el.getAttribute('data-eid') });
  }

  _onDtBoostInputChange(ev) {
    const el = ev.target;
    if (!el || !el.matches || !el.matches('.dt-boost-input') || !this._hass) return;
    const eid = el.getAttribute('data-eid');
    let v = parseFloat(el.value);
    if (!Number.isFinite(v) || v < 0) v = 0;
    this._hass.callService('number', 'set_value', { entity_id: eid, value: v });
  }

  _onDtBoostInputKeydown(ev) {
    if (ev.key === 'Enter' && ev.target && ev.target.matches && ev.target.matches('.dt-boost-input')) {
      ev.target.blur();
    }
  }

  _onDtMaxCurInputChange(ev) {
    const el = ev.target;
    if (!el || !el.matches || !el.matches('.dt-maxcur-input') || !this._hass) return;
    const eid = el.getAttribute('data-eid');
    let v = parseFloat(el.value);
    const lo = parseFloat(el.min), hi = parseFloat(el.max);
    if (!Number.isFinite(v)) return;
    if (Number.isFinite(lo)) v = Math.max(lo, v);
    if (Number.isFinite(hi)) v = Math.min(hi, v);
    this._hass.callService('number', 'set_value', { entity_id: eid, value: v });
  }

  _onDtMaxCurInputKeydown(ev) {
    if (ev.key === 'Enter' && ev.target && ev.target.matches && ev.target.matches('.dt-maxcur-input')) {
      ev.target.blur();
    }
  }

  _renderShell() {
    this.shadowRoot.innerHTML = `
      <style>${STYLE}
        /* .hd itself (shared STYLE) is justify-content:space-between, meant for exactly
           two children (title block, right-side badge). Daily Target adds several more
           direct children in between (user request 2026-09-22, second pass — putting
           them all IN this row, not a second row below it) — flex-start packs everything
           left with its natural gap instead, and .hd-right's margin-left:auto below pins
           just the badge/chips group to the far right the way space-between used to. */
        .hd { justify-content:flex-start; }
        .hd-plan { flex:0 1 auto; min-width:0; }
        .hd-right { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-left:auto; }
        /* "NOT OPTIMISED" badge (see _statusBadge). Reuses --buy rather than adding a
           token: it is the only theme-aware red in the shared palette (chart-common.js)
           and already reads as "this is costing you" in both light and dark. Filled, not
           just outlined, so it does not scan as another quiet status word next to OK.
           No backtick characters in this comment: it sits inside a template literal. */
        .badge.bad { color:var(--buy); font-weight:700;
                     border-color:color-mix(in srgb,var(--buy) 55%,transparent);
                     background:color-mix(in srgb,var(--buy) 12%,transparent); }
        .chips { display:flex; gap:6px; flex-wrap:wrap; }
        .chip { display:inline-flex; align-items:center; gap:6px; cursor:pointer;
                font:inherit; font-size:11px; font-weight:600; line-height:1;
                padding:4px 9px; border-radius:20px; color:var(--ink2);
                background:transparent; border:1px solid var(--border); }
        .chip:hover { color:var(--ink); }
        .chip:focus-visible { outline:2px solid var(--good); outline-offset:2px; }
        .chip-dot { width:7px; height:7px; border-radius:50%; background:var(--idle);
                    flex:none; }
        .chip.on { color:var(--good);
                   border-color:color-mix(in srgb,var(--good) 40%,transparent); }
        .chip.on .chip-dot { background:var(--good); }

        /* Second header row: status pills (left, wrap) + What's new ticker (right).
           No backtick characters in this comment: it sits inside a template literal. */
        .hd2 { display:flex; align-items:center; gap:10px; margin-top:8px; padding-top:8px;
               border-top:1px solid var(--border); flex-wrap:wrap; }
        .hd2 .st { display:flex; align-items:center; gap:10px; flex-wrap:wrap; flex:1 1 260px; min-width:0; }
        /* Buy/sell readout — a plain text pair, not a pill, so it reads as "the number"
           rather than another status chip (moved into this row 2026-10-28, see
           _currentRatesHtml). A button since 2026-11-11 (it opens the rate card), so
           button chrome is reset back to reading as plain text; only the chevron and a
           hover tint say it is clickable. */
        .rates-now { display:flex; align-items:center; gap:10px; font:inherit; font-size:11.5px;
                     color:var(--ink2); font-variant-numeric:tabular-nums; cursor:pointer;
                     background:transparent; border:1px solid transparent; border-radius:8px;
                     padding:3px 5px; margin:-3px -5px; -webkit-appearance:none; text-align:left; }
        .rates-now:hover { background:color-mix(in srgb,var(--ink) 6%,transparent);
                           border-color:var(--border); }
        .rates-now:focus-visible { outline:2px solid var(--good); outline-offset:1px; }
        .rates-now[aria-expanded="true"] { background:color-mix(in srgb,var(--ink) 8%,transparent);
                                           border-color:var(--border); }
        .rates-now[aria-expanded="true"] ha-icon { transform:rotate(180deg); }
        .rates-now ha-icon { --mdc-icon-size:14px; color:var(--ink2); flex:0 0 auto;
                             transition:transform .15s ease; }
        .rates-now .rk { font-weight:650; }
        .rates-now b { color:var(--ink); font-weight:650; }

        /* Rate card popup — the plan's full published rate structure, opened by the
           readout above. Same floating shape as .cl-pop/.batt-pop (see .cl-pop for the
           positioning rationale); contents are inert, so no listener of its own. */
        .rates-pop { position:absolute; z-index:20; max-height:min(460px, 70vh); overflow-y:auto;
                     padding:10px 12px 12px; border-radius:12px; background:var(--surface);
                     border:1px solid var(--border); box-shadow:0 10px 30px rgba(0,0,0,.25);
                     display:none; }
        .rates-pop.show { display:block; animation:cl-pop-in .18s ease-out; }
        .rc-hd { display:flex; flex-wrap:wrap; align-items:baseline; gap:6px; }
        .rc-plan { font-size:12.5px; font-weight:700; color:var(--ink); }
        .rc-net { font-size:10.5px; color:var(--ink2); }
        /* The two live numbers, repeated big: the popup is opened from a 11.5px readout,
           so this is where the figure actually becomes legible. */
        .rc-now { display:flex; gap:8px; margin:9px 0 4px; }
        .rc-now-cell { flex:1 1 0; min-width:0; display:flex; flex-direction:column; gap:1px;
                       padding:7px 9px; border-radius:9px; border:1px solid var(--border);
                       background:color-mix(in srgb,var(--ink) 4%,transparent); }
        .rc-now-k { font-size:9.5px; font-weight:700; text-transform:uppercase; letter-spacing:.04em; }
        .rc-now-v { font-size:17px; font-weight:700; color:var(--ink);
                    font-variant-numeric:tabular-nums; }
        .rc-now-sub { font-size:10px; color:var(--ink2); }
        .rc-sec { font-size:10px; font-weight:700; color:var(--ink2); text-transform:uppercase;
                  letter-spacing:.03em; margin:11px 0 3px; }
        .rc-row { display:grid; grid-template-columns:minmax(0,1fr) auto; column-gap:8px;
                  align-items:baseline; padding:4px 7px; border-radius:7px;
                  border-left:2px solid transparent; font-size:11.5px; color:var(--ink); }
        /* The tier in force right now. Tinted, bolder and flagged with a "now" chip —
           three cues, because this is the single thing the popup exists to answer. */
        .rc-row.active { background:color-mix(in srgb,var(--good) 13%,transparent);
                         border-left-color:var(--good); font-weight:650; }
        .rc-lbl { min-width:0; }
        .rc-meta { grid-column:1; font-size:10px; color:var(--ink2); font-weight:400; }
        .rc-val { grid-row:1; grid-column:2; font-variant-numeric:tabular-nums;
                  white-space:nowrap; font-weight:650; }
        .rc-row.credit .rc-val { color:var(--sell); }
        .rc-nowtag { margin-left:6px; font-size:8.5px; font-weight:700; text-transform:uppercase;
                     letter-spacing:.04em; color:#fff; background:var(--good);
                     border-radius:4px; padding:1px 4px; vertical-align:1px; }
        .rc-none { font-size:11px; color:var(--ink2); padding:4px 7px; }
        .rc-note { font-size:10px; line-height:1.45; color:var(--ink2); margin-top:9px;
                   padding-top:7px; border-top:1px solid var(--border); }
        .rc-note.rc-warn { color:var(--ink); background:color-mix(in srgb,var(--gridflow) 10%,transparent);
                           border:none; border-radius:7px; padding:6px 8px; margin:3px 0 5px; }
        .sp { display:inline-flex; align-items:center; gap:5px; font-size:11.5px; font-weight:600;
              line-height:1; padding:4px 9px 4px 7px; border-radius:20px; white-space:nowrap;
              color:var(--ink); background:color-mix(in srgb,var(--ink) 6%,transparent);
              font-variant-numeric:tabular-nums; }
        /* The battery pill renders as a <button> (not <span>) whenever the override
           select resolved (_statusPills' battToggle) — reset button chrome back to
           looking identical to the plain <span> pills either side of it. */
        button.sp { font:inherit; border:none; cursor:pointer; -webkit-appearance:none; }
        button.sp:hover { background:color-mix(in srgb,var(--ink) 11%,transparent); }
        button.sp:focus-visible { outline:2px solid var(--good); outline-offset:1px; }
        .sp ha-icon { --mdc-icon-size:14px; color:var(--ink2); }
        .sp.dim { color:var(--ink2); background:transparent; border:1px dashed var(--border); }
        .sp.run ha-icon { color:var(--solar); }
        .sp.greedy { color:var(--good); background:color-mix(in srgb,var(--good) 12%,transparent); }
        .sp.greedy ha-icon { color:var(--good); animation:sp-breathe 2.4s ease-in-out infinite; }
        .sp.mode-charge ha-icon { color:var(--charge); }
        .sp.mode-discharge ha-icon { color:var(--discharge); }
        .sp.mode-self_use { color:var(--good); background:color-mix(in srgb,var(--good) 12%,transparent); }
        .sp.mode-self_use ha-icon { color:var(--good); }
        .sp.mode-idle { color:var(--idle); background:color-mix(in srgb,var(--idle) 16%,transparent); }
        .sp.mode-idle ha-icon { color:var(--idle); }
        .sp.warn { color:var(--buy); background:color-mix(in srgb,var(--buy) 12%,transparent); }
        .sp.warn ha-icon { color:var(--buy); }
        .sp.paused { color:var(--gridflow); background:color-mix(in srgb,var(--gridflow) 13%,transparent); }
        .sp.paused ha-icon { color:var(--gridflow); }
        .sp.offgrid { color:#fff; background:var(--buy); }
        .sp.offgrid ha-icon { color:#fff; }
        @keyframes sp-breathe { 50% { opacity:.45; } }

        /* Battery Control Override popover — same floating shape as .cl-pop (see
           that rule for the positioning rationale) but with real buttons inside it. */
        .batt-pop { position:absolute; z-index:20; padding:10px 12px; border-radius:12px;
                    background:var(--surface); border:1px solid var(--border);
                    box-shadow:0 10px 30px rgba(0,0,0,.25); display:none; }
        .batt-pop.show { display:block; animation:cl-pop-in .18s ease-out; }
        .batt-pop-hd { font-size:11px; font-weight:700; color:var(--ink2); text-transform:uppercase;
                       letter-spacing:.03em; margin-bottom:4px; }
        .batt-pop-status { font-size:11.5px; color:var(--ink); margin-bottom:9px; }
        .batt-row-lbl { font-size:10px; font-weight:700; color:var(--ink2); text-transform:uppercase;
                     letter-spacing:.02em; flex:0 0 auto; margin-right:2px; }
        .batt-row-unit { font-size:11px; color:var(--ink2); }
        .batt-dur-row, .batt-force-row { display:flex; align-items:center; gap:5px; margin-bottom:8px; }
        .batt-dur { font-size:10.5px; font-weight:600; padding:5px 8px; border:1px solid var(--border);
                     border-radius:7px; background:transparent; color:var(--ink2); cursor:pointer;
                     font-family:inherit; }
        .batt-dur.active { background:var(--good); color:#fff; border-color:var(--good); }
        .batt-dur-custom, .batt-force-w { width:60px; font:inherit; font-size:12px; padding:5px 7px;
                     border:1px solid var(--border); border-radius:7px; margin-left:auto;
                     background:var(--surface); color:var(--ink); }
        .batt-force-w { margin-left:0; }
        .batt-opts { display:flex; flex-wrap:wrap; gap:1px; border:1px solid var(--border);
                     border-radius:9px; overflow:hidden; margin-bottom:6px; }
        .batt-opts .batt-opt { flex:1 1 auto; font-size:10.5px; font-weight:600; padding:6px 8px;
                     border:none; border-left:1px solid var(--border); background:transparent;
                     color:var(--ink2); cursor:pointer; font-family:inherit; }
        .batt-opts .batt-opt:first-child { border-left:none; }
        .batt-opt.active { background:var(--good); color:#fff; }

        /* Two tickers side by side (What's new, Plan updates); they wrap as a pair below
           the pills when the card is narrow, and stack when narrower still. */
        .cls { display:flex; gap:8px; flex:2 1 520px; min-width:0; max-width:900px; margin-left:auto;
               flex-wrap:wrap; }
        .cl { display:flex; align-items:center; gap:8px; flex:1 1 250px; min-width:0;
              padding:3px 4px 3px 3px; border-radius:20px; cursor:pointer;
              font:inherit; color:var(--ink); text-align:left;
              border:1px solid var(--border);
              background:linear-gradient(90deg,
                color-mix(in srgb,var(--good) 10%,transparent), transparent 60%); }
        .cl:hover { border-color:color-mix(in srgb,var(--good) 45%,transparent); }
        .cl { container-type:inline-size; }
        /* A narrow bar keeps its icon (the tooltip names it) and gives the room to the
           entry itself; the count and label come back once there's space for them. */
        @container (max-width: 380px) {
          .cl-lbl, .cl-count { display:none; }
          .cl-hd { padding:3px 5px; }
        }
        .cl:focus-visible { outline:2px solid var(--good); outline-offset:2px; }
        .cl-hd { flex:0 0 auto; display:inline-flex; align-items:center; gap:4px; font-size:10.5px;
                 font-weight:700; letter-spacing:.03em; text-transform:uppercase; color:var(--good);
                 padding:3px 8px; border-radius:20px;
                 background:color-mix(in srgb,var(--good) 14%,transparent); }
        .cl-hd ha-icon { --mdc-icon-size:13px; }
        .cl-viewport { position:relative; flex:1 1 auto; min-width:0; height:20px; overflow:hidden;
                       -webkit-mask-image:linear-gradient(90deg,#000 88%,transparent);
                       mask-image:linear-gradient(90deg,#000 88%,transparent); }
        .cl-viewport .cl-item { position:absolute; inset:0; }
        .cl-item { display:flex; align-items:center; gap:7px; min-width:0; white-space:nowrap; }
        .cl-item.enter { animation:cl-in .45s cubic-bezier(.2,.7,.2,1) both; }
        .cl-item.leave { animation:cl-out .45s cubic-bezier(.4,0,.6,1) both; }
        @keyframes cl-in { from { transform:translateY(100%); opacity:0; } to { transform:none; opacity:1; } }
        @keyframes cl-out { to { transform:translateY(-100%); opacity:0; } }
        .cl-src { flex:0 0 auto; font-size:9.5px; font-weight:700; letter-spacing:.03em;
                  text-transform:uppercase; padding:2px 6px; border-radius:5px; }
        .cl-src.integ { color:var(--charge); background:color-mix(in srgb,var(--charge) 13%,transparent); }
        .cl-src.cloud { color:var(--solar); background:color-mix(in srgb,var(--solar) 16%,transparent); }
        /* Plan updates bar: own accent (the grid/import purple) so the two bars read apart. */
        .cl.cl-plans { background:linear-gradient(90deg,
                         color-mix(in srgb,var(--gridflow) 12%,transparent), transparent 60%); }
        .cl.cl-plans:hover { border-color:color-mix(in srgb,var(--gridflow) 50%,transparent); }
        .cl.cl-plans .cl-hd { color:var(--gridflow);
                              background:color-mix(in srgb,var(--gridflow) 15%,transparent); }
        .cl-src.pu-added { color:var(--good); background:color-mix(in srgb,var(--good) 13%,transparent); }
        .cl-src.pu-corrected { color:var(--gridflow); background:color-mix(in srgb,var(--gridflow) 14%,transparent); }
        .cl-src.pu-verified { color:var(--ink2); background:color-mix(in srgb,var(--ink) 8%,transparent); }
        .cl-src.pu-flagged, .cl-src.pu-removed { color:var(--buy); background:color-mix(in srgb,var(--buy) 13%,transparent); }
        .cl-src.mine { color:#fff; background:var(--good); }
        .cl-date { flex:0 0 auto; font-size:11px; color:var(--ink2); font-variant-numeric:tabular-nums; }
        .cl-title { font-size:12px; font-weight:550; overflow:hidden; text-overflow:ellipsis; min-width:0; }
        .cl-count { flex:0 0 auto; font-size:10px; color:var(--ink2); font-variant-numeric:tabular-nums;
                    padding-right:6px; }
        .cl-pop { position:absolute; left:16px; width:min(520px, calc(100% - 32px)); max-height:320px;
                  overflow-y:auto; z-index:20; padding:6px; border-radius:12px;
                  background:var(--surface); border:1px solid var(--border);
                  box-shadow:0 10px 30px rgba(0,0,0,.25); display:none; }
        .cl-pop.show { display:block; animation:cl-pop-in .18s ease-out; }
        @keyframes cl-pop-in { from { opacity:0; transform:translateY(-4px); } }
        .cl-pop-hd { font-size:11px; font-weight:700; color:var(--ink2); text-transform:uppercase;
                     letter-spacing:.03em; padding:4px 8px 6px; }
        .cl-row { display:block; padding:6px 8px; border-radius:8px; color:var(--ink);
                  text-decoration:none; }
        .cl-row .cl-title { white-space:normal; }
        .cl-row .cl-item { white-space:normal; align-items:baseline; }
        a.cl-row:hover { background:color-mix(in srgb,var(--ink) 6%,transparent); }
        @media (prefers-reduced-motion: reduce) {
          .cl-item.enter, .cl-item.leave, .sp.greedy ha-icon, .cl-pop.show { animation:none; }
          .cl-item.leave { display:none; }
        }

        /* Daily Target (§9b) — relocated here 2026-09-22. Header content (solar chips,
           master slider, expand button) is spliced directly into .hd above as its own
           direct children — see _dtInlineHtml() — so it's part of the SAME row as the
           title/badge, not a second row below it. .dt-block below is only the expanded
           per-device panel, which legitimately gets its own space underneath. */
        .dt-block { margin-top:10px; padding-top:10px; border-top:1px solid var(--border); }
        /* Single-line chip — icon + value only, condition/label live in the title=""
           tooltip. The first pass's 3-line box (icon + label + value + condition) was
           part of why two rows were unavoidable at normal card widths. */
        .dt-solar-chip { flex:0 0 auto; display:flex; align-items:center; gap:5px;
                        border:1px solid var(--border); border-radius:20px; padding:4px 9px; }
        .dt-solar-chip ha-icon { --mdc-icon-size:16px; color:var(--good); flex:0 0 auto; }
        .dt-solar-chip.dim ha-icon { color:var(--ink2); opacity:.5; }
        .dt-solar-value { font-size:12px; font-weight:650; color:var(--ink); white-space:nowrap; }
        /* Compact master control — label + slider + % inline, no wrapping kWh readout
           (unlike .dt-slider-wrap/.dt-meta below, which the per-device panel rows use and
           deliberately DO force the readout onto its own line). flex:1 1 … so it's the
           element that actually grows to fill whatever room is left in the row. */
        .dt-master-inline { display:flex; align-items:center; gap:7px; flex:1 1 140px; min-width:110px; }
        .dt-master-inline input[type=range] { flex:1 1 auto; accent-color:var(--good); }
        .dt-master-name { font-size:12px; font-weight:600; color:var(--ink); flex:0 0 auto; white-space:nowrap; }
        .dt-slider-wrap { display:flex; align-items:center; gap:8px; flex:1 1 140px; min-width:120px; }
        .dt-slider-wrap input[type=range] { flex:1 1 auto; accent-color:var(--good); }
        .dt-pct { font-size:12.5px; font-weight:600; color:var(--ink); width:38px; text-align:right;
                  font-variant-numeric:tabular-nums; }
        .dt-meta { font-size:10.5px; color:var(--ink2); flex:0 0 100%; }
        .dt-meta.dt-note { color:var(--buy); }
        .dt-expand-btn { display:flex; align-items:center; justify-content:center;
                         width:26px; height:26px; border-radius:7px; border:1px solid var(--border);
                         background:transparent; color:var(--ink2); cursor:pointer; flex:0 0 auto; }
        .dt-expand-btn:hover { border-color:var(--good); color:var(--good); }
        .dt-panel { margin-top:8px; display:flex; flex-direction:column; gap:2px; }
        .dt-row { display:flex; align-items:center; gap:10px; padding:7px 2px;
                  border-top:1px solid var(--border); flex-wrap:wrap; }
        .dt-info { flex:1 1 110px; min-width:0; }
        .dt-name { font-size:12.5px; font-weight:550; color:var(--ink); }
        .dt-reset-btn { font-size:10px; font-weight:600; padding:3px 7px; border-radius:6px;
                        border:1px solid var(--border); background:transparent; color:var(--ink2);
                        cursor:pointer; font-family:inherit; flex:0 0 auto; }
        .dt-reset-btn:hover { border-color:var(--good); color:var(--good); }
        .dt-following { font-size:10px; font-weight:500; padding:3px 7px; color:var(--ink2);
                        opacity:.75; flex:0 0 auto; }
        .dt-empty { padding:8px 2px; font-size:11.5px; color:var(--ink2); }

        /* Load control (FEATURES.md §6/§6a) — merged into the per-device panel 2026-09-24
           from grid-lens-load-control-card.js's own row. Ported verbatim from that card's
           CSS with every class 'dt-'-prefixed: this card's OWN '.row' already means
           something else ('.modeline .row', the mode-transition timeline below), so bare
           class names here would leak through that compound selector and corrupt it — see
           chart-common.js's "Load control helpers" section header for the full story.
           NOTE: no backtick characters anywhere in this comment block — it lives inside
           this method's own shadowRoot.innerHTML template literal, so a literal backtick
           here closes that string early and corrupts everything after it (found live
           2026-09-24, a Firefox "SyntaxError: unexpected token: identifier" thrown loading
           this exact file). '.card { position: relative }' is needed for the tooltip's own
           position math (attachTooltip below) — this card had no tooltip before this merge. */
        .card { position: relative; }
        .dt-row .gbar { flex: 0 0 auto; width: 42px; height: 4px; border-radius: 2px;
                background: var(--border); overflow: hidden; }
        .dt-row .gbar > span { display: block; height: 100%; background: var(--good); }
        .dt-row .greedy-line { font-size: 11px; color: var(--ink2); opacity: .8; margin-top: 1px;
                            display: flex; align-items: center; gap: 6px; }
        .dt-row .greedy-line.active { color: var(--good); opacity: 1; }
        .dt-row .soc-cap { font-size: 11px; color: var(--buy); opacity: .9; margin-top: 1px;
                        display: flex; align-items: center; gap: 5px; }
        .dt-row .soc-cap ha-icon { --mdc-icon-size: 14px; }
        /* AC output ceiling line — same "why is this being limited" shape as .soc-cap
           above, different cause (inverter/plant AC-side ceiling, not SOC). */
        .dt-row .ac-cap { font-size: 11px; color: var(--buy); opacity: .9; margin-top: 1px;
                       display: flex; align-items: center; gap: 5px; }
        .dt-row .ac-cap ha-icon { --mdc-icon-size: 14px; }
        .dt-sw { position: relative; flex: 0 0 auto; width: 40px; height: 22px; border-radius: 12px;
              background: var(--border); cursor: pointer; transition: background .15s ease; }
        .dt-sw::after { content: ''; position: absolute; top: 2px; left: 2px; width: 18px; height: 18px;
              border-radius: 50%; background: var(--surface); box-shadow: 0 1px 3px rgba(0,0,0,.3);
              transition: transform .15s ease; }
        .dt-sw.on { background: var(--good); }
        .dt-sw.on::after { transform: translateX(18px); }
        .dt-sw.unavail { opacity: .45; cursor: default; }
        .dt-ovr { display: flex; gap: 0; flex: 0 0 auto; border: 1px solid var(--border);
               border-radius: 9px; overflow: hidden; }
        .dt-ovr button { font-size: 10.5px; font-weight: 600; padding: 4px 9px; border: none;
               background: transparent; color: var(--ink2); cursor: pointer;
               font-family: inherit; border-left: 1px solid var(--border); }
        .dt-ovr button:first-child { border-left: none; }
        .dt-ovr button.active { background: var(--good); color: #fff; }
        .dt-ovr button.active.off { background: var(--buy); }
        .dt-ovr.disabled { cursor: not-allowed; }
        .dt-ovr.disabled button { opacity: .4; cursor: not-allowed; }
        .dt-greedy { display: flex; gap: 4px; flex: 0 0 auto; }
        .dt-greedy .dt-gbtn { display: flex; align-items: center; justify-content: center;
               width: 26px; height: 26px; border-radius: 7px; border: 1px solid var(--border);
               background: transparent; color: var(--ink2); cursor: pointer; }
        .dt-gbtn.on { background: var(--good); color: #fff; border-color: var(--good); }
        /* Show/Hide-on-Power-Flow toggle (visibilityToggleHtml) — see that function's own
           comment for why this inverts the Greedy icons' ".on = highlighted" convention. */
        .dt-gbtn.hidden { background: var(--buy); color: #fff; border-color: var(--buy); }
        .dt-gbtn ha-icon { --mdc-icon-size: 15px; }
        .dt-gbtn.disabled { opacity: .35; cursor: not-allowed; }
        .dt-boost { display: flex; align-items: center; gap: 3px; flex: 0 0 auto;
               border: 1px solid var(--border); border-radius: 7px; padding: 3px 7px; }
        .dt-boost.active { border-color: var(--good); }
        .dt-boost.over { border-color: var(--buy); }
        .dt-boost-cap { font-size: 10px; font-weight: 600; color: var(--buy); white-space: nowrap; }
        .dt-boost-input { width: 42px; border: none; background: transparent; color: var(--ink);
               font-size: 12px; font-family: inherit; text-align: right; }
        .dt-boost-input::-webkit-outer-spin-button, .dt-boost-input::-webkit-inner-spin-button { margin: 0; }
        .dt-boost-unit { font-size: 10px; color: var(--ink2); }
        .dt-modcur { font-size: 11px; font-weight: 600; color: var(--ink); white-space: nowrap;
               border: 1px solid var(--border); border-radius: 7px; padding: 3px 8px;
               flex: 0 0 auto; font-variant-numeric: tabular-nums;
               min-width: 100px; box-sizing: border-box; text-align: center; }
        .dt-maxcur { display: flex; align-items: center; gap: 3px; flex: 0 0 auto;
               border: 1px solid var(--border); border-radius: 7px; padding: 3px 7px;
               min-width: 84px; box-sizing: border-box; }
        .dt-maxcur-label { font-size: 10px; color: var(--ink2); }
        .dt-maxcur-input { width: 32px; border: none; background: transparent; color: var(--ink);
               font-size: 12px; font-family: inherit; text-align: right; }
        .dt-maxcur-input::-webkit-outer-spin-button, .dt-maxcur-input::-webkit-inner-spin-button { margin: 0; }
        .dt-maxcur-unit { font-size: 10px; color: var(--ink2); }
        .dt-modcur.ph, .dt-maxcur.ph, .dt-gbtn.ph { visibility: hidden; border-color: transparent; }
        /* Daily-kWh chart — smooth gradient area/line (2026-09-24, replacing the original
           discrete-bar version), matching the same rewrite in
           grid-lens-load-control-card.js's own copy for the same reason: rows here are
           sorted by average daily consumption too (see the hass setter), and each row is
           the only thing on its own line at normal card widths, so there's a full line's
           width to give this. Sizing is CSS-driven (flex-grow + explicit SVG height)
           rather than data-driven — a device with less history than another never changes
           this element's own footprint, which is what actually caused the 2026-09-24
           row-misalignment bug this replaces (see FEATURES.md §6b). */
        .dt-spark { display: flex; flex-direction: column; gap: 4px; flex: 1 1 260px; min-width: 220px; }
        .dt-spark-hd { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
        .dt-spark-title { font-size: 10px; color: var(--ink2); text-transform: uppercase; letter-spacing: .02em; }
        .dt-spark-avg { font-size: 11px; font-weight: 600; color: var(--ink); white-space: nowrap; }
        .dt-spark-svg { width: 100%; height: 72px; display: block; }
        .dt-spark-loading { opacity: .35; }
        .dt-spark-empty { display: flex; align-items: center; justify-content: center;
                       font-size: 11px; color: var(--ink2); font-style: italic; }
        .dt-est-toggle.on { background: var(--ink); color: var(--surface); border-color: var(--ink); }
        .dt-est-panel { flex: 1 1 100%; margin: 2px 0 6px 34px; padding: 10px 12px;
               border: 1px solid var(--border); border-radius: 9px; background: var(--panel-bg, rgba(127,127,127,.06)); }
        .dt-est-stats { display: flex; flex-wrap: wrap; gap: 8px 18px; margin-bottom: 8px; }
        .dt-est-stat { display: flex; flex-direction: column; gap: 1px; }
        .dt-est-stat .v { font-size: 13px; font-weight: 600; color: var(--ink); font-variant-numeric: tabular-nums; }
        .dt-est-stat .l { font-size: 9.5px; color: var(--ink2); text-transform: uppercase; letter-spacing: .02em; }
        .dt-est-chart { margin: 4px 0 8px; }
        .dt-est-chart .chart-svg { width: 100%; height: 90px; display: block; }
        .dt-est-empty { font-size: 11.5px; color: var(--ink2); font-style: italic; padding: 4px 0; }
        .dt-est-samples { display: flex; flex-direction: column; gap: 3px; }
        .dt-est-sample-hd { font-size: 9.5px; color: var(--ink2); text-transform: uppercase; letter-spacing: .02em; margin-bottom: 2px; }
        .dt-est-sample { display: flex; align-items: center; gap: 8px; font-size: 11.5px; color: var(--ink); padding: 2px 0; }
        .dt-est-sample .t { color: var(--ink2); flex: 0 0 64px; }
        .dt-est-sample .d { flex: 0 0 64px; font-variant-numeric: tabular-nums; }
        .dt-est-sample .r { flex: 1 1 auto; font-size: 10.5px; }
        .dt-est-sample.ok .r { color: var(--good); }
        .dt-est-sample.rej .r { color: var(--buy); }
        [data-tip] { outline: none; }
        [data-tip]:focus-visible { box-shadow: 0 0 0 2px var(--good); border-radius: 4px; }
        .dt-tt-pop { position: absolute; left: 0; top: 0; transform: translate(-50%, calc(-100% - 8px));
               background: var(--ink); color: var(--surface); font-size: 11px; font-weight: 500;
               line-height: 1.4; padding: 6px 9px; border-radius: 7px; max-width: 230px;
               white-space: normal; pointer-events: none; opacity: 0; visibility: hidden;
               box-shadow: 0 4px 14px rgba(0,0,0,.28); z-index: 30; transition: opacity .08s ease; }
        .dt-tt-pop.show { opacity: 1; visibility: visible; }
      </style>
      <div class="card"><div class="body"></div><div class="cl-pop"></div><div class="batt-pop"></div><div class="rates-pop"></div><div class="dt-tt-pop"></div></div>
    `;
    // Delegated: _paint() replaces .body's innerHTML on every repaint, so per-element
    // listeners would be torn off. The listeners live on .body, which survives.
    const body = this.shadowRoot.querySelector('.body');
    if (body) {
      body.addEventListener('click', (ev) => this._onChipClick(ev));
      body.addEventListener('click', (ev) => this._onClToggleClick(ev));
      body.addEventListener('click', (ev) => this._onBattToggleClick(ev));
      body.addEventListener('click', (ev) => this._onRatesToggleClick(ev));
      body.addEventListener('click', (ev) => this._onDtExpandClick(ev));
      body.addEventListener('click', (ev) => this._onDtResetClick(ev));
      body.addEventListener('pointerdown', (ev) => this._onDtSliderPointerDown(ev));
      body.addEventListener('input', (ev) => this._onDtSliderInput(ev));
      body.addEventListener('change', (ev) => this._onDtSliderChange(ev));
      body.addEventListener('click', (ev) => this._onDtEstToggleClick(ev));
      body.addEventListener('click', (ev) => this._onDtGreedyClick(ev));
      body.addEventListener('click', (ev) => this._onDtOverrideClick(ev));
      body.addEventListener('click', (ev) => this._onDtSwitchClick(ev));
      body.addEventListener('change', (ev) => this._onDtBoostInputChange(ev));
      body.addEventListener('keydown', (ev) => this._onDtBoostInputKeydown(ev));
      body.addEventListener('change', (ev) => this._onDtMaxCurInputChange(ev));
      body.addEventListener('keydown', (ev) => this._onDtMaxCurInputKeydown(ev));
    }
    // .batt-pop sits outside .body (see the block comment above _battPopHtml) so its
    // own listener has to be bound directly to it, once, here — unlike .cl-pop it has
    // clickable contents (the override buttons + custom-minutes field).
    const battPop = this.shadowRoot.querySelector('.batt-pop');
    if (battPop) {
      battPop.addEventListener('click', (ev) => this._onBattOptionClick(ev));
      battPop.addEventListener('change', (ev) => this._onBattCustomChange(ev));
    }
    attachTooltip(this.shadowRoot, { popupClass: 'dt-tt-pop' });
  }

  _paint() {
    if (this._dtDragEid) {
      // A repaint landed mid-drag — rebuilding .body's innerHTML would destroy the
      // <input type=range> the user is actively holding, which is exactly the drag
      // the reported "snaps back on release" bug traced to. Defer it; _dtSliderPointerUp
      // runs the deferred repaint once the drag ends.
      this._dtRepaintPending = true;
      return;
    }
    const body = this.shadowRoot && this.shadowRoot.querySelector('.body');
    if (!body) return;
    const s = this._summary || {};

    const title = this._config.title ? esc(this._config.title) : 'Battery Plan &amp; SOC Forecast';
    const header = `
      <div class="hd">
        <div class="hd-plan">
          <div class="title">${title}</div>
          <div class="sub">${s.plan_name ? esc(s.plan_name) : 'Grid Lens advisory'}${s.solver ? ' · ' + esc(s.solver) : ''}${s.generated_at ? ' · ' + fmtTime(s.generated_at) : ''}</div>
        </div>
        ${this._dtInlineHtml()}
        <div class="hd-right">
          ${this._toggleChipsHtml()}
          ${Date.now() < this._optDotUntil ? '<span class="opt-dot" title="Optimizer is running — recalculating the plan now"></span>' : ''}
          ${(() => { const b = this._statusBadge(); return `<div class="badge ${b.cls}"${b.tip ? ` title="${esc(b.tip)}"` : ''}>${esc(b.text)}</div>`; })()}
        </div>
      </div>
      ${this._hd2Html()}
      ${this._dtExpandedHtml()}`;

    if (this._config.compact) {
      body.innerHTML = header;
      this._syncClPop();
      this._syncBattPop();
      this._syncRatesPop();
      return;
    }

    if (!this._traj || s.status !== 'ok') {
      body.innerHTML = header +
        `<div class="waiting">Advisory plan not available yet${s.reason ? '<br><span class="sub">' + esc(s.reason) + '</span>' : ''}</div>`;
      this._syncClPop();
      this._syncBattPop();
      this._syncRatesPop();
      return;
    }

    const dnames = this._deferNames || [];
    // Matches the Power Flow card's own per-device colour assignment (a hot-water device
    // gets a dedicated colour pulled out of the rotation) — see deferColorFor() in chart-common.js.
    const deferColor = (i) => deferColorFor(dnames, i);

    body.innerHTML = header +
      `<div class="sec"><h4>Control-mode timeline (EMS)</h4>
        <div style="display:flex;gap:16px;flex-wrap:wrap">
          <div style="flex:1;min-width:200px">
            <div style="font-size:11px;color:var(--ink2);margin-bottom:6px">Planned (forecast)</div>
            ${this._modeTimelineHtml()}
          </div>
          <div style="flex:1;min-width:200px">
            <div style="font-size:11px;color:var(--ink2);margin-bottom:6px">Applied (real-time)</div>
            ${this._appliedModeHtml()}
          </div>
        </div>
      </div>
      ${dnames.length ? `
      <div class="sec"><h4>Deferrable loads — recommended on/off</h4>
        <div style="display:flex;gap:16px;flex-wrap:wrap">
          ${dnames.map((nm, i) => `
            <div style="flex:1;min-width:200px">
              <div style="font-size:11px;color:var(--ink2);margin-bottom:6px">${esc(nm)}</div>
              ${this._deferTimelineHtml(i, deferColor(i))}
            </div>`).join('')}
        </div>
      </div>` : ''}
      <div class="note">See the SOC/Power chart cards for the solar/load/price forecast validation. All series are the forecast for the current plan (${s.plan_name ? esc(s.plan_name) : '—'}).</div>`;
    this._syncClPop();
    this._syncBattPop();
    this._syncRatesPop();
  }

  _modeTransitions() {
    const t = this._traj || [];
    const stepMs = this._stepMs();
    const out = [];
    let prev = null;
    for (const row of t) {
      const a = execMode(row, stepMs);
      if (a !== prev) {
        out.push({ ms: new Date(row.start).getTime(), action: a, reason: reasonFor(row, a) });
        prev = a;
      }
    }
    return out;
  }

  _modeTimelineHtml() {
    const trans = this._modeTransitions();
    if (!trans.length) return '<div class="sub">No plan data.</div>';
    const today = new Date();
    const items = trans.map(x =>
      `<li>` +
        `<div class="row"><span class="dot" style="background:${MODE_COLORS[x.action] || 'var(--idle)'}"></span>` +
        `<span class="t">${fmtDayHour(x.ms, today)}</span><span class="arrow">&rarr;</span>` +
        `<span class="m">${esc(modeLabel(x.action))}</span></div>` +
        `<div class="reason">${esc(x.reason)}</div>` +
      `</li>`
    ).join('');
    return `<ul class="modeline">${items}</ul>`;
  }

  // Recommended on/off for deferrable device i in a given trajectory row. Devices like
  // an EV charger or pool pump are physically only ever fully-on or off, but the LP's
  // def_i is a continuous kWh-per-slot variable — a slot can legitimately land on a
  // fractional value (e.g. 0.3 of a 1.8kW max) that has no direct on/off reading. Judge
  // it against the device's own rated power (deferrable_max_kw) the same way execMode()
  // judges a charge/discharge slot against the battery's power_w — >=50% of max counts
  // as "on". Falls back to an absolute 0.05kW floor (matches AdvisoryPlanner's own
  // power_threshold_kw default) if an older sensor payload predates deferrable_max_kw.
  _deferMode(i, row) {
    const kwScale = 3600000 / this._stepMs();
    const kw = (+row[`defer_${i}`] || 0) * kwScale;
    const maxKw = (this._deferMaxKw && this._deferMaxKw[i]) || 0;
    return maxKw > 0 ? (kw >= 0.5 * maxKw ? 'on' : 'off') : (kw >= 0.05 ? 'on' : 'off');
  }

  _deferTransitions(i) {
    const t = this._traj || [];
    const out = [];
    let prev = null;
    for (const row of t) {
      const m = this._deferMode(i, row);
      if (m !== prev) { out.push({ ms: new Date(row.start).getTime(), mode: m }); prev = m; }
    }
    return out;
  }

  _deferTimelineHtml(i, color) {
    const trans = this._deferTransitions(i);
    if (!trans.length) return '<div class="sub">No plan data.</div>';
    const today = new Date();
    const items = trans.map(x =>
      `<li><div class="row">` +
        `<span class="dot" style="background:${x.mode === 'on' ? color : 'var(--idle)'}"></span>` +
        `<span class="t">${fmtDayHour(x.ms, today)}</span><span class="arrow">&rarr;</span>` +
        `<span class="m">${x.mode === 'on' ? 'Recommended ON' : 'Off'}</span>` +
      `</div></li>`
    ).join('');
    return `<ul class="modeline">${items}</ul>`;
  }

  _appliedModeHtml() {
    if (!this._applied || !this._applied.action) {
      return '<div class="sub">Not yet applied.</div>';
    }
    const a = this._applied.action;
    const power = this._applied.power_w ? ` · ${Math.round(this._applied.power_w)} W` : '';
    const time = this._applied.at ? fmtTime(this._applied.at) : '—';
    return `
      <ul class="modeline">
        <li>
          <span class="dot" style="background:${MODE_COLORS[a] || 'var(--idle)'}"></span>
          <span class="m">${esc(modeLabel(a))}</span>
          <span class="t" style="margin-left:auto;text-align:right">${time}${power}</span>
        </li>
      </ul>
      <div class="note" style="margin-top:4px">Executor's real-time command — confirms control is active and following the plan.</div>
    `;
  }
}

customElements.define('grid-lens-advisory-card', GridLensAdvisoryCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: 'grid-lens-advisory-card',
  name: 'Grid Lens Advisory',
  description: 'Battery plan status, control-mode timeline, and deferrable-load recommendations.',
});
