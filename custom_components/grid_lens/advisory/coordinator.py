"""AdvisoryCoordinator — periodic forecast + optimize, read-only (no battery writes).

Runs independently of the main plan-comparison coordinator on its own timer. It reuses
the main coordinator's already-detected current plan for rates, so it never re-runs the
heavy comparison. Every failure is caught and surfaced as a status string — advisory mode
must never disturb the rest of the integration.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .. import charge_target as ct
from .. import charge_timing_preference as ctp
from ..battery_optimizer import BatteryOptimizer
from ..const import (
    CONF_ENERGY_SENSOR,
    CONF_GRID_EXPORT_SENSOR,
    CONF_HAS_DEMAND_TARIFF,
    CONF_SHADE_CORRECTION_ENABLED,
    DEFAULT_DEMAND_WINDOW_HOURS,
    DOMAIN,
)
from ..schedule_grid import rolling_window_hours
from .demand import (
    billing_days_remaining,
    days_to_season_end,
    demand_window_predicate,
    month_start_local,
    peak_from_hourly_samples,
)
from .forecast import FlatLoadForecaster, ForecastProvider, HourOfDayLoadForecaster
from .load_history import build_hour_of_day_load
from .planner import AdvisoryPlanner, _BONUS_VALUE_PER_KWH
from .rates import PlanRateForecaster
from .today_cash import async_attach_actual_cash
from ..retailer_plans import build_rate_caps, build_conditional_credits, build_rate_card

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(minutes=2)
# While we can't yet produce a plan (SOC/forecast/plan not up after a restart), poll
# fast so the card recovers within seconds of its dependencies arriving instead of
# waiting for the next slow tick. The Sigen SOC sensor in particular can take several
# minutes to appear after a HAOS restart.
WAITING_INTERVAL = timedelta(seconds=20)
# DataUpdateCoordinator's own async_request_refresh() is debounced by a REQUEST_REFRESH_
# DEFAULT_COOLDOWN of 10s — fine for a coordinator no one manually pokes, but reoptimize.py
# exists precisely so a dashboard change re-plans "right away" (see FEATURES.md §3b). At
# the 10s default, only the FIRST of several changes made within 10s of each other runs
# immediately; the rest collapse into one trailing catch-up run at the 10s mark, which
# read as "the immediate re-optimize only works once" (found live 2026-09-23 testing the
# optimizing-dot dwell fix — the dot really did stop reappearing, not just render wrong).
# Short enough that repeat manual triggers each feel immediate, long enough that a
# slider firing several onInput events per second still collapses to one solve.
REOPTIMIZE_DEBOUNCE_COOLDOWN = 1.5
STORE_VERSION = 1
# Only restore a persisted plan this fresh — beyond it the forward horizon is stale
# enough that a blank card until the first live run is preferable.
CACHE_MAX_AGE = timedelta(hours=12)
META_REFRESH = timedelta(minutes=2)  # how often to refresh plan + load history
# The main coordinator owns plan_data and has no fast self-retry when its startup fetch
# fails. When we can't get a current plan, nudge it — but no more than this often, so a
# genuinely misconfigured plan doesn't drive a recalc loop.
MAIN_KICK_INTERVAL = timedelta(minutes=5)
# 36h so the horizon always contains the NEXT export window (tomorrow's 17:30-19:30),
# giving the optimizer a reason to STORE tomorrow-morning's solar instead of dumping it
# to the grid at $0. A 24h horizon ends ~1h before that peak and produces nonsensical
# $0 exports of surplus solar. (Terminal-SOC end-of-horizon artifact still applies at the
# far tail — see TODO; mitigated by re-optimising every 10 min.)
HORIZON_HOURS = 36
SLOT_MINUTES = 30  # 30-min resolution captures Flow Power's 17:30-19:30 boundaries

# Sensible defaults for this deployment (overridable via entry.data later).
DEFAULT_SOC_SENSOR = "sensor.sigen_0_plant_battery_soc"
DEFAULT_LOAD_SENSOR = "sensor.sigen_0_lifetime_consumed_energy"


class AdvisoryCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, _LOGGER, name=f"{DOMAIN}_advisory", update_interval=UPDATE_INTERVAL,
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REOPTIMIZE_DEBOUNCE_COOLDOWN, immediate=True,
            ),
        )
        self.entry = entry
        # True for the duration of an in-flight _run() — the immediate-reoptimize feature
        # (see reoptimize.py) and the card's "optimizing" indicator both read this. Flipped
        # (and pushed via async_update_listeners) around the try/finally in
        # _async_update_data below, since a run can take a few seconds and callers want to
        # know it's happening before the new plan lands, not just after.
        self.is_optimizing = False
        self._plan = None
        # Period-to-date free-tier usage for a capped rate whose allowance didn't
        # start today (a pooled or weekly/monthly cap). Reading it means walking a
        # month of hourly statistics, and the answer is fixed until midnight, so
        # today_cash keeps it here rather than re-deriving it every tick.
        self._cap_seed_cache: dict = {}
        self._load_forecaster = FlatLoadForecaster()
        self._meta_refreshed = None
        self._last_main_kick = None  # rate-limits _request_main_refresh()
        # Persists the last successful plan so the card can render it immediately after a
        # restart (see async_load_cached / _persist), rather than sitting blank until the
        # first live optimisation completes.
        self._store = Store(hass, STORE_VERSION, f"{DOMAIN}_advisory_{entry.entry_id}")
        self._deferrable_params = []  # [{name, daily_kwh, max_kw}] from history
        # Learned driving profile per SOC sensor (soc_min.drain_profile_from_history):
        # {soc_sensor_id: (computed_at_utc, (hod_pct, days) | None)}, refreshed hourly.
        self._soc_drain_cache: dict = {}
        # Combined deferrable energy by hour-of-day (avg kWh/hour, 24-length). The
        # whole-home load sensor already meters these devices, so this is subtracted from
        # the base-load vector before optimising to avoid double-counting them (see
        # _subtract_deferrable_from_load).
        self._deferrable_load_hod = [0.0] * 24

    # ------------------------------------------------------------------ config
    def _cfg(self, key: str, default):
        return self.entry.data.get(key, default)

    def _soc_sensor(self) -> str:
        return self._cfg("battery_soc_sensor", "") or DEFAULT_SOC_SENSOR

    def _shade_factors(self) -> list | None:
        """24-length hour-of-day derate curve from shade_correction.py, or None when the
        feature is off/unconfigured — see that module's docstring. Reads the coordinator
        directly rather than caching it here, since __init__.py rebuilds it fresh on
        every options-flow reload (same entry.entry_id-keyed hass.data lookup every
        other cross-coordinator reference in this file uses)."""
        shade = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_shade_correction")
        if shade is None or not self._cfg(CONF_SHADE_CORRECTION_ENABLED, False):
            return None
        return shade.factors

    def _read_soc(self) -> float | None:
        st = self.hass.states.get(self._soc_sensor())
        if st is None or st.state in ("unknown", "unavailable", None):
            return None
        try:
            return float(st.state)
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------------ plan
    def _current_plan(self):
        """Build the CONFIGURED current plan directly from API data (deterministic).

        Keyed by the ``current_plan`` id, so we never silently fall back to the wrong
        plan while the main coordinator's async current-plan detection is still running.
        Returns None (→ retry) rather than guessing.
        """
        main = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id)
        calc = getattr(main, "calculator", None)
        plan_data = getattr(calc, "plan_data", None) if calc else None
        if not plan_data:
            return None

        from ..retailer_plans import PlanFromData, _prepare_plan_data

        plan_id = self.entry.data.get("current_plan")
        if plan_id and plan_id in plan_data:
            # Merge the network operator's demand-charge / controlled-load fields
            # in the same way the comparison path does (plans_from_api_data) —
            # PlanFromData on the raw dict alone leaves demand_charge_per_kw_per_day
            # at 0 and demand_window None, so the advisory LP could never shave a
            # demand peak on a demand-tariff plan.
            network_operators = getattr(calc, "network_operators", None) or {}
            return PlanFromData(
                _prepare_plan_data(plan_id, plan_data[plan_id], network_operators)
            )

        # Secondary: match the main coordinator's detected name. Never guess plans[0].
        current_name = (main.data or {}).get("current_plan_name") if main and main.data else None
        if current_name:
            try:
                for p in calc._get_plans():
                    if f"{p.retailer} - {p.plan_name}" == current_name:
                        return p
            except Exception:  # noqa: BLE001
                pass
        return None

    def _request_main_refresh(self) -> None:
        """Ask the main plan-comparison coordinator to re-fetch, rate-limited.

        Fire-and-forget: its recalc can take seconds and must not stall this tick.
        ``async_request_refresh`` is itself debounced, so the interval here only stops
        a misconfigured (never-resolvable) plan from queuing a recalc every few minutes
        indefinitely.
        """
        main = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id)
        if main is None or not hasattr(main, "async_request_refresh"):
            return
        now = dt_util.utcnow()
        if self._last_main_kick and (now - self._last_main_kick) < MAIN_KICK_INTERVAL:
            return
        self._last_main_kick = now
        _LOGGER.debug(
            "Advisory: current plan unavailable — requesting main coordinator refresh"
        )
        self.entry.async_create_background_task(
            self.hass, main.async_request_refresh(), name="grid_lens_advisory_kick_main"
        )

    def invalidate_meta(self) -> None:
        """Force the next ``_run()`` to call ``_refresh_meta()`` regardless of
        META_REFRESH's normal ~2 min throttle — called by ``reoptimize.py`` before an
        immediate re-run.

        Daily Target and Today Boost are only re-read from their stores inside
        ``_deferrable_device_params()``, which itself only runs from ``_refresh_meta()``.
        Under the old periodic-only tick, that ~2 min throttle was invisible: the tick
        cadence and the throttle window were the same length, so metadata refreshed on
        nearly every tick anyway. The immediate-reoptimize feature broke that coincidence
        — a Daily Target change re-triggered ``_run()`` right away, but without this,
        ``_run()`` would silently keep solving against the deferrable params from up to
        2 minutes ago, producing an identical plan and no visible chart update even
        though the sensor's ``generated_at`` (and the optimizing dot) both looked fresh.
        Found live 2026-09-24: a Daily Target flip 20%→100%→back produced a byte-identical
        trajectory across the "immediate" re-run.
        """
        self._meta_refreshed = None

    async def _refresh_meta(self) -> None:
        """Refresh the current plan + load history (infrequent)."""
        self._plan = self._current_plan()
        if self._plan is None:
            # Don't just spin on WAITING_INTERVAL forever — the main coordinator may be
            # sitting on an empty plan_data from a failed startup fetch with nothing else
            # about to refresh it. Nudge it (rate-limited).
            self._request_main_refresh()
        # Deferrable params (and their hour-of-day energy) MUST be fetched before the base
        # load so we can subtract the double-counted deferrable energy out of it below.
        self._deferrable_params = await self._deferrable_device_params()
        vector = await build_hour_of_day_load(
            self.hass, self._cfg("load_sensor", "") or DEFAULT_LOAD_SENSOR
        )
        if vector:
            # Dedup: the whole-home load sensor already includes the EV + Sigen smart-load,
            # so subtract each deferrable device's historical energy before this becomes the
            # base-load forecaster. Otherwise that demand is counted twice — once in the base
            # load AND again as the LP deferrable variables — inflating on-site demand by
            # ~15 kWh/day and forcing phantom grid-charging. Mirrors the main engine's
            # plan_calculator._subtract_ev_from_load (plan_calculator.py:219).
            vector = self._subtract_deferrable_from_load(vector)
            self._load_forecaster = HourOfDayLoadForecaster(vector)
        self._meta_refreshed = dt_util.utcnow()

        # Retry the hardware discharge-floor push every tick until it lands — covers
        # the case where async_setup_entry's one-shot attempt ran before the inverter's
        # entity surface was up (e.g. the sigenergy2mqtt bridge hadn't published yet).
        # Independent of entitlement below: it's a pure safety configuration, not a
        # monetized actuation. Cheap no-op once already set (see
        # BatteryController.async_push_safety_floor).
        control_mgr = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_control")
        if control_mgr is not None:
            await control_mgr.async_push_safety_floor()

        # Both control managers share the same server-side `battery_control` entitlement
        # (product decision 2026-07-23 — no separate deferrable_control column yet). Poll
        # once and push to whichever managers exist for this entry.
        managers = [
            control_mgr,
            self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_load_control"),
        ]
        managers = [m for m in managers if m is not None]
        if managers:
            await self._refresh_entitlement(managers)

    async def _refresh_entitlement(self, managers: list) -> None:
        """Battery + deferrable-load control are gated server-side, independent of the
        plan-comparison tier (see ControlManager.set_entitled) — a paid plan-comparison
        subscription does not by itself grant control. Fails safe on any error by leaving
        entitlement unchanged rather than flipping it: `set_entitled` already defaults
        closed until the first successful check, and a definitive False only comes from
        a real 200 response, so a transient network blip can't yo-yo an already-granted
        entitlement off and the executor on/off/on."""
        import aiohttp as _aiohttp
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from ..const import CONF_GRIDLENS_API_KEY, CONF_GRIDLENS_API_URL, CONF_STATE

        api_key = self._cfg(CONF_GRIDLENS_API_KEY, "")
        api_url = self._cfg(CONF_GRIDLENS_API_URL, "https://api.gridlens.au")
        state = self._cfg(CONF_STATE, "NSW")
        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                f"{api_url}/plans/meta",
                params={"state": state},
                headers={"X-API-Key": api_key, "User-Agent": "GridLens-HA-Integration/1.0"},
                timeout=_aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    entitled = bool(data.get("battery_control", False))
                    for mgr in managers:
                        await mgr.set_entitled(entitled)
        except Exception as err:  # noqa: BLE001 — advisory mode must never break on this
            _LOGGER.debug("Advisory: entitlement check failed, leaving unchanged: %s", err)

    async def _deferrable_device_params(self) -> list:
        """Per-device deferrable params (name, daily_kwh, max_kw) from history — reuses the
        main calculator's logic so advisory schedules the same EV/pool loads.

        Also populates ``self._deferrable_load_hod`` (combined deferrable energy by
        hour-of-day, avg kWh/hour) from the same statistics, so the base-load vector can be
        de-duplicated against it (the whole-home sensor already meters these devices)."""
        self._deferrable_load_hod = [0.0] * 24
        if not self._cfg("deferrable_load_sensors", []):
            return []
        main = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id)
        calc = getattr(main, "calculator", None)
        if calc is None:
            return []
        try:
            end = dt_util.utcnow()
            combined, defs, _ = await calc._get_deferrable_data(
                end - timedelta(days=14), end
            )
            # combined = summed hourly deferrable time series; aggregate to a 24-length
            # avg-kWh-per-hour-of-day vector, matching build_hour_of_day_load's units so the
            # subtraction below is per-hour and unit-consistent. Reuses the calculator's own
            # aggregator (same tz/rounding as the base-load HOD it will be subtracted from).
            if combined:
                hod = calc._aggregate_kwh_by_hod(combined)
                self._deferrable_load_hod = [float(hod.get(h, 0.0)) for h in range(24)]
            for dev in defs or []:
                # The raw 14-day average, before run-hours / Daily Target / Today Boost
                # reshape daily_kwh — min-SOC mode uses it as the expected driving draw
                # (soc_min.py), which none of those user knobs should scale.
                dev["history_daily_kwh"] = float(dev.get("daily_kwh") or 0.0)
                dev["consumed_today_kwh"] = await self._consumed_today_kwh(
                    calc, dev.get("sensor_id", "")
                )
            defs = await self._apply_run_hours(defs or [])
            scaled = await self._apply_daily_targets(defs)
            return await self._apply_overrides(scaled)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Advisory: deferrable device params unavailable: %s", err)
            self._deferrable_load_hod = [0.0] * 24
            return []

    async def _consumed_today_kwh(self, calc, sensor_id: str) -> float:
        """Real energy sensor_id has recorded since local midnight, in kWh — the
        ground truth battery_optimizer.py's day-0 target needs so it can ask for
        what's actually left of today's (possibly Daily-Target-scaled) daily_kwh
        instead of blindly re-prorating the full figure by how much of today's
        clock remains, with no idea a device already blew past a same-day-reduced
        target hours ago. See 'consumed_today_kwh' in
        battery_optimizer.optimize_hourly_schedule's docstring, and
        GRIDLENS_CHECKLIST.md 2026-09-24.

        Reuses calc._get_usage_data (same "change"-per-hour statistics call
        _get_deferrable_data already makes for the 14-day average) rather than a
        fresh statistics query, so a reset/unit quirk only needs handling once.
        Returns 0.0 (never blocks planning) on any failure or missing sensor —
        callers must treat 0.0 as "no data", same as an absent key would be
        treated by the optimizer's own None-check.
        """
        if not sensor_id:
            return 0.0
        try:
            raw = await calc._get_usage_data(
                dt_util.as_utc(dt_util.start_of_local_day()), dt_util.utcnow(), sensor_id
            )
        except Exception as err:  # noqa: BLE001 — must never block planning
            _LOGGER.debug("Advisory: consumed-today lookup failed for %s: %s", sensor_id, err)
            return 0.0
        if not raw:
            return 0.0
        # State first, entity registry second — the state alone misses a Wh meter
        # whose integration hasn't loaded yet just after a restart (2026-12-18).
        from ..plan_calculator import energy_unit_divisor
        divisor = energy_unit_divisor(self.hass, sensor_id)
        if divisor is None:
            return 0.0
        return sum(d["value"] for d in raw) / divisor

    async def _apply_run_hours(self, defs: list) -> list:
        """For a device with a daily run-hours target (run_mode.py — daily_kwh is
        already hours × max_kw, set in plan_calculator._get_deferrable_data), measure
        today's progress in HOURS from the control entity's real on-time and express
        it as consumed_today_kwh = runtime × max_kw, so the LP's day-0 remainder is
        (target hours − hours run) × max_kw. Energy-based progress would overrun a
        pump that draws less than its rated max kW — the user asked for hours.

        The energy-measured figure is kept as _energy_consumed_today_kwh so a Today
        Boost (a kWh target, _apply_overrides) can put it back. No control entity, or
        the history lookup fails → the energy figure stays (never blocks planning)."""
        out = []
        for dev in defs:
            hours = float(dev.get("run_hours") or 0.0)
            ctrl = dev.get("control_entity") or ""
            max_kw = float(dev.get("max_kw") or 0.0)
            if hours > 0 and ctrl and max_kw > 0:
                runtime = await self._runtime_today_hours(ctrl)
                if runtime is not None:
                    dev = {
                        **dev,
                        "_energy_consumed_today_kwh": dev.get("consumed_today_kwh"),
                        "consumed_today_kwh": runtime * max_kw,
                        "run_hours_today": runtime,
                    }
            out.append(dev)
        return out

    async def _runtime_today_hours(self, entity_id: str) -> float | None:
        """Hours ``entity_id`` has been on since local midnight, from the recorder's
        state history. ``on`` for a switch; any state but off/unavailable/unknown for a
        climate entity (heat/cool/auto… are all "running" for this purpose)."""
        from homeassistant.components.recorder import history
        from .. import run_mode as rm

        start = dt_util.as_utc(dt_util.start_of_local_day())
        end = dt_util.utcnow()
        is_climate = entity_id.startswith("climate.")

        def _is_on(state: str) -> bool:
            if is_climate:
                return state not in ("off", "unavailable", "unknown", "")
            return state == "on"

        try:
            changes = await get_instance(self.hass).async_add_executor_job(
                lambda: history.state_changes_during_period(
                    self.hass, start, end, entity_id,
                    no_attributes=True, include_start_time_state=True,
                )
            )
        except Exception as err:  # noqa: BLE001 — must never block planning
            _LOGGER.debug("Advisory: runtime lookup failed for %s: %s", entity_id, err)
            return None
        states = [
            (max(st.last_changed, start), st.state) for st in changes.get(entity_id, [])
        ]
        return rm.runtime_hours(rm.on_intervals(states, end, _is_on), start, end)

    async def _apply_daily_targets(self, defs: list) -> list:
        """Scale each device's historical daily_kwh by its Daily Target percent
        (its own explicit pin if set, else the master slider — see
        daily_targets.DailyTargetStore) — "the EV doesn't need its usual full
        charge" or "skip hot water, it's going to rain" without having to
        override the whole kWh figure by hand the way Today Boost requires.

        Named "Daily Target", not "Tomorrow" (changed 2026-09-22): this applies
        the SAME scaled figure to every day-chunk in the horizon this method
        builds for, from whatever REAL CALENDAR DAY "now" falls in onward.
        Setting it at 8am on a rainy morning caps what's left of TODAY's
        day-chunk too, not just future days; it just can't claw back energy a
        device already drew earlier in the day. Day-chunks are bound to real
        calendar dates (battery_optimizer.py's slot_day_index/_day_groups,
        fixed 2026-09-23) — today's reduced target is satisfied within today's
        own remaining hours and can no longer be quietly fulfilled out of a
        cheaper day instead. See daily_target_rules.py.

        Runs BEFORE _apply_overrides deliberately: Today Boost is a same-day, more
        specific "I need X kWh today" absolute override and must still win outright
        when both are active for a device — this only adjusts the historical baseline
        that Today Boost would otherwise replace wholesale anyway. A device with an
        active ad-hoc charge target (see _charge_target/_deferrable_for_horizon) bypasses
        both of these — the LP uses the target's SOC-gap floor instead of daily_kwh for
        that device while the target is live (battery_optimizer.py's ev_soc_idx path) —
        so scaling daily_kwh here is a no-op for it until the target clears, same as it
        already is for Today Boost.
        """
        store = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_daily_targets")
        if store is None:
            return defs
        out = []
        for dev in defs:
            pct = await store.async_get_effective(dev.get("sensor_id", ""))
            if abs(pct - 100.0) > 1e-9:
                scaled_kwh = dev.get("daily_kwh", 0.0) * pct / 100.0
                _LOGGER.warning(
                    "Daily Target for %s: %.0f%% -> %.1f kWh (was %.1f historical)",
                    dev.get("name"), pct, scaled_kwh, dev.get("daily_kwh", 0.0),
                )
                dev = {**dev, "daily_kwh": scaled_kwh}
            out.append(dev)
        return out

    async def _apply_overrides(self, defs: list) -> list:
        """Substitute each device's active override (if any) for the historical
        daily_kwh average, so a dashboard "today boost" beats the 14-day average
        (Feature 2). The override persists until the user clears it — it does not
        auto-expire at midnight (see deferrable_overrides.py) — so a boost that's
        still live when this runs stays live here too. Note: only daily_kwh is
        replaced — self._deferrable_load_hod (used to de-duplicate the base-load
        vector) intentionally still reflects real meter history, not the override,
        since that subtraction corrects for what the whole-home sensor already
        metered, not what the optimizer should target going forward."""
        store = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_deferrable_overrides")
        if store is None:
            return defs
        out = []
        for dev in defs:
            override = await store.async_get(dev.get("sensor_id", ""))
            if override > 0:
                _LOGGER.warning(
                    "Deferrable override active for %s: %.1f kWh today (was %.1f historical)",
                    dev.get("name"), override, dev.get("daily_kwh", 0.0),
                )
                self._warn_if_unreachable(dev, override)
                dev = {**dev, "daily_kwh": override, "today_boost_active": True}
                if "_energy_consumed_today_kwh" in dev:
                    # A kWh boost beats a run-hours target, so today's progress goes
                    # back to being measured in kWh too (see _apply_run_hours).
                    dev["consumed_today_kwh"] = dev["_energy_consumed_today_kwh"]
            out.append(dev)
        return out

    def _warn_if_unreachable(self, dev: dict, target_kwh: float) -> None:
        """Log when a boost target can't fit the device's availability window.

        The LP silently clamps a per-day target to what the window can deliver
        (battery_optimizer's per-day equality), which reads as "the optimizer ignored
        my boost". The optimizer reports its own clamp too, but only after a solve and
        only for the horizon it happens to be planning; this fires at the moment the
        override is applied, against the same rolling 24 hours the first day-chunk
        covers, so the reason is in the log next to the override itself.
        """
        max_kw = float(dev.get("max_kw") or 0.0)
        if max_kw <= 0:
            return
        week = dev.get("week")
        if week is not None:
            now = dt_util.now()
            hours = rolling_window_hours(week, now.weekday(), now.hour, now.minute)
        else:
            hours = 24.0
        capacity = hours * max_kw
        if target_kwh - capacity > 1e-6:
            _LOGGER.warning(
                "Deferrable boost for %s (%.1f kWh) exceeds what its availability "
                "window can deliver in the next 24h: %.1f allowed hours @ %.1f kW = "
                "%.1f kWh. The optimizer will schedule %.1f kWh and drop the rest — "
                "widen the device's weekly schedule for the full boost to apply.",
                dev.get("name"), target_kwh, hours, max_kw, capacity, capacity,
            )

    def _subtract_deferrable_from_load(self, load_hod: list[float]) -> list[float]:
        """Base load = whole-home load minus deferrable devices, per hour-of-day, floored 0.

        The whole-home consumption sensor already meters the EV + Sigen smart-load, so their
        energy must be removed before it becomes the base-load forecaster — otherwise demand
        is double-counted (base load AND the LP's deferrable variables). This mirrors
        plan_calculator._subtract_ev_from_load, adapted to the advisory's 24-length
        hour-of-day vector: both operands are average kWh consumed per hour-of-day, so the
        subtraction is per-hour, unit-consistent, and clamped at 0."""
        defer = getattr(self, "_deferrable_load_hod", None)
        if not defer:
            return load_hod
        return [
            max(0.0, load_hod[h] - (defer[h] if h < len(defer) else 0.0))
            for h in range(len(load_hod))
        ]

    def _device_override(self, sensor_id: str) -> str | None:
        """Current Force On/Off override (select.py) for a deferrable device, or None
        while it's on Auto.

        Looked up by sensor_id against the configured device list rather than trusting
        index alignment with self._deferrable_params — that list has already dropped
        any device with daily_kwh<=0 by the time it reaches _deferrable_for_horizon, so
        its position no longer matches LoadControlManager.controllers' index."""
        if not sensor_id:
            return None
        load_mgr = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_load_control")
        if load_mgr is None:
            return None
        sensors = self._cfg("deferrable_load_sensors", []) or []
        try:
            index = sensors.index(sensor_id)
        except ValueError:
            return None
        return load_mgr.get_override(index)

    async def _charge_target(self, sensor_id: str, live_soc_percent: float | None) -> dict | None:
        """The active ad-hoc charge target for sensor_id — {"percent", "target_dt"} — or
        None if unset, already reached, or its deadline has already passed (the store
        auto-clears in those last two cases, see ChargeTargetStore.async_get_active)."""
        if not sensor_id:
            return None
        store = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_charge_targets")
        if store is None:
            return None
        raw = await store.async_get_active(sensor_id, live_soc_percent)
        if raw is None:
            return None
        target_dt = dt_util.parse_datetime(raw["target_iso"])
        if target_dt is None:
            return None
        return {"percent": raw["percent"], "target_dt": dt_util.as_utc(target_dt)}

    async def _export_floor(self, bundle, capacity_kwh: float) -> tuple[float | None, int | None]:
        """The active ad-hoc export/discharge floor for the main battery, converted
        to this horizon's units — (kwh, slot), or (None, None) if unset or its
        deadline has already passed (the store auto-clears in that case, see
        ExportFloorStore.async_get_active). Mirrors _charge_target but there is no
        sensor_id (the main battery is singular) and no "reached" check (a floor
        has nothing to reach, see export_floor.py)."""
        store = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_export_floor")
        if store is None:
            return None, None
        raw = await store.async_get_active()
        if raw is None:
            return None, None
        until_dt = dt_util.parse_datetime(raw["until_iso"])
        if until_dt is None:
            return None, None
        slot = ct.slot_for_datetime(
            dt_util.as_utc(until_dt), bundle.start, bundle.slot_minutes, bundle.slots
        )
        if slot is None:
            # Deadline already past this solve's horizon start, or not yet in view —
            # same "leave it for a later rolling replan" reasoning as _charge_target's
            # own caller (_deferrable_for_horizon).
            return None, None
        return capacity_kwh * raw["percent"] / 100.0, slot

    async def _charge_timing_preference(self, sensor_id: str) -> str:
        """Prefer early / No preference / Prefer just-in-time for sensor_id's
        floor-satisfying charge (see charge_timing_preference.py) — the default
        (Prefer just-in-time) if unset or the store isn't available for some
        reason, same "never block the solve" rule as the rest of this module."""
        if not sensor_id:
            return ctp.DEFAULT
        store = self.hass.data.get(DOMAIN, {}).get(
            f"{self.entry.entry_id}_charge_timing_preferences"
        )
        if store is None:
            return ctp.DEFAULT
        return await store.async_get(sensor_id)

    async def _deferrable_for_horizon(self, bundle) -> list:
        """Build the optimizer's per-device deferrable dicts for THIS horizon: device
        daily_kwh/max_kw + a per-slot availability mask.

        The mask comes from the device's stored weekly schedule (7x24 per-weekday grid,
        edited on the dashboard schedule card) when one exists — read fresh from the
        shared store every tick, so a schedule edit takes effect within one advisory
        cycle. A device with no stored schedule yet is unrestricted (no mask, available
        every hour) until the user paints one — the schedule card is the only place
        this is set (see const.py's note on the retired static hours config field).

        A device currently under a manual Force Off override (select.py) has that
        overlaid on top of the schedule mask: Force Off zeroes the whole horizon
        (GridLens won't touch the switch again until Auto is reselected, so it
        genuinely cannot run — see DeferrableLoadController.override).

        Force On deliberately does NOT do the equivalent (open the whole horizon
        regardless of the painted window) — that was tried 2026-08-12 and reverted
        2026-10-14. The painted schedule on a device like an EV charger represents
        physical availability (plugged in vs. driven away), not merely a cost
        preference GridLens chose on the user's behalf; Force On can command the
        switch, but it cannot make an absent car present, so planning a charge
        through a blocked window was never actually achievable — it just produced a
        forecast that disagreed with the user's own schedule for no physical reason.
        Force On still bypasses the plan entirely for LIVE actuation (LoadControlManager
        short-circuits straight past planning for an overridden device — see
        load_control_manager.py's override check), so the device still gets commanded
        on now; only the planning horizon's mask stops being forced open for hours the
        schedule disallows.

        Returns exactly one entry per device in self._deferrable_params, in the same
        order — a device with nothing to schedule is made inert (see below), never
        omitted. This list's positions are load-bearing: LoadControlManager and
        ModulatingLoadController read the optimizer's resulting per-slot arrays back
        by this same positional index (their own, fixed at the full config's device
        count), so a shorter list here silently shifts every later device's meaning
        out from under them — found live 2026-09-19."""
        from ..schedule_grid import slot_allowed

        store = self.hass.data.get(DOMAIN, {}).get(
            f"{self.entry.entry_id}_deferrable_schedules"
        )
        out = []
        for dev in (self._deferrable_params or []):
            daily = dev.get("daily_kwh", 0.0)
            maxkw = self._planning_max_kw(dev.get("sensor_id", ""), dev.get("max_kw", 0.0))
            # A device with nothing to schedule today (daily<=0) or genuinely no rated
            # power (maxkw<=0) is still APPENDED, just inert — never skipped. Skipping
            # used to shorten this list relative to LoadControlManager.controllers'
            # fixed, config-index-aligned dict, shifting every LATER device's position
            # in every array the optimizer builds (DispatchInterval.deferrable_w,
            # ev_soc_status, deferrable_names/_sensor_ids/_max_kw) down by one for each
            # earlier device skipped — invisible to index-based downstream readers, which
            # have no way to detect the shift and fall out of bounds to a silent 0.0
            # rather than erroring. Found live 2026-09-19: Tameeka's Aircon (config index
            # 5) had a genuine 0.00 kWh/day this tick, which pushed Wattpilot (index 6,
            # the very next configured device) one slot past the end of a 6-long array —
            # `index < len(dw)` false, `_device_power_now` silently returned 0.0 — while
            # an active ad-hoc charge target on Wattpilot needed it charging at max power
            # right then. daily<=0/maxkw<=0 still makes THIS device correctly inert in the
            # solve on its own (see below) — the fix is only that its position must never
            # disappear and shift what comes after it.
            # SOC ceiling: only activates when BOTH a sensor and a positive capacity are
            # configured (see CONF_DEFERRABLE_LOAD_SOC_MAX_PERCENT) AND that sensor gives a
            # real live reading right now. A flaky/unavailable sensor just leaves this
            # device on the plain daily_kwh mechanism for this tick rather than blocking the
            # whole solve — same "every failure caught" rule as the rest of this module.
            soc_kwargs = {}
            soc_sensor_id = dev.get("soc_sensor_id")
            capacity = float(dev.get("soc_capacity_kwh") or 0.0)
            live_soc_percent = None
            if soc_sensor_id and capacity > 0:
                st = self.hass.states.get(soc_sensor_id)
                if st is not None and st.state not in ("unknown", "unavailable", None):
                    try:
                        live_soc_percent = float(st.state)
                        soc_kwargs = {
                            "soc_capacity_kwh": capacity,
                            "soc_initial_percent": live_soc_percent,
                            "soc_max_percent": float(dev.get("soc_max_percent", 100.0) or 100.0),
                            "charge_timing_preference": await self._charge_timing_preference(
                                dev.get("sensor_id", "")
                            ),
                        }
                    except (TypeError, ValueError):
                        live_soc_percent = None
            # Ad-hoc dated charge target (grid_lens's charge-target number/datetime
            # entity pair — "100% by 7am Saturday"). Only meaningful for a device that
            # already has live SOC tracking above (soc_kwargs populated) — a target
            # needs to know current SOC and capacity to compute what's still needed, the
            # same requirement the day-0 ceiling mechanism already has. The target auto-
            # clears itself (via the store) once reached or once its deadline passes, so
            # nothing here needs to track that — just read whatever is still active.
            if soc_kwargs:
                target = await self._charge_target(dev.get("sensor_id", ""), live_soc_percent)
                if target is not None:
                    target_slot = ct.slot_for_datetime(
                        target["target_dt"], bundle.start, bundle.slot_minutes, bundle.slots
                    )
                    if target_slot is not None:
                        soc_kwargs["charge_target_percent"] = target["percent"]
                        soc_kwargs["charge_target_slot"] = target_slot
                    # else: deadline already past this solve's horizon start, or not yet
                    # in view — leave the device on the plain day-0/Today-Boost floor for
                    # this tick; a later rolling replan picks it up once it's in range
                    # (or the store's own reach/expiry check clears it, see _charge_target).
                # Long-term minimum SOC (soc_min.py): replaces the daily-kWh floor with
                # "recover the gap below X% within 24 h, soft". A live Today Boost is the
                # more specific request and keeps the device on daily_kwh; an in-view
                # charge target wins inside the LP itself (battery_optimizer).
                soc_min_store = self.hass.data.get(DOMAIN, {}).get(
                    f"{self.entry.entry_id}_soc_min"
                )
                if soc_min_store is not None and not dev.get("today_boost_active"):
                    min_pct = soc_min_store.cached_percent(dev.get("sensor_id", ""))
                    if min_pct > 0:
                        from .. import soc_min as sm
                        soc_kwargs["soc_min_percent"] = min_pct
                        soc_kwargs["soc_min_value"] = soc_min_store.cached_value(
                            dev.get("sensor_id", "")
                        )
                        soc_kwargs["soc_min_slot"] = sm.window_slots(
                            bundle.slot_minutes, bundle.slots
                        )
                        soc_kwargs["soc_min_drain_kwh"] = float(
                            dev.get("history_daily_kwh") or 0.0
                        )
                        # Preferred: the driving draw learned from the car's own SOC
                        # history (when + how much it's actually driven). The
                        # charge-energy figure above stays as the LP's fallback.
                        prof = await self._soc_drain_profile(soc_sensor_id)
                        if prof is not None:
                            starts = [
                                dt_util.as_local(
                                    bundle.start + timedelta(minutes=j * bundle.slot_minutes)
                                )
                                for j in range(bundle.slots)
                            ]
                            soc_kwargs["soc_min_drain_slots"] = sm.drain_slots(
                                prof[0], capacity, starts, bundle.slot_minutes
                            )
            week = None
            if store is not None:
                try:
                    week = await store.async_get(dev.get("sensor_id", ""))
                except Exception:  # noqa: BLE001 — a broken store must not kill planning
                    week = None
            mask = None
            if week is not None:
                mask = []
                for j in range(bundle.slots):
                    local = dt_util.as_local(
                        bundle.start + timedelta(minutes=j * bundle.slot_minutes)
                    )
                    mask.append(
                        1 if slot_allowed(week, local.weekday(), local.hour, local.minute)
                        else 0
                    )
            override = self._device_override(dev.get("sensor_id", ""))
            if override == "off":
                mask = [0] * bundle.slots
            # "Always run in schedule" (run_mode.py): the painted grid is must-run, so
            # the LP pins the device to it (battery_optimizer's 'fixed'). Only with a
            # painted grid — unpainted, the device keeps optimise behaviour rather than
            # being guessed at 24/7 or never. Force On/Off still wins live
            # (load_control_manager); a Force Off mask above pins the plan to zero.
            fixed = dev.get("run_mode") == "always" and week is not None
            # No "elif override == 'on'" branch — see this method's docstring
            # (reverted 2026-10-14): Force On must not force the schedule mask
            # open too. It still actuates the device live regardless of mask
            # (load_control_manager.py short-circuits past planning for an
            # overridden device), this only stops the PLAN from showing a charge
            # the user's own painted availability window says can't happen.
            out.append({"daily_kwh": daily, "max_kw": maxkw, "hour_mask": mask,
                        # Reserved for a later semi-continuous constraint — carried through
                        # so the optimiser already receives it; nothing in the model reads it
                        # yet. See plan_calculator._deferrable_min_kw for why the floor is
                        # enforced in the controller instead.
                        "min_kw": dev.get("min_kw", 0.0),
                        "name": dev.get("name"), "sensor_id": dev.get("sensor_id"),
                        "consumed_today_kwh": dev.get("consumed_today_kwh"),
                        # LP-native opportunistic "bonus" energy (cut over from Greedy
                        # Consumption's forecast-surplus condition #3, 2026-11-01 — see
                        # GRIDLENS_CHECKLIST.md). Devices the user has armed (Greedy +
                        # Forecast Surplus, no manual override — see
                        # _device_bonus_eligible) get a real bonus_value in the LIVE
                        # solve, not a side comparison: battery_optimizer.py's bon_i[t]
                        # variable then prices extra deferrable energy directly into the
                        # plan this device is actually commanded against.
                        "bonus_value": (
                            _BONUS_VALUE_PER_KWH
                            if not fixed
                            and self._device_bonus_eligible(dev.get("sensor_id", ""))
                            else 0.0
                        ),
                        "fixed": fixed,
                        **soc_kwargs})
        return out

    async def _soc_drain_profile(self, soc_sensor_id: str):
        """(hod_pct, days) learned from soc_sensor_id's last 14 days of state history,
        or None (too little history / recorder error). Cached for an hour — the profile
        is a 14-day average, so an hourly refresh loses nothing and keeps a full history
        read off the 2-minute advisory tick. Never raises."""
        from .. import soc_min as sm

        now = dt_util.utcnow()
        hit = self._soc_drain_cache.get(soc_sensor_id)
        if hit is not None and now - hit[0] < timedelta(hours=1):
            return hit[1]
        prof = None
        try:
            from homeassistant.components.recorder import history

            start = now - timedelta(days=sm.HISTORY_DAYS)
            states = await get_instance(self.hass).async_add_executor_job(
                lambda: history.state_changes_during_period(
                    self.hass, start, now, soc_sensor_id,
                    no_attributes=True, include_start_time_state=True,
                )
            )
            readings = []
            for st in (states or {}).get(soc_sensor_id, []):
                try:
                    val = float(st.state)
                except (TypeError, ValueError):
                    val = None
                readings.append((dt_util.as_local(st.last_changed), val))
            prof = sm.drain_profile_from_history(readings, now_local=dt_util.as_local(now))
            if prof is not None:
                _LOGGER.info(
                    "Learned driving profile for %s: %.1f %%/day over %.1f days",
                    soc_sensor_id, sum(prof[0]), prof[1],
                )
        except Exception as err:  # noqa: BLE001 — never block planning
            _LOGGER.warning("Driving profile for %s unavailable: %s", soc_sensor_id, err)
            prof = None
        self._soc_drain_cache[soc_sensor_id] = (now, prof)
        return prof

    def _planning_max_kw(self, sensor_id: str, max_kw: float) -> float:
        """The rate the plan may assume for a device: its configured (rated) max_kw,
        tightened by a modulating device's live ceiling — the user's Max Current entity
        (e.g. the Power Flow EV popup's charge-rate slider) and the setpoint entity's own
        native max, i.e. ModulatingLoadController.cap_w. Without this the LP planned at
        the rated 7.68 kW while the controller obeyed a lower user cap, so the plan
        quietly under-delivered (owner report 2026-12-18). Never raises the rating, and
        an unconfigured (0) max_kw stays 0 — that device is inert on purpose."""
        max_kw = float(max_kw or 0.0)
        if max_kw <= 0 or not sensor_id:
            return max_kw
        load_mgr = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_load_control")
        if load_mgr is None:
            return max_kw
        sensors = self._cfg("deferrable_load_sensors", []) or []
        try:
            ctrl = load_mgr.controllers.get(sensors.index(sensor_id))
        except (ValueError, AttributeError):
            return max_kw
        if ctrl is None or not hasattr(ctrl, "set_current_cap_a"):
            return max_kw  # on/off device — no runtime ceiling
        try:
            cap_kw = float(ctrl.cap_w) / 1000.0
        except Exception:  # noqa: BLE001 — a controller hiccup must not kill planning
            return max_kw
        return min(max_kw, cap_kw) if cap_kw > 0 else max_kw

    def _device_bonus_eligible(self, sensor_id: str) -> bool:
        """True when the device's own Greedy and Forecast Surplus switches are both on
        and it isn't under a manual override — the same opt-in gate Greedy Consumption's
        old forecast-surplus condition (#3) used, reused unchanged as the gate for the
        LP-native bonus that replaced it (2026-11-01). Looked up by sensor_id, same
        reasoning as _device_override."""
        if not sensor_id:
            return False
        load_mgr = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_load_control")
        if load_mgr is None:
            return False
        sensors = self._cfg("deferrable_load_sensors", []) or []
        try:
            index = sensors.index(sensor_id)
        except ValueError:
            return False
        return (
            load_mgr.is_greedy(index)
            and load_mgr.is_greedy_forecast_surplus(index)
            and load_mgr.get_override(index) is None
        )

    # ------------------------------------------------------------- conditional credits
    async def _exclude_lost_credits_today(self, credits: list[dict]) -> list[dict]:
        """Zero out today's remaining masked hours for a conditional credit whose
        real grid import already blew the threshold earlier in today's window.

        Without this, a rolling replan that starts mid-window (or after an earlier
        forecast miss let real import through) would have the LP fight to force
        zero import for the rest of the window chasing a credit that's already
        unrecoverable — today's occurrence needs EVERY masked hour under
        threshold, and the LP only sees hours from "now" onward, not what
        already happened. A no-op (returns credits unchanged) when the window
        hasn't started yet today, or when history can't be checked.
        """
        from ..retailer_plans import local_tz
        tz = local_tz()
        now_local = dt_util.now().astimezone(tz)
        today_ord = now_local.date().toordinal()

        sensor_id = self._cfg("energy_sensor", None)
        raw_by_label = {c.get("label"): c for c in self._plan.get_conditional_credits()}

        out: list[dict] = []
        for credit in credits:
            window = (raw_by_label.get(credit.get("label")) or {}).get("window") or {}
            start_str = window.get("start")
            if not sensor_id or not start_str:
                out.append(credit)
                continue
            h, m = (int(p) for p in start_str.split(":")[:2])
            window_start_today = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
            if now_local <= window_start_today:
                out.append(credit)  # window hasn't started yet today — nothing elapsed
                continue
            if await self._credit_lost_since(
                sensor_id, window_start_today, now_local, credit.get("threshold_kwh", 0.0)
            ):
                mask = list(credit.get("hour_mask") or [])
                day_index = credit.get("day_index") or []
                for i, d in enumerate(day_index):
                    if d == today_ord:
                        mask[i] = 0
                credit = {**credit, "hour_mask": mask}
                _LOGGER.info(
                    "Conditional credit '%s' already lost for today — excluding "
                    "remaining hours from this plan", credit.get("label"),
                )
            out.append(credit)
        return out

    async def _credit_lost_since(self, sensor_id: str, window_start, now_local,
                                 threshold_kwh: float) -> bool:
        """True if any already-elapsed clock-hour between window_start and now_local
        imported more than threshold_kwh, per HA's hourly long-term statistics for
        sensor_id (a daily-resetting total; "sum" is reset-aware)."""
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass, window_start.astimezone(timezone.utc),
                now_local.astimezone(timezone.utc), {sensor_id}, "hour", None, {"sum"},
            )
        except Exception as exc:  # noqa: BLE001 — fail open, let the LP still try
            _LOGGER.warning("Could not check conditional-credit history for %s: %s",
                           sensor_id, exc)
            return False
        values = [r["sum"] for r in (stats or {}).get(sensor_id, []) if r.get("sum") is not None]
        return any((cur - prev) > threshold_kwh for prev, cur in zip(values, values[1:]))

    # ------------------------------------------------------------- demand charge
    async def _demand_inputs(self, bundle):
        """(rate, window_mask, month_to_date_peak_kw, days_remaining) for the LP.

        (0.0, None, 0.0, 0.0) — a no-op for the optimizer — unless the current
        plan actually carries a demand charge. A plan with its own
        ``demand_periods`` is modelled regardless of the ``has_demand_tariff``
        config toggle (choosing that plan *is* being on a demand tariff); the
        toggle gates only the LEGACY network-level charge. See
        ``advisory/demand.py`` for why the LP needs the last two numbers on a
        rolling horizon.
        """
        plan = self._plan
        if not getattr(plan, "demand_charge_active", False):
            return 0.0, None, 0.0, 0.0

        periods = getattr(plan, "demand_periods", None) or []
        legacy_rate = getattr(plan, "demand_charge_per_kw_per_day", 0.0) or 0.0
        if periods:
            pass  # plan-stipulated demand structure — model it, toggle or not
        elif not (self._cfg(CONF_HAS_DEMAND_TARIFF, False) and legacy_rate > 0):
            return 0.0, None, 0.0, 0.0

        from ..retailer_plans import local_tz
        tz = local_tz()

        start_local = bundle.start.astimezone(tz)
        now_local = dt_util.now().astimezone(tz)

        if periods:
            # Per-season demand charge: in-window iff SOME period covers the
            # slot's date+time+day-type. The advisory horizon is 24–48 h so it
            # almost always sits in one season; the LP still solves a single
            # peak var, priced at that season's rate (a day-weighted blend over
            # in-window horizon slots if the horizon straddles a boundary) and
            # over min(days left in the billing month, days left in the season)
            # — a peak set now only bills until whichever ends first.
            def pred(local_dt):
                return any(plan.demand_period_covers(pd, local_dt) for pd in periods)

            mask = [
                1 if pred(start_local + timedelta(minutes=t * bundle.slot_minutes)) else 0
                for t in range(bundle.slots)
            ]
            rate_sum = rate_n = 0
            for t in range(bundle.slots):
                slot_dt = start_local + timedelta(minutes=t * bundle.slot_minutes)
                if mask[t]:
                    r = plan.demand_rate_at(slot_dt)
                    if r:
                        rate_sum += r
                        rate_n += 1
            rate = (rate_sum / rate_n) if rate_n else 0.0

            month_left = billing_days_remaining(now_local)
            season_left = None
            for pd in periods:
                if plan._in_season(pd, now_local):  # today's MM-DD is in this season
                    s = days_to_season_end(now_local, (pd.get("season") or {}).get("end"))
                    if s is not None:
                        season_left = s if season_left is None else min(season_left, s)
            days_remaining = float(month_left if season_left is None
                                   else min(month_left, season_left))
            win_desc = "per-season"
        else:
            rate = legacy_rate
            window = getattr(plan, "demand_window", None) or {}
            hours = window.get("hours", DEFAULT_DEMAND_WINDOW_HOURS)
            days_spec = window.get("days")
            pred = demand_window_predicate(hours, days_spec)
            mask = [
                1 if pred(start_local + timedelta(minutes=t * bundle.slot_minutes)) else 0
                for t in range(bundle.slots)
            ]
            days_remaining = float(billing_days_remaining(now_local))
            win_desc = f"{hours}/{days_spec or 'weekdays'}"

        mtd_peak = await self._demand_peak_month_to_date(pred, now_local, tz)

        _LOGGER.info(
            "demand: rate=%.4f $/kW/day, window %s, month-to-date peak=%.2f kW, "
            "%.0f day(s) priced",
            rate, win_desc, mtd_peak, days_remaining,
        )
        return rate, mask, mtd_peak, days_remaining

    async def _demand_peak_month_to_date(self, pred, now_local, tz) -> float:
        """Highest in-window grid import (kWh/h ~= kW) already recorded this
        calendar month, from HA's hourly ``sum`` statistics for the import
        energy sensor. 0.0 when there's no sensor / no history — the LP then
        just has no floor, which is safe (it only ever ADDS a floor)."""
        sensor_id = self._cfg("energy_sensor", None)
        if not sensor_id:
            return 0.0
        month_start = month_start_local(now_local)
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass, month_start.astimezone(timezone.utc),
                now_local.astimezone(timezone.utc), {sensor_id}, "hour", None, {"sum"},
            )
        except Exception as exc:  # noqa: BLE001 — fail open: no floor beats a crash
            _LOGGER.warning("demand: could not read %s history: %s", sensor_id, exc)
            return 0.0

        samples: list[tuple] = []
        prev = None
        for r in (stats or {}).get(sensor_id, []):
            s = r.get("sum")
            if s is None:
                continue
            st = r.get("start")
            if isinstance(st, (int, float)):
                local = datetime.fromtimestamp(st, tz)
            elif st is not None:
                local = dt_util.as_utc(st).astimezone(tz)
            else:
                continue
            if prev is not None:
                # The delta over [prev, cur] is the energy used in prev's clock
                # hour — attribute it there for the window test.
                samples.append((prev[0], s - prev[1]))
            prev = (local, s)
        return peak_from_hourly_samples(samples, pred)

    # ------------------------------------------------------------------ cache
    async def async_load_cached(self) -> None:
        """Seed ``self.data`` from the last persisted plan so the card renders the
        previous plan immediately on restart, before live SOC/forecast are ready.

        Call once, before the sensor platform is set up. The plan is replaced by a live
        one within WAITING_INTERVAL of its dependencies arriving; its ``generated_at``
        timestamp (shown on the card) makes the staleness visible in the meantime.
        """
        try:
            cached = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 — a bad cache must never block setup
            _LOGGER.debug("Advisory cache load failed: %s", err)
            return
        if not cached or cached.get("status") != "ok":
            return
        gen = dt_util.parse_datetime((cached.get("attributes") or {}).get("generated_at") or "")
        if gen is None or (dt_util.utcnow() - dt_util.as_utc(gen)) > CACHE_MAX_AGE:
            return
        cached["restored"] = True  # lets the sensor/card flag it as a pre-restart plan
        self.data = cached
        # Poll fast until the first live plan lands, so the restored one is short-lived.
        self.update_interval = WAITING_INTERVAL

    def _persist(self, result: dict) -> None:
        # delay_save batches rapid writes; loss of the very latest plan on a hard crash
        # is harmless since it's regenerated every 10 min.
        self._store.async_delay_save(lambda: result, 5)

    # ------------------------------------------------------------------ update
    async def _async_update_data(self) -> dict:
        # Push the "running" transition to listeners NOW, before the run itself starts —
        # _run() can take a few seconds (LP solve + forecast build), and the card's
        # optimizing indicator (see FEATURES.md) needs to show up at the start of that
        # window, not only after the new plan lands with the rest of this method's
        # normal end-of-update notification.
        self.is_optimizing = True
        self.async_update_listeners()
        try:
            result = await self._run()
        except Exception as err:  # noqa: BLE001 — never propagate to break the platform
            _LOGGER.exception("Advisory update failed: %s", err)
            result = {"status": "error", "reason": str(err)}
        finally:
            self.is_optimizing = False
        # Changing update_interval here is honoured when the coordinator reschedules its
        # next refresh — far more robust than a manually-chained async_call_later, which
        # could silently stop retrying (as it did in practice, leaving the card blank until
        # the next slow tick).
        if result.get("status") == "ok":
            self.update_interval = UPDATE_INTERVAL  # steady cadence once we have a plan
            self._persist(result)
            return result

        # Not "ok" — deps not up yet (post-restart) or a transient failure. Keep showing
        # the last good plan (restored from disk or a previous live run) instead of blanking
        # the card, and poll fast until a fresh plan lands. Only surface the raw
        # waiting/error state when we have nothing better to show (e.g. a fresh install).
        self.update_interval = WAITING_INTERVAL
        prev = self.data if isinstance(self.data, dict) and self.data.get("status") == "ok" else None
        if prev is not None:
            merged = dict(prev)
            merged["restored"] = True
            if result.get("reason"):
                merged["pending_reason"] = result["reason"]  # why the live plan is pending
            return merged
        return result

    async def _run(self) -> dict:
        if not self._cfg("has_battery", False):
            return {"status": "disabled", "reason": "no battery configured"}

        now = dt_util.utcnow()
        # Refresh plan+load if stale OR if we still have no plan (retry each tick until the
        # main coordinator has detected one — don't get stuck "waiting" for 6h).
        if (
            self._plan is None
            or self._meta_refreshed is None
            or (now - self._meta_refreshed) > META_REFRESH
        ):
            await self._refresh_meta()

        if self._plan is None:
            return {"status": "waiting", "reason": "current plan not available yet"}

        soc = self._read_soc()
        if soc is None:
            return {"status": "waiting", "reason": f"SOC unavailable ({self._soc_sensor()})"}

        provider = ForecastProvider(
            self.hass,
            PlanRateForecaster(self._plan),
            self._load_forecaster,
            slot_minutes=SLOT_MINUTES,
            shade_factors=self._shade_factors(),
        )
        n_slots = int(HORIZON_HOURS * 60 / SLOT_MINUTES)
        bundle = provider.build(n_slots)
        if bundle is None or bundle.hours == 0:
            return {"status": "waiting", "reason": "forecast unavailable"}

        # The native EMS often charges the battery above our preferred max (e.g. to 100%).
        # Don't let the LP force an immediate $0 discharge just to hit the cap — raise the
        # upper bound to the current SOC so it *holds* that energy for a profitable window.
        # (The cap still applies whenever the battery starts at/below it.)
        cfg_max_soc = float(self._cfg("battery_max_soc", 90.0))
        opt_max_soc = max(cfg_max_soc, soc)
        optimizer = BatteryOptimizer(
            capacity_kwh=float(self._cfg("battery_capacity", 13.5)),
            max_charge_rate_kw=float(self._cfg("battery_max_charge_rate", 5.0)),
            max_discharge_rate_kw=float(self._cfg("battery_max_discharge_rate", 5.0)),
            efficiency_percent=float(self._cfg("battery_efficiency", 95.0)),
            min_soc_percent=float(self._cfg("battery_min_soc", 10.0)),
            max_soc_percent=opt_max_soc,
        )
        # Capped rate windows (e.g. GloBird ZEROHERO's 50 kWh/day free-import window)
        # on the user's actual current plan — without this the live dispatch would
        # treat the free tier as unlimited. A no-op ([], [], {}, {}) for the common case
        # of a plan with no capped rates.
        import_caps, export_caps, _import_cap_labels, _export_cap_labels = build_rate_caps(
            self._plan, bundle.start, bundle.slots, bundle.slot_minutes
        )
        # Conditional day-credits (e.g. GloBird ZEROHERO's "$1/day when imports
        # are 0.03 kWh/hour or less, 6pm-9pm") — a no-op ([]) for the common
        # case of a plan with none. today's occurrence is excluded if it's
        # already unattainable (see _exclude_lost_credits_today) so the LP
        # doesn't fight a lost cause.
        conditional_credits = build_conditional_credits(
            self._plan, bundle.start, bundle.slots, bundle.slot_minutes
        )
        if conditional_credits:
            conditional_credits = await self._exclude_lost_credits_today(conditional_credits)
        # Live value from the dashboard number entity (see number.py), not the
        # config-flow snapshot — read fresh every tick so a change the user
        # makes on the dashboard takes effect within one advisory cycle (2 min).
        from ..runtime_settings import get_live_number
        cents = get_live_number(
            self.hass, self.entry.entry_id, "min_export_price",
            float(self._cfg("min_export_price", 0.0)),
        )
        min_export_price = cents / 100.0
        deferrable_loads = await self._deferrable_for_horizon(bundle)
        # Demand-charge peak shaving on a demand tariff: give the LP the metered
        # window, the peak already locked in for this billing period (a floor —
        # no point shaving below it) and the days still to run (what a new peak
        # actually costs). No-op tuple otherwise. See advisory/demand.py.
        demand_rate, demand_window_mask, demand_mtd_peak, demand_days_left = (
            await self._demand_inputs(bundle)
        )
        # Ad-hoc one-off export/discharge floor on the main battery
        # (grid_lens.set_export_floor — "keep at least 50% until 7am Tuesday" ahead
        # of a planned outage). No-op (None, None) for the common case of no active
        # floor. See _export_floor / battery_optimizer's export_floor_kwh docstring.
        export_floor_kwh, export_floor_slot = await self._export_floor(
            bundle, optimizer.capacity_kwh
        )
        result = AdvisoryPlanner(optimizer, min_export_price=min_export_price).plan(
            bundle, initial_soc_percent=soc,
            deferrable_loads=deferrable_loads,
            demand_rate=demand_rate,
            demand_window_mask=demand_window_mask,
            demand_peak_kw_month_to_date=demand_mtd_peak,
            demand_days_remaining=demand_days_left,
            import_caps=import_caps,
            export_caps=export_caps,
            conditional_credits=conditional_credits,
            export_floor_kwh=export_floor_kwh,
            export_floor_slot=export_floor_slot,
        )

        # Feed the fresh plan to the control managers (they act on it only while their
        # master switch is on; keeping it current means enabling control acts immediately).
        mgr = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_control")
        if mgr is not None:
            mgr.set_plan(result.plan)
        load_mgr = self.hass.data.get(DOMAIN, {}).get(f"{self.entry.entry_id}_load_control")
        if load_mgr is not None:
            load_mgr.set_plan(result.plan)

        next_action = result.plan[0].action.value if result.plan else "self_use"
        next_power = result.plan[0].power_w if result.plan else 0.0
        return {
            "status": "ok",
            "next_action": next_action,
            "next_power_w": round(next_power, 1),
            "attributes": result.to_attributes(),
            "past_rates": await self._elapsed_today_cash(bundle.start),
            "sources": bundle.sources,
            "plan_name": f"{self._plan.retailer} - {self._plan.plan_name}",
            "plan_rates": self._plan_rate_card(bundle.start),
        }

    def _plan_rate_card(self, plan_start: datetime) -> dict | None:
        """The plan's whole rate structure, for the advisory card's rate-card
        popup (``plan_rates`` on the dispatch sensor — see
        retailer_plans.build_rate_card). Cheap: ~96 rate lookups against
        in-memory plan data.

        Swallows its own failures for the same reason _elapsed_today_rates does
        — a quirk in one retailer's rate structure must cost the popup its
        detail, not sink the whole plan."""
        try:
            return build_rate_card(self._plan, dt_util.as_local(plan_start))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("rate card build failed", exc_info=True)
            return None

    def _elapsed_today_rates(self, plan_start: datetime) -> list[dict]:
        """Buy/sell rate for each slot from local midnight up to ``plan_start`` (exclusive).

        The trajectory only runs forward from the current slot, so the price chart has no
        way to draw the part of today that already happened. These rows come straight from
        the plan's own tariff structure (``get_import_rate``/``get_export_rate``) — the same
        source the forward ``import_rate``/``export_rate`` use — so the two halves join at
        "now". Rate *structure* only: no wholesale/PEA overlay (that forward curve isn't the
        realised price, and the overlay is off-by-default/uncalibrated — see rates.py).
        """
        out: list[dict] = []
        try:
            step = timedelta(minutes=SLOT_MINUTES)
            start_local = dt_util.as_local(plan_start)
            cursor = start_local.replace(hour=0, minute=0, second=0, microsecond=0)
            while cursor < start_local:
                out.append(
                    {
                        "start": cursor.isoformat(),
                        "import_rate": round(float(self._plan.get_import_rate(cursor)), 4),
                        "export_rate": round(float(self._plan.get_export_rate(cursor)), 4),
                    }
                )
                cursor += step
        except Exception:  # noqa: BLE001 — a rate-lookup quirk must not sink the whole plan
            _LOGGER.debug("elapsed-today rate curve failed", exc_info=True)
            return []
        return out

    async def _elapsed_today_cash(self, plan_start: datetime) -> list[dict]:
        """``_elapsed_today_rates`` plus what each elapsed slot actually cost/earned.

        The rate curve is built first and published whether or not the money can be
        worked out, so a missing energy sensor or an empty recorder costs the price
        chart its cost/credit bars and nothing else. See advisory/today_cash.py for
        why these figures are metered rather than taken from the LP's trajectory.
        """
        rows = self._elapsed_today_rates(plan_start)
        if not rows:
            return rows
        try:
            return await async_attach_actual_cash(
                self.hass, self._plan, rows, SLOT_MINUTES,
                self._cfg(CONF_ENERGY_SENSOR, None),
                self._cfg(CONF_GRID_EXPORT_SENSOR, None),
                self._cap_seed_cache,
            )
        except Exception:  # noqa: BLE001 — bars are cosmetic; the plan is not
            _LOGGER.debug("elapsed-today cash curve failed", exc_info=True)
            return rows
